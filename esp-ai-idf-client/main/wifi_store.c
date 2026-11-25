/**
 * wifi_store.c - WiFi 记录列表（NVS 持久化）
 *
 * 存储布局（namespace "wifi_list"）：
 *   n    : i32  记录条数（0..WIFI_STORE_MAX）
 *   s<i> : str  SSID
 *   p<i> : str  密码
 */
#include "wifi_store.h"

#include <stdio.h>
#include <string.h>

#include "esp_log.h"
#include "nvs.h"

static const char *TAG = "wifi_store";
#define NS_NAME "wifi_list"

static void key_of(char *buf, size_t len, char prefix, int idx)
{
    snprintf(buf, len, "%c%d", prefix, idx);
}

static int read_count(nvs_handle_t h)
{
    int32_t n = 0;
    if (nvs_get_i32(h, "n", &n) != ESP_OK) return 0;
    if (n < 0) n = 0;
    if (n > WIFI_STORE_MAX) n = WIFI_STORE_MAX;
    return (int)n;
}

static bool read_str(nvs_handle_t h, char prefix, int idx, char *out, size_t len)
{
    char key[8];
    key_of(key, sizeof(key), prefix, idx);
    size_t need = len;
    return nvs_get_str(h, key, out, &need) == ESP_OK;
}

void wifi_store_record(const char *ssid, const char *password)
{
    if (!ssid || !ssid[0]) return;
    if (!password) password = "";

    nvs_handle_t h;
    if (nvs_open(NS_NAME, NVS_READWRITE, &h) != ESP_OK) {
        ESP_LOGW(TAG, "打开 NVS 失败，跳过记录 %s", ssid);
        return;
    }

    int n = read_count(h);
    int found = -1;

    /* 1) 去重：同 SSID 只更新密码 */
    for (int i = 0; i < n; i++) {
        char s[33] = {0};
        if (read_str(h, 's', i, s, sizeof(s)) && strcmp(s, ssid) == 0) {
            found = i;
            break;
        }
    }

    /* 2) 新网络：满了就整体前移，丢掉最旧的一条 */
    if (found < 0) {
        if (n < WIFI_STORE_MAX) {
            found = n;
            n++;
        } else {
            for (int i = 1; i < WIFI_STORE_MAX; i++) {
                char s[33] = {0}, p[65] = {0};
                read_str(h, 's', i, s, sizeof(s));
                read_str(h, 'p', i, p, sizeof(p));
                char ks[8], kp[8];
                key_of(ks, sizeof(ks), 's', i - 1);
                key_of(kp, sizeof(kp), 'p', i - 1);
                nvs_set_str(h, ks, s);
                nvs_set_str(h, kp, p);
            }
            found = WIFI_STORE_MAX - 1;
        }
    }

    char ks[8], kp[8];
    key_of(ks, sizeof(ks), 's', found);
    key_of(kp, sizeof(kp), 'p', found);
    nvs_set_str(h, ks, ssid);
    nvs_set_str(h, kp, password);
    nvs_set_i32(h, "n", n);
    esp_err_t err = nvs_commit(h);
    nvs_close(h);

    ESP_LOGI(TAG, "记录 WiFi %s（第 %d 条，共 %d 条）%s",
             ssid, found + 1, n, err == ESP_OK ? "" : "（写入失败）");
}

int wifi_store_count(void)
{
    nvs_handle_t h;
    if (nvs_open(NS_NAME, NVS_READONLY, &h) != ESP_OK) return 0;
    int n = read_count(h);
    nvs_close(h);
    return n;
}

bool wifi_store_get(int idx, char *ssid, size_t ssid_len,
                    char *password, size_t pass_len)
{
    if (idx < 0 || ssid_len == 0) return false;
    nvs_handle_t h;
    if (nvs_open(NS_NAME, NVS_READONLY, &h) != ESP_OK) return false;

    bool ok = false;
    int n = read_count(h);
    if (idx < n) {
        ssid[0] = 0;
        if (password && pass_len) password[0] = 0;
        ok = read_str(h, 's', idx, ssid, ssid_len);
        if (ok && password && pass_len) read_str(h, 'p', idx, password, pass_len);
    }
    nvs_close(h);
    return ok;
}
