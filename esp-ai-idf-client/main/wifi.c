#include "config.h"
#include "eeui_port.h"
#include "provisioning.h"
#include "wifi_store.h"
#include "esp_wifi.h"
#include "esp_coexist.h"
#include "bt_speaker.h"
#include "esp_event.h"
#include "esp_netif.h"
#include "nvs_flash.h"
#include "nvs.h"

// WiFi 缓冲数量：S3（有 PSRAM）用 32 动态缓冲；C3 无 PSRAM 必须收紧，
// 否则 WiFi 吃掉太多堆导致音频/唤醒初始化失败
#ifdef CONFIG_IDF_TARGET_ESP32C3
#define ESP_AI_WIFI_DYN  8
#define ESP_AI_WIFI_CACHE 4
#define ESP_AI_WIFI_MGMT    16
#define ESP_AI_WIFI_STATIC_RX 4
#else
// memfix21：动态 RX/TX 缓冲 32→16。每个缓冲 1.6KB（必须内部 RAM），
// 32 个在对话/下载高峰能吃掉 ~50KB 内部 RAM。16 个（26KB 上限）远高于
// C3 分支的 8，对 240x240 设备的 WS 音频流 + HTTP 下载依然充裕。
// 注意：这里硬编码的值会覆盖 sdkconfig，改 WiFi 缓冲必须改这里。
#define ESP_AI_WIFI_DYN  16
// memfix20：cache tx 8→4。ai-vox3 内部 RAM 常驻只剩 ~6KB，每个 cache 缓冲
// ~1.6KB，减半可腾出 ~6.4KB 给表情下载/OTA（与 C3 取值一致，实测不影响
// 语音上行：上行帧 ~1.6KB，4 个 cache 足够轮转）。
#define ESP_AI_WIFI_CACHE 4
#define ESP_AI_WIFI_MGMT    32
#define ESP_AI_WIFI_STATIC_RX 6
#endif

static const char *TAG = "wifi";

EventGroupHandle_t s_wifi_event_group;
// 临界区自旋锁：保护 s_retry_num / s_provisioning_mode 的跨任务访问
// （事件循环任务 event_handler 与主任务 wifi_init 并发读写）
static portMUX_TYPE s_wifi_lock = portMUX_INITIALIZER_UNLOCKED;
static int s_retry_num = 0;
static esp_netif_t *s_sta_netif = NULL;
// volatile: 跨任务访问（事件任务写、其他任务读），int8_t 写入在 ESP32 上原子
volatile int8_t s_wifi_rssi = -127;  // 当前 WiFi RSSI 值，供 eeui_port 信号图标使用（-127 表示未连接）
/* 断线重连计数：把"设备 RF 掉了"和"AP/上行侧掉了"分开看时，断流前后
   这个计数有没有涨是决定性证据（不涨 = 链路没掉事件，问题在对端）。 */
static volatile uint32_t s_wifi_reconn = 0;

uint32_t wifi_get_reconnect_count(void)
{
    return s_wifi_reconn;
}

static bool s_provisioning_mode = false;

// 事件处理器 instance handle（静态），用于避免重复注册
static esp_event_handler_instance_t s_wifi_inst_any_id = NULL;
static esp_event_handler_instance_t s_wifi_inst_got_ip = NULL;

/* 当前 STA 是否写入了可用的 WiFi 凭据（memfix7 起无凭据开机 STA 空转，
   凭据判断以驱动里的 STA 配置为准：空配置 = 无凭据） */
static bool sta_has_credentials(void)
{
    wifi_config_t cfg;
    if (esp_wifi_get_config(WIFI_IF_STA, &cfg) != ESP_OK) return false;
    return cfg.sta.ssid[0] != 0;
}

static void event_handler(void *arg, esp_event_base_t event_base,
                          int32_t event_id, void *event_data)
{
    if (event_base == WIFI_EVENT && event_id == WIFI_EVENT_STA_START) {
        bool prov_mode;
        taskENTER_CRITICAL(&s_wifi_lock);
        prov_mode = s_provisioning_mode;
        taskEXIT_CRITICAL(&s_wifi_lock);
        // 连接动作一律由各入口显式发起（开机有凭据 / 设置页切换 / 配网结束），
        // 这里不再隐式 connect：驱动可能从 NVS 恢复旧 STA 配置，一旦在此
        // 自动连接就会产生"Haven't to connect to a suitable AP now!"无限重试，
        // 射频被占满导致手机能看到 xiaoming 却关联不上（实测复现）。
        ESP_LOGI(TAG, "STA 已启动（prov_mode=%d, 有凭据=%d），连接由入口显式发起",
                 (int)prov_mode, (int)sta_has_credentials());
    } else if (event_base == WIFI_EVENT && event_id == WIFI_EVENT_STA_DISCONNECTED) {
        bool prov_mode;
        taskENTER_CRITICAL(&s_wifi_lock);
        prov_mode = s_provisioning_mode;
        taskEXIT_CRITICAL(&s_wifi_lock);
        // 通知板级扩展组件（extras）：网络断开（esp_event 任务上下文，回调必须快速返回）
        board_extra_broadcast_event(BOARD_EVENT_NETWORK_DOWN, NULL);
        if (prov_mode || !sta_has_credentials()) {
            return;
        }
        wifi_event_sta_disconnected_t *discon = (wifi_event_sta_disconnected_t *)event_data;
        s_wifi_rssi = -127;
        s_wifi_reconn++;
        int retry;
        taskENTER_CRITICAL(&s_wifi_lock);
        retry = s_retry_num;
        taskEXIT_CRITICAL(&s_wifi_lock);
        ESP_LOGI(TAG, "WiFi断开, reason=%d, retry=%d/%d",
                 discon ? discon->reason : -1,
                 retry, WIFI_MAXIMUM_RETRY);
        bool should_retry;
        taskENTER_CRITICAL(&s_wifi_lock);
        should_retry = (s_retry_num < WIFI_MAXIMUM_RETRY);
        if (should_retry) {
            s_retry_num++;
        }
        taskEXIT_CRITICAL(&s_wifi_lock);
        if (should_retry) {
            // 延迟后重连：避免快速失败循环，给路由器/网络恢复时间
            vTaskDelay(pdMS_TO_TICKS(WIFI_RETRY_DELAY_MS));
            esp_wifi_connect();
            ESP_LOGI(TAG, "重试连接WiFi (%d/%d)...", s_retry_num, WIFI_MAXIMUM_RETRY);
        } else {
            xEventGroupSetBits(s_wifi_event_group, WIFI_FAIL_BIT);
            ESP_LOGE(TAG, "WiFi连接失败，进入配网模式");
        }
    } else if (event_base == IP_EVENT && event_id == IP_EVENT_STA_GOT_IP) {
        ip_event_got_ip_t *event = (ip_event_got_ip_t *)event_data;
        ESP_LOGI(TAG, "获取到IP地址: " IPSTR, IP2STR(&event->ip_info.ip));
        // 通知板级扩展组件（extras）：网络就绪
        board_extra_broadcast_event(BOARD_EVENT_NETWORK_UP, NULL);
        taskENTER_CRITICAL(&s_wifi_lock);
        s_retry_num = 0;
        s_provisioning_mode = false;
        taskEXIT_CRITICAL(&s_wifi_lock);
        xEventGroupSetBits(s_wifi_event_group, WIFI_CONNECTED_BIT);
        // 连接/重连成功后刷新 RSSI：DISCONNECTED 会把它置 -127，而 wifi_after_connected()
        // 只在开机执行一次。发生过 wifi_force_reconnect() 后（WS 断联自愈会触发）这里不
        // 刷新的话，信号图标会永远停在 0 格，尽管 WiFi 已重新拿到 IP。
        {
            wifi_ap_record_t ap_info;
            if (esp_wifi_sta_get_ap_info(&ap_info) == ESP_OK) {
                s_wifi_rssi = ap_info.rssi;
            } else {
                s_wifi_rssi = -127;
            }
        }
        // 网络就绪：通知 WebSocket 立即建立连接（上电时它可能先于 DHCP 创建）
        websocket_on_network_up();
        // 记录本次成功连接的 WiFi（SSID + 密码），供设置页切换网络用
        wifi_config_t cur = {0};
        if (esp_wifi_get_config(WIFI_IF_STA, &cur) == ESP_OK) {
            wifi_store_record((const char *)cur.sta.ssid, (const char *)cur.sta.password);
        }
    }
}

// 清除 BLE 临时标记
static void clear_ble_temp_flag(void)
{
    nvs_handle_t h;
    if (nvs_open("esp-ai-kv", NVS_READWRITE, &h) == ESP_OK) {
        char ble_temp[4] = {0};
        size_t len = sizeof(ble_temp);
        if (nvs_get_str(h, "_ble_temp_", ble_temp, &len) == ESP_OK && strcmp(ble_temp, "1") == 0) {
            nvs_set_str(h, "_ble_temp_", "0");
            nvs_commit(h);
            ESP_LOGI(TAG, "BLE temp flag cleared after WiFi connected");
        }
        nvs_close(h);
    }
}

/* ============ 后台连接 / 配网（不阻塞开机菜单） ============ */
/* 连接成功后的收尾：记录 RSSI、清 BLE 临时标记、关 WiFi 省电（对话低延迟） */
static void wifi_after_connected(void)
{
    ESP_LOGI(TAG, "WiFi连接成功");
    wifi_ap_record_t ap_info;
    if (esp_wifi_sta_get_ap_info(&ap_info) == ESP_OK) {
        s_wifi_rssi = ap_info.rssi;
        ESP_LOGI(TAG, "RSSI: %d dBm", s_wifi_rssi);
    }
    clear_ble_temp_flag();
    esp_err_t ps_err = esp_wifi_set_ps(WIFI_PS_NONE);
    if (ps_err != ESP_OK) {
        ESP_LOGW(TAG, "设置 WiFi 省电模式(WIFI_PS_NONE)失败: %s", esp_err_to_name(ps_err));
    }
    ESP_LOGI(TAG, "WiFi省电模式已禁用");
}

/* 等首次连接结果：成功→收尾。
   在独立任务中执行，开机菜单与本机功能不受影响。
   失败（已保存凭据连不上）不再自动开热点：保持 STA 重试，路由器恢复后
   自动上线；配网一律由用户从 设置→连接新WiFi 手动进入。 */
static void wifi_boot_watch_body(void)
{
    EventBits_t bits = xEventGroupWaitBits(s_wifi_event_group,
            WIFI_CONNECTED_BIT | WIFI_FAIL_BIT,
            pdFALSE, pdFALSE, pdMS_TO_TICKS(WIFI_CONNECT_WAIT_MS));

    if (bits & WIFI_CONNECTED_BIT) {
        wifi_after_connected();
        provisioning_stop();   // 正常 STA 连接时为空操作（仅关闭遗留的配网热点）
        return;
    }

    ESP_LOGW(TAG, "使用已保存凭据连接失败（路由器不可达或信号差），保持重试，不自动开热点");
    // 用户要求：开机不自动打开配网热点，配网一律从 设置→连接新WiFi 手动进入。
    // 事件处理器的 STA 重试逻辑仍在（s_retry_num 上限内持续重试），路由器恢复
    // 后设备自动上线；用户也可随时从设置页手动重新配网。
}

static void wifi_boot_watch_task(void *arg)
{
    (void)arg;
    wifi_boot_watch_body();
    vTaskDelete(NULL);
}

esp_err_t wifi_init(void)
{
    ESP_LOGI(TAG, "初始化WiFi...");

    // 检查 BLE 配网临时标记（与 esp-ai-client 一致）
    {
        nvs_handle_t h;
        if (nvs_open("esp-ai-kv", NVS_READONLY, &h) == ESP_OK) {
            char ble_temp[4] = {0};
            size_t len = sizeof(ble_temp);
            if (nvs_get_str(h, "_ble_temp_", ble_temp, &len) == ESP_OK && strcmp(ble_temp, "1") == 0) {
                nvs_close(h);
                ESP_LOGI(TAG, "检测到 BLE 配网临时标记(_ble_temp_=%s)，执行 BLE 配网后连接流程...", ble_temp);
                display_show_status("蓝牙配网中...");

                ESP_ERROR_CHECK(esp_netif_init());
                ESP_ERROR_CHECK(esp_event_loop_create_default());
                s_sta_netif = esp_netif_create_default_wifi_sta();

                wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
                // static_rx_buf_num=2 会导致 WebSocket 活跃时 HTTP 连接 SYN-ACK 被丢弃
                // 6 个静态 RX 缓冲区可同时处理 WS + HTTP + beacon + 管理帧
                cfg.static_rx_buf_num = ESP_AI_WIFI_STATIC_RX;
                cfg.dynamic_rx_buf_num = ESP_AI_WIFI_DYN;
                cfg.dynamic_tx_buf_num = ESP_AI_WIFI_DYN;
                cfg.cache_tx_buf_num = ESP_AI_WIFI_CACHE;
                cfg.tx_buf_type = 1;  // dynamic
                cfg.rx_mgmt_buf_type = 0; // static
                cfg.mgmt_sbuf_num = ESP_AI_WIFI_MGMT;
                cfg.static_tx_buf_num = 0;
                cfg.beacon_max_len = 256;  // 减小 AP beacon 分配，避免内存紧张时崩溃
                ESP_ERROR_CHECK(esp_wifi_init(&cfg));
                // 共存调度偏向 WiFi：蓝牙 A2DP ACL 存在时给 WiFi 留出
                // 信标/ARP/响应窗口，否则经典蓝牙会把 WiFi 完全挤瘫
                ESP_LOGI(TAG, "共存偏好 PREFER_WIFI(早期): %s",
                         esp_err_to_name(esp_coex_preference_set(ESP_COEX_PREFER_WIFI)));
                // 凭据只存 esp-ai-kv（provisioning），WiFi 驱动不落 NVS：
                // 避免驱动恢复旧 SSID 后在"无凭据"开机时自行连接刷屏
                esp_wifi_set_storage(WIFI_STORAGE_RAM);

                // 注册 WiFi/IP 事件处理器，确保协议栈正常工作
                s_wifi_event_group = xEventGroupCreate();
                // 使用静态 instance handle，避免重复注册（防止 BLE 配网路径与正常路径重复）
                if (s_wifi_inst_any_id == NULL) {
                    ESP_ERROR_CHECK(esp_event_handler_instance_register(WIFI_EVENT,
                                    ESP_EVENT_ANY_ID, &event_handler, NULL, &s_wifi_inst_any_id));
                }
                if (s_wifi_inst_got_ip == NULL) {
                    ESP_ERROR_CHECK(esp_event_handler_instance_register(IP_EVENT,
                                    IP_EVENT_STA_GOT_IP, &event_handler, NULL, &s_wifi_inst_got_ip));
                }

                // ble_connect_wifi 会在内部完成连接/绑定/重启
                provisioning_ble_connect_wifi();
                return ESP_OK;
            }
            nvs_close(h);
        }
    }

    s_wifi_event_group = xEventGroupCreate();

    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    s_sta_netif = esp_netif_create_default_wifi_sta();
#if CONFIG_PROV_TYPE_AP
    esp_netif_create_default_wifi_ap();
#endif

    wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
    // static_rx_buf_num=2 会导致 WebSocket 活跃时 HTTP 连接 SYN-ACK 被丢弃
    // 6 个静态 RX 缓冲区可同时处理 WS + HTTP + beacon + 管理帧
    cfg.static_rx_buf_num = ESP_AI_WIFI_STATIC_RX;
    cfg.dynamic_rx_buf_num = ESP_AI_WIFI_DYN;
    cfg.dynamic_tx_buf_num = ESP_AI_WIFI_DYN;
    cfg.cache_tx_buf_num = ESP_AI_WIFI_CACHE;
    cfg.tx_buf_type = 1;  // dynamic
    cfg.rx_mgmt_buf_type = 0; // static
    cfg.mgmt_sbuf_num = ESP_AI_WIFI_MGMT;
    cfg.static_tx_buf_num = 0;
    cfg.beacon_max_len = 256;  // 减小 AP beacon 分配，避免内存紧张时崩溃
    // 打印可用内存用于调试
    ESP_LOGI(TAG, "WiFi init 前可用内部 RAM: %ld bytes",
             (long)heap_caps_get_free_size(MALLOC_CAP_INTERNAL));
    // 内存紧张时可能一次分配失败，重试 3 次
    esp_err_t wifi_err;
    for (int retry = 0; retry < 3; retry++) {
        wifi_err = esp_wifi_init(&cfg);
        if (wifi_err == ESP_OK) break;
        ESP_LOGW(TAG, "WiFi init 失败 (尝试 %d/3): %s 可用RAM:%ld",
                 retry + 1, esp_err_to_name(wifi_err),
                 (long)heap_caps_get_free_size(MALLOC_CAP_INTERNAL));
        vTaskDelay(pdMS_TO_TICKS(1000));
    }
    ESP_ERROR_CHECK(wifi_err);
    // 共存调度偏向 WiFi：蓝牙 A2DP ACL 存在时给 WiFi 留出
    // 信标/ARP/响应窗口，否则经典蓝牙会把 WiFi 完全挤瘫
    ESP_LOGI(TAG, "共存偏好 PREFER_WIFI(正常路径): %s",
             esp_err_to_name(esp_coex_preference_set(ESP_COEX_PREFER_WIFI)));
    // 凭据只存 esp-ai-kv（provisioning），WiFi 驱动不落 NVS：
    // 避免驱动恢复旧 SSID 后在"无凭据"开机时自行连接刷屏
    esp_wifi_set_storage(WIFI_STORAGE_RAM);

    esp_event_handler_instance_t instance_any_id;
    esp_event_handler_instance_t instance_got_ip;
    // 使用静态 instance handle 去重，避免与 BLE 配网路径重复注册同一回调
    if (s_wifi_inst_any_id == NULL) {
        ESP_ERROR_CHECK(esp_event_handler_instance_register(WIFI_EVENT,
                        ESP_EVENT_ANY_ID, &event_handler, NULL, &s_wifi_inst_any_id));
    } else {
        instance_any_id = s_wifi_inst_any_id;
    }
    if (s_wifi_inst_got_ip == NULL) {
        ESP_ERROR_CHECK(esp_event_handler_instance_register(IP_EVENT,
                        IP_EVENT_STA_GOT_IP, &event_handler, NULL, &s_wifi_inst_got_ip));
    } else {
        instance_got_ip = s_wifi_inst_got_ip;
    }
    (void)instance_any_id;  // 保留变量兼容（如需后续注销可使用 s_wifi_inst_* ）
    (void)instance_got_ip;

    if (provisioning_is_provisioned()) {
        ESP_LOGI(TAG, "发现已保存的WiFi凭据，直接连接...");

        char ssid[32] = {0};
        char password[64] = {0};
        esp_err_t err = provisioning_get_credentials(ssid, sizeof(ssid), password, sizeof(password));
        if (err == ESP_OK) {
            wifi_config_t wifi_config = {0};
            strlcpy((char *)wifi_config.sta.ssid, ssid, sizeof(wifi_config.sta.ssid));
            strlcpy((char *)wifi_config.sta.password, password, sizeof(wifi_config.sta.password));
            wifi_config.sta.threshold.authmode = WIFI_AUTH_WPA2_PSK;

            ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
            ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_STA, &wifi_config));
            // 在 start 之前禁用省电模式，确保 DHCP 交换期间 WiFi 不休眠
            // （MIN_MODEM 会导致 DHCP DISCOVER/REQUEST 包丢失，IP 获取超时）
            esp_wifi_set_ps(WIFI_PS_NONE);
            ESP_ERROR_CHECK(esp_wifi_start());
            // STA_START 不再隐式连接，这里显式发起（开机有凭据的正常路径）
            esp_err_t cerr = esp_wifi_connect();
            if (cerr != ESP_OK) {
                ESP_LOGW(TAG, "发起 STA 连接失败: %s", esp_err_to_name(cerr));
            }

            ESP_LOGI(TAG, "WiFi初始化完成，正在连接 %s...", ssid);

            // 连接结果放到后台任务里等：开机菜单立即可用，联网/配网都不抢屏
            // DHCP 响应可能较慢，超时需覆盖全部重试耗时（WIFI_CONNECT_WAIT_MS）
            if (xTaskCreate(wifi_boot_watch_task, "wifi_boot", 4096, NULL, 2, NULL) != pdPASS) {
                ESP_LOGW(TAG, "创建 WiFi 后台连接任务失败，改为前台等待");
                wifi_boot_watch_body();
            }
            return ESP_OK;
        }
    }

    // 未配置 WiFi：分两种情况——
    // ① 板型无完整按键（音量+/音量-/BOOT 任一缺失）：用户无法进入开机菜单，
    //    也无法从 设置→连接新WiFi 手动配网 → 开机直接进入 AP 配网模式，
    //    否则设备永远无法完成首次配网（纯砖）。配网页保存后设备自动重启，
    //    下次开机凭据已存在，走正常 STA 路径。
    // ② 有完整按键：开机不自动开热点（用户要求：配网一律从 设置→连接新WiFi
    //    手动进入，用户在配网页填好 WiFi 和服务端保存后重启才连接）。
    //    这里只把 WiFi 驱动以 STA 空转方式启动，保持后续 esp_wifi_* API 有效。
    {
        const board_config_t *bcfg = board_get_config();
        bool has_menu_keys = bcfg && bcfg->volume_up_gpio >= 0
                          && bcfg->volume_down_gpio >= 0
                          && bcfg->wake_button_gpio >= 0;
        if (!has_menu_keys) {
            ESP_LOGW(TAG, "板型无完整菜单按键（A=%d B=%d BOOT=%d），开机直接进入 AP 配网",
                     bcfg ? bcfg->volume_up_gpio : -1,
                     bcfg ? bcfg->volume_down_gpio : -1,
                     bcfg ? bcfg->wake_button_gpio : -1);
            taskENTER_CRITICAL(&s_wifi_lock);
            s_provisioning_mode = true;
            s_retry_num = 0;
            taskEXIT_CRITICAL(&s_wifi_lock);
            // 开机时唤醒/WS/音频尚未初始化，内部 RAM 最充裕，AP 热点必然起得来；
            // ap_prov_start 自己完成 STA→AP 模式切换、热点、DHCP、httpd 与配网页
            esp_err_t perr = provisioning_start();
            if (perr == ESP_OK) {
                ESP_LOGI(TAG, "开机配网已启动：热点 xiaoming（免密），http://192.168.4.1，等待手机配置");
                return ESP_OK;
            }
            ESP_LOGE(TAG, "开机自动配网启动失败: %s（按无凭据空转路径继续）", esp_err_to_name(perr));
            taskENTER_CRITICAL(&s_wifi_lock);
            s_provisioning_mode = false;
            taskEXIT_CRITICAL(&s_wifi_lock);
        }
    }
    ESP_LOGI(TAG, "未配置WiFi凭据，跳过开机自动配网（请从 设置 → 连接新WiFi 进入配网）");
    wifi_config_t unused_cfg = {0};
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_STA, &unused_cfg));
    esp_wifi_set_ps(WIFI_PS_NONE);
    ESP_ERROR_CHECK(esp_wifi_start());
    // 无凭据开机：直接停掉 WiFi。驱动在空配置下仍可能自行发起 connect 并
    // 每 ~550ms 打印 "Haven't to connect to a suitable AP now!"，射频被占满，
    // 手机能看到 xiaoming 却关联失败（实测）。进入 AP 配网时会重新 start。
    esp_err_t serr = esp_wifi_stop();
    ESP_LOGI(TAG, "无 WiFi 凭据，WiFi 已停止空转（%s），等待用户进入配网",
             esp_err_to_name(serr));
    return ESP_OK;
}

/* ============ 设置页 AP 配网入口（满负荷状态下进入，必须按序处理） ============ */
/* 历史问题：设置页直接调 provisioning_start()，从未置位 s_provisioning_mode：
   AP 模式切换断开 STA → 事件处理器自动重连（esp_wifi_connect 刷新）→ WS 掉线
   又触发 wifi_force_reconnect（同样是 disconnect/connect）→ 多方抢 STA 接口，
   配网页 /get_ssids 的 esp_wifi_scan_start 报 ESP_ERR_WIFI_STATE，热点形同虚设。
   另外满负荷状态（音频/唤醒/WS 已运行）内部 RAM 仅剩 ~9KB，WS 客户端占着
   6KB 任务栈+传输缓冲不放，AP 热点/HTTP 服务根本拿不到内存 → "开不了热点"。 */
void wifi_provisioning_begin(void)
{
    // 1. 先置配网标志：STA 断开 / WS 断开事件处理器都会跳过自动重连与 wifi_force_reconnect
    taskENTER_CRITICAL(&s_wifi_lock);
    s_provisioning_mode = true;
    s_retry_num = 0;
    taskEXIT_CRITICAL(&s_wifi_lock);
    // 2. 销毁 WS 客户端，释放其内部 RAM（配网期间服务端连接本就不可用）
    websocket_shutdown_for_provisioning();
    // 3. 干净断开 STA（标志已置位，事件处理器不会自动重连抢接口）
    esp_wifi_disconnect();
    // 4. 关键：彻底 stop，让驱动释放 STA 的 TX/RX 缓冲。只 disconnect 时
    //    缓冲仍被占用；进入 AP 时 beacon(752B) 分配失败会让 WiFi 库空指针
    //    崩溃（实测 LoadProhibited，日志 alloc eb len=752 type=4 fail）。
    esp_wifi_stop();
    vTaskDelay(pdMS_TO_TICKS(400));
    ESP_LOGI(TAG, "配网模式开始：WS 已释放，WiFi 已停止，内部RAM=%ld 最大块=%ld",
             (long)heap_caps_get_free_size(MALLOC_CAP_INTERNAL),
             (long)heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL));
}

void wifi_provisioning_end(void)
{
    taskENTER_CRITICAL(&s_wifi_lock);
    bool was = s_provisioning_mode;
    s_provisioning_mode = false;
    s_retry_num = 0;
    taskEXIT_CRITICAL(&s_wifi_lock);
    if (was) {
        // 恢复 STA 连接；拿到 IP 后 GOT_IP 事件 → websocket_on_network_up
        // 会自动重建被释放的 WS 客户端并重连服务端
        if (!sta_has_credentials()) {
            /* 用户取消配网且仍无凭据：保持 STA 空转，绝不能再发起空配置连接，
               否则又会占满射频导致热点关联失败 */
            ESP_LOGI(TAG, "配网模式结束：仍无 WiFi 凭据，保持 STA 停止");
            esp_wifi_stop();
            return;
        }
        ESP_LOGI(TAG, "配网模式结束，恢复 STA 连接");
        // 进入配网时执行过 esp_wifi_stop()，恢复连接前必须先启动，
        // 否则 esp_wifi_connect() 返回 ESP_ERR_WIFI_NOT_STARTED
        esp_err_t serr = esp_wifi_start();
        if (serr != ESP_OK && serr != ESP_ERR_WIFI_STATE) {
            ESP_LOGW(TAG, "恢复 STA 启动 WiFi 失败: %s", esp_err_to_name(serr));
        }
        esp_wifi_connect();
    }
}

bool wifi_is_provisioning(void)
{
    bool prov_mode;
    taskENTER_CRITICAL(&s_wifi_lock);
    prov_mode = s_provisioning_mode;
    taskEXIT_CRITICAL(&s_wifi_lock);
    return prov_mode;
}

/* 配网专用：停止并 deinit WiFi 驱动，用极小缓冲重新 init。
   ai-vox3 实测进入配网时内部 RAM 只剩约 1~4KB（AFE/AEC 常驻占用），
   仅 stop 仍保留静态 RX/管理缓冲，AP beacon 的 752B 分配会失败并让
   WiFi 库空指针崩溃。deinit 能把这些静态缓冲全部还给堆。 */
esp_err_t wifi_reinit_for_ap(void)
{
    esp_wifi_stop();
    vTaskDelay(pdMS_TO_TICKS(200));
    esp_err_t derr = esp_wifi_deinit();
    if (derr != ESP_OK && derr != ESP_ERR_WIFI_NOT_INIT) {
        ESP_LOGW(TAG, "WiFi deinit 失败: %s", esp_err_to_name(derr));
    }
    vTaskDelay(pdMS_TO_TICKS(200));
    ESP_LOGI(TAG, "WiFi deinit 后内部RAM=%ld 最大块=%ld",
             (long)heap_caps_get_free_size(MALLOC_CAP_INTERNAL),
             (long)heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL));

    wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
    cfg.static_rx_buf_num = 2;
    cfg.dynamic_rx_buf_num = 4;
    cfg.dynamic_tx_buf_num = 4;
    cfg.cache_tx_buf_num = 2;
    cfg.static_tx_buf_num = 0;
    cfg.tx_buf_type = 1;
    cfg.rx_mgmt_buf_type = 0;
    cfg.mgmt_sbuf_num = 6;
    cfg.beacon_max_len = 256;
    cfg.ampdu_rx_enable = 0;
    cfg.ampdu_tx_enable = 0;
    cfg.rx_ba_win = 0;
    cfg.csi_enable = 0;
    esp_err_t err = esp_wifi_init(&cfg);
    if (err == ESP_OK) {
        esp_wifi_set_storage(WIFI_STORAGE_RAM);
    }
    ESP_LOGI(TAG, "极小 WiFi 配置 init=%s，内部RAM=%ld 最大块=%ld",
             esp_err_to_name(err),
             (long)heap_caps_get_free_size(MALLOC_CAP_INTERNAL),
             (long)heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL));
    return err;
}

/* 退出配网：恢复正常的 WiFi 缓冲配置并切回 STA */
esp_err_t wifi_reinit_normal(void)
{
    esp_wifi_stop();
    vTaskDelay(pdMS_TO_TICKS(150));
    esp_wifi_deinit();
    vTaskDelay(pdMS_TO_TICKS(150));

    wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
    cfg.static_rx_buf_num = ESP_AI_WIFI_STATIC_RX;
    cfg.dynamic_rx_buf_num = ESP_AI_WIFI_DYN;
    cfg.dynamic_tx_buf_num = ESP_AI_WIFI_DYN;
    cfg.cache_tx_buf_num = ESP_AI_WIFI_CACHE;
    cfg.tx_buf_type = 1;
    cfg.rx_mgmt_buf_type = 0;
    cfg.mgmt_sbuf_num = ESP_AI_WIFI_MGMT;
    cfg.static_tx_buf_num = 0;
    cfg.beacon_max_len = 256;
    esp_err_t err = esp_wifi_init(&cfg);
    if (err == ESP_OK) {
        esp_wifi_set_storage(WIFI_STORAGE_RAM);
        esp_wifi_set_mode(WIFI_MODE_STA);
        esp_wifi_start();
    }
    ESP_LOGI(TAG, "恢复正常 WiFi 配置 init=%s", esp_err_to_name(err));
    return err;
}

/* ============ 断线自愈接口 ============ */
/* 查询 WiFi 是否真实连接（直接查 AP 连接记录，不依赖事件位——事件位在静默掉线时会陈旧） */
bool wifi_is_connected(void)
{
    wifi_ap_record_t ap_info;
    if (esp_wifi_sta_get_ap_info(&ap_info) == ESP_OK) {
        return true;
    }
    return false;
}

/* ============ 省电控制接口 ============ */
/* 待机省电：WiFi modem sleep（间隔唤醒收包，keepalive 30s 完全够用）；
 * 对话活跃：WIFI_PS_NONE 保证收发低延迟。
 * 注意：语音唤醒（纯 WakeNet）不依赖 WiFi，modem sleep 不影响唤醒触发；
 * 发送数据会立即唤醒 WiFi，唤醒→发 start 延迟 <50ms。
 * 由 power_manager_set_active() 在会话开始/结束时调用。 */
void wifi_set_power_save(bool enable)
{
    // WebSocket 断联期间禁止进入 modem sleep：蓝牙 ACL 链路挂着时（哪怕 A2DP
    // 流已挂起），MIN_MODEM 的唤醒间隔会让 TLS 握手反复超时（实测 errno=119
    // 死循环），设备永远重连不回来。等 WS 恢复后由下次 set_active 正常切换。
    if (enable && !websocket_is_connected()) {
        ESP_LOGI(TAG, "WiFi 省电模式: 跳过（WS 断联中，保持 NONE 便于重连）");
        return;
    }
    // 蓝牙 ACL 挂着时禁止 modem sleep：MIN_MODEM 的窄唤醒窗口 + 经典蓝牙
    // 抢射频 = WiFi 必瘫（实测 A2DP 连上 1.2 秒后 m f null 刷屏）。WiFi 常醒
    // （NONE）+ 共存偏好 PREFER_WIFI 才可能让共存调度器给 WiFi 排出时间片
    if (enable && bt_speaker_is_connected()) {
        ESP_LOGI(TAG, "WiFi 省电模式: 跳过（蓝牙音箱链路挂着，保持 NONE 防挤瘫）");
        return;
    }
    wifi_ps_type_t ps = enable ? WIFI_PS_MIN_MODEM : WIFI_PS_NONE;
    esp_err_t err = esp_wifi_set_ps(ps);
    if (err == ESP_OK) {
        ESP_LOGI(TAG, "WiFi 省电模式: %s", enable ? "MIN_MODEM（待机）" : "NONE（对话）");
    } else {
        ESP_LOGW(TAG, "设置 WiFi 省电模式失败: %s", esp_err_to_name(err));
    }
}

/* ============ 网络信息查询（AI get_ip 工具） ============ */
/* 当前 IPv4 地址；未连接时返回 false */
bool wifi_get_ip_str(char *buf, size_t buf_len)
{
    if (!buf || buf_len < 16) return false;
    if (!s_sta_netif) return false;
    esp_netif_ip_info_t ip_info;
    if (esp_netif_get_ip_info(s_sta_netif, &ip_info) != ESP_OK || ip_info.ip.addr == 0) {
        return false;
    }
    snprintf(buf, buf_len, IPSTR, IP2STR(&ip_info.ip));
    return true;
}

/* 信号强度 dBm；未连接返回 -127 */
int wifi_get_rssi(void)
{
    // 图标/界面定时轮询：直接从驱动取当前值刷新缓存，信号会随环境变化，
    // 也覆盖重连后未走 wifi_after_connected 的场景。
    // 取不到 AP 记录（链路已断/驱动失联）必须返回 -127 而不是上一次的缓存值：
    // 缓存值会让断流诊断误判成"信号一直很好"，实测排障时就踩过。
    wifi_ap_record_t ap_info;
    if (esp_wifi_sta_get_ap_info(&ap_info) == ESP_OK) {
        s_wifi_rssi = ap_info.rssi;
    } else {
        s_wifi_rssi = -127;
    }
    return s_wifi_rssi;
}

/* 当前连接的路由器名称（SSID）；未连接返回 false */
bool wifi_get_ssid(char *buf, size_t buf_len)
{
    if (!buf || buf_len < 2) return false;
    wifi_ap_record_t ap_info;
    if (esp_wifi_sta_get_ap_info(&ap_info) != ESP_OK) return false;
    size_t n = 0;
    while (n < sizeof(ap_info.ssid) && ap_info.ssid[n] != '\0' && n < buf_len - 1) {
        buf[n] = (char)ap_info.ssid[n];
        n++;
    }
    buf[n] = '\0';
    return n > 0;
}

/* 强制重建 WiFi 连接：清陈旧状态位 -> 断开 -> 重连（供 websocket 断线自愈调用） */
void wifi_force_reconnect(void)
{
    // 配网模式下严禁触碰 STA 连接状态：esp_wifi_connect() 会把 STA 置为 connecting
    // 中间态，导致配网页 /get_ssids 的 esp_wifi_scan_start 报 ESP_ERR_WIFI_STATE（页面转圈）
    bool prov_mode;
    taskENTER_CRITICAL(&s_wifi_lock);
    prov_mode = s_provisioning_mode;
    taskEXIT_CRITICAL(&s_wifi_lock);
    if (prov_mode) {
        ESP_LOGI(TAG, "配网模式中，跳过 force reconnect");
        return;
    }
    // 无凭据时 WS 重连不能反过来驱动 STA 连接，否则空配置连接重试会占满射频
    if (!sta_has_credentials()) {
        ESP_LOGI(TAG, "无 WiFi 凭据，跳过 force reconnect");
        return;
    }
    ESP_LOGW(TAG, "WiFi force reconnect (self-heal)");
    xEventGroupClearBits(s_wifi_event_group, WIFI_CONNECTED_BIT);
    esp_wifi_disconnect();
    vTaskDelay(pdMS_TO_TICKS(500));
    esp_wifi_connect();
}

/* 切换到指定 WiFi（设置页调用）：写入 STA 配置并重连。
   成功后调用方应调用 provisioning_save_credentials() 让下次开机能直接连上。 */
esp_err_t wifi_switch_to(const char *ssid, const char *password)
{
    if (!ssid || !ssid[0]) return ESP_ERR_INVALID_ARG;

    wifi_config_t cfg = {0};
    strlcpy((char *)cfg.sta.ssid, ssid, sizeof(cfg.sta.ssid));
    strlcpy((char *)cfg.sta.password, password ? password : "", sizeof(cfg.sta.password));
    // 允许开放网络 / WPA / WPA2 混合，避免认证模式不匹配导致连不上
    cfg.sta.threshold.authmode = WIFI_AUTH_OPEN;
    cfg.sta.scan_method = WIFI_ALL_CHANNEL_SCAN;

    ESP_LOGW(TAG, "切换到 WiFi: %s", ssid);
    xEventGroupClearBits(s_wifi_event_group, WIFI_CONNECTED_BIT | WIFI_FAIL_BIT);
    esp_wifi_disconnect();

    esp_err_t err = esp_wifi_set_config(WIFI_IF_STA, &cfg);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "写入 WiFi 配置失败: %s", esp_err_to_name(err));
        return err;
    }
    taskENTER_CRITICAL(&s_wifi_lock);
    s_retry_num = 0;
    taskEXIT_CRITICAL(&s_wifi_lock);
    return esp_wifi_connect();
}


