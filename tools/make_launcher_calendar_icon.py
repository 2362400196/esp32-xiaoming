"""生成桌面「日历」图标（56x56 画布，RGB565A8）。

与其它 launcher 图标同规格：内容高度 38px、水平垂直居中、浅灰 #C8C8C8。
画法：4 倍超采样（224px）后 LANCZOS 缩小得到抗锯齿边缘。
图形用纯几何：圆角外框 + 实心页眉 + 两个窄挂环 + 3x2 日期点阵。
"""
import sys

from PIL import Image, ImageDraw

S = 56
K = 4                      # 超采样倍数
C = (0xC8, 0xC8, 0xC8)     # 图标灰，与其它菜单图标一致
CONTENT_H = 38             # 内容高度（px）

# 24 倍画布上的关键尺寸（56 * 4 = 224）
W = S * K
ICON_W = 34 * K            # 34px 宽
ICON_H = CONTENT_H * K     # 38px 高
X0 = (W - ICON_W) // 2
Y0 = (W - ICON_H) // 2
RADIUS = 8 * K
STROKE = 3 * K
BAND_H = 7 * K             # 页眉高度


def main(dst_c: str, dst_png: str) -> None:
    im = Image.new("RGBA", (W, W), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)

    # 外框：描边圆角矩形
    d.rounded_rectangle(
        (X0, Y0, X0 + ICON_W - 1, Y0 + ICON_H - 1),
        radius=RADIUS, outline=C + (255,), width=STROKE,
    )

    # 页眉：实心条，只圆上面两个角（先画高一点再裁掉下半部分）
    band = Image.new("RGBA", (ICON_W, BAND_H * 2), (0, 0, 0, 0))
    ImageDraw.Draw(band).rounded_rectangle(
        (0, 0, ICON_W - 1, BAND_H * 2 - 1), radius=RADIUS, fill=C + (255,)
    )
    im.alpha_composite(band.crop((0, 0, ICON_W, BAND_H)), (X0, Y0))

    # 挂环：两个窄胶囊从页眉顶边探出，日历最有辨识度的部分
    for cx in (X0 + ICON_W * 5 // 12, X0 + ICON_W * 7 // 12):
        d.rounded_rectangle(
            (cx - 2 * K, Y0 - 5 * K, cx + 2 * K, Y0 + 7 * K),
            radius=2 * K, fill=C + (255,),
        )

    # 日期点阵 3 列 x 2 行
    cols, rows = 3, 3
    # 点阵必须比内框窄一圈：贴到描边上会看成"侧面伸出两根横杠"
    dot_w, dot_h = 4 * K, 3 * K
    gap_x, gap_y = 4 * K, 3 * K
    block_w = cols * dot_w + (cols - 1) * gap_x
    block_h = rows * dot_h + (rows - 1) * gap_y
    left = X0 + (ICON_W - block_w) // 2
    top = Y0 + BAND_H + (ICON_H - BAND_H - block_h) // 2
    for r in range(rows):
        for c in range(cols):
            x = left + c * (dot_w + gap_x)
            y = top + r * (dot_h + gap_y)
            d.rounded_rectangle(
                (x, y, x + dot_w, y + dot_h), radius=1 * K, fill=C + (255,)
            )

    im = im.resize((S, S), Image.LANCZOS)
    im.save(dst_png)
    _write_c(im, dst_c, dst_png)
    print("png ->", dst_png)
    print("c   ->", dst_c)


def _write_c(im: Image.Image, dst_c: str, src_png: str) -> None:
    """按 LVGL RGB565A8 布局写 C 数组：先 w*h 个 RGB565(小端)，再 w*h 个 alpha。"""
    px = im.load()
    rgb = bytearray()
    alpha = bytearray()
    for y in range(S):
        for x in range(S):
            r, g, b, a = px[x, y]
            v = ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)
            rgb += bytes((v & 0xFF, (v >> 8) & 0xFF))
            alpha.append(a)

    data = bytes(rgb) + bytes(alpha)
    lines = []
    for i in range(0, len(data), 16):
        lines.append("    " + ", ".join(f"0x{b:02X}" for b in data[i:i + 16]) + ",")
    body = "\n".join(lines)

    name = "launcher_calendar_icon"
    text = f"""/**
 * 自动生成：桌面「日历」图标（56x56 画布，RGB565A8）
 * 生成脚本：tools/make_launcher_calendar_icon.py（源 {src_png.split('/')[-1].split(chr(92))[-1]}）
 * 浅灰 #C8C8C8 实心风格，内容高度 {CONTENT_H}px 居中，与其它 launcher 图标同规格
 * 数据布局：w*h 个 RGB565(小端) 像素 + w*h 字节 alpha
 */
#include "lvgl.h"

static const uint8_t {name}_map[] = {{
{body}
}};

const lv_img_dsc_t {name} = {{
    .header = {{
        .magic = LV_IMAGE_HEADER_MAGIC,
        .cf = LV_COLOR_FORMAT_RGB565A8,
        .w = {S},
        .h = {S},
        .stride = {S * 2},
    }},
    .data_size = {len(data)},
    .data = {name}_map,
}};
"""
    with open(dst_c, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "calendar_icon.png")
