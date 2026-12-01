/**
 * settings_mode.c - 设置页
 *
 * 结构：
 *   设置（主页） ── WiFi 网络 ── 已记录网络列表（A 上 / B 下，BOOT 切换）
 *                └─ 关于     ── 版本 / 作者 / 抖音二维码（BOOT 放大，单独一页）
 *
 * 交互与功能菜单一致：A/B 移动，BOOT 短按确认，长按 BOOT 返回上一级，
 * 主页长按直接退出并回到功能选择菜单。
 *
 * WiFi 切换在独立任务里执行，UI 任务只轮询状态，不阻塞渲染；
 * 切换失败自动回退到切换前的网络，避免设备卡成离线。
 */
#include "settings_mode.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "board_compat.h"
#include "config.h"
#include "driver/gpio.h"
#include "eeui_port.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "nvs_flash.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "keys.h"
#include "lvgl.h"
#include "provisioning.h"
#include "ui_theme.h"
#include "ui_kit.h"
#include "ui_wallpaper.h"
#include "wifi_store.h"

static const char *TAG = "settings";

extern const lv_font_t font_puhui_16_4;
extern const lv_img_dsc_t about_qr;

/* 颜色统一走主题调色板（设置页可切换，见 ui_theme.c） */
#define SET_COLOR_BG      (ui_theme_palette()->bg)
#define SET_COLOR_CARD    (ui_theme_palette()->card)
#define SET_COLOR_SEL     (ui_theme_palette()->card_sel)
#define SET_COLOR_MINT    (ui_theme_palette()->accent)
#define SET_COLOR_TEXT    (ui_theme_palette()->text)
#define SET_COLOR_STRONG  (ui_theme_palette()->text_strong)
#define SET_COLOR_DIM     (ui_theme_palette()->dim)
#define SET_COLOR_BORDER  (ui_theme_palette()->border)
#define SET_COLOR_DANGER  (ui_theme_palette()->danger)
#define SET_COLOR_SUCCESS (ui_theme_palette()->success)
#define SET_COLOR_OVERLAY (ui_theme_palette()->overlay)

#define PAGE_MAIN   0
#define PAGE_WIFI   1
#define PAGE_ABOUT  2
#define PAGE_QR     3
#define PAGE_RESET  4   /* 恢复出厂设置确认页 */
#define PAGE_THEME  5   /* 主题配色选择页 */
#define PAGE_WALL   6   /* 壁纸选择页 */

static lv_obj_t *s_root = NULL;
static int s_page = PAGE_MAIN;
static int s_sel = 0;
static int s_scroll = 0;

static volatile int s_wifi_state = 0;   // 0 空闲 1 连接中 2 成功 3 失败
static char s_wifi_msg[80] = "";
static volatile bool s_wifi_busy = false;
static volatile bool s_active = false;  // 设置页在前台（按键归属判断用）

bool settings_mode_is_active(void)
{
    return s_active;
}

static bool go_back(void);   // 前向声明（confirm_selection 里用到）

static int wifi_item_count(void)
{
    int n = wifi_store_count();
    return n > 0 ? n : 1;   // 无记录时显示一行占位
}

static int page_item_count(void)
{
    switch (s_page) {
    case PAGE_MAIN:  return 6;   /* WiFi / 关于 / 主题配色 / 壁纸 / 恢复出厂 / 返回 */
    /* 网络列表 + 「连接新WiFi」 + 末行「返回」；无记录时用一行占位 */
    case PAGE_WIFI:  return wifi_item_count() + 2;
    case PAGE_ABOUT: return 4;   /* 版本 / 作者 / 二维码 / 返回 */
    case PAGE_QR:    return 1;   /* 预览页：BOOT 返回 */
    case PAGE_RESET: return 2;   /* 取消 / 确认恢复 */
    case PAGE_THEME: return 4;   /* 3 套主题 + 返回 */
    case PAGE_WALL:  return ui_wallpaper_count() + 1;  /* 壁纸预设 + 返回 */
    default:         return 0;
    }
}

// ==================== 绘制（统一版式：44px 头部 + 46px 行 + 6px 行距） ====================

#define ROW_H       UIK_ROW_H
#define ROW_GAP     UIK_ROW_GAP
#define ROW_STEP    UIK_ROW_STEP
#define LIST_TOP    UIK_BODY_Y
#define LIST_ROWS   UIK_LIST_ROWS

static lv_obj_t *make_obj(lv_obj_t *parent, int x, int y, int w, int h,
                          uint32_t color, int radius)
{
    lv_obj_t *o = lv_obj_create(parent);
    lv_obj_remove_style_all(o);
    lv_obj_set_pos(o, x, y);
    lv_obj_set_size(o, w, h);
    lv_obj_set_style_bg_color(o, lv_color_hex(color), 0);
    lv_obj_set_style_bg_opa(o, LV_OPA_COVER, 0);
    lv_obj_set_style_radius(o, radius, 0);
    lv_obj_clear_flag(o, LV_OBJ_FLAG_SCROLLABLE);
    return o;
}

static void clear_page(void)
{
    if (s_root && lv_obj_is_valid(s_root)) {
        lv_obj_delete(s_root);
    }
    s_root = NULL;
}

static const char *page_title(void)
{
    switch (s_page) {
    case PAGE_WIFI:  return "WiFi 网络";
    case PAGE_ABOUT: return "关于";
    case PAGE_QR:    return "抖音二维码";
    case PAGE_RESET: return "恢复出厂设置";
    case PAGE_THEME: return "主题配色";
    case PAGE_WALL:  return "壁纸";
    default:         return "设置";
    }
}

/** 头部右侧说明：只放极短的动词，长状态交给页脚，避免压住 22px 标题 */
static const char *page_hint(void)
{
    switch (s_page) {
    case PAGE_WIFI:  return "连接";
    case PAGE_MAIN:  return "进入";
    case PAGE_QR:    return "返回";
    case PAGE_RESET: return "确认";
    case PAGE_THEME: return "应用";
    case PAGE_WALL:  return "应用";
    default:         return "查看";
    }
}

/** 在指定纵坐标画一行 */
static lv_obj_t *add_row_at(int y, const char *mono, const char *title,
                            const char *value, bool selected, bool danger)
{
    return uik_row(s_root, UIK_MARGIN, y, UIK_CONTENT_W, ROW_H, mono, title, value,
                   danger ? UIK_ROW_DANGER
                          : (value == NULL ? UIK_ROW_ACTION : UIK_ROW_PLAIN),
                   selected);
}

static lv_obj_t *add_row(int visual_idx, const char *mono, const char *title,
                         const char *value, bool selected, bool danger)
{
    return add_row_at(LIST_TOP + visual_idx * ROW_STEP, mono, title, value,
                      selected, danger);
}

/** 行右值改色（已连接等语义状态用） */
static void row_value_color(lv_obj_t *row, uint32_t color)
{
    if (!row || !lv_obj_is_valid(row)) return;
    lv_obj_t *v = lv_obj_get_child(row, 3);
    if (v && lv_obj_is_valid(v)) lv_obj_set_style_text_color(v, lv_color_hex(color), 0);
}

/**
 * 「返回」行：与其它行完全同构 —— 左侧同样有 28x28 底板，里面画的是 ‹ 箭头。
 * 之前返回行没有底板，文本起点比别的行靠左 34px，一眼看出"不是一个风格"。
 */
static lv_obj_t *add_back_row(int visual_idx, const char *title, bool selected)
{
    return uik_row(s_root, UIK_MARGIN, LIST_TOP + visual_idx * ROW_STEP, UIK_CONTENT_W,
                   ROW_H, NULL, title, "", UIK_ROW_BACK, selected);
}

/** 行首插入 44x28 小样后，把主文本/右值右移，避免叠字（主题页/壁纸页共用） */
static void row_after_chip(lv_obj_t *row, uint32_t value_color)
{
    if (!row || !lv_obj_is_valid(row)) return;
    lv_obj_t *title = lv_obj_get_child(row, 2);
    if (title && lv_obj_is_valid(title)) {
        lv_obj_set_pos(title, 64, (ROW_H - 20) / 2);
        lv_obj_set_width(title, 88);
    }
    lv_obj_t *value = lv_obj_get_child(row, 3);
    if (value && lv_obj_is_valid(value)) {
        lv_obj_set_pos(value, UIK_CONTENT_W - 74, (ROW_H - 20) / 2);
        lv_obj_set_width(value, 64);
        lv_obj_set_style_text_color(value, lv_color_hex(value_color), 0);
    }
}

/**
 * 主题预览行：左侧 44x28 配色小样（底色 + 强调色 + 文本色三点），
 * 右侧主题名与「使用中」，选中态与普通行完全一致（焦点条 + 强调描边）。
 */
static void add_theme_row(int visual_idx, ui_theme_id_t id, bool selected, bool current)
{
    const ui_palette_t *cur = ui_theme_palette();
    const ui_palette_t *tp = ui_theme_palette_of(id);

    lv_obj_t *row = add_row_at(LIST_TOP + visual_idx * ROW_STEP, NULL,
                               ui_theme_name(id), current ? "使用中" : "",
                               selected, false);

    /* 预览小样：直接叠在行首，主文本随之后移 */
    lv_obj_t *chip = make_obj(row, 10, (ROW_H - 28) / 2, 44, 28, tp->bg, 9);
    lv_obj_set_style_border_width(chip, 1, 0);
    lv_obj_set_style_border_color(chip, lv_color_hex(tp->border), 0);
    make_obj(chip, 6, 11, 6, 6, tp->card, LV_RADIUS_CIRCLE);
    make_obj(chip, 17, 11, 6, 6, tp->accent, LV_RADIUS_CIRCLE);
    make_obj(chip, 28, 11, 6, 6, tp->text, LV_RADIUS_CIRCLE);

    row_after_chip(row, current ? cur->success : cur->dim);
}

/** 壁纸预览行：渐变项画竖向渐变小样，服务端图片项画「图」字标（同一尺寸，
    视觉上属于同一族），右侧「使用中」只跟随当前真正生效的那一项。 */
static void add_wall_row(int visual_idx, int id, bool selected, bool current)
{
    const ui_palette_t *cur = ui_theme_palette();
    const ui_wallpaper_t *w = ui_wallpaper_of(id);   /* 图片项返回 NULL */

    lv_obj_t *row = add_row_at(LIST_TOP + visual_idx * ROW_STEP, NULL,
                               ui_wallpaper_name(id), current ? "使用中" : "",
                               selected, false);

    lv_obj_t *chip;
    if (w) {
        uint32_t top = w->follow_theme ? cur->bg : w->top;
        uint32_t bottom = w->follow_theme ? cur->bg : w->bottom;
        chip = make_obj(row, 10, (ROW_H - 28) / 2, 44, 28, top, 9);
        lv_obj_set_style_bg_grad_color(chip, lv_color_hex(bottom), 0);
        lv_obj_set_style_bg_grad_dir(chip,
            (top == bottom) ? LV_GRAD_DIR_NONE : LV_GRAD_DIR_VER, 0);
    } else {
        chip = make_obj(row, 10, (ROW_H - 28) / 2, 44, 28, cur->track, 9);
        uik_label(chip, "图", selected ? cur->accent : cur->dim,
                  &font_puhui_16_4, 0, 4, 44, LV_TEXT_ALIGN_CENTER);
    }
    lv_obj_set_style_border_width(chip, 1, 0);
    lv_obj_set_style_border_color(chip, lv_color_hex(cur->border), 0);

    row_after_chip(row, current ? cur->success : cur->dim);
}

/** 把选中项滚动进可视区域（A 上 / B 下，边界不丢失焦点） */
static void ensure_visible(void)
{
    int count = page_item_count();
    if (count <= 0) { s_sel = 0; s_scroll = 0; return; }
    if (s_sel < 0) s_sel = 0;
    if (s_sel >= count) s_sel = count - 1;
    if (s_sel < s_scroll) s_scroll = s_sel;
    if (s_sel >= s_scroll + LIST_ROWS) s_scroll = s_sel - LIST_ROWS + 1;
    if (s_scroll < 0) s_scroll = 0;
}

static void render_qr_page(void)
{
    /* 头部与其它页一致；二维码 160px 在分隔线与底边之间纵向居中 */
    uik_header(s_root, page_title(), "返回");
    lv_obj_t *plate = make_obj(s_root, 40, 62, 160, 160,
                               ui_theme_palette_of(UI_THEME_LIGHT)->card, 10);
    lv_obj_set_style_border_width(plate, 1, 0);
    lv_obj_set_style_border_color(plate, lv_color_hex(SET_COLOR_BORDER), 0);
    lv_obj_t *img = lv_image_create(plate);
    lv_image_set_src(img, &about_qr);
    lv_image_set_scale(img, 205);           /* 200 → 160 */
    lv_obj_align(img, LV_ALIGN_CENTER, 0, 0);
}

static void render_wifi_page(void)
{
    int n = wifi_store_count();
    ESP_LOGI(TAG, "WiFi 列表页渲染：记录 %d 条，选中 %d", n, s_sel);
    int connect_idx = wifi_item_count();       // 「连接新WiFi」固定在列表之后
    int back_idx = wifi_item_count() + 1;      // 「返回」固定排在最后
    char cur[33] = {0};
    wifi_get_ssid(cur, sizeof(cur));

    for (int i = s_scroll; i <= back_idx && i < s_scroll + LIST_ROWS; i++) {
        if (i == back_idx) {
            add_back_row(i - s_scroll, "返回", i == s_sel);
            continue;
        }
        if (i == connect_idx) {
            add_row(i - s_scroll, "+", "连接新 WiFi", "配网", i == s_sel, false);
            continue;
        }
        if (n == 0) {
            add_row(i - s_scroll, "网", "暂无记录", "", i == s_sel, false);
            continue;
        }
        char ssid[33] = {0}, pass[65] = {0};
        if (!wifi_store_get(i, ssid, sizeof(ssid), pass, sizeof(pass))) continue;
        bool is_cur = (cur[0] && strcmp(cur, ssid) == 0);
        lv_obj_t *row = add_row(i - s_scroll, "网", ssid,
                                is_cur ? "已连接" : "", i == s_sel, false);
        if (is_cur) row_value_color(row, SET_COLOR_SUCCESS);
        /* SSID 最长 32 字节，右值区占掉 58px 后一行只放得下十来个字：
           选中行改成左右循环滚动，其余行仍是省略号（一次只滚一个标签，
           省下 SPI 带宽） */
        if (i == s_sel) uik_row_title_marquee(row, true);
    }
}

/* 关于页右值排版：版本串 / 作者名比默认 56px 右值区更宽，
   按行单独放宽并启用省略号，避免默认宽度里换行溢出 46px 行高 */
static void about_row_value(lv_obj_t *row, int title_w, int val_x, int val_w)
{
    if (!row || !lv_obj_is_valid(row)) return;
    lv_obj_t *t = lv_obj_get_child(row, 2);
    lv_obj_t *v = lv_obj_get_child(row, 3);
    if (!t || !v) return;
    lv_obj_set_width(t, title_w);
    lv_obj_set_pos(v, val_x, (ROW_H - 20) / 2);
    lv_obj_set_width(v, val_w);
    lv_label_set_long_mode(v, LV_LABEL_LONG_DOT);
}

static void render_about_page(void)
{
    char ver[32];
    snprintf(ver, sizeof(ver), "v%s", FIRMWARE_VERSION);
    static const char *const mono[4] = {"版", "作", "码", NULL};
    static const char *const title[4] = {"固件", "作者", "抖音二维码", "返回"};
    for (int i = s_scroll; i < 4 && i < s_scroll + LIST_ROWS; i++) {
        if (i == 3) {          /* 返回行：统一成带箭头的行样式 */
            add_back_row(i - s_scroll, title[i], i == s_sel);
            continue;
        }
        const char *val = "";
        if (i == 0) val = ver;
        else if (i == 1) val = "小明同学";
        lv_obj_t *row = add_row(i - s_scroll, mono[i], title[i],
                                val[0] ? val : NULL, i == s_sel, false);
        if (i == 0) about_row_value(row, 34, 86, 120);   /* 标题「固件」+ 完整版本号 */
        else if (i == 1) about_row_value(row, 34, 138, 68); /* 标题「作者」+ 4 字昵称 */
    }

    const char *bin = board_get_bin_id();
    if (bin && bin[0]) {
        char id[40];
        snprintf(id, sizeof(id), "BIN %.8s", bin);
        uik_footer(s_root, id);
    }
}

/** 壁纸页：小样 + 名称 + 「使用中」，选中即应用（不用再按确认） */
static void render_wall_page(void)
{
    int n = ui_wallpaper_count();
    int cur = ui_wallpaper_current();
    for (int i = s_scroll; i <= n && i < s_scroll + LIST_ROWS; i++) {
        if (i == n) {
            add_back_row(i - s_scroll, "返回", i == s_sel);
            continue;
        }
        add_wall_row(i - s_scroll, i, i == s_sel, i == cur);
    }
}

/** 重建当前页（每次按键后调用，状态变化时也会调用） */
static void render_page(void)
{
    if (!eeui_port_lvgl_lock(300)) {
        ESP_LOGW(TAG, "获取 LVGL 锁失败，跳过本帧");
        return;
    }
    clear_page();

    s_root = uik_screen(lv_scr_act());

    if (s_page == PAGE_QR) {
        render_qr_page();
        lv_obj_move_foreground(s_root);
        eeui_port_lvgl_unlock();
        return;
    }

    ensure_visible();
    uik_header(s_root, page_title(), page_hint());

    if (s_page == PAGE_MAIN) {
        static const char *const mono[6] = {"网", "关", "色", "纸", "复", NULL};
        static const char *const items[6] = {
            "WiFi 网络", "关于", "主题配色", "壁纸", "恢复出厂设置", "返回功能菜单",
        };
        for (int i = s_scroll; i < 6 && i < s_scroll + LIST_ROWS; i++) {
            if (i == 5) {      /* 返回功能菜单：和其它页的返回行同一套样式 */
                add_back_row(i - s_scroll, items[i], i == s_sel);
                continue;
            }
            add_row(i - s_scroll, mono[i], items[i], NULL, i == s_sel, i == 4);
        }
    } else if (s_page == PAGE_THEME) {
        int cur = (int)ui_theme_current();
        for (int i = s_scroll; i <= 3 && i < s_scroll + LIST_ROWS; i++) {
            if (i < 3) {
                add_theme_row(i - s_scroll, (ui_theme_id_t)i, s_sel == i, i == cur);
            } else {
                add_back_row(i - s_scroll, "返回", s_sel == i);
            }
        }
    } else if (s_page == PAGE_WALL) {
        render_wall_page();
    } else if (s_page == PAGE_RESET) {
        /* 警示图标 + 两行说明 + 双按钮（默认停在「取消」，避免误触清除） */
        lv_obj_t *badge = make_obj(s_root, (UIK_W - 44) / 2, 56, 44, 44,
                                   SET_COLOR_CARD, LV_RADIUS_CIRCLE);
        lv_obj_set_style_border_width(badge, 1, 0);
        lv_obj_set_style_border_color(badge, lv_color_hex(SET_COLOR_DANGER), 0);
        lv_obj_t *mark = uik_label(badge, "!", SET_COLOR_DANGER,
                                   &font_puhui_22_4, 0, 0, 0, LV_TEXT_ALIGN_LEFT);
        lv_obj_align(mark, LV_ALIGN_CENTER, 0, 1);

        uik_label(s_root, "将清除 WiFi 记录与后端绑定", SET_COLOR_TEXT,
                  &font_puhui_16_4, 0, 112, UIK_W, LV_TEXT_ALIGN_CENTER);
        uik_label(s_root, "设备将重启并重新配网", SET_COLOR_DIM,
                  &font_puhui_16_4, 0, 136, UIK_W, LV_TEXT_ALIGN_CENTER);

        uik_pill(s_root, 20, 168, 92, 38, "取消", s_sel == 0, false);
        uik_pill(s_root, 128, 168, 92, 38, "确认清除", s_sel == 1, true);
    } else if (s_page == PAGE_WIFI) {
        render_wifi_page();
    } else {
        render_about_page();
    }

    if (s_page == PAGE_MAIN || s_page == PAGE_THEME || s_page == PAGE_WALL ||
        s_page == PAGE_WIFI || s_page == PAGE_ABOUT) {
        uik_scroll_hint(s_root, page_item_count(), LIST_ROWS, s_scroll);
    }
    /* 页脚：WiFi 页面有连接/失败状态时显示状态（按键提示已移除） */
    if (s_page == PAGE_WIFI && s_wifi_msg[0]) {
        uik_footer(s_root, s_wifi_msg);
    }
    lv_obj_move_foreground(s_root);
    eeui_port_lvgl_unlock();
}

// ==================== WiFi 切换（独立任务，失败回退） ====================

typedef struct {
    char ssid[33];
    char pass[65];
    char old_ssid[33];
    char old_pass[65];
} wifi_switch_job_t;

static bool wait_connected(int timeout_ms)
{
    for (int i = 0; i < timeout_ms / 100; i++) {
        if (wifi_is_connected()) return true;
        vTaskDelay(pdMS_TO_TICKS(100));
    }
    return wifi_is_connected();
}

static void wifi_switch_task(void *arg)
{
    wifi_switch_job_t *job = (wifi_switch_job_t *)arg;

    esp_err_t err = wifi_switch_to(job->ssid, job->pass);
    bool ok = (err == ESP_OK) && wait_connected(15000);

    if (ok) {
        provisioning_save_credentials(job->ssid, job->pass);
        wifi_store_record(job->ssid, job->pass);
        snprintf(s_wifi_msg, sizeof(s_wifi_msg), "已连接到 %s", job->ssid);
        s_wifi_state = 2;
        ESP_LOGI(TAG, "切换到 %s 成功", job->ssid);
    } else {
        ESP_LOGW(TAG, "切换到 %s 失败(%s)，开始回退", job->ssid, esp_err_to_name(err));
        snprintf(s_wifi_msg, sizeof(s_wifi_msg), "连接 %s 失败", job->ssid);
        s_wifi_state = 3;

        if (job->old_ssid[0] && strcmp(job->old_ssid, job->ssid) != 0) {
            if (wifi_switch_to(job->old_ssid, job->old_pass) == ESP_OK &&
                wait_connected(15000)) {
                snprintf(s_wifi_msg, sizeof(s_wifi_msg), "连接失败，已回退到 %s", job->old_ssid);
                ESP_LOGI(TAG, "已回退到 %s", job->old_ssid);
            } else {
                snprintf(s_wifi_msg, sizeof(s_wifi_msg), "连接失败，且回退失败，请检查路由器");
                ESP_LOGE(TAG, "回退到 %s 失败", job->old_ssid);
            }
        } else {
            snprintf(s_wifi_msg, sizeof(s_wifi_msg), "连接失败，网络不可用");
        }
    }

    free(job);
    s_wifi_busy = false;
    vTaskDelete(NULL);
}

static void start_wifi_switch(int idx)
{
    if (s_wifi_busy) return;
    if (idx < 0 || idx >= wifi_store_count()) return;

    wifi_switch_job_t *job = calloc(1, sizeof(*job));
    if (!job) return;

    if (!wifi_store_get(idx, job->ssid, sizeof(job->ssid), job->pass, sizeof(job->pass))) {
        free(job);
        return;
    }
    wifi_get_ssid(job->old_ssid, sizeof(job->old_ssid));
    /* 回退用的旧密码：优先从记录列表里找同名网络，找不到再用配网保存的凭据 */
    job->old_pass[0] = 0;
    if (job->old_ssid[0]) {
        int total = wifi_store_count();
        for (int i = 0; i < total; i++) {
            char s[33] = {0}, p[65] = {0};
            if (wifi_store_get(i, s, sizeof(s), p, sizeof(p)) &&
                strcmp(s, job->old_ssid) == 0) {
                strlcpy(job->old_pass, p, sizeof(job->old_pass));
                break;
            }
        }
        if (!job->old_pass[0]) {
            provisioning_get_credentials(job->old_ssid, sizeof(job->old_ssid),
                                         job->old_pass, sizeof(job->old_pass));
        }
    }

    s_wifi_busy = true;
    s_wifi_state = 1;
    snprintf(s_wifi_msg, sizeof(s_wifi_msg), "正在连接 %s ...", job->ssid);

    if (xTaskCreate(wifi_switch_task, "wifi_switch", 4096, job, 3, NULL) != pdPASS) {
        free(job);
        s_wifi_busy = false;
        s_wifi_state = 3;
        snprintf(s_wifi_msg, sizeof(s_wifi_msg), "无法启动连接任务");
    }
}

// ==================== 连接新 WiFi（AP 配网引导） ====================
/* 与 provisioning.c 的 AP 配网保持一致：热点固定 xiaoming（免密），配网页 192.168.4.1 */
#define SET_AP_SSID  "xiaoming"
#define SET_AP_URL   "192.168.4.1"

static lv_obj_t *s_ap_popup = NULL;

static void ap_guide_popup_show(void)
{
    if (!eeui_port_lvgl_lock(300)) return;
    lv_obj_t *card = NULL;
    lv_obj_t *mask = uik_modal(lv_scr_act(), 216, 196, SET_COLOR_BORDER, &card);

    uik_label(card, "连接新 WiFi", SET_COLOR_STRONG, &font_puhui_22_4,
              16, 8, 184, LV_TEXT_ALIGN_LEFT);
    make_obj(card, 16, 40, 184, 1, SET_COLOR_BORDER, 0);

    uik_label(card, "1. 手机连接热点 " SET_AP_SSID, SET_COLOR_TEXT,
              &font_puhui_16_4, 16, 50, 184, LV_TEXT_ALIGN_LEFT);
    uik_label(card, "2. 浏览器打开 " SET_AP_URL, SET_COLOR_TEXT,
              &font_puhui_16_4, 16, 74, 184, LV_TEXT_ALIGN_LEFT);
    uik_label(card, "3. 选择 WiFi 并输入密码", SET_COLOR_TEXT,
              &font_puhui_16_4, 16, 98, 184, LV_TEXT_ALIGN_LEFT);
    uik_label(card, "4. 保存后设备自动重启", SET_COLOR_MINT,
              &font_puhui_16_4, 16, 122, 184, LV_TEXT_ALIGN_LEFT);

    lv_obj_move_foreground(mask);
    s_ap_popup = mask;
    eeui_port_lvgl_unlock();
}

static void ap_guide_popup_hide(void)
{
    if (!eeui_port_lvgl_lock(300)) return;
    if (s_ap_popup && lv_obj_is_valid(s_ap_popup)) {
        lv_obj_delete(s_ap_popup);
    }
    s_ap_popup = NULL;
    eeui_port_lvgl_unlock();
}

/* 启动 AP 配网并阻塞等待：手机配网成功后服务端会重启设备；
   用户长按 BOOT（≥800ms）取消并回到 WiFi 列表 */
static void start_new_wifi_provisioning(void)
{
    if (s_wifi_busy) return;
    const board_config_t *cfg = board_get_config();
    if (!cfg || cfg->wake_button_gpio < 0) return;

    s_wifi_busy = true;
    s_wifi_state = 1;
    s_wifi_msg[0] = 0;
    ESP_LOGI(TAG, "进入 AP 配网引导（热点 %s / http://%s）", SET_AP_SSID, SET_AP_URL);

    // 必须走 wifi_provisioning_begin：置配网标志（阻止事件处理器自动重连与
    // wifi_force_reconnect 抢 STA 接口）+ 释放 WS 客户端内存（热点/HTTP 服务
    // 才拿得到内部 RAM）。直接调 provisioning_start 会"开不了热点"。
    wifi_provisioning_begin();

    ap_guide_popup_show();

    /* 关键：停掉语音唤醒/AFE，释放约 32KB 内部 RAM。ai-vox3 常驻 AFE/AEC
       后内部 RAM 只剩约 1.8KB，AP 启动和手机配网页请求会因内存不足
       失败/崩溃（实测提交前设备重启，NVS 未写入任何凭据）。
       配网结束（成功或取消）都会重启设备，唤醒随后正常重建。 */
    ESP_LOGI(TAG, "配网前停止语音唤醒：内部RAM=%ld 最大块=%ld",
             (long)heap_caps_get_free_size(MALLOC_CAP_INTERNAL),
             (long)heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL));
    wakeup_stop();
    ESP_LOGI(TAG, "停止唤醒后：内部RAM=%ld 最大块=%ld",
             (long)heap_caps_get_free_size(MALLOC_CAP_INTERNAL),
             (long)heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL));

    if (provisioning_start() != ESP_OK) {
        ap_guide_popup_hide();
        ESP_LOGE(TAG, "配网启动失败，重启恢复语音唤醒");
        vTaskDelay(pdMS_TO_TICKS(300));
        esp_restart();
        return;
    }

    int gpio_boot = cfg->wake_button_gpio;
    int64_t press_us = 0;
    bool cancelled = false;
    while (1) {
        bool boot = gpio_get_level(gpio_boot) == 0;
        int64_t now = esp_timer_get_time();
        if (boot && press_us == 0) press_us = now;
        if (boot && press_us != 0 && now - press_us >= 800 * 1000) {
            cancelled = true;
            break;
        }
        if (!boot) press_us = 0;
        vTaskDelay(pdMS_TO_TICKS(30));
    }

    ap_guide_popup_hide();
    if (cancelled) {
        // 唤醒/AFE 已被销毁，直接重启让系统回到正常状态（比重启唤醒更可靠）
        ESP_LOGW(TAG, "用户取消 AP 配网，重启恢复语音唤醒");
        provisioning_stop();
        vTaskDelay(pdMS_TO_TICKS(300));
        esp_restart();
        return;
    }
    s_wifi_busy = false;
}

// ==================== 按键 ====================

/* 恢复出厂设置：先请服务端解绑，再停 WiFi、擦除整个 NVS（WiFi/后端配置/记录），
   重启后回到 AP 配网流程。服务端不可达时也必须完成本地清除（离线可用）。 */
static void factory_reset_execute(void)
{
    ESP_LOGW(TAG, "恢复出厂设置：清除 WiFi 与后端绑定配置");

    if (eeui_port_lvgl_lock(300)) {
        clear_page();
        s_root = uik_screen(lv_scr_act());
        uik_header(s_root, "恢复出厂设置", NULL);
        uik_label(s_root, "正在清除数据...", SET_COLOR_STRONG, &font_puhui_22_4,
                  0, 92, UIK_W, LV_TEXT_ALIGN_CENTER);
        uik_label(s_root, "设备即将重启并重新配网", SET_COLOR_DIM,
                  &font_puhui_16_4, 0, 126, UIK_W, LV_TEXT_ALIGN_CENTER);
        lv_obj_move_foreground(s_root);
        eeui_port_lvgl_unlock();
    }

    if (websocket_is_connected()) {
        websocket_send_text("{\"type\":\"factory_reset\"}");
        vTaskDelay(pdMS_TO_TICKS(600));   // 给服务端解绑留出时间
    }

    esp_wifi_stop();
    vTaskDelay(pdMS_TO_TICKS(200));
    esp_err_t err = nvs_flash_erase();
    ESP_LOGW(TAG, "NVS 擦除结果: %s，重启", esp_err_to_name(err));
    vTaskDelay(pdMS_TO_TICKS(300));
    esp_restart();
}

/** 移动选中项：首尾循环（A 在第一项 → 跳到最后一项，B 在末项 → 回到第一项）。
    之前是钳位，用户在设置页第一项按 A 没反应，只能一路往下翻。 */
static void move_selection(int delta)
{
    int count = page_item_count();
    if (count <= 0) return;
    s_sel += delta;
    if (s_sel < 0) s_sel = count - 1;
    if (s_sel >= count) s_sel = 0;
}

static bool confirm_selection(void)
{
    if (s_page == PAGE_MAIN) {
        if (s_sel == 0) { s_page = PAGE_WIFI; s_sel = 0; s_scroll = 0; }
        else if (s_sel == 1) { s_page = PAGE_ABOUT; s_sel = 0; s_scroll = 0; }
        else if (s_sel == 2) { s_page = PAGE_THEME; s_sel = 0; s_scroll = 0; }
        else if (s_sel == 3) {
            s_page = PAGE_WALL; s_sel = ui_wallpaper_current(); s_scroll = 0;
            /* 进壁纸页顺手刷一次清单：服务端刚上传的壁纸不用重启就能看到 */
            ui_wallpaper_sync_start();
        }
        else if (s_sel == 4) { s_page = PAGE_RESET; s_sel = 0; s_scroll = 0; }
        else return true;   // 返回功能菜单
    } else if (s_page == PAGE_THEME) {
        if (s_sel == 3) return go_back();   // 返回
        /* 立即切换并落 NVS，下一帧按新调色板重绘 */
        ui_theme_set((ui_theme_id_t)s_sel);
    } else if (s_page == PAGE_WALL) {
        if (s_sel == ui_wallpaper_count()) return go_back();   // 返回
        /* 选中即应用（落 NVS），下一帧整页按新壁纸重绘 */
        ui_wallpaper_set(s_sel);
    } else if (s_page == PAGE_RESET) {
        if (s_sel == 1) { factory_reset_execute(); return false; }
        return go_back();   // 取消
    } else if (s_page == PAGE_WIFI) {
        int connect_idx = wifi_item_count();
        if (s_sel == connect_idx + 1) return go_back();   // 末行「返回」
        if (s_sel == connect_idx) {                       // 「连接新WiFi」→ AP 配网引导
            start_new_wifi_provisioning();
            return false;
        }
        if (wifi_store_count() > 0) start_wifi_switch(s_sel);
    } else if (s_page == PAGE_ABOUT) {
        if (s_sel == 2) { s_page = PAGE_QR; s_sel = 0; s_scroll = 0; }
        else if (s_sel == 3) return go_back();              // 末行「返回」
    } else if (s_page == PAGE_QR) {
        return go_back();                                   // 放大页只有「返回」
    }
    return false;
}

static bool go_back(void)
{
    if (s_page == PAGE_QR) { s_page = PAGE_ABOUT; s_sel = 3; return false; }
    if (s_page != PAGE_MAIN) { s_page = PAGE_MAIN; s_sel = 0; s_scroll = 0; return false; }
    return true;   // 退出设置
}

void settings_mode_enter(void)
{
    if (!display_has_graphic()) return;

    const board_config_t *cfg = board_get_config();
    if (!cfg) return;
    int gpio_a = cfg->volume_up_gpio;
    int gpio_b = cfg->volume_down_gpio;
    int gpio_boot = cfg->wake_button_gpio;
    if (gpio_a < 0 || gpio_b < 0 || gpio_boot < 0) return;

    ESP_LOGI(TAG, "进入设置页");
    s_active = true;
    keys_set_game_mode(true);
    eeui_port_set_ui_suspended(true);

    s_page = PAGE_MAIN;
    s_sel = 0;
    s_scroll = 0;
    s_wifi_msg[0] = 0;
    s_wifi_state = 0;
    render_page();

    /* 等长按的 BOOT 松手，避免被立刻当成确认 */
    int64_t wait_us = esp_timer_get_time();
    while (gpio_get_level(gpio_boot) == 0 &&
           (esp_timer_get_time() - wait_us) < 3000 * 1000) {
        vTaskDelay(pdMS_TO_TICKS(20));
    }

    /* 三个键统一走 keys_edge_* 消抖：直接读电平做边沿判断，松手抖动会被
       当成"又按了一次"，表现就是 BOOT 确认两次 / 按一下翻两格。 */
    keys_edge_t ea, eb, ebt;
    keys_edge_init(&ea, gpio_a);
    keys_edge_init(&eb, gpio_b);
    keys_edge_init(&ebt, gpio_boot);
    keys_edge_sync(&ea);
    keys_edge_sync(&eb);
    keys_edge_sync(&ebt);

    int64_t boot_press_us = 0;
    int64_t last_confirm_us = 0;   /* 确认冷却：同一秒内不接受第二次确认 */
    bool done = false;
    bool boot_block = false;       /* 弹窗期间按下的键不落到设置页上 */

    while (!done) {
        /* 先取按键事件（即使下面 continue，事件也已被消费掉，不会积压） */
        int ev_a = keys_edge_poll(&ea);
        int ev_b = keys_edge_poll(&eb);
        int ev_t = keys_edge_poll(&ebt);
        int64_t now = esp_timer_get_time();

        /* OTA 升级页 / 未接来电或新消息弹窗期间：设置页不响应按键、不重绘压住弹窗；
           结束后仍停在原来的设置页 */
        if (eeui_port_missed_call_visible() || eeui_port_msg_popup_visible() ||
            eeui_port_ota_visible()) {
            boot_block = true;
            eeui_port_raise_missed_call();
            eeui_port_raise_msg_popup();
            vTaskDelay(pdMS_TO_TICKS(20));
            continue;
        }
        /* 弹窗关闭时 BOOT 可能还按着：等松手，避免被当成确认 */
        if (boot_block) {
            if (keys_edge_down(&ebt)) {
                vTaskDelay(pdMS_TO_TICKS(20));
                continue;
            }
            boot_block = false;
            boot_press_us = 0;
        }

        if (ev_a == KEYS_EDGE_PRESS) { move_selection(-1); render_page(); }
        if (ev_b == KEYS_EDGE_PRESS) { move_selection(1); render_page(); }

        if (ev_t == KEYS_EDGE_PRESS) {
            boot_press_us = now;
        } else if (ev_t == KEYS_EDGE_RELEASE && boot_press_us != 0) {
            int64_t held = now - boot_press_us;
            boot_press_us = 0;
            if (last_confirm_us != 0 && now - last_confirm_us < 250 * 1000) {
                /* 抖动级的二次确认：丢弃，不执行任何动作 */
                ESP_LOGW(TAG, "忽略过快的第二次按键（%lld ms）",
                         (long long)((now - last_confirm_us) / 1000));
            } else {
                last_confirm_us = now;
                if (held >= 800 * 1000) {
                    done = go_back();
                } else {
                    done = confirm_selection();
                }
                if (!done) render_page();
            }
        }

        /* WiFi 切换状态变化时刷新页面（不阻塞，任务里只改状态） */
        if (s_page == PAGE_WIFI && s_wifi_state != 1 && s_wifi_busy == false) {
            static int last_state = -1;
            if (s_wifi_state != last_state) {
                last_state = s_wifi_state;
                render_page();
            }
        }

        /* 壁纸清单/图片像素到位后重建壁纸页（后台同步任务拉完会 ver++） */
        if (s_page == PAGE_WALL) {
            static int last_wver = -1;
            int wv = ui_wallpaper_ver();
            if (wv != last_wver) {
                last_wver = wv;
                render_page();
            }
        }

        vTaskDelay(pdMS_TO_TICKS(20));
    }

    clear_page();
    keys_set_game_mode(false);
    eeui_port_set_ui_suspended(false);

    /* 退出前再确认一次 BOOT 已松开：
       设置页的退出是"松手触发"的，但抖动/长按尾沿可能让 wakeup 的按键任务
       把这次按键又当成一次独立短按，累计到"4 次按键进配网"就整机重启
       （现场表现：设置页按 BOOT 退回桌面，结果设备重启）。 */
    for (int i = 0; i < 100 && gpio_get_level(gpio_boot) == 0; i++) {
        vTaskDelay(pdMS_TO_TICKS(10));
    }
    wakeup_suppress_button_wakeup(600);

    s_active = false;
    ESP_LOGI(TAG, "退出设置页（栈余量 %u 字节）",
             (unsigned)uxTaskGetStackHighWaterMark(NULL) * sizeof(StackType_t));
}
