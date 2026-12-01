# -*- coding: utf-8 -*-
"""把固件里的底图（weather_bg.c，RGB565 原始数据）解出来，塞进预览台 HTML。

底图必须取固件里那份，不能用别处的图：
固件用的是 240x240 RGB565 小端、无 alpha；换成任何"看起来一样"的 PNG
都会让配色和实机对不上，预览就失去意义了。

用法：
    python tools/weather_sim/build.py
产物：
    tools/weather_sim/index.html   （自包含单文件，双击即可看）
"""
from __future__ import annotations

import base64
import io
import re
import sys
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
SRC_C = ROOT / "esp-ai-idf-client" / "main" / "assets" / "weather_bg.c"
TPL = Path(__file__).resolve().parent / "studio.template.html"
OUT = Path(__file__).resolve().parent / "index.html"


def decode_bg() -> Image.Image:
    text = SRC_C.read_text(encoding="utf-8", errors="ignore")
    m = re.search(r"weather_bg_data\[\]\s*=\s*\{(.*?)\};", text, re.S)
    if not m:
        sys.exit(f"没在 {SRC_C} 里找到 weather_bg_data[]")
    raw = bytes(int(v, 16) for v in re.findall(r"0x([0-9a-fA-F]{2})", m.group(1)))

    # 尺寸从注释头里读，读不到就按 240x240
    size = re.search(r"(\d+)x(\d+)\s*，LV_COLOR_FORMAT_RGB565", text)
    w, h = (int(size.group(1)), int(size.group(2))) if size else (240, 240)
    if len(raw) < w * h * 2:
        sys.exit(f"底图数据不足：{len(raw)} 字节，期望 {w * h * 2}")

    img = Image.new("RGB", (w, h))
    px = img.load()
    for i in range(w * h):
        v = raw[2 * i] | (raw[2 * i + 1] << 8)      # 小端
        r = ((v >> 11) & 0x1F) * 255 // 31
        g = ((v >> 5) & 0x3F) * 255 // 63
        b = (v & 0x1F) * 255 // 31
        px[i % w, i // w] = (r, g, b)
    return img


def decode_moon() -> Image.Image:
    """月亮图标：32x32 ARGB8565（每像素 A + RGB565，stride 96）。"""
    src = ROOT / "esp-ai-idf-client" / "main" / "fonts" / "weather_icon_moon.c"
    text = src.read_text(encoding="utf-8", errors="ignore")
    m = re.search(r"weather_icon_moon_data\[\]\s*=\s*\{(.*?)\};", text, re.S)
    if not m:
        sys.exit(f"没在 {src} 里找到 weather_icon_moon_data[]")
    raw = bytes(int(v, 16) for v in re.findall(r"0x([0-9a-fA-F]{2})", m.group(1)))

    w = h = 32
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    px = img.load()
    for i in range(w * h):
        a = raw[3 * i]
        v = raw[3 * i + 1] | (raw[3 * i + 2] << 8)
        r = ((v >> 11) & 0x1F) * 255 // 31
        g = ((v >> 5) & 0x3F) * 255 // 63
        b = (v & 0x1F) * 255 // 31
        px[i % w, i // w] = (r, g, b, a)
    return img


def main() -> None:
    if not TPL.exists():
        sys.exit(f"缺少模板：{TPL}")
    img = decode_bg()

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    moon = decode_moon()
    mbuf = io.BytesIO()
    moon.save(mbuf, format="PNG", optimize=True)
    moon_b64 = base64.b64encode(mbuf.getvalue()).decode("ascii")

    html = (TPL.read_text(encoding="utf-8")
            .replace("__BG_B64__", b64)
            .replace("__MOON_B64__", moon_b64))
    OUT.write_text(html, encoding="utf-8")

    # 顺手存一份 png，方便肉眼核对底图/月亮有没有解错
    img.save(Path(__file__).resolve().parent / "bg_check.png")
    moon.resize((128, 128), Image.NEAREST).save(
        Path(__file__).resolve().parent / "moon_check.png")
    print(f"底图 {img.width}x{img.height}，PNG {len(buf.getvalue())} 字节，base64 {len(b64)} 字符")
    print(f"月亮 32x32 ARGB，PNG {len(mbuf.getvalue())} 字节")
    print(f"输出 {OUT}  ({OUT.stat().st_size} 字节)")


if __name__ == "__main__":
    main()
