# -*- coding: utf-8 -*-
"""240x320 天气页像素级模拟：验证天光层与底图缩放方式对观感的影响。
底图取固件 weather_bg.c 的原始 RGB565，纹理与实机一致。"""
import re
from PIL import Image, ImageDraw, ImageFont

SRC = 'esp-ai-idf-client/main/assets/weather_bg.c'
F_CN = 'C:/Windows/Fonts/msyhbd.ttc'
F_NUM = 'C:/Windows/Fonts/msyhbd.ttc'

W, H = 240, 320
C_TEXT, C_TEXT_DIM = (255, 255, 255), (234, 244, 255)
C_CARD_BG = (0xFF, 0xFD, 0xF4)
C_SHADOW = (0x10, 0x22, 0x33)


def load_bg():
    t = open(SRC, encoding='utf-8', errors='ignore').read()
    m = re.search(r'weather_bg_data\[\]\s*=\s*\{(.*?)\};', t, re.S)
    raw = bytes(int(v, 16) for v in re.findall(r'0x([0-9a-fA-F]{2})', m.group(1)))
    img = Image.new('RGB', (240, 240))
    px = img.load()
    for i in range(240 * 240):
        v = raw[2 * i] | (raw[2 * i + 1] << 8)
        px[i % 240, i // 240] = (((v >> 11) & 0x1F) * 255 // 31,
                                 ((v >> 5) & 0x3F) * 255 // 63,
                                 (v & 0x1F) * 255 // 31)
    return img


def overlay_vgrad(im, col, opa_top, opa_bot, y_from=0, y_to=None):
    """纵向渐变叠加：y_from 处 opa_top，y_to 处 opa_bot。"""
    if y_to is None:
        y_to = im.size[1] - 1
    ov = Image.new('RGB', im.size, col)
    mask = Image.new('L', im.size, 0)
    d = ImageDraw.Draw(mask)
    for y in range(im.size[1]):
        if y < y_from:
            a = opa_top
        elif y > y_to:
            a = opa_bot
        else:
            r = (y - y_from) / max(1, y_to - y_from)
            a = opa_top + (opa_bot - opa_top) * r
        d.line([(0, y), (im.size[0], y)], fill=int(a))
    return Image.composite(ov, im, mask)


def build(stretch=True, sky_opa_top=0, sky_col=(226, 141, 83), sky_fade=1.0, base=None):
    bg = load_bg()
    canvas = Image.new('RGB', (W, H), (0x2E, 0x7B, 0xC4))
    if stretch:
        # 现状：非等比拉满 320
        canvas.paste(bg.resize((W, H), Image.BICUBIC), (0, 0))
    else:
        # 修复：相等比贴底 + 顶部天空纵向延伸，接缝处与底图首行同色
        y0 = H - 240
        top, seam = (0x4F, 0x8F, 0xD8), bg.getpixel((0, 0))
        d = ImageDraw.Draw(canvas)
        for y in range(y0):
            r = y / max(1, y0 - 1)
            d.line([(0, y), (W, y)],
                   fill=tuple(int(top[k] + (seam[k] - top[k]) * r) for k in range(3)))
        canvas.paste(bg, (0, y0))
    if sky_opa_top > 0:
        canvas = overlay_vgrad(canvas, sky_col, sky_opa_top,
                               int(sky_opa_top * (1 - sky_fade)), 0, H - 1)
    return canvas


def draw_text(canvas, s, font, xy, col, align='left', shadow=True, width=0):
    im = canvas
    d = ImageDraw.Draw(im)
    x, y = xy
    if align != 'left':
        tw = d.textlength(s, font=font)
        x = x - tw if align == 'right' else x + (width - tw) / 2
    if shadow:
        d.text((x + 1, y + 1), s, font=font, fill=C_SHADOW)
    d.text((x, y), s, font=font, fill=col)


def decorate(canvas, lh=H):
    """按固件 LY() 比例换算的版式画字。"""
    LY = lambda v: int(v * lh / 240)
    LX = lambda v: v
    f16 = ImageFont.truetype(F_CN, 16)
    fnum = ImageFont.truetype(F_NUM, 72)

    draw_text(canvas, '西安', f16, (LX(14), LY(10)), C_TEXT)
    draw_text(canvas, '06:39', f16, (W - LX(14), LY(10)), C_TEXT, 'right')

    # 大温度：72px 字体基线视觉高度约 57，圆形度数小圈用上标
    d = ImageDraw.Draw(canvas)
    d.text((LX(11), LY(26)), '5°', font=fnum, fill=C_TEXT,
           stroke_width=0)
    draw_text(canvas, '体感 2°', f16, (LX(14), LY(92)), C_TEXT_DIM)

    cols = [(LX(14), '湿度', '78%'), (W // 2 - LX(30), '风速', '4.4m/s'),
            (W - LX(74), '气压', '--hPa')]
    for x, ti, va in cols:
        draw_text(canvas, ti, f16, (x, LY(116)), C_TEXT_DIM, 'center', width=LX(60))
        draw_text(canvas, va, f16, (x, LY(136)), C_TEXT, 'center', width=LX(60))

    # 分隔线
    for x in (W // 2 - LX(30) - LX(8), W - LX(74) - LX(8)):
        d.line([(x, LY(118)), (x, LY(150))], fill=(255, 255, 255, 160), width=1)

    # 底部三卡：奶白 96/255，深字
    cw, ch = LX(68), LY(52)
    for i, (cx, lb, vl) in enumerate([(LX(12), '午后', '晴 14°'),
                                    (LX(86), '傍晚', '晴 10°'),
                                    (LX(160), '夜间', '多云 6°')]):
        box = Image.new('RGB', (cw, ch), C_CARD_BG)
        canvas.paste(Image.blend(canvas.crop((cx, LY(182), cx + cw, LY(182) + ch)),
                                 box, 96 / 255), (cx, LY(182)))
        dl = ImageDraw.Draw(canvas)
        dl.rounded_rectangle([cx, LY(182), cx + cw - 1, LY(182) + ch - 1],
                             radius=12, outline=(0x16, 0x21, 0x2D), width=1)
        draw_text(canvas, lb, f16, (cx, LY(182) + LY(7)), (0x33, 0x42, 0x4F),
                  'center', False, cw)
        draw_text(canvas, vl, f16, (cx, LY(182) + LY(27)), (0x16, 0x21, 0x2D),
                  'center', False, cw)
    return canvas


if __name__ == '__main__':
    variants = [
        ('v0_now',   dict(stretch=True,  sky_opa_top=88, sky_fade=0.0)),
        ('v1_fix',   dict(stretch=False, sky_opa_top=52, sky_fade=0.85)),
        ('v2_clean', dict(stretch=False, sky_opa_top=0,  sky_fade=0.0)),
    ]
    for name, kw in variants:
        im = decorate(build(**kw))
        im.resize((W * 2, H * 2), Image.LANCZOS).save(f'tools/weather_sim/out/{name}.png')
        print('wrote', name)
