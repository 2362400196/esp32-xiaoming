/*
 * provisioning.c - BLE配网 (NimBLE版)
 * 与 esp-ai-client 的 open_ble_server.cpp 功能一致:
 *   - UUID: Service=0xBAAD, Char=0xF00D
 *   - 分块接收JSON数据，"--END--"标记结束
 *   - 保存到NVS后重启
 */
#include "provisioning.h"
#include "provisioning_page.h"
#include "captive_portal.h"
#include "config.h"
#include "device_id.h"
#include "nvs_flash.h"
#include "esp_log.h"
#include "esp_wifi.h"
#include "esp_netif.h"
#include "esp_mac.h"
#include "esp_random.h"
#include "cJSON.h"
#include "esp_http_server.h"
#include "esp_event.h"
#include "esp_timer.h"
#include "esp_heap_caps.h"
#include "string.h"
#include "stdlib.h"

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/event_groups.h"

#if CONFIG_PROV_TYPE_BLE
#include "nimble/nimble_port.h"
#include "nimble/nimble_port_freertos.h"
#include "host/ble_hs.h"
#include "host/util/util.h"
#include "services/gap/ble_svc_gap.h"
#endif

static const char *TAG = "provisioning";

#define NVS_NAMESPACE "esp-ai-kv"
#define BLE_SERVICE_UUID 0xBAAD
#define BLE_CHAR_UUID    0xF00D
#define EOT_MARKER "--END--"

#if CONFIG_PROV_TYPE_BLE
static bool s_ble_prov_running = false;
static bool s_is_connected = false;
static uint16_t s_conn_handle;
static uint16_t s_char_val_handle;
#endif
static provisioning_on_bind_cb_t s_on_bind_cb = NULL;
#if CONFIG_PROV_TYPE_BLE
static uint8_t s_own_addr_type = BLE_OWN_ADDR_RANDOM;  // 广播地址类型（sync 回调中确定）

// BLE接收缓冲区
#define BLE_BUF_SIZE 2048
static char s_ble_buffer[BLE_BUF_SIZE];
static size_t s_ble_buffer_len = 0;

// BLE错误消息（下次连接时发送）
static char s_ble_err_msg[256] = "";
static bool s_ble_err_pending = false;

static void bleprph_on_sync(void);
static const char *ble_addr_str(const uint8_t *addr);
static void process_ble_complete(void);
#endif
static void save_key_to_nvs(const char *key, const char *value);

// ==================== 工具函数 ====================
static const char *ble_addr_str(const uint8_t *addr)
{
    static char buf[18];
    snprintf(buf, sizeof(buf), "%02X:%02X:%02X:%02X:%02X:%02X",
             addr[0], addr[1], addr[2], addr[3], addr[4], addr[5]);
    return buf;
}

static void clear_local_all_data(void)
{
    nvs_handle_t h;
    if (nvs_open(NVS_NAMESPACE, NVS_READWRITE, &h) == ESP_OK) {
        nvs_erase_all(h);
        nvs_commit(h);
        nvs_close(h);
    }
}

// URL解码（与esp-ai-client的url_decode一致）
static void url_decode(const char *src, int src_len, char *dst, int dst_len)
{
    int si = 0, di = 0;
    while (si < src_len && di < dst_len - 1) {
        if (src[si] == '%' && si + 2 < src_len) {
            char hex[3] = {src[si+1], src[si+2], 0};
            dst[di++] = (char)strtol(hex, NULL, 16);
            si += 3;
        } else if (src[si] == '+') {
            dst[di++] = ' ';
            si++;
        } else {
            dst[di++] = src[si++];
        }
    }
    dst[di] = 0;
}

#if CONFIG_PROV_TYPE_BLE
// ==================== BLE Characteristic 访问回调 ====================
static int gatt_svr_chr_access(uint16_t conn_handle, uint16_t attr_handle,
                                struct ble_gatt_access_ctxt *ctxt, void *arg)
{
    switch (ctxt->op) {
    case BLE_GATT_ACCESS_OP_READ_CHR:
        // 返回当前数据（读操作，返回空）
        os_mbuf_append(ctxt->om, "", 0);
        return 0;

    case BLE_GATT_ACCESS_OP_WRITE_CHR: {
        // 获取写入数据
        size_t wl = OS_MBUF_PKTLEN(ctxt->om);
        if (wl > 0) {
            char *wd = malloc(wl + 1);
            if (!wd) return BLE_ATT_ERR_INSUFFICIENT_RES;
            int rc = ble_hs_mbuf_to_flat(ctxt->om, wd, wl, NULL);
            if (rc != 0) { free(wd); return BLE_ATT_ERR_UNLIKELY; }
            wd[wl] = 0;

            // 检查是否是结束标记（精确匹配，与 Bluedroid 版本一致）
            // strncmp(wd, EOT_MARKER, wl) 有两个缺陷：
            //   1) wl < strlen(EOT_MARKER) 时前缀匹配会误触发（如 "--" 被当作 EOT）
            //   2) wl > strlen(EOT_MARKER) 时尾部换行会导致漏匹配
            if (wl == strlen(EOT_MARKER) && memcmp(wd, EOT_MARKER, wl) == 0) {
                ESP_LOGI(TAG, "BLE received EOT marker");
                free(wd);
                process_ble_complete();
                return 0;
            }

            // 追加数据到缓冲区
            size_t sp = sizeof(s_ble_buffer) - s_ble_buffer_len - 1;
            if (wl > sp) {
                ESP_LOGW(TAG, "BLE buf overflow, dropped %d bytes", wl - (int)sp);
                wl = sp;  // 只写能写下的部分，不丢弃已有数据
            }
            if (wl > 0) {
                memcpy(s_ble_buffer + s_ble_buffer_len, wd, wl);
                s_ble_buffer_len += wl;
                s_ble_buffer[s_ble_buffer_len] = 0;
            }
            ESP_LOGD(TAG, "BLE chunk: %d bytes, total: %d", wl, s_ble_buffer_len);
            free(wd);
        }
        return 0;
    }
    default:
        return BLE_ATT_ERR_UNLIKELY;
    }
}

// ==================== GATT Service 定义 ====================
static const struct ble_gatt_svc_def gatt_svr_svcs[] = {
    {
        .type = BLE_GATT_SVC_TYPE_PRIMARY,
        .uuid = BLE_UUID16_DECLARE(BLE_SERVICE_UUID),
        .characteristics = (struct ble_gatt_chr_def[]) { {
            .uuid = BLE_UUID16_DECLARE(BLE_CHAR_UUID),
            .flags = BLE_GATT_CHR_F_READ | BLE_GATT_CHR_F_WRITE | BLE_GATT_CHR_F_NOTIFY,
            .access_cb = gatt_svr_chr_access,
        }, {
            0, /* No more characteristics */
        } },
    },
    {
        0, /* No more services */
    },
};

// ==================== GAP 事件回调 ====================
static int gap_event_cb(struct ble_gap_event *event, void *arg)
{
    switch (event->type) {
    case BLE_GAP_EVENT_CONNECT:
        if (event->connect.status == 0) {
            s_conn_handle = event->connect.conn_handle;
            s_is_connected = true;
            s_ble_buffer_len = 0;
            struct ble_gap_conn_desc desc;
            if (ble_gap_conn_find(s_conn_handle, &desc) == 0) {
                ESP_LOGI(TAG, "BLE connected: %s",
                         ble_addr_str(desc.peer_id_addr.val));
            }
            // 停止广播
            ble_gap_adv_stop();

            // 发送初始通知
            struct ble_gap_conn_desc desc2;
            if (ble_gap_conn_find(s_conn_handle, &desc2) == 0) {
                const char *msg = s_ble_err_pending ? s_ble_err_msg : "HI ESP-AI";
                struct os_mbuf *om = ble_hs_mbuf_from_flat(msg, strlen(msg));
                if (om) {
                    ble_gatts_notify_custom(s_conn_handle, s_char_val_handle, om);
                }
                else { ESP_LOGD(TAG, "notify alloc fail"); }
                s_ble_err_pending = false;
            }
        } else {
            ESP_LOGE(TAG, "BLE connect failed: %d", event->connect.status);
        }
        return 0;

    case BLE_GAP_EVENT_DISCONNECT:
        s_is_connected = false;
        s_ble_buffer_len = 0;
        ESP_LOGI(TAG, "BLE disconnected, reason: %d", event->disconnect.reason);
        // 重新开始广播（使用与初始广播一致的地址类型）
        ble_gap_adv_start(s_own_addr_type, NULL, BLE_HS_FOREVER,
                          NULL, gap_event_cb, NULL);
        return 0;

    case BLE_GAP_EVENT_ADV_COMPLETE:
        ESP_LOGI(TAG, "BLE advertising complete");
        return 0;

    case BLE_GAP_EVENT_NOTIFY_TX:
        return 0;

    default:
        return 0;
    }
}

// ==================== 处理完整的 BLE 数据 ====================
static void process_ble_complete(void)
{
    if (s_ble_buffer_len == 0) return;

    ESP_LOGI(TAG, "Processing BLE complete data (%d bytes)", s_ble_buffer_len);
    ESP_LOGD(TAG, "Raw: %d bytes received", (int)s_ble_buffer_len);

    // URL解码（用堆分配避免 NimBLE 任务栈溢出，缓冲区与 s_ble_buffer 等大）
    char *decoded = malloc(BLE_BUF_SIZE);
    if (!decoded) { ESP_LOGE(TAG, "malloc failed"); return; }
    memset(decoded, 0, BLE_BUF_SIZE);
    url_decode(s_ble_buffer, s_ble_buffer_len, decoded, BLE_BUF_SIZE);
    // 解析并显示 key 列表（不显示敏感的 value）
    cJSON *keys_json = cJSON_Parse(decoded);
    if (keys_json) {
        int key_count = 0;
        char key_list[256] = "";
        cJSON *item_json = NULL;
        cJSON_ArrayForEach(item_json, keys_json) {
            size_t cur_len = strlen(key_list);
            int prefix = (key_count > 0) ? 2 : 0; // ", " 前缀
            if (cur_len + prefix + strlen(item_json->string) + 1 < sizeof(key_list)) {
                if (key_count > 0) strcat(key_list, ", ");
                strcat(key_list, item_json->string);
            } else {
                ESP_LOGW(TAG, "key_list 溢出，截断");
                break;
            }
            key_count++;
        }
        ESP_LOGI(TAG, "Decoded keys (%d): %s", key_count, key_list);
        cJSON_Delete(keys_json);
    } else {
        ESP_LOGD(TAG, "Decoded: %s", decoded);
    }

    // JSON解析
    cJSON *json = cJSON_Parse(decoded);
    if (!json) {
        ESP_LOGE(TAG, "JSON parse failed");
        provisioning_ble_set_err("{ \"success\": false, \"message\": \"数据格式错误\" }");
        free(decoded);
        s_ble_buffer_len = 0;
        return;
    }

    // 遍历所有键值对，写入NVS（save_key_to_nvs 会自动维护 _keys_list_）
    int key_count = 0;
    cJSON *item = NULL;
    cJSON_ArrayForEach(item, json) {
        if (cJSON_IsString(item)) {
            const char *key = item->string;
            const char *val = item->valuestring;
            // 空字段视为"不修改"：保留 NVS 原有值（只填 SSID/密码时不覆盖其它配置）
            if (val[0] == '\0') {
                ESP_LOGI(TAG, "Skip empty field: %s（保持原值）", key);
                continue;
            }
            // 敏感字段遮蔽值
            const char *sensitive_keys[] = {"wifi_pwd", "password", "api_key", "key", "secret", NULL};
            bool is_sensitive = false;
            for (int si = 0; sensitive_keys[si]; si++) {
                if (strcmp(key, sensitive_keys[si]) == 0) { is_sensitive = true; break; }
            }
            if (is_sensitive) {
                ESP_LOGI(TAG, "Save: %s = ******", key);
            } else {
                ESP_LOGI(TAG, "Save: %s = %s", key, val);
            }
            save_key_to_nvs(key, val);
            key_count++;
        }
    }
    cJSON_Delete(json);
    ESP_LOGI(TAG, "Saved %d keys to NVS", key_count);

    free(decoded);

    // 设置 BLE 临时标记（与旧客户端一致）
    save_key_to_nvs("_ble_temp_", "1");
    ESP_LOGI(TAG, "BLE prov data saved, _ble_temp_ set to 1");

    // 清空缓冲区
    s_ble_buffer_len = 0;

    ESP_LOGI(TAG, "BLE provisioning data saved, restarting...");
    vTaskDelay(pdMS_TO_TICKS(500));
    esp_restart();
}

// ==================== GATT Service 注册回调 ====================
static void gatt_svr_register_cb(struct ble_gatt_register_ctxt *ctxt, void *arg)
{
    char buf[BLE_UUID_STR_LEN];
    switch (ctxt->op) {
    case BLE_GATT_REGISTER_OP_SVC:
        ESP_LOGD(TAG, "GATT service registered: uuid=%s handle=%d",
                 ble_uuid_to_str(ctxt->svc.svc_def->uuid, buf),
                 ctxt->svc.handle);
        break;
    case BLE_GATT_REGISTER_OP_CHR:
        s_char_val_handle = ctxt->chr.def_handle;
        ESP_LOGD(TAG, "GATT characteristic registered: uuid=%s def_handle=%d val_handle=%d",
                 ble_uuid_to_str(ctxt->chr.chr_def->uuid, buf),
                 ctxt->chr.def_handle, ctxt->chr.val_handle);
        break;
    default:
        break;
    }
}

// ==================== 初始化 GATT Service ====================
static void gatt_svr_init(void)
{
    ble_svc_gap_init();
    // ble_svc_gatt_init() called by ble_svc_gap_init
    int rc = ble_gatts_count_cfg(gatt_svr_svcs);
    if (rc != 0) { ESP_LOGE(TAG, "ble_gatts_count_cfg: %d", rc); return; }
    rc = ble_gatts_add_svcs(gatt_svr_svcs);
    if (rc != 0) { ESP_LOGE(TAG, "ble_gatts_add_svcs: %d", rc); return; }
}

// ==================== NimBLE Host 任务 ====================
static void host_task(void *arg)
{
    ESP_LOGI(TAG, "NimBLE host task started");
    nimble_port_run();
    ESP_LOGI(TAG, "NimBLE host task ended");
    nimble_port_freertos_deinit();
}

// ==================== 启动 BLE 配网 ====================
static esp_err_t ble_prov_start(void)
{
    s_ble_buffer_len = 0;
    s_is_connected = false;
    s_ble_prov_running = true;

    // 初始化NimBLE
    int rc = nimble_port_init();
    if (rc != 0) { ESP_LOGE(TAG, "nimble_port_init: %d", rc); return ESP_FAIL; }

    // 设置NimBLE配置（必须在 nimble_port_init 之后、nimble_port_run 之前）
    ble_hs_cfg.sync_cb = bleprph_on_sync;
    ble_hs_cfg.gatts_register_cb = gatt_svr_register_cb;
    ble_hs_cfg.store_status_cb = ble_store_util_status_rr;
    ble_hs_cfg.sm_io_cap = BLE_SM_IO_CAP_NO_IO;
    ble_hs_cfg.sm_bonding = 1;
    ble_hs_cfg.sm_mitm = 1;
    ble_hs_cfg.sm_sc = 1;

    // 初始化GATT services
    gatt_svr_init();

    // 设置设备名（必须在 gatt_svr_init 之后，否则被 ble_svc_gap_init 覆盖）
    uint8_t mac[6];
    esp_read_mac(mac, ESP_MAC_WIFI_STA);
    char dn[32];
    snprintf(dn, sizeof(dn), "ESP-AI:%02X%02X", mac[4], mac[5]);
    rc = ble_svc_gap_device_name_set(dn);
    if (rc != 0) { ESP_LOGE(TAG, "set device name: %d", rc); }


    // 启动NimBLE主机任务（sync回调将在主机同步后触发）
    nimble_port_freertos_init(host_task);

    // 广播在 bleprph_on_sync 回调中启动

    ESP_LOGI(TAG, "BLE: %s, UUID: BAAD/F00D", dn);
    display_show_status("请使用App配置网络");
    return ESP_OK;
}

static void ble_prov_stop(void)
{
    if (!s_ble_prov_running) return;
    s_ble_prov_running = false;
    if (s_is_connected) {
        ble_gap_terminate(s_conn_handle, BLE_ERR_REM_USER_CONN_TERM);
    }
    nimble_port_stop();
    nimble_port_deinit();
    ESP_LOGI(TAG, "BLE prov stopped");
}

// ==================== NimBLE 同步回调 ====================
// 在ble_hs同步完成后，开始广播
// 需要从host_task的同步回调中调用
static void bleprph_on_sync(void)
{
    ESP_LOGI(TAG, "sync callback fired");
    // 生成并设置随机静态地址
    uint8_t rnd_addr[6];
    esp_fill_random(rnd_addr, 6);
    rnd_addr[5] |= 0xC0;  // bits 47-46 = 11 (静态随机地址标志)
    int rc = ble_hs_id_set_rnd(rnd_addr);
    if (rc != 0) {
        ESP_LOGE(TAG, "ble_hs_id_set_rnd failed: %d, falling back to public addr", rc);
        s_own_addr_type = BLE_OWN_ADDR_PUBLIC;
    } else {
        s_own_addr_type = BLE_OWN_ADDR_RANDOM;
    }

    // 开始广播（使用自动选择的地址类型）
    struct ble_gap_adv_params adv_params = {
        .conn_mode = BLE_GAP_CONN_MODE_UND,
        .disc_mode = BLE_GAP_DISC_MODE_GEN,
        .itvl_min = 0x0064,
        .itvl_max = 0x00C8,
        .channel_map = 0x07,
    };

    // 配置广播数据（与 bleprph 示例一致）
    struct ble_hs_adv_fields adv_fields;
    memset(&adv_fields, 0, sizeof(adv_fields));
    adv_fields.flags = BLE_HS_ADV_F_DISC_GEN | BLE_HS_ADV_F_BREDR_UNSUP;
    adv_fields.tx_pwr_lvl_is_present = 1;
    adv_fields.tx_pwr_lvl = BLE_HS_ADV_TX_PWR_LVL_AUTO;
    const char *name = ble_svc_gap_device_name();
    adv_fields.name = (uint8_t *)name;
    adv_fields.name_len = strlen(name);
    adv_fields.name_is_complete = 1;
    adv_fields.uuids16 = (ble_uuid16_t[]) {
        BLE_UUID16_INIT(BLE_SERVICE_UUID)
    };
    adv_fields.num_uuids16 = 1;
    adv_fields.uuids16_is_complete = 1;
    int adv_rc = ble_gap_adv_set_fields(&adv_fields);
    if (adv_rc != 0) {
        ESP_LOGW(TAG, "adv set fields: %d", adv_rc);
    }

    int adv_rc2 = ble_gap_adv_start(s_own_addr_type, NULL, BLE_HS_FOREVER,
                           &adv_params, gap_event_cb, NULL);
    if (adv_rc2 != 0) {
        ESP_LOGE(TAG, "advertising start: %d (own_addr_type=%d)", adv_rc2, s_own_addr_type);
        // 如果随机地址广播失败，回退到公共地址重试一次
        if (s_own_addr_type == BLE_OWN_ADDR_RANDOM) {
            ESP_LOGW(TAG, "retrying with public address...");
            s_own_addr_type = BLE_OWN_ADDR_PUBLIC;
            adv_rc2 = ble_gap_adv_start(s_own_addr_type, NULL, BLE_HS_FOREVER,
                               &adv_params, gap_event_cb, NULL);
            if (adv_rc2 != 0) {
                ESP_LOGE(TAG, "advertising start (public) also failed: %d", adv_rc2);
            } else {
                ESP_LOGI(TAG, "BLE advertising started successfully (public addr)");
            }
        }
    } else {
        ESP_LOGI(TAG, "BLE advertising started successfully");
    }
}

#endif

// ==================== 保存到NVS（维护 _keys_list_，与 Arduino 版 set_local_data 一致） ====================
static void save_key_to_nvs(const char *key, const char *value)
{
    nvs_handle_t h;
    if (nvs_open(NVS_NAMESPACE, NVS_READWRITE, &h) != ESP_OK) return;

    // 更新 keys 列表（与旧客户端的 _keys_list_ 一致）
    char keys_list[1024] = {0};
    size_t len = sizeof(keys_list);
    bool has_list = (nvs_get_str(h, "_keys_list_", keys_list, &len) == ESP_OK);

    if (!has_list || len == 0) {
        keys_list[0] = 0;
    }

    // 检查 key 是否已存在
    bool key_exists = false;
    char *p = keys_list;
    while (p && *p) {
        char *comma = strchr(p, ',');
        if (comma) *comma = 0;
        if (strcmp(p, key) == 0) { key_exists = true; if (comma) *comma = ','; break; }
        if (comma) { *comma = ','; p = comma + 1; }
        else break;
    }

    // key 不存在则追加到列表
    if (!key_exists) {
        size_t cur = strlen(keys_list);
        if (cur > 0) { keys_list[cur] = ','; cur++; }
        snprintf(keys_list + cur, sizeof(keys_list) - cur, "%s", key);
        esp_err_t el = nvs_set_str(h, "_keys_list_", keys_list);
        if (el != ESP_OK) {
            ESP_LOGE(TAG, "nvs_set_str _keys_list_ failed: %d", el);
        }
    }

    esp_err_t ek = nvs_set_str(h, key, value);
    if (ek != ESP_OK) {
        ESP_LOGE(TAG, "nvs_set_str %s failed: %d", key, ek);
        nvs_close(h);
        return;
    }
    nvs_commit(h);
    nvs_close(h);
}

// ==================== 公开接口 ====================
void provisioning_set_on_bind_cb(provisioning_on_bind_cb_t cb)
{
    s_on_bind_cb = cb;
}

void provisioning_ble_set_err(const char *err_msg)
{
#if CONFIG_PROV_TYPE_BLE
    strncpy(s_ble_err_msg, err_msg, sizeof(s_ble_err_msg) - 1);
    s_ble_err_pending = true;
#else
    (void)err_msg;
#endif
}

bool provisioning_is_provisioned(void)
{
    nvs_handle_t h;
    if (nvs_open(NVS_NAMESPACE, NVS_READONLY, &h) != ESP_OK) return false;
    char ssid[64] = {0}; size_t l = sizeof(ssid);
    esp_err_t e = nvs_get_str(h, "wifi_name", ssid, &l);
    nvs_close(h);
    return (e == ESP_OK && strlen(ssid) > 0);
}

esp_err_t provisioning_get_credentials(char *ssid, size_t ssid_len,
                                        char *pw, size_t pw_len)
{
    nvs_handle_t h;
    esp_err_t e = nvs_open(NVS_NAMESPACE, NVS_READONLY, &h);
    if (e) return e;
    size_t l = ssid_len; e = nvs_get_str(h, "wifi_name", ssid, &l);
    if (e) { nvs_close(h); return e; }
    l = pw_len; e = nvs_get_str(h, "wifi_pwd", pw, &l);
    nvs_close(h);
    return e;
}

esp_err_t provisioning_save_credentials(const char *ssid, const char *password)
{
    save_key_to_nvs("wifi_name", ssid);
    save_key_to_nvs("wifi_pwd", password);
    return ESP_OK;
}

void provisioning_ble_connect_wifi(void)
{
    char wifi_name[64] = {0};
    char wifi_pwd[64] = {0};
    {
        nvs_handle_t h;
        if (nvs_open(NVS_NAMESPACE, NVS_READONLY, &h) == ESP_OK) {
            size_t l = sizeof(wifi_name);
            nvs_get_str(h, "wifi_name", wifi_name, &l);
            l = sizeof(wifi_pwd);
            nvs_get_str(h, "wifi_pwd", wifi_pwd, &l);
            nvs_close(h);
        }
    }

    if (strlen(wifi_name) == 0) {
        ESP_LOGE(TAG, "No wifi credentials found in NVS after BLE prov");
        {
            nvs_handle_t h;
            if (nvs_open(NVS_NAMESPACE, NVS_READWRITE, &h) == ESP_OK) {
                nvs_set_str(h, "_ble_temp_", "0");
                nvs_commit(h);
                nvs_close(h);
            }
        }
        vTaskDelay(pdMS_TO_TICKS(500));
        esp_restart();
        return;
    }

    ESP_LOGI(TAG, "BLE connecting to WiFi: %s", wifi_name);

    // 设置 WiFi STA 模式并连接（WiFi 已在 wifi_init() 中初始化但未启动）
    esp_wifi_set_mode(WIFI_MODE_STA);

    wifi_config_t sta_config = {
        .sta = { .threshold = { .authmode = WIFI_AUTH_WPA2_PSK } },
    };
    strlcpy((char *)sta_config.sta.ssid, wifi_name, sizeof(sta_config.sta.ssid));
    strlcpy((char *)sta_config.sta.password, wifi_pwd, sizeof(sta_config.sta.password));
    esp_wifi_set_config(WIFI_IF_STA, &sta_config);
    esp_wifi_start();
    esp_wifi_connect();

    // 增加连接超时到 20 秒（40 次 * 500ms），适应不同路由器
    bool connected = false;
    for (int i = 0; i < 40; i++) {
        vTaskDelay(pdMS_TO_TICKS(500));
        wifi_ap_record_t ap_info;
        if (esp_wifi_sta_get_ap_info(&ap_info) == ESP_OK) {
            connected = true;
            break;
        }
        if (i % 8 == 7) {
            ESP_LOGI(TAG, "BLE WiFi connecting... (%d/%d)", i + 1, 40);
        }
    }

    if (!connected) {
        ESP_LOGE(TAG, "BLE WiFi connect failed after BLE prov (timeout 20s)");
        // 连接失败时不清除配网数据，保留凭据以便下次重试
        // 只清除 _ble_temp_ 标记，让设备进入正常配网流程
        {
            nvs_handle_t h;
            if (nvs_open(NVS_NAMESPACE, NVS_READWRITE, &h) == ESP_OK) {
                nvs_set_str(h, "_ble_temp_", "0");
                nvs_commit(h);
                nvs_close(h);
            }
        }
        esp_wifi_stop();
        vTaskDelay(pdMS_TO_TICKS(1000));
        esp_restart();
        return;
    }

    ESP_LOGI(TAG, "BLE WiFi connected successfully after BLE prov");

    bool bind_ok = true;
    if (s_on_bind_cb != NULL) {
        // 用堆分配构建绑定 JSON（局部数组 ~8KB 会导致 main 任务栈溢出）
        char *all_json = malloc(2048);
        char *keys_list = malloc(1024);
        char *temp_json = malloc(2048);
        char *val = malloc(256);
        char *escaped = malloc(512);
        char *entry = malloc(2048);
        if (!all_json || !keys_list || !temp_json || !val || !escaped || !entry) {
            ESP_LOGE(TAG, "bind JSON malloc failed, skipping bind");
            if (all_json) free(all_json);
            if (keys_list) free(keys_list);
            if (temp_json) free(temp_json);
            if (val) free(val);
            if (escaped) free(escaped);
            if (entry) free(entry);
        } else {
            all_json[0] = 0;
            nvs_handle_t h;
            if (nvs_open(NVS_NAMESPACE, NVS_READONLY, &h) == ESP_OK) {
                keys_list[0] = 0;
                size_t len = 1024;
                if (nvs_get_str(h, "_keys_list_", keys_list, &len) == ESP_OK) {
                    strcpy(temp_json, "{");
                    char *p = keys_list;
                    bool first = true;
                    while (p && *p) {
                        char *comma = strchr(p, ',');
                        if (comma) *comma = 0;
                        if (strcmp(p, "_keys_list_") != 0 && strcmp(p, "_ble_temp_") != 0) {
                            val[0] = 0;
                            size_t vlen = 256;
                            if (nvs_get_str(h, p, val, &vlen) == ESP_OK) {
                                escaped[0] = 0;
                                int si = 0;
                                for (int vi = 0; val[vi] && si < 510; vi++) {
                                    if (val[vi] == '"' || val[vi] == '\\') escaped[si++] = '\\';
                                    escaped[si++] = val[vi];
                                }
                                escaped[si] = 0;
                                snprintf(entry, 2048, "\"%s\":\"%s\"", p, escaped);
                                size_t cur = strlen(temp_json);
                                size_t entry_len = strlen(entry);
                                size_t need = entry_len + (first ? 0 : 1) + 2; // 逗号 + "}" + 裕量
                                if (cur + need < 2048) {
                                    if (!first) strcat(temp_json, ",");
                                    first = false;
                                    strcat(temp_json, entry);
                                } else {
                                    ESP_LOGW(TAG, "temp_json 溢出，停止拼接");
                                    break;
                                }
                            }
                        }
                        if (comma) { *comma = ','; p = comma + 1; }
                        else break;
                    }
                    uint8_t mac[6] = {0};
                    esp_read_mac(mac, ESP_MAC_WIFI_STA);
                    char mac_str[18];
                    snprintf(mac_str, sizeof(mac_str), "%02X:%02X:%02X:%02X:%02X:%02X",
                             mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
                    char dev_entry[128];
                    snprintf(dev_entry, sizeof(dev_entry), "\"device_id\":\"%s\"", mac_str);
                    {
                        size_t cur = strlen(temp_json);
                        size_t need = strlen(dev_entry) + (first ? 0 : 1) + 2; // 逗号 + "}" + 裕量
                        if (cur + need < 2048) {
                            if (!first) strcat(temp_json, ",");
                            strcat(temp_json, dev_entry);
                        } else {
                            ESP_LOGW(TAG, "temp_json 溢出，跳过 dev_entry");
                        }
                        strcat(temp_json, "}");
                    }
                    if (strlen(temp_json) + 1 < 2048) {
                        strcpy(all_json, temp_json);
                    } else {
                        ESP_LOGW(TAG, "all_json 溢出，截断");
                        all_json[0] = 0;
                    }
                }
                nvs_close(h);
            }
            char *bind_result = s_on_bind_cb(all_json);
            if (bind_result) {
                cJSON *res_json = cJSON_Parse(bind_result);
                if (res_json) {
                    cJSON *success_item = cJSON_GetObjectItem(res_json, "success");
                    if (cJSON_IsBool(success_item)) {
                        bind_ok = cJSON_IsTrue(success_item);
                    }
                    cJSON_Delete(res_json);
                }
                free(bind_result);
            }
            free(all_json);
            free(keys_list);
            free(temp_json);
            free(val);
            free(escaped);
            free(entry);
        }
    }

    if (bind_ok) {
        {
            nvs_handle_t h;
            if (nvs_open(NVS_NAMESPACE, NVS_READWRITE, &h) == ESP_OK) {
                nvs_set_str(h, "_ble_temp_", "0");
                nvs_commit(h);
                nvs_close(h);
            }
        }
        ESP_LOGI(TAG, "Device bind success, restarting...");
        vTaskDelay(pdMS_TO_TICKS(1000));
        esp_restart();
    } else {
        ESP_LOGW(TAG, "Device bind failed, clearing data and restarting...");
        clear_local_all_data();
        vTaskDelay(pdMS_TO_TICKS(1000));
        esp_restart();
    }
}

// ==================== AP 配网 ====================
// 设备开启 SoftAP 热点，手机连接后浏览器访问 http://192.168.4.1 打开配网页。
// 页面通过 JSON 接口交互（与 App BLE 配网保存的 NVS 键完全一致）：
//   GET  /get_ssids  → {"success":true,"data":[{"ssid","channel"}...]}
//   GET  /get_config → {"success":true,"data":{wifi_name,wifi_pwd,device_id,ext4..ext8}}
//   POST /set_config → 保存全部字段到 NVS + 置 _ble_temp_=1 → 重启
//                       复用 BLE 配网重启后的 STA 连接/绑定路径(provisioning_ble_connect_wifi)
static char s_ap_ssid[64], s_ap_password[64];
static httpd_handle_t s_ap_server = NULL;
static bool s_ap_prov_running = false;

// ==================== 后台扫描（参考 xiaozhi-esp32 / esp-wifi-connect）====================
// SSID 列表改为"开热点前一次性扫描 + 缓存"，AP 启动后不再扫描。
// 原因：APSTA/STA 下的全信道扫描会让射频离开 AP 信道 1~2 秒，手机若正在
// 关联或四次握手就会直接失败 —— 实测就是"手机能搜到 xiaoming 却连不上"。
#define AP_SCAN_MAX 30
static wifi_ap_record_t s_scan_cache[AP_SCAN_MAX];
static uint16_t s_scan_count = 0;
static SemaphoreHandle_t s_scan_mutex = NULL;
/* 当前接入热点的客户端数量（仅日志用途） */
static volatile int s_ap_sta_count = 0;
/* AP 事件只注册一次：每轮配网重复注册会累积 handler */
static esp_event_handler_instance_t s_ap_evt_instance = NULL;

/* 在切到 AP 模式之前做一次阻塞扫描，供配网页展示 SSID 列表。
   此时还没开热点，扫描不会影响手机关联。 */
static void ap_pre_scan_once(void)
{
    wifi_mode_t mode = WIFI_MODE_NULL;
    if (esp_wifi_get_mode(&mode) != ESP_OK) return;
    if (mode != WIFI_MODE_STA && mode != WIFI_MODE_APSTA) {
        if (esp_wifi_set_mode(WIFI_MODE_STA) != ESP_OK) {
            ESP_LOGW(TAG, "AP prov: 预扫描切换 STA 模式失败");
            return;
        }
    }
    esp_err_t err = esp_wifi_start();
    if (err != ESP_OK && err != ESP_ERR_WIFI_STATE) {
        ESP_LOGW(TAG, "AP prov: 预扫描启动 WiFi 失败 %s", esp_err_to_name(err));
        return;
    }
    wifi_scan_config_t sc = { .show_hidden = false };
    err = esp_wifi_scan_start(&sc, true);   // 阻塞，约 1~3 秒
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "AP prov: 预扫描失败 %s（配网页仍可手动输入 SSID）", esp_err_to_name(err));
        return;
    }
    uint16_t num = 0;
    esp_wifi_scan_get_ap_num(&num);
    if (num > AP_SCAN_MAX) num = AP_SCAN_MAX;
    if (!s_scan_mutex) s_scan_mutex = xSemaphoreCreateMutex();
    if (s_scan_mutex && xSemaphoreTake(s_scan_mutex, pdMS_TO_TICKS(500)) == pdTRUE) {
        s_scan_count = 0;
        if (num > 0 && esp_wifi_scan_get_ap_records(&num, s_scan_cache) == ESP_OK) {
            s_scan_count = num;
        }
        xSemaphoreGive(s_scan_mutex);
    }
    ESP_LOGI(TAG, "AP prov: 预扫描完成，缓存 %d 个AP", s_scan_count);
    // 扫描用的 STA 缓冲必须先释放。ai-vox3 内部 RAM 只剩 1~4KB，仅 stop
    // 不够（静态 RX/管理缓冲仍在），必须 deinit 后以极小缓冲重建，
    // 否则 AP beacon 的 752B 分配失败会让 WiFi 库空指针崩溃。
    wifi_reinit_for_ap();
    ESP_LOGI(TAG, "AP prov: 预扫描后已切换极小 WiFi 配置，内部RAM=%ld 最大块=%ld",
             (long)heap_caps_get_free_size(MALLOC_CAP_INTERNAL),
             (long)heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL));
}

// 关联诊断：手机点热点却连不上时，reason 码能直接定位 802.11 层原因
static void ap_wifi_event_handler(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    (void)arg;
    if (base != WIFI_EVENT) return;

    if (id == WIFI_EVENT_AP_STACONNECTED) {
        wifi_event_ap_staconnected_t *e = (wifi_event_ap_staconnected_t *)data;
        s_ap_sta_count++;
        ESP_LOGI(TAG, "AP prov: 手机已接入 " MACSTR " aid=%d（当前 %d 个客户端）",
                 MAC2STR(e->mac), e->aid, s_ap_sta_count);
        return;
    }
    if (id == WIFI_EVENT_AP_STADISCONNECTED) {
        wifi_event_ap_stadisconnected_t *e = (wifi_event_ap_stadisconnected_t *)data;
        if (s_ap_sta_count > 0) s_ap_sta_count--;
        ESP_LOGW(TAG, "AP prov: 手机断开 " MACSTR " aid=%d reason=%d（当前 %d 个客户端）",
                 MAC2STR(e->mac), e->aid, e->reason, s_ap_sta_count);
        return;
    }
}

static void ap_resp_json(httpd_req_t *req, const char *json)
{
    httpd_resp_set_type(req, "application/json");
    httpd_resp_set_hdr(req, "Connection", "close");
    httpd_resp_send(req, json, strlen(json));
}

// 系统联网探测 URL 统一 302 到配网页 → 触发 Captive Portal 识别：
// 手机弹出配网入口并在系统层面提示"保持连接"，流量不再走蜂窝
static esp_err_t captive_redirect_h(httpd_req_t *req)
{
    httpd_resp_set_status(req, "302 Found");
    httpd_resp_set_hdr(req, "Location", "http://192.168.4.1/");
    httpd_resp_send(req, NULL, 0);
    return ESP_OK;
}

// favicon 返回 204，消除 404 日志噪音
static esp_err_t favicon_h(httpd_req_t *req)
{
    httpd_resp_set_status(req, "204 No Content");
    httpd_resp_send(req, NULL, 0);
    return ESP_OK;
}

static esp_err_t ap_http_h(httpd_req_t *req)
{
    // 配网页面
    if (strcmp(req->uri, "/") == 0 && req->method == HTTP_GET) {
        httpd_resp_set_type(req, "text/html");
        httpd_resp_send(req, provisioning_html, strlen(provisioning_html));
        return ESP_OK;
    }

    // WiFi 扫描结果：只返回后台扫描缓存（参考 xiaozhi-esp32，接口永不阻塞）
    if (strcmp(req->uri, "/get_ssids") == 0 && req->method == HTTP_GET) {
        ESP_LOGI(TAG, "AP prov: /get_ssids 收到请求");
        cJSON *arr = cJSON_CreateArray();
        if (!arr) {
            ap_resp_json(req, "{\"success\":false,\"message\":\"内存不足\"}");
            return ESP_OK;
        }
        if (s_scan_mutex && xSemaphoreTake(s_scan_mutex, pdMS_TO_TICKS(500)) == pdTRUE) {
            for (int i = 0; i < s_scan_count; i++) {
                const char *ssid = (const char *)s_scan_cache[i].ssid;
                if (ssid[0] == '\0') continue;  // 跳过隐藏 SSID
                // 同名 AP 去重（保留第一个 = 信号最强的）
                bool dup = false;
                cJSON *it = NULL;
                cJSON_ArrayForEach(it, arr) {
                    cJSON *s = cJSON_GetObjectItem(it, "ssid");
                    if (s && cJSON_IsString(s) && strcmp(s->valuestring, ssid) == 0) { dup = true; break; }
                }
                if (dup) continue;
                cJSON *obj = cJSON_CreateObject();
                cJSON_AddStringToObject(obj, "ssid", ssid);
                cJSON_AddNumberToObject(obj, "channel", s_scan_cache[i].primary);
                cJSON_AddItemToArray(arr, obj);
            }
            xSemaphoreGive(s_scan_mutex);
        }

        // 与页面约定格式：{"success":true,"data":[...]}
        cJSON *resp = cJSON_CreateObject();
        if (!resp) {
            cJSON_Delete(arr);
            ap_resp_json(req, "{\"success\":false,\"message\":\"内存不足\"}");
            return ESP_OK;
        }
        cJSON_AddBoolToObject(resp, "success", true);
        cJSON_AddItemToObject(resp, "data", arr);
        char *json = cJSON_PrintUnformatted(resp);
        cJSON_Delete(resp);
        if (!json) {
            ap_resp_json(req, "{\"success\":false,\"message\":\"内存不足\"}");
            return ESP_OK;
        }
        ap_resp_json(req, json);
        free(json);
        return ESP_OK;
    }

    // 读取已保存的配置（页面回填）
    if (strcmp(req->uri, "/get_config") == 0 && req->method == HTTP_GET) {
        nvs_handle_t h;
        char wifi_name[64] = {0}, wifi_pwd[64] = {0};
        char ext4[8] = {0}, ext5[64] = {0}, ext6[8] = {0}, ext7[8] = {0}, ext8[128] = {0};
        size_t l;
        if (nvs_open(NVS_NAMESPACE, NVS_READONLY, &h) == ESP_OK) {
            l = sizeof(wifi_name); nvs_get_str(h, "wifi_name", wifi_name, &l);
            l = sizeof(wifi_pwd);  nvs_get_str(h, "wifi_pwd", wifi_pwd, &l);
            l = sizeof(ext4);      nvs_get_str(h, "ext4", ext4, &l);
            l = sizeof(ext5);      nvs_get_str(h, "ext5", ext5, &l);
            l = sizeof(ext6);      nvs_get_str(h, "ext6", ext6, &l);
            l = sizeof(ext7);      nvs_get_str(h, "ext7", ext7, &l);
            l = sizeof(ext8);      nvs_get_str(h, "diyServerParams", ext8, &l);
            nvs_close(h);
        }

        char device_id[64];
        device_id_get(device_id, sizeof(device_id));

        cJSON *data = cJSON_CreateObject();
        cJSON_AddBoolToObject(data, "success", true);
        cJSON *d = cJSON_CreateObject();
        cJSON_AddStringToObject(d, "wifi_name", wifi_name);
        cJSON_AddStringToObject(d, "wifi_pwd", wifi_pwd);
        cJSON_AddStringToObject(d, "device_id", device_id);
        cJSON_AddStringToObject(d, "ext4", ext4);
        cJSON_AddStringToObject(d, "ext5", ext5);
        cJSON_AddStringToObject(d, "ext6", ext6);
        cJSON_AddStringToObject(d, "ext7", ext7);
        cJSON_AddStringToObject(d, "diyServerParams", ext8);
        cJSON_AddItemToObject(data, "data", d);
        char *json = cJSON_PrintUnformatted(data);
        cJSON_Delete(data);
        if (!json) {
            ap_resp_json(req, "{\"success\":false,\"message\":\"内存不足\"}");
            return ESP_OK;
        }
        ap_resp_json(req, json);
        free(json);
        return ESP_OK;
    }

    // 保存配置（页面 JSON POST）
    if (strcmp(req->uri, "/set_config") == 0 && req->method == HTTP_POST) {
        char buf[1024] = {0};
        int r = httpd_req_recv(req, buf, sizeof(buf) - 1);
        if (r <= 0) {
            ap_resp_json(req, "{\"success\":false,\"message\":\"数据接收失败\"}");
            return ESP_OK;
        }
        cJSON *json = cJSON_Parse(buf);
        if (!json) {
            ap_resp_json(req, "{\"success\":false,\"message\":\"数据格式错误\"}");
            return ESP_OK;
        }

        // 记录本次提交的关键字段，便于区分"页面没提交/SSID为空/保存失败"
        {
            cJSON *wn = cJSON_GetObjectItem(json, "wifi_name");
            cJSON *wp = cJSON_GetObjectItem(json, "wifi_pwd");
            cJSON *sv = cJSON_GetObjectItem(json, "ext5");
            ESP_LOGI(TAG, "AP prov POST: wifi_name='%s' pwd_len=%d server='%s'",
                     (wn && wn->valuestring) ? wn->valuestring : "",
                     (wp && wp->valuestring) ? (int)strlen(wp->valuestring) : -1,
                     (sv && sv->valuestring) ? sv->valuestring : "");
        }

        // 与 BLE 配网 process_ble_complete 一致：遍历键值对全部写入 NVS
        // （save_key_to_nvs 自动维护 _keys_list_，绑定回调依赖它）
        int key_count = 0;
        cJSON *item = NULL;
        cJSON_ArrayForEach(item, json) {
            if (cJSON_IsString(item)) {
                if (strcmp(item->string, "device_id") == 0) continue;  // 只读字段不保存
                // 空字段视为"不修改"：只填 SSID/密码时，唤醒方式/服务器地址等保持原值
                if (item->valuestring[0] == '\0') {
                    ESP_LOGI(TAG, "AP prov skip empty: %s（保持原值）", item->string);
                    continue;
                }
                ESP_LOGI(TAG, "AP prov save: %s = %s", item->string,
                         strstr(item->string, "pwd") ? "******" : item->valuestring);
                save_key_to_nvs(item->string, item->valuestring);
                key_count++;
            }
        }
        cJSON_Delete(json);

        if (key_count == 0) {
            ap_resp_json(req, "{\"success\":false,\"message\":\"未包含有效配置项\"}");
            return ESP_OK;
        }

        ESP_LOGI(TAG, "AP prov: %d keys saved, restarting to connect...", key_count);
        ap_resp_json(req, "{\"success\":true,\"message\":\"配置已保存，设备正在连接WiFi，请稍候...\"}");

        // 置临时标记后重启 → 走 provisioning_ble_connect_wifi（STA 连接+绑定+清标记）
        save_key_to_nvs("_ble_temp_", "1");
        vTaskDelay(pdMS_TO_TICKS(1000));  // 让 HTTP 响应发出
        esp_restart();
        return ESP_OK;
    }

    httpd_resp_send_err(req, HTTPD_404_NOT_FOUND, "Not Found");
    return ESP_FAIL;
}

/* 等待 AP netif 拿到 192.168.4.1 并 up。
   实测（ai-vox3）：esp_wifi_start() 返回后立刻 httpd_start 会
   `httpd_server_init: error in listen (112)`（112=EHOSTDOWN），
   此时 AP 没有 IP/DHCP 未就绪，手机表现为"能搜到热点但连不上"。 */
static bool ap_wait_netif_ready(int timeout_ms)
{
    esp_netif_t *ap = esp_netif_get_handle_from_ifkey("WIFI_AP_DEF");
    if (!ap) {
        ESP_LOGE(TAG, "AP netif 不存在（WIFI_AP_DEF），配网页无法启动");
        return false;
    }
    int loops = timeout_ms / 50;
    for (int i = 0; i < loops; i++) {
        esp_netif_ip_info_t ip = {0};
        if (esp_netif_is_netif_up(ap) &&
            esp_netif_get_ip_info(ap, &ip) == ESP_OK && ip.ip.addr != 0) {
            ESP_LOGI(TAG, "AP netif 就绪: IP=" IPSTR "，耗时 %dms",
                     IP2STR(&ip.ip), i * 50);
            return true;
        }
        vTaskDelay(pdMS_TO_TICKS(50));
    }
    ESP_LOGE(TAG, "AP netif %dms 内未就绪（未拿到 IP），手机将无法获取地址", timeout_ms);
    return false;
}

static esp_err_t ap_prov_start(void)
{
    s_ap_prov_running = true;
    s_ap_sta_count = 0;

    // 先把 SSID 列表扫出来：此时还没开 AP，扫描不会影响手机关联
    ap_pre_scan_once();

    // 热点名固定 xiaoming，免密开放（WIFI_AUTH_OPEN 时 password 必须为空）
    wifi_config_t apc = { .ap = { .ssid_len = 0, .channel = 1, .max_connection = 4, .authmode = WIFI_AUTH_OPEN } };
    strlcpy((char *)apc.ap.ssid, "xiaoming", sizeof(apc.ap.ssid));
    // 不用 ESP_ERROR_CHECK：设置页在满负荷状态（音频/唤醒已运行）进入配网，
    // AP 启动可能因内部 RAM 不足返回 ESP_ERR_NO_MEM——abort 重启会让用户
    // 只看到设备"莫名其妙重启"，表现为"开不了热点"。失败时返回错误，
    // 设置页显示"配网启动失败，请重试"。
    // 纯 AP 模式（不是 APSTA）：STA 接口彻底不参与，射频只服务热点，
    // 避免残留 STA 连接/扫描抢信道导致手机"能搜到但连不上"。
    esp_err_t werr = esp_wifi_set_mode(WIFI_MODE_AP);
    if (werr != ESP_OK) {
        ESP_LOGE(TAG, "切换 AP 模式失败: %s", esp_err_to_name(werr));
        s_ap_prov_running = false;
        return werr;
    }
    werr = esp_wifi_set_config(WIFI_IF_AP, &apc);
    if (werr != ESP_OK) {
        ESP_LOGE(TAG, "写入 AP 配置失败: %s", esp_err_to_name(werr));
        s_ap_prov_running = false;
        return werr;
    }
    // WiFi 可能已在 STA 模式运行（设置页入口），start 幂等返回 OK；
    // 仅在真实失败时报错（ESP_ERR_WIFI_STATE 视为已运行的正常返回）
    ESP_LOGI(TAG, "启动 AP 前内存：内部RAM=%ld 最大块=%ld",
             (long)heap_caps_get_free_size(MALLOC_CAP_INTERNAL),
             (long)heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL));
    werr = esp_wifi_start();
    if (werr != ESP_OK && werr != ESP_ERR_WIFI_STATE) {
        ESP_LOGE(TAG, "启动 AP 失败: %s（多为内部 RAM 不足）", esp_err_to_name(werr));
        s_ap_prov_running = false;
        return werr;
    }

    /* 回读实际生效的 AP 配置：关联失败时先用这行排除认证方式/信道异常 */
    {
        wifi_config_t chk = {0};
        if (esp_wifi_get_config(WIFI_IF_AP, &chk) == ESP_OK) {
            ESP_LOGI(TAG, "AP prov 配置生效: ssid=%s authmode=%d channel=%d max_conn=%d",
                     (char *)chk.ap.ssid, (int)chk.ap.authmode,
                     (int)chk.ap.channel, (int)chk.ap.max_connection);
        }
    }

    // 必须先等 AP netif 拿到 IP 并 up，再启 DHCP/HTTP。
    // 否则 httpd listen 返回 EHOSTDOWN(112)，配网页形同虚设。
    ap_wait_netif_ready(3000);

    // 确保 AP 的 DHCP 服务器已启动。手机"关联成功但拿不到 IP"是
    // "热点连不上"的最常见形态（模式切换后 DHCP 状态机偶发未自启）
    esp_netif_t *ap_netif = esp_netif_get_handle_from_ifkey("WIFI_AP_DEF");
    /* 纯 AP 模式下必须把 AP netif 设为默认路由：STA netif 仍是默认但已 down，
       lwIP 对 INADDR_ANY 的 listen 会返回 EHOSTDOWN(112)，HTTP 服务起不来
       （实测日志正是 httpd_server_init: error in listen (112)）。 */
    if (ap_netif) {
        esp_netif_set_default_netif(ap_netif);
        ESP_LOGI(TAG, "AP netif 已设为默认路由");
        esp_netif_dhcp_status_t dhcp_st = ESP_NETIF_DHCP_INIT;
        if (esp_netif_dhcps_get_status(ap_netif, &dhcp_st) == ESP_OK
            && dhcp_st != ESP_NETIF_DHCP_STARTED) {
            esp_err_t derr = esp_netif_dhcps_start(ap_netif);
            ESP_LOGW(TAG, "AP DHCP 服务器未自启，手动启动: %s", esp_err_to_name(derr));
        } else {
            ESP_LOGI(TAG, "AP DHCP 服务器已就绪");
        }
    }

    // 只注册 AP 接入/断开日志；纯 AP 模式下不做任何周期性扫描
    if (!s_ap_evt_instance &&
        esp_event_handler_instance_register(WIFI_EVENT, ESP_EVENT_ANY_ID,
                        ap_wifi_event_handler, NULL, &s_ap_evt_instance) != ESP_OK) {
        ESP_LOGW(TAG, "注册 WiFi 事件失败");
        s_ap_evt_instance = NULL;
    }

    httpd_config_t hc = HTTPD_DEFAULT_CONFIG();
    hc.lru_purge_enable = true;
    hc.max_uri_handlers = 24;  // 业务 URI + 8 个系统探测端点，默认 8 个槽位不够
    /* 实测内部 RAM 只剩 8.6KB/最大块 7.6KB 时，8KB 栈的 httpd 任务创建失败
       （ESP_ERR_HTTPD_TASK），随后重试又因资源残留报 listen(112)。
       这里按当前最大连续块选择可用的栈大小，避免第一次就失败。 */
    long largest_int = (long)heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL);
    hc.stack_size = (largest_int >= 12 * 1024) ? 8192 : 4096;
    ESP_LOGI(TAG, "httpd 栈大小=%d（内部最大块=%ld）", hc.stack_size, largest_int);
    esp_err_t herr = ESP_FAIL;
    for (int attempt = 0; attempt < 3; attempt++) {
        s_ap_server = NULL;
        herr = httpd_start(&s_ap_server, &hc);
        if (herr == ESP_OK) break;
        ESP_LOGE(TAG, "AP 配网页 HTTP 服务启动失败(%d/3): %s（内部RAM剩余=%d, 最大块=%d）",
                 attempt + 1, esp_err_to_name(herr),
                 (int)heap_caps_get_free_size(MALLOC_CAP_INTERNAL),
                 (int)heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL));
        if (herr == ESP_ERR_HTTPD_TASK && hc.stack_size > 4096) {
            hc.stack_size = 4096;   // 任务栈再降一档
        }
        vTaskDelay(pdMS_TO_TICKS(300));
    }
    if (herr == ESP_OK) {
        httpd_register_uri_handler(s_ap_server, &(httpd_uri_t){ .uri = "/", .method = HTTP_GET, .handler = ap_http_h });
        httpd_register_uri_handler(s_ap_server, &(httpd_uri_t){ .uri = "/get_ssids", .method = HTTP_GET, .handler = ap_http_h });
        httpd_register_uri_handler(s_ap_server, &(httpd_uri_t){ .uri = "/get_config", .method = HTTP_GET, .handler = ap_http_h });
        httpd_register_uri_handler(s_ap_server, &(httpd_uri_t){ .uri = "/set_config", .method = HTTP_POST, .handler = ap_http_h });
        httpd_register_uri_handler(s_ap_server, &(httpd_uri_t){ .uri = "/favicon.ico", .method = HTTP_GET, .handler = favicon_h });
        // 主流系统联网探测端点 → 302 配网页（Android/iOS/Windows 各家探测路径）
        const char *probe_uris[] = {
            "/generate_204", "/gen_204",              // Android (Google/国内 ROM)
            "/hotspot-detect.html",                   // iOS/macOS
            "/ncsi.txt", "/connecttest.txt",          // Windows
            "/fwlink", "/canonical.html", "/success.txt",
        };
        for (size_t i = 0; i < sizeof(probe_uris) / sizeof(probe_uris[0]); i++) {
            httpd_register_uri_handler(s_ap_server, &(httpd_uri_t){
                .uri = probe_uris[i], .method = HTTP_GET, .handler = captive_redirect_h });
        }
    }

    captive_portal_start();  // DNS 劫持：所有域名解析到设备，触发系统 Portal 弹窗

    ESP_LOGI(TAG, "AP 配网已启动: 热点 xiaoming（免密），访问 http://192.168.4.1");
    strlcpy(s_ap_ssid, "xiaoming", sizeof(s_ap_ssid));
    display_show_status("连接热点进行配置");
    return ESP_OK;
}

static void ap_prov_stop(void)
{
    if (!s_ap_prov_running) return;
    s_ap_prov_running = false;
    s_ap_sta_count = 0;
    if (s_ap_evt_instance) {
        esp_event_handler_instance_unregister(WIFI_EVENT, ESP_EVENT_ANY_ID, s_ap_evt_instance);
        s_ap_evt_instance = NULL;
    }
    captive_portal_stop();
    if (s_ap_server) { httpd_stop(s_ap_server); s_ap_server = NULL; }
    // 关闭热点，重建为正常 WiFi 缓冲并切回 STA 模式（配网时用过极小配置）
    wifi_reinit_normal();
    // 恢复 STA 为默认路由，避免后续 socket/DNS 走已关闭的 AP netif
    esp_netif_t *sta_netif = esp_netif_get_handle_from_ifkey("WIFI_STA_DEF");
    if (sta_netif) esp_netif_set_default_netif(sta_netif);
    ESP_LOGI(TAG, "AP prov stopped");
}

// ==================== 配网入口 ====================
esp_err_t provisioning_start(void)
{
#if CONFIG_PROV_TYPE_BLE
    ESP_LOGI(TAG, "Starting BLE prov (NimBLE)...");
    return ble_prov_start();
#elif CONFIG_PROV_TYPE_AP
    ESP_LOGI(TAG, "Starting AP prov...");
    return ap_prov_start();
#else
    ESP_LOGE(TAG, "No prov method");
    return ESP_FAIL;
#endif
}

void provisioning_stop(void)
{
#if CONFIG_PROV_TYPE_BLE
    ble_prov_stop();
#elif CONFIG_PROV_TYPE_AP
    ap_prov_stop();
#endif
}

void provisioning_clear_all(void)
{
    ESP_LOGW(TAG, "清除所有配置数据，准备进入配网模式");
    clear_local_all_data();
    // 延迟后重启，设备会检测到无WiFi凭据进入配网模式
    vTaskDelay(pdMS_TO_TICKS(500));
    esp_restart();
}
