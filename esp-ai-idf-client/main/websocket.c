#include "config.h"
#include "eeui_port.h"   /* eeui_port_ui_suspended：全屏应用期间跳过 OTA */
#include "boards/board_interface.h"
#include "boards/extras/extras_status_led.h"
#include "board_compat.h"  /* BOARD_STACK_CAPS_AUDIO / BOARD_TASK_CORE_1 */
#include "esp_websocket_client.h"
#include "esp_wifi.h"
#include "esp_timer.h"
#include "esp_system.h"
#include "esp_http_client.h"
#include "freertos/semphr.h"
#include "freertos/idf_additions.h"  /* xTaskCreatePinnedToCoreWithCaps */
#include "esp_crt_bundle.h"
#include "cJSON.h"
#include "nvs_flash.h"
#include "nvs.h"
#include "commands/command_registry.h"
#include <stdlib.h>   /* malloc/free：握手时上报指令清单 */
#include "ota_update.h"
#include "gif_downloader.h"
#include "device_id.h"
#include "intercom.h"
#include "launcher.h"
#include <time.h>
#include <sys/time.h>  /* settimeofday（stc_time 同步系统时间） */
#include <errno.h>     /* EAGAIN：区分 transport 读超时与链路断开 */

/* 字幕 TTS 同步状态（定义在 callback_commands.c） */
#include "tts_state.h"

/* 会话生命周期计时（毫秒，用于 ASR/LLM 日志） */
static int64_t s_asr_start_ms = 0;
static int64_t s_llm_start_ms = 0;
static int64_t s_session_start_ms = 0;

static const char *TAG = "websocket";

#include "esp_rom_crc.h"   /* 诊断：收帧 crc32 对账 */

/* 诊断：WS 事件回调累计次数（含 CONNECTED/DATA/DISCONNECTED 等所有事件）。
   推流静默时对比它的增速就能判断是"服务端没发东西"还是"WS 任务卡死"。 */
volatile uint32_t g_ws_event_cnt = 0;

/* 断线自愈：连续断开仅用于日志统计。
 * 升级动作（重建 WiFi / 整机重启）一律基于"距上次成功连接的时长"判断：
 * 服务端重启窗口内（几十秒）设备只交给库的自动重连（3s 间隔），绝不折腾
 * WiFi 或重启设备——历史版本按断开次数升级，导致服务端每次重启设备都被
 * 强拉 WiFi 甚至重启，且手动 start/stop 与库的重连状态机竞态后客户端
 * 彻底停摆（"Client was not started"），无人复活，表现为"服务端重启后
 * 设备再也连不上"。 */
static int s_disconnect_count = 0;
static int64_t s_last_success_ms = 0;   /* 上次成功连接的时刻（esp_timer 时基） */
static int s_dead_link_retries = 0;     /* WiFi 名义在线但 WS 握手连续失败计数（射频假死检测） */
static int64_t s_last_wifi_force_ms = 0; /* 上次强制 WiFi 重连时刻（60 秒冷却防抖动） */
/* 最近一次"连不上"是 ECONNREFUSED（服务端在，但拒绝/未起服务）的时刻。
   这种情况拆 WiFi 毫无意义（服务端重启窗口），必须留给库自动重连。 */
static volatile int64_t s_conn_refused_ms = 0;
/* 手动 stop/start 串行锁：断链期多条路径（看门狗 / 30s 复活 / IP 恢复回调）会
   各自派一个 reconnect_task，两个 stop/start 撞在一起会把库的任务卡住（实测
   IP 恢复后 40 秒不重连）。拿不到锁的直接放弃——已经在重建了。 */
static SemaphoreHandle_t s_recon_mutex = NULL;
#define WS_RESTART_AFTER_MS  (5 * 60 * 1000)   /* 断联 5 分钟仍连不上才整机重启兜底 */

/* 重连上限：连续失败 WS_MAX_RECONNECT_FAILS 次后停止自动重连（不再刷日志/耗电），
   置离线状态；之后由用户主动触发（唤醒/配置变更）或下次开机再试 */
#define WS_MAX_RECONNECT_FAILS 10
static volatile bool s_gave_up = false;

/* 空口假死自愈：拆 WiFi 重新关联的"无入站数据"闸门（毫秒）。
 * 2026-12-20 现场实测（同一台小米路由下的有线 PC 同时刻对同服务器 TCP 建连
 * 210 次只失败 1 次，而设备侧 SYN 13~60 秒无人应答）：这类静默是**设备空口
 * 数据通路假死**，重新关联是唯一能救回的手段，且实测关联后 3~9 秒通路就恢复。
 *   0 = 老行为（8 秒闸门）：静默本身常持续 13~60 秒，等于白等；
 *   1 = 早拆（3 秒闸门）：静默 3 秒 + 握手失败后立刻重新关联。
 * 编译期开关：改成 0 即回到老行为，两种的恢复耗时用串口 `WiFi强制重连` 到
 * `续推恢复，等待 Nms` 的差值对比。 */
#ifndef WS_EARLY_REASSOC
#define WS_EARLY_REASSOC 1
#endif
#define WS_DEAD_LINK_GATE_MS (WS_EARLY_REASSOC ? 3000 : 8000)

/* 绑定等待期标记（bind_retry_task 运行中）：此期间由探测任务独占 WS 启停，
   其它重连路径必须让路。定义提前，供 websocket_force_reconnect 判断。 */
static volatile bool s_bind_retry_running = false;

/* 网络是否已拿到 IP（用于区分"上电时序未就绪"和"服务端不可达"） */
static bool net_has_ip(void)
{
    char ip[16];
    return wifi_get_ip_str(ip, sizeof(ip));
}

static esp_websocket_client_handle_t s_client = NULL;
static bool s_is_connected = false;
static bool s_reconnect_pending = false;  // 防止重复创建重连任务
static SemaphoreHandle_t s_ws_mutex = NULL;  // websocket 互斥锁（保护重连/发送状态）
/* 发送 ↔ stop 互斥。
   Kconfig 里 CONFIG_ESP_WS_CLIENT_SEPARATE_TX_LOCK=y，用户发送（mic 上行 /
   回执文本）只拿库的 tx_lock，而 esp_websocket_client_stop() 拿的是
   client->lock 并在这里销毁 transport（TLS 上下文一起释放）。两条锁互不相斥，
   于是"一边上行、一边 stop"就会把 mbedtls 的 ssl 指针 free 掉后再去写——
   实测 panic：Core1 Load access fault，MEPC 落在 ssl_write→
   ssl_check_ctr_renegotiate（MTVAL=0，读的是已释放的 ssl）。
   这里加一把应用层发送锁：发送方拿锁再进库，stop 方拿锁再 stop，彻底串起来。
   发送侧用有限等待（2s > 最长 1.5s 发送超时），避免和 stop 侧互相等死锁。 */
static SemaphoreHandle_t s_tx_mutex = NULL;
#define WS_TX_LOCK_TIMEOUT_MS 2000

// 发送侧：超时拿不到就放弃本次发送（返回 false），绝不死等
// #region debug-point bypass-probe
char g_ws_host[64] = {0};
int g_ws_port = 0;
// #endregion

static bool ws_tx_lock(void){
    if (s_tx_mutex == NULL) return true;
    return xSemaphoreTake(s_tx_mutex, pdMS_TO_TICKS(WS_TX_LOCK_TIMEOUT_MS)) == pdPASS;
}

static void ws_tx_unlock(void)
{
    if (s_tx_mutex) xSemaphoreGive(s_tx_mutex);
}

// 延迟重连任务：服务端主动关闭后手动触发重连
// 注意：managed 版 esp_websocket_client 的 start() 要求 state < INIT，
// 必须先用 stop() 把 state 重置为 UNKNOW，否则 start 报 "The client has started"
// 且什么都不做（实测 config_updated 后重连失败、连接卡死）。
// 且 stop() 不能在 websocket 任务上下文调用（stop_wait_task 有检查），
// 因此 stop+start 都放在本独立任务中执行。
static void reconnect_task(void *arg)
{
    vTaskDelay(pdMS_TO_TICKS(500));
    // 重连握手需要连续收发：蓝牙 ACL 链路存在时，MIN_MODEM 省电会让 TLS
    // 握手反复超时（实测 errno=119 死循环），重连期间强制不省电。
    // 成功后无需恢复——power_manager 下次 set_active 会按会话状态重新设置。
    esp_wifi_set_ps(WIFI_PS_NONE);
    /* 串行化：同一时刻只允许一个 stop/start 在跑（见 s_recon_mutex 注释） */
    if (s_recon_mutex && xSemaphoreTake(s_recon_mutex, pdMS_TO_TICKS(1000)) != pdPASS) {
        ESP_LOGW(TAG, "已有重建任务在跑，本次跳过");
        if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
        s_reconnect_pending = false;
        if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
        vTaskDelete(NULL);
        return;
    }
    if (s_client) {
        /* TLS 收发缓冲在 PSRAM（CONFIG_MBEDTLS_EXTERNAL_MEM_ALLOC=y），AES 硬件加密
           走 DMA 时要在**内部 DMA 可用内存**里拿弹跳缓冲（每个 8KB 记录约 8KB+8KB）。
           实测断链重连时恰好撞上内部 DMA 池被显示/解码占满：
             esp-aes: Failed to allocate memory
             esp-tls-mbedtls: write error :-0x0084
           于是每 4 秒一次失败，25 秒续推窗口耗尽、播放直接中止（视频收尾释放内存
           后立刻又能连上，证明是瞬时内部内存不足，不是链路问题）。
           修法：连之前等内部 DMA 池回落到能放下一次弹跳缓冲（最多等 2 秒），
           拿到后再 start；这样不再用"失败重试"的方式去撞内存峰值。 */
        size_t dma_largest = heap_caps_get_largest_free_block(MALLOC_CAP_DMA | MALLOC_CAP_INTERNAL);
        if (dma_largest < 2 * 8192) {
            size_t dma0 = dma_largest;
            int64_t t_wait0 = esp_timer_get_time() / 1000;
            for (int i = 0; i < 20 && dma_largest < 2 * 8192; i++) {
                vTaskDelay(pdMS_TO_TICKS(100));
                dma_largest = heap_caps_get_largest_free_block(MALLOC_CAP_DMA | MALLOC_CAP_INTERNAL);
            }
            ESP_LOGW(TAG, "TLS 前等内部 DMA 池: 最大块 %uB→%uB（等 %lldms，内部堆 %uB）",
                     (unsigned)dma0, (unsigned)dma_largest,
                     (long long)(esp_timer_get_time() / 1000 - t_wait0),
                     (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL));
        }
        /* 只把 stop 关进发送锁：stop 会释放 TLS 上下文，必须等上行发完。
           start 绝不能包在里面——start 返回后新的 WS 任务马上就会在事件回调里
           发指令清单/连接确认，这时锁还被本任务攥着，只能等满 2 秒后失败，
           握手应答就丢了（实测设备连上后 9 秒又被断，之后 9 分钟不重连）。 */
        if (s_tx_mutex) xSemaphoreTake(s_tx_mutex, portMAX_DELAY);   // 等上行发完
        esp_websocket_client_stop(s_client);
        if (s_tx_mutex) xSemaphoreGive(s_tx_mutex);
        vTaskDelay(pdMS_TO_TICKS(100));  // 等状态稳定
        esp_err_t err = esp_websocket_client_start(s_client);
        if (err != ESP_OK) {
            ESP_LOGE(TAG, "重连启动失败: %s", esp_err_to_name(err));
        }
    }
    if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
    s_reconnect_pending = false;
    if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
    if (s_recon_mutex) xSemaphoreGive(s_recon_mutex);
    vTaskDelete(NULL);
}

// 强制重连 WebSocket:配置变更(config_updated)后调用,重新握手使新配置生效。
// 对已连接的连接,esp_websocket_client_start() 会先 stop 再 connect,触发完整重连流程。
void websocket_force_reconnect(void)
{
    // 绑定等待期由 bind_retry_task 统一控制探测节奏，其它路径不得抢着重连
    if (s_bind_retry_running) return;
    if (!s_client) {
        // 客户端不存在（配网期间被销毁 / 初始化失败 / 未配置服务端）：
        // 重建走 websocket_init，内部按服务器配置决定是否真的创建客户端。
        // 唤醒失败等用户触发路径都会走到这里，不能因客户端为空而静默返回。
        websocket_init();
        return;
    }
    if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
    if (s_reconnect_pending) {
        if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
        return;
    }
    // 用户主动触发 / 配置变更：退出"重连已停止"状态，重新开始计数
    if (s_gave_up) {
        s_gave_up = false;
        s_disconnect_count = 0;
        ESP_LOGW(TAG, "退出离线状态，重新尝试连接");
    }
    s_reconnect_pending = true;
    s_is_connected = false;
    if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
    ESP_LOGW(TAG, "配置已更新,强制重连 WebSocket 使新配置生效");
    // 栈放 PSRAM（内部 RAM 只剩几 KB 时，动态 2KB 内部栈会创建失败）
    BaseType_t ok = xTaskCreatePinnedToCoreWithCaps(
        reconnect_task, "ws_recon", 2048, NULL, 3, NULL,
        BOARD_TASK_CORE_1, BOARD_STACK_CAPS_AUDIO);
    if (ok != pdPASS) {
        // 内存不足建不了任务：必须清 pending，否则以后所有重连请求被这个
        // 标志永久卡死（表现为"服务端重连再也不动"）
        ESP_LOGE(TAG, "创建重连任务失败（内存不足），重置重连标志");
        if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
        s_reconnect_pending = false;
        if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
    }
}

bool websocket_is_offline(void)
{
    return s_gave_up;
}

static int64_t ws_last_activity_ms(void);   /* 提前声明：下面的快路要用 */

/* 立刻拆 WiFi 重新关联（空口假死自愈的"快路"）。 *
 * 慢路是现在的老逻辑：WS 连续 2 次握手失败（每次 3~5 秒）才判假死 → 实测静默
 * 3 秒后要到第 10 秒才真正重新关联。现场证据（2026-12-20）：静默本身只持续
 * 13~60 秒，重新关联后 3~9 秒通路就恢复——也就是说这 7 秒空等纯属浪费。
 * 由视频侧（已经用 3 秒无帧 + 旁路 TCP 探测双重确认）直接调这里，跳过两次
 * 握手失败的等待。保留 60 秒冷却与内存闸门，避免误判形成重连风暴。 */
void websocket_force_wifi_reassoc(const char *why)
{
    if (s_bind_retry_running) return;
    if (!wifi_is_connected()) return;      // 已经掉了：交给 wifi_force_reconnect 的正常路径
    int64_t tnow = esp_timer_get_time() / 1000;
    if (s_last_wifi_force_ms != 0 && tnow - s_last_wifi_force_ms <= 60000) {
        ESP_LOGW(TAG, "快路重关联被冷却跳过（%s，距上次 %llds）", why ? why : "?",
                 (long long)((tnow - s_last_wifi_force_ms) / 1000));
        return;
    }
    size_t ifree = heap_caps_get_free_size(MALLOC_CAP_INTERNAL);
    if (ifree < 8 * 1024) {
        ESP_LOGE(TAG, "快路重关联跳过：内部堆仅 %uB（TLS 会失败）", (unsigned)ifree);
        return;
    }
    s_last_wifi_force_ms = tnow;
    ESP_LOGE(TAG, "快路重关联：%s（静默 %llds，内部堆 %uB）", why ? why : "?",
             (long long)((tnow - ws_last_activity_ms()) / 1000), (unsigned)ifree);
    wifi_force_reconnect();
}

// 用户主动触发重连（唤醒失败、界面操作等）：清计数并从离线状态恢复
void websocket_reconnect_now(void)
{
    websocket_force_reconnect();
}

/* ── WS 看门狗（独立任务，不依赖任何事件回调/唤醒循环）───────────────
   实测直播断流后设备进入"再也连不回来"的死态：断联 30s 重建日志停在 80 秒，
   之后 9 分钟串口一条 WS 日志都没有（UI 刷新、麦克风都正常，说明整机没死），
   连"断联 5 分钟整机重启兜底"也没触发——那条兜底挂在 websocket_check_keepalive()
   里，一旦它的调用链被卡住就永远不会执行。
   这里用独立任务做三件事：
     1. 每 5 秒打一行状态（connected/pending/offline/wifi/ip/断联时长/内部堆），
        下次卡死直接看这一行就知道卡在哪个环节；
     2. 重连标志卡住超过 30 秒（重建任务被阻塞/创建失败）就强制解锁并重试；
     3. 断联超 5 分钟整机重启兜底搬到这里，确保一定执行。 */
static bool s_wd_started = false;
static bool s_wd_restarting = false;   // 已决定整机重启，别再重复打日志

static int64_t ws_last_activity_ms(void);   // 定义见 s_last_keepalive_ms 之后
void websocket_force_wifi_reassoc(const char *why);

static void ws_watchdog_task(void *arg)
{
    (void)arg;
    int64_t t_last_try = 0;
    int64_t t_pending_since = 0;   /* 首次看到 pending=1 的时刻（判断"卡住"必须从这里起算） */
    int tick = 0;
    for (;;) {
        vTaskDelay(pdMS_TO_TICKS(5000));
        tick++;
        int64_t now = esp_timer_get_time() / 1000;
        bool conn = s_is_connected;
        bool pending = s_reconnect_pending;
        bool offline = s_gave_up;
        bool has_client = (s_client != NULL);
        int64_t last_ok = ws_last_activity_ms();
        int64_t off_s = last_ok ? (now - last_ok) / 1000 : -1;
        /* 正常在线时 1 分钟一行（别刷屏），断链期间每 5 秒一行（卡死要看得见） */
        if (!conn || (tick % 12) == 0) {
            ESP_LOGW(TAG, "WS 看门狗: connected=%d pending=%d offline=%d client=%d wifi=%d ip=%d "
                          "断联 %llds 内部堆 %uB DMA最大块 %uB",
                     (int)conn, (int)pending, (int)offline, (int)has_client,
                     (int)wifi_is_connected(), (int)net_has_ip(), (long long)off_s,
                     (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL),
                     (unsigned)heap_caps_get_largest_free_block(MALLOC_CAP_DMA | MALLOC_CAP_INTERNAL));
        }
        if (conn || !has_client) {
            t_last_try = 0;
            t_pending_since = 0;
            continue;
        }
        /* 整机重启兜底（原路径可能被卡死的调用链拖住，这里必然执行） */
        if (last_ok != 0 && now - last_ok > WS_RESTART_AFTER_MS && !s_wd_restarting) {
            s_wd_restarting = true;
            ESP_LOGE(TAG, "WS 看门狗: 断联超 %d 分钟仍未恢复，整机重启兜底",
                     (int)(WS_RESTART_AFTER_MS / 60000));
            vTaskDelay(pdMS_TO_TICKS(300));
            esp_restart();
        }
        /* 重连标志卡死：pending 连续 30 秒没落地才判定卡死。
           之前用 t_last_try 判，断开后第一次巡检（t_last_try 刚被清 0）就
           立刻成立，会多派一个重连任务和正常那条抢 stop/start，实测打出
           "Client was not started"/"The client has started" 并把一次 6 秒的
           接收停顿放大成断链。 */
        if (!pending) {
            t_pending_since = 0;
        } else if (t_pending_since == 0) {
            t_pending_since = now;
        }
        if (pending && t_pending_since != 0 && now - t_pending_since > 30000) {
            ESP_LOGW(TAG, "WS 看门狗: 重连标志卡住超 30 秒，强制解锁并重新发起");
            if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
            s_reconnect_pending = false;
            if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
            pending = false;
            t_pending_since = 0;
        }
        if (!pending && (t_last_try == 0 || now - t_last_try > 30000)) {
            t_last_try = now;
            websocket_force_reconnect();
        }
    }
}

/* 配网前销毁 WS 客户端：释放 6KB 任务栈 + 传输缓冲（内部 RAM）。
   设置页 AP 配网在满负荷状态（音频/唤醒已运行，内部 RAM 仅 ~9KB）下进入，
   AP 热点 + HTTP 服务（8KB 栈）拿不到内存 → "开不了热点"。
   取消配网、WiFi 恢复后由 websocket_on_network_up 自动重建客户端并重连。 */
void websocket_shutdown_for_provisioning(void)
{
    esp_websocket_client_handle_t c;
    if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
    c = s_client;
    s_client = NULL;          // 先摘除：事件处理器与重连路径立即失效，防止 use-after-free
    s_is_connected = false;
    s_gave_up = false;        // 重建后从干净状态开始（之前"离线"状态不再有意义）
    if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
    if (c) {
        ESP_LOGW(TAG, "销毁 WebSocket 客户端，释放内存");
        if (s_tx_mutex) xSemaphoreTake(s_tx_mutex, portMAX_DELAY);   // 等上行发完
        esp_websocket_client_destroy(c);
        if (s_tx_mutex) xSemaphoreGive(s_tx_mutex);
    }
}

/* WiFi 拿到 IP 后调用。
   上电时 WebSocket 客户端可能先于 DHCP 创建（保证开机菜单不被联网阻塞），
   首次连接失败后库任务可能停摆；网络就绪时主动重建一次，避免"永远连不上"。 */
void websocket_on_network_up(void)
{
    if (!s_client) {
        // 配网期间客户端被销毁，或用户未配置服务端地址（websocket_init
        // 内部会按配置决定是否创建客户端）；WiFi 恢复后在这里重建并连接
        websocket_init();
        return;
    }
    if (s_is_connected || s_gave_up || s_reconnect_pending) return;
    ESP_LOGI(TAG, "网络已就绪，立即重建 WebSocket 连接");
    websocket_force_reconnect();
}

// 停止客户端（不能在 websocket 事件任务上下文调用 stop）
static void ws_stop_task(void *arg)
{
    (void)arg;
    if (s_client) {
        if (s_tx_mutex) xSemaphoreTake(s_tx_mutex, portMAX_DELAY);   // 等上行发完
        esp_websocket_client_stop(s_client);
        if (s_tx_mutex) xSemaphoreGive(s_tx_mutex);
    }
    if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
    s_reconnect_pending = false;
    if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
    vTaskDelete(NULL);
}

/* 连续重连失败达到上限：停止自动重连，保留离线状态（供 UI 显示），
   不再周期刷新日志/耗电。重启或用户主动触发才会再试。 */
static void ws_enter_offline(void)
{
    if (s_gave_up) return;
    s_gave_up = true;
    ESP_LOGE(TAG, "连续 %d 次重连失败，停止自动重连（离线，等待用户主动触发或下次开机）",
             WS_MAX_RECONNECT_FAILS);
    display_show_status("离线：重连已停止");
    xTaskCreate(ws_stop_task, "ws_stop", 2048, NULL, 3, NULL);
}
static bool s_music_streaming = false;    // 音乐推流模式(play_audio + tts_task_id="play_music")
static char s_server_http_base[256] = {0}; // HTTP 基础 URL（用于 OTA 查询）
static bool s_ota_checked = false;         // OTA 是否已检查过（仅首次连接检查）
// OTA 检查任务栈：编译期静态预留（BSS，内部 RAM 天然连续）。
// 动态创建 6KB 内部栈在开机 ~5 秒后必然失败（内部剩余 11-17KB 但最大连续块
// 只有 4-5KB，重试 30 秒也拿不到）。静态预留彻底绕开堆碎片；任务为一次性
// 自删除，栈内存保留复用（每台设备只需 6KB，换取 OTA 检查/表情下载稳定可用）。
static StackType_t s_ota_task_stack[6144 / sizeof(StackType_t)];
static StaticTask_t s_ota_task_tcb;
// OTA 检查任务创建失败后的重试定时器（上电初期内存紧张，8KB 任务栈可能分配失败）
static esp_timer_handle_t s_ota_check_retry_timer = NULL;
#define OTA_CHECK_RETRY_DELAY_US (30 * 1000 * 1000)  // 30 秒后重试

// 排空完成后执行的动作类型
typedef enum {
    DRAIN_ACTION_NONE,       // 无操作，由 send_audio_over() 处理
    DRAIN_ACTION_CONTINUE,   // 连续对话（"02"）
    DRAIN_ACTION_SESSION_END,// 会话结束继续（"03"）
} drain_action_t;
static drain_action_t s_drain_action = DRAIN_ACTION_NONE;

// 音频播放状态
static bool s_audio_playing = false;
static bool s_audio_over_sent = false;  // 防止重复发送 client_out_audio_over
char s_current_session_id[5] = "0001";
char s_current_tts_task_id[16] = "";
static esp_timer_handle_t s_drain_check_timer = NULL;
static int64_t s_last_keepalive_ms = 0;  // 上次收到 keepalive 的时间

/* 链路"最后一次活着"的时刻：成功连接时刻与最后一条入站报文取较晚者。
 *
 * 只拿 s_last_success_ms 当基线，等于把"连接时长"当成"断联时长"：一条跑了
 * 90 秒以上的健康推流，只要应用层主动 force_reconnect 一次（connected 变
 * false），90 秒射频假死判据立刻成立，把好好的 WiFi 拆掉重关联——实测直播
 * 111 秒时整条链路被自己掐断约 11 秒，服务端判定链路静默直接收尾。
 * 入站数据（含推流期二进制帧、keepalive）会刷新 s_last_keepalive_ms，
 * 用它做基线才能表达"真的多久没收到任何东西"。 */
static int64_t ws_last_activity_ms(void)
{
    int64_t connected_at = s_last_success_ms;
    int64_t rx_at;
    if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
    rx_at = s_last_keepalive_ms;
    if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
    return (rx_at > connected_at) ? rx_at : connected_at;
}

/* 应用层心跳超时门限：默认 45s（服务端 30s 一次 keepalive，留余量）。
   媒体推流期间由 video_commands 调到 6s：推流时数据是连续的，一旦 6s
   一点数据都没有就是"假在线"，立刻重连（不等 15s 读超时）。 */
static volatile int s_keepalive_timeout_ms = 45000;
// 唤醒响应超时检测：发送 start 后若超过阈值未收到服务端任何数据，判定连接半开并主动重连
static volatile bool s_wakeup_pending = false;
static int64_t s_wakeup_sent_ms = 0;
/* transport 读超时（socket errno=EAGAIN）不是"链路真的断了"：服务端一段时间
   没发任何数据（绘本一页音频整段推完后静默等回执、插画生成等），客户端库把它
   当读错误 abort。这类断开不该掐掉已经收到、正在播的音频——本地缓冲还能播完。 */
static volatile int64_t s_read_timeout_us = 0;

static bool ws_keep_playing_after_drop(void)
{
    if (!audio_spk_is_playing()) {
        return false;
    }
    int64_t t = s_read_timeout_us;
    // 只认 3 秒内的读超时：更早的记录说明是另一回事，照旧停播
    return (t > 0 && esp_timer_get_time() - t < 3 * 1000 * 1000);
}

static void send_audio_over(void);  // 前向声明
static void send_audio_over_internal(const char *session_status);  // 前向声明

// 定时检查音频播放完成，不等 keepalive（keepalive 间隔 5s，唤醒音频可能 <2s）
static void drain_check_timer_cb(void *arg)
{
    if (!audio_spk_check_drain_done()) {
        return;
    }
    // 排空完成
    if (s_drain_check_timer) {
        esp_timer_stop(s_drain_check_timer);
    }

    if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
    drain_action_t action = s_drain_action;
    s_drain_action = DRAIN_ACTION_NONE;
    s_audio_playing = false;
    if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);

    if (action == DRAIN_ACTION_CONTINUE) {
	        // 二进制 "02" (SID_TTS_END_RESTART)：继续对话，与 Arduino wakeUp("continue") 一致
	        // 服务端发完 "02" 结束帧后会自动发 iat_start，无需客户端主动 start（避免与服务端
	        // _start_next_asr 竞态）。这里只停止唤醒监听，等 iat_start 启动麦克风。
	        audio_spk_stop();
	        vTaskDelay(pdMS_TO_TICKS(50));
	        // tts_task_id 已在二进制处理器中清除（与 Arduino 一致）
	        send_audio_over_internal("02");
	        // Arduino wakeUp("continue"): esp_ai_session_id = ""
	        // 清除旧 session_id，新 session_start 会设置新的
	        if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
	        s_current_session_id[0] = '\0';
	        s_audio_over_sent = false;  // 新会话重置发送标志
	        if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
	        // 注意：不在这里调用 wakeup_pause()！WakeNet 已在上一轮 iat_end 重建并运行，
	        // 这里提前销毁会导致 WakeNet 永久失效（需等 iat_end 才能重建）。
	        // iat_start 处理器内部会检查 WakeNet 状态并自行暂停。
	        display_show_status("聆听中");
        display_show_emotion("聆听中");
        display_show_text("");
        status_led_set_mode(STATUS_LED_MODE_LISTENING);
    } else if (action == DRAIN_ACTION_SESSION_END) {
        // 二进制 "03" (SID_TTS_END)：会话结束，与 Arduino SID_TTS_END 一致
        // Arduino 流程：wait_mp3_player_done → send over("03") → clear tts_task_id → session_end
        audio_spk_stop();
        vTaskDelay(pdMS_TO_TICKS(50));
        // 确保麦克风已停止（应已在 iat_end 中停止，此处为安全兜底）
        audio_mic_stop();
        // 发送时保留 tts_task_id（Arduino 在发送后才清除）
        send_audio_over_internal("03");
        // 发送后清除 tts_task_id（与 Arduino 一致）
        s_current_tts_task_id[0] = '\0';
        // 会话结束，恢复语音唤醒
        wakeup_resume();
        power_manager_set_active(false);  // 回待机省电（WiFi modem sleep）
        display_show_status("等待唤醒...");
        display_show_emotion("休息中");
        display_show_text("");
    } else {
        send_audio_over();
    }
}


// ID3v2 标签大小缓存（原始 helix 解码器内部自己会跳过 ID3，此处仅做优化预跳过）
static int s_id3_skip_size = 0;
// 音频帧计数（限流诊断日志用）
static uint32_t s_bin_frame_count = 0;

// ==================== 唤醒提示音缓存 ====================
// 服务端连接时以 BIN 帧下发唤醒提示音缓存（与 Arduino SID_TONE_CACHE/SID_WAKEUP_REP_CACHE 一致）：
//   session_id="1000" = 唤醒"叮"声  → s_cache_tone
//   session_id="1001" = 唤醒问候语  → s_cache_greeting
// 唤醒时（handle_wakeup）本地播放，不依赖服务端实时下发。
#define CACHE_AUDIO_MAX (512 * 1024)   // 单条缓存上限 512KB
static uint8_t *s_cache_tone = NULL;
static size_t s_cache_tone_len = 0, s_cache_tone_cap = 0;
static uint8_t *s_cache_greeting = NULL;
static size_t s_cache_greeting_len = 0, s_cache_greeting_cap = 0;
// 缓存持有者计数（websocket_cache_get_* 返回裸指针后，主任务可能仍在播放中）。
// 引用计数归零前 websocket_cache_clear 延迟释放、append 拒绝 realloc，
// 否则 clear/realloc 会使播放方手中的指针悬空（use-after-free）。
static int s_cache_refcnt = 0;
static bool s_cache_clear_pending = false;

// 须持有 s_ws_mutex 调用
static void cache_clear_locked(void)
{
    if (s_cache_tone) { free(s_cache_tone); s_cache_tone = NULL; }
    s_cache_tone_len = 0; s_cache_tone_cap = 0;
    if (s_cache_greeting) { free(s_cache_greeting); s_cache_greeting = NULL; }
    s_cache_greeting_len = 0; s_cache_greeting_cap = 0;
    s_cache_clear_pending = false;
}

// 追加缓存数据（内部加锁；播放持有期间跳过，避免 realloc 使指针失效）
static void cache_audio_append(uint8_t **buf, size_t *len, size_t *cap,
                               const uint8_t *data, size_t data_len)
{
    if (data_len == 0) return;
    if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
    if (s_cache_refcnt > 0) {
        if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
        ESP_LOGW(TAG, "缓存正在播放中，跳过追加 %d bytes", (int)data_len);
        return;
    }
    bool ok = true;
    if (*len + data_len <= CACHE_AUDIO_MAX) {
        if (*len + data_len > *cap) {
            size_t new_cap = *cap ? *cap * 2 : 4096;
            while (new_cap < *len + data_len) new_cap *= 2;
            if (new_cap > CACHE_AUDIO_MAX) new_cap = CACHE_AUDIO_MAX;
            uint8_t *nb = realloc(*buf, new_cap);
            if (!nb) {
                ok = false;
            } else {
                *buf = nb;
                *cap = new_cap;
            }
        }
        if (ok) {
            memcpy(*buf + *len, data, data_len);
            *len += data_len;
        }
    }
    if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
    if (!ok) ESP_LOGW(TAG, "缓存 realloc 失败，丢弃 %d bytes", (int)data_len);
}

// 清空唤醒提示音缓存（重连/断开时调用；播放持有期间延迟到 release 后执行）
void websocket_cache_clear(void)
{
    if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
    if (s_cache_refcnt > 0) {
        s_cache_clear_pending = true;
    } else {
        cache_clear_locked();
    }
    if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
}

// 获取唤醒"叮"声缓存（未缓存返回 false）。返回的指针在
// websocket_cache_release() 之前有效，期间服务端不会释放/改动该缓冲。
bool websocket_cache_get_tone(const uint8_t **data, size_t *len)
{
    bool ok = false;
    if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
    if (s_cache_tone_len > 0) {
        *data = s_cache_tone;
        *len = s_cache_tone_len;
        s_cache_refcnt++;
        ok = true;
    }
    if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
    return ok;
}

// 获取唤醒问候语缓存（未缓存返回 false）。生命周期同 websocket_cache_get_tone。
bool websocket_cache_get_greeting(const uint8_t **data, size_t *len)
{
    bool ok = false;
    if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
    if (s_cache_greeting_len > 0) {
        *data = s_cache_greeting;
        *len = s_cache_greeting_len;
        s_cache_refcnt++;
        ok = true;
    }
    if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
    return ok;
}

// 释放 websocket_cache_get_* 获取的引用（播放完成后必须调用）
void websocket_cache_release(const uint8_t *data)
{
    (void)data;
    if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
    if (s_cache_refcnt > 0) s_cache_refcnt--;
    if (s_cache_refcnt == 0 && s_cache_clear_pending) {
        cache_clear_locked();
    }
    if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
}

static uint8_t *s_bin_msg_buf = NULL;
static size_t s_bin_msg_buf_cap = 0;
static size_t s_bin_msg_expected_len = 0;
static size_t s_bin_msg_received_len = 0;
// 文本消息分片重组缓冲。
// esp_websocket_client 的接收缓冲只有 4KB（见 websocket_cfg.buffer_size），
// 超过它的帧会被拆成多个 DATA 事件上报，续片 payload_offset > 0。
// 原来文本分支对**每一片**单独 cJSON_Parse，长报文必然解析失败并被静默丢弃：
// 例如 make_app 下发整段 Lua 的 sd_write（5~8KB）→ 设备什么都没收到 →
// 服务端等不到 device_state_result 只能超时重试 → 用户看到"游戏没做出来"。
static char *s_txt_msg_buf = NULL;
static size_t s_txt_msg_buf_cap = 0;
static size_t s_txt_msg_expected_len = 0;
static size_t s_txt_msg_received_len = 0;
// 当前分片消息的首片 op（esp_websocket_client 续片上报 op_code=0x00，
// 须按首片 op 路由到文本/二进制处理，见 WEBSOCKET_EVENT_DATA）
static uint8_t s_rx_msg_op = 0;

/* 文本分片重组：收全返回 true，并通过 out_ptr/out_len 给出完整报文
   （单帧小报文直接指回 data->data_ptr，不拷贝）。
   与 handle_audio_binary_event 的二进制重组同构。 */
static bool ws_text_reassemble(const esp_websocket_event_data_t *data,
                               const char **out_ptr, size_t *out_len)
{
    if (data->payload_len <= 0 || data->data_len <= 0) {
        return false;
    }
    size_t total  = (size_t)data->payload_len;
    size_t offset = (size_t)data->payload_offset;
    size_t len    = (size_t)data->data_len;

    if (offset == 0 && len == total) {
        // 常见情况：一帧装得下，不需要拼
        s_txt_msg_expected_len = 0;
        s_txt_msg_received_len = 0;
        *out_ptr = data->data_ptr;
        *out_len = len;
        return true;
    }

    if (offset == 0) {
        s_txt_msg_expected_len = total;
        s_txt_msg_received_len = 0;
        // +1 给 '\0'：cJSON_ParseWithLength 不需要，但日志/字符串比较要
        if (s_txt_msg_buf_cap < total + 1) {
            char *nb = (char *)realloc(s_txt_msg_buf, total + 1);
            if (!nb) {
                ESP_LOGE(TAG, "文本重组缓冲分配失败: %d 字节", (int)(total + 1));
                free(s_txt_msg_buf);
                s_txt_msg_buf = NULL;
                s_txt_msg_buf_cap = 0;
                s_txt_msg_expected_len = 0;
                return false;
            }
            s_txt_msg_buf = nb;
            s_txt_msg_buf_cap = total + 1;
        }
    }

    if (!s_txt_msg_buf || s_txt_msg_expected_len != total ||
        offset + len > s_txt_msg_expected_len) {
        ESP_LOGW(TAG, "丢弃异常文本分片: off=%d len=%d total=%d expected=%d",
                 (int)offset, (int)len, (int)total, (int)s_txt_msg_expected_len);
        s_txt_msg_expected_len = 0;
        s_txt_msg_received_len = 0;
        return false;
    }

    memcpy(s_txt_msg_buf + offset, data->data_ptr, len);
    size_t end = offset + len;
    if (end > s_txt_msg_received_len) {
        s_txt_msg_received_len = end;
    }
    if (s_txt_msg_received_len < s_txt_msg_expected_len) {
        return false;   // 还没收全，等续片
    }
    s_txt_msg_buf[s_txt_msg_expected_len] = '\0';
    *out_ptr = s_txt_msg_buf;
    *out_len = s_txt_msg_expected_len;
    return true;
}

// 发送音频播放完成确认（纯发送，不包含显示清理）
// session_status: "02" = 继续对话, "03" = 会话结束
static void send_audio_over_internal(const char *session_status)
{
    char msg[128];
    if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
    if (s_audio_over_sent) {
        if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
        return;  // 已发送，不重复
    }
    s_audio_over_sent = true;
    snprintf(msg, sizeof(msg),
             "{\"type\":\"client_out_audio_over\",\"session_id\":\"%s\",\"session_status\":\"%s\",\"tts_task_id\":\"%s\"}",
             s_current_session_id, session_status, s_current_tts_task_id);
    if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
    ESP_LOGI(TAG, "发送音频播放完成: %s", msg);
    websocket_send_text(msg);
}

// 播放异常终止（spk_task 看门狗超时等）由 audio.c 调用：
// 与正常 over 相同的完整格式（含 session_id/tts_task_id），服务端才能正确配对会话
void websocket_notify_playback_failed(void)
{
    send_audio_over_internal("03");
}

// 发送音频播放完成确认 + 清理显示
static void send_audio_over(void)
{
    // 守卫：只在音频播放中或会话结束时才发送
    if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
    bool skip = (!s_audio_playing && s_drain_action == DRAIN_ACTION_NONE);
    if (skip) {
        s_audio_playing = false;
    }
    if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
    if (skip) {
        ESP_LOGW(TAG, "音频已停止，跳过发送 client_out_audio_over");
        if (s_drain_check_timer) {
            esp_timer_stop(s_drain_check_timer);
        }
        return;
    }
    send_audio_over_internal("03");
    if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
    s_audio_playing = false;
    if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
    // 停止 drain 检查定时器
    if (s_drain_check_timer) {
        esp_timer_stop(s_drain_check_timer);
    }
    // 不在这里恢复语音唤醒！Arduino 版本在 session_end 后才恢复
    // iat_start 会到来，此时 WakeNet 应保持暂停状态
    display_show_status("等待唤醒...");
    display_show_emotion("休息中");
    display_show_text("");  // 清除底部字幕
    status_led_set_mode(STATUS_LED_MODE_OFF);
}

static void handle_audio_binary_message(const uint8_t *payload, size_t len)
{
    // 记录所有二进制帧（用于调试）
    ESP_LOGD(TAG, "Binary frame: len=%d, first bytes: %02x %02x %02x %02x %02x %02x",
             (int)len,
             len > 0 ? payload[0] : 0, len > 1 ? payload[1] : 0,
             len > 2 ? payload[2] : 0, len > 3 ? payload[3] : 0,
             len > 4 ? payload[4] : 0, len > 5 ? payload[5] : 0);

    // 所有服务器统一使用 6 字节头部格式（与 Arduino 客户端完全一致）
    //   session_id(4 bytes) + status(2 bytes) + audio_data
    if (len < 6) {
        return;
    }

    char session_id[5] = {0};
    char status[3] = {0};
    memcpy(session_id, payload, 4);
    memcpy(status, payload + 4, 2);

    const uint8_t *audio_data = payload + 6;
    size_t audio_len = len - 6;

    /* 网络边下边播（video_net_play）：复用同一套 6 字节头，
         "2000" = JPEG 帧（子头 6 字节：seq/total/fps/flags）
         "2001" = MP3 原始字节块（status="03" 表示音轨结束）
       播放期间不会有会话音频，直接投递给视频模块的环形缓冲即可；
       没在播时投递函数返回 false，帧被丢弃（等价于跳帧）。 */
    if (memcmp(session_id, "2000", 4) == 0) {
        video_net_push_frame(audio_data, audio_len);
        return;
    }
    if (memcmp(session_id, "2001", 4) == 0) {
        video_net_push_audio(audio_data, audio_len, memcmp(status, "03", 2) == 0);
        return;
    }

    // 对讲 PCM 帧（session_id="3000"）：对端麦克风的 16kHz/16bit/mono 原始 PCM，
    // 直接写入扬声器（不经过 MP3 解码），与 status 无关
    if (memcmp(session_id, "3000", 4) == 0) {
        if (audio_len > 0) {
            audio_spk_write_pcm(audio_data, audio_len);
        }
        return;
    }

    // 唤醒提示音缓存帧（对齐 Arduino SID_TONE_CACHE="1000" / SID_WAKEUP_REP_CACHE="1001"）：
    // 服务端连接时下发，存入缓存供唤醒时播放，不直接播放（否则会混入连接提示音乱响）
    if (memcmp(session_id, "1000", 4) == 0) {
        cache_audio_append(&s_cache_tone, &s_cache_tone_len, &s_cache_tone_cap, audio_data, audio_len);
        return;
    }
    if (memcmp(session_id, "1001", 4) == 0) {
        cache_audio_append(&s_cache_greeting, &s_cache_greeting_len, &s_cache_greeting_cap, audio_data, audio_len);
        return;
    }

    // 限流诊断日志：默认日志级别(INFO)下也能确认二进制音频帧是否到达设备
    // 每 50 帧打印一次，避免刷屏
    if (audio_len > 0 && (s_bin_frame_count++ % 50) == 0) {
        ESP_LOGD(TAG, "收到音频数据帧#%u: len=%d status=%.2s", (unsigned)(s_bin_frame_count - 1), (int)audio_len, status);
    }

    if (audio_len >= 3 && audio_data[0] == 'I' && audio_data[1] == 'D' && audio_data[2] == '3') {
        ESP_LOGD(TAG, "New MP3 stream with ID3 tag");
        if (audio_len >= 10) {
            size_t sz = ((audio_data[6] & 0x7F) << 21) |
                        ((audio_data[7] & 0x7F) << 14) |
                        ((audio_data[8] & 0x7F) << 7) |
                        (audio_data[9] & 0x7F);
            int id3_total = 10 + (int)sz;
            // 上限验证：ID3v2 标签通常不超过 1MB，异常值则忽略
            if (id3_total > 0 && id3_total <= 1024 * 1024) {
                s_id3_skip_size = id3_total;
                ESP_LOGD(TAG, "ID3v2 tag size: %d bytes", s_id3_skip_size);
            } else {
                s_id3_skip_size = 0;
                ESP_LOGW(TAG, "ID3v2 tag size %d out of range, ignoring", id3_total);
            }
        }
    }

    if (s_id3_skip_size > 0) {
        if ((int)audio_len <= s_id3_skip_size) {
            s_id3_skip_size -= (int)audio_len;
            audio_len = 0;
        } else {
            audio_data += s_id3_skip_size;
            audio_len -= s_id3_skip_size;
            s_id3_skip_size = 0;
            ESP_LOGD(TAG, "ID3 skip complete, audio bytes: %d", (int)audio_len);
        }
    }

    if (audio_len > 0) {
        ESP_LOGD(TAG, "Audio data: %d bytes", (int)audio_len);
        audio_spk_write(audio_data, audio_len);
    }

    // 处理音频帧状态（与 Arduino 一致）
    // "02" = TTS 结束，需要继续对话 → 自动开始下一轮 ASR
    // "03" = TTS 结束，无需继续 → 进入待机
    if (memcmp(status, "01", 2) == 0) {
        // TTS 片段结束（SID_TTS_CHUNK_END），与 Arduino 一致：清除 tts_task_id
        ESP_LOGD(TAG, "TTS chunk end");
        if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
        s_current_tts_task_id[0] = '\0';
        if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
    } else if (memcmp(status, "02", 2) == 0) {
        ESP_LOGI(TAG, "TTS 结束，继续下一轮对话");
        // 与 Arduino SID_TTS_END_RESTART 一致：
        // 1. 先清除 tts_task_id（Arduino 在 wait_mp3_player_done 之前清除）
        if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
        s_current_tts_task_id[0] = '\0';
        // 2. 设置 drain action，等待音频播完后由 drain_check_timer_cb 处理
        s_audio_playing = false;
        s_drain_action = DRAIN_ACTION_CONTINUE;
        if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
        // 启动 drain 定时器，等待音频播完后再处理连续对话
        audio_spk_wait_drain();
        if (!s_drain_check_timer) {
            const esp_timer_create_args_t timer_args = {
                .callback = drain_check_timer_cb,
                .name = "drain_check",
            };
            esp_err_t tr = esp_timer_create(&timer_args, &s_drain_check_timer);
            if (tr != ESP_OK) {
                ESP_LOGE(TAG, "Failed to create drain_check timer: %s", esp_err_to_name(tr));
                return;
            }
        }
        esp_timer_start_periodic(s_drain_check_timer, 200000);
    } else if (memcmp(status, "03", 2) == 0) {
        ESP_LOGI(TAG, "TTS 结束，本轮对话完成 (payload=%d bytes)", (int)audio_len);
        // 与 Arduino SID_TTS_END 一致：
        // 不在此处清除 tts_task_id（Arduino 在发送 over 后才清除）
        // drain_check_timer_cb 会在音频播完后发送 over("03") 并清除 tts_task_id
        if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
        s_drain_action = DRAIN_ACTION_SESSION_END;
        s_audio_playing = false;
        if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
        // 不能阻塞 WebSocket 回调！改用 drain 定时器
        audio_spk_wait_drain();
        if (!s_drain_check_timer) {
            const esp_timer_create_args_t timer_args = {
                .callback = drain_check_timer_cb,
                .name = "drain_check",
            };
            esp_err_t tr = esp_timer_create(&timer_args, &s_drain_check_timer);
            if (tr != ESP_OK) {
                ESP_LOGE(TAG, "Failed to create drain_check timer: %s", esp_err_to_name(tr));
                return;
            }
        }
        esp_timer_start_periodic(s_drain_check_timer, 200000);
    }
}

/* ── net_bench：纯下行吞吐测速状态（指令实现在 commands/net_bench_commands.c）──
   开启后二进制帧只累加字节数，不重排、不进音频缓冲、不落 SD、不解码，
   用来把"网络下行能力"和"SD 写入/解码/播放"彻底拆开测。
   断言：本状态只在 WebSocket 事件任务里读写，volatile 足够（无跨核并发需求）。 */
static volatile bool s_nb_active = false;
static volatile uint32_t s_nb_bytes = 0;
static volatile uint32_t s_nb_frames = 0;
static int64_t s_nb_t0 = 0;

bool net_bench_is_active(void)
{
    return s_nb_active;
}

void net_bench_start(uint32_t secs)
{
    (void)secs;  // 计时由指令层的一次性定时器负责，这里只清计数
    s_nb_bytes = 0;
    s_nb_frames = 0;
    s_nb_t0 = esp_timer_get_time();
    s_nb_active = true;
}

void net_bench_stop(uint32_t *bytes, uint32_t *frames, uint32_t *ms)
{
    s_nb_active = false;
    if (bytes)  *bytes  = s_nb_bytes;
    if (frames) *frames = s_nb_frames;
    if (ms)     *ms     = (uint32_t)((esp_timer_get_time() - s_nb_t0) / 1000);
}

static void handle_audio_binary_event(const esp_websocket_event_data_t *data)
{
    // 测速期间只数字节：分片直接丢弃，不拼包（拼包会 malloc + memcpy，掩盖真实吞吐）
    if (s_nb_active) {
        s_nb_bytes += (uint32_t)data->data_len;
        if (data->payload_offset == 0) {
            s_nb_frames++;
        }
        return;
    }

    ESP_LOGD(TAG, "Binary event: payload_len=%d, offset=%d, data_len=%d",
             (int)data->payload_len, (int)data->payload_offset, (int)data->data_len);
    if (data->payload_len <= 0) {
        return;
    }

    size_t payload_len = (size_t)data->payload_len;
    size_t offset = (size_t)data->payload_offset;
    size_t data_len = (size_t)data->data_len;

    if (offset == 0 && data_len == payload_len) {
        /* 对账：单包到达的视频消息（未分片），与服务端发送前的 len+crc 一一对应 */
        static int s_vlog_single = 0;
        if (s_vlog_single < 20 && payload_len > 12 &&
            memcmp(data->data_ptr, "2000", 4) == 0) {
            s_vlog_single++;
            ESP_LOGW(TAG, "WS视频消息: 单包 %uB jpeg %uB crc=%08x",
                     (unsigned)payload_len, (unsigned)(payload_len - 12),
                     (unsigned)esp_rom_crc32_le(0, (const uint8_t *)data->data_ptr + 12,
                                                (uint32_t)(payload_len - 12)));
        }
        handle_audio_binary_message((const uint8_t *)data->data_ptr, data_len);
        return;
    }

    if (offset == 0) {
        s_bin_msg_expected_len = payload_len;
        s_bin_msg_received_len = 0;
        if (s_bin_msg_buf_cap < payload_len) {
            uint8_t *new_buf = (uint8_t *)realloc(s_bin_msg_buf, payload_len);
            if (!new_buf) {
                ESP_LOGE(TAG, "Failed to allocate WS binary reassembly buffer: %d bytes", (int)payload_len);
                free(s_bin_msg_buf);
                s_bin_msg_buf = NULL;
                s_bin_msg_buf_cap = 0;
                s_bin_msg_expected_len = 0;
                return;
            }
            s_bin_msg_buf = new_buf;
            s_bin_msg_buf_cap = payload_len;
        }
    }

    if (!s_bin_msg_buf || s_bin_msg_expected_len != payload_len ||
        offset + data_len > s_bin_msg_expected_len) {
        ESP_LOGW(TAG, "Drop malformed WS binary fragment: off=%d len=%d total=%d expected=%d",
                 (int)offset, (int)data_len, (int)payload_len, (int)s_bin_msg_expected_len);
        s_bin_msg_expected_len = 0;
        s_bin_msg_received_len = 0;
        return;
    }

    if (data_len > 0) {
        memcpy(s_bin_msg_buf + offset, data->data_ptr, data_len);
        size_t end = offset + data_len;
        if (end > s_bin_msg_received_len) {
            s_bin_msg_received_len = end;
        }
    }

    if (s_bin_msg_received_len >= s_bin_msg_expected_len) {
        /* 对账：分片拼装出来的视频消息，打印声明长度/实际拼装长度/crc */
        static int s_vlog_frag = 0;
        if (s_vlog_frag < 20 && s_bin_msg_expected_len > 12 &&
            memcmp(s_bin_msg_buf, "2000", 4) == 0) {
            s_vlog_frag++;
            size_t jl = s_bin_msg_expected_len - 12;
            ESP_LOGW(TAG, "WS视频消息: 分片拼装 声明 %uB 实拼 %uB jpeg %uB crc=%08x",
                     (unsigned)s_bin_msg_expected_len,
                     (unsigned)s_bin_msg_received_len, (unsigned)jl,
                     (unsigned)esp_rom_crc32_le(0, s_bin_msg_buf + 12, (uint32_t)jl));
        }
        handle_audio_binary_message(s_bin_msg_buf, s_bin_msg_expected_len);
        s_bin_msg_expected_len = 0;
        s_bin_msg_received_len = 0;
    }
}

/* 表情下载延后重试：设备待绑定、会话进行中或内部内存不足时，30 秒后再看一次。
   门槛 5000/2500（与 ota_check_task 一致）：下载崩溃的真正根因是 SPIFFS 队列
   类型错误（代码字节被当函数指针），memfix19 已修；HTTP 缓冲压到 2KB 后
   3KB 最大连续块即可下载。 */
static volatile bool s_emoji_retry_running = false;

static void emoji_retry_task(void *arg)
{
    (void)arg;
    for (int i = 0; i < 10; i++) {
        vTaskDelay(pdMS_TO_TICKS(30000));
        if (device_bind_pending()) {
            ESP_LOGI(TAG, "表情下载延后(%d/10)：等待绑定完成", i + 1);
            continue;
        }
        if (audio_mic_is_running() || audio_spk_is_playing() || ota_is_updating()) {
            ESP_LOGI(TAG, "表情下载延后(%d/10)：会话/OTA 进行中", i + 1);
            continue;
        }
        long fi = (long)heap_caps_get_free_size(MALLOC_CAP_INTERNAL);
        long lb = (long)heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL);
        if (fi < 5000 || lb < 2500) {
            ESP_LOGW(TAG, "表情下载延后(%d/10)：内部RAM不足 free=%ld largest=%ld",
                     i + 1, fi, lb);
            continue;
        }
        ESP_LOGI(TAG, "重试表情下载(%d/10)", i + 1);
        download_gifs();
        if (gif_download_is_busy()) {
            // 等下载结束后补做 OTA 检查：首次启动时因内存不足跳过了 OTA，
            // 只下表情不查 OTA 会让设备永远收不到升级提示。
            for (int w = 0; w < 360 && gif_download_is_busy(); w++) {
                vTaskDelay(pdMS_TO_TICKS(500));
            }
            if (!gif_download_is_busy()) {
                ESP_LOGI(TAG, "表情重试下载结束，补做 OTA 检查");
                if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
                s_ota_checked = false;
                if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
                websocket_trigger_ota_check();
            }
            break;
        }
    }
    s_emoji_retry_running = false;
    vTaskDelete(NULL);
}

/* 绑定模式：服务端发完绑定码会主动关闭连接（code=1000 Need binding），库的
   自动重连会每 3 秒连一次、再被关一次，形成“服务已关闭，自动重连中”刷屏。
   这里不再销毁客户端（销毁/重建会释放并被表情下载任务复用，实测触发
   InstrFetchProhibited 崩溃），改为 stop 暂停库任务，每 30 秒 start 探测一次。
   必须在非 websocket 任务上下文调用 stop。 */
static void ws_stop_keep_client(void)
{
    if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
    esp_websocket_client_handle_t c = s_client;
    s_is_connected = false;
    if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
    if (c) {
        if (s_tx_mutex) xSemaphoreTake(s_tx_mutex, portMAX_DELAY);   // 等上行发完
        esp_err_t e = esp_websocket_client_stop(c);
        if (s_tx_mutex) xSemaphoreGive(s_tx_mutex);
        if (e != ESP_OK) {
            ESP_LOGW(TAG, "绑定等待：暂停 WS 失败 %s", esp_err_to_name(e));
        }
    }
}

static void bind_retry_task(void *arg)
{
    (void)arg;
    // 等 CLOSED 回调（在库任务里执行）返回后再 stop
    vTaskDelay(pdMS_TO_TICKS(1000));
    ws_stop_keep_client();
    ESP_LOGW(TAG, "绑定模式：暂停 WS 自动重连，等待绑定；每 30 秒探测一次");

    esp_err_t start_err = ESP_OK;
    for (int i = 0; i < 20; i++) {
        vTaskDelay(pdMS_TO_TICKS(30000));
        if (!device_bind_pending()) {
            // 已通过其它路径完成绑定：恢复正常连接
            ESP_LOGI(TAG, "待绑定标记已清除，恢复 WS 连接");
            break;
        }
        if (websocket_is_connected()) break;
        ESP_LOGI(TAG, "绑定探测(%d/20)：重连服务端", i + 1);
        if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
        start_err = s_client ? esp_websocket_client_start(s_client) : ESP_FAIL;
        if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
        if (start_err != ESP_OK) {
            ESP_LOGW(TAG, "绑定探测启动失败: %s", esp_err_to_name(start_err));
            continue;
        }
        vTaskDelay(pdMS_TO_TICKS(3000));
        if (websocket_is_connected()) {
            ESP_LOGI(TAG, "服务端已接纳连接（绑定完成），恢复会话");
            break;
        }
        if (device_bind_pending()) ws_stop_keep_client();
    }

    s_bind_retry_running = false;
    // 兜底：退出探测循环时确保连接处于工作状态（已连接则无需处理）
    if (!websocket_is_connected()) {
        if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
        if (s_client) esp_websocket_client_start(s_client);
        if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
    }
    vTaskDelete(NULL);
}

// OTA 检查任务（与 Arduino on_ready → auto_update 一致）
// 在独立任务中执行，避免阻塞 WebSocket 事件处理
static void ota_check_task(void *arg)
{
    ESP_LOGI(TAG, "OTA 检查任务启动");
    // 任务在开机早期（websocket_init）预创建，此时 WiFi/WS 尚未连接。
    // 等待 WebSocket 连接（最多 90 秒，每 500ms 查一次），连上后再稳 2 秒
    // 让初始握手和配置同步完成。
    // 90 秒仍没连上 WS 但 WiFi 已联网（服务器不可达场景）也可继续——STA
    // 网络接口存在时 DNS 是安全的。但若 WiFi 根本没联网（开机配网热点
    // 模式，flash-all 新设备必现），绝不能发起 OTA HTTP：STA netif 不存在，
    // lwIP getaddrinfo → netconn_gethostbyname 会 LoadProhibited 崩溃重启
    // （memfix5 实测：新设备开机自动进配网，30 秒超时路径照常发 HTTP，
    // 无限重启循环）。此时放弃本轮检查，下次开机或 WS 连接事件再触发。
    for (int i = 0; i < 180 && !websocket_is_connected(); i++) {
        // 绑定等待：WS 按设计被关闭，不能傻等 90 秒；立刻走表情优先下载
        if (device_bind_pending()) break;
        vTaskDelay(pdMS_TO_TICKS(500));
    }
    if (websocket_is_connected()) {
        // 6 秒：给绑定码/首屏状态留出时间，避免绑定界面与表情下载并发
        vTaskDelay(pdMS_TO_TICKS(6000));
    } else if (device_bind_pending() && wifi_is_connected()) {
        // 绑定等待：WS 按设计断开，不再干等 90 秒，直接走下面的跳过分支
        ESP_LOGI(TAG, "绑定等待中：本轮不做表情下载/OTA");
        vTaskDelay(pdMS_TO_TICKS(1000));
    } else if (!wifi_is_connected()) {
        ESP_LOGW(TAG, "90 秒内未联网（可能处于配网模式），放弃本轮 OTA 检查与表情下载");
        vTaskDelete(NULL);
        return;  // 不会执行到这里
    } else {
        vTaskDelay(pdMS_TO_TICKS(2000));  // WiFi 刚连上（WS 未通），稳住 DHCP/DNS
    }

    // 待绑定：不下表情、不查 OTA。memfix14 实测在绑定等待期下载表情，HTTP/JSON
    // 分配会在内部 RAM 枯竭时踩坏任务栈（InstrFetchProhibited）导致十几秒重启。
    // 清掉 s_ota_checked，绑定成功后由 bind_clear_task 重新触发本任务。
    if (device_bind_pending()) {
        ESP_LOGW(TAG, "设备待绑定：跳过表情下载与 OTA，绑定完成后自动重试");
        if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
        s_ota_checked = false;
        if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
        vTaskDelete(NULL);
        return;
    }

    // 注意：不要在这里 wakeup_stop() 换内存——stop 会销毁 AFE/模型/I2S，
    // 而 wakeup_resume() 在 AFE 模式下不会重建（只清参考数据），会导致唤醒
    // 永久失效。内存改由 WiFi cache tx 减半 + WS 缓冲收紧来腾。

    // 表情优先：先下载表情，再检查 OTA。未配置服务端地址时不下载。
    if (display_has_graphic() && s_server_http_base[0] != '\0') {
        long fi = (long)heap_caps_get_free_size(MALLOC_CAP_INTERNAL);
        long lb = (long)heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL);
        if (audio_mic_is_running() || audio_spk_is_playing()) {
            ESP_LOGW(TAG, "会话进行中，延后表情下载");
        } else if (fi < 5000 || lb < 2500) {
            // 门槛 5000/2500：HTTP 客户端接收缓冲已压到 2KB（memfix23），
            // 3KB 最大连续块即可完成下载；崩溃根因（SPIFFS 队列类型）已修。
            ESP_LOGW(TAG, "内部RAM不足，延后表情下载 free=%ld largest=%ld", fi, lb);
        } else if (!gif_download_is_busy()) {
            ESP_LOGI(TAG, "触发表情下载 free=%ld largest=%ld", fi, lb);
            download_gifs();
        } else {
            ESP_LOGI(TAG, "表情下载已在进行中，跳过");
        }
        /* 本次没下起来（内存不足/失败）→ 30 秒后再试，最多 10 次 */
        if (!gif_download_is_busy() && !s_emoji_retry_running) {
            s_emoji_retry_running = true;
            BaseType_t r = xTaskCreatePinnedToCoreWithCaps(
                emoji_retry_task, "emo_retry", 3072, NULL, 1, NULL,
                BOARD_TASK_CORE_1, BOARD_STACK_CAPS_AUDIO);
            if (r != pdPASS) {
                s_emoji_retry_running = false;
                ESP_LOGW(TAG, "创建表情重试任务失败，本次放弃");
            }
        }
        /* 等本次下载结束再查 OTA（表情优先），最多 180 秒 */
        for (int w = 0; w < 360 && gif_download_is_busy(); w++) {
            vTaskDelay(pdMS_TO_TICKS(500));
        }
        ESP_LOGI(TAG, "表情下载阶段结束（busy=%d）", gif_download_is_busy());
    } else {
        // headless（无图形显示，如 ESP32-C3 无屏板型）：跳过 GIF 下载，避免占用 RAM
        ESP_LOGI(TAG, "无图形显示（headless），跳过 GIF 下载");
    }

    // OTA 放在表情之后
    if (audio_mic_is_running() || audio_spk_is_playing()) {
        // 会话进行中（麦克风采集/音频播放）不做 OTA：写 flash 会卡顿音频、打断会话
        ESP_LOGW(TAG, "会话进行中（mic=%d spk=%d），跳过本次 OTA 检查",
                 audio_mic_is_running(), audio_spk_is_playing());
    } else if (eeui_port_ui_suspended()) {
        /* 正在某个全屏应用里（开机菜单/游戏/设置/对讲/天气）：此刻升级会在
           下载完成后重启，把用户从当前画面踢回 AI 聊天界面。跳过本轮，
           退出应用回到主界面时由 launcher 重新触发。 */
        ESP_LOGW(TAG, "全屏应用占用中，跳过本次 OTA 检查（退出后重新检查）");
    } else if (s_server_http_base[0] == '\0') {
        ESP_LOGW(TAG, "服务器 HTTP 地址为空，跳过 OTA 检查");
    } else {
        ESP_LOGI(TAG, "开始检查 OTA 升级: %s", s_server_http_base);
        esp_err_t ret = ota_check_and_update(s_server_http_base);
        if (ret == ESP_OK) {
            ESP_LOGI(TAG, "OTA 检查完成，无需更新或更新成功");
        } else {
            ESP_LOGW(TAG, "OTA 检查失败: %s，将继续使用当前版本", esp_err_to_name(ret));
        }
    }

    // 下载/OTA 结束（OTA 若已请求重启则不会走到这里）
    ESP_LOGI(TAG, "下载/OTA 阶段结束：free=%ld",
             (long)heap_caps_get_free_size(MALLOC_CAP_INTERNAL));

    vTaskDelete(NULL);  /* 栈/TCB 为静态预留（s_ota_task_stack），删除时不需要释放 */
}

// 创建 OTA 检查任务（须持有 s_ws_mutex；成功时置 s_ota_checked）。
// 栈/TCB 用编译期静态预留（见 s_ota_task_stack 注释）：内部 RAM 堆在开机
// 数秒后碎片化，动态分配 6KB 连续栈不再可行。静态预留天然落在内部 RAM，
// 满足 flash mmap 期间缓存禁用对栈位置的硬性要求。
static bool ota_check_create_task_locked(void)
{
    TaskHandle_t h = xTaskCreateStaticPinnedToCore(
        ota_check_task, "ota_check", sizeof(s_ota_task_stack), NULL, 3,
        s_ota_task_stack, &s_ota_task_tcb, BOARD_TASK_CORE_1);
    if (h == NULL) return false;
    s_ota_checked = true;
    return true;
}

// OTA 检查任务创建失败后的重试：一次性定时器，30 秒后重试。
static void ota_check_retry_cb(void *arg)
{
    if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
    if (s_ota_checked) {  // 已被事件回调或 main.c 兜底触发，无需重复创建
        if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
        return;
    }
    if (ota_check_create_task_locked()) {
        ESP_LOGI(TAG, "OTA 检查任务重试创建成功");
    } else {
        ESP_LOGW(TAG, "OTA 检查任务重试创建失败，30 秒后再次重试");
        if (s_ota_check_retry_timer) {
            esp_timer_start_once(s_ota_check_retry_timer, OTA_CHECK_RETRY_DELAY_US);
        }
    }
    if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
}

static void schedule_ota_check_retry(void)
{
    if (!s_ota_check_retry_timer) {
        esp_timer_create_args_t args = {
            .callback = ota_check_retry_cb,
            .arg = NULL,
            .dispatch_method = ESP_TIMER_TASK,
            .name = "ota_retry",
            .skip_unhandled_events = false,
        };
        if (esp_timer_create(&args, &s_ota_check_retry_timer) != ESP_OK) {
            ESP_LOGW(TAG, "创建 OTA 检查重试定时器失败");
            return;
        }
    }
    esp_timer_start_once(s_ota_check_retry_timer, OTA_CHECK_RETRY_DELAY_US);
}

// 触发 OTA 检查 + 表情下载（幂等，仅首次生效）。
// WebSocket 连接事件与 main.c 兜底任务都会调用本函数，s_ota_checked 保证只创建一次；
// 创建失败（内存不足）时不置标志，由重试定时器 30 秒后再次尝试。
void websocket_trigger_ota_check(void)
{
    if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
    if (s_ota_checked) {
        if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
        return;
    }
    if (ota_check_create_task_locked()) {
        ESP_LOGI(TAG, "已创建 OTA 检查任务");
    } else {
        ESP_LOGW(TAG, "创建 OTA 检查任务失败，30 秒后重试");
        schedule_ota_check_retry();
    }
    if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
}

/* 连接保持 5 秒仍在线 = 服务端已接纳（已绑定）。
   未绑定时服务端发完绑定码会立即关闭，等不到 5 秒。 */
static void bind_clear_task(void *arg)
{
    (void)arg;
    vTaskDelay(pdMS_TO_TICKS(5000));
    if (websocket_is_connected() && device_bind_pending()) {
        device_bind_clear();
        // 绑定完成后立即补做表情下载与 OTA（绑定期间这两项都被跳过）
        if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
        s_ota_checked = false;
        if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
        ESP_LOGI(TAG, "绑定完成：重新触发表情下载与 OTA 检查");
        websocket_trigger_ota_check();
    }
    vTaskDelete(NULL);
}

static void websocket_event_handler(void *handler_args, esp_event_base_t base,
                                    int32_t event_id, void *event_data)
{
    esp_websocket_event_data_t *data = (esp_websocket_event_data_t *)event_data;
    g_ws_event_cnt++;   // 诊断：WS 事件回调是否还活着（推流静默时用它区分"没数据"和"任务卡死"）

    switch (event_id) {
    case WEBSOCKET_EVENT_CONNECTED:
        ESP_LOGI(TAG, "EVENT_CONNECTED (s_ota_checked=%d, http_base=%s)",
                 s_ota_checked, s_server_http_base);
        // 重连后服务端会重新下发缓存帧，清掉旧的唤醒提示音缓存
        websocket_cache_clear();
        // 连接成功，重置断线自愈计数与时间基线
        s_disconnect_count = 0;
        s_dead_link_retries = 0;
        s_last_success_ms = esp_timer_get_time() / 1000;
        if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
        s_is_connected = true;
        s_last_keepalive_ms = 0;
        s_wakeup_pending = false;   // 连接恢复，清除唤醒响应超时检测
        // 与 Arduino 一致：连接成功时清除会话状态
        s_current_session_id[0] = '\0';
        s_current_tts_task_id[0] = '\0';
        s_audio_playing = false;
        s_audio_over_sent = false;
        s_drain_action = DRAIN_ACTION_NONE;
        if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
        display_show_status("服务连接成功");
        // 上报板型信息（服务端可根据板型能力下发不同指令，如无屏板型不下发表情命令）
        {
            char info_msg[384];
            snprintf(info_msg, sizeof(info_msg), "{\"type\":\"device_info\",\"data\":%s}", board_get_info_json());
            websocket_send_text(info_msg);
        }
        // 上报指令清单（含能力等级 / 占用资源 / 参数形态）
        //
        // 这是「指令清单单一来源」的落地：服务端的目录/能力页/Agent 工具都以
        // 本机注册表为准，不再手抄一份。老服务端不认识这条消息会直接忽略，
        // 回退到它的内置兜底清单，所以新旧搭配都能跑。
        // 清单约 3~4KB，只在连上时发一次；发失败不影响后续链路。
        // 其中 "param" 是参数形态（0 无/1 数值/2 字符串/3 JSON）：服务端必须靠
        // 它编码 data，靠「参数有几个键」去猜会静默猜错（曾致黑屏、音量爆满）。
        {
            char *cmds_json = command_registry_export_json("instruct");
            if (cmds_json) {
                size_t need = strlen(cmds_json) + 48;
                char *msg = malloc(need);
                if (msg) {
                    snprintf(msg, need, "{\"type\":\"device_commands\",\"data\":%s}", cmds_json);
                    esp_err_t werr = websocket_send_text(msg);
                    ESP_LOGI(TAG, "上报指令清单: %d 字节, err=%s",
                             (int)strlen(msg), esp_err_to_name(werr));
                    free(msg);
                }
                cJSON_free(cmds_json);  /* cJSON_Print* 分配的字符串按 cJSON 约定释放 */
            } else {
                ESP_LOGW(TAG, "指令清单导出失败，服务端将使用内置兜底清单");
            }
        }
        // 首次连接时检查 OTA 升级（与 Arduino on_ready → auto_update 一致）
        websocket_trigger_ota_check();
        // 若仍处于待绑定：5 秒后仍在线则说明服务端已接纳，清除待绑定标记
        if (device_bind_pending()) {
            xTaskCreatePinnedToCoreWithCaps(bind_clear_task, "bind_clear", 2048,
                                            NULL, 1, NULL, BOARD_TASK_CORE_1,
                                            BOARD_STACK_CAPS_AUDIO);
        }
        break;

    case WEBSOCKET_EVENT_DISCONNECTED:
        ESP_LOGI(TAG, "EVENT_DISCONNECTED");
        // 对讲：连接断开立即结束通话/界面，避免停在"通话中"却没有音频
        intercom_on_disconnected();
        // 清缓存必须在持锁前调用：websocket_cache_clear 内部会取 s_ws_mutex，
        // 持锁调用会死锁（非递归互斥锁），事件循环任务卡死后断开检测/重连全部失效
        websocket_cache_clear();
        if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
        s_is_connected = false;
        s_music_streaming = false;
        // 与 Arduino 一致：断开时清除会话状态、停止麦克风和扬声器
        s_current_session_id[0] = '\0';
        s_current_tts_task_id[0] = '\0';
        s_audio_playing = false;
        s_audio_over_sent = false;
        s_drain_action = DRAIN_ACTION_NONE;
        if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);

        // ===== 断线自愈 =====
        // 服务端重启窗口内：库的自动重连（reconnect_timeout_ms=3000）自行恢复，
        // 这里只在 WiFi 真实掉线时拉 WiFi、断联超 5 分钟时整机重启兜底
        int64_t now_ms = esp_timer_get_time() / 1000;
        /* 上电阶段 DHCP 未完成时的连接失败不计入"服务端不可达"上限：
           那是开机时序，WiFi 侧本身已有 10 次重试上限 */
        if (net_has_ip()) s_disconnect_count++;
        ESP_LOGW(TAG, "EVENT_DISCONNECTED (连续第 %d 次) 内部堆: free=%u min=%u largest=%u",
                 s_disconnect_count,
                 (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT),
                 (unsigned)heap_caps_get_minimum_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT),
                 (unsigned)heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT));
        if (s_gave_up) {
            // 已停止自动重连：只做本地状态清理，不再刷日志/拉起重连
        } else if (s_disconnect_count >= WS_MAX_RECONNECT_FAILS) {
            // 累计失败达上限：停掉客户端，进入离线状态（等用户主动触发或下次开机）
            ws_enter_offline();
        } else if (!wifi_is_connected()) {
            // WiFi 真实掉线（查 AP 记录而非事件位），自动重连救不了 WiFi，需主动重连
            ESP_LOGW(TAG, "检测到 WiFi 已掉线，触发 WiFi 重连");
            wifi_force_reconnect();
        } else if (net_has_ip()) {
            // WiFi 驱动名义在线但 WS 反复失败：射频层假死的典型症状
            // （S31 蓝牙 ACL 挂过之后 WiFi 驱动可能瘫死，实测 ARP 都不通，
            // 但驱动不报断连事件，wifi_is_connected() 一直是 true）。
            // 不区分握手失败/运行中断开——蓝牙挤瘫造成的死链两种都出现。
            // 连续 2 次失败即判定假死，强制断开重连 WiFi 重新关联（60 秒冷却防频繁抖动）。
            if (++s_dead_link_retries >= 2) {
                s_dead_link_retries = 0;
                int64_t tnow = esp_timer_get_time() / 1000;
                /* 内存前置判断：TLS 握手要十几 KB 内部 RAM，内部堆见底时握手
                   100% 失败，这时候"强制 WiFi 重连"是误判（实测断流瞬间
                   内部堆历史最低只剩 432 字节，判成射频假死、强拉 WiFi、
                   重连照样失败，最后一直连不回来）。内存不够就只报原因、
                   交给库的 3s 间隔重试，等任务收尾释放内存后自然恢复。 */
                size_t ifree = heap_caps_get_free_size(MALLOC_CAP_INTERNAL);
                if (ifree < 8 * 1024) {
                    ESP_LOGE(TAG, "WS 连续失败但内部堆仅 %uB（<8KB），判为内存不足而非射频假死，"
                                  "暂不强连 WiFi，等内存释放后由库自动重试", (unsigned)ifree);
                } else if ((s_last_wifi_force_ms == 0 || tnow - s_last_wifi_force_ms > 60000) &&
                           now_ms - ws_last_activity_ms() > WS_DEAD_LINK_GATE_MS &&
                           (s_conn_refused_ms == 0 || tnow - s_conn_refused_ms > 30000)) {
                    /* 闸门见 WS_EARLY_REASSOC：早拆=3s（现场实测静默 13~60s，等 8s
                       只会白等），老行为=8s。拆之前仍保留 60 秒冷却 + 内存闸门。 */
                    s_last_wifi_force_ms = tnow;
                    ESP_LOGE(TAG, "WiFi 名义在线但 WS 连续失败且 %llds 无任何入站数据，判定射频假死，强制 WiFi 重连",
                             (long long)((now_ms - ws_last_activity_ms()) / 1000));
                    wifi_force_reconnect();
                }
            }
        } else if (s_last_success_ms != 0 && ws_last_activity_ms() != 0 &&
                   now_ms - ws_last_activity_ms() > WS_RESTART_AFTER_MS) {
            ESP_LOGE(TAG, "断联超过 %d 分钟仍无法恢复，整机重启兜底", (int)(WS_RESTART_AFTER_MS / 60000));
            vTaskDelay(pdMS_TO_TICKS(200));
            esp_restart();
        }
        // =====================

        if (s_drain_check_timer) {
            esp_timer_stop(s_drain_check_timer);
        }
        audio_mic_stop();
        if (ws_keep_playing_after_drop()) {
            // transport 读超时（服务端静默）触发的断开：不要 audio_spk_stop() 掐断，
            // 让 spk_task 把已收到的缓冲播完（断线时看门狗 10s 兜底停止并上报失败）
            ESP_LOGW(TAG, "连接因读超时断开，保留本地缓冲继续播放，不停止扬声器");
        } else {
            audio_spk_stop();
        }
        // 恢复语音唤醒，断线期间仍可检测唤醒词
        wakeup_resume();
        power_manager_set_active(false);  // 回待机省电（WiFi modem sleep）
        if (!s_gave_up) display_show_status("服务断开，自动重连中...");
        break;

    case WEBSOCKET_EVENT_CLOSED:
        ESP_LOGI(TAG, "EVENT_CLOSED, disconnected=%d", s_is_connected);
        // 同 DISCONNECTED：清缓存须在持锁前调用，避免 s_ws_mutex 死锁
        websocket_cache_clear();
        if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
        s_is_connected = false;
        s_music_streaming = false;
        // 与 DISCONNECTED 一致：关闭时清除会话状态、停止麦克风和扬声器
        s_current_session_id[0] = '\0';
        s_current_tts_task_id[0] = '\0';
        s_audio_playing = false;
        s_audio_over_sent = false;
        s_drain_action = DRAIN_ACTION_NONE;
        if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
        // 库已启用 close_reconnect：服务端关闭后由库自动重连（3s 间隔），
        // 不再手动 stop+start（与库重连状态机竞态会导致客户端停摆 "Client was not started"）
        if (s_drain_check_timer) {
            esp_timer_stop(s_drain_check_timer);
        }
        audio_mic_stop();
        if (ws_keep_playing_after_drop()) {
            // 同 DISCONNECTED：读超时导致的关闭不掐断正在播的音频
            ESP_LOGW(TAG, "连接因读超时关闭，保留本地缓冲继续播放，不停止扬声器");
        } else {
            audio_spk_stop();
        }
        // 恢复语音唤醒，断线期间仍可检测唤醒词
        wakeup_resume();
        power_manager_set_active(false);  // 回待机省电（WiFi modem sleep）
        if (device_bind_pending()) {
            /* 服务端发完绑定码就按设计关闭连接。不要显示“服务已关闭，自动
               重连中”，也不让库 3 秒一次狂重连；改为释放 WS 内存、30 秒探测。 */
            display_show_status("等待绑定，请输入验证码");
            if (!s_bind_retry_running) {
                s_bind_retry_running = true;
                BaseType_t r = xTaskCreatePinnedToCoreWithCaps(
                    bind_retry_task, "bind_retry", 4096, NULL, 1, NULL,
                    BOARD_TASK_CORE_1, BOARD_STACK_CAPS_AUDIO);
                if (r != pdPASS) {
                    s_bind_retry_running = false;
                    ESP_LOGW(TAG, "创建绑定探测任务失败，保持库自动重连");
                }
            }
        } else {
            display_show_status("服务已关闭，自动重连中...");
        }
        break;

    case WEBSOCKET_EVENT_ERROR:
        // 记下底层 socket errno：EAGAIN(11) = transport 读超时（服务端静默），
        // 与"链路被重置/断开"区分开，供 DISCONNECTED/CLOSED 决定是否保播
        if (data) {
            int sock_errno = data->error_handle.esp_transport_sock_errno;
            if (sock_errno == EAGAIN) {
                s_read_timeout_us = esp_timer_get_time();
            } else if (sock_errno == ECONNREFUSED) {
                /* 服务端可达但拒连 = 服务端在重启/未就绪，不是射频问题 */
                s_conn_refused_ms = esp_timer_get_time() / 1000;
            }
            ESP_LOGW(TAG, "EVENT_ERROR (errno=%d, type=%d)", sock_errno,
                     (int)data->error_handle.error_type);
        } else {
            ESP_LOGW(TAG, "EVENT_ERROR");
        }
        break;

    case WEBSOCKET_EVENT_BEGIN:
        ESP_LOGD(TAG, "EVENT_BEGIN");
        break;

    case WEBSOCKET_EVENT_FINISH:
        ESP_LOGD(TAG, "EVENT_FINISH");
        break;

    case WEBSOCKET_EVENT_DATA:
        ESP_LOGD(TAG, "WS_DATA: op=0x%02x pay=%d off=%d dlen=%d first=0x%02x",
                 data->op_code, (int)data->payload_len, (int)data->payload_offset,
                 (int)data->data_len,
                 data->data_len > 0 ? (unsigned char)data->data_ptr[0] : 0);

        // 分片路由：esp_websocket_client 对超过 buffer_size 的帧分片上报事件，
        // 续片不重新解析帧头，op_code 上报为 0x00（NONE）。必须按首片 op 路由，
        // 否则大二进制音频帧首片之后的全部数据会被静默丢弃。
        if (data->op_code == 0x01 || data->op_code == 0x02) {
            s_rx_msg_op = data->op_code;  // 首片：记录本条消息类型
        }
        uint8_t msg_op = data->op_code ? data->op_code : s_rx_msg_op;

        // keepalive 心跳不视为会话活动：不清除唤醒超时、不刷新会话看门狗。
        // 否则服务端只发心跳不回复唤醒消息时，唤醒检测永久卡死。
        bool is_keepalive = (msg_op == 0x01 &&
                             data->payload_offset == 0 &&
                             data->data_len == 36 &&
                             memcmp(data->data_ptr, "{\"type\":\"keepalive\"", 19) == 0);

        if (!is_keepalive) {
            // 收到服务端数据 = 会话有活动，刷新看门狗计时（避免长对话被误判超时）
            session_watchdog_refresh();
            // 收到服务端任何数据 = 连接活跃，清除唤醒响应超时检测
            s_wakeup_pending = false;
        }
        /* 任何入站数据都算链路活着（含推流期的二进制帧、keepalive）：
           应用层心跳超时检测用这个时间戳，媒体流期间即使服务端不发
           keepalive，连续收帧也不会被误判为死链。 */
        s_last_keepalive_ms = esp_timer_get_time() / 1000;

        if (msg_op == 0x01) {  // 文本消息
            // 先按 payload_offset 重组分片：单帧小报文直接用自己的指针，
            // 超过 4KB 的（整段 Lua 的 sd_write 等）拼完再解析。
            const char *tptr = NULL;
            size_t tlen = 0;
            if (!ws_text_reassemble(data, &tptr, &tlen)) {
                ESP_LOGD(TAG, "文本分片 %d/%d，等待续片",
                         (int)(data->payload_offset + data->data_len), (int)data->payload_len);
                return;
            }

            // 文本消息用 LOGV——内容可能包含用户语音识别结果/LLM 回复，
            // 不能在默认日志级别打进串口
            ESP_LOGV(TAG, "收到文本消息: %.*s", (int)tlen, tptr);

            // 处理纯文本 "session_end" 消息
            if (tlen == 11 && memcmp(tptr, "session_end", 11) == 0) {
                ESP_LOGI(TAG, "收到 session_end 纯文本");
                // 与 Arduino 一致：如果 drain 动作已在等待，跳过
                if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
                if (s_drain_action == DRAIN_ACTION_SESSION_END) {
                    if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
                    return;
                }
                /* CONTINUE 残留不能挡住权威的 session_end（否则卡聆听中） */
                s_drain_action = DRAIN_ACTION_NONE;
                // 与 Arduino 一致：清除 session_id、tts_task_id、停止麦克风
                s_current_session_id[0] = '\0';
                s_current_tts_task_id[0] = '\0';
                s_audio_playing = false;
                if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
                audio_mic_stop();
                if (s_drain_check_timer) {
                    esp_timer_stop(s_drain_check_timer);
                }
                /* 对讲听写等场景可能只收到 session_end、没有识别结果：
                   复位卡住的"聆听中"，避免消息页永久无响应 */
                intercom_on_session_end();
                if (!intercom_is_active()) {
                    display_show_status("等待唤醒...");
                    display_show_emotion("休息中");
                    display_show_text("");
                }
                status_led_set_mode(STATUS_LED_MODE_OFF);
                audio_spk_stop();
                wakeup_resume();
                power_manager_set_active(false);  // 回待机省电（WiFi modem sleep）
                return;
            }

            // 解析JSON消息（分片已重组，统一用 tptr/tlen）
            cJSON *json = cJSON_ParseWithLength(tptr, tlen);
            if (json) {
                cJSON *type = cJSON_GetObjectItem(json, "type");
                if (type && cJSON_IsString(type)) {
                    // 处理 play_audio_ws_conntceed - 服务端连接确认
                    if (strcmp(type->valuestring, "play_audio_ws_conntceed") == 0) {
                        ESP_LOGI(TAG, "收到服务端连接确认，回复确认消息");
                        websocket_send_text("{\"type\":\"play_audio_ws_conntceed\"}");
                    }
                    // 对讲信令（好友列表 / 呼叫 / 来电 / 接听 / 挂断）
                    else if (strncmp(type->valuestring, "intercom_", 9) == 0) {
                        intercom_handle_json(json);
                    }
                    // 处理 stc_time - 服务端时间戳：设置系统时间，回复 cts_time
                    else if (strcmp(type->valuestring, "stc_time") == 0) {
                        cJSON *stc_time = cJSON_GetObjectItem(json, "stc_time");
                        if (stc_time && cJSON_IsString(stc_time)) {
                            // 服务器秒级时间戳 → 设置系统时间（日志时间戳使用）
                            long ts = atol(stc_time->valuestring);
                            if (ts > 1000000000) {  // 合理范围（2001 年之后）
                                struct timeval tv = { .tv_sec = ts, .tv_usec = 0 };
                                settimeofday(&tv, NULL);
                                // 时区固定北京时间（CST-8），日志显示本地时间
                                setenv("TZ", "CST-8", 1);
                                tzset();
                                // 打印可读时间便于排查（时间不对时先看这里：
                                // 若显示 2009 年说明服务器 stc_time 仍是旧测试值，需重启服务器）
                                struct tm tmv;
                                time_t ts_sec = (time_t)ts;
                                localtime_r(&ts_sec, &tmv);
                                char tbuf[32];
                                strftime(tbuf, sizeof(tbuf), "%Y-%m-%d %H:%M:%S", &tmv);
                                ESP_LOGI(TAG, "系统时间已同步: %ld (%s)", ts, tbuf);
                            }
                            char msg[64];
                            snprintf(msg, sizeof(msg), "{\"type\":\"cts_time\",\"stc_time\":\"%s\"}", stc_time->valuestring);
                            ESP_LOGD(TAG, "回复时间戳: %s", msg);
                            websocket_send_text(msg);
                        }
                    }
                    // 处理会话状态
                    else if (strcmp(type->valuestring, "session_status") == 0) {
                        cJSON *status = cJSON_GetObjectItem(json, "status");
                        if (status && cJSON_IsString(status)) {
                            if (strcmp(status->valuestring, "iat_start") == 0) {
                                ESP_LOGI(TAG, "ASR 开始，启动麦克风采集");
                                // 记录会话/ASR 开始时间
                                s_session_start_ms = esp_timer_get_time() / 1000;
                                s_asr_start_ms = s_session_start_ms;
                                s_llm_start_ms = 0;
                                // 停止 drain check timer
                                if (s_drain_check_timer) {
                                    esp_timer_stop(s_drain_check_timer);
                                }
                                // Arduino iat_start: wait_mp3_player_done()
                                // 停止任何正在播放的音频
                                audio_spk_stop();
                                // 清空 LLM 文本缓冲区，新对话开始
                                callback_reset_llm_text();
                                // 确保 WakeNet 已暂停（应已在 handle_wakeup 中暂停）
                                if (!wakeup_is_paused()) {
                                    ESP_LOGW(TAG, "收到 iat_start 但 WakeNet 未暂停，先暂停 WakeNet");
                                    wakeup_pause();
                                }
                                // 启动会话看门狗：记录 iat_start 时间，若服务端后续未及时
                                // 发送唤醒音频/数据，10 秒内触发超时重连，避免设备卡死
                                session_watchdog_start();
                                /* 对讲/消息页在前台时不覆盖界面（听写中由消息页显示"聆听中"） */
                                if (!intercom_is_active()) {
                                    display_show_status("聆听中");
                                    display_show_emotion("聆听中");
                                    display_show_text("");  // 新对话开始，清除上轮字幕
                                }
                                status_led_set_mode(STATUS_LED_MODE_LISTENING);
                                // Arduino: esp_ai_start_send_audio = true
                                // 与 Arduino 一致：iat_start 时启动麦克风采集发送
                                // Arduino 在 iat_start 设 esp_ai_start_send_audio = true，
                                // loop() 中开始 mic_to_ws_copier.copyBytes() 发送数据
                                // IDF 对应：audio_mic_start() 创建采集任务开始发送
                                audio_mic_start();
                            } else if (strcmp(status->valuestring, "iat_end") == 0) {
                                ESP_LOGI(TAG, "ASR 结束，关闭麦克风");
                                // 计算 ASR 耗时，记录 LLM 阶段开始时间
                                int64_t now_ms = esp_timer_get_time() / 1000;
                                s_llm_start_ms = now_ms;
                                if (s_asr_start_ms > 0) {
                                    ESP_LOGI(TAG, "[生命周期] ASR 耗时: %lldms, 等待 LLM 回复...", (long long)(now_ms - s_asr_start_ms));
                                }
                                // 与 Arduino 一致：iat_end 不切换表情 GIF（保持"聆听中"）
                                audio_mic_stop();
                                // 恢复 WakeNet 以支持 TTS 播放中语音打断：
                                // Arduino 在 iat_end 恢复 WakeNet 支持打断，但 C3 无 PSRAM 时
                                // WakeNet 激活缓冲 ~33KB + MP3 解码器 45KB 无法同时容纳。
                                // 有 PSRAM 时无此限制，无条件恢复打断能力。
                                // 注意：wakeup_resume() 会释放 I2S 互斥锁，mic_task 不使用该锁
                                // 所以 ASR 采集不受影响。
#if !defined(CONFIG_IDF_TARGET_ESP32C3)
                                wakeup_resume();
                                ESP_LOGI(TAG, "TTS 阶段已恢复语音唤醒，支持打断");
#else
                                // C3 无 PSRAM：WakeNet 激活缓冲 ~33KB + MP3 解码器 45KB
                                // 无法同时容纳，延迟到会话真正结束（session_end / "03"/断线）
                                // 由 wakeup_resume() 恢复；TTS 播放期间仍可用板载按钮打断。
                                ESP_LOGI(TAG, "C3 内存限制，TTS 阶段不恢复语音唤醒（按钮打断可用）");
#endif
                            } else if (strcmp(status->valuestring, "tts_chunk_start") == 0) {
                                ESP_LOGI(TAG, "TTS 音频开始");
                                // 计算 LLM 耗时（从 ASR 结束到 TTS 开始 = LLM 推理 + TTS 合成）
                                int64_t now_ms = esp_timer_get_time() / 1000;
                                if (s_llm_start_ms > 0) {
                                    ESP_LOGI(TAG, "[生命周期] LLM+TTS 耗时: %lldms, 总延迟: %lldms",
                                             (long long)(now_ms - s_llm_start_ms),
                                             (long long)(now_ms - s_asr_start_ms));
                                }
                                if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
                                s_audio_playing = true;
                                if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
                                if (s_tts_state_mutex) {
                                    xSemaphoreTake(s_tts_state_mutex, portMAX_DELAY);
                                    s_tts_is_playing = true;
                                    s_tts_start_time_ms = esp_timer_get_time() / 1000;  // 字幕 TTS 节拍同步起点
                                    xSemaphoreGive(s_tts_state_mutex);
                                } else {
                                    s_tts_is_playing = true;
                                    s_tts_start_time_ms = esp_timer_get_time() / 1000;
                                }
                                display_show_status("说话中");
                                display_show_emotion("说话中");
                                status_led_set_mode(STATUS_LED_MODE_SPEAKING);
                            } else if (strcmp(status->valuestring, "tts_chunk_end") == 0) {
                                ESP_LOGI(TAG, "TTS 音频块结束");
                            } else if (strcmp(status->valuestring, "tts_real_end") == 0) {
                                ESP_LOGI(TAG, "TTS 真实结束");
                                if (s_tts_state_mutex) {
                                    xSemaphoreTake(s_tts_state_mutex, portMAX_DELAY);
                                    s_tts_is_playing = false;
                                    xSemaphoreGive(s_tts_state_mutex);
                                } else {
                                    s_tts_is_playing = false;
                                }
                                /* 不清空 LLM 文本：字幕应在 TTS 播放期间保持可见，
                                 * 由后续 session_end 或新对话 iat_start 清除 */
                            } else if (strcmp(status->valuestring, "session_end") == 0) {
                                ESP_LOGI(TAG, "会话结束");
                                // 计算整轮对话耗时
                                int64_t now_ms = esp_timer_get_time() / 1000;
                                if (s_session_start_ms > 0) {
                                    ESP_LOGI(TAG, "[生命周期] 整轮对话耗时: %lldms (ASR→LLM→TTS)",
                                             (long long)(now_ms - s_session_start_ms));
                                }
                                s_asr_start_ms = 0;
                                s_llm_start_ms = 0;
                                s_session_start_ms = 0;
                                // 与 Arduino 一致：如果 drain 动作已在等待，跳过
                                if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
                                drain_action_t cur_drain = s_drain_action;
                                if (cur_drain == DRAIN_ACTION_SESSION_END) {
                                    if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
                                    ESP_LOGI(TAG, "二进制 03 已处理，跳过 JSON session_end");
                                    cJSON_Delete(json);
                                    return;
                                }
                                if (cur_drain == DRAIN_ACTION_CONTINUE) {
                                    /* 02 的 drain 若卡在等音频排空，会一直保持 CONTINUE；
                                       此时服务端因 ASR 超时发来的 session_end 是权威结束信号，
                                       不能再忽略，否则 UI 永久停在"聆听中"、BOOT 也失去响应。 */
                                    s_drain_action = DRAIN_ACTION_NONE;
                                    ESP_LOGW(TAG, "连续对话中收到 session_end，按会话结束处理（清 drain 残留）");
                                }
                                // 与 Arduino 一致：清除 session_id、tts_task_id、停止麦克风
                                s_current_session_id[0] = '\0';
                                s_current_tts_task_id[0] = '\0';
                                s_audio_playing = false;
                                if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
                                audio_mic_stop();
                                if (s_drain_check_timer) {
                                    esp_timer_stop(s_drain_check_timer);
                                }
                                /* 听写可能只收到 session_end、没有识别结果：
                                   必须复位"聆听中"，否则消息页卡死且 BOOT 无响应 */
                                intercom_on_session_end();
                                /* 对讲/消息页在前台时不覆盖界面（听写结束回执由对讲页自己渲染） */
                                if (!intercom_is_active()) {
                                    display_show_status("等待唤醒...");
                                    display_show_emotion("休息中");
                                    display_show_text("");
                                }
                                status_led_set_mode(STATUS_LED_MODE_OFF);
                                audio_spk_stop();
                                wakeup_resume();
                                /* 菜单被语音唤醒打断的会话结束后，回到功能选择菜单 */
                                launcher_resume_after_session();
                                power_manager_set_active(false);  // 回待机省电（WiFi modem sleep）
                            }
                        }
                    }
                    // 处理情绪
                    else if (strcmp(type->valuestring, "emotion") == 0) {
                        cJSON *emotion_data = cJSON_GetObjectItem(json, "data");
                        if (emotion_data && cJSON_IsString(emotion_data)) {
                            ESP_LOGI(TAG, "收到情绪: %s", emotion_data->valuestring);
                            /* 对讲/消息页在前台时不让表情刷新覆盖界面 */
                            if (!intercom_is_active()) {
                                display_show_emotion(emotion_data->valuestring);
                            }
                        }
                    }
                    // 处理指令（分发到 commands/ 目录中注册的处理函数）
                    else if (strcmp(type->valuestring, "instruct") == 0) {
                        cJSON *command_id = cJSON_GetObjectItem(json, "command_id");

                        if (command_id && cJSON_IsString(command_id)) {
                            ESP_LOGI(TAG, "收到指令: %s", command_id->valuestring);

                            char ack_buf[384];
                            // 1. 先走注册指令表（commands/ 目录）
                            esp_err_t cmd_ret = commands_dispatch("instruct", command_id->valuestring, json);
                            /* 上行事件转给 Lua 脚本（只入队，不跨任务调 Lua）：
                               device.on("device_state_result", fn) 就能拿到指令结果。 */
                            {
                                extern void lua_module_device_dispatch_event(const char *, const char *, const void *);
                                lua_module_device_dispatch_event("instruct", command_id->valuestring, json);
                            }
                            if (cmd_ret == ESP_ERR_NOT_FOUND) {
                                // 2. 兜底转发给板型扩展组件（extras）：各板子的专属
                                //    功能（LED/传感器/灯带等）通过 handle_command 响应
                                char *args = cJSON_PrintUnformatted(json);
                                char extra_resp[256] = {0};
                                esp_err_t ex_ret = board_extra_dispatch(
                                    command_id->valuestring,
                                    args ? args : "{}",
                                    extra_resp, sizeof(extra_resp));
                                if (args) cJSON_free(args);
                                if (ex_ret == ESP_OK) {
                                    ESP_LOGI(TAG, "指令由扩展组件处理: %s → %s",
                                             command_id->valuestring, extra_resp);
                                    // 组件响应须为 JSON；非 JSON 文本按字符串嵌入，
                                    // 避免 ack 报文格式损坏
                                    bool resp_is_json =
                                        (extra_resp[0] == '{' || extra_resp[0] == '[');
                                    snprintf(ack_buf, sizeof(ack_buf),
                                             resp_is_json
                                                 ? "{\"type\":\"instruct_ack\",\"command_id\":\"%s\",\"data\":%s}"
                                                 : "{\"type\":\"instruct_ack\",\"command_id\":\"%s\",\"data\":\"%s\"}",
                                             command_id->valuestring, extra_resp);
                                    websocket_send_text(ack_buf);
                                    cJSON_Delete(json);
                                    return;
                                }
                                ESP_LOGW(TAG, "未注册的指令: %s（在 commands/ 目录添加或实现板级 extras 组件）",
                                         command_id->valuestring);
                            }
                            // 发送应答
                            websocket_send_text("{\"type\":\"instruct_ack\"}");
                        } else {
                            // 发送应答
                            websocket_send_text("{\"type\":\"instruct_ack\"}");
                        }
                    }
                    // 处理硬件 IO 控制（移植自 Arduino hardware-fns）
                    else if (strcmp(type->valuestring, "hardware-fns") == 0) {
                        hardware_io_handle_fns(json);
                    }
                    // 处理音频播放
                    else if (strcmp(type->valuestring, "play_audio") == 0) {
                        // 与 Arduino 一致：麦克风正在录音时，忽略 play_audio（esp_ai_start_send_audio 检查）
                        if (audio_mic_is_running()) {
                            ESP_LOGW(TAG, "麦克风正在录音，忽略 play_audio");
                            if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
                            s_current_tts_task_id[0] = '\0';
                            if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
                            cJSON_Delete(json);
                            return;
                        }
                        cJSON *tts_task_id = cJSON_GetObjectItem(json, "tts_task_id");
                        if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
                        if (tts_task_id && cJSON_IsString(tts_task_id)) {
                            strncpy(s_current_tts_task_id, tts_task_id->valuestring, sizeof(s_current_tts_task_id) - 1);
                            s_current_tts_task_id[sizeof(s_current_tts_task_id) - 1] = '\0';  // 显式 null 终止
                            ESP_LOGI(TAG, "开始播放音频: %s", s_current_tts_task_id);
                            // 官方服务端用 play_audio + tts_task_id="play_music" 触发音乐推流
                            // （整首音乐通过 WS 二进制帧下发，与 Arduino 客户端 webSocketEvent 行为一致）
                            s_music_streaming = (strcmp(s_current_tts_task_id, "play_music") == 0);
                        } else {
                            s_music_streaming = false;
                        }
                        s_audio_playing = true;
                        s_audio_over_sent = false;  // 新音频开始，重置发送标志
                        s_drain_action = DRAIN_ACTION_NONE;  // 新音频开始，清除 drain 动作
                        if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
                        s_id3_skip_size = 0;
                        if (s_music_streaming) {
                            // 音乐推流：新的音乐流，强制重新开始播放（确保 spk_ing=true，
                            // 后续大流量音乐帧快速写入不被 pending 缓冲堆积丢弃）
                            ESP_LOGI(TAG, "音乐推流模式开始");
                            audio_spk_play();
                        } else {
                            // 服务端会将一句 TTS 拆成多个 play_audio 分段流式下发
                            // (长文本时 on_llm_cb/play_audio/tts_chunk_start 反复出现)。
                            // 正在播放时新 play_audio 视为分段：不 reset 播放缓冲/解码器，
                            // 否则每段开头都重建解码器+重配I2S，导致"前几个字丢失+卡顿"。
                            // 未在播放时(新音频流)才调 audio_spk_play() 重新开始。
                            if (audio_spk_is_playing()) {
                                ESP_LOGI(TAG, "音频播放中，play_audio 视为分段，不重置播放器");
                            } else {
                                audio_spk_play();
                            }
                        }
                    }
                    // 处理会话开始
                    else if (strcmp(type->valuestring, "session_start") == 0) {
                        cJSON *session_id = cJSON_GetObjectItem(json, "session_id");
                        if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
                        if (session_id && cJSON_IsString(session_id)) {
                            strncpy(s_current_session_id, session_id->valuestring, sizeof(s_current_session_id) - 1);
                            s_current_session_id[sizeof(s_current_session_id) - 1] = '\0';  // 显式 null 终止
                            ESP_LOGI(TAG, "会话开始: %s", s_current_session_id);
                        }
                        // 与 Arduino 一致：重置喇叭状态，准备接收 TTS
                        s_audio_playing = false;
                        if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
                        // 服务端主动唤醒（后台/远程唤醒）也走会话开始。
                        // 菜单/游戏/电子书在前台时保持画面不动、会话在后台进行；
                        // 其余情况让位给 AI 会话（会话结束回菜单）。
                        // 两种情况都要暂停唤醒检测，避免 iat_start 后 mic_task 与 afe_task 抢同一个 I2S RX。
                        if (!launcher_keep_foreground()) {
                            launcher_dismiss_for_wake();
                        }
                        wakeup_pause();
                        display_show_status("聆听中");
                        display_show_emotion("聆听中");
                    }
                    // 处理会话停止（Arduino 的 session_stop）
                    else if (strcmp(type->valuestring, "session_stop") == 0) {
                        cJSON *sid = cJSON_GetObjectItem(json, "session_id");
                        // 读取 s_current_session_id 需在锁内
                        if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
                        char cur_sid[sizeof(s_current_session_id)];
                        strlcpy(cur_sid, s_current_session_id, sizeof(cur_sid));
                        if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
                        const char *stop_sid = (sid && cJSON_IsString(sid)) ? sid->valuestring : cur_sid;
                        cJSON *data_field = cJSON_GetObjectItem(json, "data");
                        const char *stop_data = (data_field && cJSON_IsString(data_field)) ? data_field->valuestring : "";
                        ESP_LOGI(TAG, "会话停止: %s, data=%s", stop_sid, stop_data);
                        // 与 Arduino 一致：回复 session_stop_ack
                        char ack_buf[128];
                        snprintf(ack_buf, sizeof(ack_buf),
                                 "{\"type\":\"session_stop_ack\",\"session_id\":\"%s\"}", stop_sid);
                        websocket_send_text(ack_buf);
                        // 与 Arduino 一致：麦克风正在录音时，清除 tts_task_id 并返回
                        if (audio_mic_is_running()) {
                            if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
                            s_current_tts_task_id[0] = '\0';
                            if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
                            cJSON_Delete(json);
                            return;
                        }
                        // 与 Arduino 一致：清除 session_id
                        if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
                        s_current_session_id[0] = '\0';
                        if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
                        // 与 Arduino 一致：data == "1" 时停止 ASR 和扬声器
                        if (strcmp(stop_data, "1") == 0) {
                            audio_mic_stop();
                            audio_spk_stop();
                        }
                    }
                    // 处理心跳
                    else if (strcmp(type->valuestring, "keepalive") == 0) {
                        // 更新 keepalive 时间戳
                        if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
                        s_last_keepalive_ms = esp_timer_get_time() / 1000;
                        bool no_drain = (s_drain_action == DRAIN_ACTION_NONE);
                        if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
                        // 回复pong
                        websocket_send_text("{\"type\":\"pong\"}");
                        // 检查播放完成：仅在无 drain action 时检查
                        // （02/03 由 drain_check_timer_cb 处理，避免 consume drain_done flag）
                        if (no_drain && audio_spk_check_drain_done()) {
                            send_audio_over();
                        }
                    }
                    // 处理 pong
                    else if (strcmp(type->valuestring, "pong") == 0) {
                        // 忽略
                    }
                }
                cJSON_Delete(json);
            }
        } else if (msg_op == 0x02) {  // 二进制消息 - 音频数据
            ESP_LOGV(TAG, "收到二进制帧: op_code=0x%02x, payload_len=%d, offset=%d, data_len=%d",
                     data->op_code, (int)data->payload_len, (int)data->payload_offset, (int)data->data_len);
            // 参考原版: 直接处理完整的二进制帧
            // 原版代码: memcpy(session_id_string, payload, 4); memcpy(session_status_string, payload + 4, 2);
            //           audioData = payload + 6; audioLength = length - 6;

            handle_audio_binary_event(data);
        }
        break;

    default:
        break;
    }
}

/* 归一化服务器地址（配网页可填 IP:端口 / 域名 / 完整 URL）：
   - "192.168.31.176:8088"       → ws://192.168.31.176:8088
   - "example.com"               → ws://example.com:80（https 协议则 wss://…:443）
   - "https://example.com"       → wss://example.com:443
   - "wss://api.example.com/ws"  → wss://api.example.com:443（路径以设备固定路径为准）
   端口留空时按协议补默认端口（http/ws=80，https/wss=443）。 */
static void build_server_url(const char *proto, const char *addr, const char *port,
                             char *out, size_t out_size)
{
    bool https = (proto && strcmp(proto, "https") == 0);
    const char *p = addr ? addr : "";
    while (*p == ' ' || *p == '\t') p++;

    if (strncmp(p, "wss://", 6) == 0) { https = true; p += 6; }
    else if (strncmp(p, "ws://", 5) == 0) { https = false; p += 5; }
    else if (strncmp(p, "https://", 8) == 0) { https = true; p += 8; }
    else if (strncmp(p, "http://", 7) == 0) { https = false; p += 7; }

    // 只取 host[:port]，路径丢弃（WebSocket 路径固定为 SERVER_PATH）
    char host[96] = {0};
    size_t n = 0;
    while (*p && *p != '/' && n < sizeof(host) - 1) {
        host[n++] = *p++;
    }
    while (n > 0 && (host[n - 1] == ' ' || host[n - 1] == '\t')) {
        host[--n] = '\0';
    }
    host[n] = '\0';
    if (host[0] == '\0') {
        strlcpy(out, SERVER_URL_DEFAULT, out_size);
        return;
    }

    // host 本身已带端口（最后一个 ':' 之后全是数字）时忽略端口输入框
    bool has_port = false;
    const char *colon = strrchr(host, ':');
    if (colon && colon[1]) {
        has_port = true;
        for (const char *q = colon + 1; *q; q++) {
            if (*q < '0' || *q > '9') { has_port = false; break; }
        }
    }

    const char *scheme = https ? "wss" : "ws";
    if (has_port) {
        snprintf(out, out_size, "%s://%s", scheme, host);
    } else if (port && port[0]) {
        snprintf(out, out_size, "%s://%s:%s", scheme, host, port);
    } else {
        snprintf(out, out_size, "%s://%s:%d", scheme, host, https ? 443 : 80);
    }
}

esp_err_t websocket_init(void)
{
    ESP_LOGI(TAG, "初始化WebSocket...");
    s_gave_up = false;
    s_disconnect_count = 0;

    // 获取设备MAC地址（DEVICE_ID 可能是 32 字符的 UUID，缓冲区需足够大）
    char device_mac[64];
    device_id_get(device_mac, sizeof(device_mac));

    // 从 NVS 读取服务器配置（配网时保存）
    // 配网数据字段: ext4=协议(http/https), ext5=地址, ext6=端口
    char server_url[128] = {0};

    nvs_handle_t nvs_handle;
    if (nvs_open("esp-ai-kv", NVS_READONLY, &nvs_handle) == ESP_OK) {
        // 从 ext4/ext5/ext6 组合构建服务器地址
        char ext4[8] = {0}, ext5[64] = {0}, ext6[8] = {0};
        size_t len = sizeof(ext4);
        (void)(nvs_get_str(nvs_handle, "ext4", ext4, &len) == ESP_OK);
        len = sizeof(ext5);
        bool has_ext5 = (nvs_get_str(nvs_handle, "ext5", ext5, &len) == ESP_OK);
        len = sizeof(ext6);
        (void)(nvs_get_str(nvs_handle, "ext6", ext6, &len) == ESP_OK);

        if (has_ext5 && ext5[0]) {
            // 自定义服务器：支持域名/完整 URL，端口可留空（自动用 80/443）
            build_server_url(ext4[0] ? ext4 : "http", ext5, ext6,
                             server_url, sizeof(server_url));
            ESP_LOGI(TAG, "使用自定义服务器: %s", server_url);
        } else {
            // 用户未配置服务端地址：不连接服务端（用户要求"没配服务端就不连"）。
            // 配网页填好地址保存重启后、或运行时改配置触发 force_reconnect，
            // 都会重新走到这里读取新配置。
            ESP_LOGI(TAG, "未配置服务端地址（ext5 为空），跳过 WebSocket 连接");
            s_server_http_base[0] = '\0';
            nvs_close(nvs_handle);
            return ESP_OK;
        }

        nvs_close(nvs_handle);
    } else {
        // NVS 打开失败：视为未配置服务端，不连接
        ESP_LOGW(TAG, "NVS 打开失败，视为未配置服务端，跳过 WebSocket 连接");
        s_server_http_base[0] = '\0';
        return ESP_OK;
    }

    ESP_LOGD(TAG, "服务器地址: %s", server_url);

    // 将 WebSocket URL 转换为 HTTP 基础 URL（用于 OTA 查询）
    if (strncmp(server_url, "wss://", 6) == 0) {
        snprintf(s_server_http_base, sizeof(s_server_http_base), "https://%s", server_url + 6);
    } else if (strncmp(server_url, "ws://", 5) == 0) {
        snprintf(s_server_http_base, sizeof(s_server_http_base), "http://%s", server_url + 5);
    } else {
        strlcpy(s_server_http_base, server_url, sizeof(s_server_http_base));
    }
    ESP_LOGD(TAG, "OTA HTTP 基础地址: %s", s_server_http_base);

    // #region debug-point bypass-probe
    /* 记录主机/端口，供推流期的旁路连通性探测用（区分"设备到服务器这条路断了"
       和"链路通但 WS 任务没在读"）。 */
    {
        const char *hp = server_url;
        if (strncmp(hp, "wss://", 6) == 0) hp += 6;
        else if (strncmp(hp, "ws://", 5) == 0) hp += 5;
        else if (strncmp(hp, "https://", 8) == 0) hp += 8;
        else if (strncmp(hp, "http://", 7) == 0) hp += 7;
        strlcpy(g_ws_host, hp, sizeof(g_ws_host));
        char *slash = strchr(g_ws_host, '/');
        if (slash) *slash = '\0';
        char *colon = strrchr(g_ws_host, ':');
        g_ws_port = 0;
        if (colon) {
            g_ws_port = atoi(colon + 1);
            *colon = '\0';
        }
        if (g_ws_port <= 0) {
            g_ws_port = (strncmp(server_url, "wss://", 6) == 0) ? 443 : 80;
        }
        ESP_LOGI(TAG, "旁路探针目标: %s:%d", g_ws_host, g_ws_port);
    }
    // #endregion

    // 自定义服务器：只传 mac 作为设备标识
    // 设备绑定时服务端会返回 bind_code，用户在 App 输入后完成绑定
    // has_display=0/1：上报屏幕能力，服务端据此对设备级插件做能力适配
    // （无屏设备自动隐藏 screen 等 requires=display 插件的工具）
    char url[1024];
    snprintf(url, sizeof(url),
             "%s%s?mac=%s&v=%s&AUDIO_BUFFER_SIZE=%d"
             "&spk_sample_rate=%d&spk_channels=%d&spk_format=mp3&spk_bitrate=%d"
             "&has_display=%d&bin_id=%s",
             server_url, SERVER_PATH,
             device_mac, FIRMWARE_VERSION,
             SPK_STREAM_BUF_SIZE, SPK_SAMPLE_RATE, AUDIO_CHANNELS, 64,
             display_has_graphic() ? 1 : 0,
             board_get_bin_id());

    ESP_LOGI(TAG, "WebSocket URL: %s", url);

    esp_websocket_client_config_t websocket_cfg = {
        .uri = url,
#ifdef CONFIG_IDF_TARGET_ESP32C3
        .buffer_size = 2048,       // C3 无 PSRAM：静态模式分配 2×buffer，降到 2KB 才能过初始化
        .task_stack = 6144,        // C3 收紧任务栈
#else
        // memfix17：8KB → 4KB。非动态缓冲模式下 rx/tx 各占一份（共 8KB），
        // 常驻 AFE 后内部最大连续块只有 4KB，表情下载/OTA 全被内存门槛挡住；
        // 大帧分片由 s_bin_msg 重组逻辑按 payload_offset 拼接，收小不会丢数据。
        // 2026-12-18：改为跟 CONFIG_WS_BUFFER_SIZE 联动（默认仍是 4096），
        // 这样"大缓冲测速固件"只需改 sdkconfig，不用再动代码。
        .buffer_size = CONFIG_WS_BUFFER_SIZE,
        // memfix24：5120 → 7168。唤醒后发送 start + 会话 JSON 处理会把栈打满，
        // 实测 5120 触发 "stack overflow in task websocket_task" 立即重启。
        // 8192 曾因内部最大连续块不足导致 WS 初始化失败，7168 是当前内存下的折中。
        .task_stack = 7168,
#endif
        .disable_auto_reconnect = false,   // 使用库自带的自动重连
        .enable_close_reconnect = true,    // 服务端关闭连接后由库自动重连（否则库任务退出后需手动重启，易卡死）
        .reconnect_timeout_ms = 3000,      // 断线后 3 秒重连
        // 5 秒网络超时。原来是 15s：链路"假在线"（TCP 黑洞、无 FIN）时库要等
        // 满 15s 才报 read(-1)，而 websocket_force_reconnect() 的 stop() 会被
        // 这次阻塞读拖住——实测 234193ms 发起重连，到 246189ms 才退出来，
        // 12 秒里不读 socket，设备接收窗口被服务端推流灌死后彻底堵住。
        // 5s 和上面的 3s 静默看门狗同量级，弱网重连不会再拖过 5 秒。
        .network_timeout_ms = 5000,
        // 启用完整证书校验（SNI + CN/SAN）。
        // 之前 skip_cert_common_name_check=true 会连带禁用 SNI，导致 Caddy 等
        // 按 SNI 分发证书的反向代理无法识别域名，TLS 握手直接失败
        // （日志表现：skip_common_name=true: SNI disabled + mbedtls_ssl_handshake -0x7780）。
        // ESP-IDF v6.1 的 esp_crt_bundle_attach 已内置 Let's Encrypt 根证书，
        // 可正常校验 wss://ai.zlovey.top 这类 LE 签发的证书。
        .skip_cert_common_name_check = false,
        .crt_bundle_attach = esp_crt_bundle_attach,
        // 音频帧经 WS 大流量下发，websocket 任务必须及时处理：
        // 默认优先级 5 + tskNO_AFFINITY 可能被调度到 core1 被 wakenet(7) 抢占，
        // 导致音频帧处理延迟 → 流缓冲排空 → I2S 欠载（音乐卡顿）。
        // 提到优先级 7（与 wakenet 同级）并固定 core0（与 wakenet 分离），
        // 保证音频帧及时写入流缓冲。websocket 任务大部分时间阻塞在网络 I/O，
        // 不会饿死低优先级任务。
#if CONFIG_WS_BUFFER_SIZE >= 16384
        // 大缓冲测速固件：收包缓冲放大后，把 WS 任务再提一档（9）并留在 core0，
        // 避免下载高峰被同核的 LVGL/wakenet 抢占导致 recv 超时断连。
        .task_prio = 9,
#else
        .task_prio = 7,
#endif
        .task_core_id_set = true,
        .task_core_id = 0,
        /* 链路保活（主动 PING/PONG）：默认 10s 一探、10s 等 PONG 太慢——实测
           推流 13~70 秒后链路会"假在线"（双向静默、s_is_connected 仍为真），
           要等 network_timeout_ms(15s) 读超时才报错，期间画面音频全停。
           改成 2s 一探、3 秒没 PONG 直接判死链：
             - 服务端（uvicorn + websockets）在协议层自动回 PONG，Caddy 透传；
             - 库内部 `import esp_websocket_client` 状态机每 1s 轮询一次，
               所以最坏 ~4s 内就能 abort → 自动重连 → 视频续推接管；
             - 若某天服务端/代理不回 PONG，把 disable_pingpong_discon 置 true
               即可退回旧行为（只靠读超时 + 应用层心跳）。 */
        .ping_interval_sec = 2,
        .pingpong_timeout_sec = 3,
    };

    if (s_ws_mutex == NULL) {
        s_ws_mutex = xSemaphoreCreateMutex();
    }
    if (s_tx_mutex == NULL) {
        s_tx_mutex = xSemaphoreCreateMutex();
    }
    if (s_recon_mutex == NULL) {
        s_recon_mutex = xSemaphoreCreateMutex();
    }

    s_client = esp_websocket_client_init(&websocket_cfg);
    if (s_client == NULL) {
        ESP_LOGE(TAG, "WebSocket初始化失败");
        return ESP_FAIL;
    }

    esp_websocket_register_events(s_client, WEBSOCKET_EVENT_ANY, websocket_event_handler, NULL);

    esp_err_t err = esp_websocket_client_start(s_client);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "WebSocket启动失败: %s", esp_err_to_name(err));
        return err;
    }

    /* 独立 WS 看门狗：只在第一次成功起客户端后创建一次 */
    if (!s_wd_started) {
        s_wd_started = true;
        BaseType_t wd_ok = xTaskCreatePinnedToCoreWithCaps(
            ws_watchdog_task, "ws_wd", 3072, NULL, 2, NULL,
            BOARD_TASK_CORE_1, BOARD_STACK_CAPS_AUDIO);
        if (wd_ok != pdPASS) {
            s_wd_started = false;
            ESP_LOGW(TAG, "WS 看门狗任务创建失败（内存不足），下次初始化再试");
        } else {
            ESP_LOGW(TAG, "WS 看门狗已启动（5 秒状态巡检 / 30 秒卡死解锁 / 5 分钟重启兜底）");
        }
    }

    // 收包与解码分核：esp_websocket_client 的任务没有亲和性，且当前内核是
    // 非 SMP 版本（vTaskCoreAffinitySet 只在 FreeRTOS-Kernel-SMP 里有），
    // 运行时改不了。实测收包本身并不贵（core0 空闲 100%），真正和视频解码
    // 抢 core1 的是"MP3 喂 PCM"——见 video_commands.c 的 net_audio_task，
    // 已单独建到 core0，解码+推屏留在 core1。

    // 预创建 OTA 检查任务（6KB 内部栈）：此刻处于开机早期，音频/SD/表情下载
    // 尚未吃掉内部 RAM，最大连续块足够分配。之前等到首次 WS 连接事件（约 5 秒，
    // 音频初始化之后）才创建，内部 RAM 碎片化后 6KB 连续块拿不到，OTA 检查与
    // 表情下载全部缺失。任务内部会自行等待 WS 连接再执行检查。
    websocket_trigger_ota_check();

    ESP_LOGI(TAG, "WebSocket初始化完成");
    return ESP_OK;
}

esp_err_t websocket_send_text(const char *text)
{
    if (s_client == NULL || !s_is_connected) {
        ESP_LOGW(TAG, "WebSocket未连接");
        return ESP_ERR_INVALID_STATE;
    }
    if (!ws_tx_lock()) {
        ESP_LOGW(TAG, "发送文本跳过：WS 正在重建");
        return ESP_ERR_INVALID_STATE;
    }

    int len = esp_websocket_client_send_text(s_client, text, strlen(text), pdMS_TO_TICKS(200));
    ws_tx_unlock();
    if (len < 0) {
        ESP_LOGE(TAG, "发送文本失败");
        return ESP_FAIL;
    }

    return ESP_OK;
}

esp_err_t websocket_send_text_nb(const char *text)
{
    if (s_client == NULL || !s_is_connected) {
        return ESP_ERR_INVALID_STATE;
    }
    if (!ws_tx_lock()) {
        return ESP_ERR_INVALID_STATE;
    }

    int len = esp_websocket_client_send_text(s_client, text, strlen(text), pdMS_TO_TICKS(50));
    ws_tx_unlock();
    if (len < 0) {
        return ESP_FAIL;
    }

    return ESP_OK;
}

esp_err_t websocket_send_binary(const uint8_t *data, size_t len)
{
    if (s_client == NULL || !s_is_connected) {
        return ESP_ERR_INVALID_STATE;
    }

    // 超时必须短于 esp_websocket_client 的 PING 锁超时（WEBSOCKET_TX_LOCK_TIMEOUT_MS=2000ms）！
    // 否则 TCP 发送阻塞（服务器不消费数据导致 snd_buf 满）时，本函数会长时间持有
    // tx_lock，库内部任务发送 PING 拿不到锁 → "Could not lock ws-client ... for PING"
    // → PING 超时判定连接异常 → 整条连接被强制断开。
    // 实测：服务器 8 秒不读数据时，5 秒超时的 send_bin 饿死了 PING，导致 ASR 中段线。
    // 改为 1500ms：TCP 堵塞时主动放弃本次发送（mic_task 连续失败 3 次会停止采集），
    // PING 最多等 1500ms 即可拿到锁，连接保持存活，服务器恢复后 ASR 可重试。
    if (!ws_tx_lock()) {
        return ESP_ERR_INVALID_STATE;   // WS 正在重建：本次上行丢弃，别写已释放的 TLS
    }
    int sent = esp_websocket_client_send_bin(s_client, (const char *)data, len, pdMS_TO_TICKS(1500));
    if (sent >= 0) {
        ws_tx_unlock();
        return ESP_OK;
    }

    ws_tx_unlock();
    ESP_LOGW(TAG, "发送二进制数据失败 (sent=%d)", sent);
    return ESP_FAIL;
}

bool websocket_is_connected(void)
{
    return s_is_connected;
}

// WS 是否"真活着"：连接建立且最近 20 秒收到过服务端数据。
// S31 蓝牙挤瘫 WiFi 时连接名义在线但数据黑洞（心跳也收不到），
// 关键补发（如 bt_speaker 结果）要用本函数区分死链，避免把重试次数烧在黑洞里。
bool websocket_link_fresh(void)
{
    if (!s_is_connected) return false;
    if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
    int64_t last = s_last_keepalive_ms;
    if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
    if (last == 0) return false;   // 重连后还没收到过任何服务端数据
    return (esp_timer_get_time() / 1000 - last) < 20000;
}

// 是否处于音乐推流模式（play_audio + tts_task_id="play_music"）
// 音乐音频经 WS 大流量下发，audio_spk_write 需快速写入不阻塞 WebSocket 回调，
// 否则服务端后续文本指令(停止/切歌/音量等)会被音乐帧阻塞而延迟执行
bool websocket_is_music_streaming(void)
{
    return s_music_streaming;
}

/* Lua music.play 走的是「设备自己 HTTP 拉流」通路，不经过服务端 play_audio，
 * 因此上面那条 tts_task_id=="play_music" 的判定永远不会命中，s_music_streaming
 * 恒为 false —— 音乐数据就走进了 audio_spk_write() 的**普通 TTS 分支**：
 * 1000ms 超长阻塞 + 溢出时 send_flow_control()（音乐场景服务端根本不在推流，
 * 这次流控是白发，还白白拖慢拉流任务）。而 network_audio_task 一旦被阻塞
 * 1 秒就停止读 socket，流缓冲立刻抽干 → I2S 写入间隔 8.9s/9.6s（DMA 饿死）。
 * 这里由 network_audio_play()/stop() 在播放生命周期内直接置位，让本地拉流
 * 也享受 500ms 短阻塞 + 反压 + 静默丢弃那套策略。 */
void websocket_set_music_streaming(bool on)
{
    s_music_streaming = on;
}

// 获取服务器 HTTP 基础地址（用于表情下载等 HTTP 请求）
// 返回 ws/wss 转 http/https 后的地址，如 "http://192.168.31.176:8088"
const char *websocket_get_http_base(void)
{
    return s_server_http_base;
}

// 当前是否处于"ASR 已结束、会话还没结束"的思考窗（iat_end → session_end）。
// s_llm_start_ms 的生命周期正好是这个窗口：iat_start 清零、iat_end 置位、
// session_end 清零。供 wakeup.c 的思考窗 VAD 打断使用。
bool websocket_is_awaiting_reply(void)
{
    return s_llm_start_ms > 0;
}

// 重置对话状态（唤醒/打断时调用，与 Arduino wakeUp 中 esp_ai_session_id = "" 一致）
void websocket_reset_conversation_state(void)
{
    if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
    s_current_session_id[0] = '\0';
    s_current_tts_task_id[0] = '\0';
    s_audio_playing = false;
    s_audio_over_sent = false;
    s_drain_action = DRAIN_ACTION_NONE;
    if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
    if (s_drain_check_timer) {
        esp_timer_stop(s_drain_check_timer);
    }
}

// keepalive 超时检测：如果超过 45 秒没收到 keepalive，主动断开
void websocket_check_keepalive(void)
{
    // 已停止自动重连（离线）：不再做唤醒超时重连、复活、整机重启兜底
    if (s_gave_up) return;

    int64_t now_ms = esp_timer_get_time() / 1000;

    // 唤醒响应超时检测（必须放在连接状态判断之前：即使 s_is_connected 为 false，
    // 只要唤醒消息已发送且 10 秒无任何服务端数据，都判定连接异常并主动重连，
    // 否则半开连接下“无法唤醒”无法自愈）。
    // 10s 而非 6s：服务端唤醒音频 TTS 冷缓存合成（连接/合成超时上限）可能超过 6s，
    // 放宽可减少对正常但偏慢响应的误杀，超时后重连再试一次基本可恢复。
    if (s_wakeup_pending) {
        if (now_ms - s_wakeup_sent_ms > 10000) {
            ESP_LOGW(TAG, "唤醒消息 10 秒无响应，判定连接异常，主动重连");
            s_wakeup_pending = false;
            if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
            s_is_connected = false;
            s_audio_playing = false;
            if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
            display_show_status("连接异常，重连中...");
            websocket_force_reconnect();
            wakeup_resume();   // 恢复语音唤醒，等重连成功后再试
            power_manager_set_active(false);  // 回待机省电（WiFi modem sleep）
        }
    }

    if (!s_is_connected) {
        /* 上电时 WebSocket 早于 DHCP 创建：首次连接失败后库任务可能停摆，
           而 s_last_success_ms 仍为 0，原有 30s 复活逻辑不会触发。
           这里对"从未连上"的情况补一条兜底：每 15 秒重建一次客户端。 */
        static int64_t s_last_revive_ms = 0;
        if (s_client && s_last_success_ms == 0 && wifi_is_connected()) {
            if (s_last_revive_ms == 0) {
                s_last_revive_ms = now_ms;
            } else if (now_ms - s_last_revive_ms > 15000) {
                s_last_revive_ms = now_ms;
                if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
                bool need_revive = !s_reconnect_pending;
                if (need_revive) s_reconnect_pending = true;
                if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
                if (need_revive) {
                    ESP_LOGW(TAG, "服务从未连上，重建 WebSocket 客户端");
                    if (xTaskCreate(reconnect_task, "ws_recon", 2048, NULL, 3, NULL) != pdPASS) {
                        // 建任务失败必须清 pending，否则复活逻辑被永久卡死
                        if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
                        s_reconnect_pending = false;
                        if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
                        ESP_LOGW(TAG, "创建重连任务失败（内存不足），稍后重试");
                    }
                }
            }
        }
        // 复活保障：手动 start/stop 与库的自动重连竞态可能让客户端彻底停摆
        // （状态机停在 STOPPED，自动重连不再工作），30s 没有任何入站数据后重建一次。
        // 30 秒节流：本函数由唤醒循环高频调用，不节流会在断链期每几秒派一个重连
        // 任务，互相抢 stop/start（"Client was not started"/"The client has started"）。
        static int64_t s_last_revive_30s = 0;
        if (s_client && s_last_success_ms != 0 &&
            now_ms - ws_last_activity_ms() > 30000 &&
            (s_last_revive_30s == 0 || now_ms - s_last_revive_30s > 30000)) {
            if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
            bool need_revive = !s_reconnect_pending;
            if (need_revive) {
                s_reconnect_pending = true;
                s_last_revive_30s = now_ms;
            }
            if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
            if (need_revive) {
                ESP_LOGW(TAG, "断联超 30s 且客户端未恢复，强制重建连接");
                if (xTaskCreate(reconnect_task, "ws_recon", 2048, NULL, 3, NULL) != pdPASS) {
                    // 建任务失败必须清 pending，否则复活逻辑被永久卡死
                    if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
                    s_reconnect_pending = false;
                    if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
                    ESP_LOGW(TAG, "创建重连任务失败（内存不足），稍后重试");
                }
            }
            // 射频假死升级：WiFi 名义在线且有 IP，但断联 90 秒都连不回——
            // 库的重建循环里连接失败可能是静默的（不产生 DISCONNECTED 事件，
            // 事件驱动的假死计数不涨），这里按时间兜底强制 WiFi 重新关联
            // （60 秒冷却防抖）。蓝牙音箱侧自动回连会把 WiFi 重新挤瘫，
            // 只有重新关联才能救回来。
            if (wifi_is_connected() && net_has_ip() &&
                now_ms - ws_last_activity_ms() > 90000 &&
                (s_last_wifi_force_ms == 0 || now_ms - s_last_wifi_force_ms > 60000)) {
                size_t ifree2 = heap_caps_get_free_size(MALLOC_CAP_INTERNAL);
                if (ifree2 < 8 * 1024) {
                    ESP_LOGE(TAG, "断联超 90s，但内部堆仅 %uB（<8KB），判为内存不足，不强连 WiFi",
                             (unsigned)ifree2);
                } else {
                    s_last_wifi_force_ms = now_ms;
                    ESP_LOGE(TAG, "断联超 90s（无任何入站数据）且 WiFi 名义在线，判定射频假死，强制 WiFi 重连");
                    wifi_force_reconnect();
                }
            }
        }
        // 整机重启兜底：库自动重连 + 复活保障都失效时，断联超 5 分钟整机重启
        if (s_last_success_ms != 0 && now_ms - ws_last_activity_ms() > WS_RESTART_AFTER_MS) {
            ESP_LOGE(TAG, "断联超过 %d 分钟仍无法恢复，整机重启兜底", (int)(WS_RESTART_AFTER_MS / 60000));
            vTaskDelay(pdMS_TO_TICKS(200));
            esp_restart();
        }
        return;
    }

    // 用锁保护 s_last_keepalive_ms 的读取（int64_t 跨任务无锁访问不安全）
    if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
    int64_t last_keepalive = s_last_keepalive_ms;
    if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);

    // 首次收到 keepalive 之前不检测（s_last_keepalive_ms == 0）
    if (last_keepalive == 0) return;

    int64_t elapsed = now_ms - last_keepalive;
    int timeout_ms = s_keepalive_timeout_ms;
    if (timeout_ms < 2000) timeout_ms = 2000;
    if (elapsed > timeout_ms) {
        ESP_LOGW(TAG, "Keepalive 超时: %lld 秒未收到心跳，主动断开", elapsed / 1000);
        if (s_ws_mutex) xSemaphoreTake(s_ws_mutex, portMAX_DELAY);
        s_is_connected = false;
        s_audio_playing = false;
        if (s_ws_mutex) xSemaphoreGive(s_ws_mutex);
        display_show_status("心跳超时，重连中...");
        // 走统一的 force_reconnect（内部有 reconnect_pending 防重入，
        // 直接 start() 会与库的重连状态机竞态导致客户端停摆）
        websocket_force_reconnect();
    }
}

/* 应用层心跳超时门限（ms）。媒体推流时调到 6s：推流期间数据连续，静默 6s
   即"假在线"；普通会话保持 45s。传 0 恢复默认。 */
void websocket_set_keepalive_timeout_ms(int ms)
{
    if (ms <= 0) ms = 45000;
    s_keepalive_timeout_ms = ms;
}

// 标记唤醒消息已发送，启动唤醒响应超时检测
void websocket_mark_wakeup_sent(void){
    s_wakeup_pending = true;
    s_wakeup_sent_ms = esp_timer_get_time() / 1000;
}

// 清除唤醒响应超时检测（收到服务端数据/连接事件时调用）
void websocket_clear_wakeup_pending(void)
{
    s_wakeup_pending = false;
}
