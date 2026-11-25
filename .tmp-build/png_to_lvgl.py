# 把 PNG 转成 LVGL 9 内置图片数组（RGB565A8）
# 处理方式（四张卡片图标统一）：
#   1. 按 alpha 裁掉四周留白
#   2. 等比缩放到"内容高度 = ICON_CONTENT_H 像素"
#   3. 居中放进 SIZE x SIZE 的透明画布
#   4. 导出 RGB565A8（RGB565 小端平面 + A8 alpha 平面）
# 用法: python png_to_lvgl.py <输入png> <输出c> <符号名> [SIZE] [内容高度]
import sys
from PIL import Image

src, dst, name = sys.argv[1], sys.argv[2], sys.argv[3]
size = int(sys.argv[4]) if len(sys.argv) > 4 else 56
content_h = int(sys.argv[5]) if len(sys.argv) > 5 else 38

im = Image.open(src).convert("RGBA")
bbox = im.getchannel("A").getbbox()
if bbox:
    im = im.crop(bbox)

w, h = im.size
scale = content_h / float(h)
nw, nh = max(1, int(round(w * scale))), content_h
if nw > size:
    scale = size / float(w)
    nw, nh = size, max(1, int(round(h * scale)))
im = im.resize((nw, nh), Image.LANCZOS)

canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
canvas.paste(im, ((size - nw) // 2, (size - nh) // 2))
px = canvas.load()

rgb = bytearray()
alpha = bytearray()
for y in range(size):
    for x in range(size):
        r, g, b, a = px[x, y]
        v = ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)
        rgb += bytes((v & 0xFF, v >> 8))
        alpha.append(a)

data = bytes(rgb) + bytes(alpha)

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
out.append(" * 自动生成，请勿手改：阿里图标库菜单图标（%dx%d 画布，RGB565A8）" % (size, size))
out.append(" * 源图：%s" % src.replace("\\", "/").split("/")[-1])
out.append(" * 内容已裁掉留白并等比缩放到高度 %d px，居中放置" % content_h)
out.append(" * 数据布局：w*h 个 RGB565(小端) 像素 + w*h 字节 alpha")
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
out.append("        .cf = LV_COLOR_FORMAT_RGB565A8,")
out.append("        .w = %d," % size)
out.append("        .h = %d," % size)
out.append("        .stride = %d," % (size * 2))
out.append("    },")
out.append("    .data_size = %d," % (size * size * 3))
out.append("    .data = %s_map," % name)
out.append("};")
out.append("")

with open(dst, "w", encoding="utf-8", newline="\n") as f:
    f.write("\n".join(out))

print("ok", name, "content=", (nw, nh), "bytes=", size * size * 3)
