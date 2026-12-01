# -*- coding: utf-8 -*-
"""把天光模型在若干时刻的样子合成成一张对比图，用来判断太阳/月亮会不会
压到温度数字、或者飘到云上。只是离线验证，不参与固件。"""
import math
import os
from PIL import Image, ImageDraw, ImageFont

BASE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "esp-ai-idf-client",
                    "build_preview", "weather_bg_240.png")
FONT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "esp-ai-idf-client", "main",
                    "fonts", "AlibabaPuHuiTi-3-55-Regular.ttf")

W = H = 240
SKY_X0, SKY_X1 = 120, 228
SKY_Y_HOR, SKY_Y_TOP = 100, 40

KEYS = [
    (0.0, 0x0A1730, 196), (4.0, 0x0E1E3E, 184), (5.2, 0x2C2B58, 158),
    (5.9, 0x8E4C63, 126), (6.6, 0xE08A50, 90), (7.6, 0xFFC98C, 42),
    (9.0, 0xDFF0FF, 0), (15.0, 0xFFF2D8, 0), (16.6, 0xFFCE8C, 26),
    (17.4, 0xF09050, 76), (18.3, 0x9A4E6E, 132), (19.6, 0x2A3560, 168),
    (21.5, 0x101E3E, 188), (24.0, 0x0A1730, 196),
]


def lerp(a, b, t):
    t = max(0.0, min(1.0, t))
    ar, ag, ab = (a >> 16) & 255, (a >> 8) & 255, a & 255
    br, bg, bb = (b >> 16) & 255, (b >> 8) & 255, b & 255
    return (int(ar + (br - ar) * t), int(ag + (bg - ag) * t), int(ab + (bb - ab) * t))


def sky(h):
    for i in range(len(KEYS) - 1):
        h0, c0, o0 = KEYS[i]
        h1, c1, o1 = KEYS[i + 1]
        if h0 <= h <= h1:
            t = (h - h0) / (h1 - h0) if h1 > h0 else 0
            return lerp(c0, c1, t), o0 + (o1 - o0) * t
    return (0, 0, 0), 0


def sun_moon(h, day_len=9.85):
    rise, sets = 12 - day_len / 2, 12 + day_len / 2
    sun = moon = None
    if rise <= h <= sets:
        p = (h - rise) / (sets - rise)
        ele = math.sin(math.pi * p)
        sun = (SKY_X0 + p * (SKY_X1 - SKY_X0), SKY_Y_HOR - ele * (SKY_Y_HOR - SKY_Y_TOP), ele)
    nl = 24 - day_len
    mp = (h - sets) / nl if h > sets else (h + 24 - sets) / nl
    if 0 <= mp <= 1:
        ele = math.sin(math.pi * mp)
        moon = (SKY_X0 + mp * (SKY_X1 - SKY_X0), SKY_Y_HOR - ele * (SKY_Y_HOR - SKY_Y_TOP), ele)
    return rise, sets, sun, moon


def glow(img, cx, cy, r_core, col_core, col_halo):
    ov = Image.new("RGBA", img.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(ov)
    for r in range(40, r_core, -1):
        a = int(26 * (1 - (r - r_core) / (40 - r_core)) ** 1.5)
        d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=col_halo + (max(a, 0),))
    d.ellipse([cx - r_core, cy - r_core, cx + r_core, cy + r_core], fill=col_core + (248,))
    return Image.alpha_composite(img, ov)


def layout(img):
    """按固件的版式把文字画上去（只画位置，用来判断遮挡）"""
    d = ImageDraw.Draw(img)
    f16 = ImageFont.truetype(FONT, 16)
    f72 = ImageFont.truetype(FONT, 72)
    d.text((14, 10), "西安", font=f16, fill=(255, 255, 255))
    t = "11:52"
    d.text((226 - d.textlength(t, font=f16), 10), t, font=f16, fill=(255, 255, 255))
    d.text((12, 22), "26°", font=f72, fill=(255, 255, 255))
    d.text((14, 92), "体感 25°", font=f16, fill=(234, 244, 255))
    for i, (x, s) in enumerate([(14, "湿度"), (90, "风速"), (166, "气压")]):
        d.text((x, 116), s, font=f16, fill=(234, 244, 255))
    for i, (x, s) in enumerate([(14, "51%"), (90, "2m/s"), (166, "1013")]):
        d.text((x, 136), s, font=f16, fill=(255, 255, 255))
    for x, lab, val in [(12, "午后", "晴 26°"), (86, "傍晚", "晴 22°"), (160, "夜间", "晴 15°")]:
        ov = Image.new("RGBA", (68, 52), (0, 0, 0, 0))
        od = ImageDraw.Draw(ov)
        od.rounded_rectangle([0, 0, 67, 51], 12, fill=(255, 253, 244, 56),
                             outline=(255, 255, 255, 70))
        img.alpha_composite(ov, (x, 182))
        d = ImageDraw.Draw(img)
        d.text((x + 8, 189), lab, font=f16, fill=(234, 244, 255))
        d.text((x + 4, 209), val, font=f16, fill=(255, 255, 255))
    return img


def render(h):
    img = Image.open(BASE).convert("RGBA")
    col, opa = sky(h)
    if opa > 0:
        ov = Image.new("RGBA", img.size, col + (int(opa),))
        img = Image.alpha_composite(img, ov)
    _, _, sun, moon = sun_moon(h)
    if sun:
        ele = sun[2]
        core = lerp(0xFF9A4A, 0xFFF8D8, ele * ele)
        halo = lerp(0xFF8A3A, 0xFFECAE, ele)
        img = glow(img, int(sun[0]), int(sun[1]), 14, core, halo)
    if moon:
        # 用月亮贴图（如果有）
        mp = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "esp-ai-idf-client",
                          "build_preview", "weather_icon_moon.png")
        if os.path.exists(mp):
            m = Image.open(mp).convert("RGBA")
            img.alpha_composite(m, (int(moon[0]) - m.width // 2, int(moon[1]) - m.height // 2))
    img = layout(img)
    d = ImageDraw.Draw(img)
    d.text((4, 222), f"{h:04.1f}h  天光{col} opa{int(opa)}", font=ImageFont.truetype(FONT, 12),
           fill=(255, 255, 255))
    return img


def main():
    hours = [6.0, 7.5, 9.0, 12.0, 15.0, 16.6, 17.5, 18.5, 20.0, 22.0, 0.0, 3.0]
    sheet = Image.new("RGB", (W * 6, H * 2), (18, 18, 20))
    for i, h in enumerate(hours):
        sheet.paste(render(h).convert("RGB"), ((i % 6) * W, (i // 6) * H))
    out = os.path.join(os.path.dirname(__file__), "preview_sky_sheet.png")
    sheet.save(out)
    print("saved", out)


if __name__ == "__main__":
    main()
