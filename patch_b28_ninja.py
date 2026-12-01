# -*- coding: utf-8 -*-
"""给 build_b28/build.ninja 补上 6 个缺失源文件的构建规则。

背景：build_b28 是 11-26 生成的，之后 main 组件新增了 weather_app.c 等文件；
重新跑 cmake 会卡在 idf_component_manager 的 safe-delete 锁上（本机环境问题），
所以直接把 build_vox3 里对应的构建块搬过来，只替换路径与固件签名宏。
"""
import re
import shutil
import sys

ROOT = r"C:\Users\23624\Desktop\esp32-xiaoming\esp-ai-idf-client"
V = ROOT + r"\build_vox3\build.ninja"
B = ROOT + r"\build_b28\build.ninja"

MISSING = [
    "assets/launcher_weather_icon.c",
    "assets/weather_bg.c",
    "fonts/font_weather_num_72.c",
    "fonts/weather_icon_moon.c",
    "ui_wallpaper.c",
    "weather_app.c",
]

vs = open(V, encoding="utf-8", errors="replace").read()
bs = open(B, encoding="utf-8", errors="replace").read()

# b28 现有的 DEFINES 行（固件签名 board=... 必须是 2.8 寸的）
m = re.search(r"build esp-idf/main/CMakeFiles/__idf_main\.dir/eeui_port\.cpp\.obj:[^\n]*\n"
              r"((?:  [^\n]*\n)+)", bs)
if not m:
    sys.exit("找不到 b28 的 eeui_port 构建块")
b28_defines = None
for ln in m.group(1).splitlines():
    if ln.startswith("  DEFINES = "):
        b28_defines = ln
sys.exit("拿不到 b28 DEFINES") if not b28_defines else None

blocks = []
for src in MISSING:
    obj = "esp-idf/main/CMakeFiles/__idf_main.dir/%s.obj" % src
    if obj in bs:
        print("  已存在，跳过:", src)
        continue
    i = vs.find("build %s:" % obj)
    if i < 0:
        sys.exit("vox3 里找不到: " + obj)
    j = vs.find("\nbuild ", i + 10)
    blk = vs[i:j].rstrip("\n") + "\n"
    # 路径与签名换成 b28 的
    blk = blk.replace("build_vox3", "build_b28")
    blk = re.sub(r"^  DEFINES = .*$", b28_defines, blk, count=1, flags=re.M)
    blocks.append(blk)
    print("  提取:", src, len(blk), "字节")

if not blocks:
    sys.exit("没有需要补的块")

# 1) 插到 libmain.a 语句之前
anchor = "build esp-idf/main/libmain.a:"
k = bs.find(anchor)
if k < 0:
    sys.exit("找不到 libmain.a 语句")
bs = bs[:k] + "".join(blocks) + bs[k:]

# 2) libmain.a 的输入列表补上这些 obj
k = bs.find(anchor)
e = bs.find("\n", k)
line = bs[k:e]
add = " ".join(
    "esp-idf/main/CMakeFiles/__idf_main.dir/%s.obj" % s for s in MISSING
)
if " ||" in line:
    line = line.replace(" ||", " " + add + " ||", 1)
else:
    line = line + " " + add
bs = bs[:k] + line + bs[e:]

shutil.copyfile(B, B + ".bak-preobj")
open(B, "w", encoding="utf-8", newline="\n").write(bs)
print("OK: 补入 %d 个构建块，libmain.a 输入已更新" % len(blocks))
