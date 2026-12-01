# -*- coding: utf-8 -*-
import io, sys

# ── 预览台 ──
P1 = r"C:/Users/23624/Desktop/esp32-xiaoming/tools/weather_sim/studio.template.html"
s = io.open(P1, encoding="utf-8").read()
OLD1 = """function bgIsLight(sk){
  let bg = 130;"""
NEW1 = """function bgIsLight(sk){
  /* 雾、雪的遮罩本身就是亮灰，再加上雾带/雪花又压一层白，昼夜都发白。
     这种天气直接判浅底，不必再走亮度估算。 */
  if (sk.st.fog || sk.st.snow) return true;
  let bg = 130;"""
if OLD1 not in s:
    print("FAIL 预览台")
    sys.exit(1)
s = s.replace(OLD1, NEW1, 1)
s = s.replace("""  /* 六团雾自己还会再压一层白，不补这一下夜雾会被误判成深底 */
  if (sk.st.fog) bg += (255-bg)*0.22;
""", "")
io.open(P1, "w", encoding="utf-8", newline="").write(s)
print("OK 预览台")

# ── 固件 ──
P2 = r"C:/Users/23624/Desktop/esp32-xiaoming/esp-ai-idf-client/main/weather_app.c"
c = io.open(P2, encoding="utf-8").read()
OLD2 = """static bool bg_is_light(const wx_style_t *st, lv_opa_t wx_opa, const sky_t *sk)
{
    float bg = 130.0f;"""
NEW2 = """static bool bg_is_light(const wx_style_t *st, lv_opa_t wx_opa, const sky_t *sk)
{
    /* 雾、雪的遮罩本身就是亮灰，再加上雾带/雪花又压一层白，昼夜都发白。
       分层混合算不准这层叠加，直接判浅底更可靠。 */
    if (st->fog || st->snow) return true;

    float bg = 130.0f;"""
if OLD2 not in c:
    print("FAIL 固件")
    sys.exit(1)
c = c.replace(OLD2, NEW2, 1)
io.open(P2, "w", encoding="utf-8", newline="").write(c)
print("OK 固件")
