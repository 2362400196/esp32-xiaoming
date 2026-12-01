# -*- coding: utf-8 -*-
import io, sys

P = r"C:/Users/23624/Desktop/esp32-xiaoming/tools/weather_sim/studio.template.html"
s = io.open(P, encoding="utf-8").read()

OLD = """  const at = sk.tint.opa / 255;
  bg = bg*(1-at) + lumOf(sk.tint.color)*at;
  return bg >= 145;"""
NEW = """  const at = sk.tint.opa / 255;
  bg = bg*(1-at) + lumOf(sk.tint.color)*at;
  /* 六团雾自己还会再压一层白，不补这一下夜雾会被误判成深底 */
  if (sk.st.fog) bg += (255-bg)*0.22;
  return bg >= 145;"""

if OLD not in s:
    print("FAIL: 未匹配")
    sys.exit(1)
s = s.replace(OLD, NEW, 1)
io.open(P, "w", encoding="utf-8", newline="").write(s)
print("OK 预览台 bgIsLight 补雾带提亮")
