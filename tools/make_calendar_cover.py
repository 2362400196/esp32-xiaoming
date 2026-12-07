"""生成日历 App 的商店封面（112x112，RGB565A8）。

画法：4 倍超采样（448px）后交给 make_cover.py 缩放 + 烘焙圆角。
纯几何，不依赖字体：蓝色页眉 + 4x3 日期格 + 一个高亮的"今天"格。
"""
import sys

from PIL import Image, ImageDraw

S = 448
ACCENT = (47, 107, 255)
CARD = (255, 255, 255)
CELL = (226, 232, 241)
BAND_H = 150
RADIUS = 88          # 22 * 4


def main(dst: str) -> None:
    # 卡片
    im = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(im).rounded_rectangle((0, 0, S - 1, S - 1), radius=RADIUS, fill=CARD)

    # 页眉：只圆上面两个角 —— 先画在高一点的画布上再裁掉下半部分
    band = Image.new("RGBA", (S, BAND_H * 2), (0, 0, 0, 0))
    ImageDraw.Draw(band).rounded_rectangle(
        (0, 0, S - 1, BAND_H * 2 - 1), radius=RADIUS, fill=ACCENT
    )
    im.alpha_composite(band.crop((0, 0, S, BAND_H)), (0, 0))

    d = ImageDraw.Draw(im)

    # 两个装订环：窄胶囊从页眉顶边垂下来，是日历最典型的识别特征。
    # 必须窄 + 贴顶边，否则会像"眼睛"（第一版就是这么翻车的）。
    for cx in (150, 298):
        d.rounded_rectangle((cx - 8, -12, cx + 8, 46), radius=8, fill=CARD)

    # 日期格 4 列 x 3 行，整块水平居中
    cols, rows = 4, 3
    cw, ch, gap = 66, 54, 16
    block_w = cols * cw + (cols - 1) * gap
    left = (S - block_w) // 2
    top = 188

    for r in range(rows):
        for c in range(cols):
            x = left + c * (cw + gap)
            y = top + r * (ch + gap)
            if (r, c) == (1, 1):
                # 今天：强调色块 + 内嵌白圈，缩到 112 也能认出是"被圈出的日子"
                d.rounded_rectangle((x, y, x + cw, y + ch), radius=16, fill=ACCENT)
                cx, cy = x + cw // 2, y + ch // 2
                d.ellipse((cx - 13, cy - 13, cx + 13, cy + 13), fill=CARD)
            else:
                d.rounded_rectangle((x, y, x + cw, y + ch), radius=16, fill=CELL)

    im.save(dst)
    print("png ->", dst)


if __name__ == "__main__":
    main(sys.argv[1])
