"""把编译好的指令表渲染成 PNG 预览图。

为什么值得单独做一个预览器
--------------------------
在真机上看一本书要经过：烧录固件 → 连服务端 → 说话触发 → 等一分钟生成。
每一轮都这么走，调 prompt 的成本高到没法迭代 —— 改一句插画描述就要重来一遍。

这个模块用 PIL 按**和设备完全相同的坐标换算**把指令表画出来，于是：
- 服务端就能看出这一页是不是"画歪了"，不用碰设备；
- 能拼成一张联络图，一本书长什么样一眼看完；
- 以后接视觉模型做自检，输入就是这张图。

它刻意不解析 SVG：输入是已经编译好的 op 列表，所以预览和真机显示的是
同一份数据。如果预览对而真机不对，问题一定在固件侧，排查范围立刻收窄。

颜色透明度在预览里是忽略的（PIL 的 RGB 不支持逐图元 alpha），文字区那条
半透明黑底会显示成实黑 —— 这是预览的已知偏差，真机上它只有 60% 不透明。

注意：本文件里的 `mkdir` 会让静态审计判定插件用了 `file_write` 能力，
所以 manifest.permissions 必须声明它（否则插件直接被拒绝加载）。
本模块不被运行时 import，只在离线调试时手动调用，因此这条权限不会在
工具执行期间放开任何 SDK 写能力。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

# 预览尺寸按 240x240 的真机屏幕来。240x320 的设备上纵向会拉开，
# 但构图是否成立用正方形看已经够了。
PREVIEW_W = 240
PREVIEW_H = 240

# Windows 常见中文字体，找不到就退回默认字体（中文会显示成方块，
# 但预览主要看画，文字长度对不对靠数字判断）。
_FONT_CANDIDATES = (
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/simhei.ttf",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/System/Library/Fonts/PingFang.ttc",
)


def _rgb(c: int | None, default: tuple[int, int, int] = (0, 0, 0)) -> tuple[int, int, int]:
    if c is None:
        return default
    return ((c >> 16) & 0xFF, (c >> 8) & 0xFF, c & 0xFF)


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for p in _FONT_CANDIDATES:
        try:
            if Path(p).is_file():
                return ImageFont.truetype(p, size)
        except OSError:
            continue
    return ImageFont.load_default()


def render_ops(ops: list[dict[str, Any]], bg: int = 0x101A2B,
               w: int = PREVIEW_W, h: int = PREVIEW_H) -> Image.Image:
    """按设备端的换算规则把一页指令画成图。

    坐标换算必须和播放器模板里的 SX/SY 一模一样（v * 屏宽 / 1000），
    否则预览会和真机对不上，预览就失去意义。
    """
    img = Image.new("RGB", (w, h), _rgb(bg))
    d = ImageDraw.Draw(img)

    def sx(v: int) -> float:
        return v * w / 1000.0

    def sy(v: int) -> float:
        return v * h / 1000.0

    def sw(v: int | None) -> int:
        return max(1, int(round((v or 1) * w / 1000.0)))

    font_cache: dict[int, Any] = {}

    for o in ops:
        op = o.get("op")
        try:
            if op == "circle":
                cx, cy, r = sx(o["x"]), sy(o["y"]), sw(o["r"])
                d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=_rgb(o.get("c")))
            elif op == "rect":
                x, y = sx(o["x"]), sy(o["y"])
                x2, y2 = x + sx(o["w"]), y + sy(o["h"])
                rad = sw(o.get("r")) if o.get("r") else 0
                if rad > 0:
                    d.rounded_rectangle([x, y, x2, y2], radius=rad,
                                        fill=_rgb(o.get("c")))
                else:
                    d.rectangle([x, y, x2, y2], fill=_rgb(o.get("c")))
            elif op == "line":
                d.line([sx(o["x1"]), sy(o["y1"]), sx(o["x2"]), sy(o["y2"])],
                       fill=_rgb(o.get("c")), width=sw(o.get("w")))
            elif op == "poly":
                flat = o.get("p") or []
                pts = [(sx(flat[i]), sy(flat[i + 1])) for i in range(0, len(flat) - 1, 2)]
                if len(pts) < 2:
                    continue
                if o.get("f") == 1 and len(pts) >= 3:
                    d.polygon(pts, fill=_rgb(o.get("c")))
                else:
                    d.line(pts, fill=_rgb(o.get("c")), width=sw(o.get("w")),
                           joint="curve")
            elif op == "text":
                sz = int(o.get("sz") or 16)
                if sz not in font_cache:
                    # 真机是 16px 字体，预览按 240 宽 1:1，直接同尺寸
                    font_cache[sz] = _load_font(sz)
                d.text((sx(o["x"]), sy(o["y"])), str(o.get("s") or ""),
                       fill=_rgb(o.get("c"), (255, 255, 255)),
                       font=font_cache[sz])
        except (KeyError, TypeError, ValueError):
            # 单条指令画不出来不该让整页预览失败：真机上它也会被跳过
            continue

    return img


def render_page(page: dict[str, Any], w: int = PREVIEW_W,
                h: int = PREVIEW_H) -> Image.Image:
    """渲染一整页：上方插画 + 下方文字栏，与播放器的版面一致。

    版面必须和 `_PLAYER_TEMPLATE` 对上：上方 72% 插画、下方 28% 文字栏。
    预览和真机用两套布局的话，预览就骗人了。
    """
    art_h = int(h * 0.72)
    txt_h = h - art_h

    img = Image.new("RGB", (w, h), (12, 14, 18))

    # 插画：按插画区高度换算 y，与固件端的 SY() 一致
    art_img = render_ops(page.get("art") or [], page.get("bg", 0x101A2B),
                         w, art_h)
    img.paste(art_img, (0, 0))

    text = str(page.get("text") or "")
    if not text:
        return img

    d = ImageDraw.Draw(img)
    fs, lh, pad = 16, 20, 10
    per = max(6, (w - pad * 2) // fs)
    lines = [text[i:i + per] for i in range(0, len(text), per)]
    max_lines = max(1, (txt_h - pad) // lh)
    lines = lines[:max_lines]

    block = len(lines) * lh
    top = art_h + max(2, (txt_h - block) // 2)
    font = _load_font(fs)
    for i, ln in enumerate(lines):
        d.text((pad, top + i * lh), ln, fill=(242, 244, 248), font=font)
    return img


def render_book(book: dict[str, Any], path: str | Path,
                cols: int = 3, scale: int = 2) -> Path:
    """把整本书拼成一张联络图存盘。每格上方标页号与文案。"""
    pages = book.get("pages") or []
    if not pages:
        raise ValueError("没有页面可渲染")

    cell_w, cell_h = PREVIEW_W * scale, PREVIEW_H * scale + 26
    rows = (len(pages) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * cell_w, rows * cell_h), (24, 26, 30))
    d = ImageDraw.Draw(sheet)
    label_font = _load_font(14)

    for i, p in enumerate(pages):
        r, c = divmod(i, cols)
        img = render_page(p).resize((cell_w, PREVIEW_H * scale), Image.NEAREST)
        x, y = c * cell_w, r * cell_h
        sheet.paste(img, (x, y + 26))
        d.text((x + 6, y + 5), f"P{i + 1}", fill=(200, 205, 215), font=label_font)
        if p.get("art_error"):
            d.text((x + 40, y + 5), "插画降级", fill=(230, 140, 120),
                   font=label_font)

    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out)
    return out


def art_density(ops: list[dict[str, Any]], w: int = PREVIEW_W,
                h: int = PREVIEW_H) -> float:
    """画面被非背景色占据的比例。

    用来粗略判断"这一页是不是画得太空/糊成一团"：低于 0.03 基本是一张
    纯色纸，高于 0.95 往往是把整个画布盖死了。不判断"像不像"，那需要
    视觉模型，这里只挡明显不对的。
    """
    if not ops:
        return 0.0
    img = render_ops(ops, w=w, h=h)
    bg = img.getpixel((0, 0))
    px = img.load()
    step = 2                      # 隔点采样，240x240 全扫也够快，这里再省一半
    total = hit = 0
    for y in range(0, h, step):
        for x in range(0, w, step):
            total += 1
            if px[x, y] != bg:
                hit += 1
    return hit / total if total else 0.0


if __name__ == "__main__":
    import sys

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

    from src.plugins.picture_book.svg2lua import svg_to_ops

    CASES = {
        "猫": '<svg viewBox="0 0 100 100">'
              '<rect width="100" height="100" fill="#101A2B"/>'
              '<circle cx="72" cy="20" r="7" fill="#F5E6A8"/>'
              '<path d="M40,72 Q50,48 62,72 Z" fill="#8B5E3C"/>'
              '<circle cx="50" cy="50" r="11" fill="#A9744F"/>'
              '<path d="M42,42 L38,30 L46,36 Z" fill="#A9744F"/>'
              '<path d="M58,42 L62,30 L54,36 Z" fill="#A9744F"/>'
              '<circle cx="46" cy="48" r="1.8" fill="#000000"/>'
              '<circle cx="54" cy="48" r="1.8" fill="#000000"/></svg>',
        "夜空": '<svg viewBox="0 0 100 100">'
                '<rect width="100" height="100" fill="#0B1220"/>'
                '<circle cx="70" cy="25" r="10" fill="#F3E9C0"/>'
                '<polygon points="0,78 30,62 60,80 100,66 100,100 0,100" fill="#16202E"/>'
                '<circle cx="20" cy="20" r="1" fill="#FFFFFF"/>'
                '<circle cx="36" cy="34" r="1.2" fill="#FFFFFF"/>'
                '<circle cx="52" cy="14" r="1" fill="#FFFFFF"/></svg>',
    }

    out_dir = Path(__file__).parent / "_preview"
    for name, svg in CASES.items():
        ops, notes = svg_to_ops(svg)
        page = {"art": ops, "text": f"这是一张测试页：{name}。文字要能压在画上。",
                "bg": 0x101A2B}
        p = render_book({"pages": [page]}, out_dir / f"{name}.png", cols=1, scale=2)
        print(f"{name}: {len(ops)} 图元 | 覆盖率 {art_density(ops):.1%} | {p}")
        if notes:
            print("  备注:", "; ".join(notes))
