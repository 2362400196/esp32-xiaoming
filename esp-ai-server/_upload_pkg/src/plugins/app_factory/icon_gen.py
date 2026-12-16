"""生成桌面应用图标：56x56 RGB565A8 裸图，与固件 lvgl.img / 桌面格子同一格式。

格式（固件 lua_lvgl.c 的约定）：
    w*h*2 字节 RGB565 小端 + w*h 字节 A8 透明度平面

图标本身是"圆角方块 + 一个字"，不追求好看，追求一眼能区分：
底色由应用名哈希决定（同一个应用每次装颜色一致），字取名字首字。
"""
from __future__ import annotations

import hashlib
from pathlib import Path

# 底色候选：避开主题里的警告红/成功绿，那两种颜色在桌面上有语义
_PALETTE = [
    (0x5B, 0x8D, 0xEF),   # 蓝
    (0x8B, 0x7C, 0xF0),   # 紫
    (0xE8, 0x8B, 0x5A),   # 橙
    (0x4F, 0xB6, 0xA0),   # 青
    (0xD9, 0x6B, 0x9C),   # 粉
    (0x6C, 0x8B, 0x74),   # 灰绿
    (0xC9, 0x8B, 0x3F),   # 土黄
]

_FONT_CANDIDATES = [
    r"C:\Windows\Fonts\Deng.ttf",
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    r"C:\Windows\Fonts\arialbd.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
]


def _pick_color(seed: str) -> tuple[int, int, int]:
    h = hashlib.md5(seed.encode("utf-8")).digest()
    return _PALETTE[h[0] % len(_PALETTE)]


def _load_font(size: int):
    from PIL import ImageFont
    for path in _FONT_CANDIDATES:
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
    return ImageFont.load_default()


def _rgb565(r: int, g: int, b: int) -> int:
    return ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)


def render_icon(char: str, seed: str, size: int = 56) -> bytes:
    """渲染图标，返回 RGB565A8 裸字节。"""
    from PIL import Image, ImageDraw

    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    radius = max(4, int(size * 0.28))
    draw.rounded_rectangle([0, 0, size - 1, size - 1], radius=radius,
                           fill=_pick_color(seed) + (255,))

    ch = (char or "?").strip()[:1] or "?"
    font = _load_font(int(size * 0.58))
    # 中文字形在视觉上偏上，手动往下挪一点
    bbox = draw.textbbox((0, 0), ch, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    draw.text(((size - tw) / 2 - bbox[0], (size - th) / 2 - bbox[1] + size * 0.03),
              ch, font=font, fill=(255, 255, 255, 255))

    px = img.load()
    rgb = bytearray(size * size * 2)
    alpha = bytearray(size * size)
    for y in range(size):
        for x in range(size):
            r, g, b, a = px[x, y]
            v = _rgb565(r, g, b)
            i = y * size + x
            rgb[i * 2] = v & 0xFF
            rgb[i * 2 + 1] = (v >> 8) & 0xFF
            alpha[i] = a
    return bytes(rgb) + bytes(alpha)


def save_icon(path: str | Path, char: str, seed: str, size: int = 56) -> int:
    """写图标文件，返回字节数（56x56 应为 9408）。"""
    data = render_icon(char, seed, size=size)
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_bytes(data)
    return len(data)


def preview_png(char: str, seed: str, size: int = 56, scale: int = 4) -> bytes:
    """调试图标用的 PNG（仅排查用，不参与安装）。"""
    from io import BytesIO
    from PIL import Image

    raw = render_icon(char, seed, size=size)
    n = size * size * 2          # RGB565 平面长度，A8 平面从这里开始
    img = Image.new("RGBA", (size, size))
    px = img.load()
    for y in range(size):
        for x in range(size):
            i = y * size + x
            v = raw[i * 2] | (raw[i * 2 + 1] << 8)
            r = ((v >> 11) & 0x1F) * 255 // 31
            g = ((v >> 5) & 0x3F) * 255 // 63
            b = (v & 0x1F) * 255 // 31
            px[x, y] = (r, g, b, raw[n + i])
    buf = BytesIO()
    img.resize((size * scale, size * scale), Image.NEAREST).save(buf, "PNG")
    return buf.getvalue()


if __name__ == "__main__":
    import sys
    out = sys.argv[1] if len(sys.argv) > 1 else "icon.bin"
    char = sys.argv[2] if len(sys.argv) > 2 else "记"
    print("bytes:", save_icon(out, char, seed=out))
