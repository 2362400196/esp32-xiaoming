/**
 * bt_speaker_commands.c - 蓝牙音箱指令
 *
 *   - bt_speaker_connect:    打开蓝牙/连接蓝牙音箱（回连优先，失败转扫描配对）
 *   - bt_speaker_disconnect: 断开蓝牙音箱（保留配对记录）
 *
 * 连接结果通过 websocket 回发 {"type":"instruct","command_id":"bt_speaker_result",
 * "data":"connected:<音箱名>"} 给服务器，由语音工具转 TTS 播报。
 * handler 在 websocket 事件上下文执行，蓝牙流程全异步（bt_speaker 内部队列），不阻塞。
 */
#include "command_registry.h"
#include "bt_speaker.h"

#include <stdio.h>
#include <string.h>
#include <time.h>
#include "esp_log.h"
#include "esp_timer.h"
#include "nvs.h"
#include "freertos/FreeRTOS.h"
#include "freertos/timers.h"

static const char *TAG = "cmd_btspk";

extern esp_err_t websocket_send_text(const char *text);
extern bool websocket_link_fresh(void);

/*
 * 结果补发机制：A2DP ACL 一建立 WiFi 就被挤瘫（S31 共存缺陷），首次上报大概率
 * 在瘫死窗口里丢失。这里缓存最后一次结果，每 3 秒补发（仅当链路真活着），
 * 覆盖"蓝牙断链→WiFi 自愈→WS 重连"全过程。设备重连出新会话后补发的
 * 结果会走服务端插件 handle_late_result 兜底播报。
 *
 * 结果同时持久化到 NVS：WiFi 瘫死超过约 60 秒会触发整机重启兜底，RAM 缓存
 * 会丢——重启后从 NVS 恢复继续补发（带 10 分钟时效，防陈旧结果误播）。
 */
#define BT_RESULT_RESEND_MAX 15        /* 单次结果的补发预算（RAM 阶段） */
#define BT_RESULT_RESEND_BOOT 8       /* 重启恢复后的补发预算 */
#define BT_RESULT_MAX_AGE_US (600LL * 1000000LL)  /* 结果 10 分钟内有效 */
static const char *NVS_NS_RESULT = "btspk_res";
static char s_last_result[192];
static int s_resend_left = 0;
static TimerHandle_t s_resend_timer = NULL;

static void bt_result_nvs_save(const char *report)
{
    nvs_handle_t h;
    if (nvs_open(NVS_NS_RESULT, NVS_READWRITE, &h) != ESP_OK) return;
    nvs_set_str(h, "report", report);
    nvs_set_i64(h, "ts", (int64_t)esp_timer_get_time());
    nvs_commit(h);
    nvs_close(h);
}

static void bt_result_nvs_clear(void)
{
    nvs_handle_t h;
    if (nvs_open(NVS_NS_RESULT, NVS_READWRITE, &h) != ESP_OK) return;
    nvs_erase_key(h, "report");
    nvs_erase_key(h, "ts");
    nvs_commit(h);
    nvs_close(h);
}

static void bt_result_nvs_load(void)
{
    nvs_handle_t h;
    if (nvs_open(NVS_NS_RESULT, NVS_READONLY, &h) != ESP_OK) return;
    size_t len = sizeof(s_last_result);
    int64_t ts = 0;
    esp_err_t ok1 = nvs_get_str(h, "report", s_last_result, &len);
    esp_err_t ok2 = nvs_get_i64(h, "ts", &ts);
    nvs_close(h);
    if (ok1 != ESP_OK || ok2 != ESP_OK || !s_last_result[0]) return;
    if (esp_timer_get_time() - ts > BT_RESULT_MAX_AGE_US) {
        ESP_LOGW(TAG, "NVS 中的连接结果已过期（>10 分钟），丢弃");
        bt_result_nvs_clear();
        s_last_result[0] = '\0';
        return;
    }
    s_resend_left = BT_RESULT_RESEND_BOOT;
    ESP_LOGI(TAG, "从 NVS 恢复未送达的连接结果（预算 %d 次）: %s", s_resend_left, s_last_result);
}

static void bt_result_resend_cb(TimerHandle_t timer)
{
    (void)timer;
    if (s_resend_left <= 0 || !s_last_result[0]) return;
    // 必须用 link_fresh 而非 is_connected：WiFi 被蓝牙挤瘫时连接名义在线
    // 但数据黑洞，发进去的全丢（客户端弃链时缓冲丢弃），还把重试次数烧光。
    // 只有最近 20 秒收到过服务端数据（真活着）才补发并消耗次数。
    if (!websocket_link_fresh()) return;
    ESP_LOGI(TAG, "补发连接结果（剩余 %d 次）: %s", s_resend_left, s_last_result);
    websocket_send_text(s_last_result);
    s_resend_left--;
    if (s_resend_left <= 0) {
        // 预算耗尽：视为已送达（或服务端已下线），清理持久化避免下次开机误发
        bt_result_nvs_clear();
        s_last_result[0] = '\0';
        ESP_LOGI(TAG, "补发预算耗尽，清理缓存结果");
    }
}

/* bt_speaker 结果回调（bt 任务上下文）→ 转发服务器 */
static void on_bt_result(const char *status, const char *name)
{
    char report[160];
    if (name[0]) {
        snprintf(report, sizeof(report),
                 "{\"type\":\"instruct\",\"command_id\":\"bt_speaker_result\",\"data\":\"%s:%s\"}",
                 status, name);
    } else {
        snprintf(report, sizeof(report),
                 "{\"type\":\"instruct\",\"command_id\":\"bt_speaker_result\",\"data\":\"%s\"}",
                 status);
    }
    ESP_LOGI(TAG, "回发: %s", report);
    strlcpy(s_last_result, report, sizeof(s_last_result));
    s_resend_left = BT_RESULT_RESEND_MAX;
    bt_result_nvs_save(report);
    websocket_send_text(report);
}

// bt_speaker_connect: data 可为空（自动回连/扫描）
static esp_err_t cmd_bt_speaker_connect(cJSON *json)
{
    (void)json;
    ESP_LOGI(TAG, "收到连接蓝牙音箱指令");
    // 新一轮连接开始：作废上一轮的缓存结果，防止陈旧结果抢先送达
    // 让服务端误以为本轮已连接（本轮结果由 bt_speaker 回调重新生成）
    if (s_last_result[0]) {
        ESP_LOGI(TAG, "作废上一轮缓存结果: %s", s_last_result);
        s_last_result[0] = '\0';
        s_resend_left = 0;
        bt_result_nvs_clear();
    }
    bt_speaker_user_connect();
    return ESP_OK;
}

// bt_speaker_disconnect: 断开（保留配对记录）
static esp_err_t cmd_bt_speaker_disconnect(cJSON *json)
{
    (void)json;
    ESP_LOGI(TAG, "收到断开蓝牙音箱指令");
    bt_speaker_user_disconnect();
    return ESP_OK;
}

void register_bt_speaker_commands(void)
{
    bt_speaker_set_result_cb(on_bt_result);

    bt_result_nvs_load();  // 恢复上次重启前未送达的连接结果

    s_resend_timer = xTimerCreate("bt_resend", pdMS_TO_TICKS(3000), pdTRUE, NULL, bt_result_resend_cb);
    if (s_resend_timer) xTimerStart(s_resend_timer, 0);

    extern void command_registry_add(command_entry_t *entry);
    static command_entry_t cmd_connect_entry = {
        .type = "instruct", .command_id = "bt_speaker_connect",
        .handler = cmd_bt_speaker_connect, .description = "连接蓝牙音箱",
        /* 蓝牙连接会挤压 WiFi（实测 S31 上能把 WiFi 挤瘫），且断开后需重连
           → 可信档；连接期间独占音频输出链路，标 audio 资源 */
        .cap = CMD_CAP_TRUSTED, .data_kind = CMD_DATA_STRING,
        .resource = CMD_RES_AUDIO
    };
    static command_entry_t cmd_disconnect_entry = {
        .type = "instruct", .command_id = "bt_speaker_disconnect",
        .handler = cmd_bt_speaker_disconnect, .description = "断开蓝牙音箱",
        /* 断开是恢复本地 I2S 输出的安全方向操作，常规档 */
        .cap = CMD_CAP_STANDARD, .data_kind = CMD_DATA_NONE
    };
    command_registry_add(&cmd_connect_entry);
    command_registry_add(&cmd_disconnect_entry);
    ESP_LOGI(TAG, "蓝牙音箱指令注册完成");
}
