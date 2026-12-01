# -*- coding: utf-8 -*-
"""天气页文字对比度自适应：浅底（雾/雪）翻成深字，卡片改奶白底+深字。"""
import io, sys

P = r"C:\Users\23624\Desktop\esp32-xiaoming\esp-ai-idf-client\main\weather_app.c"
src = io.open(P, encoding="utf-8").read()
orig_len = len(src)
hits = []

def sub(old, new, tag):
    global src
    if old not in src:
        print(f"FAIL [{tag}]: 未匹配")
        sys.exit(1)
    src = src.replace(old, new, 1)
    hits.append(tag)

# ── A. 常量 ──────────────────────────────────────────────
sub(
"""#define C_SHADOW      0x0E2A46
""",
"""#define C_SHADOW      0x0E2A46

/* 浅底（雾/雪）时字色翻面：奶白背景上白字会糊成一片，深字才立得住。
   卡内文字则永远是深色——卡片底是奶白，深浅背景上都能托住字。 */
#define C_TEXT_LT     0x16212D
#define C_TEXT_LT2    0x33424F
""", "常量")

# ── B. 静态句柄 ──────────────────────────────────────────
sub(
"""static text_t s_p_lbl[3], s_p_val[3];
static lv_obj_t *s_cards[3];   /* 底部三张卡：雾天要转深色，否则白字化在奶白里 */""",
"""static text_t s_p_lbl[3], s_p_val[3];
static text_t s_titles[3];     /* 湿度/风速/气压 三个列标题，浅底时要跟着转深 */
static lv_obj_t *s_div[2];     /* 三列之间的竖分隔线，同理 */
static lv_obj_t *s_cards[3];   /* 底部三张卡：奶白底 + 深字，深浅背景都读得清 */""", "静态句柄")

# ── C. clear_ui ─────────────────────────────────────────
sub(
"""    memset(s_p_lbl, 0, sizeof(s_p_lbl));
    memset(s_p_val, 0, sizeof(s_p_val));""",
"""    memset(s_p_lbl, 0, sizeof(s_p_lbl));
    memset(s_p_val, 0, sizeof(s_p_val));
    memset(s_titles, 0, sizeof(s_titles));
    s_div[0] = s_div[1] = NULL;""", "clear_ui")

# ── D. 三个列标题存句柄 ──────────────────────────────────
sub(
"""    for (int i = 0; i < 3; i++) {
        text_t t = mk_text(s_root, titles[i], &font_puhui_16_4, C_TEXT_DIM, true,
                           col_x[i], base + 116, 60, LV_TEXT_ALIGN_CENTER);
        (void)t;
    }""",
"""    for (int i = 0; i < 3; i++) {
        s_titles[i] = mk_text(s_root, titles[i], &font_puhui_16_4, C_TEXT_DIM, true,
                              col_x[i], base + 116, 60, LV_TEXT_ALIGN_CENTER);
    }""", "列标题句柄")

# ── E. 分隔线存句柄 ─────────────────────────────────────
sub(
"""    for (int i = 1; i < 3; i++) {
        lv_obj_t *ln = mk_box(s_root, col_x[i] - 8, base + 118, 1, 32);
        lv_obj_set_style_bg_color(ln, lv_color_hex(C_DIVIDER), 0);
        lv_obj_set_style_bg_opa(ln, 70, 0);
    }""",
"""    for (int i = 1; i < 3; i++) {
        lv_obj_t *ln = mk_box(s_root, col_x[i] - 8, base + 118, 1, 32);
        lv_obj_set_style_bg_color(ln, lv_color_hex(C_DIVIDER), 0);
        lv_obj_set_style_bg_opa(ln, 70, 0);
        s_div[i - 1] = ln;
    }""", "分隔线句柄")

# ── F. 卡内文字改深色 ───────────────────────────────────
sub(
"""        s_p_lbl[i] = mk_text(card, labels[i], &font_puhui_16_4, C_TEXT_DIM, false,
                             0, 7, CARD_W, LV_TEXT_ALIGN_CENTER);
        s_p_val[i] = mk_text(card, "-- --°", &font_puhui_16_4, C_TEXT, false,
                             0, 27, CARD_W, LV_TEXT_ALIGN_CENTER);""",
"""        /* 卡片底是奶白，字必须用深色：原来的白字压在奶白卡上等于没有 */
        s_p_lbl[i] = mk_text(card, labels[i], &font_puhui_16_4, C_TEXT_LT2, false,
                             0, 7, CARD_W, LV_TEXT_ALIGN_CENTER);
        s_p_val[i] = mk_text(card, "-- --°", &font_puhui_16_4, C_TEXT_LT, false,
                             0, 27, CARD_W, LV_TEXT_ALIGN_CENTER);""", "卡内深字")

# ── G. cards_tone → 亮度判定 + 文字翻面 ──────────────────
sub(
"""static void cards_tone(const wx_style_t *st, const char *icon)
{
    bool dark = !strcmp(icon, "fog");
    (void)st;
    for (int i = 0; i < 3; i++) {
        lv_obj_t *c = s_cards[i];
        if (!c || !lv_obj_is_valid(c)) continue;
        lv_obj_set_style_bg_color(c, lv_color_hex(dark ? 0x2A3742 : C_CARD_BG), 0);
        lv_obj_set_style_bg_opa(c, dark ? 76 : 56, 0);
        lv_obj_set_style_border_opa(c, dark ? 56 : 70, 0);
    }
}""",
"""/* 颜色亮度（0..255，按人眼权重） */
static int lum_of(uint32_t c)
{
    int r = (int)((c >> 16) & 0xFF);
    int g = (int)((c >> 8) & 0xFF);
    int b = (int)(c & 0xFF);
    return (r * 299 + g * 587 + b * 114) / 1000;
}

/* 估最终背景有多亮：底图 → 天光层 → 天气遮罩，逐层按不透明度混合。
   超过阈值就说明背景已经是奶白，白字会糊掉，必须换深字。
   阈值 145 是照着「雾 166、雪 162、阴 135、晴 130」这组实测值定的：
   只让真正发白的雾、雪翻面，阴天和晴天仍保持白字。 */
static bool bg_is_light(const wx_style_t *st, lv_opa_t wx_opa, const sky_t *sk)
{
    float bg = 130.0f;                              /* 底图整体按中等亮度估 */
    float as = (float)sk->sky_opa / 255.0f;
    bg = bg * (1.0f - as) + (float)lum_of(sk->sky_col) * as;
    float at = (float)wx_opa / 255.0f;
    bg = bg * (1.0f - at) + (float)lum_of(st->tint) * at;
    return bg >= 145.0f;
}

/* 改一段字的前后两层：正文色 + 底下那层描边色 */
static void text_recolor(text_t *t, uint32_t col, lv_opa_t sh_opa)
{
    if (!t->l || !lv_obj_is_valid(t->l)) return;
    lv_obj_set_style_text_color(t->l, lv_color_hex(col), 0);
    if (t->sh && lv_obj_is_valid(t->sh)) {
        /* 深底时描边是暗色压影；浅底时反过来用白色描边，把深字从雾里托出来 */
        lv_obj_set_style_text_color(t->sh, lv_color_hex(sh_opa ? 0xFFFFFF : 0xFFFFFF), 0);
        lv_obj_set_style_text_opa(t->sh, sh_opa, 0);
    }
}

/* 字色随背景翻面 + 卡片一并不透明起来。
   浅底时奶白卡片几乎看不见，把不透明度提到 150 才有个实心块；
   卡内文字固定深色（见 build_ui），所以这里不用动它们。 */
static void texts_tone(bool light)
{
    uint32_t cm = light ? C_TEXT_LT  : C_TEXT;
    uint32_t cd = light ? C_TEXT_LT2 : C_TEXT_DIM;

    text_recolor(&s_city,  cm, light ? 90 : 130);
    text_recolor(&s_time,  cm, light ? 90 : 130);
    text_recolor(&s_temp,  cm, light ? 90 : 130);
    text_recolor(&s_feels, cd, light ? 80 : 130);
    text_recolor(&s_hum,   cm, light ? 90 : 130);
    text_recolor(&s_wind,  cm, light ? 90 : 130);
    text_recolor(&s_pres,  cm, light ? 90 : 130);
    for (int i = 0; i < 3; i++) text_recolor(&s_titles[i], cd, light ? 80 : 130);

    for (int i = 0; i < 2; i++) {
        if (!s_div[i] || !lv_obj_is_valid(s_div[i])) continue;
        lv_obj_set_style_bg_color(s_div[i], lv_color_hex(light ? C_TEXT_LT : C_DIVIDER), 0);
        lv_obj_set_style_bg_opa(s_div[i], light ? 96 : 70, 0);
    }

    for (int i = 0; i < 3; i++) {
        lv_obj_t *c = s_cards[i];
        if (!c || !lv_obj_is_valid(c)) continue;
        lv_obj_set_style_bg_color(c, lv_color_hex(C_CARD_BG), 0);
        lv_obj_set_style_bg_opa(c, light ? 150 : 96, 0);
        lv_obj_set_style_border_color(c, lv_color_hex(light ? C_TEXT_LT : 0xFFFFFF), 0);
        lv_obj_set_style_border_opa(c, light ? 36 : 70, 0);
    }
}""", "亮度判定+翻面")

# ── H. 调用处 ───────────────────────────────────────────
sub(
"""    cards_tone(&st, icon);
    build_fx(&st, &sk);""",
"""    texts_tone(bg_is_light(&st, wx_opa, &sk));
    build_fx(&st, &sk);""", "调用")

io.open(P, "w", encoding="utf-8", newline="").write(src)
print(f"OK: {len(hits)} 处替换 -> {', '.join(hits)}  ({orig_len} -> {len(src)} 字节)")
