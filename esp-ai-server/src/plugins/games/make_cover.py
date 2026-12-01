"""PNG → RGB565A8 裸图转换器（游戏封面用）。

用法: .venv/Scripts/python.exe make_cover.py <输入.png> <输出.bin> [边长] [圆角]
输出格式: 边长*边长*2 字节 RGB565 小端 + 边长*边长 字节 A8 透明度平面，
与固件 launcher 图标位图同一格式（Lua 侧 lvgl.img 绑定直接加载）。
圆角 > 0 时把圆角外的区域烘焙成全透明（用于铺满卡片的封面图）。
"""
import sys

from PIL import Image, ImageDraw


def convert(src: str, dst: str, size: int, radius: int = 0) -> None:
    im = Image.open(src).convert("RGBA").resize((size, size), Image.LANCZOS)
    if radius > 0:
        mask = Image.new("L", (size, size), 0)
        ImageDraw.Draw(mask).rounded_rectangle(
            (0, 0, size - 1, size - 1), radius=radius, fill=255
        )
        im.putalpha(mask)
    px = im.load()
    rgb = bytearray(size * size * 2)
    a8 = bytearray(size * size)
    for y in range(size):
        for x in range(size):
            r, g, b, al = px[x, y]
            v = ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)
            i = y * size + x
            rgb[2 * i] = v & 0xFF
            rgb[2 * i + 1] = (v >> 8) & 0xFF
            a8[i] = al
    with open(dst, "wb") as f:
        f.write(rgb)
        f.write(a8)


if __name__ == "__main__":
    src, dst = sys.argv[1], sys.argv[2]
    size = int(sys.argv[3]) if len(sys.argv) > 3 else 72
    radius = int(sys.argv[4]) if len(sys.argv) > 4 else 0
    convert(src, dst, size, radius)
