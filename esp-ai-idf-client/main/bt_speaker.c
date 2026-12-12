/**
 * bt_speaker.c - 蓝牙音箱输出（A2DP Source）
 *
 * 参考 IDF a2dp_source 示例实现，做三点适配：
 * 1. 音频源不是 I2S 麦克风，而是 audio.c spk_task 的 16k/16bit/mono PCM 环形缓冲；
 *    A2DP 数据回调里线性插值重采样到协商采样率（优先 48k 立体声）。
 * 2. 配对交互全自动：回连 NVS 记录 → 失败则 inquiry 扫描选 RSSI 最强者，
 *    结果通过 result_cb 上报（websocket → 服务器 → TTS 播报）。
 * 3. 蓝牙栈懒初始化（首次连接才开），S31 的 AP 配网不依赖蓝牙；
 *    初始化后常驻（反复 deinit/init Bluedroid 崩溃风险高，内存代价可接受）。
 */
#include "bt_speaker.h"
#include "config.h"

#include "soc/soc_caps.h"
#if SOC_BT_CLASSIC_SUPPORTED && defined(CONFIG_BT_BLUEDROID_ENABLED)

#include <string.h>

#include "esp_bt.h"
#include "esp_coexist.h"
#include "esp_bt_device.h"
#include "esp_bt_main.h"
#include "esp_gap_bt_api.h"
#include "esp_a2dp_api.h"
#include "esp_avrc_api.h"
#include "esp_check.h"
#include "esp_log.h"
#include "esp_heap_caps.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/timers.h"
#include "freertos/queue.h"
#include "nvs.h"
#include "freertos/ringbuf.h"

#define TAG "bt_spk"

#define BT_SPK_DEV_NAME    "小明同学"
#define NVS_NAMESPACE      "btspk"
#define INQUIRY_TIMEOUT_S  8            // 扫描时长（秒）
#define CONNECT_TIMEOUT_HB 8            // 回连超时（心跳数，1 心跳 = 1 秒）
#define RINGBUF_BYTES      (48 * 1024)  // 16k mono ≈ 1.5 秒音频

/* ==================== 状态定义 ==================== */
enum {
    APP_AV_STATE_IDLE = 0,
    APP_AV_STATE_DISCOVERING,
    APP_AV_STATE_CONNECTING,
    APP_AV_STATE_CONNECTED,
    APP_AV_STATE_DISCONNECTING,
};

enum {
    APP_AV_MEDIA_STATE_IDLE = 0,
    APP_AV_MEDIA_STATE_STARTING,
    APP_AV_MEDIA_STATE_STARTED,
    APP_AV_MEDIA_STATE_SUSPENDED,  // 空闲挂起：暂停 A2DP 流，把射频让给 WiFi
};

/* 工作队列事件（Bluedroid 回调不直接调 API，统一派发到 bt 任务） */
enum {
    BT_SPK_EVT_STACK_UP = 0,     // 栈使能完成：注册 profile，开始回连/扫描
    BT_SPK_EVT_GAP_DISC_RES,     // inquiry 发现设备
    BT_SPK_EVT_GAP_DISC_STATE,   // inquiry 结束
    BT_SPK_EVT_A2D_EVT,          // A2DP 事件（payload = a2d_wrap_t）
    BT_SPK_EVT_AVRC_EVT,         // AVRCP 事件（payload = avrc_wrap_t）
    BT_SPK_EVT_HEART_BEAT,
    BT_SPK_EVT_RESUME,           // 空闲挂起后有新音频：恢复媒体流
    BT_SPK_EVT_USER_CONNECT,     // 用户指令：连接
    BT_SPK_EVT_USER_DISCONNECT,  // 用户指令：断开
};

typedef struct {
    uint16_t event;
    void *param;
    uint16_t param_size;
} work_msg_t;

typedef struct { uint16_t event; esp_a2d_cb_param_t p; } a2d_wrap_t;
typedef struct { uint16_t event; esp_avrc_ct_cb_param_t p; } avrc_wrap_t;

/* 扫描候选设备 */
#define CAND_MAX 8
typedef struct {
    esp_bd_addr_t bda;
    int8_t rssi;
    char name[33];
} cand_t;

/* ==================== 静态状态 ==================== */
static bool s_stack_up = false;                 // Bluedroid 已初始化
static volatile int s_av_state = APP_AV_STATE_IDLE;
static volatile int s_media_state = APP_AV_MEDIA_STATE_IDLE;
static volatile bool s_route_active = false;    // audio.c 分流开关
static esp_bd_addr_t s_peer_bda;
static char s_peer_name[33];

static cand_t s_cands[CAND_MAX];
static int s_cand_cnt = 0;
static bool s_reconnect_attempt = false;        // 当前是否处于回连阶段
static int s_connecting_hb = 0;                 // CONNECTING 状态心跳计数（超时用）
static bool s_result_reported = false;          // 本次连接尝试是否已上报结果
static volatile TickType_t s_last_push_ticks = 0;  // 最近一次有音频推入的时刻
static int s_silence_hb = 0;                    // 连续空闲心跳数
#define BT_SPK_SUSPEND_AFTER_HB 5               // 空闲 5 秒后挂起媒体流
#define BT_SPK_IDLE_DROP_AFTER_MS (20 * 1000)   // 空闲 20 秒【且 WS 心跳饿死】才断链（智能让路）
static volatile bool s_start_req = false;       // 已投递启动/恢复请求（防 push_pcm 重入刷队列）

extern bool websocket_link_fresh(void);         // WS 链路真活着（20 秒内收到过服务端数据）

static TimerHandle_t s_hb_timer = NULL;
static QueueHandle_t s_workq = NULL;
static bt_speaker_result_fn s_result_cb = NULL;

/* PCM 环形缓冲（16k mono）+ 分块重采样器 */
static RingbufHandle_t s_ring = NULL;
static int16_t s_srcbuf[512];
static int s_src_len = 0, s_src_idx = 0;
static int16_t s_prev = 0, s_cur = 0;
static uint32_t s_frac = 0;                     // Q16 小数位
static uint32_t s_step_q16 = 21845;             // 16000/48000 * 65536
static int s_negot_ch = 2;                      // 协商声道数

/* ==================== 工具 ==================== */
static void report(const char *status, const char *name)
{
    ESP_LOGI(TAG, "结果上报: %s (%s)", status, name ? name : "");
    if (s_result_cb) s_result_cb(status, name ? name : "");
}

static void cand_reset(void) { s_cand_cnt = 0; }

static void cand_add(const esp_bd_addr_t bda, int8_t rssi, const char *name)
{
    for (int i = 0; i < s_cand_cnt; i++) {  // 已记录的只更新 RSSI
        if (memcmp(s_cands[i].bda, bda, sizeof(esp_bd_addr_t)) == 0) {
            if (rssi > s_cands[i].rssi) s_cands[i].rssi = rssi;
            return;
        }
    }
    if (s_cand_cnt >= CAND_MAX) {           // 挤掉 RSSI 最弱的
        int weakest = 0;
        for (int i = 1; i < s_cand_cnt; i++)
            if (s_cands[i].rssi < s_cands[weakest].rssi) weakest = i;
        if (rssi <= s_cands[weakest].rssi) return;
        s_cand_cnt--;
        s_cands[weakest] = s_cands[s_cand_cnt];
    }
    cand_t *c = &s_cands[s_cand_cnt++];
    memcpy(c->bda, bda, sizeof(esp_bd_addr_t));
    c->rssi = rssi;
    strlcpy(c->name, name ? name : "", sizeof(c->name));
}

static const cand_t *cand_best(void)
{
    const cand_t *best = NULL;
    for (int i = 0; i < s_cand_cnt; i++) {
        if (!best || s_cands[i].rssi > best->rssi) best = &s_cands[i];
    }
    return best;
}

/* ==================== 工作队列 ==================== */
static bool work_post(uint16_t event, const void *param, uint16_t param_size)
{
    work_msg_t *msg = malloc(sizeof(work_msg_t));
    if (!msg) return false;
    msg->event = event;
    if (param && param_size) {
        msg->param = malloc(param_size);
        if (!msg->param) { free(msg); return false; }
        memcpy(msg->param, param, param_size);
        msg->param_size = param_size;
    } else {
        msg->param = NULL;
        msg->param_size = 0;
    }
    if (xQueueSend(s_workq, &msg, 0) != pdTRUE) {
        free(msg->param);
        free(msg);
        return false;
    }
    return true;
}

/* ==================== NVS 配对记录 ==================== */
static bool s_have_record = false;  // NVS 里有配对记录（回连优先）

static void load_remembered(void)
{
    nvs_handle_t h;
    if (nvs_open(NVS_NAMESPACE, NVS_READONLY, &h) != ESP_OK) return;
    size_t len = sizeof(esp_bd_addr_t);
    if (nvs_get_blob(h, "mac", s_peer_bda, &len) == ESP_OK && len == sizeof(esp_bd_addr_t)) {
        char name[33] = {0};
        size_t nlen = sizeof(name);
        if (nvs_get_str(h, "name", name, &nlen) == ESP_OK) {
            strlcpy(s_peer_name, name, sizeof(s_peer_name));
        } else {
            s_peer_name[0] = '\0';
        }
        s_have_record = true;
        ESP_LOGI(TAG, "配对记录: %s", s_peer_name[0] ? s_peer_name : "(未知名)");
    }
    nvs_close(h);
}

static void save_remembered(const esp_bd_addr_t bda, const char *name)
{
    nvs_handle_t h;
    if (nvs_open(NVS_NAMESPACE, NVS_READWRITE, &h) != ESP_OK) return;
    nvs_set_blob(h, "mac", bda, sizeof(esp_bd_addr_t));
    nvs_set_str(h, "name", name ? name : "");
    nvs_commit(h);
    nvs_close(h);
    ESP_LOGI(TAG, "已保存配对记录: %s", name ? name : "");
}

/* ==================== 连接流程 ==================== */
static void start_discovery(void);
static esp_err_t bt_stack_start(void);
static void start_connect(const esp_bd_addr_t bda)
{
    memcpy(s_peer_bda, bda, sizeof(esp_bd_addr_t));
    s_av_state = APP_AV_STATE_CONNECTING;
    s_connecting_hb = 0;
    esp_a2d_source_connect(s_peer_bda);
}

static void start_discovery(void)
{
    ESP_LOGI(TAG, "开始扫描附近蓝牙音箱（%d 秒）...", INQUIRY_TIMEOUT_S);
    cand_reset();
    s_reconnect_attempt = false;
    s_av_state = APP_AV_STATE_DISCOVERING;
    esp_bt_gap_start_discovery(ESP_BT_INQ_MODE_GENERAL_INQUIRY, INQUIRY_TIMEOUT_S, 0);
}

static void try_connect_flow(void)
{
    s_result_reported = false;
    if (s_have_record) {
        ESP_LOGI(TAG, "尝试回连: %s", s_peer_name[0] ? s_peer_name : "(未知名)");
        s_reconnect_attempt = true;
        // 若上一轮扫描还在跑，先取消：inquiry 与连接抢射频会拖慢建连，
        // 迟到的扫描停止事件由 on_gap_disc_state 的过期保护兜底
        esp_bt_gap_cancel_discovery();
        start_connect(s_peer_bda);
    } else {
        start_discovery();
    }
}

/* ==================== 媒体流：重采样 + 数据回调 ==================== */
static void resampler_reset(void)
{
    s_src_len = s_src_idx = 0;
    s_prev = s_cur = 0;
    s_frac = 0;
}

static int16_t src_next(void)
{
    if (s_src_idx >= s_src_len) {
        size_t size = 0;
        void *item = xRingbufferReceiveUpTo(s_ring, &size, 0, sizeof(s_srcbuf));
        if (item && size) {
            s_src_len = (int)(size / sizeof(int16_t));
            memcpy(s_srcbuf, item, s_src_len * sizeof(int16_t));
            vRingbufferReturnItem(s_ring, item);
        } else {
            s_src_len = 0;
        }
        s_src_idx = 0;
    }
    if (s_src_idx >= s_src_len) return s_cur;  // 断流：沿用上一值
    return s_srcbuf[s_src_idx++];
}

/* A2DP 栈按协商格式拉取 PCM：栈内部完成 SBC 编码 */
static int32_t bt_speaker_data_cb(uint8_t *data, int32_t len)
{
    if (!data || len <= 0) return 0;
    int16_t *out = (int16_t *)data;
    int frames = len / (2 * s_negot_ch);
    for (int f = 0; f < frames; f++) {
        s_frac += s_step_q16;
        while (s_frac >= 65536) {
            s_prev = s_cur;
            s_cur = src_next();
            s_frac -= 65536;
        }
        int32_t interp = s_prev + (int32_t)(((int32_t)(s_cur - s_prev) * (int32_t)s_frac) >> 16);
        if (s_negot_ch == 2) {
            out[2 * f] = (int16_t)interp;
            out[2 * f + 1] = (int16_t)interp;
        } else {
            out[f] = (int16_t)interp;
        }
    }
    return len;
}

/* ==================== SBC 能力协商 ==================== */
static void pick_mcc(const esp_a2d_mcc_t *caps, esp_a2d_mcc_t *pref)
{
    const esp_a2d_cie_sbc_t *c = &caps->cie.sbc_info;
    esp_a2d_cie_sbc_t *p = &pref->cie.sbc_info;
    memset(pref, 0, sizeof(*pref));
    pref->type = ESP_A2D_MCT_SBC;

    // 采样率：优先 48k → 44.1k → 16k
    if (c->samp_freq & ESP_A2D_SBC_CIE_SF_48K) {
        p->samp_freq = ESP_A2D_SBC_CIE_SF_48K;
        s_step_q16 = (uint32_t)(16000.0 / 48000.0 * 65536.0);
    } else if (c->samp_freq & ESP_A2D_SBC_CIE_SF_44K) {
        p->samp_freq = ESP_A2D_SBC_CIE_SF_44K;
        s_step_q16 = (uint32_t)(16000.0 / 44100.0 * 65536.0);
    } else {
        p->samp_freq = ESP_A2D_SBC_CIE_SF_16K;
        s_step_q16 = 65536;
    }

    // 声道：优先联合立体声，其次单声道
    if (c->ch_mode & (ESP_A2D_SBC_CIE_CH_MODE_JOINT_STEREO | ESP_A2D_SBC_CIE_CH_MODE_STEREO)) {
        p->ch_mode = ESP_A2D_SBC_CIE_CH_MODE_JOINT_STEREO;
        s_negot_ch = 2;
    } else {
        p->ch_mode = ESP_A2D_SBC_CIE_CH_MODE_MONO;
        s_negot_ch = 1;
    }

    p->block_len = (c->block_len & ESP_A2D_SBC_CIE_BLOCK_LEN_16)
                       ? ESP_A2D_SBC_CIE_BLOCK_LEN_16 : ESP_A2D_SBC_CIE_BLOCK_LEN_8;
    p->num_subbands = (c->num_subbands & ESP_A2D_SBC_CIE_NUM_SUBBANDS_8)
                          ? ESP_A2D_SBC_CIE_NUM_SUBBANDS_8 : ESP_A2D_SBC_CIE_NUM_SUBBANDS_4;
    p->alloc_mthd = (c->alloc_mthd & ESP_A2D_SBC_CIE_ALLOC_MTHD_LOUDNESS)
                        ? ESP_A2D_SBC_CIE_ALLOC_MTHD_LOUDNESS : ESP_A2D_SBC_CIE_ALLOC_MTHD_SNR;
    p->min_bitpool = c->min_bitpool ? c->min_bitpool : 2;
    p->max_bitpool = c->max_bitpool ? c->max_bitpool : 53;
    if (p->min_bitpool > p->max_bitpool) p->min_bitpool = p->max_bitpool;

    ESP_LOGI(TAG, "协商编解码: 采样率掩码 0x%x, 声道 %d, bitpool %d-%d",
             c->samp_freq, s_negot_ch, p->min_bitpool, p->max_bitpool);
    resampler_reset();
}

/* ==================== 事件处理（bt 任务上下文） ==================== */
static void on_gap_disc_res(const esp_bt_gap_cb_param_t *param)
{
    uint32_t cod = 0;
    int8_t rssi = -128;
    uint8_t *eir = NULL;
    char name[33] = {0};
    for (int i = 0; i < param->disc_res.num_prop; i++) {
        const esp_bt_gap_dev_prop_t *p = &param->disc_res.prop[i];
        switch (p->type) {
        case ESP_BT_GAP_DEV_PROP_COD: cod = *(uint32_t *)p->val; break;
        case ESP_BT_GAP_DEV_PROP_RSSI: rssi = *(int8_t *)p->val; break;
        case ESP_BT_GAP_DEV_PROP_EIR: eir = (uint8_t *)p->val; break;
        default: break;
        }
    }
    // 只要"渲染/音频输出"类设备（音箱、耳机）
    if (!esp_bt_gap_is_valid_cod(cod) ||
        !(esp_bt_gap_get_cod_srvc(cod) & ESP_BT_COD_SRVC_RENDERING)) return;
    if (eir) {
        uint8_t len = 0;
        uint8_t *p = esp_bt_gap_resolve_eir_data(eir, ESP_BT_EIR_TYPE_CMPL_LOCAL_NAME, &len);
        if (!p) p = esp_bt_gap_resolve_eir_data(eir, ESP_BT_EIR_TYPE_SHORT_LOCAL_NAME, &len);
        if (p && len) {
            if (len > 32) len = 32;
            memcpy(name, p, len);
            name[len] = '\0';
        }
    }
    ESP_LOGI(TAG, "发现音频设备: %s RSSI %d", name[0] ? name : "(未知名)", rssi);
    cand_add(param->disc_res.bda, rssi, name);
}

static void on_gap_disc_state(bool stopped)
{
    if (!stopped) return;
    // 过期扫描结果保护：try_connect_flow 的回连不打断进行中的 inquiry，
    // 扫描停止事件可能迟到，此时状态已被回连推进到 CONNECTING 甚至 CONNECTED，
    // 绝不能让这条过期事件覆盖当前状态（曾导致已连接被重置为 IDLE，
    // 空闲挂起机制因此永远不触发，静默流持续抢占射频把 WebSocket 拖断）
    if (s_av_state == APP_AV_STATE_CONNECTING || s_av_state == APP_AV_STATE_CONNECTED) {
        ESP_LOGI(TAG, "扫描结束（结果已过期，忽略）");
        return;
    }
    ESP_LOGI(TAG, "扫描结束，候选 %d 个", s_cand_cnt);
    const cand_t *best = cand_best();
    if (!best) {
        if (!s_result_reported) {
            s_result_reported = true;
            report("not_found", "");
        }
        s_av_state = APP_AV_STATE_IDLE;
        return;
    }
    ESP_LOGI(TAG, "连接信号最强: %s (RSSI %d)", best->name[0] ? best->name : "(未知名)", best->rssi);
    strlcpy(s_peer_name, best->name, sizeof(s_peer_name));
    s_reconnect_attempt = false;
    start_connect(best->bda);
}

static void handle_a2d_evt(uint16_t event, const esp_a2d_cb_param_t *a2d)
{
    switch (event) {
    case ESP_A2D_CONNECTION_STATE_EVT:
        if (a2d->conn_stat.state == ESP_A2D_CONNECTION_STATE_CONNECTED) {
            ESP_LOGI(TAG, "A2DP 已连接: %s", s_peer_name);
            s_av_state = APP_AV_STATE_CONNECTED;
            s_media_state = APP_AV_MEDIA_STATE_IDLE;
            s_route_active = true;
            resampler_reset();
            // 空闲断链计时起点：从连上开始算 20 秒无音频就断链
            s_last_push_ticks = xTaskGetTickCount();
            // 蓝牙链路建立：强制 WiFi 退出 modem sleep（NONE 常醒）。
            // MIN_MODEM 窄唤醒窗口 + 经典蓝牙抢射频 = WiFi 必瘫；
            // WiFi 常醒 + 共存偏好 PREFER_WIFI 才有机会共存
            wifi_set_power_save(false);
            // 内部堆水位：S31 经典蓝牙栈吃几十 KB 内部 RAM，WiFi 帧/TLS 握手
            // 全靠内部 DRAM（m f null = WiFi malloc frame null），水位过低会
            // 造成"看起来像射频挤瘫"的假象。必须在连接瞬间记录基线
            ESP_LOGW(TAG, "ACL已连接 内部堆: free=%u min=%u largest=%u",
                     (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT),
                     (unsigned)heap_caps_get_minimum_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT),
                     (unsigned)heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT));
            save_remembered(s_peer_bda, s_peer_name);
            if (!s_result_reported) {
                s_result_reported = true;
                report(s_reconnect_attempt ? "reconnected" : "connected", s_peer_name);
            }
        } else if (a2d->conn_stat.state == ESP_A2D_CONNECTION_STATE_DISCONNECTED) {
            ESP_LOGW(TAG, "A2DP 断开 (state=%d)", s_av_state);
            s_route_active = false;
            s_media_state = APP_AV_MEDIA_STATE_IDLE;
            s_start_req = false;
            if (s_av_state == APP_AV_STATE_CONNECTING) {
                if (s_reconnect_attempt && !s_result_reported) {
                    // 回连失败 → 自动转扫描配对
                    ESP_LOGI(TAG, "回连失败，转为扫描配对");
                    start_discovery();
                } else if (!s_result_reported) {
                    s_result_reported = true;
                    s_av_state = APP_AV_STATE_IDLE;
                    report("error", "连接失败");
                } else {
                    s_av_state = APP_AV_STATE_IDLE;
                }
            } else {
                s_av_state = APP_AV_STATE_IDLE;
                // 播放中音箱断开：蓝牙侧自动静音（route_active=false 走回本地 I2S）
            }
        }
        break;
    case ESP_A2D_REPORT_SNK_CODEC_CAPS_EVT:
        if (a2d->a2d_report_snk_codec_caps_stat.mcc.type == ESP_A2D_MCT_SBC) {
            esp_a2d_mcc_t pref;
            pick_mcc(&a2d->a2d_report_snk_codec_caps_stat.mcc, &pref);
            esp_a2d_source_set_pref_mcc(a2d->a2d_report_snk_codec_caps_stat.conn_hdl, &pref);
        }
        break;
    case ESP_A2D_MEDIA_CTRL_ACK_EVT:
        if (a2d->media_ctrl_stat.cmd == ESP_A2D_MEDIA_CTRL_CHECK_SRC_RDY &&
            a2d->media_ctrl_stat.status == ESP_A2D_MEDIA_CTRL_ACK_SUCCESS &&
            s_media_state == APP_AV_MEDIA_STATE_IDLE) {
            esp_a2d_media_ctrl(ESP_A2D_MEDIA_CTRL_START);
            s_media_state = APP_AV_MEDIA_STATE_STARTING;
        } else if (a2d->media_ctrl_stat.cmd == ESP_A2D_MEDIA_CTRL_START &&
                   a2d->media_ctrl_stat.status == ESP_A2D_MEDIA_CTRL_ACK_SUCCESS) {
            ESP_LOGI(TAG, "媒体流启动");
            s_media_state = APP_AV_MEDIA_STATE_STARTED;
            s_start_req = false;
        } else if (a2d->media_ctrl_stat.cmd == ESP_A2D_MEDIA_CTRL_SUSPEND &&
                   a2d->media_ctrl_stat.status == ESP_A2D_MEDIA_CTRL_ACK_SUCCESS) {
            ESP_LOGI(TAG, "媒体流挂起确认");
            if (s_media_state != APP_AV_MEDIA_STATE_SUSPENDED) {
                s_media_state = APP_AV_MEDIA_STATE_SUSPENDED;
            }
            s_start_req = false;
        }
        break;
    default:
        break;
    }
}

static void handle_avrc_evt(uint16_t event, const esp_avrc_ct_cb_param_t *rc)
{
    if (event == ESP_AVRC_CT_CONNECTION_STATE_EVT && rc->conn_stat.connected) {
        esp_avrc_ct_send_get_rn_capabilities_cmd(0);
    }
}

/* ==================== bt 任务 ==================== */
static void bt_task(void *arg)
{
    for (;;) {
        work_msg_t *msg;
        if (xQueueReceive(s_workq, &msg, portMAX_DELAY) != pdTRUE) continue;
        switch (msg->event) {
        case BT_SPK_EVT_GAP_DISC_RES:
            on_gap_disc_res((const esp_bt_gap_cb_param_t *)msg->param);
            break;
        case BT_SPK_EVT_GAP_DISC_STATE: {
            const esp_bt_gap_cb_param_t *p = (const esp_bt_gap_cb_param_t *)msg->param;
            on_gap_disc_state(p->disc_st_chg.state == ESP_BT_GAP_DISCOVERY_STOPPED);
            break;
        }
        case BT_SPK_EVT_A2D_EVT: {
            a2d_wrap_t *w = (a2d_wrap_t *)msg->param;
            handle_a2d_evt(w->event, &w->p);
            break;
        }
        case BT_SPK_EVT_AVRC_EVT: {
            avrc_wrap_t *w = (avrc_wrap_t *)msg->param;
            handle_avrc_evt(w->event, &w->p);
            break;
        }
        case BT_SPK_EVT_HEART_BEAT:
            if (s_av_state == APP_AV_STATE_CONNECTED && s_media_state == APP_AV_MEDIA_STATE_STARTED) {
                // 空闲检测：连续 5 秒无音频推入则挂起 A2DP 流（持续静默流会和 WiFi 抢射频，
                // 实测导致 WebSocket 每 15-30 秒断联重连、L2CAP 拥塞刷屏）
                if (xTaskGetTickCount() - s_last_push_ticks > pdMS_TO_TICKS(1000)) {
                    if (++s_silence_hb >= BT_SPK_SUSPEND_AFTER_HB) {
                        esp_a2d_media_ctrl(ESP_A2D_MEDIA_CTRL_SUSPEND);
                        s_media_state = APP_AV_MEDIA_STATE_SUSPENDED;
                        s_silence_hb = 0;
                        ESP_LOGI(TAG, "媒体流空闲挂起（让出射频给 WiFi）");
                    }
                } else {
                    s_silence_hb = 0;
                }
            } else if (s_av_state == APP_AV_STATE_CONNECTED &&
                       (s_media_state == APP_AV_MEDIA_STATE_SUSPENDED ||
                        s_media_state == APP_AV_MEDIA_STATE_IDLE) &&
                       xTaskGetTickCount() - s_last_push_ticks >
                           pdMS_TO_TICKS(BT_SPK_IDLE_DROP_AFTER_MS) &&
                       !websocket_link_fresh()) {
                // 智能让路：S31 经典蓝牙与 WiFi 无法共存（ACL 链路挂着时 WiFi
                // 延迟飙到 400ms/丢包，TLS 握手必死，WS 心跳 45 秒内饿死），
                // 实测只有彻底断开 ACL 才能还 WiFi 满血。
                // 但固定 20 秒断链体验差（连接后没音频就断，音箱显示"已断开"）——
                // 改为空闲 20 秒【且】WS 心跳已饿死（link 不新鲜=WiFi 被挤瘫）
                // 才断链。WS 健康时蓝牙一直挂着，仅断链保持配对与栈，
                // 下次 push_pcm 有音频时经 RESUME 自动回连（回连实测 2-6 秒）。
                ESP_LOGI(TAG, "蓝牙空闲且 WS 心跳饿死，断链让出射频（有音频自动回连）");
                s_av_state = APP_AV_STATE_DISCONNECTING;
                s_route_active = false;
                esp_a2d_source_disconnect(s_peer_bda);
                // 断链瞬间射频威胁即解除，不等 45 秒 keepalive 超时 + 假死监视器
                // 兜底（实测离线窗口被拖到 45~107 秒）：立即强制 WiFi 重新关联，
                // 把让路后的恢复时间从 ~107 秒压到 ~10 秒。配网模式/无凭据由
                // wifi_force_reconnect 内部自行守卫
                ESP_LOGI(TAG, "让路后主动重建 WiFi，缩短离线窗口");
                wifi_force_reconnect();
            } else if (s_av_state == APP_AV_STATE_CONNECTING &&
                       ++s_connecting_hb >= CONNECT_TIMEOUT_HB) {
                // 回连/直连超时：回连场景转扫描，扫描场景报错
                // 注意：CONNECTED && IDLE 时不再自动拉起媒体流——空闲静默流会
                // 和 WiFi 抢射频（实测连接后几秒内就把 WS 心跳打死）。媒体流
                // 只在 bt_speaker_push_pcm 有真实音频时经 RESUME 事件启动。
                ESP_LOGW(TAG, "连接超时");
                s_start_req = false;  // 回连失败清掉挂起的启动请求，避免卡死后续启动
                if (s_reconnect_attempt && !s_result_reported) {
                    s_reconnect_attempt = false;
                    start_discovery();
                } else if (!s_result_reported) {
                    s_result_reported = true;
                    s_av_state = APP_AV_STATE_IDLE;
                    report("error", "连接超时");
                }
            } else if (s_av_state == APP_AV_STATE_CONNECTED && s_start_req &&
                       s_media_state == APP_AV_MEDIA_STATE_IDLE &&
                       xTaskGetTickCount() - s_last_push_ticks < pdMS_TO_TICKS(3000)) {
                // 音频还在持续推入但启动请求没等到 ACK（上次 CHECK_SRC_RDY 失败
                // 或刚回连完等协商）：每秒重试，音频停止后自然放弃
                esp_a2d_media_ctrl(ESP_A2D_MEDIA_CTRL_CHECK_SRC_RDY);
            }
            break;
        case BT_SPK_EVT_RESUME:
            // 有真实音频要播：启动/恢复媒体流（经 CHECK_SRC_RDY → START 正常流程）。
            // IDLE = 连上后从未启动过流；SUSPENDED = 空闲挂起过
            if (s_av_state == APP_AV_STATE_CONNECTED && s_start_req &&
                (s_media_state == APP_AV_MEDIA_STATE_SUSPENDED ||
                 s_media_state == APP_AV_MEDIA_STATE_IDLE)) {
                ESP_LOGI(TAG, "启动/恢复媒体流（有音频）");
                s_media_state = APP_AV_MEDIA_STATE_IDLE;
                resampler_reset();
                esp_a2d_media_ctrl(ESP_A2D_MEDIA_CTRL_CHECK_SRC_RDY);
            } else if (s_av_state == APP_AV_STATE_IDLE && s_start_req && s_stack_up) {
                // 链路被空闲断链策略断开过：有音频了先回连，连上后由心跳拉起媒体流
                ESP_LOGI(TAG, "音频到达但链路已空闲断开，自动回连音箱");
                s_reconnect_attempt = false;
                start_connect(s_peer_bda);
            }
            break;
        case BT_SPK_EVT_USER_CONNECT:
            if (!s_stack_up) {
                ESP_LOGI(TAG, "蓝牙栈懒初始化开始...");
                if (bt_stack_start() != ESP_OK) {
                    s_result_reported = true;
                    report("error", "蓝牙启动失败");
                    break;
                }
            }
            if (s_av_state == APP_AV_STATE_CONNECTED) {
                report("reconnected", s_peer_name);
                break;
            }
            try_connect_flow();
            break;
        case BT_SPK_EVT_USER_DISCONNECT:
            if (s_av_state == APP_AV_STATE_CONNECTED) {
                s_av_state = APP_AV_STATE_DISCONNECTING;
                s_route_active = false;
                esp_a2d_media_ctrl(ESP_A2D_MEDIA_CTRL_SUSPEND);
                esp_a2d_source_disconnect(s_peer_bda);
            } else if (s_av_state != APP_AV_STATE_DISCONNECTING) {
                report("disconnected", s_peer_name);
            }
            break;
        default:
            break;
        }
        free(msg->param);
        free(msg);
    }
}

/* ==================== Bluedroid 回调（仅转发进队列） ==================== */
static void gap_cb(esp_bt_gap_cb_event_t event, esp_bt_gap_cb_param_t *param)
{
    switch (event) {
    case ESP_BT_GAP_DISC_RES_EVT:
        work_post(BT_SPK_EVT_GAP_DISC_RES, param, sizeof(*param));
        break;
    case ESP_BT_GAP_DISC_STATE_CHANGED_EVT:
        work_post(BT_SPK_EVT_GAP_DISC_STATE, param, sizeof(*param));
        break;
    case ESP_BT_GAP_PIN_REQ_EVT: {  // 老式 PIN 配对：自动回 0000
        esp_bt_pin_code_t pin = {'0', '0', '0', '0'};
        esp_bt_gap_pin_reply(param->pin_req.bda, true, 4, pin);
        break;
    }
    case ESP_BT_GAP_AUTH_CMPL_EVT:
        if (param->auth_cmpl.stat != ESP_BT_STATUS_SUCCESS)
            ESP_LOGW(TAG, "认证失败: %d", param->auth_cmpl.stat);
        break;
    default:
        break;
    }
}

static void a2d_cb(esp_a2d_cb_event_t event, esp_a2d_cb_param_t *param)
{
    a2d_wrap_t *w = malloc(sizeof(a2d_wrap_t));
    if (!w) return;
    w->event = event;
    if (param) memcpy(&w->p, param, sizeof(w->p));
    work_post(BT_SPK_EVT_A2D_EVT, w, sizeof(a2d_wrap_t));
    free(w);
}

static void avrc_cb(esp_avrc_ct_cb_event_t event, esp_avrc_ct_cb_param_t *param)
{
    avrc_wrap_t *w = malloc(sizeof(avrc_wrap_t));
    if (!w) return;
    w->event = event;
    if (param) memcpy(&w->p, param, sizeof(w->p));
    work_post(BT_SPK_EVT_AVRC_EVT, w, sizeof(avrc_wrap_t));
    free(w);
}

static void heart_beat(TimerHandle_t arg)
{
    (void)arg;
    work_post(BT_SPK_EVT_HEART_BEAT, NULL, 0);
}

/* ==================== 蓝牙栈初始化（懒加载，一次性） ==================== */
static esp_err_t bt_stack_start(void)
{
    if (s_stack_up) return ESP_OK;
    esp_err_t err;
    // 注意：BTDM 双模下禁止 esp_bt_controller_mem_release(ESP_BT_MODE_BLE)——
    // rw 架构的 EMS 内存池是 BLE+经典蓝牙共享的整块，预释放会导致 init 时
    // EMS malloc pool failed → 预编译库空指针崩溃重启（实测复现）

    esp_bt_controller_config_t bt_cfg = BT_CONTROLLER_INIT_CONFIG_DEFAULT();
    ESP_LOGI(TAG, "栈启动 0/6 内部堆: %u bytes, 最大块: %u bytes",
             (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL),
             (unsigned)heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL));
    ESP_LOGI(TAG, "栈启动 1/6 controller init...");
    err = esp_bt_controller_init(&bt_cfg);
    ESP_LOGI(TAG, "栈启动 1/6 controller init: %s", esp_err_to_name(err));
    ESP_RETURN_ON_ERROR(err, TAG, "controller init 失败");

    ESP_LOGI(TAG, "栈启动 2/6 controller enable (CLASSIC_BT)...");
    err = esp_bt_controller_enable(ESP_BT_MODE_CLASSIC_BT);
    ESP_LOGI(TAG, "栈启动 2/6 controller enable: %s", esp_err_to_name(err));
    ESP_RETURN_ON_ERROR(err, TAG, "controller enable 失败");

    ESP_LOGI(TAG, "栈启动 3/6 bluedroid init...");
    err = esp_bluedroid_init();
    ESP_LOGI(TAG, "栈启动 3/6 bluedroid init: %s", esp_err_to_name(err));
    ESP_RETURN_ON_ERROR(err, TAG, "bluedroid init 失败");

    ESP_LOGI(TAG, "栈启动 4/6 bluedroid enable...");
    err = esp_bluedroid_enable();
    ESP_LOGI(TAG, "栈启动 4/6 bluedroid enable: %s", esp_err_to_name(err));
    ESP_RETURN_ON_ERROR(err, TAG, "bluedroid enable 失败");

    // WiFi+BT 双模均已起来，此时共存模块才真正初始化。
    // 共存调度偏向 WiFi：不给 WiFi 留信标/ARP 窗口的话，经典蓝牙
    // ACL 会把 WiFi 完全挤瘫（Host is unreachable 死循环）
    err = esp_coex_preference_set(ESP_COEX_PREFER_WIFI);
    ESP_LOGI(TAG, "共存偏好 ESP_COEX_PREFER_WIFI: %s", esp_err_to_name(err));

    ESP_LOGI(TAG, "栈启动 5/6 gap 注册...");
    ESP_RETURN_ON_ERROR(esp_bt_gap_register_callback(gap_cb), TAG, "gap 注册失败");

    esp_bt_io_cap_t iocap = ESP_BT_IO_CAP_NONE;  // Just Works 自动配对
    esp_bt_gap_set_security_param(ESP_BT_SP_IOCAP_MODE, &iocap, sizeof(iocap));

    ESP_LOGI(TAG, "栈启动 6/6 profile 注册...");
    esp_a2d_source_init();
    esp_a2d_register_callback(a2d_cb);
    esp_a2d_source_register_data_callback(bt_speaker_data_cb);
    esp_avrc_ct_init();
    esp_avrc_ct_register_callback(avrc_cb);
    esp_bt_gap_set_device_name(BT_SPK_DEV_NAME);
    esp_bt_gap_set_scan_mode(ESP_BT_NON_CONNECTABLE, ESP_BT_NON_DISCOVERABLE);
    s_stack_up = true;
    if (s_hb_timer) xTimerStart(s_hb_timer, 0);
    ESP_LOGI(TAG, "蓝牙栈已启动（经典蓝牙 + A2DP Source）");
    return ESP_OK;
}

/* ==================== 对外接口 ==================== */
bool bt_speaker_supported(void) { return true; }

esp_err_t bt_speaker_init(void)
{
    if (s_workq) return ESP_OK;
    s_ring = xRingbufferCreateWithCaps(RINGBUF_BYTES, RINGBUF_TYPE_BYTEBUF, MALLOC_CAP_SPIRAM);
    if (!s_ring) {
        s_ring = xRingbufferCreate(RINGBUF_BYTES, RINGBUF_TYPE_BYTEBUF);
        if (!s_ring) {
            ESP_LOGE(TAG, "PCM 环形缓冲创建失败");
            return ESP_ERR_NO_MEM;
        }
    }
    s_workq = xQueueCreate(16, sizeof(work_msg_t *));
    if (!s_workq) {
        ESP_LOGE(TAG, "工作队列创建失败");
        return ESP_ERR_NO_MEM;
    }
    if (xTaskCreate(bt_task, "bt_spk", 4096, NULL, 5, NULL) != pdTRUE) {
        ESP_LOGE(TAG, "蓝牙任务创建失败（内部 RAM 不足?）");
        return ESP_ERR_NO_MEM;
    }
    s_hb_timer = xTimerCreate("bt_spk_hb", pdMS_TO_TICKS(1000), pdTRUE, NULL, heart_beat);
    load_remembered();
    ESP_LOGI(TAG, "蓝牙音箱模块就绪（配对记录: %s）",
             s_peer_name[0] || s_peer_bda[0] ? "有" : "无");
    return ESP_OK;
}

bool bt_speaker_route_active(void) { return s_route_active; }
bool bt_speaker_is_connected(void) { return s_av_state == APP_AV_STATE_CONNECTED; }

void bt_speaker_user_connect(void)
{
    if (!s_workq) return;
    // 栈初始化包含长阻塞调用（controller enable / bluedroid enable），
    // 必须在 bt 任务里执行，不能挂在 ws 任务上下文
    work_post(BT_SPK_EVT_USER_CONNECT, NULL, 0);
}

void bt_speaker_user_disconnect(void)
{
    if (s_workq) work_post(BT_SPK_EVT_USER_DISCONNECT, NULL, 0);
}

void bt_speaker_set_result_cb(bt_speaker_result_fn cb) { s_result_cb = cb; }

esp_err_t bt_speaker_push_pcm(const int16_t *samples, size_t n)
{
    if (!s_ring || !s_route_active) return ESP_ERR_NOT_SUPPORTED;
    if (n) {
        s_last_push_ticks = xTaskGetTickCount();
        s_silence_hb = 0;
        // 媒体流未运行（从未启动或已挂起）且没有未决的启动请求：投递 RESUME
        if (s_stack_up && !s_start_req &&
            (s_media_state == APP_AV_MEDIA_STATE_IDLE ||
             s_media_state == APP_AV_MEDIA_STATE_SUSPENDED)) {
            s_start_req = true;
            work_post(BT_SPK_EVT_RESUME, NULL, 0);
        }
    }
    size_t bytes = n * sizeof(int16_t);
    if (xRingbufferSend(s_ring, samples, bytes, 0) != pdTRUE) {
        // 满则丢最旧腾空间，避免延迟累积
        size_t size = 0;
        void *item = xRingbufferReceiveUpTo(s_ring, &size, 0, bytes);
        if (item) vRingbufferReturnItem(s_ring, item);
        xRingbufferSend(s_ring, samples, bytes, 0);
    }
    return ESP_OK;
}

#else /* !SOC_BT_CLASSIC_SUPPORTED || 未启用 Bluedroid：空壳实现 */

bool bt_speaker_supported(void) { return false; }
esp_err_t bt_speaker_init(void) { return ESP_ERR_NOT_SUPPORTED; }
bool bt_speaker_route_active(void) { return false; }
bool bt_speaker_is_connected(void) { return false; }
void bt_speaker_user_connect(void) {}
void bt_speaker_user_disconnect(void) {}
void bt_speaker_set_result_cb(bt_speaker_result_fn cb) { (void)cb; }
esp_err_t bt_speaker_push_pcm(const int16_t *samples, size_t n)
{
    (void)samples; (void)n;
    return ESP_ERR_NOT_SUPPORTED;
}

#endif
