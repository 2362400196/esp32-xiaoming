/**
 * ui_kit.c - 全局界面基础件实现（版式网格 + 主题色）
 */
#include "ui_kit.h"

#include <math.h>
#include <stdio.h>

#include "ui_theme.h"
#include "ui_wallpaper.h"

/* ---------- 内部工具 ---------- */

static lv_obj_t *raw_box(lv_obj_t *parent, int x, int y, int w, int h,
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

static lv_obj_t *transparent_box(lv_obj_t *parent, int x, int y, int w, int h)
{
    lv_obj_t *o = lv_obj_create(parent);
    lv_obj_remove_style_all(o);
    lv_obj_set_pos(o, x, y);
    lv_obj_set_size(o, w, h);
    lv_obj_set_style_bg_opa(o, LV_OPA_TRANSP, 0);
    lv_obj_clear_flag(o, LV_OBJ_FLAG_SCROLLABLE);
    return o;
}

static void canvas_px(lv_obj_t *cv, int x, int y, lv_color_t c)
{
    if (x < 0 || y < 0 || x >= UIK_WIFI_W || y >= UIK_WIFI_H) return;
    lv_canvas_set_px(cv, x, y, c, LV_OPA_COVER);
}

static void canvas_block(lv_obj_t *cv, int x, int y, int w, int h, lv_color_t c)
{
    for (int row = y; row < y + h; row++) {
        for (int col = x; col < x + w; col++) canvas_px(cv, col, row, c);
    }
}

/* ---------- 页面骨架 ---------- */

lv_obj_t *uik_screen(lv_obj_t *parent)
{
    lv_obj_t *scr = lv_obj_create(parent);
    lv_obj_remove_style_all(scr);
    lv_obj_set_pos(scr, 0, 0);
    lv_obj_set_size(scr, UIK_W, UIK_H);
    /* 设置各页统一用主题底色，不铺壁纸：壁纸只服务桌面（功能菜单），
       进到设置里全是白卡 + 文字，底下再垫一张照片只会让对比度失控。
       不透明底色同时把屏幕层那张壁纸图彻底挡住。 */
    const ui_palette_t *pal = ui_theme_palette();
    lv_obj_set_style_bg_color(scr, lv_color_hex(pal->bg), 0);
    lv_obj_set_style_bg_opa(scr, LV_OPA_COVER, 0);
    lv_obj_set_style_radius(scr, 0, 0);
    lv_obj_clear_flag(scr, LV_OBJ_FLAG_SCROLLABLE);
    return scr;
}

lv_obj_t *uik_label(lv_obj_t *parent, const char *text, uint32_t color,
                    const lv_font_t *font, int x, int y, int w, int align)
{
    lv_obj_t *l = lv_label_create(parent);
    lv_label_set_text(l, text ? text : "");
    lv_obj_set_style_text_font(l, font ? font : &font_puhui_16_4, 0);
    lv_obj_set_style_text_color(l, lv_color_hex(color), 0);
    lv_obj_set_pos(l, x, y);
    if (w > 0) {
        lv_obj_set_width(l, w);
        lv_obj_set_style_text_align(l, (lv_text_align_t)align, 0);
    }
    return l;
}

lv_obj_t *uik_header(lv_obj_t *parent, const char *title, const char *caption)
{
    const ui_palette_t *p = ui_theme_palette();
    lv_obj_t *hdr = transparent_box(parent, 0, 0, UIK_W, UIK_HEADER_H);
    /* UI 3.0：去掉标题左侧那根 4x18 强调竖条。浅色版靠 22px 标题、
       字色和 1px 分隔线立层级，多一根色条只是杂讯（设计稿点名要拆的旧元素）。 */
    uik_label(hdr, title, p->text_strong, &font_puhui_22_4, UIK_MARGIN, 7, 0,
              LV_TEXT_ALIGN_LEFT);
    if (caption && caption[0]) {
        lv_obj_t *cap = uik_label(hdr, caption, p->dim, &font_puhui_16_4,
                                  150, 12, 78, LV_TEXT_ALIGN_RIGHT);
        lv_label_set_long_mode(cap, LV_LABEL_LONG_DOT);
    }
    /* 分隔线用 track 而不是 border：低对比，不抢标题的注意力 */
    raw_box(hdr, UIK_MARGIN, UIK_DIV_Y, UIK_CONTENT_W, 1, p->track, 0);
    return hdr;
}

lv_obj_t *uik_footer(lv_obj_t *parent, const char *text)
{
    return uik_label(parent, text, ui_theme_palette()->dim, &font_puhui_16_4,
                     0, UIK_FOOTER_Y, UIK_W, LV_TEXT_ALIGN_CENTER);
}

void uik_scroll_hint(lv_obj_t *parent, int total, int visible, int first)
{
    if (!parent || total <= visible || visible <= 0) return;

    const ui_palette_t *p = ui_theme_palette();
    const int top = UIK_BODY_Y;
    const int h = UIK_LIST_ROWS * UIK_ROW_STEP - UIK_ROW_GAP;   /* 150 */
    const int x = UIK_MARGIN + UIK_CONTENT_W + 4;               /* 232 */

    raw_box(parent, x, top, 3, h, p->track, 2);

    int thumb_h = h * visible / total;
    if (thumb_h < 24) thumb_h = 24;
    int max_first = total - visible;
    if (first < 0) first = 0;
    if (first > max_first) first = max_first;
    int thumb_y = top;
    if (max_first > 0) thumb_y += (h - thumb_h) * first / max_first;
    raw_box(parent, x, thumb_y, 3, thumb_h, p->accent, 2);
}

/* ---------- 状态集群 ---------- */

void uik_status_reset(uik_status_t *st)
{
    if (!st) return;
    st->root = st->dot = st->wifi = NULL;
    st->bat_body = st->bat_tip = st->bat_fill = st->bat_label = NULL;
    st->offline = NULL;
    st->last_strength = -1;
    st->last_pct = -2;
    st->last_flags = -1;
}

void uik_status_create(uik_status_t *st, lv_obj_t *parent)
{
    if (!st || !parent) return;
    const ui_palette_t *p = ui_theme_palette();

    /* 竖直基准线 y=22（44px 头部中线）：
       离线文字 x=97..145 · 服务灯 147..153 · WiFi 158..176
       电池 180..198(正极 198..200) · 电量 202..228 */
    st->root = transparent_box(parent, 0, 0, UIK_W, UIK_HEADER_H);

    st->offline = uik_label(st->root, "离线", p->danger, &font_puhui_16_4,
                            97, 11, 48, LV_TEXT_ALIGN_RIGHT);
    lv_obj_add_flag(st->offline, LV_OBJ_FLAG_HIDDEN);

    st->dot = raw_box(st->root, 147, 19, 6, 6, p->danger, LV_RADIUS_CIRCLE);

    st->wifi = lv_canvas_create(st->root);
    lv_obj_set_pos(st->wifi, 158, 14);
    lv_obj_set_size(st->wifi, UIK_WIFI_W, UIK_WIFI_H);
    lv_obj_set_style_bg_opa(st->wifi, LV_OPA_TRANSP, 0);
    lv_canvas_set_buffer(st->wifi, st->wifi_buf, UIK_WIFI_W, UIK_WIFI_H,
                         LV_COLOR_FORMAT_RGB565);

    st->bat_body = lv_obj_create(st->root);
    lv_obj_remove_style_all(st->bat_body);
    lv_obj_set_pos(st->bat_body, 180, 18);
    lv_obj_set_size(st->bat_body, 18, 9);
    lv_obj_set_style_bg_opa(st->bat_body, LV_OPA_TRANSP, 0);
    lv_obj_set_style_border_width(st->bat_body, 1, 0);
    lv_obj_set_style_border_color(st->bat_body, lv_color_hex(p->dim), 0);
    lv_obj_set_style_radius(st->bat_body, 2, 0);
    lv_obj_clear_flag(st->bat_body, LV_OBJ_FLAG_SCROLLABLE);
    st->bat_fill = raw_box(st->bat_body, 1, 1, 16, 7, p->accent, 1);

    st->bat_tip = raw_box(st->root, 198, 20, 2, 5, p->dim, 1);
    /* 16px 字体数字宽 9.19px，“100”约 27.6px：给到 29px，避免满电时首位被裁 */
    st->bat_label = uik_label(st->root, "--", p->text, &font_puhui_16_4,
                              199, 11, 29, LV_TEXT_ALIGN_RIGHT);
    st->last_strength = -1;
    st->last_pct = -2;
    st->last_flags = -1;
}

void uik_status_update(uik_status_t *st, int wifi_strength, bool srv_online,
                       int bat_pct, bool charging, bool offline)
{
    if (!st || !st->root || !lv_obj_is_valid(st->root)) return;
    const ui_palette_t *p = ui_theme_palette();
    if (bat_pct > 100) bat_pct = 100;

    /* WiFi 信号：底点 + 三圈弧 */
    if (st->wifi && lv_obj_is_valid(st->wifi) &&
        wifi_strength != st->last_strength) {
        st->last_strength = wifi_strength;
        lv_canvas_fill_bg(st->wifi, lv_color_hex(p->bg), LV_OPA_COVER);
        lv_color_t on = lv_color_hex(p->accent);
        lv_color_t off = lv_color_hex(p->track);
        const int cx = 10, cy = 13;
        canvas_block(st->wifi, cx - 1, cy - 1, 3, 3,
                     wifi_strength > 0 ? on : off);
        static const int radius[3] = {5, 8, 11};
        for (int i = 0; i < 3; i++) {
            lv_color_t c = (wifi_strength > i) ? on : off;
            int start = 235 - i * 8;
            int end = 305 + i * 8;
            for (int a = start; a <= end; a++) {
                float rad = (float)a * 3.1415926f / 180.0f;
                int x = cx + (int)(radius[i] * cosf(rad) + 0.5f);
                int y = cy + (int)(radius[i] * sinf(rad) + 0.5f);
                canvas_px(st->wifi, x, y, c);
            }
        }
    }

    int flags = (srv_online ? 1 : 0) | (offline ? 2 : 0) |
                (charging ? 4 : 0) | ((bat_pct >= 0 && bat_pct <= 20) ? 8 : 0);
    if (flags != st->last_flags) {
        st->last_flags = flags;
        if (st->dot && lv_obj_is_valid(st->dot)) {
            lv_obj_set_style_bg_color(st->dot,
                lv_color_hex(srv_online ? p->success : p->danger), 0);
        }
        if (st->offline && lv_obj_is_valid(st->offline)) {
            if (offline) lv_obj_clear_flag(st->offline, LV_OBJ_FLAG_HIDDEN);
            else lv_obj_add_flag(st->offline, LV_OBJ_FLAG_HIDDEN);
        }
    }

    if (bat_pct != st->last_pct || flags != st->last_flags) {
        st->last_pct = bat_pct;
        uint32_t fill = p->accent;
        if (bat_pct >= 0 && bat_pct <= 20) fill = p->danger;
        if (charging) fill = p->warn;
        if (st->bat_fill && lv_obj_is_valid(st->bat_fill)) {
            int w = 0;
            if (bat_pct > 0) {
                w = 16 * bat_pct / 100;
                if (w < 1) w = 1;
            }
            lv_obj_set_width(st->bat_fill, w);
            lv_obj_set_style_bg_color(st->bat_fill, lv_color_hex(fill), 0);
        }
        if (st->bat_body && lv_obj_is_valid(st->bat_body)) {
            lv_obj_set_style_border_color(st->bat_body,
                lv_color_hex(charging ? p->warn : p->dim), 0);
        }
        if (st->bat_label && lv_obj_is_valid(st->bat_label)) {
            char buf[8];
            if (bat_pct < 0) snprintf(buf, sizeof(buf), "--");
            else snprintf(buf, sizeof(buf), "%d", bat_pct);
            lv_label_set_text(st->bat_label, buf);
            lv_obj_set_style_text_color(st->bat_label,
                lv_color_hex(charging ? p->warn
                            : (bat_pct >= 0 && bat_pct <= 20 ? p->danger : p->text)), 0);
        }
    }
}

/* ---------- 列表行 ---------- */

/* "返回"行左侧板里的 ‹ 箭头：用折线画，不依赖字库里有没有 ‹ 这个字形。
   点坐标相对底板（28x28），静态存储——lv_line 只保存指针不拷贝。 */
static const lv_point_precise_t s_back_arrow_pts[] = {
    {17, 7}, {10, 13}, {17, 19},
};

/* 行进方向的矢量 chevron（右侧 ›）。原来用 ">" 字符：字号跟正文一样大、
   笔画粗细不可控，浅底上像一块脏点。三点折线，2px 圆头，和返回箭头同族。 */
static const lv_point_precise_t s_chev_pts[] = {
    {0, 0}, {5, 5}, {0, 10},
};

static void back_arrow_color(lv_obj_t *plate, uint32_t color)
{
    if (!plate || !lv_obj_is_valid(plate)) return;
    for (uint32_t i = 1; i < lv_obj_get_child_count(plate); i++) {
        lv_obj_t *ch = lv_obj_get_child(plate, i);
        if (ch && lv_obj_is_valid(ch)) {
            lv_obj_set_style_line_color(ch, lv_color_hex(color), 0);
        }
    }
}

lv_obj_t *uik_row(lv_obj_t *parent, int x, int y, int w, int h,
                  const char *mono, const char *title, const char *value,
                  uik_row_style_t style, bool selected)
{
    const ui_palette_t *p = ui_theme_palette();
    const bool is_back = (style == UIK_ROW_BACK);

    lv_obj_t *row = lv_obj_create(parent);
    lv_obj_remove_style_all(row);
    lv_obj_set_pos(row, x, y);
    lv_obj_set_size(row, w, h);
    lv_obj_set_style_radius(row, 12, 0);          /* design: 22px / 2 */
    lv_obj_set_style_bg_opa(row, LV_OPA_COVER, 0);
    /* 白卡 + 1px 描边常驻：浅底上不分层就糊成一片 */
    lv_obj_set_style_border_width(row, 1, 0);
    lv_obj_clear_flag(row, LV_OBJ_FLAG_SCROLLABLE);

    /* 0 焦点条：UI 3.0 不再用左侧竖条表示焦点（浅色版靠底色调 + 描边）。
       对象保留但永远隐藏 —— 调用方按固定下标取子对象，不能少这一个。 */
    lv_obj_t *bar = raw_box(row, 0, (h - 20) / 2, 3, 20, p->accent, 2);
    lv_obj_add_flag(bar, LV_OBJ_FLAG_HIDDEN);

    /* 1 图标底板 26x26（design: 52px / 2）+ 淡蓝填充，选中态不再翻实心色 */
    int text_x = 44;
    lv_obj_t *plate = lv_obj_create(row);
    lv_obj_remove_style_all(plate);
    lv_obj_set_pos(plate, 10, (h - 26) / 2);
    lv_obj_set_size(plate, 26, 26);
    lv_obj_set_style_radius(plate, 8, 0);
    lv_obj_set_style_bg_opa(plate, LV_OPA_COVER, 0);
    lv_obj_set_style_border_width(plate, 1, 0);
    lv_obj_clear_flag(plate, LV_OBJ_FLAG_SCROLLABLE);
    lv_obj_t *plate_lbl = uik_label(plate, "", p->accent, &font_puhui_16_4,
                                    0, 3, 26, LV_TEXT_ALIGN_CENTER);
    if (is_back) {
        /* 返回行：底板照旧，内容换成箭头 —— 与其它行同构，风格一致 */
        lv_obj_add_flag(plate_lbl, LV_OBJ_FLAG_HIDDEN);
        lv_obj_t *ln = lv_line_create(plate);
        lv_line_set_points(ln, s_back_arrow_pts, 3);
        lv_obj_set_style_line_width(ln, 2, 0);
        lv_obj_set_style_line_rounded(ln, true, 0);
        lv_obj_set_style_line_color(ln, lv_color_hex(p->accent), 0);
    } else if (mono && mono[0]) {
        lv_label_set_text(plate_lbl, mono);
    } else {
        lv_obj_add_flag(plate, LV_OBJ_FLAG_HIDDEN);
        text_x = 14;
    }

    /* 2 主文本 */
    int tw = w - text_x - 30;
    if (style == UIK_ROW_ACTION) tw -= 4;
    else if (value && value[0]) tw -= 58;
    lv_obj_t *t = uik_label(row, title ? title : "", p->text, &font_puhui_16_4,
                            text_x, (h - 20) / 2, tw, LV_TEXT_ALIGN_LEFT);
    /* 高度钉死一行：不设高度时 LV_LABEL_LONG_DOT 会先折行再裁切，
       长 WiFi 名会变成"两行、第二行被切一半"（现场截图就是这样） */
    lv_obj_set_height(t, 20);
    lv_label_set_long_mode(t, LV_LABEL_LONG_DOT);

    /* 3 右值 */
    lv_obj_t *v = uik_label(row, value ? value : "", p->dim, &font_puhui_16_4,
                            w - 80, (h - 20) / 2, 56, LV_TEXT_ALIGN_RIGHT);
    lv_obj_set_height(v, 20);
    lv_label_set_long_mode(v, LV_LABEL_LONG_DOT);

    /* 4 箭头：矢量 chevron。行值行/返回行不画（opa=0） */
    lv_obj_t *chev = lv_line_create(row);
    lv_obj_remove_style_all(chev);
    lv_line_set_points(chev, s_chev_pts, 3);
    lv_obj_set_pos(chev, w - 17, (h - 10) / 2);
    lv_obj_set_style_line_width(chev, 2, 0);
    lv_obj_set_style_line_rounded(chev, true, 0);
    lv_obj_set_style_line_color(chev, lv_color_hex(p->dim), 0);
    lv_obj_set_style_line_opa(chev, style == UIK_ROW_ACTION ? 110 : 0, 0);
    lv_obj_remove_flag(chev, LV_OBJ_FLAG_CLICKABLE);

    uik_row_set(row, title, value, selected, style == UIK_ROW_DANGER);
    return row;
}

void uik_row_title_marquee(lv_obj_t *row, bool enable)
{
    if (!row || !lv_obj_is_valid(row)) return;
    lv_obj_t *t = lv_obj_get_child(row, 2);
    if (!t || !lv_obj_is_valid(t)) return;

    if (!enable) {
        lv_label_set_long_mode(t, LV_LABEL_LONG_DOT);
        return;
    }
    /* 循环滚动：宽度固定（uik_row 已设），只在文字真的超宽时才会动 */
    lv_label_set_long_mode(t, LV_LABEL_LONG_SCROLL_CIRCULAR);
    lv_obj_set_style_anim_duration(t, 8000, 0);   /* 一圈 8s，慢一点好读 */
}

void uik_row_set(lv_obj_t *row, const char *title, const char *value,
                 bool selected, bool danger)
{
    if (!row || !lv_obj_is_valid(row)) return;
    const ui_palette_t *p = ui_theme_palette();

    lv_obj_t *bar = lv_obj_get_child(row, 0);
    lv_obj_t *plate = lv_obj_get_child(row, 1);
    /* 行内子对象：0 焦点条 / 1 字标底板 / 2 主文本 / 3 右值 / 4 箭头
       （字标是 plate 的子对象，不在 row 的直属子对象里，不能按行索引取） */
    lv_obj_t *plate_lbl = plate ? lv_obj_get_child(plate, 0) : NULL;
    lv_obj_t *t = lv_obj_get_child(row, 2);
    lv_obj_t *v = lv_obj_get_child(row, 3);

    lv_obj_set_style_bg_color(row, lv_color_hex(selected ? p->card_sel : p->card), 0);
    /* UI 3.0：白卡 + 1px 描边常驻。浅底上 card(FFFFFF) 与 bg 只差几个色阶，
       不描边就"糊"成一片；选中时描边转强调色，不再靠左侧竖条指位置。 */
    lv_obj_set_style_border_color(row,
        lv_color_hex(selected ? p->accent : p->border), 0);
    lv_obj_set_style_border_width(row, 1, 0);

    (void)bar;   /* 焦点条已废弃，保持隐藏 */

    if (plate && !lv_obj_has_flag(plate, LV_OBJ_FLAG_HIDDEN)) {
        /* 图标底永远淡色：选中只换行的底色和描边，图标跟着翻实心会闪 */
        uint32_t plate_bg = danger ? p->track : p->accent_bg;
        uint32_t plate_fg = danger ? p->danger : p->accent;
        lv_obj_set_style_bg_color(plate, lv_color_hex(plate_bg), 0);
        lv_obj_set_style_border_color(plate, lv_color_hex(plate_fg), 0);
        lv_obj_set_style_border_opa(plate, danger ? 64 : 44, 0);
        if (plate_lbl) lv_obj_set_style_text_color(plate_lbl, lv_color_hex(plate_fg), 0);
        back_arrow_color(plate, plate_fg);   /* 返回行的箭头跟着同一语义色 */
    }

    /* 4 箭头：选中转强调色（design: on 态 chevron 用主色 70%） */
    lv_obj_t *chev = lv_obj_get_child(row, 4);
    if (chev && lv_obj_is_valid(chev)) {
        lv_obj_set_style_line_color(chev, lv_color_hex(selected ? p->accent : p->dim), 0);
    }
    if (t) {
        if (title) lv_label_set_text(t, title);
        lv_obj_set_style_text_color(t,
            lv_color_hex(danger ? p->danger : (selected ? p->text_strong : p->text)), 0);
    }
    if (v) {
        if (value) lv_label_set_text(v, value);
        lv_obj_set_style_text_color(v,
            lv_color_hex(selected ? p->accent : p->dim), 0);
    }
}

/* ---------- 卡片 / 胶囊 / 头像 / 弹窗 ---------- */

lv_obj_t *uik_card(lv_obj_t *parent, int x, int y, int w, int h,
                   uint32_t border_color, int radius)
{
    lv_obj_t *c = lv_obj_create(parent);
    lv_obj_remove_style_all(c);
    lv_obj_set_pos(c, x, y);
    lv_obj_set_size(c, w, h);
    lv_obj_set_style_bg_color(c, lv_color_hex(ui_theme_palette()->card), 0);
    lv_obj_set_style_bg_opa(c, LV_OPA_COVER, 0);
    lv_obj_set_style_radius(c, radius, 0);
    lv_obj_set_style_border_width(c, 1, 0);
    lv_obj_set_style_border_color(c, lv_color_hex(border_color), 0);
    lv_obj_clear_flag(c, LV_OBJ_FLAG_SCROLLABLE);
    return c;
}

void uik_pill_set(lv_obj_t *pill, const char *text, bool selected, bool danger)
{
    if (!pill || !lv_obj_is_valid(pill)) return;
    const ui_palette_t *p = ui_theme_palette();
    uint32_t bg = selected ? (danger ? p->danger : p->accent) : p->card;
    uint32_t fg = selected ? (danger ? p->on_danger : p->on_accent)
                           : (danger ? p->danger : p->text);
    lv_obj_set_style_bg_opa(pill, LV_OPA_COVER, 0);
    lv_obj_set_style_bg_color(pill, lv_color_hex(bg), 0);
    lv_obj_set_style_border_color(pill,
        lv_color_hex(selected ? bg : (danger ? p->danger : p->border)), 0);
    lv_obj_t *t = lv_obj_get_child(pill, 0);
    if (t) {
        if (text) lv_label_set_text(t, text);
        lv_obj_set_style_text_color(t, lv_color_hex(fg), 0);
    }
}

lv_obj_t *uik_pill(lv_obj_t *parent, int x, int y, int w, int h,
                   const char *text, bool selected, bool danger)
{
    lv_obj_t *b = lv_obj_create(parent);
    lv_obj_remove_style_all(b);
    lv_obj_set_pos(b, x, y);
    lv_obj_set_size(b, w, h);
    lv_obj_set_style_radius(b, h / 2, 0);
    lv_obj_set_style_border_width(b, 1, 0);
    lv_obj_clear_flag(b, LV_OBJ_FLAG_SCROLLABLE);
    lv_obj_t *t = uik_label(b, text ? text : "", 0, &font_puhui_16_4, 0, 0, 0,
                            LV_TEXT_ALIGN_LEFT);
    lv_obj_align(t, LV_ALIGN_CENTER, 0, 0);
    uik_pill_set(b, text, selected, danger);
    return b;
}

lv_obj_t *uik_avatar(lv_obj_t *parent, int x, int y, int size,
                     const char *text, bool selected)
{
    const ui_palette_t *p = ui_theme_palette();
    lv_obj_t *av = lv_obj_create(parent);
    lv_obj_remove_style_all(av);
    lv_obj_set_pos(av, x, y);
    lv_obj_set_size(av, size, size);
    lv_obj_set_style_radius(av, LV_RADIUS_CIRCLE, 0);
    lv_obj_set_style_bg_color(av, lv_color_hex(selected ? p->accent : p->accent_bg), 0);
    lv_obj_set_style_bg_opa(av, LV_OPA_COVER, 0);
    lv_obj_clear_flag(av, LV_OBJ_FLAG_SCROLLABLE);
    lv_obj_t *l = uik_label(av, text ? text : "", 0,
                            size >= 40 ? &font_puhui_22_4 : &font_puhui_16_4,
                            0, 0, 0, LV_TEXT_ALIGN_LEFT);
    lv_obj_set_style_text_color(l,
        lv_color_hex(selected ? p->on_accent : p->accent), 0);
    lv_obj_align(l, LV_ALIGN_CENTER, 0, 0);
    return av;
}

lv_obj_t *uik_modal(lv_obj_t *parent, int w, int h, uint32_t border_color,
                    lv_obj_t **card_out)
{
    const ui_palette_t *p = ui_theme_palette();
    lv_obj_t *mask = lv_obj_create(parent);
    lv_obj_remove_style_all(mask);
    lv_obj_set_pos(mask, 0, 0);
    /* 遮罩铺满父对象（运行时逻辑分辨率），不再按 240×240 写死：
       320×240 横屏下固定 240 宽会只盖住左边 3/4，卡片也跟着偏左 */
    lv_obj_set_size(mask, LV_PCT(100), LV_PCT(100));
    lv_obj_set_style_bg_color(mask, lv_color_hex(p->overlay), 0);
    lv_obj_set_style_bg_opa(mask, LV_OPA_70, 0);
    lv_obj_set_style_radius(mask, 0, 0);
    lv_obj_clear_flag(mask, LV_OBJ_FLAG_SCROLLABLE);

    lv_obj_t *card = uik_card(mask, 0, 0, w, h, border_color, 20);
    lv_obj_center(card);
    if (card_out) *card_out = card;
    return mask;
}
