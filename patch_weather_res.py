# -*- coding: utf-8 -*-
import sys

P = r"C:/Users/23624/Desktop/esp32-xiaoming/esp-ai-idf-client/main/weather_app.c"
raw = open(P, "rb").read()
crlf = b"\r\n" in raw
s = raw.decode("utf-8").replace("\r\n", "\n")
n = 0

def sub(old, new, tag):
    global s, n
    if old not in s:
        print("FAIL [" + tag + "]")
        sys.exit(1)
    s = s.replace(old, new, 1)
    n += 1
    print("  ok " + tag)

# ── 1. 基准换算 helper，取代原来的单一 s_base ──
sub("""static int s_base;              /* 版式竖向居中偏移（240 屏为 0） */""",
"""/* 版式基准 240x240。各分辨率（240x320 等）按比例换算：
   横向按屏宽、纵向按屏高，整块版式一起拉开，元素相对位置不变。 */
static int s_lw = W_APP_W;
static int s_lh = W_APP_H;
static inline int LX(int x) { return (int)((long)x * s_lw / W_APP_W); }
static inline int LY(int y) { return (int)((long)y * s_lh / W_APP_H); }""",
"基准换算 helper")

# ── 2. 天光轨道按屏幕比例 ──
sub("""        s->sun_x = (int)(SKY_XE + p * (SKY_XW - SKY_XE));
        s->sun_y = (int)(SKY_Y_HOR - s->sun_ele * (SKY_Y_HOR - SKY_Y_TOP));""",
"""        s->sun_x = (int)(LX(SKY_XE) + p * (LX(SKY_XW) - LX(SKY_XE)));
        s->sun_y = (int)(LY(SKY_Y_HOR) - s->sun_ele * (LY(SKY_Y_HOR) - LY(SKY_Y_TOP)));""",
"太阳轨道")

sub("""        s->moon_x = (int)(SKY_XE + mp * (SKY_XW - SKY_XE));
        s->moon_y = (int)(SKY_Y_HOR - ele * (SKY_Y_HOR - SKY_Y_TOP));""",
"""        s->moon_x = (int)(LX(SKY_XE) + mp * (LX(SKY_XW) - LX(SKY_XE)));
        s->moon_y = (int)(LY(SKY_Y_HOR) - ele * (LY(SKY_Y_HOR) - LY(SKY_Y_TOP)));""",
"月亮轨道")

# ── 3. 雾团按屏幕比例 ──
sub("""        fog_wisp(s_fog_box[i][0], s_fog_box[i][1], s_fog_box[i][2], s_fog_box[i][3],
                 s_fog_op[i], s_fog_amp[i], s_fog_ph[i]);""",
"""        fog_wisp(LX(s_fog_box[i][0]), LY(s_fog_box[i][1]),
                 LX(s_fog_box[i][2]), LY(s_fog_box[i][3]),
                 s_fog_op[i], s_fog_amp[i], s_fog_ph[i]);""",
"雾团缩放")

# ── 4. 天体与星点：sky_calc 已给屏幕坐标，不再叠 s_base ──
sub("""        sun_paint(sk->sun_x, sk->sun_y + s_base, sk->sun_ele);""",
    """        sun_paint(sk->sun_x, sk->sun_y, sk->sun_ele);""", "太阳绘制")
sub("""        moon_paint(sk->moon_x, sk->moon_y + s_base);""",
    """        moon_paint(sk->moon_x, sk->moon_y);""", "月亮绘制")
sub("""            int x = 10 + (int)(esp_random() % 200);
            int y = 6 + (int)(esp_random() % 118);
            lv_obj_t *dot = mk_box(s_fx, x, y + s_base, 2 + r * 2, 2 + r * 2);""",
"""            int x = LX(10 + (int)(esp_random() % 200));
            int y = LY(6 + (int)(esp_random() % 118));
            lv_obj_t *dot = mk_box(s_fx, x, y, 2 + r * 2, 2 + r * 2);""", "星点")

sub("""    if (sk.sun_up) sun_paint(sk.sun_x, sk.sun_y + s_base, sk.sun_ele);
    if (sk.moon_up) moon_paint(sk.moon_x, sk.moon_y + s_base);""",
"""    if (sk.sun_up) sun_paint(sk.sun_x, sk.sun_y, sk.sun_ele);
    if (sk.moon_up) moon_paint(sk.moon_x, sk.moon_y);""", "定时器重绘天体")

# ── 5. build_ui：记录屏尺寸，去掉居中偏移 ──
sub("""    int sw = lv_obj_get_width(lv_scr_act());
    int sh = lv_obj_get_height(lv_scr_act());
    /* 240x320 屏：整块版式竖向居中，不把多出来的高度全堆在底部 */
    int base = (sh - W_APP_H) / 2;
    if (base < 0) base = 0;
    s_base = base;""",
"""    int sw = lv_obj_get_width(lv_scr_act());
    int sh = lv_obj_get_height(lv_scr_act());
    /* 记录本屏尺寸：后续所有坐标走 LX/LY 换算（240x320 即整体纵向拉开） */
    if (sw < 1) sw = W_APP_W;
    if (sh < 1) sh = W_APP_H;
    s_lw = sw;
    s_lh = sh;""", "build_ui 尺寸")

# ── 6. 底图铺满（非等比缩放，跟着版式一起拉开）──
sub("""    /* 背景插画铺满（240x240 屏即 1:1；非标屏幕跟着版式一起居中） */
    s_bg = lv_image_create(s_root);
    lv_image_set_src(s_bg, &weather_bg);
    lv_obj_set_pos(s_bg, (sw - W_APP_W) / 2, base);""",
"""    /* 背景插画铺满：横向按屏宽、纵向按屏高缩放（240x240 屏即 1:1）。
       240x320 上纵向拉伸到 320，插画元素与文字同步拉开，不会露出底色条。 */
    s_bg = lv_image_create(s_root);
    lv_image_set_src(s_bg, &weather_bg);
    lv_image_set_scale_x(s_bg, (uint32_t)(256 * sw / W_APP_W));
    lv_image_set_scale_y(s_bg, (uint32_t)(256 * sh / W_APP_H));
    lv_obj_set_pos(s_bg, 0, 0);""", "底图铺满")

# ── 7. 顶栏 / 大温度 / 体感 ──
sub("""                     14, base + 10, 0, LV_TEXT_ALIGN_LEFT);""",
    """                     LX(14), LY(10), 0, LV_TEXT_ALIGN_LEFT);""", "城市")
sub("""    s_time = mk_text(s_root, "--:--", &font_puhui_16_4, C_TEXT, true, 0, base + 10, 0,""",
    """    s_time = mk_text(s_root, "--:--", &font_puhui_16_4, C_TEXT, true, 0, LY(10), 0,""", "时间")
sub("""    lv_obj_align(s_time.l, LV_ALIGN_TOP_RIGHT, -14, base + 10);
    if (s_time.sh) lv_obj_align(s_time.sh, LV_ALIGN_TOP_RIGHT, -13, base + 11);""",
"""    lv_obj_align(s_time.l, LV_ALIGN_TOP_RIGHT, -LX(14), LY(10));
    if (s_time.sh) lv_obj_align(s_time.sh, LV_ALIGN_TOP_RIGHT, -LX(13), LY(11));""", "时间对齐")
sub("""                     12, base + 26, 0, LV_TEXT_ALIGN_LEFT);""",
    """                     LX(12), LY(26), 0, LV_TEXT_ALIGN_LEFT);""", "大温度")
sub("""                      14, base + 92, 0, LV_TEXT_ALIGN_LEFT);""",
    """                      LX(14), LY(92), 0, LV_TEXT_ALIGN_LEFT);""", "体感")

# ── 8. 三列 ──
sub("""    int col_x[3] = {14, sw / 2 - 30, sw - 74};""",
    """    int col_x[3] = {LX(14), sw / 2 - LX(30), sw - LX(74)};""", "三列横坐标")
sub("""                              col_x[i], base + 116, 60, LV_TEXT_ALIGN_CENTER);""",
    """                              col_x[i], LY(116), LX(60), LV_TEXT_ALIGN_CENTER);""", "三列标题")
sub("""                    col_x[0], base + 136, 60, LV_TEXT_ALIGN_CENTER);""",
    """                    col_x[0], LY(136), LX(60), LV_TEXT_ALIGN_CENTER);""", "湿度值")
sub("""                     col_x[1], base + 136, 60, LV_TEXT_ALIGN_CENTER);""",
    """                     col_x[1], LY(136), LX(60), LV_TEXT_ALIGN_CENTER);""", "风速值")
sub("""                     col_x[2], base + 136, 60, LV_TEXT_ALIGN_CENTER);""",
    """                     col_x[2], LY(136), LX(60), LV_TEXT_ALIGN_CENTER);""", "气压值")
sub("""        lv_obj_t *ln = mk_box(s_root, col_x[i] - 8, base + 118, 1, 32);""",
    """        lv_obj_t *ln = mk_box(s_root, col_x[i] - LX(8), LY(118), 1, LY(32));""", "分隔线")

# ── 9. 底部三卡片 ──
sub("""    static const int card_x[3] = {12, 86, 160};""",
    """    int card_x[3] = {LX(12), LX(86), LX(160)};""", "卡片横坐标")
sub("""        lv_obj_t *card = mk_box(s_root, card_x[i], base + 182, CARD_W, CARD_H);""",
    """        lv_obj_t *card = mk_box(s_root, card_x[i], LY(182), LX(CARD_W), LY(CARD_H));""", "卡片尺寸")
sub("""                             0, 7, CARD_W, LV_TEXT_ALIGN_CENTER);""",
    """                             0, LY(7), LX(CARD_W), LV_TEXT_ALIGN_CENTER);""", "卡片标签")
sub("""                             0, 27, CARD_W, LV_TEXT_ALIGN_CENTER);""",
    """                             0, LY(27), LX(CARD_W), LV_TEXT_ALIGN_CENTER);""", "卡片数值")

out = s.replace("\n", "\r\n") if crlf else s
open(P, "wb").write(out.encode("utf-8"))
print("OK: %d 处" % n)
