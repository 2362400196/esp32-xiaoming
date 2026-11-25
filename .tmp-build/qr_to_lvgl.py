# 抖音二维码：裁成正方形 → 缩放到 200x200 → LVGL RGB565（不透明）
# 用法: python qr_to_lvgl.py <输入png> <输出c> <符号名> [SIZE]
import sys
from PIL import Image

src, dst, name = sys.argv[1], sys.argv[2], sys.argv[3]
size = int(sys.argv[4]) if len(sys.argv) > 4 else 200

im = Image.open(src).convert("RGB")
w, h = im.size
# 裁出上方正方形区域（包含完整圆形二维码与少量留白）
side = min(w, h)
im = im.crop((0, 0, side, side)).resize((size, size), Image.LANCZOS)
px = im.load()

data = bytearray()
for y in range(size):
    for x in range(size):
        r, g, b = px[x, y]
        v = ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)
        data += bytes((v & 0xFF, v >> 8))

lines = []
row = []
for v in data:
    row.append("0x%02x" % v)
    if len(row) == 16:
        lines.append("  " + ", ".join(row) + ",")
        row = []
if row:
    lines.append("  " + ", ".join(row) + ",")

out = []
out.append("/**")
out.append(" * 自动生成，请勿手改：作者抖音二维码（%dx%d，RGB565 不透明）" % (size, size))
out.append(" * 源图：%s" % src.replace("\\", "/").split("/")[-1])
out.append(" */")
out.append('#include "lvgl.h"')
out.append("")
out.append("static const uint8_t %s_map[] = {" % name)
out.extend(lines)
out.append("};")
out.append("")
out.append("const lv_img_dsc_t %s = {" % name)
out.append("    .header = {")
out.append("        .magic = LV_IMAGE_HEADER_MAGIC,")
out.append("        .cf = LV_COLOR_FORMAT_RGB565,")
out.append("        .w = %d," % size)
out.append("        .h = %d," % size)
out.append("        .stride = %d," % (size * 2))
out.append("    },")
out.append("    .data_size = %d," % (size * size * 2))
out.append("    .data = %s_map," % name)
out.append("};")
out.append("")

with open(dst, "w", encoding="utf-8", newline="\n") as f:
    f.write("\n".join(out))

print("ok", name, "bytes=", size * size * 2)
