/**
 * display_commands.c - 显示相关指令
 *
 * 从 websocket.c 迁移的指令:
 *   - set_brightness: 设置屏幕亮度（0-100）
 *   - get_brightness: 查询当前屏幕亮度
 *   - screen_off: 关屏（关闭背光，设备保持在线）
 *   - screen_on: 亮屏（恢复关屏前的亮度）
 *   - refresh_emo: 刷新表情包（服务端切换表情包后通知设备重新下载）
 *
 * 注意: 需要板型配置了背光引脚(display_bl >= 0)才能生效
 */
#include "command_registry.h"
#include "eeui_port.h"
#include "launcher.h"
#include "gif_downloader.h"
#include "config.h"
#include "boards/extras/extras_status_led.h"
#include "esp_log.h"
#include <stdlib.h>
#include <string.h>
#include "lvgl.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "esp_lcd_panel_io.h"
#include "nvs_flash.h"
#include "nvs.h"

static const char *TAG = "cmd_display";
static const char *NVS_NAMESPACE = "esp-ai-kv";
static const char *NVS_KEY_ROTATION = "display_rot";

// 关屏前的非零亮度（仅内存，不写 NVS）。关屏不持久化，重启后仍按 NVS 亮度点亮。
static int s_last_brightness = -1;

// 读取用户保存的亮度（NVS bl_level；未设置过或为 0 时默认 100）
// 公开给 power_manager：按键唤醒时若背光被 screen_off 写成 0，用它恢复原亮度
int display_read_saved_brightness(void)
{
    int level = 100;
    nvs_handle_t h;
    if (nvs_open(NVS_NAMESPACE, NVS_READONLY, &h) == ESP_OK) {
        int32_t v = -1;
        if (nvs_get_i32(h, "bl_level", &v) == ESP_OK && v > 0 && v <= 100) {
            level = (int)v;
        }
        nvs_close(h);
    }
    return level;
}

// ==================== 屏幕旋转 ====================
void display_apply_rotation(int angle)
{
    if (angle < 0) angle = 0;
    if (angle > 270) angle = 270;
    angle = (angle / 90) * 90;

    /* 横屏板型（逻辑 320x240 / 面板竖屏 240x320）：方向由固件在 flush 里
       软件转置决定，面板 MADCTL 必须保持 0x00。这里再叠一层硬件旋转会把
       整屏转歪（这块 2.8 寸屏改 MADCTL 还会直接雪花），所以直接拒绝。 */
    if (eeui_port_display_sw_rotated()) {
        ESP_LOGW(TAG, "横屏板型固定方向（display_rotate），忽略旋转指令 %d°", angle);
        return;
    }

    // 只通过 LCD 硬件 MADCTL 寄存器旋转，LVGL 保持 0°
    uint8_t madctl;
    switch (angle) {
        case 90:  madctl = 0x60; break;  // MV=1, MX=1
        case 180: madctl = 0xC0; break;  // MX=1, MY=1
        case 270: madctl = 0xA0; break;  // MV=1, MY=1
        default:  madctl = 0x00;
    }

    esp_lcd_panel_io_handle_t io = (esp_lcd_panel_io_handle_t)eeui_port_get_panel_io();
    lv_display_t *disp = (lv_display_t *)eeui_port_get_display();

    // SPI 寄存器操作与 LVGL 刷新共享同一 SPI 总线，需纳入 LVGL 锁保护范围，
    // 防止与 LVGL 渲染任务的 SPI 传输竞态
    if (eeui_port_lvgl_lock(pdMS_TO_TICKS(300))) {
        if (io) {
            // 只写 MADCTL(0x36)。
            // 旧实现先发 SLPOUT(0x11) 再发 MADCTL，但 ST7789 数据手册要求
            // SLPOUT 后等 120ms 才能接后续命令，代码只等了 10ms → MADCTL 经常被
            // 面板丢掉，实测就是「旋转不生效」。而且 SLPOUT 会让屏短暂熄灭（黑一下）。
            // 走 eeui_port_panel_set_madctl：它同时记录当前方向，视频旋屏结束后
            // 才能把面板还原成用户设置的这一档，而不是硬回竖屏。
            esp_err_t ret = eeui_port_panel_set_madctl(madctl);
            if (ret != ESP_OK) {
                ESP_LOGW(TAG, "MADCTL 命令发送失败: %s", esp_err_to_name(ret));
            }
            vTaskDelay(pdMS_TO_TICKS(10));
        }

        // LVGL 保持 0°（面板硬件已旋转）。240x240 方形屏旋转后分辨率不变，
        // CASET/RASET 窗口仍然合法；非方形屏的 90/270 需要交换窗口，这里只提示。
        int sw = eeui_port_get_screen_width();
        int sh = eeui_port_get_screen_height();
        if (sw != sh && (angle == 90 || angle == 270)) {
            ESP_LOGW(TAG, "非方形屏(%dx%d) 的 90/270 需交换显示窗口，当前仅硬件旋转，画面可能错位",
                     sw, sh);
        }
        if (disp) {
            lv_display_set_rotation(disp, LV_DISPLAY_ROTATION_0);
            // 旋转后 GRAM 里全是旧方向的像素：整屏标脏并立刻重绘，
            // 否则要等下一次局部刷新才看得出变化（用户感知就是「没反应」）。
            lv_obj_invalidate(lv_scr_act());
            lv_refr_now(NULL);
        }
        eeui_port_lvgl_unlock();
    }

    ESP_LOGI(TAG, "屏幕旋转: %d° (MADCTL=0x%02X)", angle, madctl);
}

static esp_err_t cmd_set_rotation(cJSON *json)
{
    cJSON *data = cJSON_GetObjectItem(json, "data");
    int angle = 0;
    bool is_relative = false;

    if (data && cJSON_IsString(data)) {
        const char *val = data->valuestring;
        if (strcmp(val, "cw") == 0 || strcmp(val, "+") == 0) {
            is_relative = true;
            angle = 90;
        } else if (strcmp(val, "ccw") == 0 || strcmp(val, "-") == 0) {
            is_relative = true;
            angle = -90;
        } else if (val[0] == '+' || val[0] == '-') {
            is_relative = true;
            angle = atoi(val);
        } else {
            angle = atoi(val);
        }
    }

    if (is_relative) {
        // 从 NVS 读取当前角度
        int32_t current = 0;
        nvs_handle_t h;
        if (nvs_open(NVS_NAMESPACE, NVS_READONLY, &h) == ESP_OK) {
            nvs_get_i32(h, NVS_KEY_ROTATION, &current);
            nvs_close(h);
        }
        angle = (current + angle) / 90 * 90;
    }

    angle = angle % 360;
    if (angle < 0) angle += 360;
    // 非 90 倍数四舍五入到最近的 90°：历史上示例写的是 {"rotate": 0}，
    // 用户改成 1 想转 90° 时会被旧逻辑静默归零（1/90*90=0）→ 看起来「不生效」。
    angle = ((angle + 45) / 90 * 90) % 360;

    // 保存到 NVS
    nvs_handle_t h;
    if (nvs_open(NVS_NAMESPACE, NVS_READWRITE, &h) == ESP_OK) {
        nvs_set_i32(h, NVS_KEY_ROTATION, angle);
        nvs_commit(h);
        nvs_close(h);
    }

    display_apply_rotation(angle);
    return ESP_OK;
}

void display_restore_rotation(void)
{
    int32_t angle = 0;
    nvs_handle_t h;
    if (nvs_open(NVS_NAMESPACE, NVS_READONLY, &h) == ESP_OK) {
        nvs_get_i32(h, NVS_KEY_ROTATION, &angle);
        nvs_close(h);
    }
    // 归一：旧固件可能存过非 90 倍数的脏值（如 1）
    angle = ((angle % 360 + 360) % 360 + 45) / 90 * 90;
    angle = angle % 360;
    if (angle != 0) {
        vTaskDelay(pdMS_TO_TICKS(500));  // 等 LVGL 初始化完成
        display_apply_rotation((int)angle);
    }
}

// set_brightness: data 为亮度百分比字符串，如 "80"
static esp_err_t cmd_set_brightness(cJSON *json)
{
    cJSON *data = cJSON_GetObjectItem(json, "data");
    int level = 100;
    if (data && cJSON_IsString(data)) {
        // 严格数字校验：历史上服务端把 {"brightness": 60} 整串 JSON 当 data 下发，
        // atoi 解析成 0 并写进 NVS(bl_level)，之后 get_brightness 永远回 0、屏幕一直黑。
        // 参数不是纯数字时直接忽略，绝不用 0 污染持久化值。
        const char *s = data->valuestring;
        char *end = NULL;
        long v = strtol(s, &end, 10);
        if (end == s || (end && *end != '\0')) {
            // 整串 JSON（{"brightness":80}）兼容：旧行为是直接忽略，屏幕毫无变化。
            cJSON *obj = (s[0] == '{') ? cJSON_Parse(s) : NULL;
            cJSON *bn = obj ? cJSON_GetObjectItem(obj, "brightness") : NULL;
            if (bn && cJSON_IsNumber(bn)) {
                level = (int)bn->valuedouble;
                cJSON_Delete(obj);
            } else {
                if (obj) cJSON_Delete(obj);
                ESP_LOGW(TAG, "set_brightness 参数不是数字（%s），已忽略", s);
                return ESP_OK;
            }
        } else {
            level = (int)v;
        }
    }
    if (level < 0) level = 0;
    if (level > 100) level = 100;
    ESP_LOGI(TAG, "设置亮度: %d%%", level);
    display_set_brightness(level);
    if (level > 0) {
        s_last_brightness = level;  // 供 screen_on 恢复
    }

    // 亮度持久化到 NVS（键 "bl_level"），开机自动恢复（main.c 启动时读取）
    // 关键：0 不写入 NVS。0 是「临时关屏」的即时生效值，一旦持久化，
    // 下次开机 main.c 会按 0 点亮 → 用户看到的就是「莫名其妙黑屏、看不到画面」。
    // 只把 1..100 的有效亮度存成开机值。
    if (level == 0) {
        ESP_LOGI(TAG, "亮度 0%%：仅即时生效，不写入 NVS（保留上次开机亮度）");
        return ESP_OK;
    }
    nvs_handle_t h;
    if (nvs_open(NVS_NAMESPACE, NVS_READWRITE, &h) == ESP_OK) {
        esp_err_t nvs_ret = nvs_set_i32(h, "bl_level", level);
        if (nvs_ret == ESP_OK) {
            nvs_ret = nvs_commit(h);
        }
        if (nvs_ret != ESP_OK) {
            ESP_LOGW(TAG, "亮度写入 NVS 失败: %s", esp_err_to_name(nvs_ret));
        }
        nvs_close(h);
    }
    return ESP_OK;
}

// get_brightness: 查询当前屏幕亮度，回复设备状态给服务器（内置工具 get_brightness 使用）
static esp_err_t cmd_get_brightness(cJSON *json)
{
    extern esp_err_t websocket_send_text(const char *text);
    // 优先报当前实际背光；被 screen_off 等临时关成 0 时，报用户保存的亮度
    // （NVS bl_level 缺失 / 0 / 越界都由 display_read_saved_brightness 归一到 100），
    // 避开旧版把非法参数写成 0 后永久报 brightness=0 的问题。
    int level = display_get_brightness();
    if (level <= 0) level = display_read_saved_brightness();
    char reply[96];
    snprintf(reply, sizeof(reply),
             "{\"type\":\"instruct\",\"command_id\":\"device_state_result\",\"data\":\"brightness=%d\"}",
             level);
    websocket_send_text(reply);
    ESP_LOGI(TAG, "查询亮度: %d%%", level);
    return ESP_OK;
}

// screen_off: 关屏（背光亮度归零，设备保持在线，语音/网络不受影响）
static esp_err_t cmd_screen_off(cJSON *json)
{
    if (s_last_brightness <= 0) {
        s_last_brightness = display_read_saved_brightness();
    }
    display_set_brightness(0);
    ESP_LOGI(TAG, "关屏（亮屏时恢复亮度 %d%%）", s_last_brightness);
    return ESP_OK;
}

// screen_on: 亮屏（恢复关屏前的亮度）
static esp_err_t cmd_screen_on(cJSON *json)
{
    int level = s_last_brightness > 0 ? s_last_brightness : display_read_saved_brightness();
    s_last_brightness = level;
    display_set_brightness(level);
    ESP_LOGI(TAG, "亮屏（亮度 %d%%）", level);
    return ESP_OK;
}

// status_led: AI 控制 WS2812 状态灯总开关
// data = "on"/"off"；空或其它值表示查询当前状态
static esp_err_t cmd_status_led(cJSON *json)
{
    cJSON *data = cJSON_GetObjectItem(json, "data");
    const char *v = (data && cJSON_IsString(data)) ? data->valuestring : "";

    bool on  = (strcmp(v, "on") == 0 || strcmp(v, "1") == 0 || strcmp(v, "true") == 0);
    bool off = (strcmp(v, "off") == 0 || strcmp(v, "0") == 0 || strcmp(v, "false") == 0);
    if (on || off) {
        status_led_set_enabled(on);
    }

    char reply[96];
    snprintf(reply, sizeof(reply),
             "{\"type\":\"instruct\",\"command_id\":\"device_state_result\",\"data\":\"status_led=%s\"}",
             status_led_is_enabled() ? "on" : "off");
    websocket_send_text(reply);
    ESP_LOGI(TAG, "状态灯: %s", status_led_is_enabled() ? "开" : "关");
    return ESP_OK;
}

// refresh_emo: 服务端切换表情包后通知设备重新下载（不改当前表情）
static esp_err_t cmd_refresh_emo(cJSON *json)
{
    ESP_LOGI(TAG, "收到刷新表情包指令");
    const board_config_t *bcfg = board_get_config();
    if (bcfg && bcfg->emotion_builtin_only) {
        // 内置表情板型（如 1.54 寸 LCD 官方板）不使用服务器表情包，忽略刷新指令
        ESP_LOGI(TAG, "本板型使用编译内置表情，忽略刷新指令");
        return ESP_OK;
    }
    refresh_gifs();
    return ESP_OK;
}

// set_emotion: 立即切换表情（data 为表情名，如 "快乐"）
// 旧版只有 refresh_emo（重新下载表情包），导致控制台想「切换表情」时
// 触发的却是下载，屏幕上什么都不变。名字取自 gif_downloader 的映射表：
// 联网中/请配网/发生错误/聆听中/说话中/休息中/唱歌中/无情绪/快乐/伤心/愤怒/意外/否定
static esp_err_t cmd_set_emotion(cJSON *json)
{
    cJSON *data = cJSON_GetObjectItem(json, "data");
    if (!data || !cJSON_IsString(data) || !data->valuestring[0]) {
        ESP_LOGW(TAG, "set_emotion: data 缺失或为空（应传表情名，如 快乐）");
        return ESP_OK;
    }
    const char *name = data->valuestring;
    ESP_LOGI(TAG, "切换表情: %s", name);
    eeui_port_render_emotion(name);
    return ESP_OK;
}

// show_card: 通用卡片渲染（原生 LVGL，非 Lua——支持大号数字/中文字体/天气符号）
// data 为 JSON 卡片描述（协议见 eeui_port.cpp 的 show_card 模块注释）
static esp_err_t cmd_show_card(cJSON *json)
{
    cJSON *data = cJSON_GetObjectItem(json, "data");
    if (data && cJSON_IsString(data)) {
        eeui_port_show_card(data->valuestring);
    } else {
        ESP_LOGW(TAG, "show_card: data 字段缺失或非字符串");
    }
    return ESP_OK;
}

// show_image: 显示图片（JPEG），data 为 JSON: {"url":"...","w":宽,"h":高}
// url 支持 HTTP(S) 或 base64 data URL；固件下载→解码→LVGL 全屏渲染
static esp_err_t cmd_show_image(cJSON *json)
{
    cJSON *data = cJSON_GetObjectItem(json, "data");
    if (data && cJSON_IsString(data)) {
        eeui_port_show_image(data->valuestring);
    } else {
        ESP_LOGW(TAG, "show_image: data 字段缺失或非字符串");
    }
    return ESP_OK;
}

// refresh_launcher: AI 装完/卸载完应用后，让桌面立刻重读注册表并重建格子。
// 不靠"用户下次打开菜单"这种被动时机——AI 说完"已经卸载了"，屏幕上还留着
// 旧图标，用户会以为没生效，还得自己按键刷一下（实测反馈就是这个）。
static esp_err_t cmd_refresh_launcher(cJSON *json)
{
    ESP_LOGI(TAG, "收到刷新桌面指令");
    launcher_apps_refresh_async();
    return ESP_OK;
}

// set_rotation: 旋转屏幕方向 0/90/180/270
void register_display_commands(void)
{
    /* 【等级与资源标注原则】本文件是 cap 漏标重灾区（旧版 10 条里只有
     * get_brightness 标了只读，其余全靠"漏标 = 常规"的默认值放行，而那
     * 默认值又正好等于 Lua 脚本的默认档位 → 栅栏全程失效）。这里逐一补齐：
     *   只读查询        → CMD_CAP_READONLY
     *   可逆日常调整    → CMD_CAP_STANDARD
     *   影响可用性/不可逆 → CMD_CAP_TRUSTED（转反屏幕、重下表情包、重建桌面）
     * 资源锁只在**持续独占**时才标：set_brightness / status_led 是一次性
     * 设置，不标注，否则脚本 A 占着 display 时脚本 B 连调亮度都做不到。
     * screen_off/screen_on 会长期改变屏幕可见性，保留 display 占用。 */
    static command_entry_t cmd_brightness = {
        .type = "instruct", .command_id = "set_brightness",
        .handler = cmd_set_brightness, .description = "设置屏幕亮度",
        .cap = CMD_CAP_STANDARD, .data_kind = CMD_DATA_NUMBER
    };
    static command_entry_t cmd_get_brightness_entry = {
        .type = "instruct", .command_id = "get_brightness",
        .handler = cmd_get_brightness, .description = "查询当前屏幕亮度",
        .cap = CMD_CAP_READONLY, .data_kind = CMD_DATA_NONE
    };
    static command_entry_t cmd_screen_off_entry = {
        .type = "instruct", .command_id = "screen_off",
        .handler = cmd_screen_off, .description = "关屏（关闭背光）",
        .cap = CMD_CAP_STANDARD, .data_kind = CMD_DATA_NONE,
        .resource = CMD_RES_DISPLAY
    };
    static command_entry_t cmd_screen_on_entry = {
        .type = "instruct", .command_id = "screen_on",
        .handler = cmd_screen_on, .description = "亮屏（恢复关屏前亮度）",
        .cap = CMD_CAP_STANDARD, .data_kind = CMD_DATA_NONE,
        .resource = CMD_RES_DISPLAY
    };
    static command_entry_t cmd_status_led_entry = {
        .type = "instruct", .command_id = "status_led",
        .handler = cmd_status_led, .description = "状态灯总开关 on/off",
        .cap = CMD_CAP_STANDARD, .data_kind = CMD_DATA_STRING
    };
    static command_entry_t cmd_show_card_entry = {
        .type = "instruct", .command_id = "show_card",
        .handler = cmd_show_card, .description = "通用卡片渲染（JSON 协议）",
        /* 卡片会长期占据屏幕，是典型的"独占显示"场景，保留资源锁 */
        .cap = CMD_CAP_STANDARD, .data_kind = CMD_DATA_JSON,
        .resource = CMD_RES_DISPLAY
    };
    static command_entry_t cmd_show_image_entry = {
        .type = "instruct", .command_id = "show_image",
        .handler = cmd_show_image, .description = "显示图片（JPEG，HTTP/base64）",
        /* 图片全屏渲染，独占显示，保留资源锁 */
        .cap = CMD_CAP_STANDARD, .data_kind = CMD_DATA_JSON,
        .resource = CMD_RES_DISPLAY
    };
    static command_entry_t cmd_refresh = {
        .type = "instruct", .command_id = "refresh_emo",
        .handler = cmd_refresh_emo, .description = "重新下载表情包（不改当前表情）",
        /* 会触发一次整套表情包的网络下载，耗时且可能失败 → 可信档 */
        .cap = CMD_CAP_TRUSTED, .data_kind = CMD_DATA_NONE
    };
    static command_entry_t cmd_set_emotion_entry = {
        .type = "instruct", .command_id = "set_emotion",
        .handler = cmd_set_emotion, .description = "切换表情（表情名）",
        .cap = CMD_CAP_STANDARD, .data_kind = CMD_DATA_STRING
    };
    static command_entry_t cmd_rotation = {
        .type = "instruct", .command_id = "set_rotation",
        .handler = cmd_set_rotation, .description = "旋转屏幕 0/90/180/270",
        /* 转到 180 后 UI 倒置、物理按键提示全反，用户很难自己转回来 → 可信档 */
        .cap = CMD_CAP_TRUSTED, .data_kind = CMD_DATA_STRING
    };
    static command_entry_t cmd_refresh_launcher_entry = {
        .type = "instruct", .command_id = "refresh_launcher",
        .handler = cmd_refresh_launcher, .description = "重读应用注册表并重建桌面",
        /* 重建桌面会打断用户正在打开的应用，且异步不可撤销 → 可信档 */
        .cap = CMD_CAP_TRUSTED, .data_kind = CMD_DATA_NONE
    };
    command_registry_add(&cmd_brightness);
    command_registry_add(&cmd_get_brightness_entry);
    command_registry_add(&cmd_screen_off_entry);
    command_registry_add(&cmd_screen_on_entry);
    command_registry_add(&cmd_status_led_entry);
    command_registry_add(&cmd_show_card_entry);
    command_registry_add(&cmd_show_image_entry);
    command_registry_add(&cmd_refresh);
    command_registry_add(&cmd_set_emotion_entry);
    command_registry_add(&cmd_rotation);
    command_registry_add(&cmd_refresh_launcher_entry);
    ESP_LOGI(TAG, "显示指令注册完成: set_brightness, get_brightness, screen_off, screen_on, status_led, show_card, show_image, set_emotion, refresh_emo, set_rotation, refresh_launcher");
}
