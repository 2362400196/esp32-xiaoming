/**
 * ui_wallpaper.c - 系统壁纸实现
 *
 * 两条路径：
 *   1) 渐变预设：零内存、零解码，只是给对象设 bg_color + bg_grad_color。
 *   2) 图片壁纸：服务端（/wallpaper 页面）上传原图 → 服务端按设备屏幕尺寸
 *      cover 裁剪并转 RGB565 小端裸像素 → 设备拉到 PSRAM → lv_image 直接显示。
 *      设备端不碰任何图片解码格式，固件体积零增长（只多 cJSON 解析）。
 *
 * 图片放在 lv_scr_act() 最底层。黑色 scrim（18%）直接烘进像素
 * （bake_scrim，c×(255-46)/255）：曾经是独立的全屏半透明 lv_obj，
 * 每个脏区都要多一次 alpha 混合，launcher 滑动/选中这类高频重绘掉帧。
 * 烘焙后视觉逐像素等价，每帧少渲染一整层；各页面容器此时把背景设透明。
 */
#include "ui_wallpaper.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>

#include "cJSON.h"
#include "config.h"
#include "eeui_port.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "gif_downloader.h"
#include "nvs.h"
#include "sdcard.h"
#include "ui_theme.h"

static const char *TAG = "wallpaper";

#define WALL_NVS_NS    "esp-ai-kv"
#define WALL_NVS_KEY   "wall"     /* u8  ：渐变预设下标 */
#define WALL_NVS_IMG   "wimg"     /* str ：选中的图片壁纸 id（空 = 用预设） */

#define WALL_SCRIM_OPA 46         /* 图片上盖的黑色遮罩不透明度（0~255） */
#define WALL_CACHE_DIR "/sdcard/wall"

/* ────────────── 渐变预设 ────────────── */

/* id 0 是"跟随主题"，其余为固定渐变。深色壁纸排在前面（默认设备是深色主题）。 */
static const ui_wallpaper_t s_walls[] = {
    {"跟随主题", 0,         0,         true,  false},
    {"深空",     0x0E1620,  0x1B2A36,  false, false},
    {"极夜蓝",   0x0A1220,  0x1D3A5C,  false, false},
    {"薄荷夜",   0x07211F,  0x134740,  false, false},
    {"暖霞",     0x2A1424,  0x5C2A3A,  false, false},
    {"墨玉",     0x000000,  0x14181C,  false, false},
    {"冰川",     0xE8F0F4,  0xC3D4DC,  false, true},
};
static const int s_preset_count = (int)(sizeof(s_walls) / sizeof(s_walls[0]));

/* ────────────── 服务端壁纸 ────────────── */

typedef struct {
    char id[24];
    char name[28];
    int  w, h;
} wall_img_t;

static wall_img_t s_imgs[UI_WALL_IMG_MAX];
static int s_img_count = 0;
static bool s_list_loaded = false;

static volatile int s_ver = 0;              /* 列表/图片变化计数，设置页用它重建 */

/* 当前选择 */
static int  s_preset = 0;                   /* 选中的预设下标 */
static bool s_use_image = false;            /* 选的是图片壁纸 */
static char s_img_id[24] = {0};             /* 选中的图片 id */

/* 已加载的像素（PSRAM）+ 背景层 */
static uint8_t *s_pixels = NULL;
static int s_pix_w = 0, s_pix_h = 0;
static lv_image_dsc_t s_dsc;
static lv_obj_t *s_bg = NULL;

static TaskHandle_t s_sync_task = NULL;
static volatile bool s_fetching = false;
static int64_t s_last_sync_ms = 0;

/* ────────────── 内部工具 ────────────── */

static void wall_cache_path(char *out, size_t n, const char *id, int w, int h)
{
    /* _b 后缀 = 遮罩已烘进像素的缓存。黑色遮罩原本是独立的全屏半透明 lv_obj：
       每个脏区都要多一次全幅 alpha 混合，launcher 滑动/选中渐变这类高频重绘
       直接掉帧。烘焙进像素后视觉完全一致（c×(255-46)/255，与半透明叠加同式），
       每帧少渲染一整层。 */
    snprintf(out, n, WALL_CACHE_DIR "/%s_%dx%d_b.bin", id, w, h);
}

/* 旧版（未烘焙）缓存路径：读到后现烘并转存新格式，避免重新下载 */
static void wall_cache_path_raw(char *out, size_t n, const char *id, int w, int h)
{
    snprintf(out, n, WALL_CACHE_DIR "/%s_%dx%d.bin", id, w, h);
}

/** 当前屏幕分辨率（必须在 LVGL 锁内调用） */
static void wall_screen_size(int *w, int *h)
{
    lv_display_t *d = lv_display_get_default();
    *w = d ? (int)lv_display_get_horizontal_resolution(d) : 240;
    *h = d ? (int)lv_display_get_vertical_resolution(d) : 240;
}

static int img_index_of(const char *id)
{
    if (!id || !id[0]) return -1;
    for (int i = 0; i < s_img_count; i++) {
        if (strcmp(s_imgs[i].id, id) == 0) return i;
    }
    return -1;
}

/** 把黑色遮罩烘进 RGB565(小端)像素：c' = c×(255-OPA)/255（带舍入），
    与 lv_obj 半透明黑色叠加逐像素等价。在同步任务里跑一次，之后每帧白赚。 */
static void bake_scrim(uint8_t *pixels, int w, int h)
{
#if WALL_SCRIM_OPA > 0
    const uint32_t keep = 255 - WALL_SCRIM_OPA;
    size_t n = (size_t)w * h;
    uint16_t *p = (uint16_t *)(void *)pixels;
    for (size_t i = 0; i < n; i++) {
        uint16_t v = p[i];
        uint32_t r = (((v >> 11) & 0x1F) * keep + 127) / 255;
        uint32_t g = (((v >> 5) & 0x3F) * keep + 127) / 255;
        uint32_t b = ((v & 0x1F) * keep + 127) / 255;
        p[i] = (uint16_t)((r << 11) | (g << 5) | b);
    }
#endif
}

/* ────────────── 背景层 ────────────── */

/** 建立（或复用）底层背景图。须在 LVGL 锁内调用。
    【遮罩已废弃】黑色遮罩烘进了像素（bake_scrim），不再有全屏半透明层——
    它让每个脏区多一次 alpha 混合，launcher 高频重绘掉帧。 */
static void ensure_bg_layer(int w, int h)
{
    if (s_bg && !lv_obj_is_valid(s_bg)) s_bg = NULL;

    if (!s_bg) {
        s_bg = lv_image_create(lv_scr_act());
        lv_obj_remove_style_all(s_bg);
        lv_obj_set_pos(s_bg, 0, 0);
        lv_obj_clear_flag(s_bg, LV_OBJ_FLAG_SCROLLABLE | LV_OBJ_FLAG_CLICKABLE);
        lv_obj_add_flag(s_bg, LV_OBJ_FLAG_IGNORE_LAYOUT);
        lv_obj_add_flag(s_bg, LV_OBJ_FLAG_HIDDEN);
    }
    lv_obj_set_size(s_bg, w, h);
    /* 层级必须钉死：0 = 背景图。之后创建的页面容器自然在它之上。
       页面会反复重建（clear_page + 新建），新建的追加在末尾，所以把
       背景固定在第 0 位即可，不用每次重排。 */
    if (lv_obj_get_index(s_bg) != 0) lv_obj_move_to_index(s_bg, 0);
}

static void show_bg_layer(void)
{
    if (!s_bg || !s_pixels) return;
    if (!lv_obj_is_valid(s_bg)) { s_bg = NULL; return; }

    memset(&s_dsc, 0, sizeof(s_dsc));
    s_dsc.header.magic = LV_IMAGE_HEADER_MAGIC;
    s_dsc.header.cf = LV_COLOR_FORMAT_RGB565;
    s_dsc.header.w = (uint32_t)s_pix_w;
    s_dsc.header.h = (uint32_t)s_pix_h;
    s_dsc.header.stride = (uint32_t)(s_pix_w * 2);
    s_dsc.data_size = (uint32_t)(s_pix_w * s_pix_h * 2);
    s_dsc.data = s_pixels;

    lv_image_set_src(s_bg, &s_dsc);
    lv_obj_set_size(s_bg, s_pix_w, s_pix_h);
    lv_obj_clear_flag(s_bg, LV_OBJ_FLAG_HIDDEN);
    if (lv_obj_get_index(s_bg) != 0) lv_obj_move_to_index(s_bg, 0);

    lv_obj_invalidate(lv_scr_act());
}

static void hide_bg_layer(void)
{
    if (s_bg && lv_obj_is_valid(s_bg) && !lv_obj_has_flag(s_bg, LV_OBJ_FLAG_HIDDEN)) {
        lv_obj_add_flag(s_bg, LV_OBJ_FLAG_HIDDEN);
    }
}

/* ────────────── 像素加载（任务内，不持 LVGL 锁） ────────────── */

static void save_to_cache(const char *id, int w, int h, const uint8_t *data);  // 前向声明：旧缓存烘焙转存用

static uint8_t *load_from_cache(const char *id, int w, int h)
{
    if (!sdcard_is_mounted()) return NULL;
    char path[80];
    wall_cache_path(path, sizeof(path), id, w, h);
    FILE *f = fopen(path, "rb");
    bool baked = (f != NULL);
    if (!f) {
        /* 旧版缓存是未烘焙的裸像素：读到后现烘，再转存新格式 */
        wall_cache_path_raw(path, sizeof(path), id, w, h);
        f = fopen(path, "rb");
    }
    if (!f) return NULL;
    long size = (long)w * h * 2;
    uint8_t *buf = (uint8_t *)heap_caps_malloc((size_t)size, MALLOC_CAP_SPIRAM);
    if (!buf) { fclose(f); return NULL; }
    size_t rd = fread(buf, 1, (size_t)size, f);
    fclose(f);
    if ((long)rd != size) {
        heap_caps_free(buf);
        return NULL;
    }
    if (!baked) {
        bake_scrim(buf, w, h);
        save_to_cache(id, w, h, buf);
        ESP_LOGI(TAG, "壁纸 %s 旧缓存已烘焙转存", id);
    }
    ESP_LOGI(TAG, "壁纸 %s 命中 SD 缓存 (%d KB)", id, (int)(size / 1024));
    return buf;
}

static void save_to_cache(const char *id, int w, int h, const uint8_t *data)
{
    if (!sdcard_is_mounted()) return;      /* SPIFFS 写太慢，无卡就不缓存 */
    mkdir(WALL_CACHE_DIR, 0755);
    char path[80];
    wall_cache_path(path, sizeof(path), id, w, h);
    FILE *f = fopen(path, "wb");
    if (!f) return;
    size_t size = (size_t)w * h * 2;
    size_t wr = fwrite(data, 1, size, f);
    fclose(f);
    if (wr == size) ESP_LOGI(TAG, "壁纸 %s 已写入 SD 缓存", id);
}

/** 取一张壁纸的像素：SD 缓存优先，否则 HTTP 下载。返回 PSRAM 缓冲。 */
static uint8_t *fetch_pixels(const char *id, int w, int h)
{
    uint8_t *buf = load_from_cache(id, w, h);
    if (buf) return buf;

    const char *base = websocket_get_http_base();
    if (!base || !base[0]) {
        /* 开机阶段先走缓存路径，此时网络还没通是正常的，等建连后再补下载 */
        ESP_LOGD(TAG, "服务端地址未就绪，暂不下载壁纸");
        return NULL;
    }
    char url[200];
    snprintf(url, sizeof(url), "%s/sdk/wallpaper/%s.bin?w=%d&h=%d", base, id, w, h);

    size_t got = 0;
    int64_t t0 = esp_timer_get_time();
    uint8_t *raw = gif_downloader_fetch_url(url, &got);
    if (!raw) {
        ESP_LOGW(TAG, "壁纸下载失败: %s", url);
        return NULL;
    }
    size_t want = (size_t)w * h * 2;
    if (got != want) {
        ESP_LOGW(TAG, "壁纸大小不符: 收到 %d，期望 %d（服务端尺寸与屏幕不一致？）",
                 (int)got, (int)want);
        free(raw);
        return NULL;
    }
    ESP_LOGI(TAG, "壁纸 %s 下载完成 %d KB，用时 %dms", id, (int)(got / 1024),
             (int)((esp_timer_get_time() - t0) / 1000));
    bake_scrim(raw, w, h);          /* 下载的裸像素先烘遮罩再入缓存 */
    save_to_cache(id, w, h, raw);
    return raw;
}

/** 把像素装进背景层（切图时释放旧的） */
static void install_pixels(uint8_t *pixels, int w, int h)
{
    if (!eeui_port_lvgl_lock(2000)) {
        ESP_LOGW(TAG, "拿不到 LVGL 锁，壁纸像素丢弃");
        heap_caps_free(pixels);
        return;
    }
    uint8_t *old = s_pixels;
    s_pixels = pixels;
    s_pix_w = w;
    s_pix_h = h;
    if (pixels) {
        /* 像素可能在页面还没建背景层时就到位（开机缓存命中），这里补建一次，
           否则 show 找不到对象，而 s_pixels 已非空，后续不会再触发显示 */
        if (!s_bg || !lv_obj_is_valid(s_bg)) ensure_bg_layer(s_pix_w, s_pix_h);
        show_bg_layer();
    } else {
        hide_bg_layer();
    }
    lv_obj_invalidate(lv_scr_act());
    eeui_port_lvgl_unlock();

    if (old) heap_caps_free(old);
    s_ver++;
}

/* ────────────── 同步任务 ────────────── */

/** 拉一次壁纸清单，返回条数；失败返回 -1 */
static int fetch_list(int w, int h)
{
    const char *base = websocket_get_http_base();
    if (!base || !base[0]) return -1;

    char url[160];
    snprintf(url, sizeof(url), "%s/sdk/wallpapers?w=%d&h=%d", base, w, h);

    size_t len = 0;
    uint8_t *json = gif_downloader_fetch_url(url, &len);
    if (!json) {
        ESP_LOGW(TAG, "壁纸清单获取失败: %s", url);
        return -1;
    }

    wall_img_t tmp[UI_WALL_IMG_MAX];
    int n = 0;
    cJSON *root = cJSON_Parse((const char *)json);
    free(json);
    if (!root) {
        ESP_LOGW(TAG, "壁纸清单 JSON 解析失败");
        return -1;
    }

    cJSON *data = cJSON_GetObjectItem(root, "data");
    cJSON *items = data ? cJSON_GetObjectItem(data, "items") : NULL;
    cJSON *it = NULL;
    cJSON_ArrayForEach(it, items) {
        if (n >= UI_WALL_IMG_MAX) break;
        cJSON *jid = cJSON_GetObjectItem(it, "id");
        cJSON *jname = cJSON_GetObjectItem(it, "name");
        if (!cJSON_IsString(jid) || !jid->valuestring) continue;
        memset(&tmp[n], 0, sizeof(tmp[n]));
        strncpy(tmp[n].id, jid->valuestring, sizeof(tmp[n].id) - 1);
        if (cJSON_IsString(jname) && jname->valuestring && jname->valuestring[0]) {
            strncpy(tmp[n].name, jname->valuestring, sizeof(tmp[n].name) - 1);
        } else {
            snprintf(tmp[n].name, sizeof(tmp[n].name), "壁纸%d", n + 1);
        }
        /* name 可能是多字节 UTF-8，截断时别把汉字劈成两半 */
        for (char *p = tmp[n].name; *p; ) {
            unsigned char c = (unsigned char)*p;
            int step = (c < 0x80) ? 1 : (c < 0xE0) ? 2 : (c < 0xF0) ? 3 : 4;
            if (p + step > tmp[n].name + sizeof(tmp[n].name) - 1) { *p = '\0'; break; }
            p += step;
        }
        tmp[n].w = w;
        tmp[n].h = h;
        n++;
    }
    cJSON_Delete(root);

    memcpy(s_imgs, tmp, sizeof(wall_img_t) * (size_t)n);
    s_img_count = n;
    s_list_loaded = true;
    s_ver++;
    ESP_LOGI(TAG, "壁纸清单: %d 张（%dx%d）", n, w, h);
    return n;
}

/** 确保当前选中的图片已有像素（已就绪则跳过） */
static void ensure_current_image(void)
{
    if (!s_use_image || !s_img_id[0]) return;
    if (s_pixels) return;
    if (s_fetching) return;

    s_fetching = true;
    int w, h;
    if (eeui_port_lvgl_lock(1000)) {
        wall_screen_size(&w, &h);
        eeui_port_lvgl_unlock();
    } else {
        w = 240; h = 240;
    }
    uint8_t *px = fetch_pixels(s_img_id, w, h);
    s_fetching = false;
    if (px) install_pixels(px, w, h);
}

static void wall_sync_task(void *arg)
{
    (void)arg;

    /* 1) 先等 SD 卡挂载（sdcard_init 排在启动流程靠后）。SD 缓存命中时不需要
       网络就能出图，开机第一屏就该有壁纸，不能因为等 WebSocket 建连而延后。 */
    for (int i = 0; i < 100; i++) {          /* 最多 10 秒 */
        if (sdcard_is_mounted()) break;
        vTaskDelay(pdMS_TO_TICKS(100));
    }

    int w, h;
    if (eeui_port_lvgl_lock(1000)) {
        wall_screen_size(&w, &h);
        eeui_port_lvgl_unlock();
    } else {
        w = 240; h = 240;
    }

    /* 缓存优先：命中就直接装进背景层（此路径不碰网络） */
    ensure_current_image();

    /* 2) 等 WebSocket 建连（http base 就绪），缓存没命中时才有意义 */
    for (int i = 0; i < 240; i++) {
        const char *base = websocket_get_http_base();
        if (base && base[0]) break;
        vTaskDelay(pdMS_TO_TICKS(500));
    }

    /* 3) 像素仍未到位（首次开机 / 缓存失效）→ 补下载 */
    ensure_current_image();

    /* 拉清单（3 次机会，弱网下开机可能还没通） */
    for (int attempt = 0; attempt < 3; attempt++) {
        if (fetch_list(w, h) >= 0) break;
        vTaskDelay(pdMS_TO_TICKS(4000));
    }

    /* 选中的图片在列表里找不到（服务端删了）→ 回落预设，避免设置页显示空白 */
    if (s_use_image && s_list_loaded && img_index_of(s_img_id) < 0) {
        ESP_LOGW(TAG, "选中的壁纸 %s 已不在服务端清单，回落到渐变壁纸", s_img_id);
        s_use_image = false;
        s_img_id[0] = '\0';
        nvs_handle_t hd;
        if (nvs_open(WALL_NVS_NS, NVS_READWRITE, &hd) == ESP_OK) {
            nvs_set_str(hd, WALL_NVS_IMG, "");
            nvs_commit(hd);
            nvs_close(hd);
        }
        install_pixels(NULL, 0, 0);
        s_ver++;
    }

    s_ver++;
    s_last_sync_ms = esp_timer_get_time() / 1000;
    s_sync_task = NULL;
    ESP_LOGI(TAG, "壁纸同步任务结束（栈余量 %u）",
             (unsigned)uxTaskGetStackHighWaterMark(NULL));
    vTaskDelete(NULL);
}

void ui_wallpaper_sync_start(void)
{
    if (s_sync_task) return;
    /* 5 秒内不重复起：用户可能在菜单和设置之间来回切，每次都拉清单没必要 */
    int64_t now = esp_timer_get_time() / 1000;
    if (s_last_sync_ms > 0 && now - s_last_sync_ms < 5000) return;
    s_last_sync_ms = now;
    if (xTaskCreate(wall_sync_task, "wall_sync", 6144, NULL, 2, &s_sync_task) != pdPASS) {
        s_sync_task = NULL;
        ESP_LOGW(TAG, "壁纸同步任务创建失败");
    }
}

/* ────────────── 对外接口 ────────────── */

int ui_wallpaper_preset_count(void)
{
    return s_preset_count;
}

int ui_wallpaper_count(void)
{
    return s_preset_count + s_img_count;
}

int ui_wallpaper_ver(void)
{
    return s_ver;
}

bool ui_wallpaper_image_active(void)
{
    return s_use_image && s_pixels != NULL;
}

int ui_wallpaper_current(void)
{
    if (s_use_image) {
        int i = img_index_of(s_img_id);
        if (i >= 0) return s_preset_count + i;
        if (s_img_count > 0) return s_preset_count;   /* 列表还没回来，先停在第一张 */
    }
    return s_preset;
}

const ui_wallpaper_t *ui_wallpaper_of(int idx)
{
    if (idx < 0 || idx >= s_preset_count) return NULL;
    return &s_walls[idx];
}

bool ui_wallpaper_is_image_at(int idx)
{
    return idx >= s_preset_count && idx < ui_wallpaper_count();
}

const char *ui_wallpaper_name(int idx)
{
    if (idx < 0) return "";
    if (idx < s_preset_count) return s_walls[idx].name;
    int i = idx - s_preset_count;
    if (i >= 0 && i < s_img_count) return s_imgs[i].name;
    return "壁纸";
}

static void wall_save_nvs(void)
{
    nvs_handle_t h;
    if (nvs_open(WALL_NVS_NS, NVS_READWRITE, &h) != ESP_OK) return;
    nvs_set_u8(h, WALL_NVS_KEY, (uint8_t)(s_preset < 0 ? 0 : s_preset));
    nvs_set_str(h, WALL_NVS_IMG, s_use_image ? s_img_id : "");
    esp_err_t err = nvs_commit(h);
    if (err != ESP_OK) ESP_LOGW(TAG, "壁纸保存失败: %s", esp_err_to_name(err));
    nvs_close(h);
}

void ui_wallpaper_init(void)
{
    s_preset = 0;
    s_use_image = false;
    s_img_id[0] = '\0';

    nvs_handle_t h;
    if (nvs_open(WALL_NVS_NS, NVS_READONLY, &h) != ESP_OK) {
        ESP_LOGE(TAG, "壁纸配置读取失败（NVS 命名空间 %s 打不开），按跟随主题处理", WALL_NVS_NS);
        return;
    }

    uint8_t v = 0;
    if (nvs_get_u8(h, WALL_NVS_KEY, &v) == ESP_OK && v < s_preset_count) {
        s_preset = (int)v;
    }
    size_t len = sizeof(s_img_id);
    if (nvs_get_str(h, WALL_NVS_IMG, s_img_id, &len) == ESP_OK && s_img_id[0]) {
        s_use_image = true;
    } else {
        s_img_id[0] = '\0';
    }
    nvs_close(h);

    if (s_use_image) ESP_LOGI(TAG, "壁纸配置: 图片模式 id=%s", s_img_id);
    else ESP_LOGI(TAG, "壁纸配置: 预设 %s (%d)", s_walls[s_preset].name, s_preset);
}

void ui_wallpaper_set(int idx)
{
    if (idx < 0 || idx >= ui_wallpaper_count()) return;

    if (idx < s_preset_count) {
        if (!s_use_image && idx == s_preset) return;
        s_preset = idx;
        s_use_image = false;
        s_img_id[0] = '\0';
        ESP_LOGI(TAG, "切换壁纸: %s", s_walls[idx].name);
        wall_save_nvs();
        install_pixels(NULL, 0, 0);
        return;
    }

    int i = idx - s_preset_count;
    if (i < 0 || i >= s_img_count) return;
    if (s_use_image && strcmp(s_img_id, s_imgs[i].id) == 0 && s_pixels) return;

    strncpy(s_img_id, s_imgs[i].id, sizeof(s_img_id) - 1);
    s_img_id[sizeof(s_img_id) - 1] = '\0';
    s_use_image = true;
    ESP_LOGI(TAG, "切换壁纸: 图片 %s (%s)", s_imgs[i].name, s_img_id);
    wall_save_nvs();

    /* 像素没就绪：先落一次透明（露出主题底色），再由短任务拉图 */
    if (!s_pixels) install_pixels(NULL, 0, 0);

    ui_wallpaper_sync_start();
    s_ver++;
}

uint32_t ui_wallpaper_base_color(void)
{
    if (s_use_image) return 0x0E1620;
    const ui_wallpaper_t *w = &s_walls[s_preset];
    if (w->follow_theme) return ui_theme_palette()->bg;
    return w->top;
}

void ui_wallpaper_apply(lv_obj_t *obj)
{
    if (!obj) return;

    if (s_use_image) {
        /* 图片由底层 lv_image 画，容器必须透明透出它。
           这里判断「选了图片」而不是「像素已就绪」：开机时像素还在读卡/下载，
           若此时给容器铺一层不透明底色，等像素到位后底层图会被容器整个盖住，
           必须重建页面（进设置再返回）才看得到——这正是首次开机没壁纸的原因。 */
        if (obj == lv_scr_act()) {
            /* 屏幕本体留着深色不透明底：像素没到位时否则会透出 LVGL 默认白底 */
            lv_obj_set_style_bg_color(obj, lv_color_hex(0x0E1620), 0);
            lv_obj_set_style_bg_grad_dir(obj, LV_GRAD_DIR_NONE, 0);
            lv_obj_set_style_bg_opa(obj, LV_OPA_COVER, 0);
        } else {
            lv_obj_set_style_bg_opa(obj, LV_OPA_TRANSP, 0);
        }
        if (eeui_port_lvgl_lock(200)) {
            int w, h;
            wall_screen_size(&w, &h);
            ensure_bg_layer(w, h);
            if (s_pixels) show_bg_layer();
            eeui_port_lvgl_unlock();
        }
        return;
    }

    if (eeui_port_lvgl_lock(200)) {
        hide_bg_layer();
        eeui_port_lvgl_unlock();
    }

    const ui_wallpaper_t *w = &s_walls[s_preset];
    uint32_t top, bottom;
    if (w->follow_theme) {
        /* 跟随主题：bg → track 的竖向渐变。原来是 bg → card_sel，
           而 card_sel 是淡蓝，暖乳白的底被拉成蓝紫，整屏发灰。 */
        const ui_palette_t *p = ui_theme_palette();
        top = p->bg;
        bottom = p->track;
    } else {
        top = w->top;
        bottom = w->bottom;
    }
    lv_obj_set_style_bg_color(obj, lv_color_hex(top), 0);
    lv_obj_set_style_bg_grad_color(obj, lv_color_hex(bottom), 0);
    lv_obj_set_style_bg_grad_dir(obj,
        (top == bottom) ? LV_GRAD_DIR_NONE : LV_GRAD_DIR_VER, 0);
    lv_obj_set_style_bg_opa(obj, LV_OPA_COVER, 0);
}
