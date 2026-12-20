/**
 * ota_update.c - ESP32 固件 OTA 升级模块
 *
 * 流程（与 Arduino auto_update + ESPOTAManager 一致）：
 *   1. GET /sdk/query_new_ota?version=x&bin_id=x&is_official=x
 *   2. 解析 JSON：success / data.latest / data.bin_url
 *   3. 若 latest=false 且 bin_url 非空，执行固件下载 + OTA 写入
 *   4. 下载使用 esp_http_client 流式读取，写入 esp_ota_ops 备用分区
 *   5. 进度上报 WebSocket + 屏幕显示
 *   6. 完成后 esp_ota_set_boot_partition + esp_restart
 */

#include "ota_update.h"
#include "config.h"
#include "log_system.h"
#include "boards/board_interface.h"
#include "esp_ota_ops.h"
#include "esp_http_client.h"
#include "esp_crt_bundle.h"
#include "esp_wifi.h"
#include "nvs.h"
#include "cJSON.h"
#include <string.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

#include "device_id.h"
#include "board_compat.h"
#include "driver/gpio.h"
#include "esp_timer.h"
#include "power_manager.h"
#include "eeui_port.h"

static const char *TAG = "ota_update";

// 固件结构化签名（编译期注入，定义在 board.c）。
// 此处 extern 引用防止链接器 --gc-sections 把无引用的 rodata 符号删除，
// 同时在 OTA 检查时打印一次，便于服务端/串口日志核对固件身份。
extern const char esp_ai_fw_sig[];

// OTA 状态
static volatile bool s_ota_updating = false;
static volatile bool s_ota_failed = false;
static volatile int s_ota_progress = 0;  // volatile: 跨任务/中断访问（WebSocket 上报、显示任务读取）
static char s_device_id[18] = {0};  // 设备 MAC 地址（与 Arduino device_id 一致）

// 发送 OTA 进度到服务端（与 Arduino updateProgressCallback 一致，包含 device_id）
static void send_ota_progress(int percent)
{
    if (!websocket_is_connected()) return;

    char msg[160];
    snprintf(msg, sizeof(msg),
             "{\"type\":\"ota_progress\",\"data\":%d,\"device_id\":\"%s\"}",
             percent, s_device_id);
    websocket_send_text(msg);
}

// 解析服务端响应，提取 bin_url、服务端版本号/bin_id 及升级说明
// srv_ver 原样返回 data.version（可能为空），由调用方决定版本比对与展示文案
// 返回：1=需要更新，0=已是最新，-1=错误
static int parse_ota_response(const char *json_str, char *bin_url, size_t url_size,
                              char *srv_ver, size_t ver_size,
                              char *srv_bin_id, size_t bin_id_size,
                              int *size_bytes,
                              char *notes, size_t notes_size)
{
    cJSON *root = cJSON_Parse(json_str);
    if (!root) {
        ESP_LOGE(TAG, "JSON 解析失败");
        return -1;
    }

    int result = -1;
    cJSON *success = cJSON_GetObjectItem(root, "success");
    if (success && cJSON_IsBool(success) && cJSON_IsTrue(success)) {
        cJSON *data = cJSON_GetObjectItem(root, "data");
        if (data) {
            cJSON *latest = cJSON_GetObjectItem(data, "latest");
            if (latest && cJSON_IsBool(latest) && !cJSON_IsTrue(latest)) {
                cJSON *url = cJSON_GetObjectItem(data, "bin_url");
                if (url && cJSON_IsString(url) && strlen(url->valuestring) > 0) {
                    strlcpy(bin_url, url->valuestring, url_size);
                    // 版本号 / bin_id 都原样带出：版本号用于和本地 FIRMWARE_VERSION
                    // 比对（相同即已是最新，不弹窗），bin_id 仅用于缺失版本名时的
                    // 展示与去重标识
                    cJSON *ver = cJSON_GetObjectItem(data, "version");
                    cJSON *bid = cJSON_GetObjectItem(data, "bin_id");
                    if (srv_ver && ver_size) {
                        strlcpy(srv_ver,
                                (ver && cJSON_IsString(ver)) ? ver->valuestring : "",
                                ver_size);
                    }
                    if (srv_bin_id && bin_id_size) {
                        strlcpy(srv_bin_id,
                                (bid && cJSON_IsString(bid)) ? bid->valuestring : "",
                                bin_id_size);
                    }
                    cJSON *sz = cJSON_GetObjectItem(data, "size");
                    if (size_bytes) {
                        *size_bytes = (sz && cJSON_IsNumber(sz)) ? sz->valueint : 0;
                    }
                    cJSON *nt = cJSON_GetObjectItem(data, "notes");
                    if (notes && notes_size) {
                        strlcpy(notes,
                                (nt && cJSON_IsString(nt) && nt->valuestring[0])
                                    ? nt->valuestring : "",
                                notes_size);
                    }
                    result = 1;  // 需要更新
                } else {
                    ESP_LOGW(TAG, "bin_url 为空，无需更新");
                    result = 0;
                }
            } else {
                ESP_LOGI(TAG, "已是最新版本");
                result = 0;  // 已是最新
            }
        }
    }

    cJSON_Delete(root);
    return result;
}

// ==================== 已提示版本记录（NVS） ====================
// 服务端 /sdk/query_new_ota 优先按 bin_id（固件内容哈希）判定：同一份代码
// 重新编译一次，bin_id 就会变，服务端于是永远回 latest=false。若设备侧不
// 记录"这个版本已经问过用户"，每次开机都会重复弹升级框。
// 这里把已提示过的版本号（服务端 version，缺失时用 bin_id 前 8 位）落到 NVS：
// 同一版本号只提示一次；服务端换成另一个版本号才重新提示。
#define OTA_PROMPT_NVS_NS   "esp-ai-ota"
#define OTA_PROMPT_NVS_KEY  "prompted_ver"

static void ota_prompted_version_get(char *buf, size_t len)
{
    if (!buf || len == 0) return;
    buf[0] = '\0';
    nvs_handle_t h;
    if (nvs_open(OTA_PROMPT_NVS_NS, NVS_READONLY, &h) != ESP_OK) return;
    size_t sz = len;
    if (nvs_get_str(h, OTA_PROMPT_NVS_KEY, buf, &sz) != ESP_OK) buf[0] = '\0';
    nvs_close(h);
}

static void ota_prompted_version_set(const char *ver)
{
    if (!ver || !ver[0]) return;
    nvs_handle_t h;
    if (nvs_open(OTA_PROMPT_NVS_NS, NVS_READWRITE, &h) != ESP_OK) {
        ESP_LOGW(TAG, "打开 NVS 失败，已提示版本无法持久化");
        return;
    }
    if (nvs_set_str(h, OTA_PROMPT_NVS_KEY, ver) == ESP_OK) {
        nvs_commit(h);
    }
    nvs_close(h);
}

// 服务端版本号是否就是本机固件版本。
// FIRMWARE_VERSION 与固件签名 esp_ai_fw_sig 的 ver= 口径略有差异（签名带
// -dirty 后缀，服务端登记固件版本时读的正是签名），两处都算"一致"，
// 避免同一份固件因 -dirty 后缀被判成新版本。
static bool ota_version_is_local(const char *v)
{
    if (!v || !v[0]) return false;
    if (strcmp(v, FIRMWARE_VERSION) == 0) return true;
    const char *p = strstr(esp_ai_fw_sig, "ver=");
    if (!p) return false;
    p += 4;
    size_t n = strcspn(p, ";");
    return n == strlen(v) && strncmp(p, v, n) == 0;
}

// ==================== 升级询问弹窗 + 省电挂起 ====================
// 全程（询问 → 下载 → 完成/失败）挂起省电，不修改用户保存的省电配置
static void ota_ps_suspend(void)
{
    power_manager_suspend_power_save(true);
}

static void ota_ps_resume(void)
{
    power_manager_suspend_power_save(false);
}

/**
 * 弹出"发现新版本"确认框，阻塞等待用户选择
 * 短按 BOOT 切换选项，长按 BOOT（≥800ms）确认当前选项；长按不会再触发切换
 * @return true=确定升级；false=取消
 */
static bool ota_ask_user(const char *ver, int size_bytes, const char *notes)
{
    const board_config_t *cfg = board_get_config();
    // 无图形屏或无确认键：保持原来自动升级行为
    if (!display_has_graphic() || !cfg || cfg->wake_button_gpio < 0) return true;

    char size_text[24] = {0};
    if (size_bytes > 0) {
        snprintf(size_text, sizeof(size_text), "%.1f MB", size_bytes / 1048576.0);
    }

    // 记下"这个版本已经提示过"：用户忽略/确认失败后重启不再重复弹同一个版本
    ota_prompted_version_set(ver);

    ESP_LOGW(TAG, "发现新版本 %s（%s）：等待用户确认", ver, size_text[0] ? size_text : "大小未知");
    eeui_port_ota_prompt_show(ver, size_text, notes);

    int gpio = cfg->wake_button_gpio;
    int sel = 0;                               // 0=确定 1=取消
    bool boot_prev = gpio_get_level(gpio) == 0;  // 弹窗出现时已按住的键不算
    int64_t press_us = 0;
    bool long_done = false;
    bool confirm = false;

    for (;;) {
        bool boot = gpio_get_level(gpio) == 0;
        int64_t now = esp_timer_get_time();

        if (boot && !boot_prev) {
            press_us = now;
            long_done = false;
        }
        // 长按确认：只触发一次，之后必须松手才允许下一次操作
        if (boot && !long_done && press_us != 0 && (now - press_us) >= 800 * 1000) {
            long_done = true;
            confirm = (sel == 0);
            ESP_LOGW(TAG, "用户长按确认：%s", confirm ? "确定升级" : "取消升级");
            break;
        }
        if (!boot && boot_prev && !long_done && press_us != 0) {
            int64_t dur = now - press_us;
            if (dur >= 50 * 1000 && dur < 800 * 1000) {
                sel ^= 1;   // 短按：切换选项
                eeui_port_ota_prompt_choice(sel);
                ESP_LOGI(TAG, "升级选项切换为：%s", sel == 0 ? "确定" : "取消");
            }
            press_us = 0;
        }
        boot_prev = boot;
        vTaskDelay(pdMS_TO_TICKS(20));
    }

    // 等松手再收起弹窗，避免同一次按键被菜单/唤醒再消费一次
    for (int i = 0; i < 150 && gpio_get_level(gpio) == 0; i++) {
        vTaskDelay(pdMS_TO_TICKS(20));
    }
    vTaskDelay(pdMS_TO_TICKS(120));
    eeui_port_ota_prompt_hide();
    return confirm;
}

// 确认当前固件有效，解除 PENDING_VERIFY 状态。
// 启用 CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE 后，OTA 重启的新固件处于
// ESP_OTA_IMG_PENDING_VERIFY，此时 esp_ota_begin 会返回
// ESP_ERR_OTA_ROLLBACK_INVALID_STATE 拒绝再次升级。当前固件能运行到此处
// 说明基本可用，先确认有效再开始新 OTA。
static void ota_confirm_current_app(void)
{
    const esp_partition_t *running = esp_ota_get_running_partition();
    if (!running) return;
    esp_ota_img_states_t state;
    if (esp_ota_get_state_partition(running, &state) != ESP_OK) return;
    if (state == ESP_OTA_IMG_PENDING_VERIFY) {
        esp_ota_mark_app_valid_cancel_rollback();
        ESP_LOGI(TAG, "已确认当前固件有效，解除 PENDING_VERIFY 状态");
    }
}

// 执行 HTTP OTA 下载并写入备用分区
static esp_err_t perform_ota_update(const char *firmware_url)
{
    ESP_LOGI(TAG, "开始 OTA 升级: %s", firmware_url);

    // 解除上次 OTA 遗留的待验证状态，否则 esp_ota_begin 直接失败
    ota_confirm_current_app();

    // 获取备用 OTA 分区
    const esp_partition_t *update_partition = esp_ota_get_next_update_partition(NULL);
    if (!update_partition) {
        ESP_LOGE(TAG, "找不到 OTA 分区");
        return ESP_FAIL;
    }
    ESP_LOGI(TAG, "写入分区: %s (size=%lu)", update_partition->label, (unsigned long)update_partition->size);

    // 开始 OTA 会话
    esp_ota_handle_t update_handle = 0;
    esp_err_t err = esp_ota_begin(update_partition, OTA_WITH_SEQUENTIAL_WRITES, &update_handle);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "esp_ota_begin 失败: %s", esp_err_to_name(err));
        return err;
    }

    // 如果是 HTTPS 才使用证书验证，本地 HTTP 跳过（避免 TLS 超时）
    esp_http_client_config_t config = {
        .url = firmware_url,
        .timeout_ms = 30000,
        .keep_alive_enable = true,
    };
    if (strncmp(firmware_url, "https://", 8) == 0) {
        config.crt_bundle_attach = esp_crt_bundle_attach;
    } else {
        // 安全警告：HTTP 明文下载固件无法验证来源完整性与真实性，存在中间人篡改风险
        // 建议生产环境使用 HTTPS + 证书校验。此处仅为兼容性保留（如本地调试服务器）
        ESP_LOGW(TAG, "警告: 固件使用 HTTP 明文下载，无完整性/真实性验证（存在中间人风险），建议使用 HTTPS: %s", firmware_url);
    }

    esp_http_client_handle_t client = esp_http_client_init(&config);
    if (!client) {
        ESP_LOGE(TAG, "HTTP 客户端初始化失败");
        esp_ota_abort(update_handle);
        return ESP_FAIL;
    }

    err = esp_http_client_open(client, 0);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "HTTP 连接失败: %s", esp_err_to_name(err));
        esp_http_client_cleanup(client);
        esp_ota_abort(update_handle);
        return err;
    }

    int content_length = esp_http_client_fetch_headers(client);
    if (content_length <= 0) {
        ESP_LOGW(TAG, "Content-Length 未知，继续流式下载");
    } else {
        ESP_LOGI(TAG, "固件大小: %d 字节", content_length);
    }

    // 流式下载并写入 OTA 分区
    char *buf = malloc(4096);
    if (!buf) {
        ESP_LOGE(TAG, "分配缓冲区失败");
        esp_http_client_close(client);
        esp_http_client_cleanup(client);
        esp_ota_abort(update_handle);
        return ESP_ERR_NO_MEM;
    }

    int total_read = 0;
    int last_reported_percent = -1;

    while (1) {
        int read_len = esp_http_client_read(client, buf, 4096);
        if (read_len < 0) {
            ESP_LOGE(TAG, "HTTP 读取错误: %d", read_len);
            free(buf);
            esp_http_client_close(client);
            esp_http_client_cleanup(client);
            esp_ota_abort(update_handle);
            return ESP_FAIL;
        }
        if (read_len == 0) {
            // 检查是否读完
            if (esp_http_client_is_complete_data_received(client)) {
                break;
            }
            vTaskDelay(pdMS_TO_TICKS(10));
            continue;
        }

        // 写入 OTA 分区
        err = esp_ota_write(update_handle, buf, read_len);
        if (err != ESP_OK) {
            ESP_LOGE(TAG, "esp_ota_write 失败: %s", esp_err_to_name(err));
            free(buf);
            esp_http_client_close(client);
            esp_http_client_cleanup(client);
            esp_ota_abort(update_handle);
            return err;
        }

        total_read += read_len;

        // 上报进度
        if (content_length > 0) {
            // 使用 int64_t 计算避免 total_read * 100 在大固件下整数溢出
            int percent = (int)((int64_t)total_read * 100 / content_length);
            if (percent > 100) percent = 100;
            s_ota_progress = percent;

            // 每 5% 上报一次
            if (percent / 5 != last_reported_percent / 5) {
                last_reported_percent = percent;
                ESP_LOGI(TAG, "OTA 进度: %d%% (%d/%d)", percent, total_read, content_length);
                send_ota_progress(percent);
                display_show_ota_progress(percent);
            }
        }
    }

    free(buf);
    esp_http_client_close(client);
    esp_http_client_cleanup(client);

    ESP_LOGI(TAG, "固件下载完成，共 %d 字节", total_read);

    // 完成 OTA 写入
    err = esp_ota_end(update_handle);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "esp_ota_end 失败: %s", esp_err_to_name(err));
        // esp_ota_end 失败后备用分区可能处于不一致状态，显式将启动分区
        // 还原为当前运行分区，避免下次启动误进入损坏的备用分区
        const esp_partition_t *running = esp_ota_get_running_partition();
        if (running) {
            esp_err_t rb_err = esp_ota_set_boot_partition(running);
            if (rb_err != ESP_OK) {
                ESP_LOGE(TAG, "回滚启动分区失败: %s", esp_err_to_name(rb_err));
            }
        }
        return err;
    }

    // 设置启动分区
    err = esp_ota_set_boot_partition(update_partition);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "esp_ota_set_boot_partition 失败: %s", esp_err_to_name(err));
        return err;
    }

    ESP_LOGI(TAG, "OTA 写入完成，准备重启...");
    s_ota_progress = 100;
    send_ota_progress(100);

    return ESP_OK;
}

esp_err_t ota_check_and_update(const char *server_base_url)
{
    if (!server_base_url || strlen(server_base_url) == 0) {
        ESP_LOGW(TAG, "服务器地址为空，跳过 OTA 检查");
        return ESP_ERR_INVALID_ARG;
    }

    // 无 OTA 备用分区（如 C3 单槽分区表）时直接跳过，
    // 避免每次连接后都白跑一次 HTTP 查询再报 "找不到 OTA 分区"
    if (esp_ota_get_next_update_partition(NULL) == NULL) {
        ESP_LOGI(TAG, "无 OTA 备用分区，跳过 OTA 检查（当前固件不支持在线升级）");
        return ESP_OK;
    }

    // 每次 OTA 检查都确认当前固件有效，解除 PENDING_VERIFY 状态。
    // 否则新固件首次启动后若服务端判定"已是最新"（不触发新 OTA），
    // PENDING_VERIFY 永不解除，下次重启被 bootloader 回滚到旧固件，
    // 旧固件又检测到升级 → 无限升级循环。
    ota_confirm_current_app();

    s_ota_updating = false;
    s_ota_failed = false;
    s_ota_progress = 0;

    ESP_LOGI(TAG, "固件签名: %s", esp_ai_fw_sig);

    // 获取设备 MAC 地址，用于 OTA 进度上报（与 Arduino device_id 一致）
    device_id_get(s_device_id, sizeof(s_device_id));

    // 固件 ID（app_elf_sha256 内容哈希），用于服务端判断是否需要升级
    const char *device_bin_id = board_get_bin_id();
    if (!device_bin_id || device_bin_id[0] == '\0' || strcmp(device_bin_id, "unknown") == 0) {
        ESP_LOGW(TAG, "固件 ID 不可用，跳过 OTA 检查（避免无限升级循环）");
        return ESP_ERR_INVALID_ARG;
    }

    // 构造查询 URL（与 Arduino auto_update 一致）
    // GET /sdk/query_new_ota?version=x&bin_id=x&is_official=x&mac=x&prov_type=x
    // mac 参数用于服务端查找设备级 OTA 配置（每个设备有独立的 ota_bin_id）
    // prov_type 告知服务端本固件是 BLE 还是 WiFi(AP) 配网版，服务端按类型分槽匹配激活固件
#if CONFIG_PROV_TYPE_AP
    const char *prov_type = "wifi";
#else
    const char *prov_type = "ble";
#endif
    // 板卡名：服务端按「板卡 + 配网类型」分槽匹配固件，避免多板型固件互相覆盖
    const board_config_t *bcfg = board_get_config();
    const char *board_name = (bcfg && bcfg->name) ? bcfg->name : "unknown";
    char query_url[700];
    snprintf(query_url, sizeof(query_url),
             "%s/sdk/query_new_ota?version=%s&bin_id=%s&is_official=0&mac=%s&prov_type=%s&board=%s",
             server_base_url, FIRMWARE_VERSION, device_bin_id, s_device_id, prov_type, board_name);

    ESP_LOGI(TAG, "OTA 查询: %s", query_url);

    esp_http_client_config_t config = {
        .url = query_url,
        .timeout_ms = 5000,
        // 不强制 transport_type，由 ESP-IDF 根据 URL scheme 自动选择
        // https:// 走 TLS（默认），http:// 走 TCP，避免强制明文带来的安全风险
        // 挂载证书 bundle，HTTPS 请求才能校验服务器证书
        .crt_bundle_attach = esp_crt_bundle_attach,
    };

    esp_http_client_handle_t client = esp_http_client_init(&config);
    if (!client) {
        ESP_LOGE(TAG, "HTTP 客户端初始化失败");
        return ESP_FAIL;
    }

    esp_err_t err = esp_http_client_open(client, 0);
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "OTA 查询连接失败: %s", esp_err_to_name(err));
        esp_http_client_cleanup(client);
        return err;
    }

    int content_length = esp_http_client_fetch_headers(client);
    int status_code = esp_http_client_get_status_code(client);

    if (status_code != 200) {
        ESP_LOGW(TAG, "OTA 查询返回非 200: %d", status_code);
        esp_http_client_close(client);
        esp_http_client_cleanup(client);
        return ESP_FAIL;
    }

    // 当服务器未返回 Content-Length 时，使用循环读取直到数据接收完成，
    // 并按需动态扩展缓冲区，避免单次读取导致响应被截断
    #define OTA_QUERY_BUF_INIT  8192   // 初始缓冲区
    #define OTA_QUERY_BUF_MAX   (64 * 1024)  // 最大缓冲区（防止无界增长）

    int buf_cap = (content_length > 0) ? content_length : OTA_QUERY_BUF_INIT;
    if (buf_cap > OTA_QUERY_BUF_MAX) buf_cap = OTA_QUERY_BUF_MAX;

    char *resp_buf = malloc(buf_cap + 1);
    if (!resp_buf) {
        esp_http_client_close(client);
        esp_http_client_cleanup(client);
        return ESP_ERR_NO_MEM;
    }

    int total_read = 0;
    while (1) {
        // 缓冲区已满且未接收完成，尝试扩展
        if (total_read >= buf_cap) {
            if (esp_http_client_is_complete_data_received(client)) {
                break;
            }
            if (buf_cap >= OTA_QUERY_BUF_MAX) {
                ESP_LOGW(TAG, "OTA 查询响应超过最大缓冲区 %d，截断", OTA_QUERY_BUF_MAX);
                break;
            }
            int new_cap = buf_cap * 2;
            if (new_cap > OTA_QUERY_BUF_MAX) new_cap = OTA_QUERY_BUF_MAX;
            char *new_buf = realloc(resp_buf, new_cap + 1);
            if (!new_buf) {
                ESP_LOGW(TAG, "扩展响应缓冲区失败 (%d -> %d)，使用已读数据", buf_cap, new_cap);
                break;
            }
            resp_buf = new_buf;
            buf_cap = new_cap;
        }

        int read_len = esp_http_client_read(client, resp_buf + total_read, buf_cap - total_read);
        if (read_len < 0) {
            ESP_LOGE(TAG, "OTA 查询响应读取错误: %d", read_len);
            free(resp_buf);
            esp_http_client_close(client);
            esp_http_client_cleanup(client);
            return ESP_FAIL;
        }
        if (read_len == 0) {
            if (esp_http_client_is_complete_data_received(client)) {
                break;
            }
            vTaskDelay(pdMS_TO_TICKS(10));
            continue;
        }
        total_read += read_len;
    }

    resp_buf[total_read > 0 ? total_read : 0] = '\0';
    esp_http_client_close(client);
    esp_http_client_cleanup(client);

    ESP_LOGD(TAG, "OTA 查询响应: %s", resp_buf);

    // 解析响应
    char bin_url[512] = {0};
    char srv_ver[48] = {0};
    char srv_bin_id[64] = {0};
    char notes[160] = {0};
    int new_size = 0;
    int parse_result = parse_ota_response(resp_buf, bin_url, sizeof(bin_url),
                                          srv_ver, sizeof(srv_ver),
                                          srv_bin_id, sizeof(srv_bin_id),
                                          &new_size,
                                          notes, sizeof(notes));
    free(resp_buf);

    if (parse_result != 1) {
        // 无需更新或解析错误
        return ESP_OK;
    }

    // 展示/去重用的版本标识：优先服务端填写的版本号，缺失时用 bin_id 前 8 位
    char ver_key[48];
    if (srv_ver[0]) {
        strlcpy(ver_key, srv_ver, sizeof(ver_key));
    } else if (srv_bin_id[0]) {
        snprintf(ver_key, sizeof(ver_key), "%.8s", srv_bin_id);
    } else {
        ver_key[0] = '\0';
    }

    // 服务端先按 bin_id（固件哈希）判定，只有 bin_id 相同才回 latest=true。
    // 本地重新编译（甚至只改一行无关代码）就会让 bin_id 变化，而版本号没变，
    // 于是服务端一直判定"需要更新"。设备侧补一道版本号判定：服务端版本与本
    // 地固件版本一致 → 视为已是最新，不打扰用户。
    if (ota_version_is_local(srv_ver)) {
        ESP_LOGI(TAG, "服务端版本 %s 与本地版本一致（bin_id 差异不触发提示）", srv_ver);
        return ESP_OK;
    }

    // 同一版本号已经提示过（用户忽略，或上次升级没成功）：重启后静默跳过，
    // 服务端换成另一个版本号才会重新询问。
    if (ver_key[0]) {
        char prompted[48] = {0};
        ota_prompted_version_get(prompted, sizeof(prompted));
        if (strcmp(prompted, ver_key) == 0) {
            ESP_LOGI(TAG, "版本 %s 已提示过，本次开机不再重复弹窗", ver_key);
            return ESP_OK;
        }
    }

    // 开机先询问用户，不自动下载；取消则本次开机不再提示（本函数每次启动只调用一次）
    ota_ps_suspend();
    bool agreed = ota_ask_user(ver_key, new_size, notes);
    if (!agreed) {
        ESP_LOGI(TAG, "用户取消本次升级，保持当前固件");
        ota_ps_resume();
        return ESP_OK;
    }

    ESP_LOGI(TAG, "用户确认升级，开始下载: %s", bin_url);
    s_ota_updating = true;

    // 通知板级扩展组件（extras）：OTA 开始（组件可做熄灯/禁外设等准备）
    board_extra_broadcast_event(BOARD_EVENT_OTA_START, NULL);

    // 进度 UI：标题 / 版本行 / 进度环 / 状态行 各自独立成行
    display_show_ota_progress(0);
    {
        char info[64];
        if (ver_key[0]) {
            snprintf(info, sizeof(info), "版本  %s", ver_key);
        } else {
            snprintf(info, sizeof(info), "正在下载新固件");
        }
        display_show_ota_info(info);
    }

    // 执行 OTA 下载和写入
    err = perform_ota_update(bin_url);

    if (err == ESP_OK) {
        s_ota_updating = false;
        // 通知板级扩展组件（extras）：OTA 完成
        board_extra_broadcast_event(BOARD_EVENT_OTA_DONE, NULL);
        ESP_LOGI(TAG, "OTA 升级成功，5 秒后重启...");
        display_show_ota_progress(100);
        display_show_ota_status("升级完成，正在重启", false);
        vTaskDelay(pdMS_TO_TICKS(5000));
        esp_restart();
        return ESP_OK;  // 不会执行到这里
    } else {
        s_ota_updating = false;
        s_ota_failed = true;
        // 通知板级扩展组件（extras）：OTA 结束（失败，回滚继续用当前版本）
        board_extra_broadcast_event(BOARD_EVENT_OTA_DONE, NULL);
        ESP_LOGE(TAG, "OTA 升级失败: %s", esp_err_to_name(err));
        // 失败态留在进度页上显示几秒，再撤掉恢复原界面，不跳界面也不卡在进度页
        display_show_ota_status("升级失败，继续使用当前版本", true);
        vTaskDelay(pdMS_TO_TICKS(4000));
        display_clear_ota_progress();
        ota_ps_resume();   // 升级流程结束，恢复省电原状态

        // 回滚到当前分区（确保启动分区是当前运行的分区）
        const esp_partition_t *running = esp_ota_get_running_partition();
        if (running) {
            esp_ota_set_boot_partition(running);
        }

        return err;
    }
}

esp_err_t ota_update_from_url(const char *firmware_url)
{
    if (!firmware_url || firmware_url[0] == '\0') {
        return ESP_ERR_INVALID_ARG;
    }
    if (s_ota_updating) {
        ESP_LOGW(TAG, "已有 OTA 进行中，忽略本次请求");
        return ESP_ERR_INVALID_STATE;
    }

    ESP_LOGI(TAG, "强制升级：从 URL 下载固件: %s", firmware_url);
    s_ota_updating = true;
    board_extra_broadcast_event(BOARD_EVENT_OTA_START, NULL);
    ota_ps_suspend();   // 强制升级同样全程保持屏幕可见
    // 进度 UI 已含"正在升级"提示（圆形进度条下方），不再重复设置底部字幕
    display_show_ota_progress(0);

    esp_err_t err = perform_ota_update(firmware_url);
    if (err == ESP_OK) {
        s_ota_updating = false;
        board_extra_broadcast_event(BOARD_EVENT_OTA_DONE, NULL);
        ESP_LOGI(TAG, "OTA 升级成功，5 秒后重启...");
        display_show_ota_progress(100);
        display_show_ota_status("升级完成，正在重启", false);
        vTaskDelay(pdMS_TO_TICKS(5000));
        esp_restart();
        return ESP_OK;  // 不会执行到这里
    }

    s_ota_updating = false;
    s_ota_failed = true;
    board_extra_broadcast_event(BOARD_EVENT_OTA_DONE, NULL);
    ESP_LOGE(TAG, "OTA 升级失败: %s", esp_err_to_name(err));
    display_show_ota_status("升级失败，继续使用当前版本", true);
    vTaskDelay(pdMS_TO_TICKS(4000));
    display_clear_ota_progress();
    ota_ps_resume();
    const esp_partition_t *running = esp_ota_get_running_partition();
    if (running) {
        esp_ota_set_boot_partition(running);
    }
    return err;
}

bool ota_is_updating(void)
{
    return s_ota_updating;
}

bool ota_update_failed(void)
{
    return s_ota_failed;
}
