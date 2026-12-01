# -*- coding: utf-8 -*-
"""天光层：整屏平铺 → 纵向渐变。

现象：早上 06:39 实拍整屏蒙一层灰白，蓝天发灰、白云发粉、草地发黄。
成因：s_sky 把 0xE08A50 @ 88/255 平铺在整屏每一层上（35% 暖白），
      底图和文字全被这层糊掉。真实天光只在天空一侧，越近地平线越淡。

改法：
  1) 天光层改用竖向渐变，顶部满浓度、地平线附近淡到 0；
  2) 入夜后地面也要压暗（否则草地保持白天的亮绿，夜景是假的），
     让"底部浓度"随总浓度连续上升，跨昼夜没有硬跳；
  3) 晨昏关键帧浓度整体下调（88 → 64 这一档）；
  4) bg_is_light 的亮度估算跟着按上下均值折，别把晴天误判成浅底翻深字。
"""
import io, re, sys

P = 'esp-ai-idf-client/main/weather_app.c'
src = io.open(P, encoding='utf-8').read()
orig = src

# ── 1. 插入 sky_bottom_opa / sky_paint ───────────────────────────
anchor = '/* 颜色亮度（0..255，按人眼权重） */\n'
assert src.count(anchor) == 1, 'anchor lum_of 不唯一'

NEW_FUNCS = '''/* ── 天光层绘制 ─────────────────────────────────────────────
 *
 * 原来是整屏同一浓度平铺：早上 6:39 那档 0xE08A50 @ 88/255 等于给整张图
 * 盖了 35% 的暖白 —— 蓝天发灰、白云发粉、草地发黄，观感就是"蒙了层半透明
 * 白布"，实拍照片里一眼能看出来。天光本来只该作用在天空一侧，越靠近地平线
 * 越淡，所以改成竖向渐变。
 *
 * 但入夜后又不能只染天空：地面不压暗，草地会保持白天的亮绿，夜景是假的。
 * 于是让"底部浓度"随总浓度连续抬升（晨昏 ≈ 底部透明 → 深夜 ≈ 整屏压暗），
 * 跨昼夜时不会突然跳一层。
 */
static lv_grad_dsc_t s_sky_grad;    /* 必须 static：lv_style_set_bg_grad 只存指针 */

/* 渐变底端的浓度：夜里抬起来把地面也压暗 */
static lv_opa_t sky_bottom_opa(const sky_t *sk)
{
    if (sk->sky_opa < 2) return LV_OPA_TRANSP;
    float night = ((float)sk->sky_opa - 90.0f) / 60.0f;   /* 0=晨昏 1=入夜 */
    if (night < 0.0f) night = 0.0f;
    if (night > 1.0f) night = 1.0f;
    return (lv_opa_t)((float)sk->sky_opa * (0.12f + 0.72f * night) + 0.5f);
}

static void sky_paint(const sky_t *sk)
{
    if (!s_sky || !lv_obj_is_valid(s_sky)) return;

    /* 白天：天光完全不参与，留着透明层不影响绘制 */
    if (sk->sky_opa < 2) {
        lv_obj_set_style_bg_opa(s_sky, LV_OPA_TRANSP, 0);
        return;
    }

    lv_opa_t bot = sky_bottom_opa(sk);
    float night = ((float)sk->sky_opa - 90.0f) / 60.0f;
    if (night < 0.0f) night = 0.0f;
    if (night > 1.0f) night = 1.0f;

    memset(&s_sky_grad, 0, sizeof(s_sky_grad));
    s_sky_grad.dir = LV_GRAD_DIR_VER;
    s_sky_grad.stops_count = 2;
    s_sky_grad.stops[0].color = lv_color_hex(sk->sky_col);
    s_sky_grad.stops[0].opa   = sk->sky_opa;
    s_sky_grad.stops[0].frac  = 0;
    s_sky_grad.stops[1].color = lv_color_hex(sk->sky_col);
    s_sky_grad.stops[1].opa   = bot;
    /* 晨昏：150/255 ≈ 59% 高度淡到透明，正好落在地平线上；
       入夜后铺到屏幕底，把地面一起压暗 */
    s_sky_grad.stops[1].frac  = 150 + (int32_t)(105.0f * night);

    lv_obj_set_style_bg_color(s_sky, lv_color_hex(sk->sky_col), 0);
    lv_obj_set_style_bg_grad(s_sky, &s_sky_grad, 0);
    lv_obj_set_style_bg_opa(s_sky, LV_OPA_COVER, 0);
    lv_obj_invalidate(s_sky);
}

'''
src = src.replace(anchor, NEW_FUNCS + anchor, 1)

# ── 2. apply_weather_style：两行 → sky_paint ────────────────────
old_apply = '''    /* 天光层：晨昏夜的颜色和浓度全从这儿来 */
    if (s_sky && lv_obj_is_valid(s_sky)) {
        lv_obj_set_style_bg_color(s_sky, lv_color_hex(sk.sky_col), 0);
        lv_obj_set_style_bg_opa(s_sky, sk.sky_opa, 0);
    }
'''
assert src.count(old_apply) == 1, 'apply 天光段不唯一'
src = src.replace(old_apply,
'''    /* 天光层：晨昏夜的颜色和浓度全从这儿来（内部走竖向渐变） */
    sky_paint(&sk);
''', 1)

# ── 3. sky_tick：两行 → sky_paint ───────────────────────────────
old_tick = '''    lv_obj_set_style_bg_color(s_sky, lv_color_hex(sk.sky_col), 0);
    lv_obj_set_style_bg_opa(s_sky, sk.sky_opa, 0);
    if (sk.sun_up) sun_paint(sk.sun_x, sk.sun_y, sk.sun_ele);
'''
assert src.count(old_tick) == 1, 'sky_tick 天光段不唯一'
src = src.replace(old_tick,
'''    sky_paint(&sk);
    if (sk.sun_up) sun_paint(sk.sun_x, sk.sun_y, sk.sun_ele);
''', 1)

# ── 4. 关键帧浓度下调 ───────────────────────────────────────────
KEYS = [
    ('{ 5.9f, 0x8E4C63, 126 }', '{ 5.9f, 0x8E4C63,  96 }'),
    ('{ 6.6f, 0xE08A50,  90 }', '{ 6.6f, 0xE08A50,  64 }'),
    ('{ 7.6f, 0xFFC98C,  42 }', '{ 7.6f, 0xFFC98C,  20 }'),
    ('{ 16.6f, 0xFFCE8C,  26 }', '{ 16.6f, 0xFFCE8C,  22 }'),
    ('{ 17.4f, 0xF09050,  76 }', '{ 17.4f, 0xF09050,  60 }'),
    ('{ 18.3f, 0x9A4E6E, 132 }', '{ 18.3f, 0x9A4E6E, 104 }'),
]
for o, n in KEYS:
    assert src.count(o) == 1, '关键帧不唯一: ' + o
    src = src.replace(o, n, 1)

# ── 5. bg_is_light 按上下均值折算 ───────────────────────────────
old_lum = '''    float bg = 130.0f;                              /* 底图整体按中等亮度估 */
    float as = (float)sk->sky_opa / 255.0f;
'''
assert src.count(old_lum) == 1, 'bg_is_light 段不唯一'
src = src.replace(old_lum,
'''    float bg = 130.0f;                              /* 底图整体按中等亮度估 */
    /* 天光现在是渐变：顶部满浓度、底部(晨昏)透明，按上下均值折半算 */
    float sky_avg = ((float)sk->sky_opa + (float)sky_bottom_opa(sk)) / 2.0f;
    float as = sky_avg / 255.0f;
''', 1)

io.open(P, 'w', encoding='utf-8', newline='\n').write(src)
print('patched, %d -> %d bytes' % (len(orig), len(src)))
