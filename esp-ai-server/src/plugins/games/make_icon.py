"""PNG → 游戏封面（RGB565A8 裸图，固件 lvgl.img 直接加载）。

游戏菜单卡片是 104x104，封面铺满整格，所以约定输出 104x104、圆角 14。

用法:
    python make_icon.py <输入.png> <输出.bin> [边长=104] [模式]
        模式: auto（默认）| alpha | key | square
    python make_icon.py in.png lua/cover_catch.bin 104 square

三种来源的自动处理：
  alpha  图本身带透明通道 → 裁透明边界、等比缩放、居中（适合 AI 直出的透明底图）
  key    不透明、但背景是纯色（--key RRGGBB / 缺省取边中点色，--tol 容差）
         → 从四边泛洪抠背景（只删与边框连通的区域），再缩放居中
  square 不透明、整幅就是一张设计好的方形封面（四周有黑边/留白）
         → 去掉留白后整块缩成圆角方形（自带背景，不透明，铺满卡片）

输出: 边长*边长*2 字节 RGB565 小端 + 边长*边长 字节 A8
"""

from __future__ import annotations

import sys
from collections import deque

from PIL import Image, ImageDraw, ImageFilter


def edge_color(im: Image.Image) -> tuple[int, int, int]:
    """四条边中点小块的中位色，避免圆角/黑边影响取样。"""
    w, h = im.size
    k = max(2, min(w, h) // 40)
    boxes = [
        (w // 2 - k, 0, w // 2 + k, k),
        (w // 2 - k, h - k, w // 2 + k, h),
        (0, h // 2 - k, k, h // 2 + k),
        (w - k, h // 2 - k, w, h // 2 + k),
    ]
    samples = []
    for box in boxes:
        tile = im.crop(box).resize((1, 1), Image.BOX)
        samples.append(tile.getpixel((0, 0))[:3])
    samples.sort(key=lambda c: c[0] + c[1] + c[2])
    return samples[len(samples) // 2]


def _near(px: tuple[int, int, int, int], key: tuple[int, int, int], tol: int) -> bool:
    r, g, b = px[0], px[1], px[2]
    return abs(r - key[0]) <= tol and abs(g - key[1]) <= tol and abs(b - key[2]) <= tol


def key_background(im: Image.Image, key: tuple[int, int, int], tol: int) -> Image.Image:
    """从四条边泛洪，抠掉与边框连通的背景色（主体内部的同色像素保留）。"""
    w, h = im.size
    px = im.load()
    seen = bytearray(w * h)
    q: deque[tuple[int, int]] = deque()

    for x in range(w):
        for y in (0, h - 1):
            if not seen[y * w + x] and _near(px[x, y], key, tol):
                seen[y * w + x] = 1
                q.append((x, y))
    for y in range(h):
        for x in (0, w - 1):
            if not seen[y * w + x] and _near(px[x, y], key, tol):
                seen[y * w + x] = 1
                q.append((x, y))

    while q:
        x, y = q.popleft()
        px[x, y] = (0, 0, 0, 0)
        for nx, ny in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)):
            if 0 <= nx < w and 0 <= ny < h and not seen[ny * w + nx] and _near(px[nx, ny], key, tol):
                seen[ny * w + nx] = 1
                q.append((nx, ny))
    return im


def content_bbox(im: Image.Image, bg: tuple[int, int, int], tol: int = 18):
    """找出与背景色不同的内容包围盒（用于去掉四周黑边/留白）。"""
    w, h = im.size
    px = im.load()
    x0, y0, x1, y1 = w, h, -1, -1
    for y in range(h):
        for x in range(w):
            if not _near(px[x, y], bg, tol):
                if x < x0:
                    x0 = x
                if x > x1:
                    x1 = x
                if y < y0:
                    y0 = y
                if y > y1:
                    y1 = y
    if x1 < 0:
        return None
    return x0, y0, x1 + 1, y1 + 1


def fit(im: Image.Image, size: int, ratio: float) -> Image.Image:
    """裁到内容包围盒，等比缩放进 size*ratio，居中贴到透明画布（预乘缩放防脏边）。"""
    alpha = im.getchannel("A")
    bbox = alpha.point(lambda v: 255 if v > 8 else 0).getbbox()
    if bbox is None:
        return Image.new("RGBA", (size, size), (0, 0, 0, 0))
    body = im.crop(bbox)

    target = max(1, int(round(size * ratio)))
    bw, bh = body.size
    scale = min(target / bw, target / bh)
    nw, nh = max(1, round(bw * scale)), max(1, round(bh * scale))

    p = body.convert("RGBa").resize((nw, nh), Image.LANCZOS).convert("RGBA")
    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    canvas.paste(p, ((size - nw) // 2, (size - nh) // 2))
    return canvas


def scrim(im: Image.Image, height: int = 34, max_alpha: int = 170) -> Image.Image:
    """把底部压暗（渐变压到黑），让叠在图上的白色标题永远读得清。

    直接烘进位图里，卡片上就不需要额外的胶囊/色条（避免「一个套一个」）。
    """
    if height <= 0:
        return im
    w, h = im.size
    px = im.load()
    height = min(height, h)
    for y in range(h - height, h):
        t = (y - (h - height) + 1) / height      # 0 → 1，越靠底越暗
        k = int(max_alpha * t * t) / 255.0        # 平方曲线，上沿过渡更柔和
        for x in range(w):
            r, g, b, a = px[x, y]
            if a == 0:
                continue
            px[x, y] = (int(r * (1 - k)), int(g * (1 - k)), int(b * (1 - k)), a)
    return im


def dewatermark(im: Image.Image, ratio: tuple[float, float] = (0.76, 0.84),
                k: int = 21) -> Image.Image:
    """抹掉右下角的生成水印：只对该角落做中值滤波。

    背景是平滑的径向暗角，中值滤波几乎不改变它，但足以吃掉细笔画的水印；
    主体居中，不会被这点区域影响。
    """
    w, h = im.size
    box = (int(w * ratio[0]), int(h * ratio[1]), w, h)
    rgb = im.crop(box).convert("RGB").filter(ImageFilter.MedianFilter(k)).convert("RGBA")
    rgb.putalpha(im.crop(box).getchannel("A"))
    im.paste(rgb, box)
    return im


def square_icon(im: Image.Image, size: int, radius_ratio: float = 0.135,
                scrim_h: int = 34) -> Image.Image:
    """整幅当图标：去留白 → 铺满 size → 烘圆角 → 底部压暗。"""
    # 先按最外圈的颜色（可能是黑边）裁掉留白
    bg = edge_color(im)
    box = content_bbox(im, bg)
    if box:
        im = im.crop(box)
    im = dewatermark(im)
    im = im.convert("RGBa").resize((size, size), Image.LANCZOS).convert("RGBA")

    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        (0, 0, size - 1, size - 1), radius=max(1, int(round(size * radius_ratio))), fill=255
    )
    im.putalpha(mask)
    return scrim(im, scrim_h)


def to_bin(im: Image.Image, dst: str, size: int) -> None:
    px = im.load()
    rgb = bytearray(size * size * 2)
    a8 = bytearray(size * size)
    for y in range(size):
        for x in range(size):
            r, g, b, al = px[x, y]
            if al < 8:
                continue
            v = ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)
            i = y * size + x
            rgb[2 * i] = v & 0xFF
            rgb[2 * i + 1] = (v >> 8) & 0xFF
            a8[i] = al
    with open(dst, "wb") as f:
        f.write(rgb)
        f.write(a8)


def convert(src: str, dst: str, size: int = 104, mode: str = "auto",
            key: tuple[int, int, int] | None = None, tol: int = 26,
            ratio: float = 0.9, scrim_h: int = 34) -> str:
    im = Image.open(src).convert("RGBA")
    if mode == "auto":
        if im.getchannel("A").getextrema()[0] < 250:
            mode = "alpha"
        else:
            mode = "key" if key else "square"

    if mode == "alpha":
        out = fit(im, size, 1.0)
    elif mode == "key":
        out = fit(key_background(im, key or edge_color(im), tol), size, ratio)
    else:
        out = square_icon(im, size, scrim_h=scrim_h)

    to_bin(out, dst, size)
    return mode


if __name__ == "__main__":
    argv = sys.argv[1:]
    pos = [a for a in argv if not a.startswith("--")]
    if len(pos) < 2:
        print(__doc__)
        raise SystemExit(2)

    src, dst = pos[0], pos[1]
    size = int(pos[2]) if len(pos) > 2 else 104
    mode = pos[3] if len(pos) > 3 else "auto"
    key = None
    tol = 26
    scrim_h = 30
    for a in argv:
        if a.startswith("--key="):
            h = a.split("=", 1)[1].lstrip("#")
            key = tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))  # type: ignore[assignment]
        elif a.startswith("--tol="):
            tol = int(a.split("=", 1)[1])
        elif a.startswith("--scrim="):
            scrim_h = int(a.split("=", 1)[1])

    used = convert(src, dst, size, mode, key, tol, scrim_h=scrim_h)  # type: ignore[arg-type]
    print(f"{dst}: {size}x{size} 模式={used} 字节={size * size * 3}")
