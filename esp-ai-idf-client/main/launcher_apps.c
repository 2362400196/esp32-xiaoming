/**
 * launcher_apps.c - 桌面动态应用入口（读 /sdcard/apps/registry.json）
 *
 * 设计取舍：
 *  - 只在桌面打开前读一次（几 KB 的小文件），不做文件监听/缓存失效逻辑。
 *    SD 卡读一次约几十毫秒，比"装完要重启才生效"的体验好得多。
 *  - 解析失败一律清空而不是保留上次结果：注册表被写坏时桌面上少一格，
 *    好过显示一个点进去必崩的幽灵入口。
 *  - 名字按码点截断到 4 个字：格子宽 72px、字体 16px，再多会顶出格子。
 */
#include "launcher_apps.h"
#include "launcher.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "cJSON.h"
#include "sdcard.h"
#include "esp_heap_caps.h"
#include "esp_log.h"

#define TAG "launcher_apps"

#define REGISTRY_SD      "/sdcard/apps/registry.json"
#define REGISTRY_SPIFFS  "/spiffs/apps/registry.json"
#define REGISTRY_MAX_BYTES 8192

static launcher_app_t s_apps[LAUNCHER_MAX_APPS];
static int s_count = 0;

/* UTF-8 截断到最多 max_cp 个码点，保证不会把一个多字节字符切一半 */
static void utf8_truncate(char *dst, size_t dst_size, const char *src, int max_cp)
{
    if (dst_size == 0) return;
    size_t src_len = strlen(src);
    size_t o = 0;
    int cp = 0;
    for (size_t i = 0; i < src_len && cp < max_cp; ) {
        unsigned char c = (unsigned char)src[i];
        size_t len = 1;
        if ((c & 0x80) == 0x00)      len = 1;
        else if ((c & 0xE0) == 0xC0) len = 2;
        else if ((c & 0xF0) == 0xE0) len = 3;
        else if ((c & 0xF8) == 0xF0) len = 4;
        else len = 1;                       /* 非法首字节，原样占一个字节 */
        if (i + len > src_len) len = src_len - i;
        if (o + len >= dst_size) break;
        memcpy(dst + o, src + i, len);
        o += len;
        i += len;
        cp++;
    }
    dst[o] = '\0';
}

/* 应用存储根：有卡用卡，没卡用内置 SPIFFS。
   注册表里存的是根相对路径（/apps/<slug>/main.lua），
   这样同一份注册表在"有卡/没卡"两种机器上都能用。 */
static const char *app_storage_root(void)
{
    return sdcard_is_mounted() ? "/sdcard" : "/spiffs";
}

/* 把注册表里的路径解析成真实路径：剥掉旧根（/sdcard 或 /spiffs），
   按当前根重拼。带旧根的绝对路径（升级前写进去的）同样能用。 */
static void resolve_app_path(const char *in, char *out, size_t out_size)
{
    if (out_size == 0) return;
    if (in == NULL || in[0] == '\0') {
        out[0] = '\0';
        return;
    }
    const char *rest = in;
    if (strncmp(in, "/sdcard", 7) == 0) {
        rest = in + 7;
    } else if (strncmp(in, "/spiffs", 7) == 0) {
        rest = in + 7;
    }
    if (rest[0] == '\0') rest = "/";

    const char *root = app_storage_root();
    if (rest[0] == '/') {
        snprintf(out, out_size, "%s%s", root, rest);
    } else {
        snprintf(out, out_size, "%s/%s", root, rest);
    }
}

/* 读注册表原文，返回字节数，-1 表示两个位置都没有 */
static int read_registry(char *buf, size_t cap)
{
    /* 先读当前根，再读另一个位置：换卡后两份注册表可能都存在，
       以当前根的为准，避免"拔了卡还在用卡里的旧表"。 */
    const char *first = sdcard_is_mounted() ? REGISTRY_SD : REGISTRY_SPIFFS;
    const char *second = sdcard_is_mounted() ? REGISTRY_SPIFFS : REGISTRY_SD;
    const char *paths[] = { first, second };
    for (size_t i = 0; i < sizeof(paths) / sizeof(paths[0]); i++) {
        FILE *f = fopen(paths[i], "rb");
        if (f == NULL) continue;
        size_t n = fread(buf, 1, cap - 1, f);
        fclose(f);
        buf[n] = '\0';
        ESP_LOGI(TAG, "读取注册表 %s：%u 字节", paths[i], (unsigned)n);
        return (int)n;
    }
    return -1;
}

static void copy_field(char *dst, size_t dst_size, const cJSON *obj, const char *key)
{
    const cJSON *item = cJSON_GetObjectItemCaseSensitive(obj, key);
    if (cJSON_IsString(item) && item->valuestring != NULL) {
        strncpy(dst, item->valuestring, dst_size - 1);
        dst[dst_size - 1] = '\0';
    } else {
        dst[0] = '\0';
    }
}

#define APP_ICON_W 56
#define APP_ICON_H 56
#define APP_ICON_BYTES ((size_t)APP_ICON_W * APP_ICON_H * 3)   /* RGB565 + A8 */

/* 把 icon.bin 读进 PSRAM。失败返回 NULL（桌面退回首字占位，不影响进入）。 */
static uint8_t *load_icon_pixels(const char *path)
{
    if (path == NULL || path[0] == '\0') return NULL;
    FILE *f = fopen(path, "rb");
    if (f == NULL) return NULL;
    uint8_t *px = (uint8_t *)heap_caps_malloc(APP_ICON_BYTES,
                                              MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (px == NULL) px = (uint8_t *)malloc(APP_ICON_BYTES);
    if (px == NULL) {
        fclose(f);
        ESP_LOGW(TAG, "图标内存不足: %s", path);
        return NULL;
    }
    size_t got = fread(px, 1, APP_ICON_BYTES, f);
    fclose(f);
    if (got != APP_ICON_BYTES) {
        free(px);
        ESP_LOGW(TAG, "图标尺寸不符（%u/%u 字节）: %s",
                 (unsigned)got, (unsigned)APP_ICON_BYTES, path);
        return NULL;
    }
    return px;
}

/* 释放上一轮预加载的图标，避免每次开菜单都漏 9 张图的 PSRAM */
static void free_icons(void)
{
    for (int i = 0; i < s_count; i++) {
        if (s_apps[i].icon_px != NULL) {
            free(s_apps[i].icon_px);
            s_apps[i].icon_px = NULL;
        }
        s_apps[i].icon_w = 0;
        s_apps[i].icon_h = 0;
    }
}

void launcher_apps_reload(void)
{
    free_icons();
    s_count = 0;

    char *buf = (char *)malloc(REGISTRY_MAX_BYTES);
    if (buf == NULL) {
        ESP_LOGW(TAG, "内存不足，跳过注册表");
        return;
    }
    int n = read_registry(buf, REGISTRY_MAX_BYTES);
    if (n <= 0) {
        free(buf);
        return;                            /* 没有注册表：纯内置桌面 */
    }

    cJSON *root = cJSON_Parse(buf);
    free(buf);
    if (root == NULL) {
        ESP_LOGW(TAG, "注册表 JSON 非法，按无动态应用处理");
        return;
    }

    const cJSON *apps = cJSON_GetObjectItemCaseSensitive(root, "apps");
    if (!cJSON_IsArray(apps)) {
        ESP_LOGW(TAG, "注册表缺少 apps 数组");
        cJSON_Delete(root);
        return;
    }

    const cJSON *it = NULL;
    cJSON_ArrayForEach(it, apps) {
        if (s_count >= LAUNCHER_MAX_APPS) {
            ESP_LOGW(TAG, "动态应用超过上限 %d，其余忽略", LAUNCHER_MAX_APPS);
            break;
        }
        if (!cJSON_IsObject(it)) continue;

        launcher_app_t *app = &s_apps[s_count];
        memset(app, 0, sizeof(*app));
        copy_field(app->id, sizeof(app->id), it, "id");

        /* script/icon 在注册表里是根相对路径，这里解析成当前存储根下的真实路径。
           解析失败（超长）按缺失处理，别把没解析的字符串丢给 fopen。 */
        char raw_path[sizeof(app->script)];
        copy_field(raw_path, sizeof(raw_path), it, "script");
        resolve_app_path(raw_path, app->script, sizeof(app->script));
        copy_field(raw_path, sizeof(raw_path), it, "icon");
        resolve_app_path(raw_path, app->icon, sizeof(app->icon));

        /* 没有 script 的条目点了必然崩，直接跳过 */
        if (app->script[0] == '\0') {
            ESP_LOGW(TAG, "条目缺少 script，跳过");
            continue;
        }
        if (app->id[0] == '\0') {
            strncpy(app->id, "app", sizeof(app->id) - 1);
        }

        char raw_name[sizeof(app->name)];
        copy_field(raw_name, sizeof(raw_name), it, "name");
        if (raw_name[0] == '\0') {
            strncpy(raw_name, app->id, sizeof(raw_name) - 1);
            raw_name[sizeof(raw_name) - 1] = '\0';
        }
        utf8_truncate(app->name, sizeof(app->name), raw_name, 4);

        /* 图标在这里一次读进内存：桌面建格阶段不再碰文件系统 */
        app->icon_px = load_icon_pixels(app->icon);
        if (app->icon_px != NULL) {
            app->icon_w = APP_ICON_W;
            app->icon_h = APP_ICON_H;
        }

        ESP_LOGI(TAG, "动态应用[%d] %s -> %s%s", s_count, app->name, app->script,
                 app->icon_px ? "（含图标）" : "");
        s_count++;
    }

    cJSON_Delete(root);
}

int launcher_apps_count(void)
{
    return s_count;
}

const launcher_app_t *launcher_apps_at(int i)
{
    if (i < 0 || i >= s_count) return NULL;
    return &s_apps[i];
}

int launcher_apps_total_cells(void)
{
    return (int)LAUNCHER_CHOICE_COUNT + s_count;
}
