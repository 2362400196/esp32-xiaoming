# -*- coding: utf-8 -*-
"""修复 fog_styles_init 里渐变描述符放在栈上的 bug。"""
import io, sys

P = r"C:\Users\23624\Desktop\esp32-xiaoming\esp-ai-idf-client\main\weather_app.c"
src = io.open(P, encoding="utf-8").read()

OLD = """static lv_style_t s_fog_in, s_fog_out;
static bool s_fog_ready;

static void fog_styles_init(void)
{
    if (s_fog_ready) return;

    lv_grad_dsc_t g;

    lv_style_init(&s_fog_in);
    lv_style_set_bg_color(&s_fog_in, lv_color_white());
    lv_style_set_bg_opa(&s_fog_in, LV_OPA_COVER);
    memset(&g, 0, sizeof(g));
    g.dir = LV_GRAD_DIR_VER;
    g.stops_count = 2;
    g.stops[0].color = lv_color_white(); g.stops[0].opa = LV_OPA_TRANSP; g.stops[0].frac = 0;
    g.stops[1].color = lv_color_white(); g.stops[1].opa = LV_OPA_COVER;  g.stops[1].frac = 255;
    lv_style_set_bg_grad(&s_fog_in, &g);

    lv_style_init(&s_fog_out);
    lv_style_set_bg_color(&s_fog_out, lv_color_white());
    lv_style_set_bg_opa(&s_fog_out, LV_OPA_COVER);
    memset(&g, 0, sizeof(g));
    g.dir = LV_GRAD_DIR_VER;
    g.stops_count = 2;
    g.stops[0].color = lv_color_white(); g.stops[0].opa = LV_OPA_COVER;  g.stops[0].frac = 0;
    g.stops[1].color = lv_color_white(); g.stops[1].opa = LV_OPA_TRANSP; g.stops[1].frac = 255;
    lv_style_set_bg_grad(&s_fog_out, &g);

    s_fog_ready = true;
}"""

NEW = """static lv_style_t s_fog_in, s_fog_out;
static bool s_fog_ready;

/* 渐变描述符必须 static/全局：lv_style_set_bg_grad 只存指针不拷贝
   （lv_style_gen.c: `.ptr = value`），放栈上函数一返回就成了野指针，
   绘制时读到垃圾 —— 现象就是雾带变成硬边方块，渐变完全不出来。
   LVGL 官方示例 lv_example_style_18.c 也明确标了这条 NOTE。 */
static lv_grad_dsc_t s_grad_in, s_grad_out;

static void fog_styles_init(void)
{
    if (s_fog_ready) return;

    lv_style_init(&s_fog_in);
    lv_style_set_bg_color(&s_fog_in, lv_color_white());
    lv_style_set_bg_opa(&s_fog_in, LV_OPA_COVER);
    memset(&s_grad_in, 0, sizeof(s_grad_in));
    s_grad_in.dir = LV_GRAD_DIR_VER;
    s_grad_in.stops_count = 2;
    s_grad_in.stops[0].color = lv_color_white(); s_grad_in.stops[0].opa = LV_OPA_TRANSP; s_grad_in.stops[0].frac = 0;
    s_grad_in.stops[1].color = lv_color_white(); s_grad_in.stops[1].opa = LV_OPA_COVER;  s_grad_in.stops[1].frac = 255;
    lv_style_set_bg_grad(&s_fog_in, &s_grad_in);

    lv_style_init(&s_fog_out);
    lv_style_set_bg_color(&s_fog_out, lv_color_white());
    lv_style_set_bg_opa(&s_fog_out, LV_OPA_COVER);
    memset(&s_grad_out, 0, sizeof(s_grad_out));
    s_grad_out.dir = LV_GRAD_DIR_VER;
    s_grad_out.stops_count = 2;
    s_grad_out.stops[0].color = lv_color_white(); s_grad_out.stops[0].opa = LV_OPA_COVER;  s_grad_out.stops[0].frac = 0;
    s_grad_out.stops[1].color = lv_color_white(); s_grad_out.stops[1].opa = LV_OPA_TRANSP; s_grad_out.stops[1].frac = 255;
    lv_style_set_bg_grad(&s_fog_out, &s_grad_out);

    s_fog_ready = true;
}"""

if OLD not in src:
    print("FAIL: 未匹配到原始代码块")
    sys.exit(1)

src = src.replace(OLD, NEW, 1)
io.open(P, "w", encoding="utf-8", newline="").write(src)
print("OK: fog_styles_init 已改为 static 渐变描述符")
