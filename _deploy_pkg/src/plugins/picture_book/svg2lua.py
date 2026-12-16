"""SVG 子集 → 设备 canvas 指令的编译器。

为什么需要这一层
----------------
设备端 canvas 只有 11 个原语（fill/rect/circle/line/polyline/text/pixel/get/
size/obj）。让 LLM 直接输出像素坐标是行不通的：它对"90 像素"没有空间概念，
画出来是一堆歪掉的圆。而 SVG 是它训练数据里海量的格式，写 path 的质量高一个
量级 —— 它懂"耳朵在头的左上"，不懂"耳朵在第 37 行"。

所以链路是：LLM 写 SVG → 本模块编译成指令表 → 设备逐条执行 canvas 调用。

编译不是翻译，有三件事必须做对
------------------------------
1. **归一化**：SVG 的 viewBox 可能是 0~100 也可能是 0~512，屏幕是 240x240 或
   240x320（运行时可变）。统一折算到 0~1000 的正方形网格并保持宽高比，
   设备端再按实际宽高换算。这样服务端不需要知道屏幕尺寸。
2. **曲线离散**：LVGL 9.2 没有矢量引擎（lv_vector 是 9.3+），三次/二次贝塞尔
   必须采样成折线，交给 canvas.polyline 画。
3. **不猜**：不认识的标签和命令直接丢弃并记录原因，不做"尽力猜一个相近的"。
   猜错会画出一团乱线，比少画一个元素糟得多。

填充怎么办
----------
设备没有多边形填充原语。圆形和矩形走原生 `cv:circle` / `cv:rect`（它们本来
就能填），任意 path 的 fill 则编译成 `fillpoly`，由设备端播放器用扫描线逐行
画横线实现。之所以放在 Lua 层而不是改固件：扫描线是纯算法，改 Lua 一次就够，
不用重新烧录；而且填充只在翻页时发生一次，几百次 line 调用的开销可以接受。
"""

from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
from typing import Any

# 归一化网格：所有坐标折算到这个正方形容器的 0~1000 整数
GRID = 1000

# 每段贝塞尔曲线的采样点数。8 在 240px 屏上已经看不出棱角，
# 再高只是多占指令体积。
SEG_SAMPLES = 8

# 单页安全上限。超了说明这一页画得太细，设备上会明显卡顿；
# 宁可丢掉后面的元素，也不要让翻页顿一秒。
MAX_ELEMENTS = 420
MAX_POINTS = 3600

# 设备端 text 只有两档字体（puhui 16px / puhui22 22px），
# 按归一化字号折算后二选一，不要指望能画出中间字号。
FONT_SMALL, FONT_LARGE = 16, 22

_TOKEN_RE = re.compile(
    r"[MmLlHhVvCcSsQqTtZzAa]|-?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?"
)


class SvgError(ValueError):
    """SVG 无法编译（不是绘图内容、结构损坏等）。调用方应降级到文字-only 页。"""


# ────────────────────────── 颜色 ──────────────────────────


def parse_color(value: str | None) -> int | None:
    """把 SVG 颜色解析成 0xRRGGBB。返回 None 表示"无"（none/transparent）。

    只认 hex（#RGB / #RRGGBB）和十几个常见色名。不引入完整 CSS 颜色表：
    LLM 画简笔画几乎只用 hex 和 black/white，多解析一种就多一处可能解析错。
    """
    if not value:
        return None
    v = value.strip().lower()
    if v in ("none", "transparent", ""):
        return None

    if v.startswith("#"):
        h = v[1:]
        if len(h) == 3:
            # #abc → #aabbcc：逐位复制而不是补 0，否则 #f00 会变成 #f00000（近黑）
            h = "".join(c * 2 for c in h)
        if len(h) == 6:
            try:
                return int(h, 16)
            except ValueError:
                return None
        return None

    named = {
        "black": 0x000000, "white": 0xFFFFFF, "red": 0xFF0000, "green": 0x008000,
        "blue": 0x0000FF, "yellow": 0xFFFF00, "orange": 0xFFA500, "purple": 0x800080,
        "pink": 0xFFC0CB, "brown": 0xA52A2A, "gray": 0x808080, "grey": 0x808080,
        "silver": 0xC0C0C0, "gold": 0xFFD700, "navy": 0x000080, "teal": 0x008080,
        "skyblue": 0x87CEEB, "darkblue": 0x00008B, "lightblue": 0xADD8E6,
        "darkgreen": 0x006400, "lightgreen": 0x90EE90, "darkred": 0x8B0000,
        "darkgray": 0xA9A9A9, "lightgray": 0xD3D3D3, "beige": 0xF5F5DC,
        "cream": 0xFFFDD0, "ivory": 0xFFFFF0, "coral": 0xFF7F50,
        "salmon": 0xFA8072, "khaki": 0xF0E68C, "tan": 0xD2B48C,
    }
    if v in named:
        return named[v]
    if v.startswith("rgb("):
        try:
            nums = [int(float(x)) for x in v[4:-1].split(",")]
            if len(nums) >= 3:
                return (max(0, min(255, nums[0])) << 16) | \
                       (max(0, min(255, nums[1])) << 8) | \
                       max(0, min(255, nums[2]))
        except (ValueError, TypeError):
            return None
    return None


def _opacity(props: dict[str, str], default: int = 255) -> int:
    """读 opacity / fill-opacity / stroke-opacity，折算成 0~255。"""
    v = props.get("opacity") or props.get("stroke-opacity") or props.get("fill-opacity")
    if not v:
        return default
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    if f <= 1.0:
        return max(0, min(255, int(round(f * 255))))
    return max(0, min(255, int(round(f))))


def _num(props: dict[str, str], key: str, default: float = 0.0) -> float:
    """读一个数值属性。容忍 "12px" / "50%" 这类写法。"""
    raw = props.get(key)
    if raw is None:
        return default
    s = str(raw).strip()
    if s.endswith("px"):
        s = s[:-2]
    if s.endswith("%"):
        try:
            return float(s[:-1]) / 100.0
        except ValueError:
            return default
    try:
        return float(s)
    except ValueError:
        return default


# ────────────────────────── 坐标变换 ──────────────────────────


class Viewport:
    """viewBox → 0~1000 正方形网格的等比映射。

    保持宽高比并居中，避免圆形被拉成椭圆。设备端拿到的是与屏幕尺寸无关的
    归一化坐标，自己按 W/1000、H/1000 换算 —— 240x240 是 1:1，240x320 会纵向
    拉开（和 weather_app.c 的 LX/LY 是同一套思路，满屏插画拉伸比留黑边好看）。
    """

    def __init__(self, viewbox: str | None, width: float, height: float):
        self.x0, self.y0, self.vw, self.vh = 0.0, 0.0, 0.0, 0.0
        ok = False
        if viewbox:
            parts = re.split(r"[,\s]+", viewbox.strip())
            if len(parts) == 4:
                try:
                    self.x0, self.y0, self.vw, self.vh = (float(p) for p in parts)
                    ok = self.vw > 0 and self.vh > 0
                except ValueError:
                    ok = False
        if not ok:
            # 没有 viewBox 就按 width/height 当用户单位
            self.x0, self.y0 = 0.0, 0.0
            self.vw = width if width > 0 else 100.0
            self.vh = height if height > 0 else 100.0

        span = max(self.vw, self.vh)
        self.scale = GRID / span
        # 短边居中
        self.off_x = (GRID - self.vw * self.scale) / 2.0
        self.off_y = (GRID - self.vh * self.scale) / 2.0

    def pt(self, x: float, y: float) -> tuple[int, int]:
        nx = (x - self.x0) * self.scale + self.off_x
        ny = (y - self.y0) * self.scale + self.off_y
        return (int(round(nx)), int(round(ny)))

    def w(self, v: float) -> int:
        """长度（线宽、半径）的折算：只按比例，不加偏移。"""
        return max(1, int(round(abs(v) * self.scale)))

    def lerp(self, glyph: float) -> int:
        """SVG 字号折算成设备线宽/字号参考值。"""
        return max(1, int(round(abs(glyph) * self.scale)))


# ────────────────────────── path 解析 ──────────────────────────


def _bezier3(p0, p1, p2, p3, n: int) -> list[tuple[float, float]]:
    """三次贝塞尔采样（不含 p0，含 p3），返回 n 个点。"""
    out = []
    for i in range(1, n + 1):
        t = i / n
        u = 1.0 - t
        a, b, c, d = u * u * u, 3 * u * u * t, 3 * u * t * t, t * t * t
        out.append((
            a * p0[0] + b * p1[0] + c * p2[0] + d * p3[0],
            a * p0[1] + b * p1[1] + c * p2[1] + d * p3[1],
        ))
    return out


def _bezier2(p0, p1, p2, n: int) -> list[tuple[float, float]]:
    """二次贝塞尔采样（不含 p0，含 p2）。"""
    out = []
    for i in range(1, n + 1):
        t = i / n
        u = 1.0 - t
        a, b, c = u * u, 2 * u * t, t * t
        out.append((
            a * p0[0] + b * p1[0] + c * p2[0],
            a * p0[1] + b * p1[1] + c * p2[1],
        ))
    return out


def parse_path(d: str) -> list[list[tuple[float, float]]]:
    """解析 SVG path 的 d 属性，返回若干条折线（每个子路径一条）。

    支持 M/L/H/V/C/S/Q/T/Z 的绝对与相对形式。**不支持 A（椭圆弧）**：
    它的参数化（rx ry rotation large-arc sweep）实现容易出错，而 LLM 几乎
    不会用 —— 它画圆会用 <circle>，画弧会用 C。遇到 A 直接跳过整个命令并
    保守地把当前点移到终点，避免后续命令错位。
    """
    toks = _TOKEN_RE.findall(d or "")
    if not toks:
        return []

    subs: list[list[tuple[float, float]]] = []
    cur: list[tuple[float, float]] = []
    cx = cy = 0.0          # 当前点
    sx = sy = 0.0          # 子路径起点（Z 用）
    lcx = lcy = 0.0        # 上一个控制点（S/T 的反射用）
    last_cmd = ""
    i = 0
    n = len(toks)

    def flush():
        nonlocal cur
        if len(cur) >= 2:
            subs.append(cur)
        cur = []

    while i < n:
        tok = toks[i]
        if not tok.isalpha():
            # 数字出现在命令之后却没有新命令：SVG 规范里是重复上一个命令
            # （M 之后重复当作 L）。这里为了简单直接跳过，不影响常见用法。
            i += 1
            continue
        cmd = tok
        i += 1
        rel = cmd.islower()
        up = cmd.upper()

        def take(k: int) -> list[float] | None:
            nonlocal i
            if i + k > n:
                return None
            vals = []
            for j in range(k):
                t = toks[i + j]
                if t.isalpha():
                    return None
                try:
                    vals.append(float(t))
                except ValueError:
                    return None
            i += k
            return vals

        if up == "M":
            v = take(2)
            if v is None:
                break
            x, y = (cx + v[0], cy + v[1]) if rel else (v[0], v[1])
            flush()
            cx, cy = x, y
            sx, sy = x, y
            cur = [(x, y)]
            last_cmd = "M"
        elif up == "L":
            v = take(2)
            if v is None:
                break
            x, y = (cx + v[0], cy + v[1]) if rel else (v[0], v[1])
            if not cur:
                cur = [(cx, cy)]
            cur.append((x, y))
            cx, cy = x, y
            last_cmd = "L"
        elif up == "H":
            v = take(1)
            if v is None:
                break
            x = cx + v[0] if rel else v[0]
            if not cur:
                cur = [(cx, cy)]
            cur.append((x, cy))
            cx = x
            last_cmd = "H"
        elif up == "V":
            v = take(1)
            if v is None:
                break
            y = cy + v[0] if rel else v[0]
            if not cur:
                cur = [(cx, cy)]
            cur.append((cx, y))
            cy = y
            last_cmd = "V"
        elif up == "C":
            v = take(6)
            if v is None:
                break
            if rel:
                p1 = (cx + v[0], cy + v[1])
                p2 = (cx + v[2], cy + v[3])
                p3 = (cx + v[4], cy + v[5])
            else:
                p1, p2, p3 = (v[0], v[1]), (v[2], v[3]), (v[4], v[5])
            if not cur:
                cur = [(cx, cy)]
            cur.extend(_bezier3((cx, cy), p1, p2, p3, SEG_SAMPLES))
            lcx, lcy = p2
            cx, cy = p3
            last_cmd = "C"
        elif up == "S":
            v = take(4)
            if v is None:
                break
            # 反射上一个控制点；上一个不是 C/S 时反射点就是当前点
            if last_cmd in ("C", "S"):
                p1 = (2 * cx - lcx, 2 * cy - lcy)
            else:
                p1 = (cx, cy)
            if rel:
                p2 = (cx + v[0], cy + v[1])
                p3 = (cx + v[2], cy + v[3])
            else:
                p2, p3 = (v[0], v[1]), (v[2], v[3])
            if not cur:
                cur = [(cx, cy)]
            cur.extend(_bezier3((cx, cy), p1, p2, p3, SEG_SAMPLES))
            lcx, lcy = p2
            cx, cy = p3
            last_cmd = "S"
        elif up == "Q":
            v = take(4)
            if v is None:
                break
            if rel:
                p1 = (cx + v[0], cy + v[1])
                p2 = (cx + v[2], cy + v[3])
            else:
                p1, p2 = (v[0], v[1]), (v[2], v[3])
            if not cur:
                cur = [(cx, cy)]
            cur.extend(_bezier2((cx, cy), p1, p2, SEG_SAMPLES))
            lcx, lcy = p1
            cx, cy = p2
            last_cmd = "Q"
        elif up == "T":
            v = take(2)
            if v is None:
                break
            if last_cmd in ("Q", "T"):
                p1 = (2 * cx - lcx, 2 * cy - lcy)
            else:
                p1 = (cx, cy)
            p2 = (cx + v[0], cy + v[1]) if rel else (v[0], v[1])
            if not cur:
                cur = [(cx, cy)]
            cur.extend(_bezier2((cx, cy), p1, p2, SEG_SAMPLES))
            lcx, lcy = p1
            cx, cy = p2
            last_cmd = "T"
        elif up == "Z":
            if cur:
                cur.append((sx, sy))
                flush()
            cx, cy = sx, sy
            last_cmd = "Z"
        elif up == "A":
            # 不支持：保守地跳到终点，避免后续命令从错误的位置开始
            v = take(7)
            if v is None:
                break
            cx, cy = (cx + v[5], cy + v[6]) if rel else (v[5], v[6])
            last_cmd = "A"
        else:
            last_cmd = "A"

    flush()
    return subs


# ────────────────────────── 元素编译 ──────────────────────────


class Compiler:
    def __init__(self, viewport: Viewport):
        self.vp = viewport
        self.out: list[dict[str, Any]] = []
        self.points = 0
        self.dropped: list[str] = []

    def _room(self, pts: int = 0) -> bool:
        """还有余量吗。两个上限互相独立：图元条数、总点数，超任何一个就丢。"""
        return (len(self.out) < MAX_ELEMENTS
                and self.points + pts <= MAX_POINTS)

    def emit(self, item: dict[str, Any], pts: int = 0) -> None:
        if not self._room(pts):
            if len(self.dropped) < 40:
                self.dropped.append(f"超出上限，丢弃 {item.get('op')}")
            return
        # 归一化后是 0~1000 的定点数；用 int 让 Lua 侧表更小更稳
        self.out.append(item)
        self.points += pts

    def poly(self, pts, color: int, width: int, opa: int, fill: bool) -> None:
        if len(pts) < 2:
            return
        gp = [self.vp.pt(x, y) for x, y in pts]
        item = {"op": "poly", "c": color, "w": width}
        if opa != 255:
            item["a"] = opa
        if fill:
            item["f"] = 1
        item["p"] = [v for pair in gp for v in pair]
        self.emit(item, len(gp))

    def circle(self, cx, cy, rx, ry, color, opa, filled, width) -> None:
        x, y = self.vp.pt(cx, cy)
        r = self.vp.w((rx + ry) / 2.0)
        if r < 1:
            return
        item = {"op": "circle", "x": x, "y": y, "r": r, "c": color}
        if opa != 255:
            item["a"] = opa
        if not filled:
            # 设备没有"画圆环"的原语；用圆 + 背景色再画一个小圆来掏空不现实
            # （背景可能是插画）。退化成 12 边形描边，视觉上接近圆环。
            pts = [(cx + rx * math.cos(i * math.pi / 6),
                    cy + ry * math.sin(i * math.pi / 6)) for i in range(12)]
            pts.append(pts[0])
            self.poly(pts, color, width, opa, False)
            return
        self.emit(item)

    def rect(self, x, y, w, h, rx, color, opa, filled, width) -> None:
        if w <= 0 or h <= 0:
            return
        p1 = self.vp.pt(x, y)
        p2 = self.vp.pt(x + w, y + h)
        rw = p2[0] - p1[0]
        rh = p2[1] - p1[1]
        if not filled:
            self.poly([(x, y), (x + w, y), (x + w, y + h), (x, y + h), (x, y)],
                      color, width, opa, False)
            return
        item = {"op": "rect", "x": p1[0], "y": p1[1], "w": rw, "h": rh, "c": color}
        if rx > 0:
            item["r"] = self.vp.w(rx)
        if opa != 255:
            item["a"] = opa
        self.emit(item)

    def line(self, x1, y1, x2, y2, color, width, opa) -> None:
        a = self.vp.pt(x1, y1)
        b = self.vp.pt(x2, y2)
        item = {"op": "line", "x1": a[0], "y1": a[1], "x2": b[0], "y2": b[1],
                "c": color, "w": width}
        if opa != 255:
            item["a"] = opa
        self.emit(item)

    def text(self, x, y, s, color, size, opa) -> None:
        if not s or not s.strip():
            return
        p = self.vp.pt(x, y)
        # 设备只有 16/22 两档字体，按折算后的字号就近选
        fs = FONT_LARGE if size >= 19 else FONT_SMALL
        item = {"op": "text", "x": p[0], "y": p[1], "s": s, "c": color, "sz": fs}
        if opa != 255:
            item["a"] = opa
        self.emit(item)


def _style_of(el: ET.Element, inherited: dict[str, str]) -> dict[str, str]:
    """合并继承样式与自身属性。SVG 的 presentation attribute 和 style="" 两种写法都认。"""
    props = dict(inherited)
    for k, v in el.attrib.items():
        if k in ("style", "class", "id", "d", "points", "transform"):
            continue
        props[k] = v
    style = el.get("style")
    if style:
        for part in style.split(";"):
            if ":" in part:
                k, v = part.split(":", 1)
                props[k.strip()] = v.strip()
    return props


def _extract_svg_markup(text: str) -> str:
    """从模型回复里挖出 SVG 本体。

    LLM 基本不听话，常见三种包裹：
      1. ```svg  ...  ```            （markdown 围栏，最常见）
      2. "好的，这是插画：" + <svg>   （前面带一句人话）
      3. <svg>... </svg> + "希望你喜欢"（后面带一句人话）

    原先的实现是**先**判断开头是不是 `<`，**再**去围栏 —— 顺序反了。
    带围栏的回复在第一道校验就被判成"不是 SVG（开头不是 <）"，而这条
    降级路径是静默的，于是现场出现"6 页只有 2 页有插画"。改为先挖片段。
    """
    t = (text or "").strip()
    if not t:
        return ""

    # 1) markdown 围栏：取第一个围栏里的内容（围栏前那句话丢掉）
    if "```" in t:
        first = t.find("```")
        nl = t.find("\n", first)
        if nl != -1:
            close = t.find("```", nl)
            inner = t[nl + 1:close if close != -1 else len(t)].strip()
            if inner:
                t = inner
        else:
            # ```svg<svg ...>  写在同一行
            t = t[first + 3:].strip()

    # 2) 有 <svg> 就截到 </svg>，把前后的人话切掉
    low = t.lower()
    s = low.find("<svg")
    if s != -1:
        e = low.rfind("</svg>")
        t = t[s:e + 6] if e != -1 else t[s:]
    return t.strip()


def svg_to_ops(svg_text: str) -> tuple[list[dict[str, Any]], list[str]]:
    """把一段 SVG 编译成设备指令表。

    返回 (instructions, notes)。notes 是给调用方（和日志）看的降级说明，
    比如"丢弃了 3 个 <image>"、"没有可画的元素"。编译失败抛 SvgError。
    """
    text = _extract_svg_markup(svg_text)
    if not text:
        raise SvgError("SVG 为空")
    if not text.lower().startswith("<"):
        # 带原文开头，方便一眼看出模型到底回了什么
        raise SvgError(f"不是 SVG（开头是 {text[:24]!r}）")

    try:
        root = ET.fromstring(text)
    except ET.ParseError as e:
        raise SvgError(f"XML 解析失败: {e}") from e

    # 去命名空间（ElementTree 会给标签加 {http://...} 前缀）
    for el in root.iter():
        if isinstance(el.tag, str) and "}" in el.tag:
            el.tag = el.tag.split("}", 1)[1]

    # 有些模型会包一层 <g>，或直接给一个孤立的 <path>，这些都放过；
    # 但只要根不是绘图内容（比如整个回复是 HTML），就当失败
    if root.tag != "svg" and root.tag not in (
            "g", "path", "circle", "rect", "line", "polygon", "polyline"):
        raise SvgError(f"根元素是 <{root.tag}>，不是绘图内容")

    vp = Viewport(
        root.get("viewBox"),
        _num(dict(root.attrib), "width", 100.0),
        _num(dict(root.attrib), "height", 100.0),
    )
    comp = Compiler(vp)
    notes: list[str] = []

    def walk(el: ET.Element, inherited: dict[str, str], depth: int = 0) -> None:
        if depth > 12:
            notes.append("嵌套过深，截断")
            return

        tag = el.tag if isinstance(el.tag, str) else ""
        if tag in ("defs", "metadata", "title", "desc", "style", "namedview"):
            return

        props = _style_of(el, inherited)

        if tag in ("svg", "g", "a"):
            for child in el:
                walk(child, props, depth + 1)
            return

        if tag in ("image", "use", "text", "tspan", "foreignObject"):
            # 图片和文字暂不支持：<image> 要位图解码（没有），<text> 要排版引擎。
            # 文字由绘本播放器在页面底部统一排，不用 SVG 里的。
            if len(notes) < 20:
                notes.append(f"跳过 <{tag}>")
            return

        fill_c = parse_color(props.get("fill"))
        stroke_c = parse_color(props.get("stroke"))
        # SVG 默认 fill 是黑色、stroke 是 none
        if "fill" not in props:
            fill_c = 0x000000
        opa = _opacity(props)
        sw_raw = _num(props, "stroke-width", 1.0)
        width = max(1, vp.w(sw_raw))

        def want_fill() -> bool:
            return fill_c is not None

        def want_stroke() -> bool:
            return stroke_c is not None and width > 0

        if tag == "path":
            subs = parse_path(el.get("d", ""))
            if not subs:
                return
            for sub in subs:
                if want_fill():
                    comp.poly(sub, fill_c, 1, opa, True)
                if want_stroke():
                    comp.poly(sub, stroke_c, width, opa, False)
            return

        if tag == "circle":
            cx, cy, r = _num(props, "cx"), _num(props, "cy"), _num(props, "r")
            if r <= 0:
                return
            if want_fill():
                comp.circle(cx, cy, r, r, fill_c, opa, True, width)
            if want_stroke():
                comp.circle(cx, cy, r, r, stroke_c, opa, False, width)
            return

        if tag == "ellipse":
            cx, cy = _num(props, "cx"), _num(props, "cy")
            rx, ry = _num(props, "rx"), _num(props, "ry")
            if rx <= 0 or ry <= 0:
                return
            if want_fill():
                # 没有原生椭圆：采样成 24 边形填充
                pts = [(cx + rx * math.cos(i * math.pi / 12),
                        cy + ry * math.sin(i * math.pi / 12)) for i in range(24)]
                comp.poly(pts, fill_c, 1, opa, True)
            if want_stroke():
                pts = [(cx + rx * math.cos(i * math.pi / 12),
                        cy + ry * math.sin(i * math.pi / 12)) for i in range(24)]
                pts.append(pts[0])
                comp.poly(pts, stroke_c, width, opa, False)
            return

        if tag == "rect":
            x, y = _num(props, "x"), _num(props, "y")
            w, h = _num(props, "width"), _num(props, "height")
            rx = _num(props, "rx", 0.0) or _num(props, "ry", 0.0)
            if w <= 0 or h <= 0:
                return
            if want_fill():
                comp.rect(x, y, w, h, rx, fill_c, opa, True, width)
            if want_stroke():
                comp.rect(x, y, w, h, rx, stroke_c, opa, False, width)
            return

        if tag == "line":
            c = stroke_c if stroke_c is not None else fill_c
            if c is None:
                return
            comp.line(_num(props, "x1"), _num(props, "y1"),
                      _num(props, "x2"), _num(props, "y2"), c, width, opa)
            return

        if tag in ("polygon", "polyline"):
            # 必须从 el 读，不能从 props 读：_style_of 把 points/d 这类几何属性
            # 排除在外（它们不是样式，混进 props 会污染继承链），早先从 props
            # 取 points 永远得到空串，polygon 一个都画不出来且不报错。
            raw = el.get("points") or ""
            try:
                nums = [float(v) for v in
                        re.findall(r"-?(?:\d+\.?\d*|\.\d+)", raw)]
            except ValueError:
                nums = []
            pts = [(nums[i], nums[i + 1]) for i in range(0, len(nums) - 1, 2)]
            if len(pts) < 2:
                return
            if tag == "polygon":
                pts.append(pts[0])
            if want_fill() and tag == "polygon":
                comp.poly(pts, fill_c, 1, opa, True)
            if want_stroke():
                comp.poly(pts, stroke_c, width, opa, False)
            elif want_fill() and tag == "polyline":
                comp.poly(pts, fill_c, width, opa, False)
            return

        if len(notes) < 20:
            notes.append(f"不支持的标签 <{tag}>")

    for child in root:
        walk(child, {})

    if not comp.out:
        raise SvgError("SVG 里没有可画的元素（可能全是 image/text/defs）")

    notes.extend(comp.dropped)
    return comp.out, notes


# ────────────────────────── Lua 序列化 ──────────────────────────


def _lua_val(v: Any, key: str = "") -> str:
    """数字 → Lua 字面量。

    颜色字段（key == "c"）用 0x 输出，方便读代码时一眼认出颜色。
    **不能按数值大小判断**：坐标 500 比 255 大，早先按 >255 决定格式，
    结果 x=500 被写成 0x0001F4，设备当成 500 还能跑，但 0x000190 这种
    形式出现在坐标位置上会让人误以为是颜色，排查时极难看清。
    """
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return f"0x{v:06X}" if key == "c" else str(v)
    if isinstance(v, float):
        return f"{v:.1f}"
    if isinstance(v, str):
        return _lua_str(v)
    if isinstance(v, (list, tuple)):
        return "{" + ",".join(_lua_val(x) for x in v) + "}"
    return "nil"


def _lua_str(s: str) -> str:
    """Lua 字符串字面量。用长括号包住含引号/换行的内容，避免转义出错。"""
    if ("\n" in s or '"' in s) and "]]" not in s:
        return "[==[" + s + "]==]"
    out = s.replace("\\", "\\\\").replace('"', '\\"')
    out = out.replace("\n", "\\n").replace("\r", "")
    return '"' + out + '"'


def to_lua_table(items: list[dict[str, Any]], indent: str = "  ") -> str:
    """指令表 → Lua 字面量。每条一行的紧凑格式。"""
    lines = []
    for it in items:
        parts = [f"op={_lua_str(it['op'])}"]
        for k, v in it.items():
            if k == "op":
                continue
            parts.append(f"{k}={_lua_val(v, k)}")
        lines.append(indent + "{" + ", ".join(parts) + "},")
    return "\n".join(lines)


def svg_to_lua_literal(svg_text: str) -> tuple[str, list[str]]:
    """一步到位：SVG → Lua 指令表字面量。"""
    items, notes = svg_to_ops(svg_text)
    return to_lua_table(items), notes


# ────────────────────────── 自测 ──────────────────────────


if __name__ == "__main__":
    import sys

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    CASES = [
        ("最简单的猫", """<svg viewBox="0 0 100 100">
          <circle cx="50" cy="40" r="20" fill="#333"/>
          <circle cx="43" cy="35" r="3" fill="#fff"/>
          <circle cx="57" cy="35" r="3" fill="#fff"/>
          <path d="M30,30 L26,12 L40,20" fill="#333"/>
          <path d="M70,30 L74,12 L60,20" fill="#333"/>
          <path d="M40,50 Q50,58 60,50" stroke="#fff" fill="none" stroke-width="2"/>
        </svg>"""),
        ("三次贝塞尔", """<svg viewBox="0 0 200 200" width="200" height="200">
          <path d="M20,100 C40,20 160,20 180,100 S40,180 20,100 Z"
                fill="#4A90D9" stroke="#1B4F72" stroke-width="3"/>
        </svg>"""),
        ("相对命令 + 多边形", """<svg viewBox="0 0 120 120">
          <polygon points="60,10 110,100 10,100" fill="#E8A33D"/>
          <path d="m20,20 l30,0 l0,30 z" fill="#3D8B5E"/>
        </svg>"""),
        ("矩形椭圆与透明", """<svg viewBox="0 0 160 90">
          <rect x="10" y="10" width="60" height="40" rx="8" fill="#FFD166" opacity="0.8"/>
          <ellipse cx="120" cy="40" rx="30" ry="18" fill="#118AB2" stroke="#073B4C"/>
        </svg>"""),
        ("只有文字（应当报错）", """<svg viewBox="0 0 100 100"><text x="10" y="50">你好</text></svg>"""),
        ("坏 XML", """<svg viewBox="0 0 100 100"><circle cx="5"></svg>"""),
        ("弧形 A（跳过不崩）", """<svg viewBox="0 0 100 100">
          <path d="M10,50 A40,40 0 0 1 90,50" stroke="#000" fill="none"/>
        </svg>"""),
    ]

    ok_count = 0
    for name, src in CASES:
        print(f"\n=== {name} ===")
        try:
            items, notes = svg_to_ops(src)
            print(f"  图元 {len(items)} 条" + (f" | 备注: {'; '.join(notes)}" if notes else ""))
            for it in items[:4]:
                desc = ", ".join(f"{k}={v}" for k, v in it.items()
                                 if k in ("op", "x", "y", "r", "c", "w", "f", "sz", "s"))
                print(f"    {desc}")
            if len(items) > 4:
                print(f"    ... 还有 {len(items) - 4} 条")
            # 校验坐标都在 0~1000
            bad = []
            for it in items:
                for k, v in it.items():
                    if (k in ("x", "y", "x1", "y1", "x2", "y2", "r", "w", "h")
                            and isinstance(v, int) and not -50 <= v <= 1050):
                        bad.append(f"{k}={v}")
            if bad:
                print(f"  [警告] 坐标越界: {bad[:5]}")
            ok_count += 1
        except SvgError as e:
            print(f"  按预期拒绝: {e}")

    print(f"\n通过 {ok_count}/{len(CASES)}（后两个应被拒绝或优雅跳过）")

    # 一条完整的 Lua 输出样例
    lua, _ = svg_to_lua_literal(CASES[0][1])
    print("\n=== Lua 指令表样例 ===")
    print(lua)
