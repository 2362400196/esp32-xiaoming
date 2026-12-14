/**
 * bind_commands.c - 设备绑定相关指令
 *
 * 处理服务端下发的指令：
 *   - show_bind_code: 显示绑定码到屏幕
 *   - show_wx_qrcode: 显示微信二维码
 *   - wechat_msg: 显示微信消息
 *   - wechat_bind_success: 微信绑定成功通知
 */
#include "command_registry.h"
#include "config.h"
#include "esp_log.h"
#include "cJSON.h"
#include "provisioning.h"
#include "esp_system.h"
#include "settings_mode.h"
#include <string.h>

static const char *TAG = "cmd_bind";

/* 待绑定状态：收到绑定码置位，绑定成功后清除。
   供 websocket 的表情下载任务判断是否要延后，避免绑定阶段抢内存。 */
static volatile bool s_bind_pending = false;
/* 最近一次下发的绑定码（供开机菜单的绑定提示弹窗复用） */
static char s_bind_code[24] = "";
/* 该绑定码是否已经自动弹过窗（同一次下发只自动弹一次） */
static volatile bool s_bind_prompted = false;

bool device_bind_pending(void)
{
    return s_bind_pending;
}

const char *device_bind_code(void)
{
    return s_bind_code;
}

bool device_bind_popup_pending(char *out, size_t size)
{
    if (!s_bind_pending || s_bind_prompted || s_bind_code[0] == '\0') return false;
    s_bind_prompted = true;
    if (out && size > 0) {
        strncpy(out, s_bind_code, size - 1);
        out[size - 1] = '\0';
    }
    return true;
}

void device_bind_clear(void)
{
    if (s_bind_pending) {
        s_bind_pending = false;
        s_bind_code[0] = '\0';
        s_bind_prompted = false;
        ESP_LOGI("bind", "连接已稳定，清除待绑定标记");
    }
}

// show_bind_code: 显示绑定码到屏幕，设备进入待绑定状态
static esp_err_t cmd_show_bind_code(cJSON *json)
{
    cJSON *data = cJSON_GetObjectItem(json, "data");
    if (!data || !cJSON_IsString(data)) {
        ESP_LOGW(TAG, "show_bind_code data 字段缺失或非字符串");
        return ESP_OK;
    }

    const char *code = data->valuestring;
    s_bind_pending = true;
    /* 保存绑定码并复位“已弹窗”标记：仅在绑定码变化时复位，
       避免绑定探测重连（每 30 秒重发同一个码）反复弹窗打扰用户 */
    if (strcmp(s_bind_code, code) != 0) {
        strncpy(s_bind_code, code, sizeof(s_bind_code) - 1);
        s_bind_code[sizeof(s_bind_code) - 1] = '\0';
        s_bind_prompted = false;
    }
    ESP_LOGI(TAG, "显示绑定码: %s（待绑定期间暂停表情下载）", code);

    // 在屏幕上显示绑定码
    char bind_text[128];
    snprintf(bind_text, sizeof(bind_text), "绑定码: %s\n请登录 App 输入", code);
    display_show_text(bind_text);
    display_show_status("等待绑定...");

    return ESP_OK;
}

// show_wx_qrcode: 显示微信二维码图片 URL
static esp_err_t cmd_show_wx_qrcode(cJSON *json)
{
    cJSON *data_obj = cJSON_GetObjectItem(json, "data");
    if (!data_obj || !cJSON_IsObject(data_obj)) {
        ESP_LOGW(TAG, "show_wx_qrcode data 字段缺失或非对象");
        return ESP_OK;
    }

    cJSON *qrcode_url = cJSON_GetObjectItem(data_obj, "qrcode_url");
    cJSON *session_key = cJSON_GetObjectItem(data_obj, "session_key");

    ESP_LOGI(TAG, "微信二维码 URL: %s", cJSON_IsString(qrcode_url) ? qrcode_url->valuestring : "N/A");
    ESP_LOGI(TAG, "会话标识: %s", cJSON_IsString(session_key) ? session_key->valuestring : "N/A");

    // 显示微信二维码描述到屏幕（URL 可用于图片下载显示）
    char qr_text[128];
    if (cJSON_IsString(qrcode_url) && qrcode_url->valuestring) {
        snprintf(qr_text, sizeof(qr_text), "微信扫码登录\n请用微信扫描二维码");
    } else {
        snprintf(qr_text, sizeof(qr_text), "微信绑定中...\n请在管理后台操作");
    }
    display_show_text(qr_text);
    display_show_status("微信扫码中...");

    // 如果设备有二维码图片显示能力，可以下载并显示
    // 内置表中的键名为"请配网"（对应 wx_qrcode_img），修复此前键名不匹配永不命中的调用
    display_show_emotion("请配网");

    return ESP_OK;
}

// show_wx_bind_qr: 设备设置页「微信绑定」的回应（配对码或失败提示）
// data 为 JSON 字符串: {ok, code, text, msg}
static esp_err_t cmd_show_wx_bind_qr(cJSON *json)
{
    cJSON *data = cJSON_GetObjectItem(json, "data");
    if (!data) {
        ESP_LOGW(TAG, "show_wx_bind_qr data 字段缺失");
        return ESP_OK;
    }
    /* 服务端发的 data 是 JSON 字符串；兼容直接内嵌对象的情况 */
    cJSON *obj = cJSON_IsString(data) ? cJSON_Parse(data->valuestring) : data;
    if (!obj) {
        ESP_LOGW(TAG, "show_wx_bind_qr data 解析失败");
        return ESP_OK;
    }

    cJSON *j_ok = cJSON_GetObjectItem(obj, "ok");
    cJSON *j_code = cJSON_GetObjectItem(obj, "code");
    cJSON *j_msg = cJSON_GetObjectItem(obj, "msg");
    cJSON *j_mode = cJSON_GetObjectItem(obj, "mode");
    cJSON *j_text = cJSON_GetObjectItem(obj, "text");
    cJSON *j_stage = cJSON_GetObjectItem(obj, "stage");
    bool ok = cJSON_IsBool(j_ok) ? cJSON_IsTrue(j_ok) : false;
    const char *code = cJSON_IsString(j_code) ? j_code->valuestring : "";
    const char *msg = cJSON_IsString(j_msg) ? j_msg->valuestring : "";
    const char *mode = cJSON_IsString(j_mode) ? j_mode->valuestring : "";
    const char *text = cJSON_IsString(j_text) ? j_text->valuestring : "";
    const char *stage = cJSON_IsString(j_stage) ? j_stage->valuestring : "";

    ESP_LOGI(TAG, "微信绑定回应: ok=%d mode=%s stage=%s msg=%s", ok, mode, stage, msg);

    if (ok && strcmp(mode, "qr_login") == 0) {
        /* 设备引导扫码登录：text = ilink 确认 URL，设备本地生成二维码 */
        if (strcmp(stage, "scanned") == 0 && text[0] == '\0') {
            bool handled = settings_mode_wx_bind_event(WX_BIND_EV_SCANNED, "", msg);
            if (!handled) {
                display_show_status("已扫码，请在微信中确认");
            }
        } else if (text[0]) {
            bool handled = settings_mode_wx_bind_event(WX_BIND_EV_QR_LOGIN, text, msg);
            if (!handled) {
                display_show_text("微信绑定\n请用微信扫描屏幕二维码\n并在手机上确认登录");
                display_show_status("等待微信确认...");
            }
        }
        if (cJSON_IsString(data)) cJSON_Delete(obj);
        return ESP_OK;
    }

    bool handled = settings_mode_wx_bind_event(
        ok ? WX_BIND_EV_QR : WX_BIND_EV_FAIL, code, msg);
    if (!handled) {
        /* 设置页没开：整屏文本兜底（与 show_bind_code 同风格） */
        if (ok) {
            char bind_text[128];
            snprintf(bind_text, sizeof(bind_text),
                     "微信绑定\n微信扫码后发送:\n绑定 %s", code);
            display_show_text(bind_text);
            display_show_status("等待微信确认...");
        } else {
            display_show_text(msg[0] ? msg : "微信绑定暂不可用");
            display_show_status("");
        }
    }
    if (cJSON_IsString(data)) cJSON_Delete(obj);
    return ESP_OK;
}

// wechat_msg: 显示从微信转发来的消息
static esp_err_t cmd_wechat_msg(cJSON *json)
{
    cJSON *data_str = cJSON_GetObjectItem(json, "data");
    if (!data_str || !cJSON_IsString(data_str)) {
        ESP_LOGW(TAG, "wechat_msg data 字段缺失或非字符串");
        return ESP_OK;
    }

    // data 是 JSON 字符串，需要解析
    cJSON *data_obj = cJSON_Parse(data_str->valuestring);
    if (!data_obj) {
        ESP_LOGW(TAG, "wechat_msg data 解析失败: %s", data_str->valuestring);
        return ESP_OK;
    }

    cJSON *text = cJSON_GetObjectItem(data_obj, "text");
    cJSON *user_id = cJSON_GetObjectItem(data_obj, "user_id");

    if (text && text->valuestring) {
        ESP_LOGI(TAG, "微信消息 [来自 %s]: %s",
                 user_id ? user_id->valuestring : "未知",
                 text->valuestring);

        char msg_text[256];
        snprintf(msg_text, sizeof(msg_text), "[微信] %s", text->valuestring);
        display_show_text(msg_text);
    }

    cJSON_Delete(data_obj);
    return ESP_OK;
}

// wechat_bind_success: 微信绑定成功通知
static esp_err_t cmd_wechat_bind_success(cJSON *json)
{
    (void)json;
    s_bind_pending = false;
    s_bind_code[0] = '\0';
    s_bind_prompted = false;
    ESP_LOGI(TAG, "微信绑定成功！");

    /* 设置页绑定页若开着，切成功态；否则整屏提示 */
    if (!settings_mode_wx_bind_event(WX_BIND_EV_SUCCESS, NULL, NULL)) {
        display_show_text("微信已绑定 ✓");
        display_show_status("微信已连接");
        display_show_emotion("快乐");
    }

    return ESP_OK;
}

// factory_reset: 恢复出厂设置（清除所有配置 + 重启）
static esp_err_t cmd_factory_reset(cJSON *json)
{
    ESP_LOGW(TAG, "=========================================");
    ESP_LOGW(TAG, "收到服务端恢复出厂设置指令，即将清除所有配置并重启");
    ESP_LOGW(TAG, "=========================================");

    // 短暂延迟让 ACK 发送出去
    vTaskDelay(pdMS_TO_TICKS(500));

    provisioning_clear_all();
    // provisioning_clear_all 会重启，不会执行到这里
    return ESP_OK;
}

// restart: 重启设备（保留所有配置）
static esp_err_t cmd_restart(cJSON *json)
{
    ESP_LOGW(TAG, "=========================================");
    ESP_LOGW(TAG, "收到服务端重启指令，即将重启...");
    ESP_LOGW(TAG, "=========================================");

    vTaskDelay(pdMS_TO_TICKS(500));
    esp_restart();
    return ESP_OK;
}

void register_bind_commands(void)
{
    static command_entry_t entries[] = {
        {
            .type = "instruct", .command_id = "show_bind_code",
            .handler = cmd_show_bind_code, .description = "显示设备绑定码",
            .cap = CMD_CAP_STANDARD, .data_kind = CMD_DATA_STRING,
            .resource = CMD_RES_DISPLAY
        },
        {
            .type = "instruct", .command_id = "show_wx_qrcode",
            .handler = cmd_show_wx_qrcode, .description = "显示微信二维码",
            .cap = CMD_CAP_STANDARD, .data_kind = CMD_DATA_JSON,
            .resource = CMD_RES_DISPLAY
        },
        {
            .type = "instruct", .command_id = "show_wx_bind_qr",
            .handler = cmd_show_wx_bind_qr, .description = "微信绑定二维码数据",
            .cap = CMD_CAP_STANDARD, .data_kind = CMD_DATA_JSON,
            .resource = CMD_RES_DISPLAY
        },
        {
            .type = "instruct", .command_id = "wechat_msg",
            .handler = cmd_wechat_msg, .description = "显示微信消息",
            .cap = CMD_CAP_STANDARD, .data_kind = CMD_DATA_JSON,
            .resource = CMD_RES_DISPLAY
        },
        {
            .type = "instruct", .command_id = "wechat_bind_success",
            .handler = cmd_wechat_bind_success, .description = "微信绑定成功通知",
            .cap = CMD_CAP_STANDARD, .data_kind = CMD_DATA_JSON,
            .resource = CMD_RES_DISPLAY
        },
        {
            .type = "instruct", .command_id = "factory_reset",
            .handler = cmd_factory_reset, .description = "恢复出厂设置",
            .cap = CMD_CAP_TRUSTED, .data_kind = CMD_DATA_NONE
        },
        {
            .type = "instruct", .command_id = "restart",
            .handler = cmd_restart, .description = "重启设备",
            .cap = CMD_CAP_TRUSTED, .data_kind = CMD_DATA_NONE
        },
    };
    for (int i = 0; i < sizeof(entries) / sizeof(entries[0]); i++) {
        command_registry_add(&entries[i]);
    }
    ESP_LOGI(TAG, "绑定指令注册完成: show_bind_code, show_wx_qrcode, wechat_msg, wechat_bind_success, factory_reset, restart");
}
