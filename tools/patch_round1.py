# -*- coding: utf-8 -*-
"""本轮 UI 调整：电量横向胶囊 / 聊天头像首字 / 切页暂停重绘 / 双缓冲"""
import io
import sys

P = "main/eeui_port.cpp"

with io.open(P, "r", encoding="utf-8", newline="") as f:
    src = f.read()
orig_len = len(src)


def rep(old, new, tag):
    global src
    n = src.count(old)
    if n != 1:
        print("FAIL %s: 命中 %d 次" % (tag, n))
        print("---\n%s\n---" % old[:500])
        sys.exit(1)
    src = src.replace(old, new, 1)
    print("ok %s" % tag)


# ---------------- 1. 删掉旧闪电顶点 + 竖版偏移函数 ----------------
rep(
    """// 闪电折线顶点（lv_line 非 mutable 接口只保存指针，必须是静态存储）
static lv_point_precise_t s_bolt_pts[4];
static lv_timer_t *s_bolt_timer = NULL;

// 位置计算（对齐 Arduino eeui.cpp get_bat_offset）
static int get_bat_offset(int percent)
{
    if (percent < 100 && percent > 10) return 48;
    else if (percent < 10) return 40;
    else return 52;  // 100%
}""",
    """static lv_timer_t *s_bolt_timer = NULL;""",
    "bolt-pts",
)

# ---------------- 2. 电量整段重写（竖电池 -> 横向胶囊） ----------------
start_mark = "// ==================== 电量 ===================="
end_mark = "void eeui_port_hide_battery(void)"
i0 = src.find(start_mark)
i1 = src.find(end_mark)
assert i0 > 0 and i1 > i0, "battery section not found"

NEW_BAT = '''// ==================== 电量 ====================
// 横向胶囊电池，和桌面顶栏同一套画法：22x12 外框 + 右侧正极 + 内嵌电量条 + 数字。
// 旧版是 12x16 竖电池 + 竖闪电，和桌面图标是两个体系；统一成横胶囊后两处观感一致。
#define BAT_W 22
#define BAT_H 12
#define BAT_TERM_W 2
#define BAT_TERM_H 6

/* 整组（胶囊 + 正极 + 数字）右对齐：给数字留 30px，三位数也顶不出去 */
static int bat_group_x(void)
{
    return s_screen_width - 56;
}

// 充电动画（400ms 一帧）：电量条按“当前电量 ↔ 55%”律动。
// 12px 高的胶囊里画不下能被认出来的闪电，用横向伸缩表达“正在充”更清楚。
static void battery_bolt_timer_cb(lv_timer_t *timer)
{
    static bool phase = false;
    phase = !phase;
    if (!s_bat_ui.fill || !lv_obj_is_valid(s_bat_ui.fill)) return;
    int max_w = BAT_W - 4;
    int target = max_w * s_bat_ui.percent / 100;
    if (target < 2) target = 2;
    int w = phase ? target : target * 55 / 100;
    if (w < 2) w = 2;
    lv_obj_set_size(s_bat_ui.fill, w, BAT_H - 4);
    lv_obj_set_style_bg_color(s_bat_ui.fill, lv_color_make(255, 200, 0), 0);
    lv_obj_set_style_bg_opa(s_bat_ui.fill, LV_OPA_COVER, 0);
}

// 恢复放电态电量条（充电动画期间尺寸/颜色被改写，结束时要还原）
static void battery_fill_restore(void)
{
    if (!s_bat_ui.fill || !lv_obj_is_valid(s_bat_ui.fill)) return;
    int w = (BAT_W - 4) * s_bat_ui.percent / 100;
    if (w < 2) w = 2;
    lv_obj_set_size(s_bat_ui.fill, w, BAT_H - 4);
    lv_obj_set_pos(s_bat_ui.fill, s_bat_ui.x + 2, s_bat_ui.y + 2);
    lv_obj_set_style_bg_color(s_bat_ui.fill,
        s_bat_ui.percent <= 20 ? lv_color_make(255, 0, 0) : lv_color_make(0, 180, 80), 0);
    lv_obj_set_style_bg_opa(s_bat_ui.fill, LV_OPA_COVER, 0);
}

void eeui_port_set_charging(bool charging)
{
    s_bat_ui.charging = charging;
    if (!s_lvgl_ready) return;
    // LVGL 可能正在解码 GIF 等长任务，锁超时放宽；拿不到锁时下次轮询会自动重试
    if (!lvgl_lock(500)) return;

    if (charging) {
        if (s_bat_ui.fill && lv_obj_is_valid(s_bat_ui.fill)) {
            lv_obj_set_style_bg_color(s_bat_ui.fill, lv_color_make(255, 200, 0), 0);
        }
        if (!s_bolt_timer) {
            s_bolt_timer = lv_timer_create(battery_bolt_timer_cb, 400, NULL);
        }
    } else {
        // 注意：不能用 bolt 是否存在作为条件。hide_battery() 等路径可能已经删掉它，
        // 若以此跳过清理，定时器会继续运行导致拔电后电量条一直脉冲闪烁。
        if (s_bat_ui.bolt) {
            if (lv_obj_is_valid(s_bat_ui.bolt)) lv_obj_delete(s_bat_ui.bolt);
            s_bat_ui.bolt = NULL;
        }
        if (s_bolt_timer) {
            lv_timer_delete(s_bolt_timer);
            s_bolt_timer = NULL;
        }
        battery_fill_restore();
        lvgl_unlock();
        return;
    }

    ui_reorder_layers();
    lvgl_unlock();
}

int eeui_port_render_battery(int percent)
{
    if (s_ui_suspended) return 0;
    if (!s_lvgl_ready) return 0;
    if (percent < 0) percent = 0;
    if (percent > 100) percent = 100;

    if (lvgl_lock(100)) {
        s_bat_ui.percent = percent;
        bool is_low_bat = (percent <= 20);
        /* 和桌面顶栏同一基线：胶囊 y=4、高 12，中心 10，和 16px 数字的视觉中线齐平 */
        int x = bat_group_x();
        int y = 4;
        int fill_w = (BAT_W - 4) * percent / 100;
        if (fill_w < 2) fill_w = 2;

        if (s_bat_ui.body == NULL) {
            // 胶囊外框
            s_bat_ui.body = lv_obj_create(s_container);
            lv_obj_set_size(s_bat_ui.body, BAT_W, BAT_H);
            lv_obj_set_style_radius(s_bat_ui.body, 3, 0);
            lv_obj_set_style_border_width(s_bat_ui.body, 1, 0);
            lv_obj_set_style_border_color(s_bat_ui.body, lv_color_make(80, 80, 80), 0);
            lv_obj_set_style_bg_color(s_bat_ui.body, lv_color_white(), 0);
            lv_obj_set_style_bg_opa(s_bat_ui.body, LV_OPA_TRANSP, 0);
            lv_obj_set_style_pad_all(s_bat_ui.body, 0, 0);
            lv_obj_remove_flag(s_bat_ui.body, LV_OBJ_FLAG_SCROLLABLE);

            // 正极（右侧小方块）
            s_bat_ui.top = lv_obj_create(s_container);
            lv_obj_set_size(s_bat_ui.top, BAT_TERM_W, BAT_TERM_H);
            lv_obj_set_style_radius(s_bat_ui.top, 1, 0);
            lv_obj_set_style_border_width(s_bat_ui.top, 0, 0);
            lv_obj_set_style_bg_color(s_bat_ui.top, lv_color_make(80, 80, 80), 0);
            lv_obj_set_style_bg_opa(s_bat_ui.top, LV_OPA_COVER, 0);
            lv_obj_remove_flag(s_bat_ui.top, LV_OBJ_FLAG_SCROLLABLE);

            // 内部电量条（后建，压在框内）
            s_bat_ui.fill = lv_obj_create(s_container);
            lv_obj_set_style_radius(s_bat_ui.fill, 1, 0);
            lv_obj_set_style_border_width(s_bat_ui.fill, 0, 0);
            lv_obj_remove_flag(s_bat_ui.fill, LV_OBJ_FLAG_SCROLLABLE);

            // 数字：只显示数值，不带百分号（% 在 16px 下又宽又碎）
            s_bat_ui.label = lv_label_create(s_container);
            lv_obj_set_style_text_font(s_bat_ui.label, &font_puhui_16_4, 0);
            lv_obj_set_style_text_color(s_bat_ui.label, lv_color_make(80, 80, 80), 0);
        }

        lv_obj_set_pos(s_bat_ui.body, x, y);
        lv_obj_set_pos(s_bat_ui.top, x + BAT_W, y + (BAT_H - BAT_TERM_H) / 2);
        lv_obj_set_pos(s_bat_ui.fill, x + 2, y + 2);
        lv_obj_set_size(s_bat_ui.fill, fill_w, BAT_H - 4);

        char buf[8];
        snprintf(buf, sizeof(buf), "%d", percent);
        lv_label_set_text(s_bat_ui.label, buf);
        lv_obj_set_pos(s_bat_ui.label, x + BAT_W + 6, y - 4);

        // 低电量红色，正常绿色，充电中黄色（与放电态明显区分）
        lv_color_t fill_color = is_low_bat ? lv_color_make(255, 0, 0) : lv_color_make(0, 180, 80);
        if (s_bat_ui.charging) fill_color = lv_color_make(255, 200, 0);
        lv_obj_set_style_bg_color(s_bat_ui.fill, fill_color, 0);
        lv_obj_set_style_bg_opa(s_bat_ui.fill, LV_OPA_COVER, 0);

        s_bat_ui.x = x;
        s_bat_ui.y = y;

        ui_reorder_layers();
        lvgl_unlock();
        return 1;
    }
    return 0;
}

'''

src = src[:i0] + NEW_BAT + src[i1:]
print("ok battery-section")

# ---------------- 3. 桌面电量胶囊：去掉百分号 + 收窄 ----------------
rep(
    '''            char buf[16];
            snprintf(buf, sizeof(buf), "%d%%", pct);
            lv_label_set_text(s_launcher_bat_label, buf);''',
    '''            char buf[16];
            /* 只显示数字：16px 下 "%" 又宽又碎，胶囊里显脏 */
            snprintf(buf, sizeof(buf), "%d", pct);
            lv_label_set_text(s_launcher_bat_label, buf);''',
    "launcher-bat-text",
)

rep(
    '''        lv_obj_set_pos(s_launcher_bat_fill, 184, 9);
        lv_obj_set_size(s_launcher_bat_fill, 44, 18);''',
    '''        lv_obj_set_pos(s_launcher_bat_fill, 188, 9);
        lv_obj_set_size(s_launcher_bat_fill, 38, 18);''',
    "launcher-bat-size",
)

# ---------------- 4. 聊天头像：显示名字首字 ----------------
rep(
    '''static void chat_build_avatar(lv_obj_t *row, bool mine)
{
    const ui_palette_t *pal = ui_theme_palette();
    lv_obj_t *av = lv_obj_create(row);
    lv_obj_remove_style_all(av);
    lv_obj_set_size(av, 24, 24);
    lv_obj_set_style_radius(av, LV_RADIUS_CIRCLE, 0);
    lv_obj_set_style_bg_color(av, lv_color_hex(mine ? pal->accent : pal->dim), 0);
    lv_obj_set_style_bg_opa(av, LV_OPA_COVER, 0);
    lv_obj_clear_flag(av, LV_OBJ_FLAG_SCROLLABLE);
}''',
    '''static void chat_build_avatar(lv_obj_t *row, bool mine)
{
    const ui_palette_t *pal = ui_theme_palette();
    lv_obj_t *av = lv_obj_create(row);
    lv_obj_remove_style_all(av);
    lv_obj_set_size(av, 24, 24);
    lv_obj_set_style_radius(av, LV_RADIUS_CIRCLE, 0);
    lv_obj_set_style_bg_color(av, lv_color_hex(mine ? pal->accent : pal->dim), 0);
    lv_obj_set_style_bg_opa(av, LV_OPA_COVER, 0);
    lv_obj_clear_flag(av, LV_OBJ_FLAG_SCROLLABLE);

    /* 首字头像：好友取名字第一个字（和好友列表同一个取字函数），自己固定「我」。
       之前这里只有一个纯色圆，空得像加载失败。 */
    lv_obj_t *t = lv_label_create(av);
    lv_obj_set_style_text_font(t, &font_puhui_16_4, 0);
    lv_obj_set_style_text_color(t, lv_color_hex(0xFFFFFF), 0);
    lv_obj_align(t, LV_ALIGN_CENTER, 0, 0);
    if (mine) {
        lv_label_set_text(t, "我");
    } else if (s_chat_peer_initial[0]) {
        lv_label_set_text(t, s_chat_peer_initial);
    } else {
        lv_label_set_text(t, "友");
    }
}''',
    "chat-avatar",
)

rep(
    '''/* 头像（24px 圆）：微信布局——好友头像在气泡左，自己头像在气泡右。
   头像颜色随主题：自己 = 强调色，好友 = 次要色；气泡配色固定微信绿/白。 */''',
    '''/* 头像（24px 圆）：微信布局——好友头像在气泡左，自己头像在气泡右。
   头像颜色随主题：自己 = 强调色，好友 = 次要色；气泡配色固定微信绿/白。
   头像里放名字首字，由 s_chat_peer_initial 缓存（每帧从标题重算一次）。 */
static char s_chat_peer_initial[8] = {0};''',
    "chat-avatar-comment",
)

rep(
    '''    /* 重建气泡列表 */
    lv_obj_clean(s_chat_list);''',
    '''    /* 好友首字：标题就是对方名字，每帧刷新一次（服务端改名后能跟着变） */
    ic_avatar_first_char(title, s_chat_peer_initial, sizeof(s_chat_peer_initial));

    /* 重建气泡列表 */
    lv_obj_clean(s_chat_list);''',
    "chat-avatar-init",
)

# ---------------- 5. 切页时暂停重绘 ----------------
rep(
    '''static void lvgl_task(void *arg)
{''',
    '''/* ==================== 切页期间暂停重绘 ====================
 * 切页 = 删旧页面 + 建新页面，这两步在**不同任务**里完成，中间必然会给 LVGL
 * 任务让出 CPU，于是插进一次"只有背景"的刷新；再加上一屏 240x240 走条带
 * 刷新，眼睛看到的就是"先白闪，再从上到下刷一遍"。
 *
 * 做法：切页开始时把屏幕刷新定时器暂停。ST7789 自带 GRAM，暂停期间面板继续
 * 显示上一帧，屏幕上什么都不会跳；等新页面建好再恢复，一次只画最终状态。
 * 用时间戳做兜底：任何异常路径最多冻结 ms 毫秒，lvgl_task 每圈都会检查并自动恢复，
 * 不存在"永久冻屏"的风险。 */
static int64_t s_paint_hold_until = 0;

static void paint_hold_apply_locked(bool hold)
{
    lv_timer_t *rt = lv_display_get_refr_timer(NULL);
    if (!rt) return;
    if (hold) {
        lv_timer_pause(rt);
    } else {
        lv_timer_resume(rt);
    }
}

extern "C" void eeui_port_paint_hold(uint32_t ms)
{
    if (!s_lvgl_ready || !s_display) return;
    if (!eeui_port_lvgl_lock(80)) return;
    s_paint_hold_until = esp_timer_get_time() + (int64_t)(ms ? ms : 250) * 1000;
    paint_hold_apply_locked(true);
    eeui_port_lvgl_unlock();
}

extern "C" void eeui_port_paint_release(void)
{
    if (!s_lvgl_ready || !s_display) return;
    if (!eeui_port_lvgl_lock(80)) return;
    if (s_paint_hold_until != 0) {
        s_paint_hold_until = 0;
        paint_hold_apply_locked(false);
    }
    eeui_port_lvgl_unlock();
}

/* 到点自动恢复（在 LVGL 任务持锁时调用） */
static void paint_hold_poll_locked(void)
{
    if (s_paint_hold_until == 0) return;
    if (esp_timer_get_time() < s_paint_hold_until) return;
    s_paint_hold_until = 0;
    paint_hold_apply_locked(false);
}

static void lvgl_task(void *arg)
{''',
    "paint-hold-def",
)

rep(
    '''            ui_pending_poll_locked();
            lv_timer_handler();''',
    '''            ui_pending_poll_locked();
            paint_hold_poll_locked();
            lv_timer_handler();''',
    "paint-hold-poll",
)

# 菜单被删：短暂冻结，等新页面建好再一次画完
rep(
    '''extern "C" void eeui_port_hide_launcher(void)
{
    if (!eeui_port_lvgl_lock(300)) return;''',
    '''extern "C" void eeui_port_hide_launcher(void)
{
    /* 删菜单后紧接着要建目标页面：先冻结重绘，避免中间闪一帧空背景 */
    eeui_port_paint_hold(400);
    if (!eeui_port_lvgl_lock(300)) return;''',
    "hold-hide-launcher",
)

# 菜单建好：立刻放行重绘
rep(
    '''    launcher_set_refr_period(LAUNCHER_REFR_FAST_MS);
    if (selected != s_launcher_sel) {''',
    '''    launcher_set_refr_period(LAUNCHER_REFR_FAST_MS);
    eeui_port_paint_release();
    if (selected != s_launcher_sel) {''',
    "release-show-launcher",
)

# ---------------- 6. 显示缓冲：带双缓冲的逐级回退 ----------------
rep(
    '''    bool tall_panel = (s_screen_height >= 320);
    static const int s_rows_tall[]   = {20, 10};
    static const int s_rows_normal[] = {10};
    const int *rows_cand  = tall_panel ? s_rows_tall : s_rows_normal;
    const size_t rows_cnt = tall_panel ? 2 : 1;
    size_t buf_size = 0;
    int buf_rows = 0;
    for (size_t i = 0; i < rows_cnt; i++) {
        int rows = rows_cand[i];
        if (rows > s_screen_height) continue;
        size_t bs = (size_t)s_screen_width * (size_t)rows * 2;
        s_buf1 = (uint8_t *)heap_caps_malloc(bs, MALLOC_CAP_INTERNAL | MALLOC_CAP_DMA);
        if (s_buf1) { buf_size = bs; buf_rows = rows; break; }
    }
    s_buf2 = NULL;
    if (!s_buf1) {
        ESP_LOGE(TAG, "显示缓冲区分配失败");
        xSemaphoreGiveRecursive(s_lvgl_mutex);
        vSemaphoreDelete(s_lvgl_mutex); s_lvgl_mutex = NULL;
        return ESP_FAIL;
    }
    /* 第二块做双缓冲：LVGL 渲染下一块的同时 DMA 在发上一块，省掉串行等待。
       只给 320 高屏尝试（240 高板型内存紧且本来够快）；分配失败就退回单缓冲。 */
    if (tall_panel) {
        s_buf2 = (uint8_t *)heap_caps_malloc(buf_size, MALLOC_CAP_INTERNAL | MALLOC_CAP_DMA);
    }''',
    '''    /* 候选行数：从大到小试。行数越大条带越少（每带一次 CASET/RASET/RAMWR +
       CS 翻转），240x240 一屏从 24 带降到 15 带，命令开销直接砍掉四成。
       每一档都尽量拿到**两块**：双缓冲让 LVGL 渲染下一块和 DMA 发上一块并行，
       切页那种整屏重绘能再快 30% 左右（原来只有 320 高屏才有双缓冲，
       而切换卡顿恰恰主要发生在 240x240 的 VOX3 上）。
       一律内部 RAM：esp_lcd 走的 GPSPI DMA 对 PSRAM 缓冲会退化成每次 malloc+memcpy，
       既慢又容易把内部堆打碎。分不到就逐级退，最后退回原来的 10 行单缓冲。 */
    static const int s_rows_cand[] = {20, 16, 12, 10};
    const size_t rows_cnt = sizeof(s_rows_cand) / sizeof(s_rows_cand[0]);
    size_t buf_size = 0;
    int buf_rows = 0;
    for (size_t i = 0; i < rows_cnt && s_buf1 == NULL; i++) {
        int rows = s_rows_cand[i];
        if (rows > s_screen_height) continue;
        size_t bs = (size_t)s_screen_width * (size_t)rows * 2;
        uint8_t *b1 = (uint8_t *)heap_caps_malloc(bs, MALLOC_CAP_INTERNAL | MALLOC_CAP_DMA);
        if (!b1) continue;
        uint8_t *b2 = (uint8_t *)heap_caps_malloc(bs, MALLOC_CAP_INTERNAL | MALLOC_CAP_DMA);
        s_buf1 = b1;
        s_buf2 = b2;          /* 可能是 NULL：那就单缓冲 */
        buf_size = bs;
        buf_rows = rows;
        if (!b2) ESP_LOGW(TAG, "双缓冲分配失败，%d 行改单缓冲", rows);
    }
    if (!s_buf1) {
        ESP_LOGE(TAG, "显示缓冲区分配失败");
        xSemaphoreGiveRecursive(s_lvgl_mutex);
        vSemaphoreDelete(s_lvgl_mutex); s_lvgl_mutex = NULL;
        return ESP_FAIL;
    }''',
    "double-buffer",
)

with io.open(P, "w", encoding="utf-8", newline="") as f:
    f.write(src)
print("written %s (%d -> %d bytes)" % (P, orig_len, len(src)))
