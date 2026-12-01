# -*- coding: utf-8 -*-
"""天光模型（服务端复刻版）。

**这是固件 `main/weather_app.c` 里 `sky_calc()` 的 1:1 副本**，用来做两件事：
  1. 对外提供"模拟天气"接口（`/sdk/weather/sim`），不刷固件就能看任意时刻的效果；
  2. 给 `tools/weather_sim/index.html` 的 JS 版做数值对照（两边必须一模一样）。

改这里就必须同步改 weather_app.c 的 `s_sky_keys[]` / `SKY_X*` / `day_len` 公式，
否则预览台和实机就会对不上，预览也就白做了。

坐标是 240x240 版式下的绝对值，方向按地理来（上北下南、左西右东）：
  SKY_XE     东：日出 / 月升的横坐标（屏幕右侧）
  SKY_XW     西：日落 / 月落的横坐标（屏幕左侧）
  SKY_Y_HOR  天体最低处（地平线）
  SKY_Y_TOP  天顶最高处

太阳 x 随时间是**从 SKY_XE 递减到 SKY_XW**——东升西落。
"""
from __future__ import annotations

import math
from datetime import date, datetime

SKY_XE = 222.0
SKY_XW = 14.0
SKY_Y_HOR = 96.0
SKY_Y_TOP = 34.0

# (小时, 颜色, 浓度)　浓度 0 = 完全不遮，白天让底图原样露出
SKY_KEYS: tuple[tuple[float, int, int], ...] = (
    (0.0, 0x0A1730, 196),
    (4.0, 0x0E1E3E, 184),
    (5.2, 0x2C2B58, 158),
    (5.9, 0x8E4C63, 96),
    (6.6, 0xE08A50, 64),
    (7.6, 0xFFC98C, 20),
    (9.0, 0xDFF0FF, 0),
    (15.0, 0xFFF2D8, 0),
    (16.6, 0xFFCE8C, 22),
    (17.4, 0xF09050, 60),
    (18.3, 0x9A4E6E, 104),
    (19.6, 0x2A3560, 168),
    (21.5, 0x101E3E, 188),
    (24.0, 0x0A1730, 196),
)

# 天气状态 → 叠加效果（对应固件 style_of()）
STYLE = {
    "sun":        (0x000000, 0, 0, 0, 0, True, False, False),
    "sun_cloud":  (0xBFD6E2, 16, 0, 0, 0, True, False, False),
    "cloud":      (0x93AABD, 40, 0, 0, 0, False, False, False),
    "overcast":   (0x7E93A6, 96, 0, 0, 0, False, False, False),
    "fog":        (0xB6C0C5, 168, 0, 0, 0, False, False, True),
    "snow":       (0xAEBCC8, 150, 0, 1, 0, False, False, False),
    "rain":       (0x4A5D70, 170, 1, 0, 0, False, False, False),
    "storm":      (0x33404C, 200, 1, 0, 0, False, False, False),
    "moon":       (0x000000, 0, 0, 0, 26, False, True, False),
    "moon_cloud": (0x000000, 0, 0, 0, 12, False, True, False),
}

ICONS = tuple(STYLE.keys())

# 每种天气的典型风速（m/s）。实机来自高德实况，模拟接口只能给代表值——
# 风档 0..3 决定雨丝倾角、雪速、风纹和落叶的数量，所以这个值不能瞎填。
WIND_SPEED = {
    "sun": 2.0, "sun_cloud": 2.6, "cloud": 4.0, "overcast": 4.5,
    "fog": 1.2, "snow": 3.2, "rain": 6.5, "storm": 13.0,
    "moon": 1.8, "moon_cloud": 2.2,
}


def wind_grade(speed: float, icon: str) -> int:
    """与固件 wind_grade() 一致：真实风速 → 风档 0..3。"""
    v = speed + (6.0 if icon == "storm" else 0.0)
    if v >= 10.0:
        return 3
    if v >= 6.0:
        return 2
    if v >= 2.5:
        return 1
    return 0


def mix(a: int, b: int, t: float) -> int:
    """固件 col_lerp 的等价实现（含 +0.5 四舍五入）。"""
    if t < 0.0:
        t = 0.0
    if t > 1.0:
        t = 1.0
    out = 0
    for shift in (16, 8, 0):
        ca = (a >> shift) & 0xFF
        cb = (b >> shift) & 0xFF
        c = ca + int((cb - ca) * t + 0.5)
        out |= (c & 0xFF) << shift
    return out


def day_length(doy: int) -> float:
    """昼长：doy=80（春分附近）12h，冬至最短、夏至最长，夹在 8..16h。"""
    d = 12.0 + 2.3 * math.sin(6.2831853 * (doy - 80) / 365.0)
    return min(16.0, max(8.0, d))


def sky_at(hour: float, doy: int = 333, icon: str = "sun") -> dict:
    """算某一时刻的天光/天体状态。hour 可以是小数（18.5 = 18:30）。"""
    hour = hour % 24.0
    dl = day_length(doy)
    sunrise = 12.0 - dl / 2.0
    sunset = 12.0 + dl / 2.0

    sun = {"up": False, "x": 0, "y": 0, "ele": 0.0, "color": 0, "halo": 0}
    if sunrise <= hour <= sunset:
        p = (hour - sunrise) / (sunset - sunrise)
        ele = math.sin(math.pi * p)
        sun = {
            "up": True,
            "x": int(SKY_XE + p * (SKY_XW - SKY_XE)),      # 东（右）→ 西（左）
            "y": int(SKY_Y_HOR - ele * (SKY_Y_HOR - SKY_Y_TOP)),
            "ele": round(ele, 4),
            "color": mix(0xFF9A4A, 0xFFF8D8, ele * ele),
            "halo": mix(0xFF8A3A, 0xFFECAE, ele),
            "p": round(p, 4),
        }

    night = 24.0 - dl
    if hour > sunset:
        mp = (hour - sunset) / night
    elif hour < sunrise:
        mp = (hour + 24.0 - sunset) / night
    else:
        mp = -1.0
    moon = {"up": False, "x": 0, "y": 0, "ele": 0.0, "p": 0.0}
    if 0.0 <= mp <= 1.0:
        ele = math.sin(math.pi * mp)
        moon = {
            "up": True,
            "x": int(SKY_XE + mp * (SKY_XW - SKY_XE)),
            "y": int(SKY_Y_HOR - ele * (SKY_Y_HOR - SKY_Y_TOP)),
            "ele": round(ele, 4),
            "p": round(mp, 4),
        }

    i = 0
    while i < len(SKY_KEYS) - 2 and hour > SKY_KEYS[i + 1][0]:
        i += 1
    h0, c0, o0 = SKY_KEYS[i]
    h1, c1, o1 = SKY_KEYS[i + 1]
    span = h1 - h0
    t = (hour - h0) / span if span > 0 else 0.0
    color = mix(c0, c1, t)
    opa = int(max(0.0, min(255.0, o0 + (o1 - o0) * t)) + 0.5)

    tint, tint_opa, rain, snow, stars, has_sun, has_moon, fog = STYLE.get(
        icon, STYLE["sun"])
    keep = 1.0 - opa / 255.0 * 0.55
    wx_opa = int(tint_opa * keep + 0.5) if tint else 0
    wind_speed = WIND_SPEED.get(icon, 2.0)

    return {
        "hour": round(hour, 3),
        "day_len": round(dl, 2),
        "sunrise": round(sunrise, 2),
        "sunset": round(sunset, 2),
        "sun": sun,
        "moon": moon,
        "sky": {"color": color, "opa": opa},
        "icon": icon,
        "tint": {"color": tint, "opa": wx_opa},
        "fx": {"rain": rain, "snow": snow, "stars": stars, "fog": fog,
               "sun": has_sun, "moon": has_moon,
               "wind_speed": wind_speed,
               "wind": wind_grade(wind_speed, icon)},
    }


def _hhmm(h: float) -> str:
    h = h % 24.0
    return f"{int(h):02d}:{int((h % 1) * 60 + 0.5):02d}"


def simulate(hour: float, day: date | None = None, icon: str = "sun") -> dict:
    """返回一份"像真的一样"的天气 JSON，设备/网页都能直接吃。

    温度用一条粗糙的日变化曲线（14:30 最高、日出前最低），只为了让
    每个时段的界面看着合理，不代表真实天气。
    """
    if day is None:
        day = datetime.now().date()
    doy = day.timetuple().tm_yday
    sk = sky_at(hour, doy, icon)

    base, amp = 15.0, 7.0
    temp = base + amp * math.cos(6.2831853 * (hour - 14.5) / 24.0)
    feels = temp - 2.0
    humidity = 62 - 22 * math.cos(6.2831853 * (hour - 14.5) / 24.0)

    def _period(label: str, h: float, ic: str) -> dict:
        t = base + amp * math.cos(6.2831853 * (h - 14.5) / 24.0)
        return {"label": label, "weather": "晴", "temp": str(int(round(t))), "icon": ic}

    night_icon = "moon" if icon in ("sun", "moon", "sun_cloud", "moon_cloud") else icon
    wspeed = WIND_SPEED.get(icon, 2.0)
    return {
        "ok": True,
        "sim": True,
        "city": "模拟",
        "province": "预览",
        "weather": "晴",
        "icon": icon,
        "temp": str(int(round(temp))),
        "feels": str(int(round(feels))),
        "humidity": str(int(round(humidity))),
        "wind_dir": "南",
        "wind_speed": f"{wspeed:.1f}",
        "wind_grade": wind_grade(wspeed, icon),
        "pressure": "1012",
        "periods": [
            _period("午后", 14.0, icon if icon != "moon" else "sun_cloud"),
            _period("傍晚", 18.0, night_icon),
            _period("夜间", 22.0, night_icon),
        ],
        "reporttime": f"{day.isoformat()} {_hhmm(hour)}:00",
        "sky": sk,
    }


def timeline(step: float = 0.5, day: date | None = None, icon: str = "sun") -> list[dict]:
    out = []
    n = int(round(24.0 / step))
    for k in range(n + 1):
        h = k * step
        if h > 24.0:
            break
        sk = sky_at(h, (day or datetime.now().date()).timetuple().tm_yday, icon)
        out.append({
            "hour": round(h % 24.0, 3),
            "label": _hhmm(h),
            "sky_color": sk["sky"]["color"],
            "sky_opa": sk["sky"]["opa"],
            "sun": sk["sun"] if sk["sun"]["up"] else None,
            "moon": sk["moon"] if sk["moon"]["up"] else None,
        })
    return out
