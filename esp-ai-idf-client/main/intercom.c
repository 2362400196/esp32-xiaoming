/**
 * intercom.c - 语音对讲（好友打电话）设备端实现
 *
 * 状态机：
 *   LIST     好友列表（A/B 选择，BOOT 拨号，长按 BOOT 返回功能选择菜单）
 *   CALLING  呼出振铃（BOOT 取消）
 *   INCOMING 来电弹窗（短按 BOOT 接听，长按 BOOT 拒绝）
 *   TALKING  全双工通话（BOOT 挂断；长按 BOOT 挂断并返回功能选择菜单）
 *
 * 音频：通话建立后 audio_spk_intercom_start() 走 PCM 直通播放，
 *       audio_intercom_start() 把 AFE（AEC 后）的 PCM 经 WS 上行。
 */
#include "intercom.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "board_compat.h"
#include "config.h"
#include "device_id.h"
#include "driver/gpio.h"
#include "eeui_port.h"
#include "esp_attr.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "game_mode.h"
#include "keys.h"
#include "launcher.h"
#include "nvs.h"
#include "power_manager.h"
#include "cJSON.h"

#define TAG "intercom"

#define IC_FRIEND_MAX       8
#define IC_NAME_LEN         32
#define IC_MAC_LEN          24
#define IC_CALL_ID_LEN      24
#define IC_POLL_MS          20
#define IC_LONG_PRESS_US    (800 * 1000)
#define IC_RING_INTERVAL_MS 2000

typedef enum {
    IC_STATE_IDLE = 0,
    IC_STATE_LIST,
    IC_STATE_MENU,     // 好友操作菜单（语音通话/发消息/返回）
    IC_STATE_MSG,      // 文字消息编辑页（口述 → 确认 → 发送）
    IC_STATE_CALLING,
    IC_STATE_INCOMING,
    IC_STATE_TALKING,
} ic_state_t;

static volatile bool s_active = false;
static volatile bool s_task_running = false;
static volatile ic_state_t s_state = IC_STATE_IDLE;
static bool s_opened_from_menu = false;

static int s_count = 0;
static int s_sel = 0;
static char s_names[IC_FRIEND_MAX][IC_NAME_LEN];
static char s_macs[IC_FRIEND_MAX][IC_MAC_LEN];
static bool s_online[IC_FRIEND_MAX];
// 未接来电标识（运行态）：随好友列表刷新从 NVS 读入，读到即清空（看过列表就算已读）
static int s_missed[IC_FRIEND_MAX];
// 列表行显示串（名字 + 未接/未读消息标识，与 s_names 分开，避免污染来电/通话页显示名）
// 预留 48 字节给 "[未接N 消息M]" 后缀（编译器按 %d 最宽 10 位估算，满足 -Werror=format-truncation）
static char s_disp[IC_FRIEND_MAX][IC_NAME_LEN + 48];

static char s_call_id[IC_CALL_ID_LEN];
static char s_peer_name[IC_NAME_LEN];
// 当前来电方 MAC（用于未接来电记录）
static char s_peer_mac[IC_MAC_LEN];
// 提示页自动返回列表（不阻塞 WebSocket 回调，由按键任务到点执行）
static int64_t s_notice_until_ms = 0;
// 对讲页周期性置顶：后台表情/状态刷新会把对象提到前台，盖住来电弹窗
static int64_t s_last_raise_ms = 0;
// 通话中音频链路看门狗：链路缺失时记录首次发现时间，超时后重试启动
static int64_t s_audio_retry_ms = 0;

// ==================== 好友文字消息 ====================
// 口述 → 服务端 ASR → instruct(intercom_iat_result) 回本机确认 → 转发给好友。
// 对方离线时服务端入队，对方下次进好友页补投（弹窗 + [消息N] 计数）。
#define IC_MSG_TEXT_LEN  256          // 口述文本缓冲（UTF-8）
#define IC_MSG_SEND_TIMEOUT_MS 6000   // 等待发送回执超时

static const char *IC_MENU_ITEMS[3] = {"语音通话", "聊天", "返回"};
#define IC_MENU_COUNT 3
#define IC_MENU_CALL 0
#define IC_MENU_MSG  1
#define IC_MENU_BACK 2

static int s_menu_sel = 0;                  // 操作菜单当前项
static int s_msg_peer = 0;                  // 消息目标好友索引（进入编辑页时锁定）
static char s_msg_text[IC_MSG_TEXT_LEN];    // 口述识别文本
static int s_msg_phase = 0;                 // 0=浏览 1=聆听中 2=有文本 3=发送中
static int64_t s_msg_send_ms = 0;           // 发送时刻（等待回执超时用）
static int64_t s_msg_fail_until_ms = 0;     // 发送失败提示的截止时刻

// 聊天记录（微信风格气泡页，进入"聊天"时从服务端拉取最近 20 条）
#define IC_CHAT_MAX       30
#define IC_CHAT_TEXT_LEN  IC_MSG_TEXT_LEN
#define IC_CHAT_LOAD_TIMEOUT_MS 4000
// 本地离线缓存：每人最多 8 条、单条最多 96 字节（NVS 空间有限，超出按最旧丢弃）
#define IC_CHAT_CACHE_MAX   8
#define IC_CHAT_CACHE_TEXT  96
// 聊天记录缓冲（30×256 + 8×256 ≈ 9.7KB）放 PSRAM：
// 仅普通任务上下文访问，不参与 DMA/中断，可安全外置，省内部 RAM。
static EXT_RAM_BSS_ATTR char s_chat_text[IC_CHAT_MAX][IC_CHAT_TEXT_LEN];
static bool s_chat_mine[IC_CHAT_MAX];
static bool s_chat_failed[IC_CHAT_MAX];   // 未送达标记（断网/发送失败时保留气泡）
static int s_chat_count = 0;
static bool s_chat_loading = false;
static int64_t s_chat_req_ms = 0;
static int s_chat_pending = -1;           // 等待服务端回执的气泡索引
static EXT_RAM_BSS_ATTR char s_chat_failed_bak[IC_CHAT_CACHE_MAX][IC_CHAT_TEXT_LEN];  // 历史覆盖前备份未送达消息
static char s_my_mac[18];

static void ic_chat_save(void);
static void ic_chat_load(void);

/* 追加一条气泡（超出上限丢最旧），返回新气泡索引 */
static int ic_chat_append(bool mine, const char *text, bool failed)
{
    if (!text || !text[0]) return -1;
    if (s_chat_count >= IC_CHAT_MAX) {
        memmove(&s_chat_text[0], &s_chat_text[1], sizeof(s_chat_text[0]) * (IC_CHAT_MAX - 1));
        memmove(&s_chat_mine[0], &s_chat_mine[1], sizeof(s_chat_mine[0]) * (IC_CHAT_MAX - 1));
        memmove(&s_chat_failed[0], &s_chat_failed[1], sizeof(s_chat_failed[0]) * (IC_CHAT_MAX - 1));
        s_chat_count = IC_CHAT_MAX - 1;
        if (s_chat_pending > 0) s_chat_pending--;
    }
    snprintf(s_chat_text[s_chat_count], IC_CHAT_TEXT_LEN, "%s", text);
    s_chat_mine[s_chat_count] = mine;
    s_chat_failed[s_chat_count] = failed;
    s_chat_count++;
    return s_chat_count - 1;
}

// 未读消息标识（NVS，按好友 MAC，语义与未接来电一致：看过列表即已读）
static void ic_msg_reset(void);

static void msgs_key(const char *mac, char *key, size_t len)
{
    int n = 0;
    for (const char *p = mac; p && *p && n < (int)len - 1; p++) {
        if (*p != ':' && *p != '-' && *p != ' ') key[n++] = *p;
    }
    key[n] = '\0';
}

static void msgs_add(const char *mac)
{
    char key[16];
    msgs_key(mac, key, sizeof(key));
    if (!key[0]) return;
    nvs_handle_t h;
    if (nvs_open("ic_msgs", NVS_READWRITE, &h) != ESP_OK) return;
    int32_t cnt = 0;
    nvs_get_i32(h, key, &cnt);
    if (cnt < 0) cnt = 0;
    if (cnt < 99) cnt++;
    nvs_set_i32(h, key, cnt);
    nvs_commit(h);
    nvs_close(h);
    ESP_LOGW(TAG, "记录未读消息: %s（累计 %d 条）", mac, (int)cnt);
}

static int msgs_get(const char *mac)
{
    char key[16];
    msgs_key(mac, key, sizeof(key));
    if (!key[0]) return 0;
    nvs_handle_t h;
    if (nvs_open("ic_msgs", NVS_READONLY, &h) != ESP_OK) return 0;
    int32_t cnt = 0;
    nvs_get_i32(h, key, &cnt);
    nvs_close(h);
    return cnt > 0 ? (int)cnt : 0;
}

static void msgs_clear(const char *mac)
{
    char key[16];
    msgs_key(mac, key, sizeof(key));
    if (!key[0]) return;
    nvs_handle_t h;
    if (nvs_open("ic_msgs", NVS_READWRITE, &h) != ESP_OK) return;
    nvs_erase_key(h, key);
    nvs_commit(h);
    nvs_close(h);
}

static void ic_set_notice_deadline(int ms)
{
    s_notice_until_ms = esp_timer_get_time() / 1000 + ms;
}

// ==================== 好友列表离线缓存 ====================
// 最近一次服务端下发的名单（MAC + 备注名）存 NVS：进好友页先用缓存渲染，
// 断网/服务端未连接时也能看到名单（此时一律按离线显示）。
static int missed_get(const char *mac);

#define IC_CACHE_NS  "ic_cache"
#define IC_CACHE_KEY "friends"

static void ic_cache_save(void)
{
    if (s_count <= 0) return;
    cJSON *arr = cJSON_CreateArray();
    if (!arr) return;
    for (int i = 0; i < s_count; i++) {
        cJSON *it = cJSON_CreateObject();
        if (!it) continue;
        cJSON_AddStringToObject(it, "id", s_macs[i]);
        cJSON_AddStringToObject(it, "name", s_names[i]);
        cJSON_AddItemToArray(arr, it);
    }
    char *txt = cJSON_PrintUnformatted(arr);
    cJSON_Delete(arr);
    if (!txt) return;
    nvs_handle_t h;
    if (nvs_open(IC_CACHE_NS, NVS_READWRITE, &h) == ESP_OK) {
        nvs_set_str(h, IC_CACHE_KEY, txt);
        nvs_commit(h);
        nvs_close(h);
    }
    cJSON_free(txt);
}

/* 读缓存填充 s_macs/s_names（online 全部置 false），返回条数 */
static int ic_cache_load(void)
{
    nvs_handle_t h;
    if (nvs_open(IC_CACHE_NS, NVS_READONLY, &h) != ESP_OK) return 0;
    size_t len = 0;
    if (nvs_get_str(h, IC_CACHE_KEY, NULL, &len) != ESP_OK || len == 0 || len > 2048) {
        nvs_close(h);
        return 0;
    }
    char *buf = malloc(len);
    if (!buf) {
        nvs_close(h);
        return 0;
    }
    if (nvs_get_str(h, IC_CACHE_KEY, buf, &len) != ESP_OK) {
        free(buf);
        nvs_close(h);
        return 0;
    }
    nvs_close(h);
    cJSON *arr = cJSON_Parse(buf);
    free(buf);
    if (!cJSON_IsArray(arr)) {
        cJSON_Delete(arr);
        return 0;
    }
    int n = 0;
    int total = cJSON_GetArraySize(arr);
    for (int i = 0; i < total && n < IC_FRIEND_MAX; i++) {
        cJSON *it = cJSON_GetArrayItem(arr, i);
        cJSON *id = cJSON_GetObjectItem(it, "id");
        cJSON *nm = cJSON_GetObjectItem(it, "name");
        if (!cJSON_IsString(id) || !id->valuestring[0]) continue;
        snprintf(s_macs[n], IC_MAC_LEN, "%s", id->valuestring);
        snprintf(s_names[n], IC_NAME_LEN, "%s",
                 cJSON_IsString(nm) && nm->valuestring[0] ? nm->valuestring : id->valuestring);
        s_online[n] = false;   /* 缓存不代表在线：先用离线态渲染，等服务端覆盖 */
        s_missed[n] = missed_get(s_macs[n]);
        n++;
    }
    cJSON_Delete(arr);
    return n;
}

// ==================== 聊天记录离线缓存 ====================
// 按好友 MAC 存最近 8 条（NVS namespace "ic_chat"），进聊天页先渲染，
// 服务端返回最新记录后覆盖；未送达气泡（failed）一并保留。
#define IC_CHAT_CACHE_NS "ic_chat"

/* UTF-8 安全截断：不超过 cap-1 字节，且不切断多字节字符 */
static void ic_chat_trunc_copy(const char *src, char *dst, size_t cap)
{
    size_t n = strlen(src);
    if (n >= cap) {
        n = cap - 1;
        while (n > 0 && ((unsigned char)src[n] & 0xC0) == 0x80) n--;
    }
    memcpy(dst, src, n);
    dst[n] = '\0';
}

static void ic_chat_save(void)
{
    if (s_msg_peer < 0 || s_msg_peer >= s_count) return;
    char key[16];
    msgs_key(s_macs[s_msg_peer], key, sizeof(key));
    if (!key[0]) return;
    int start = s_chat_count > IC_CHAT_CACHE_MAX ? s_chat_count - IC_CHAT_CACHE_MAX : 0;
    cJSON *arr = cJSON_CreateArray();
    if (!arr) return;
    char tbuf[IC_CHAT_CACHE_TEXT];
    for (int i = start; i < s_chat_count; i++) {
        cJSON *it = cJSON_CreateObject();
        if (!it) continue;
        ic_chat_trunc_copy(s_chat_text[i], tbuf, sizeof(tbuf));
        cJSON_AddBoolToObject(it, "m", s_chat_mine[i]);
        cJSON_AddBoolToObject(it, "f", s_chat_failed[i]);
        cJSON_AddStringToObject(it, "t", tbuf);
        cJSON_AddItemToArray(arr, it);
    }
    char *txt = cJSON_PrintUnformatted(arr);
    cJSON_Delete(arr);
    if (!txt) return;
    nvs_handle_t h;
    if (nvs_open(IC_CHAT_CACHE_NS, NVS_READWRITE, &h) == ESP_OK) {
        esp_err_t err = nvs_set_str(h, key, txt);
        if (err == ESP_OK) {
            nvs_commit(h);
        } else {
            ESP_LOGW(TAG, "聊天缓存写入失败(%s): %s", key, esp_err_to_name(err));
        }
        nvs_close(h);
    }
    cJSON_free(txt);
}

static void ic_chat_load(void)
{
    if (s_msg_peer < 0 || s_msg_peer >= s_count) return;
    char key[16];
    msgs_key(s_macs[s_msg_peer], key, sizeof(key));
    if (!key[0]) return;
    nvs_handle_t h;
    if (nvs_open(IC_CHAT_CACHE_NS, NVS_READONLY, &h) != ESP_OK) return;
    size_t len = 0;
    if (nvs_get_str(h, key, NULL, &len) != ESP_OK || len == 0 || len > 4096) {
        nvs_close(h);
        return;
    }
    char *buf = malloc(len);
    if (!buf) {
        nvs_close(h);
        return;
    }
    if (nvs_get_str(h, key, buf, &len) != ESP_OK) {
        free(buf);
        nvs_close(h);
        return;
    }
    nvs_close(h);
    cJSON *arr = cJSON_Parse(buf);
    free(buf);
    if (!cJSON_IsArray(arr)) {
        cJSON_Delete(arr);
        return;
    }
    cJSON *it;
    cJSON_ArrayForEach(it, arr) {
        cJSON *t = cJSON_GetObjectItem(it, "t");
        if (cJSON_IsString(t) && t->valuestring[0]) {
            ic_chat_append(cJSON_IsTrue(cJSON_GetObjectItem(it, "m")),
                           t->valuestring,
                           cJSON_IsTrue(cJSON_GetObjectItem(it, "f")));
        }
    }
    cJSON_Delete(arr);
    ESP_LOGI(TAG, "本地聊天缓存已加载: %d 条（%s）", s_chat_count, s_macs[s_msg_peer]);
}

/* 把等待回执的气泡标记为未送达（断网/超时/被拒） */
static void ic_chat_mark_failed(void)
{
    if (s_chat_pending >= 0 && s_chat_pending < s_chat_count) {
        s_chat_failed[s_chat_pending] = true;
        s_chat_pending = -1;
        ic_chat_save();
    }
}

// ==================== 未接来电记录（NVS，按好友 MAC） ====================
// 存储：namespace "ic_missed"，key = MAC 去掉分隔符（12 字符），value = 未接次数。
// 看过好友列表即清空对应记录（已读）。

static void missed_key(const char *mac, char *key, size_t len)
{
    int n = 0;
    for (const char *p = mac; p && *p && n < (int)len - 1; p++) {
        if (*p != ':' && *p != '-' && *p != ' ') key[n++] = *p;
    }
    key[n] = '\0';
}

static void missed_add(const char *mac)
{
    char key[16];
    missed_key(mac, key, sizeof(key));
    if (!key[0]) return;
    nvs_handle_t h;
    if (nvs_open("ic_missed", NVS_READWRITE, &h) != ESP_OK) return;
    int32_t cnt = 0;
    nvs_get_i32(h, key, &cnt);
    if (cnt < 0) cnt = 0;
    if (cnt < 99) cnt++;
    nvs_set_i32(h, key, cnt);
    nvs_commit(h);
    nvs_close(h);
    ESP_LOGW(TAG, "记录未接来电: %s（累计 %d 次）", mac, (int)cnt);
}

static int missed_get(const char *mac)
{
    char key[16];
    missed_key(mac, key, sizeof(key));
    if (!key[0]) return 0;
    nvs_handle_t h;
    if (nvs_open("ic_missed", NVS_READONLY, &h) != ESP_OK) return 0;
    int32_t cnt = 0;
    nvs_get_i32(h, key, &cnt);
    nvs_close(h);
    return cnt > 0 ? (int)cnt : 0;
}

static void missed_clear(const char *mac)
{
    char key[16];
    missed_key(mac, key, sizeof(key));
    if (!key[0]) return;
    nvs_handle_t h;
    if (nvs_open("ic_missed", NVS_READWRITE, &h) != ESP_OK) return;
    nvs_erase_key(h, key);   // 记录不存在时返回错误，忽略即可
    nvs_commit(h);
    nvs_close(h);
}

// ==================== 未接来电全局弹窗 ====================
// 触发路径只有两条（被叫方自己拒接不算未接）：
//   1) 响铃超时 → 服务端下发 intercom_cancelled
//   2) 主叫主动取消/挂断 → 服务端下发 intercom_ended，此时本机仍在 INCOMING
// 弹窗覆盖在当前界面之上（AI 聊天 / 菜单 / 游戏 / 电子书 / 设置均可弹出），
// 关闭后原界面不变；同一人短时间重复未接合并成一条。
#define IC_MISSED_POPUP_MS  8000    // 弹窗自动消失时间
#define IC_MISSED_MERGE_MS  10000   // 同一人短时间重复未接不再弹

static volatile bool s_missed_popup_on = false;
static volatile bool s_missed_task_running = false;
/* 弹窗代数：关闭瞬间又来新的未接提示时，旧任务不会误删新弹窗 */
static volatile int s_missed_gen = 0;
static volatile int64_t s_missed_deadline_ms = 0;
static char s_missed_peer[IC_MAC_LEN];
static char s_missed_name[IC_NAME_LEN];
static int s_missed_popup_count = 0;
static char s_missed_last_peer[IC_MAC_LEN];
static int64_t s_missed_last_ms = 0;

/* 来电人显示名：优先用服务端下发的备注名，其次好友列表里的同名条目，最后退回 MAC */
static const char *ic_peer_display_name(const char *mac, const char *name)
{
    if (name && name[0]) return name;
    for (int i = 0; i < s_count; i++) {
        if (strcmp(s_macs[i], mac) == 0 && s_names[i][0]) return s_names[i];
    }
    return (mac && mac[0]) ? mac : "未知来电";
}

/* 未接弹窗按键任务：任意键按下沿 / 到点自动关闭，期间周期性置顶 */
static void ic_missed_popup_task(void *arg)
{
    int gen = (int)(intptr_t)arg;
    const board_config_t *cfg = board_get_config();
    int gpio_a = cfg ? cfg->volume_up_gpio : -1;
    int gpio_b = cfg ? cfg->volume_down_gpio : -1;
    int gpio_boot = cfg ? cfg->wake_button_gpio : -1;

    /* 消抖：任意键"关闭弹窗"不能因为一次抖动就触发两次 */
    keys_edge_t ea, eb, ebt;
    keys_edge_init(&ea, gpio_a);
    keys_edge_init(&eb, gpio_b);
    keys_edge_init(&ebt, gpio_boot);
    bool a_prev = keys_edge_down(&ea);
    bool b_prev = keys_edge_down(&eb);
    bool boot_prev = keys_edge_down(&ebt);
    int64_t last_raise = 0;

    while (s_missed_popup_on && gen == s_missed_gen) {
        keys_edge_poll(&ea);
        keys_edge_poll(&eb);
        keys_edge_poll(&ebt);
        bool a = keys_edge_down(&ea);
        bool b = keys_edge_down(&eb);
        bool boot = keys_edge_down(&ebt);

        /* 任意键按下沿即关闭；不等松手，避免按住 BOOT 时被底层界面当成确认 */
        if ((a && !a_prev) || (b && !b_prev) || (boot && !boot_prev)) {
            ESP_LOGI(TAG, "未接来电弹窗：按键关闭");
            break;
        }
        a_prev = a;
        b_prev = b;
        boot_prev = boot;

        int64_t now = esp_timer_get_time() / 1000;
        if (s_missed_deadline_ms > 0 && now >= s_missed_deadline_ms) {
            ESP_LOGI(TAG, "未接来电弹窗：自动关闭");
            break;
        }
        if (now - last_raise >= 250) {
            last_raise = now;
            eeui_port_raise_missed_call();
        }
        vTaskDelay(pdMS_TO_TICKS(25));
    }

    if (gen == s_missed_gen) {
        eeui_port_hide_missed_call();
        s_missed_popup_on = false;
        snprintf(s_missed_last_peer, sizeof(s_missed_last_peer), "%s", s_missed_peer);
        s_missed_last_ms = esp_timer_get_time() / 1000;
    }
    /* 代数不一致说明已有更新的弹窗（新任务负责），这里不碰界面 */
    s_missed_task_running = false;
    vTaskDelete(NULL);
}

/* 弹出未接提示（调用前已做 missed_add 记录） */
static void ic_missed_popup_show(void)
{
    int64_t now = esp_timer_get_time() / 1000;
    const char *name = ic_peer_display_name(s_missed_peer, s_peer_name);

    if (s_missed_popup_on) {
        /* 同一个人短时间内再次未接：只累加次数、延长显示，不重复弹窗 */
        s_missed_popup_count++;
        s_missed_deadline_ms = now + IC_MISSED_POPUP_MS;
        eeui_port_show_missed_call(name, s_missed_popup_count);
        return;
    }
    if (s_missed_last_peer[0] && strcmp(s_missed_last_peer, s_missed_peer) == 0 &&
        now - s_missed_last_ms < IC_MISSED_MERGE_MS) {
        ESP_LOGI(TAG, "同一人来电短时间重复未接，合并到上一条，不再弹窗");
        return;
    }

    snprintf(s_missed_name, sizeof(s_missed_name), "%s", name);
    s_missed_popup_count = 1;
    s_missed_deadline_ms = now + IC_MISSED_POPUP_MS;
    s_missed_popup_on = true;
    int gen = ++s_missed_gen;
    eeui_port_show_missed_call(s_missed_name, 1);
    /* 不额外拉长按键唤醒抑制窗口：wakeup 任务在弹窗可见期间已整体跳过 BOOT，
       松手也不会被当成短按唤醒；弹窗关掉后其它按键功能应立即恢复 */

    /* 每次新弹窗都起一个任务；旧任务发现代数变化会自行退出，不会误删新弹窗 */
    s_missed_task_running = true;
    if (xTaskCreate(ic_missed_popup_task, "ic_missed", 3072, (void *)(intptr_t)gen,
                    2, NULL) != pdPASS) {
        ESP_LOGE(TAG, "未接弹窗任务创建失败");
        s_missed_task_running = false;
        s_missed_popup_on = false;
        eeui_port_hide_missed_call();
    }
}

/* 来电/进入对讲时立即让位：未接提示不能压住新的来电弹窗 */
static void ic_missed_popup_hide(void)
{
    if (!s_missed_popup_on) return;
    s_missed_popup_on = false;
    eeui_port_hide_missed_call();
}

// ==================== 新消息全局弹窗 ====================
// 机制与未接弹窗一致：任意键关闭、8 秒自动消失、同一发送者 10 秒内合并。
static volatile bool s_msgpopup_on = false;
static volatile bool s_msgpopup_task_running = false;
static volatile int s_msgpopup_gen = 0;
static volatile int64_t s_msgpopup_deadline_ms = 0;
static char s_msgpopup_peer[IC_MAC_LEN];
static char s_msgpopup_name[IC_NAME_LEN];
static int s_msgpopup_count = 0;
static char s_msgpopup_last_peer[IC_MAC_LEN];
static int64_t s_msgpopup_last_ms = 0;

/* 新消息弹窗按键任务：任意键按下沿 / 到点自动关闭，期间周期性置顶 */
static void ic_msgpopup_task(void *arg)
{
    int gen = (int)(intptr_t)arg;
    const board_config_t *cfg = board_get_config();
    int gpio_a = cfg ? cfg->volume_up_gpio : -1;
    int gpio_b = cfg ? cfg->volume_down_gpio : -1;
    int gpio_boot = cfg ? cfg->wake_button_gpio : -1;

    keys_edge_t ea, eb, ebt;
    keys_edge_init(&ea, gpio_a);
    keys_edge_init(&eb, gpio_b);
    keys_edge_init(&ebt, gpio_boot);
    bool a_prev = keys_edge_down(&ea);
    bool b_prev = keys_edge_down(&eb);
    bool boot_prev = keys_edge_down(&ebt);
    int64_t last_raise = 0;

    while (s_msgpopup_on && gen == s_msgpopup_gen) {
        keys_edge_poll(&ea);
        keys_edge_poll(&eb);
        keys_edge_poll(&ebt);
        bool a = keys_edge_down(&ea);
        bool b = keys_edge_down(&eb);
        bool boot = keys_edge_down(&ebt);

        if ((a && !a_prev) || (b && !b_prev) || (boot && !boot_prev)) {
            ESP_LOGI(TAG, "消息弹窗：按键关闭");
            break;
        }
        a_prev = a;
        b_prev = b;
        boot_prev = boot;

        int64_t now = esp_timer_get_time() / 1000;
        if (s_msgpopup_deadline_ms > 0 && now >= s_msgpopup_deadline_ms) {
            ESP_LOGI(TAG, "消息弹窗：自动关闭");
            break;
        }
        if (now - last_raise >= 250) {
            last_raise = now;
            eeui_port_raise_msg_popup();
        }
        vTaskDelay(pdMS_TO_TICKS(25));
    }

    if (gen == s_msgpopup_gen) {
        eeui_port_hide_msg_popup();
        s_msgpopup_on = false;
        snprintf(s_msgpopup_last_peer, sizeof(s_msgpopup_last_peer), "%s", s_msgpopup_peer);
        s_msgpopup_last_ms = esp_timer_get_time() / 1000;
    }
    s_msgpopup_task_running = false;
    vTaskDelete(NULL);
}

/* 弹出新消息提示（调用前已做 msgs_add 记录） */
static void ic_msgpopup_show(const char *mac, const char *name, const char *text)
{
    int64_t now = esp_timer_get_time() / 1000;

    if (s_msgpopup_on && strcmp(s_msgpopup_peer, mac) == 0) {
        /* 同一个人连续发消息：更新内容、累加条数、延长显示 */
        s_msgpopup_count++;
        s_msgpopup_deadline_ms = now + IC_MISSED_POPUP_MS;
        eeui_port_show_msg_popup(s_msgpopup_name, text);
        return;
    }
    if (s_msgpopup_on) {
        eeui_port_hide_msg_popup();
        s_msgpopup_on = false;
    }
    if (s_msgpopup_last_peer[0] && strcmp(s_msgpopup_last_peer, mac) == 0 &&
        now - s_msgpopup_last_ms < IC_MISSED_MERGE_MS) {
        ESP_LOGI(TAG, "同一人短时间重复发消息，合并到上一条，不再弹窗");
        return;
    }

    snprintf(s_msgpopup_peer, sizeof(s_msgpopup_peer), "%s", mac);
    snprintf(s_msgpopup_name, sizeof(s_msgpopup_name), "%s",
             name && name[0] ? name : "好友");
    s_msgpopup_count = 1;
    s_msgpopup_deadline_ms = now + IC_MISSED_POPUP_MS;
    s_msgpopup_on = true;
    int gen = ++s_msgpopup_gen;
    eeui_port_show_msg_popup(s_msgpopup_name, text);

    s_msgpopup_task_running = true;
    if (xTaskCreate(ic_msgpopup_task, "ic_msgpop", 3072, (void *)(intptr_t)gen,
                    2, NULL) != pdPASS) {
        ESP_LOGE(TAG, "消息弹窗任务创建失败");
        s_msgpopup_task_running = false;
        s_msgpopup_on = false;
        eeui_port_hide_msg_popup();
    }
}

/* 新来电/进入对讲时立即让位 */
static void ic_msgpopup_hide(void)
{
    if (!s_msgpopup_on) return;
    s_msgpopup_on = false;
    eeui_port_hide_msg_popup();
}

// ==================== 发送信令 ====================
static void ic_send_type(const char *type, const char *call_id)
{
    char buf[128];
    if (call_id && call_id[0]) {
        snprintf(buf, sizeof(buf), "{\"type\":\"%s\",\"call_id\":\"%s\"}", type, call_id);
    } else {
        snprintf(buf, sizeof(buf), "{\"type\":\"%s\"}", type);
    }
    websocket_send_text(buf);
}

static void ic_send_call(void)
{
    if (s_count <= 0 || s_sel < 0 || s_sel >= s_count) return;
    char buf[128];
    snprintf(buf, sizeof(buf), "{\"type\":\"intercom_call\",\"device_id\":\"%s\"}", s_macs[s_sel]);
    websocket_send_text(buf);
}

// ==================== 界面 ====================
// 最近一次渲染请求（首帧自愈用：进入时若 LVGL 锁超时导致渲染被丢弃，
// AI 层已被隐藏而对讲页未创建，屏幕只剩白底且无任何补绘时机）
#define IC_RK_LIST   0  // 好友列表
#define IC_RK_STATUS 1  // 通知页（无头像）
#define IC_RK_CALL   2  // 电话风格页（来电/呼叫/通话）
#define IC_RK_MENU   3  // 好友操作菜单
#define IC_RK_MSG    4  // 文字消息编辑页
static bool s_render_requested = false;
static int s_last_render_kind = IC_RK_LIST;
static char s_last_render_a[64] = "";   // status页:标题 / call页:状态文字
static char s_last_render_b[64] = "";   // status页:副标题 / call页:按键提示
static int64_t s_last_selfheal_ms = 0;
// 通话起始时间（通话中每秒刷新时长显示）
static int64_t s_talk_start_ms = 0;
static int64_t s_talk_shown_sec = -1;
// 用户主动长按退出到功能选择菜单：置位后服务端 intercom_ended 回调
// 不得再把界面拉回好友列表（与"对端挂断留在列表"区分开）
static bool s_exit_to_menu = false;

static void ic_render_list(void)
{
    eeui_port_hide_intercom_chat();
    const char *names[IC_FRIEND_MAX];
    for (int i = 0; i < IC_FRIEND_MAX; i++) {
        int mc = msgs_get(s_macs[i]);
        if (s_missed[i] > 0 && mc > 0) {
            snprintf(s_disp[i], sizeof(s_disp[i]), "%s [未接%d 消息%d]", s_names[i], s_missed[i], mc);
        } else if (s_missed[i] > 0) {
            snprintf(s_disp[i], sizeof(s_disp[i]), "%s [未接%d]", s_names[i], s_missed[i]);
        } else if (mc > 0) {
            snprintf(s_disp[i], sizeof(s_disp[i]), "%s [消息%d]", s_names[i], mc);
        } else {
            snprintf(s_disp[i], sizeof(s_disp[i]), "%s", s_names[i]);
        }
        names[i] = s_disp[i];
        // 未读消息看过列表即已读（与未接来电同语义）
        if (mc > 0) {
            msgs_clear(s_macs[i]);
        }
    }
    s_render_requested = true;
    s_last_render_kind = IC_RK_LIST;
    /* 未联网时标题直接给出提示（此时名单来自本地缓存，全部按离线显示） */
    eeui_port_show_intercom_list(websocket_is_connected() ? "好友" : "好友 · 未联网",
                                 names, s_online, s_count, s_sel);
}

static void ic_render_status(const char *title, const char *subtitle)
{
    /* 聊天页是全屏浅色覆盖层：切到其它页面必须先关掉，否则会挡住新内容 */
    eeui_port_hide_intercom_chat();
    snprintf(s_last_render_a, sizeof(s_last_render_a), "%s", title ? title : "");
    snprintf(s_last_render_b, sizeof(s_last_render_b), "%s", subtitle ? subtitle : "");
    s_render_requested = true;
    s_last_render_kind = IC_RK_STATUS;
    eeui_port_show_intercom_status(title, subtitle);
}

/* 电话风格页：来电 / 呼叫中 / 通话中（头像 + 大名字） */
static void ic_render_call(const char *status, const char *hint, bool pulse)
{
    /* 来电/呼叫/通话时聊天页必须让位 */
    eeui_port_hide_intercom_chat();
    snprintf(s_last_render_a, sizeof(s_last_render_a), "%s", status ? status : "");
    snprintf(s_last_render_b, sizeof(s_last_render_b), "%s", hint ? hint : "");
    s_render_requested = true;
    s_last_render_kind = IC_RK_CALL;
    eeui_port_show_intercom_call(status, s_peer_name, hint, pulse);
}

/* 好友操作菜单页 */
static void ic_render_menu(void)
{
    eeui_port_hide_intercom_chat();
    s_render_requested = true;
    s_last_render_kind = IC_RK_MENU;
    eeui_port_show_intercom_menu(IC_MENU_ITEMS, IC_MENU_COUNT, s_menu_sel);
}

/* 微信风格聊天页：气泡历史 + 底部口述输入条 */
static void ic_render_msg(void)
{
    const char *hint;
    const char *input = "";
    int state = EEUI_CHAT_IDLE;
    switch (s_msg_phase) {
    case 1:  input = "聆听中…";   hint = "请说话，说完自动识别"; state = EEUI_CHAT_LISTENING; break;
    case 2:  input = s_msg_text;  hint = "短按 BOOT 发送 · 长按重说"; state = EEUI_CHAT_READY; break;
    case 3:  input = s_msg_text;  hint = "发送中…"; state = EEUI_CHAT_SENDING; break;
    default:
        input = "";
        if (s_msg_fail_until_ms > esp_timer_get_time() / 1000) {
            /* 发送失败：输入条转红色，文案由渲染层给出，提示用户再按一次重说 */
            hint = "发送失败，请重试";
            state = EEUI_CHAT_FAILED;
        } else {
            /* 空闲态输入条显示占位提示「按 BOOT 说话…」（渲染层内置） */
            hint = "按 BOOT 说话 · A/B 翻记录 · 长按返回";
            state = EEUI_CHAT_IDLE;
        }
        break;
    }
    s_render_requested = true;
    s_last_render_kind = IC_RK_MSG;
    /* 顶部标题带对方在线状态：服务端推来好友名单时会重渲染刷新 */
    char title[64];
    int pi = (s_msg_peer >= 0 && s_msg_peer < s_count) ? s_msg_peer : 0;
    snprintf(title, sizeof(title), "%s · %s", s_names[pi],
             (pi < s_count && s_online[pi]) ? "在线" : "离线");
    snprintf(s_last_render_a, sizeof(s_last_render_a), "%s", title);
    snprintf(s_last_render_b, sizeof(s_last_render_b), "%s", hint);

    eeui_chat_bubble_t bubbles[IC_CHAT_MAX];
    for (int i = 0; i < s_chat_count; i++) {
        bubbles[i].mine = s_chat_mine[i];
        bubbles[i].failed = s_chat_failed[i];
        bubbles[i].text = s_chat_text[i];
    }
    if (s_chat_loading) {
        /* 加载中：输入条给出加载文案，置灰不可误认为可输入 */
        state = EEUI_CHAT_SENDING;
        input = "加载聊天记录…";
    }
    eeui_port_show_intercom_chat(title, bubbles, s_chat_count, input, hint, state);
}

// ==================== 音频 ====================
static void ic_audio_start(void)
{
    esp_err_t spk_ret = audio_spk_intercom_start();
    esp_err_t mic_ret = (spk_ret == ESP_OK) ? audio_intercom_start() : ESP_FAIL;
    if (spk_ret != ESP_OK || mic_ret != ESP_OK) {
        // 音频链路初始化失败（最常见：内部 RAM 碎片导致采集流创建失败）。
        // 不能停留在“通话中”让用户以为已接通，主动挂断并提示。
        ESP_LOGE(TAG, "对讲音频初始化失败（spk=%d mic=%d，内部剩余=%d），自动挂断",
                 (int)spk_ret, (int)mic_ret,
                 (int)heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT));
        ic_send_type("intercom_hangup", s_call_id);
        audio_intercom_stop();   // 幂等：确保采集侧半初始化状态被清掉，下次通话可重试
        audio_spk_intercom_stop();
        s_state = IC_STATE_LIST;
        s_call_id[0] = '\0';
        ic_render_status("好友", "对讲音频初始化失败");
        ic_set_notice_deadline(2500);
        return;
    }
    power_manager_set_active(true);
}

static void ic_audio_stop(void)
{
    audio_intercom_stop();
    audio_spk_intercom_stop();
    power_manager_set_active(false);
}

// ==================== 状态切换 ====================
static void ic_back_to_list(void)
{
    eeui_port_hide_intercom_chat();   // 聊天页是屏幕级浅灰层，离开必须关闭
    s_state = IC_STATE_LIST;
    s_call_id[0] = '\0';
    s_talk_start_ms = 0;
    s_talk_shown_sec = -1;
    // 通话结束回到列表：暂停唤醒词，避免误唤醒启动 AI 会话抢音频
    wakeup_pause();
    ic_render_list();
    websocket_send_text("{\"type\":\"intercom_join\"}");
}

static void ic_exit(void)
{
    if (!s_active && s_state == IC_STATE_IDLE) return;
    if (s_state == IC_STATE_CALLING || s_state == IC_STATE_TALKING) {
        ic_send_type("intercom_hangup", s_call_id);
    }
    ic_audio_stop();
    ic_msg_reset();
    eeui_port_hide_intercom_chat();
    s_state = IC_STATE_IDLE;
    s_active = false;
    s_talk_start_ms = 0;

    eeui_port_hide_intercom();
    eeui_port_set_ui_suspended(false);
    keys_set_game_mode(false);
    // 退出对讲后恢复语音唤醒
    if (wakeup_is_paused()) {
        wakeup_resume();
    }
    power_manager_notify_user_activity();
    ESP_LOGI(TAG, "对讲界面已退出");
}

static void ic_enter(void)
{
    if (s_active) return;
    /* 新的来电/进入对讲优先：先撤掉未接提示，避免两个弹窗叠在一起 */
    ic_missed_popup_hide();
    ic_msgpopup_hide();
    if (game_mode_active()) {
        game_mode_exit();
    }
    s_active = true;
    s_state = IC_STATE_LIST;
    s_exit_to_menu = false;
    /* 先挂起后台 UI（全局来电弹窗要求立即换屏），再处理唤醒暂停：
       wakeup_pause 可能等 I2S 锁最长 1s+，放在后面避免弹窗延迟 */
    keys_set_game_mode(true);
    eeui_port_set_ui_suspended(true);
    /* 唤醒暂停改由按键任务首轮执行：wakeup_pause 可能等 I2S 锁 1s+，
       放在这里会阻塞 WebSocket 回调、把来电弹窗和后续信令一起拖慢 */
    power_manager_notify_user_activity();
}

static void ic_start_talking(void)
{
    /* 服务端可能同时下发 accepted 与 talking：重复进入会重新 hard_stop 播放链路，
       把刚建立的对讲音频清空（表现为接通后没声音），这里直接忽略 */
    if (s_state == IC_STATE_TALKING && audio_intercom_is_active()) {
        ESP_LOGI(TAG, "已在通话中，忽略重复的通话建立事件");
        return;
    }
    s_state = IC_STATE_TALKING;
    s_audio_retry_ms = 0;
    // 结束可能仍在进行的 AI 会话，避免服务端继续下发 TTS 抢扬声器
    websocket_send_text("{\"type\":\"session_stop\"}");
    audio_mic_stop();
    s_talk_start_ms = esp_timer_get_time() / 1000;
    s_talk_shown_sec = -1;
    ic_render_call("通话中", "BOOT 挂断", false);
    ic_audio_start();
}

// ==================== 按键任务 ====================
/* 好友列表 BOOT 确认 → 打开操作菜单（语音通话/发消息/返回） */
static void ic_open_menu(void)
{
    if (s_count <= 0) return;
    s_menu_sel = 0;
    s_state = IC_STATE_MENU;
    ic_render_menu();
}

/* 文字消息：开始口述（服务端直接进 ASR，结果经 instruct 回本机） */
static void ic_msg_start_dictation(void)
{
    s_msg_text[0] = '\0';
    s_msg_phase = 1;
    ic_render_msg();
    ESP_LOGI(TAG, "口述消息开始：通知服务端进入听写模式");
    websocket_send_text("{\"type\":\"start\",\"source\":\"intercom_dictation\"}");
}

/* 文字消息：发送给当前目标好友（先落气泡，失败/超时标记未送达并保留） */
static void ic_msg_send(void)
{
    if (!s_msg_text[0]) return;
    s_chat_pending = ic_chat_append(true, s_msg_text, false);
    ic_chat_save();
    s_msg_phase = 3;
    ic_render_msg();
    cJSON *root = cJSON_CreateObject();
    cJSON_AddStringToObject(root, "type", "intercom_text");
    cJSON *d = cJSON_CreateObject();
    cJSON_AddStringToObject(d, "to", s_macs[s_msg_peer]);
    cJSON_AddStringToObject(d, "text", s_msg_text);
    cJSON_AddItemToObject(root, "data", d);
    char *body = cJSON_PrintUnformatted(root);
    if (body) {
        websocket_send_text(body);
        cJSON_free(body);
    }
    cJSON_Delete(root);
    s_msg_send_ms = esp_timer_get_time() / 1000;
    ESP_LOGI(TAG, "文字消息已发送: %s → %s", s_msg_text, s_macs[s_msg_peer]);
}

/* 文字消息页复位（回好友列表时调用） */
static void ic_msg_reset(void)
{
    s_msg_phase = 0;
    s_msg_text[0] = '\0';
    s_msg_send_ms = 0;
}

/* 进入聊天页：先渲染本地缓存（断网也能翻），再拉服务端最新记录覆盖 */
static void ic_enter_chat(void)
{
    s_msg_peer = s_sel;
    ic_msg_reset();
    s_chat_count = 0;
    s_chat_pending = -1;
    if (!s_my_mac[0]) {
        device_id_get(s_my_mac, sizeof(s_my_mac));
    }
    ic_chat_load();
    s_chat_loading = websocket_is_connected();
    s_chat_req_ms = esp_timer_get_time() / 1000;
    s_state = IC_STATE_MSG;
    ic_render_msg();
    if (!s_chat_loading) {
        ESP_LOGW(TAG, "未连接服务端，聊天页仅显示本地缓存");
        return;
    }
    char req[96];
    snprintf(req, sizeof(req),
             "{\"type\":\"intercom_history\",\"data\":{\"peer\":\"%s\",\"count\":20}}",
             s_macs[s_msg_peer]);
    websocket_send_text(req);
}

static void ic_handle_short_press(void)
{
    switch (s_state) {
    case IC_STATE_LIST:
        if (s_count > 0) {
            ic_open_menu();
        }
        break;
    case IC_STATE_MENU:
        if (s_menu_sel == IC_MENU_CALL) {
            ic_send_call();
            s_state = IC_STATE_CALLING;
            ic_render_call("呼叫中…", "BOOT 短按 取消", false);
        } else if (s_menu_sel == IC_MENU_MSG) {
            ic_enter_chat();
        } else {
            s_state = IC_STATE_LIST;
            ic_render_list();
        }
        break;
    case IC_STATE_MSG:
        if (s_msg_phase == 0) {
            ic_msg_start_dictation();
        } else if (s_msg_phase == 2) {
            ic_msg_send();
        }
        /* 聆听中/发送中：短按忽略，等识别结果或回执 */
        break;
    case IC_STATE_CALLING:
        ic_send_type("intercom_hangup", s_call_id);
        ic_back_to_list();
        break;
    case IC_STATE_INCOMING:
        ic_send_type("intercom_accept", s_call_id);
        ic_start_talking();
        break;
    case IC_STATE_TALKING:
        ic_send_type("intercom_hangup", s_call_id);
        ic_audio_stop();
        ic_back_to_list();
        break;
    default:
        break;
    }
}

static void ic_handle_long_press(void)
{
    switch (s_state) {
    case IC_STATE_LIST:
        /* 好友列表长按 BOOT：退出对讲并回功能选择菜单（与游戏菜单长按 BOOT 一致） */
        ESP_LOGI(TAG, "好友列表长按 BOOT：退出对讲并返回功能选择菜单");
        s_exit_to_menu = true;
        wakeup_suppress_button_wakeup(2000);  // 松手不得被当成短按唤醒
        ic_exit();
        launcher_open_async();
        break;
    case IC_STATE_MENU:
        ESP_LOGI(TAG, "操作菜单长按 BOOT：退出对讲并返回功能选择菜单");
        s_exit_to_menu = true;
        wakeup_suppress_button_wakeup(2000);
        ic_exit();
        launcher_open_async();
        break;
    case IC_STATE_MSG:
        if (s_msg_phase == 0) {
            /* 还没说话：长按返回好友列表 */
            ESP_LOGI(TAG, "消息页长按 BOOT：返回好友列表");
            ic_msg_reset();
            s_state = IC_STATE_LIST;
            ic_back_to_list();
        } else if (s_msg_phase == 2) {
            /* 有文本：长按丢弃重说 */
            ESP_LOGI(TAG, "消息页长按 BOOT：丢弃文本重新口述");
            ic_msg_start_dictation();
        } else if (s_msg_phase == 1) {
            /* 聆听中长按：服务端可能因 ASR 超时只回 session_end 不回识别结果，
               此时必须允许用户手动退出，否则永久卡在"聆听中"且 BOOT 无响应 */
            ESP_LOGI(TAG, "消息页长按 BOOT：取消听写并返回好友列表");
            websocket_send_text("{\"type\":\"session_stop\"}");
            ic_msg_reset();
            s_state = IC_STATE_LIST;
            ic_back_to_list();
        }
        /* 发送中：长按忽略，等回执或超时 */
        break;
    case IC_STATE_CALLING:
        /* 呼叫中长按 BOOT：取消呼叫并回功能选择菜单（与其它长按入口一致） */
        ESP_LOGI(TAG, "呼叫中长按 BOOT：取消呼叫并返回功能选择菜单");
        s_exit_to_menu = true;
        wakeup_suppress_button_wakeup(2000);  // 松手不得被当成短按唤醒
        ic_send_type("intercom_hangup", s_call_id);
        ic_exit();
        launcher_open_async();
        break;
    case IC_STATE_INCOMING:
        /* 响铃中长按 BOOT = 拒接并回功能选择菜单（与其它长按入口一致）。
           必须先置 s_exit_to_menu 再发 reject：服务端回执可能在退出完成前到达。
           注意：被叫方自己拒接不算未接来电，不记录也不弹未接提示 */
        ESP_LOGI(TAG, "响铃中长按 BOOT：拒接并返回功能选择菜单");
        s_exit_to_menu = true;
        wakeup_suppress_button_wakeup(2000);  // 松手不得被当成短按唤醒
        ic_send_type("intercom_reject", s_call_id);
        ic_exit();
        launcher_open_async();
        break;
    case IC_STATE_TALKING:
        /* 通话中长按 BOOT：挂断并回到功能选择菜单（与游戏菜单里长按 BOOT 返回主界面一致）
           ic_exit() 内部会发 intercom_hangup、停音频、隐藏对讲页并恢复唤醒；
           s_exit_to_menu 必须先置位，避免服务端 intercom_ended 抢在退出完成前
           触发 ic_back_to_list() 把界面拉回好友列表 */
        ESP_LOGI(TAG, "通话中长按 BOOT：挂断并返回功能选择菜单");
        s_exit_to_menu = true;
        wakeup_suppress_button_wakeup(2000);  // 松手不得被当成短按唤醒
        ic_exit();
        launcher_open_async();
        break;
    default:
        break;
    }
}

/* 来电铃声：扬声器可能被 TTS/表情音效占用（audio_play_tone 在播放中直接返回
   ESP_ERR_INVALID_STATE），这里打断后补播一次，避免"有时候没有来电提示音" */
static void ic_ring_once(void)
{
    esp_err_t r = audio_play_tone(880, 120, 0);
    if (r != ESP_OK) {
        ESP_LOGW(TAG, "来电铃声被占用(%d)，打断后补播", (int)r);
        audio_spk_hard_stop();
        vTaskDelay(pdMS_TO_TICKS(60));
        r = audio_play_tone(880, 120, 0);
        if (r != ESP_OK) {
            ESP_LOGW(TAG, "来电铃声补播仍失败(%d)", (int)r);
        }
    }
    vTaskDelay(pdMS_TO_TICKS(150));
    if (audio_play_tone(1040, 120, 0) != ESP_OK) {
        ESP_LOGW(TAG, "来电铃声（第二声）被占用");
    }
}

static void intercom_task(void *arg)
{
    s_task_running = true;
    const board_config_t *cfg = board_get_config();
    if (cfg == NULL || cfg->volume_up_gpio < 0 || cfg->volume_down_gpio < 0 ||
        cfg->wake_button_gpio < 0) {
        ESP_LOGW(TAG, "板型无按键，退出对讲");
        s_task_running = false;
        ic_exit();
        vTaskDelete(NULL);
        return;
    }

    const int gpio_a = cfg->volume_up_gpio;
    const int gpio_b = cfg->volume_down_gpio;
    const int gpio_boot = cfg->wake_button_gpio;

    /* A/B/BOOT 统一消抖：对讲里按一下翻两格、接听变挂断都是抖动放大的结果 */
    keys_edge_t ea, eb, ebt;
    keys_edge_init(&ea, gpio_a);
    keys_edge_init(&eb, gpio_b);
    keys_edge_init(&ebt, gpio_boot);
    bool a_prev = keys_edge_down(&ea);
    bool b_prev = keys_edge_down(&eb);
    bool boot_prev = keys_edge_down(&ebt);
    int64_t boot_down_us = 0;
    bool boot_long_done = false;
    int64_t last_ring_ms = 0;

    ESP_LOGI(TAG, "对讲按键任务启动");

    bool wakeup_paused_here = false;
    while (s_active) {
        /* 唤醒暂停延后到任务首轮执行：界面已经渲染完，不再拖慢来电弹窗 */
        if (!wakeup_paused_here) {
            wakeup_paused_here = true;
            if (!wakeup_is_paused()) wakeup_pause();
        }
        /* 首帧自愈：对讲页对象缺失（进入时 LVGL 锁超时导致渲染被丢弃 → 白屏）
           时按最近一次渲染请求补绘；限频 200ms，避免占锁拖慢按键轮询 */
        if (s_render_requested && !eeui_port_intercom_visible()) {
            int64_t now_ms = esp_timer_get_time() / 1000;
            if (now_ms - s_last_selfheal_ms >= 200) {
                s_last_selfheal_ms = now_ms;
                ESP_LOGW(TAG, "对讲页未创建（首帧渲染丢失），补绘 kind=%d",
                         s_last_render_kind);
                if (s_last_render_kind == IC_RK_LIST) {
                    ic_render_list();
                } else if (s_last_render_kind == IC_RK_STATUS) {
                    ic_render_status(s_last_render_a, s_last_render_b);
                } else if (s_last_render_kind == IC_RK_MENU) {
                    ic_render_menu();
                } else if (s_last_render_kind == IC_RK_MSG) {
                    ic_render_msg();
                } else {
                    ic_render_call(s_last_render_a, s_last_render_b, false);
                }
            }
        } else {
            s_last_selfheal_ms = 0;
        }

        /* 对讲页周期性置顶：后台表情/状态刷新会把自己的对象提到前台，
           会把来电弹窗盖住（与功能菜单每 500ms 置顶是同一策略） */
        if (s_render_requested && eeui_port_intercom_visible()) {
            int64_t now_ms = esp_timer_get_time() / 1000;
            if (now_ms - s_last_raise_ms >= 500) {
                s_last_raise_ms = now_ms;
                eeui_port_raise_intercom();
            }
        }

        /* 通话中音频看门狗：链路缺失超过 1.5s 重试启动，
           避免"接通后没声音"只能挂断重拨 */
        if (s_state == IC_STATE_TALKING) {
            int64_t now_ms = esp_timer_get_time() / 1000;
            if (!audio_intercom_is_active()) {
                if (s_audio_retry_ms == 0) {
                    s_audio_retry_ms = now_ms;
                } else if (now_ms - s_audio_retry_ms >= 1500) {
                    s_audio_retry_ms = now_ms;
                    ESP_LOGW(TAG, "通话中音频链路缺失，重试启动");
                    ic_audio_start();
                }
            } else {
                s_audio_retry_ms = 0;
            }
        }

        /* 通话中每秒刷新时长显示（通话中 · MM:SS） */
        if (s_state == IC_STATE_TALKING && s_talk_start_ms > 0) {
            int64_t now_ms = esp_timer_get_time() / 1000;
            int64_t sec = (now_ms - s_talk_start_ms) / 1000;
            if (sec != s_talk_shown_sec) {
                s_talk_shown_sec = sec;
                char st[64];
                snprintf(st, sizeof(st), "通话中 · %02d:%02d",
                         (int)(sec / 60), (int)(sec % 60));
                ic_render_call(st, "BOOT 挂断", false);
            }
        }

        keys_edge_poll(&ea);
        keys_edge_poll(&eb);
        keys_edge_poll(&ebt);
        bool a = keys_edge_down(&ea);
        bool b = keys_edge_down(&eb);
        bool boot = keys_edge_down(&ebt);
        /* 弹窗显示期间按键只用于关弹窗，不能同时操作好友列表 */
        bool popup = eeui_port_missed_call_visible() || eeui_port_msg_popup_visible();

        /* A/B 选择：好友列表与操作菜单都支持上下移动 */
        int nav_count = 0;
        if (s_state == IC_STATE_LIST && s_count > 0) nav_count = s_count;
        else if (s_state == IC_STATE_MENU) nav_count = IC_MENU_COUNT;
        if (!popup && nav_count > 0) {
            if (a && !a_prev) {
                if (s_state == IC_STATE_LIST) {
                    s_sel = (s_sel + s_count - 1) % s_count;
                    ic_render_list();
                } else {
                    s_menu_sel = (s_menu_sel + IC_MENU_COUNT - 1) % IC_MENU_COUNT;
                    ic_render_menu();
                }
            }
            if (b && !b_prev) {
                if (s_state == IC_STATE_LIST) {
                    s_sel = (s_sel + 1) % s_count;
                    ic_render_list();
                } else {
                    s_menu_sel = (s_menu_sel + 1) % IC_MENU_COUNT;
                    ic_render_menu();
                }
            }
        }
        /* 聊天页：A/B 翻聊天记录（A=向更新的消息，B=向更早的消息） */
        if (!popup && s_state == IC_STATE_MSG) {
            if (a && !a_prev) eeui_port_chat_scroll(1);
            if (b && !b_prev) eeui_port_chat_scroll(-1);
        }
        a_prev = a;
        b_prev = b;

        if (popup) {
            /* 丢弃这一轮 BOOT 边沿，避免弹窗关闭时被当成接听/挂断 */
            boot_prev = boot;
            boot_down_us = 0;
            boot_long_done = false;
        } else if (boot && !boot_prev) {
            boot_down_us = esp_timer_get_time();
            boot_long_done = false;
        } else if (boot && !boot_long_done && boot_down_us > 0 &&
                   (esp_timer_get_time() - boot_down_us) >= IC_LONG_PRESS_US) {
            boot_long_done = true;
            ic_handle_long_press();
        } else if (!boot && boot_prev) {
            if (!boot_long_done && boot_down_us > 0) {
                ic_handle_short_press();
            }
            boot_down_us = 0;
        }
        boot_prev = boot;

        // 提示页（对方未接听 / 对讲失败）到点回到好友列表
        if (s_notice_until_ms > 0 && esp_timer_get_time() / 1000 >= s_notice_until_ms) {
            s_notice_until_ms = 0;
            if (s_state == IC_STATE_LIST) {
                ic_back_to_list();
            }
        }

        // 聊天记录加载超时：显示空列表并可继续操作（短按说话/长按返回）
        if (s_state == IC_STATE_MSG && s_chat_loading &&
            esp_timer_get_time() / 1000 - s_chat_req_ms >= IC_CHAT_LOAD_TIMEOUT_MS) {
            ESP_LOGW(TAG, "聊天记录加载超时");
            s_chat_loading = false;
            ic_render_msg();
        }

        // 文字消息发送回执超时：留在聊天页并提示失败
        if (s_state == IC_STATE_MSG && s_msg_phase == 3 && s_msg_send_ms > 0) {
            int64_t now_ms = esp_timer_get_time() / 1000;
            if (now_ms - s_msg_send_ms >= IC_MSG_SEND_TIMEOUT_MS) {
                ESP_LOGW(TAG, "文字消息发送超时（未收到回执），标记未送达并保留");
                ic_chat_mark_failed();
                s_msg_fail_until_ms = now_ms + 3000;
                ic_msg_reset();
                ic_render_msg();
            }
        }

        // 来电振铃：每 2 秒提示一次
        if (s_state == IC_STATE_INCOMING) {
            int64_t now_ms = esp_timer_get_time() / 1000;
            if (now_ms - last_ring_ms >= IC_RING_INTERVAL_MS) {
                last_ring_ms = now_ms;
                ic_ring_once();
            }
        }

        vTaskDelay(pdMS_TO_TICKS(IC_POLL_MS));
    }

    s_task_running = false;
    ESP_LOGI(TAG, "对讲按键任务退出");
    vTaskDelete(NULL);
}

static void ic_start_task(void)
{
    if (s_task_running) return;
    if (xTaskCreate(intercom_task, "intercom", 4096, NULL, 3, NULL) != pdPASS) {
        ESP_LOGE(TAG, "创建对讲按键任务失败");
        ic_exit();
    }
}

// ==================== 对外接口 ====================
void intercom_open(void)
{
    ic_enter();
    s_opened_from_menu = true;
    s_state = IC_STATE_LIST;
    s_count = 0;
    s_sel = 0;
    ic_start_task();

    /* 离线优先：先用本地缓存名单渲染，断网也能看到好友（全部按离线显示） */
    int cached = ic_cache_load();
    bool online = websocket_is_connected();
    if (cached > 0) {
        ic_render_list();
    }
    if (!online) {
        if (cached == 0) ic_render_status("好友", "网络未连接");
        return;
    }
    if (cached == 0) ic_render_status("好友", "正在获取好友...");
    websocket_send_text("{\"type\":\"intercom_join\"}");
}

bool intercom_is_active(void)
{
    return s_active;
}

void intercom_handle_json(cJSON *root)
{
    if (root == NULL) return;
    cJSON *type_item = cJSON_GetObjectItem(root, "type");
    if (type_item == NULL || !cJSON_IsString(type_item)) return;
    const char *type = type_item->valuestring;

    if (strcmp(type, "intercom_friends") == 0) {
        cJSON *arr = cJSON_GetObjectItem(root, "friends");
        /* 刷新数组前记住正在聊的好友 MAC，刷新后按 MAC 重新定位，避免索引漂移 */
        char cur_peer[IC_MAC_LEN] = "";
        if (s_state == IC_STATE_MSG && s_msg_peer >= 0 && s_msg_peer < s_count) {
            snprintf(cur_peer, sizeof(cur_peer), "%s", s_macs[s_msg_peer]);
        }
        s_count = 0;
        if (cJSON_IsArray(arr)) {
            int n = cJSON_GetArraySize(arr);
            for (int i = 0; i < n && s_count < IC_FRIEND_MAX; i++) {
                cJSON *item = cJSON_GetArrayItem(arr, i);
                cJSON *id = cJSON_GetObjectItem(item, "device_id");
                cJSON *name = cJSON_GetObjectItem(item, "name");
                cJSON *online = cJSON_GetObjectItem(item, "online");
                if (!cJSON_IsString(id)) continue;
                snprintf(s_macs[s_count], IC_MAC_LEN, "%s", id->valuestring);
                snprintf(s_names[s_count], IC_NAME_LEN, "%s",
                         cJSON_IsString(name) && name->valuestring[0] ? name->valuestring : id->valuestring);
                s_online[s_count] = cJSON_IsTrue(online);
                // 未接来电标识：读 NVS 后立即清空（看过列表就算已读，本次在列表里持续显示）
                s_missed[s_count] = missed_get(s_macs[s_count]);
                if (s_missed[s_count] > 0) {
                    missed_clear(s_macs[s_count]);
                    ESP_LOGI(TAG, "%s 有 %d 个未接来电，已标记已读", s_macs[s_count], s_missed[s_count]);
                }
                s_count++;
            }
        }
        if (s_sel >= s_count) s_sel = 0;
        /* 缓存最近一次名单：无网络时进好友页直接用 */
        if (s_count > 0) ic_cache_save();
        if (cur_peer[0]) {
            for (int i = 0; i < s_count; i++) {
                if (strcmp(s_macs[i], cur_peer) == 0) {
                    s_msg_peer = i;
                    break;
                }
            }
        }
        if (s_active) {
            /* 聊天页只刷新标题里的在线状态，不打断气泡/输入状态 */
            if (s_state == IC_STATE_MSG) {
                ic_render_msg();
            } else if (s_state == IC_STATE_LIST) {
                ic_render_list();
            }
        }
        return;
    }

    if (!s_active) {
        // 未在对讲界面：来电需要自动弹窗
        if (strcmp(type, "intercom_incoming") != 0 && strcmp(type, "intercom_text_in") != 0) return;
        if (strcmp(type, "intercom_text_in") == 0) {
            /* 全局消息弹窗：不进对讲界面，看完原界面保持不变 */
            cJSON *d = cJSON_GetObjectItem(root, "data");
            if (!cJSON_IsObject(d)) return;
            cJSON *fid = cJSON_GetObjectItem(d, "from");
            cJSON *fname = cJSON_GetObjectItem(d, "from_name");
            cJSON *ftext = cJSON_GetObjectItem(d, "text");
            const char *mac = cJSON_IsString(fid) ? fid->valuestring : "";
            const char *txt = cJSON_IsString(ftext) ? ftext->valuestring : "";
            if (!mac[0] || !txt[0]) return;
            msgs_add(mac);
            ic_msgpopup_show(mac,
                             cJSON_IsString(fname) && fname->valuestring[0]
                                 ? fname->valuestring : "好友",
                             txt);
            return;
        }
        ic_enter();
        s_opened_from_menu = false;
        ic_start_task();
    }

    if (strcmp(type, "intercom_incoming") == 0) {
        cJSON *cid = cJSON_GetObjectItem(root, "call_id");
        cJSON *from_name = cJSON_GetObjectItem(root, "from_name");
        cJSON *from_id = cJSON_GetObjectItem(root, "from");
        snprintf(s_call_id, IC_CALL_ID_LEN, "%s",
                 cJSON_IsString(cid) ? cid->valuestring : "");
        snprintf(s_peer_mac, IC_MAC_LEN, "%s",
                 cJSON_IsString(from_id) ? from_id->valuestring : "");
        snprintf(s_peer_name, IC_NAME_LEN, "%s",
                 cJSON_IsString(from_name) && from_name->valuestring[0]
                     ? from_name->valuestring : "好友");
        s_state = IC_STATE_INCOMING;
        /* 来电优先：立刻结束正在进行的 AI 会话语音，否则扬声器被 TTS 占用，
           来电铃声会被 audio_play_tone 直接丢弃（"有时候没有来电提示音"） */
        websocket_send_text("{\"type\":\"session_stop\"}");
        audio_mic_stop();
        audio_spk_hard_stop();
        ic_render_call("来电", "BOOT 短按 接听 · 长按 拒绝", true);
    } else if (strcmp(type, "intercom_calling") == 0) {
        cJSON *cid = cJSON_GetObjectItem(root, "call_id");
        cJSON *to_name = cJSON_GetObjectItem(root, "to_name");
        snprintf(s_call_id, IC_CALL_ID_LEN, "%s",
                 cJSON_IsString(cid) ? cid->valuestring : "");
        snprintf(s_peer_name, IC_NAME_LEN, "%s",
                 cJSON_IsString(to_name) && to_name->valuestring[0]
                     ? to_name->valuestring : "好友");
        s_state = IC_STATE_CALLING;
        ic_render_call("呼叫中…", "BOOT 短按 取消", false);
    } else if (strcmp(type, "intercom_accepted") == 0 ||
               strcmp(type, "intercom_talking") == 0) {
        cJSON *peer = cJSON_GetObjectItem(root, "peer_name");
        if (cJSON_IsString(peer) && peer->valuestring[0]) {
            snprintf(s_peer_name, IC_NAME_LEN, "%s", peer->valuestring);
        }
        ic_start_talking();
    } else if (strcmp(type, "intercom_rejected") == 0) {
        ic_audio_stop();
        s_state = IC_STATE_LIST;
        ic_render_status("好友", "对方未接听");
        ic_set_notice_deadline(900);
    } else if (strcmp(type, "intercom_cancelled") == 0) {
        if (s_exit_to_menu) {
            /* 拒接/取消后主动退出到功能菜单：回执晚到不再动界面 */
            ESP_LOGI(TAG, "已主动退出到功能菜单，忽略 intercom_cancelled");
            return;
        }
        /* 被叫侧：对方在自己接听前取消了呼叫（对方主动取消或响铃超时）。
           没接听 → 记未接来电；与"响铃中长按拒接"保持一致的
           退出方式——直接回到功能选择菜单，不要落到 AI 聊天界面 */
        ESP_LOGI(TAG, "来电已被对方取消：退出对讲并返回功能选择菜单");
        missed_add(s_peer_mac);
        s_exit_to_menu = true;
        wakeup_suppress_button_wakeup(2000);  // 松手不得被当成短按唤醒
        ic_audio_stop();
        s_state = IC_STATE_IDLE;
        ic_exit();
        launcher_open_async();
        ic_missed_popup_show();
    } else if (strcmp(type, "intercom_ended") == 0) {
        if (s_exit_to_menu) {
            /* 用户主动长按退出到功能菜单：挂断回执晚到，不能再把界面拉回好友列表 */
            ESP_LOGI(TAG, "已主动退出到功能菜单，忽略 intercom_ended");
            return;
        }
        if (s_state == IC_STATE_INCOMING) {
            /* 主叫在自己接听前主动取消/挂断：没接上 = 未接来电。
               处理方式与响铃超时完全一致：回功能选择菜单 + 未接提示 */
            ESP_LOGI(TAG, "主叫已取消呼叫：记录未接来电并返回功能选择菜单");
            missed_add(s_peer_mac);
            s_exit_to_menu = true;
            wakeup_suppress_button_wakeup(2000);
            ic_audio_stop();
            s_state = IC_STATE_IDLE;
            ic_exit();
            launcher_open_async();
            ic_missed_popup_show();
            return;
        }
        ic_audio_stop();
        if (s_opened_from_menu) {
            ic_back_to_list();
        } else {
            ic_exit();
        }
    } else if (strcmp(type, "intercom_history") == 0) {
        /* 聊天记录响应：填充气泡（from==自己 → 右侧绿气泡） */
        if (s_state != IC_STATE_MSG) return;
        cJSON *d = cJSON_GetObjectItem(root, "data");
        cJSON *items = d ? cJSON_GetObjectItem(d, "items") : NULL;
        /* 服务端记录会整体覆盖本地缓存，先把本地未送达（含仍在等回执）的消息备份，
           覆盖后追加回末尾并保持「未送达」标记，避免网络恢复后丢失 */
        int failed_n = 0;
        for (int i = 0; i < s_chat_count && failed_n < IC_CHAT_CACHE_MAX; i++) {
            if (s_chat_mine[i] && (s_chat_failed[i] || i == s_chat_pending)) {
                snprintf(s_chat_failed_bak[failed_n], IC_CHAT_TEXT_LEN, "%s", s_chat_text[i]);
                failed_n++;
            }
        }
        s_chat_count = 0;
        s_chat_pending = -1;
        if (cJSON_IsArray(items)) {
            if (!s_my_mac[0]) device_id_get(s_my_mac, sizeof(s_my_mac));
            cJSON *it;
            cJSON_ArrayForEach(it, items) {
                if (s_chat_count >= IC_CHAT_MAX) break;
                cJSON *f = cJSON_GetObjectItem(it, "from");
                cJSON *tx = cJSON_GetObjectItem(it, "text");
                const char *from = cJSON_IsString(f) ? f->valuestring : "";
                const char *txt = cJSON_IsString(tx) ? tx->valuestring : "";
                if (!txt[0]) continue;
                ic_chat_append(strcmp(from, s_my_mac) == 0, txt, false);
            }
        }
        for (int i = 0; i < failed_n; i++) {
            ic_chat_append(true, s_chat_failed_bak[i], true);
        }
        s_chat_loading = false;
        ic_chat_save();   /* 服务端最新记录覆盖本地缓存 */
        ESP_LOGI(TAG, "聊天记录已加载: %d 条", s_chat_count);
        ic_render_msg();
    } else if (strcmp(type, "intercom_text_in") == 0) {
        /* 收到文字消息：在聊天页内 → 追加气泡；否则全局弹窗 */
        cJSON *d = cJSON_GetObjectItem(root, "data");
        if (!cJSON_IsObject(d)) return;
        cJSON *fid = cJSON_GetObjectItem(d, "from");
        cJSON *fname = cJSON_GetObjectItem(d, "from_name");
        cJSON *ftext = cJSON_GetObjectItem(d, "text");
        const char *mac = cJSON_IsString(fid) ? fid->valuestring : "";
        const char *txt = cJSON_IsString(ftext) ? ftext->valuestring : "";
        if (!mac[0] || !txt[0]) return;
        msgs_add(mac);
        if (s_active && s_state == IC_STATE_MSG && s_msg_peer < s_count &&
            strcmp(mac, s_macs[s_msg_peer]) == 0) {
            /* 正在和发送者聊天：直接进对话气泡，不弹窗 */
            msgs_clear(mac);
            ic_chat_append(false, txt, false);
            ic_chat_save();
            ic_render_msg();
            return;
        }
        ic_msgpopup_show(mac,
                         cJSON_IsString(fname) && fname->valuestring[0]
                             ? fname->valuestring : "好友",
                         txt);
    } else if (strcmp(type, "intercom_text_ack") == 0) {
        /* 发送回执：成功 → 气泡留在聊天页（微信式）；失败 → 提示后留在聊天页 */
        if (s_state != IC_STATE_MSG || s_msg_phase != 3) return;
        cJSON *d = cJSON_GetObjectItem(root, "data");
        bool ok = d && cJSON_IsTrue(cJSON_GetObjectItem(d, "ok"));
        bool queued = d && cJSON_IsTrue(cJSON_GetObjectItem(d, "queued"));
        if (ok) {
            ESP_LOGI(TAG, "文字消息发送成功%s", queued ? "（对方离线，已由服务端暂存）" : "");
            if (s_chat_pending >= 0 && s_chat_pending < s_chat_count) {
                s_chat_failed[s_chat_pending] = false;
                s_chat_pending = -1;
            } else {
                ic_chat_append(true, s_msg_text, false);
            }
            ic_chat_save();
            ic_msg_reset();
            ic_render_msg();
        } else {
            ESP_LOGW(TAG, "文字消息被服务端拒绝，保留气泡并标记未送达");
            ic_chat_mark_failed();
            s_msg_fail_until_ms = esp_timer_get_time() / 1000 + 3000;
            ic_msg_reset();
            ic_render_msg();
        }
    } else if (strcmp(type, "intercom_error") == 0) {
        cJSON *msg = cJSON_GetObjectItem(root, "message");
        const char *text = cJSON_IsString(msg) ? msg->valuestring : "对讲失败";
        ESP_LOGW(TAG, "对讲错误: %s", text);
        if (s_state == IC_STATE_MSG) {
            /* 发送失败：提示后留在聊天页，不卡死也不丢聊天记录 */
            s_msg_fail_until_ms = esp_timer_get_time() / 1000 + 3000;
            ic_msg_reset();
            ic_render_msg();
            return;
        }
        s_state = IC_STATE_LIST;
        ic_render_status("好友", text);
        ic_set_notice_deadline(1200);
    }
}

void intercom_on_disconnected(void)
{
    if (!s_active) return;
    if (s_state == IC_STATE_INCOMING) {
        // 断线导致来电中断：没接上，按未接来电记录并提示
        missed_add(s_peer_mac);
        ic_missed_popup_show();
    }
    ic_audio_stop();
    ic_msg_reset();
    s_state = IC_STATE_IDLE;
    ic_render_status("好友", "网络已断开");
    ic_exit();
}

/* 服务端会话结束：听写可能因 ASR 超时只收到 session_end、没有识别结果，
   必须复位"聆听中"，否则消息页永久卡住且 BOOT 短按/长按都被忽略。 */
void intercom_on_session_end(void)
{
    if (!s_active) return;
    if (s_state == IC_STATE_MSG && s_msg_phase == 1) {
        ESP_LOGW(TAG, "听写会话已结束但未收到识别结果，退出聆听态");
        s_msg_phase = 0;
        ic_render_msg();
    }
}

/* 口述识别结果（服务端听写模式经 instruct intercom_iat_result 回传） */
void intercom_on_iat_result(const char *text)
{
    if (!s_active || s_state != IC_STATE_MSG || s_msg_phase != 1) return;
    snprintf(s_msg_text, sizeof(s_msg_text), "%s", text ? text : "");
    if (s_msg_text[0]) {
        s_msg_phase = 2;
        ESP_LOGI(TAG, "口述识别完成: %s", s_msg_text);
    } else {
        /* 没听清：回到待说话状态，提示重试 */
        s_msg_phase = 0;
        ESP_LOGW(TAG, "口述没有识别到内容，等待重试");
    }
    ic_render_msg();
}
