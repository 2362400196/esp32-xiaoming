# -*- coding: utf-8 -*-
"""补丁：text_recolor 的描边色要按底色分——深底用暗影，浅底用白边。"""
import io, sys

P = r"C:\Users\23624\Desktop\esp32-xiaoming\esp-ai-idf-client\main\weather_app.c"
src = io.open(P, encoding="utf-8").read()

OLD_FN = """static void text_recolor(text_t *t, uint32_t col, lv_opa_t sh_opa)
{
    if (!t->l || !lv_obj_is_valid(t->l)) return;
    lv_obj_set_style_text_color(t->l, lv_color_hex(col), 0);
    if (t->sh && lv_obj_is_valid(t->sh)) {
        /* 深底时描边是暗色压影；浅底时反过来用白色描边，把深字从雾里托出来 */
        lv_obj_set_style_text_color(t->sh, lv_color_hex(sh_opa ? 0xFFFFFF : 0xFFFFFF), 0);
        lv_obj_set_style_text_opa(t->sh, sh_opa, 0);
    }
}"""

NEW_FN = """static void text_recolor(text_t *t, uint32_t col, bool light)
{
    if (!t->l || !lv_obj_is_valid(t->l)) return;
    lv_obj_set_style_text_color(t->l, lv_color_hex(col), 0);
    if (t->sh && lv_obj_is_valid(t->sh)) {
        /* 深底：暗色压影配白字；浅底：白色描边把深字从雾里托出来 */
        lv_obj_set_style_text_color(t->sh, lv_color_hex(light ? 0xFFFFFF : C_SHADOW), 0);
        lv_obj_set_style_text_opa(t->sh, light ? 110 : 130, 0);
    }
}"""

OLD_CALL = """    text_recolor(&s_city,  cm, light ? 90 : 130);
    text_recolor(&s_time,  cm, light ? 90 : 130);
    text_recolor(&s_temp,  cm, light ? 90 : 130);
    text_recolor(&s_feels, cd, light ? 80 : 130);
    text_recolor(&s_hum,   cm, light ? 90 : 130);
    text_recolor(&s_wind,  cm, light ? 90 : 130);
    text_recolor(&s_pres,  cm, light ? 90 : 130);
    for (int i = 0; i < 3; i++) text_recolor(&s_titles[i], cd, light ? 80 : 130);"""

NEW_CALL = """    text_recolor(&s_city,  cm, light);
    text_recolor(&s_time,  cm, light);
    text_recolor(&s_temp,  cm, light);
    text_recolor(&s_feels, cd, light);
    text_recolor(&s_hum,   cm, light);
    text_recolor(&s_wind,  cm, light);
    text_recolor(&s_pres,  cm, light);
    for (int i = 0; i < 3; i++) text_recolor(&s_titles[i], cd, light);"""

for old, new, tag in ((OLD_FN, NEW_FN, "text_recolor"), (OLD_CALL, NEW_CALL, "调用块")):
    if old not in src:
        print(f"FAIL [{tag}]")
        sys.exit(1)
    src = src.replace(old, new, 1)

io.open(P, "w", encoding="utf-8", newline="").write(src)
print("OK: 描边色改为按底色区分")
