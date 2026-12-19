/*
 * net_bench_commands.c - 纯下行吞吐测速指令（联调/诊断用）
 *
 * 背景：设备侧要判断"不走 SD、直接边下边播"是否可行，先得知道 WS 下行
 * 到底能跑多快。旧结论被 SD 写入（3~6KB/s）掩盖了真实网络能力，所以这里做
 * 一条只统计收到的字节数、不写盘/不解码/不出声的通路。
 *
 * 协议：
 *   instruct net_bench, data = {"secs": 10}
 *   固件开启计数 → 服务端持续推二进制帧 → 到点回：
 *   device_state_result data = "net_bench=ok;bytes=N;frames=M;ms=T;kb_s=V"
 *
 * 注意：handler 跑在 WebSocket 事件任务里，绝不能在这里 sleep/等待，
 * 否则收包会停摆；结束判定交给一次性 esp_timer。
 */
#include <stdio.h>
#include <string.h>

#include "cJSON.h"
#include "esp_crt_bundle.h"
#include "esp_err.h"
#include "esp_heap_caps.h"
#include "esp_http_client.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

#include "commands/command_registry.h"

static const char *TAG = "cmd_net_bench";

/* websocket.c 里的计数实现（纯下行测速状态） */
extern void net_bench_start(uint32_t secs);
extern void net_bench_stop(uint32_t *bytes, uint32_t *frames, uint32_t *ms);

static esp_timer_handle_t s_finish_timer = NULL;

static void reply_state(const char *data)
{
    extern esp_err_t websocket_send_text(const char *text);

    cJSON *root = cJSON_CreateObject();
    if (!root) return;
    cJSON_AddStringToObject(root, "type", "instruct");
    cJSON_AddStringToObject(root, "command_id", "device_state_result");
    cJSON_AddStringToObject(root, "data", data);
    char *out = cJSON_PrintUnformatted(root);
    if (out) {
        websocket_send_text(out);
        cJSON_free(out);
    }
    cJSON_Delete(root);
}

static void finish_cb(void *arg)
{
    (void)arg;
    uint32_t bytes = 0, frames = 0, ms = 0;
    net_bench_stop(&bytes, &frames, &ms);

    char msg[160];
    unsigned kb_s = ms ? (unsigned)(((uint64_t)bytes * 1000) / ms / 1024) : 0;
    snprintf(msg, sizeof(msg), "net_bench=ok;bytes=%u;frames=%u;ms=%u;kb_s=%u",
             (unsigned)bytes, (unsigned)frames, (unsigned)ms, kb_s);
    ESP_LOGI(TAG, "%s", msg);
    reply_state(msg);
}

static esp_err_t cmd_net_bench(cJSON *json)
{
    uint32_t secs = 10;
    bool freeze_ui = false;
    cJSON *data = cJSON_GetObjectItem(json, "data");
    if (cJSON_IsObject(data)) {
        cJSON *s = cJSON_GetObjectItem(data, "secs");
        if (cJSON_IsNumber(s) && s->valueint > 0) {
            secs = (uint32_t)s->valueint;
        }
        cJSON *f = cJSON_GetObjectItem(data, "freeze_ui");
        freeze_ui = cJSON_IsNumber(f) ? (f->valueint != 0) : cJSON_IsTrue(f);
    }
    if (secs < 1)  secs = 1;
    if (secs > 60) secs = 60;

    if (s_finish_timer == NULL) {
        const esp_timer_create_args_t args = {
            .callback = finish_cb,
            .name = "net_bench",
        };
        if (esp_timer_create(&args, &s_finish_timer) != ESP_OK || s_finish_timer == NULL) {
            ESP_LOGE(TAG, "创建测速定时器失败");
            return ESP_FAIL;
        }
    }

    net_bench_start(secs);
    esp_timer_stop(s_finish_timer);
    esp_timer_start_once(s_finish_timer, (uint64_t)secs * 1000000ULL);
    /* ps=0：测速期间关掉 WiFi 省电（待机时固件是 MIN_MODEM，窄唤醒窗口会明显压吞吐，
       实测 RSSI -83dBm 下尤其明显）。测完由界面/服务端恢复，不改变长期行为。 */
    cJSON *ps_item = cJSON_GetObjectItem(data, "ps");
    if (cJSON_IsNumber(ps_item) && ps_item->valueint == 0) {
        extern void wifi_set_power_save(bool enable);
        wifi_set_power_save(false);
        ESP_LOGI(TAG, "测速期间关闭 WiFi 省电（WIFI_PS_NONE）");
    }
    /* 实测桌面在持续刷新（单帧 68~70ms，LVGL 任务基本吃满 CPU）时，WS 收包只有
       ~17KB/s。视频播放期间固件本来就会暂停刷新定时器，所以测网络天花板时要能
       复现那个状态：freeze_ui=1 用同一套 paint_hold 暂停刷新，测完自动恢复。 */
    if (freeze_ui) {
        extern void eeui_port_paint_hold(uint32_t ms);
        eeui_port_paint_hold(secs * 1000 + 800);
    }
    ESP_LOGI(TAG, "开始纯下行测速：%u 秒（freeze_ui=%d）", (unsigned)secs, (int)freeze_ui);
    return ESP_OK;
}

/* ── http_bench：HTTP 纯下载测速 ────────────────────────────────
 * 与 sd_download 的区别：读完直接丢弃，不 fopen/fwrite，用来把"HTTP 下载能力"
 * 和"SD 写入能力"彻底分开。之前 sd_download 只有 2.5~3.6KB/s，全被写卡吃掉了。
 *
 * 协议：instruct http_bench, data = {"url":"http://...","secs":10}
 * 回复：http_bench=ok;bytes=N;ms=T;kb_s=V;st=200
 */
typedef struct {
    char url[320];
    uint32_t secs;
    uint32_t buf_len;   // 单次 read 的块大小（默认 4096；大块读用来排除小块开销）
} http_bench_job_t;

static void http_bench_task(void *arg)
{
    http_bench_job_t *job = (http_bench_job_t *)arg;
    char msg[200];
    uint32_t total = 0;
    int http_status = -1;
    int64_t t0 = esp_timer_get_time();
    int64_t limit_us = (int64_t)job->secs * 1000000;

    esp_http_client_config_t cfg = {0};
    cfg.url = job->url;
    cfg.timeout_ms = 20000;
    cfg.keep_alive_enable = false;
    cfg.buffer_size = 4096;
    cfg.crt_bundle_attach = esp_crt_bundle_attach;

    esp_http_client_handle_t client = esp_http_client_init(&cfg);
    if (client) {
        if (esp_http_client_open(client, 0) == ESP_OK) {
            esp_http_client_fetch_headers(client);
            http_status = esp_http_client_get_status_code(client);
            if (http_status == 200) {
                char *buf = malloc(job->buf_len);
                if (buf) {
                    while ((esp_timer_get_time() - t0) < limit_us) {
                        int n = esp_http_client_read(client, buf, (int)job->buf_len);
                        if (n <= 0) break;
                        total += (uint32_t)n;   // 只计数，内容直接丢弃
                    }
                    free(buf);
                }
            }
        }
        esp_http_client_close(client);
        esp_http_client_cleanup(client);
    }

    uint32_t ms = (uint32_t)((esp_timer_get_time() - t0) / 1000);
    unsigned kb_s = ms ? (unsigned)(((uint64_t)total * 1000) / ms / 1024) : 0;
    snprintf(msg, sizeof(msg), "http_bench=ok;bytes=%u;ms=%u;kb_s=%u;st=%d",
             (unsigned)total, (unsigned)ms, kb_s, http_status);
    ESP_LOGI(TAG, "%s", msg);
    reply_state(msg);

    free(job);
    vTaskDelete(NULL);
}

static esp_err_t cmd_http_bench(cJSON *json)
{
    cJSON *data = cJSON_GetObjectItem(json, "data");
    if (cJSON_IsString(data) && data->valuestring) {
        data = cJSON_Parse(data->valuestring);   // 兼容 data 传 JSON 字符串
        if (!data) {
            reply_state("http_bench=error:invalid json");
            return ESP_OK;
        }
    }
    cJSON *u = cJSON_GetObjectItem(data, "url");
    cJSON *s = cJSON_GetObjectItem(data, "secs");
    cJSON *b = cJSON_GetObjectItem(data, "buf");
    const char *url = (u && cJSON_IsString(u)) ? u->valuestring : "";
    uint32_t secs = (s && cJSON_IsNumber(s) && s->valueint > 0) ? (uint32_t)s->valueint : 10;
    uint32_t buf_len = (b && cJSON_IsNumber(b) && b->valueint >= 1024) ? (uint32_t)b->valueint : 4096;
    if (secs > 30) secs = 30;
    if (buf_len > 16384) buf_len = 16384;

    if (!url[0]) {
        reply_state("http_bench=error:no url");
        return ESP_OK;
    }
    http_bench_job_t *job = calloc(1, sizeof(*job));
    if (!job) {
        reply_state("http_bench=error:no mem");
        return ESP_OK;
    }
    snprintf(job->url, sizeof(job->url), "%s", url);
    job->secs = secs;
    job->buf_len = buf_len;

    /* 放到独立任务：读循环要占几秒，绝不能堵在 WebSocket 事件任务里 */
    if (xTaskCreate(http_bench_task, "http_bench", 6144, job, 4, NULL) != pdPASS) {
        free(job);
        reply_state("http_bench=error:task");
    }
    return ESP_OK;
}

/* ── net_info：链路实况（用来判断瓶颈在网络还是设备）────────────
 * 回复：net_info=ok;ps=0;rssi=-52;ch=6;b=1;g=1;n=1;ax=0;ip=192.168.1.9;heap=...
 */
static esp_err_t cmd_net_info(cJSON *json)
{
    (void)json;
    char msg[260];
    wifi_ps_type_t ps = WIFI_PS_MIN_MODEM;
    esp_wifi_get_ps(&ps);

    wifi_ap_record_t ap = {0};
    int rssi = 0, ch = 0;
    unsigned b = 0, g = 0, n = 0, ax = 0;
    if (esp_wifi_sta_get_ap_info(&ap) == ESP_OK) {
        rssi = ap.rssi;
        ch = ap.primary;
        b = ap.phy_11b; g = ap.phy_11g; n = ap.phy_11n; ax = ap.phy_11ax;
    }

    char ip[20] = "";
    esp_netif_t *netif = esp_netif_get_handle_from_ifkey("WIFI_STA_DEF");
    if (netif) {
        esp_netif_ip_info_t ip_info;
        if (esp_netif_get_ip_info(netif, &ip_info) == ESP_OK) {
            snprintf(ip, sizeof(ip), IPSTR, IP2STR(&ip_info.ip));
        }
    }

    snprintf(msg, sizeof(msg),
             "net_info=ok;ps=%d;rssi=%d;ch=%d;b=%u;g=%u;n=%u;ax=%u;ip=%s;"
             "heap=%u;heap_min=%u;psram=%u",
             (int)ps, rssi, ch, b, g, n, ax, ip,
             (unsigned)esp_get_free_heap_size(),
             (unsigned)esp_get_minimum_free_heap_size(),
             (unsigned)heap_caps_get_free_size(MALLOC_CAP_SPIRAM));
    ESP_LOGI(TAG, "%s", msg);
    reply_state(msg);
    return ESP_OK;
}

void register_net_bench_commands(void)
{
    extern void command_registry_add(command_entry_t *entry);

    /* 只影响接收计数，不碰文件、不碰音频；给可信档即可 */
    static command_entry_t cmd_net_bench_entry = {
        .type = "instruct", .command_id = "net_bench",
        .handler = cmd_net_bench, .description = "纯下行吞吐测速（不写盘/不解码）",
        .cap = CMD_CAP_TRUSTED, .data_kind = CMD_DATA_JSON
    };
    static command_entry_t cmd_http_bench_entry = {
        .type = "instruct", .command_id = "http_bench",
        .handler = cmd_http_bench, .description = "HTTP 纯下载测速（读完丢弃，不落 SD）",
        .cap = CMD_CAP_READONLY, .data_kind = CMD_DATA_JSON
    };
    static command_entry_t cmd_net_info_entry = {
        .type = "instruct", .command_id = "net_info",
        .handler = cmd_net_info, .description = "WiFi 链路实况（PS/RSSI/信道/PHY/堆）",
        .cap = CMD_CAP_READONLY, .data_kind = CMD_DATA_NONE
    };
    command_registry_add(&cmd_net_bench_entry);
    command_registry_add(&cmd_http_bench_entry);
    command_registry_add(&cmd_net_info_entry);
}
