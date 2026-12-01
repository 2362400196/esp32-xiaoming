#!/usr/bin/env python3
"""生成天气页背景素材（LVGL RGB565A8，带 alpha 通道）。

用法：
    python tools/gen_weather_bg.py                 # 只生成预览 PNG 到 build_preview/
    python tools/gen_weather_bg.py --c             # 同时写出 main/assets/*.c

产物：
    weather_cloud   132x64   一团柔边白云（缩放复用，避免"三个圆"的拼接感）
    weather_meadow  240x100  丘陵轮廓 + 渐远草地 + 小花 + 小房子（贴在 240 基准的 y=140）

为什么用图片而不是 LVGL 图元拼：
    圆叠加时 alpha 会在重叠区二次混合，边缘一圈比主体亮，一眼能看出是几个圆拼的；
    草地的不规则丘陵轮廓用圆角矩形也画不出来。位图一次画好，缩放/透明都交给 LVGL。
"""
from PIL import Image, ImageDraw, ImageFilter
import argparse
import math
import random
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "main" / "assets"
PREVIEW = ROOT / "build_preview"

CLOUD_W, CLOUD_H = 132, 64
MEADOW_W, MEADOW_H = 240, 100


# ── 工具 ────────────────────────────────────────────────────────────

def to_rgb565a8(img: Image.Image) -> bytes:
    """RGBA → LVGL RGB565A8：先 w*h 个小端 RGB565，再 w*h 字节 alpha。"""
    w, h = img.size
    px = img.load()
    rgb = bytearray()
    alpha = bytearray()
    for y in range(h):
        for x in range(w):
            r, g, b, a = px[x, y]
            v = ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)
            rgb.append(v & 0xFF)
            rgb.append(v >> 8)
            alpha.append(a)
    return bytes(rgb + alpha)


def emit_c(name: str, img: Image.Image, comment: str) -> str:
    w, h = img.size
    data = to_rgb565a8(img)
    out = [f"/**\n * 自动生成，请勿手改：{comment}\n"
           f" * {w}x{h}，LV_COLOR_FORMAT_RGB565A8（w*h 个 RGB565 小端 + w*h 字节 alpha）\n"
           f" * 生成脚本：tools/gen_weather_bg.py\n */\n#include \"lvgl.h\"\n",
           f"static const uint8_t {name}_data[] = {{"]
    for i in range(0, len(data), 16):
        out.append("    " + ", ".join(f"0x{b:02x}" for b in data[i:i + 16]) + ",")
    out.append("};\n")
    out.append(f"const lv_image_dsc_t {name} = {{\n"
               f"    .header = {{\n"
               f"        .magic = LV_IMAGE_HEADER_MAGIC,\n"
               f"        .cf = LV_COLOR_FORMAT_RGB565A8,\n"
               f"        .w = {w},\n"
               f"        .h = {h},\n"
               f"        .stride = {w * 2},\n"
               f"    }},\n"
               f"    .data_size = {len(data)},\n"
               f"    .data = {name}_data,\n"
               f"}};\n")
    return "\n".join(out)


# ── 云 ──────────────────────────────────────────────────────────────

def make_cloud() -> Image.Image:
    """一团积云：多个大小不一的椭圆 + 平底，适度模糊后再把 alpha 拉回来。

    关键是不让任何一个圆的边界留下来——模糊半径要大于圆的间距，
    拉回 alpha 用乘系数而不是线性拉伸，避免边缘重新变硬。
    底面单独压一层冷灰：真实积云的下半部是背光的，全白会像个棉花球。
    """
    S = 3  # 超采样倍数，缩回原尺寸时天然抗锯齿
    w, h = CLOUD_W * S, CLOUD_H * S
    mask = Image.new("L", (w, h), 0)
    d = ImageDraw.Draw(mask)

    # (cx, cy, rx, ry) 以 132x64 为基准，画的时候乘 S
    blobs = [
        (30, 44, 20, 13),
        (44, 38, 22, 16),
        (58, 30, 25, 19),
        (74, 27, 22, 18),
        (90, 31, 24, 18),
        (104, 38, 19, 14),
        (114, 45, 15, 11),
        (40, 49, 24, 12),
        (70, 48, 30, 13),
        (98, 48, 22, 12),
    ]
    for cx, cy, rx, ry in blobs:
        d.ellipse([(cx - rx) * S, (cy - ry) * S, (cx + rx) * S, (cy + ry) * S], fill=255)
    # 平底：积云底部是平的
    d.rounded_rectangle([22 * S, 44 * S, 112 * S, 56 * S], radius=6 * S, fill=255)

    mask = mask.filter(ImageFilter.GaussianBlur(3.0 * S))

    # 拉回不透明度（模糊把峰值削掉了）
    lut = []
    for v in range(256):
        a = min(255.0, v * 2.6)
        if a > 200:               # 主体实一点
            a = 200 + (a - 200) * 2.0
        lut.append(int(min(255, a)))
    mask = mask.point(lut)

    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    px = mask.load()
    dst = img.load()
    for y in range(h):
        # 顶部纯白，往下逐渐转成冷灰（背光面），云才有体积感
        t = y / (h - 1)
        shade = max(0.0, (t - 0.30) / 0.70) ** 1.2
        r = int(255 - 34 * shade)
        g = int(255 - 26 * shade)
        b = int(255 - 12 * shade)
        for x in range(w):
            a = px[x, y]
            if a:
                dst[x, y] = (r, g, b, a)

    return img.resize((CLOUD_W, CLOUD_H), Image.LANCZOS)


# ── 草地 ────────────────────────────────────────────────────────────

def horizon(x: int, w: int) -> float:
    """丘陵轮廓：起伏 + 右侧略高（房子站的地方）。返回该列地平线的 y。"""
    y = (5.0
         + 4.2 * math.sin(x / 47.0)
         + 2.6 * math.sin(x / 21.0 + 1.7)
         + 1.3 * math.sin(x / 9.0 + 0.4))
    # 右侧（房子脚下）抬起来一点，避免房子悬空
    if x > 130:
        y -= 2.0 * math.sin(min(1.0, (x - 130) / 70.0) * math.pi)
    return y


def lerp(a, b, t):
    return tuple(int(round(a[i] + (b[i] - a[i]) * t)) for i in range(3))


def make_meadow() -> Image.Image:
    S = 2
    w, h = MEADOW_W * S, MEADOW_H * S
    img = Image.new("RGB", (w, h), (0, 0, 0))
    px = img.load()

    far = (0xAC, 0xD8, 0x74)     # 地平线附近（受雾影响，偏白偏黄）
    mid = (0x79, 0xB8, 0x45)
    near = (0x46, 0x82, 0x2C)    # 近处（暗）
    sky = (0xB6, 0xDE, 0xF2)     # 天际色，用来做地平线雾化

    rnd = random.Random(20261128)

    def patch(x, y):
        """柔和的色块扰动：几组不同周期的正弦叠加，做出田块明暗差异。

        不能画横线——等距横线在 240 宽的屏上会读成扫描线，一眼就假。
        """
        v = (0.55 * math.sin(x / 37.0 + y / 23.0)
             + 0.30 * math.sin(x / 13.0 - y / 31.0 + 2.1)
             + 0.15 * math.sin((x + y) / 8.0 + 0.7))
        return v

    for y in range(h):
        t = max(0.0, min(1.0, y / (h - 1)))
        tt = t ** 0.82
        base = lerp(far, mid, tt / 0.5) if tt < 0.5 else lerp(mid, near, (tt - 0.5) / 0.5)
        for x in range(w):
            k = patch(x, y) * (10 + 26 * t)          # 越近对比越强
            c = tuple(max(0, min(255, int(v + k))) for v in base)
            px[x, y] = c

    d = ImageDraw.Draw(img)

    # 地平线雾化：最上面 10px 往天色靠，缓解「绿块突然开始」的断层。
    # 系数别太大，否则地平线会出现一条比天空还亮的白边
    for y in range(min(h, 10 * S)):
        f = (1.0 - y / (10 * S)) ** 1.6 * 0.30
        for x in range(w):
            c = px[x, y]
            px[x, y] = tuple(int(c[i] + (sky[i] - c[i]) * f) for i in range(3))

    # 小花：数量少、往下聚，避免满屏噪点
    for _ in range(26):
        x = rnd.randrange(w)
        y = rnd.randrange(int(h * 0.42), h)
        depth = (y - h * 0.42) / (h * 0.58)
        color = rnd.choice([(255, 255, 255), (255, 240, 170), (255, 214, 228),
                            (255, 255, 255), (255, 250, 210)])
        if depth < 0.35:
            px[x, y] = color
        else:
            r = S if depth < 0.75 else S + 1
            d.ellipse([x - r, y - r, x + r, y + r], fill=color)

    # 草簇：短促两笔，只在近处
    for _ in range(20):
        x = rnd.randrange(w)
        y = rnd.randrange(int(h * 0.5), h)
        d.line([(x, y), (x - S, y - 3 * S)], fill=(0x35, 0x69, 0x22), width=S)
        d.line([(x, y), (x + S, y - 4 * S)], fill=(0x3C, 0x74, 0x27), width=S)

    # 地平线上的灌木/小树丛：给远景一点起伏，不然天地交界太平
    for bx, br, bdr in ((38, 7, 1.0), (96, 5, 0.9), (206, 6, 0.95)):
        by = horizon(bx * S / S, w / S) * S
        col = tuple(int(v * bdr) for v in (0x3E, 0x76, 0x30))
        d.ellipse([bx * S - br * S, by - br * S * 1.3, bx * S + br * S, by + br * S * 0.6],
                  fill=col)

    img = img.resize((MEADOW_W, MEADOW_H), Image.LANCZOS)

    # alpha：丘陵以下不透明，以上透明（房顶可以高出地平线）
    alpha = Image.new("L", (MEADOW_W, MEADOW_H), 0)
    ad = ImageDraw.Draw(alpha)
    poly = [(x, horizon(x, MEADOW_W)) for x in range(MEADOW_W)]
    ad.polygon(poly + [(MEADOW_W - 1, MEADOW_H), (0, MEADOW_H)], fill=255)

    # ── 小房子（站在地平线上，底部会被三张卡压住一小截）──
    house = Image.new("RGBA", (MEADOW_W, MEADOW_H), (0, 0, 0, 0))
    hd = ImageDraw.Draw(house)
    hx0, hx1 = 152, 184            # 墙体左右
    hbase = 34                     # 墙脚
    htop = 16                      # 屋檐
    cx = (hx0 + hx1) // 2

    # 地面投影
    hd.ellipse([hx0 - 5, hbase - 3, hx1 + 5, hbase + 3], fill=(0x2E, 0x5C, 0x1E, 110))
    # 烟囱（先画，被屋顶压住底边）
    hd.rectangle([170, 5, 175, 13], fill=(0xA9, 0x47, 0x33, 255))
    hd.rectangle([169, 4, 176, 6], fill=(0x8B, 0x38, 0x27, 255))
    # 墙
    hd.rectangle([hx0, htop, hx1, hbase], fill=(0xF6, 0xF1, 0xE4, 255))
    hd.rectangle([hx1 - 7, htop, hx1, hbase], fill=(0xDE, 0xD6, 0xC2, 255))   # 右侧暗面
    hd.rectangle([hx0, hbase - 2, hx1, hbase], fill=(0xC9, 0xC0, 0xAB, 255))
    # 屋顶：坡要缓、檐要出挑，否则像积木
    hd.polygon([(hx0 - 6, htop + 2), (cx, 4), (hx1 + 6, htop + 2)], fill=(0xC0, 0x53, 0x3A, 255))
    hd.polygon([(cx, 4), (hx1 + 6, htop + 2), (cx, htop + 2)], fill=(0x9E, 0x41, 0x2D, 255))
    hd.line([(hx0 - 6, htop + 2), (hx1 + 6, htop + 2)], fill=(0x7E, 0x33, 0x22, 255), width=1)
    # 门 + 两扇窗
    hd.rectangle([cx - 5, hbase - 13, cx + 5, hbase], fill=(0x7E, 0x50, 0x33, 255))
    hd.rectangle([cx - 4, hbase - 12, cx + 4, hbase - 1], fill=(0x99, 0x64, 0x41, 255))
    for wx in (hx0 + 4, hx1 - 12):
        hd.rectangle([wx, htop + 4, wx + 8, htop + 12], fill=(0x9C, 0xC0, 0xD8, 255))
        hd.line([(wx + 4, htop + 4), (wx + 4, htop + 12)], fill=(0xF6, 0xF1, 0xE4, 255), width=1)
        hd.line([(wx, htop + 8), (wx + 8, htop + 8)], fill=(0xF6, 0xF1, 0xE4, 255), width=1)
        hd.rectangle([wx, htop + 4, wx + 8, htop + 12], outline=(0xE8, 0xE2, 0xD2, 255), width=1)

    img.paste(house, (0, 0), house)
    alpha.paste(house.split()[3], (0, 0), house.split()[3])

    # 地平线做 1px 羽化，别出现锯齿硬边
    alpha = alpha.filter(ImageFilter.GaussianBlur(0.6))

    out = img.convert("RGBA")
    out.putalpha(alpha)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--c", action="store_true", help="同时写出 C 源文件到 main/assets/")
    args = ap.parse_args()

    PREVIEW.mkdir(exist_ok=True)
    cloud = make_cloud()
    meadow = make_meadow()

    # 预览：把两块素材贴到天空渐变上，直接看合成效果
    sky = Image.new("RGB", (240, 240))
    sp = sky.load()
    for y in range(240):
        t = y / 239
        c = lerp((0x3E, 0x93, 0xDB), (0xB6, 0xDE, 0xF2), t ** 0.9)
        for x in range(240):
            sp[x, y] = c
    big = cloud.resize((132, 64), Image.LANCZOS)
    small = cloud.resize((78, 38), Image.LANCZOS)
    sky.paste(big, (109, 28), big)
    sky.paste(small, (34, 96), small)
    sky.paste(meadow.resize((240, 100), Image.LANCZOS), (0, 140), meadow.resize((240, 100), Image.LANCZOS))
    sky.resize((480, 480), Image.NEAREST).save(PREVIEW / "weather_bg_preview.png")
    cloud.resize((264, 128), Image.NEAREST).save(PREVIEW / "weather_cloud.png")
    meadow.resize((480, 200), Image.NEAREST).save(PREVIEW / "weather_meadow.png")

    print("cloud ", cloud.size, "bytes(c) =", len(to_rgb565a8(cloud)))
    print("meadow", meadow.size, "bytes(c) =", len(to_rgb565a8(meadow)))
    print("preview ->", PREVIEW)

    if args.c:
        (ASSETS / "weather_cloud.c").write_text(
            emit_c("weather_cloud", cloud, "天气页云朵（柔边积云）"), encoding="utf-8")
        (ASSETS / "weather_meadow.c").write_text(
            emit_c("weather_meadow", meadow, "天气页草地（丘陵轮廓 + 小花 + 小房子）"), encoding="utf-8")
        print("C 源文件已写入", ASSETS)


if __name__ == "__main__":
    main()
