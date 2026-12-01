#!/usr/bin/env python3
"""把整张背景插画切成 240x240 的 LVGL 位图（RGB565，不带 alpha）。

用法：
    python tools/gen_weather_photo.py <图片路径> [--c]

裁剪策略：
    原图 2336x1056（2.21:1），屏幕 240x240（1:1），必须切一个 1056x1056 的方窗。
    - 窗口左边界 839：让房子（原图 x≈1495）落在屏幕水平 62% 处，和参考稿一致
    - 同时把右下角的水印（原图 x>2200）和右上角第二个高光切在窗外
    - 地平线在原图 y≈866，缩到 240 后落在 y≈197，牌面留出的卡片区正好压在草地上

为什么用整图而不是分层：
    这张图自带天空/云/丘陵/房子/草地，分层反而要重绘，直接铺满最省事。
    天气状态（夜/雨/阴）在固件里用半透明遮罩染色 + 代码叠加雨雪太阳，
    这样 8 种天气共用同一张 115KB 的底图，不会把分区吃穿。

为什么要把原图的太阳抹掉（erase_sunrays）：
    原图右上角有放射状阳光，是"永恒大晴天"。底图必须保持中性，
    太阳/月亮由固件按 icon 现画，否则下雨下雪时背景还挂着大太阳就穿帮了。
"""
from PIL import Image
import argparse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "main" / "assets"
OUT_W = OUT_H = 240

# 原图 2336x1056 上的取景窗（裁出正方形）
# Y 从 140 起：把右上角那颗太阳的本体切到画外，只留下柔和光晕，
#   否则"22:58"会正好压在白得发亮的太阳核心上，白字看不清
# X 从 936 起：房子（原图 x≈1495）落在屏幕水平 60%，
#   同时把右下角水印（x>2200）切在窗外
CROP_X0 = 936
CROP_Y0 = 140
CROP_SIZE = 916


def erase_sunrays(img: Image.Image) -> Image.Image:
    """抹掉右上角的太阳光晕与放射光束，把底图做成"中性天气"。

    原图的太阳本体在裁切时已经到了画外，但光晕和斜向光束还留在右上角。
    实测这些光束只比同高度的天空亮 5~12 个灰阶，肉眼觉得扎眼是因为它们是
    *有结构的斜纹*，不是亮度。所以处理方式不是压暗，而是"换掉"：
    用同一行左侧干净天空的逐行平均色覆盖，再乘一层软 mask 融合。

    天空本身是平滑的竖向渐变，逐行取色覆盖后不会露出补丁；
    mask 在 y>=74 归零，避免吃到右下角的白云（云顶约在 y=80）。
    """
    w, h = img.size
    px = img.load()

    # 每行的参考色：取左侧干净天空（x 15~85）。右侧被光照漂白，不能当参考。
    ref = []
    for y in range(h):
        r = g = b = 0
        n = 0
        for x in range(15, 86):
            c = px[x, y]
            r += c[0]
            g += c[1]
            b += c[2]
            n += 1
        ref.append((r / n, g / n, b / n))

    def smooth(t: float) -> float:
        t = max(0.0, min(1.0, t))
        return t * t * (3.0 - 2.0 * t)      # smoothstep，边界不出硬线

    touched = 0
    for y in range(0, 90):
        my = smooth((74.0 - y) / 26.0)      # y<=48 全替换，y>=74 不动
        if my <= 0.002:
            continue
        ry, gy, by = ref[y]
        for x in range(100, w):
            mx = smooth((x - 108.0) / 44.0)  # x<=108 不动，x>=152 全替换
            m = my * mx
            if m <= 0.002:
                continue
            c = px[x, y]
            px[x, y] = (int(c[0] + (ry - c[0]) * m + 0.5),
                        int(c[1] + (gy - c[1]) * m + 0.5),
                        int(c[2] + (by - c[2]) * m + 0.5))
            touched += 1
    print(f"抹除太阳光晕：{touched} px")
    return img


def to_rgb565(img: Image.Image) -> bytes:
    """RGB → LVGL RGB565（小端，无 alpha）。"""
    w, h = img.size
    px = img.load()
    buf = bytearray()
    for y in range(h):
        for x in range(w):
            r, g, b = px[x, y][:3]
            v = ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)
            buf.append(v & 0xFF)
            buf.append(v >> 8)
    return bytes(buf)


def emit_c(name: str, img: Image.Image, comment: str) -> str:
    w, h = img.size
    data = to_rgb565(img)
    out = [f"/**\n * 自动生成，请勿手改：{comment}\n"
           f" * {w}x{h}，LV_COLOR_FORMAT_RGB565（w*h 个 RGB565 小端，无 alpha）\n"
           f" * 生成脚本：tools/gen_weather_photo.py\n */\n#include \"lvgl.h\"\n",
           f"static const uint8_t {name}_data[] = {{"]
    for i in range(0, len(data), 16):
        out.append("    " + ", ".join(f"0x{b:02x}" for b in data[i:i + 16]) + ",")
    out.append("};\n")
    out.append(f"const lv_image_dsc_t {name} = {{\n"
               f"    .header = {{\n"
               f"        .magic = LV_IMAGE_HEADER_MAGIC,\n"
               f"        .cf = LV_COLOR_FORMAT_RGB565,\n"
               f"        .w = {w},\n"
               f"        .h = {h},\n"
               f"        .stride = {w * 2},\n"
               f"    }},\n"
               f"    .data_size = {len(data)},\n"
               f"    .data = {name}_data,\n"
               f"}};\n")
    return "\n".join(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("--c", action="store_true")
    args = ap.parse_args()

    im = Image.open(args.src).convert("RGB")
    print("原图", im.size)

    box = (CROP_X0, CROP_Y0, CROP_X0 + CROP_SIZE, CROP_Y0 + CROP_SIZE)
    crop = im.crop(box)
    out = crop.resize((OUT_W, OUT_H), Image.LANCZOS)
    out = erase_sunrays(out)

    preview = ROOT / "build_preview"
    preview.mkdir(exist_ok=True)
    out.resize((480, 480), Image.NEAREST).save(preview / "weather_bg_240.png")

    print("取景窗", box, "-> 输出", out.size,
          "bytes =", len(to_rgb565(out)))

    if args.c:
        (ASSETS / "weather_bg.c").write_text(
            emit_c("weather_bg", out, "天气页背景（天空/云/丘陵/小房子/草地）"),
            encoding="utf-8")
        print("已写出", ASSETS / "weather_bg.c")


if __name__ == "__main__":
    main()
