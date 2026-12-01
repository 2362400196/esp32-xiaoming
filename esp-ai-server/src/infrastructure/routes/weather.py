"""天气路由（设备端天气应用的数据源）

设备端只负责画界面，所有取数/换算都放服务端：
- 实况/预报走高德 weatherInfo（key 由环境变量 WEATHER_AMAP_KEY 覆盖，默认内置）
- 高德不提供体感温度、气压、米/秒风速，这里补齐：
  * 体感温度：Steadman 公式（温度 + 湿度 + 风速），和常见天气 App 口径接近
  * 风速：高德只给风力等级（"≤3"），按蒲福风级中值换成 m/s
  * 气压：高德没有，用 Open-Meteo 按经纬度取地面气压；拿不到就返回空，
    设备端显示 "--"（不编造数值）
- 午后/傍晚/夜间三段：高德只有白天/夜间两个温度，傍晚取两者中值

路由
----
GET /sdk/weather?city=西安          设备端（无认证，只返回公开天气数据）
GET /sdk/weather/sim?hour=18.5      模拟天气：指定时刻的天光/天体状态 + 一份合理的数据
GET /sdk/weather/sim/timeline       模拟天气：一整天（或指定步长）的天光曲线，给预览台对齐用

响应示例（字段全部为字符串，方便固件直接 lv_label_set_text）：
{
  "ok": true, "city": "西安", "weather": "晴", "icon": "sun",
  "temp": "22", "feels": "20", "humidity": "38",
  "wind_dir": "东北风", "wind_speed": "1.8", "pressure": "1004",
  "periods": [{"label": "午后", "weather": "晴", "temp": "24", "icon": "sun"}, ...],
  "reporttime": "2026-11-28 20:00:00"
}
"""
from __future__ import annotations

import asyncio
import math
import os
import time

import httpx
from fastapi import APIRouter, Query

from src.infrastructure.logging import get_logger

logger = get_logger(__name__)

router = APIRouter(tags=["weather"])

AMAP_WEATHER_URL = "https://restapi.amap.com/v3/weather/weatherInfo"
AMAP_GEO_URL = "https://restapi.amap.com/v3/geocode/geo"
AMAP_DISTRICT_URL = "https://restapi.amap.com/v3/config/district"
OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"

# 高德 Key：环境变量优先，其次内置（设备端天气页直接用，不走插件 KV）
DEFAULT_AMAP_KEY = "dc421c44532db6274dc825dc48b6b0bd"
DEFAULT_CITY = "西安"

# 蒲福风级 → m/s 中值（高德只给等级，拿中值显示更直观）
WIND_LEVEL_MS = {
    0: 0.1, 1: 1.0, 2: 2.4, 3: 4.4, 4: 6.6, 5: 9.0,
    6: 11.8, 7: 14.2, 8: 17.2, 9: 20.8, 10: 24.5, 11: 28.5, 12: 32.7,
}

# 天气现象 → 设备端内置图标 id（fonts/weather_icons.c）
ICON_MAP = {
    "晴": "sun",
    "晴间多云": "sun_cloud",
    "多云": "cloud",
    "阴": "overcast",
    "小雨": "rain", "中雨": "rain", "大雨": "rain", "暴雨": "rain",
    "阵雨": "rain", "强阵雨": "rain", "极端降雨": "rain",
    "雷阵雨": "storm", "雷阵雨伴有冰雹": "storm", "雷雨": "storm",
    "小雪": "snow", "中雪": "snow", "大雪": "snow", "暴雪": "snow",
    "雨夹雪": "snow", "阵雪": "snow",
    "雾": "fog", "霾": "fog", "浮尘": "fog", "扬沙": "fog", "沙尘暴": "fog",
}

# city -> (ts, payload)，10 分钟缓存：设备每次进页面都会请求，
# 高德免费额度 1000 次/天，不缓存很容易被反复进出页面打爆
_CACHE: dict[str, tuple[float, dict]] = {}
_CACHE_TTL = 600.0


def _strip_city_suffix(name: str) -> str:
    """'西安市' → '西安'（设备屏幕窄，少一个字更清爽；直辖市不受影响）"""
    for suffix in ("市", "自治区", "特别行政区", "省"):
        if name.endswith(suffix) and len(name) > len(suffix):
            return name[: -len(suffix)]
    return name


def _amap_key() -> str:
    return (os.environ.get("WEATHER_AMAP_KEY")
            or os.environ.get("AMAP_WEATHER_KEY")
            or DEFAULT_AMAP_KEY).strip()


def _icon_of(weather_cn: str) -> str:
    return ICON_MAP.get(weather_cn, "cloud")


def _wind_level(windpower: str) -> float:
    """'≤3' / '3-4' / '4' → 风力等级数值"""
    digits = [int(c) for c in str(windpower) if c.isdigit()]
    if not digits:
        return 0.0
    return sum(digits) / len(digits)


def _wind_ms(windpower: str) -> str:
    lvl = _wind_level(windpower)
    # 等级换算后按 0.5 取整，避免显示 2.4000001
    ms = WIND_LEVEL_MS.get(int(round(lvl)), 0.1 + lvl * 2.5)
    return f"{ms:.1f}"


def _apparent_temp(temp: float, humidity: float, wind_ms: float) -> int:
    """体感温度（分段，贴近主流天气 App 的口径）。

    单用 Steadman 公式在低温有风时会偏得离谱（10℃/4.4m/s 能算出 4℃），
    所以低温走风寒指数、高温走热指数，中间区间才用 Steadman 并对风减半。
    """
    if temp <= 12.0 and wind_ms > 1.3:
        v = wind_ms * 3.6
        v16 = v ** 0.16
        return int(round(13.12 + 0.6215 * temp - 11.37 * v16 + 0.3965 * temp * v16))
    if temp >= 27.0:
        t = temp * 9.0 / 5.0 + 32.0
        r = humidity
        hi = (-42.379 + 2.04901523 * t + 10.14333127 * r - 0.22475541 * t * r
              - 0.00683783 * t * t - 0.05481717 * r * r + 0.00122874 * t * t * r
              + 0.00085282 * t * r * r - 0.00000199 * t * t * r * r)
        return int(round((hi - 32) * 5.0 / 9.0))
    e = (humidity / 100.0) * 6.105 * math.exp(17.27 * temp / (237.7 + temp))
    return int(round(temp + 0.33 * e - 0.35 * wind_ms - 4.0))


def _periods(cast: dict) -> list[dict]:
    """今日三段：午后（白天）、傍晚（白天/夜间中值）、夜间。"""
    try:
        day_t = int(float(cast.get("daytemp", 0)))
        night_t = int(float(cast.get("nighttemp", 0)))
    except (TypeError, ValueError):
        day_t = night_t = 0
    day_w = cast.get("dayweather", "") or ""
    night_w = cast.get("nightweather", "") or day_w
    return [
        {"label": "午后", "weather": day_w, "temp": str(day_t), "icon": _icon_of(day_w)},
        {"label": "傍晚", "weather": day_w, "temp": str(int(round((day_t + night_t) / 2))), "icon": _icon_of(day_w)},
        {"label": "夜间", "weather": night_w, "temp": str(night_t), "icon": "moon" if night_w in ("晴", "晴间多云") else _icon_of(night_w)},
    ]


async def _get_json(client: httpx.AsyncClient, url: str, params: dict,
                    retries: int = 1, timeout: float | None = None) -> dict | None:
    """GET JSON，失败重试一次。

    高德免费 Key 有并发/每秒次数限制，实况+预报同时发出时偶发一个空响应
    （错误信息为空），不重试会出现"有实况、没预报"的半残数据。

    timeout 覆盖 client 的默认超时。可选字段（气压）必须传短超时 +
    retries=0：它排在实况/预报之后，一旦上游卡住会把整个响应拖到
    客户端超时之后才返回，设备只会看到"天气获取失败"。
    """
    kw = {"timeout": timeout} if timeout is not None else {}
    for attempt in range(retries + 1):
        try:
            resp = await client.get(url, params=params, **kw)
            if resp.status_code == 200:
                return resp.json()
            logger.warning(f"[Weather] {url} HTTP {resp.status_code}")
        except Exception as e:
            logger.warning(f"[Weather] 请求失败 {url}: {e}")
        if attempt < retries:
            await asyncio.sleep(0.25)
    return None


async def _resolve_city(client: httpx.AsyncClient, city: str, key: str) -> tuple[str, str, str]:
    """城市名/adcode → (adcode, 显示名, "lon,lat")。

    必须走 adcode：直接拿中文城市名查 weatherInfo 会歧义——高德把"西安"匹配到了
    黑龙江牡丹江市的"西安区"（实测返回 -9℃），所以先 geocode 取第一条
    （陕西省西安市 610100），再用 adcode 查天气。
    """
    if city.isdigit():          # 已经给了 adcode：用行政区接口拿中心点（供气压用）
        d = await _get_json(client, AMAP_DISTRICT_URL,
                            {"key": key, "keywords": city, "subdistrict": "0"})
        name, loc = "", ""
        if d and d.get("districts"):
            name = d["districts"][0].get("name", "")
            loc = d["districts"][0].get("center", "")
        return city, _strip_city_suffix(name), loc
    geo = await _get_json(client, AMAP_GEO_URL, {"key": key, "address": city})
    codes = (geo or {}).get("geocodes") or []
    if not codes:
        return city, city, ""
    g = codes[0]
    name = (g.get("city") or g.get("province") or city)
    return g.get("adcode") or city, _strip_city_suffix(name), g.get("location", "")


async def _pressure_at(client: httpx.AsyncClient, location: str) -> str:
    """气压：高德没有这个字段，用 Open-Meteo 按经纬度取地面气压。

    超时压到 2 秒且不重试。原因（实测踩过）：这个请求排在最后，
    一旦 Open-Meteo 卡住，整个 /sdk/weather 会在 8 秒后才返回，
    而设备的 HTTP 超时正好也是 8 秒 —— 数据算出来了但设备已经放弃，
    屏上显示"天气获取失败"。气压只是次要字段，拿不到就留空显示 --，
    绝不能拖慢整条链路。
    """
    if "," not in location:
        return ""
    lon, lat = location.split(",", 1)
    wx = await _get_json(client, OPEN_METEO_URL, {
        "latitude": lat, "longitude": lon,
        "current": "surface_pressure", "timezone": "auto",
    }, retries=0, timeout=2.0)
    if not wx:
        return ""
    value = (wx.get("current") or {}).get("surface_pressure")
    if value is None:
        return ""
    return str(int(round(float(value))))


async def _fetch(city: str) -> dict:
    key = _amap_key()
    timeout = httpx.Timeout(8.0, connect=4.0)
    headers = {"User-Agent": "esp-ai-weather/1.0"}
    async with httpx.AsyncClient(timeout=timeout, headers=headers) as client:
        adcode, display_name, location = await _resolve_city(client, city, key)

        # 高德：extensions=base 只给实况，all 只给预报，必须分别请求。
        # 并发发出去（顺序发时第二个请求常撞上高德 QPS 限制，预报偶发为空）
        live_data, fc_data = await asyncio.gather(
            _get_json(client, AMAP_WEATHER_URL, {"key": key, "city": adcode, "extensions": "base"}),
            _get_json(client, AMAP_WEATHER_URL, {"key": key, "city": adcode, "extensions": "all"}),
        )

        if not live_data or live_data.get("status") != "1" or not live_data.get("lives"):
            info = (live_data or {}).get("info", "网络错误")
            logger.warning(f"[Weather] 高德实况失败 city={city} info={info}")
            return {"ok": False, "error": f"天气查询失败: {info}"}

        live = live_data["lives"][0]
        weather_cn = live.get("weather", "") or "未知"
        try:
            temp_f = float(live.get("temperature", "0"))
        except ValueError:
            temp_f = 0.0
        try:
            humidity_f = float(live.get("humidity", "0"))
        except ValueError:
            humidity_f = 0.0
        wind_ms = float(_wind_ms(live.get("windpower", "")))

        cast = {}
        if fc_data and fc_data.get("forecasts"):
            casts = fc_data["forecasts"][0].get("casts") or []
            if casts:
                cast = casts[0]

        pressure = await _pressure_at(client, location)

    payload = {
        "ok": True,
        "city": display_name or live.get("city") or city,
        "province": live.get("province", ""),
        "weather": weather_cn,
        "icon": _icon_of(weather_cn),
        "temp": str(int(round(temp_f))),
        "feels": str(_apparent_temp(temp_f, humidity_f, wind_ms)),
        "humidity": str(int(round(humidity_f))),
        "wind_dir": live.get("winddirection", "") or "",
        "wind_speed": f"{wind_ms:.1f}",
        "pressure": pressure,
        "periods": _periods(cast) if cast else [],
        "reporttime": live.get("reporttime", ""),
    }
    return payload


@router.get("/sdk/weather")
async def sdk_weather(city: str = Query(default="", description="城市名，留空用默认城市")):
    city = (city or "").strip() or DEFAULT_CITY
    now = time.time()
    cached = _CACHE.get(city)
    if cached and now - cached[0] < _CACHE_TTL:
        return cached[1]

    # 整条链路兜底 6.5s：设备端 HTTP 超时 12s，服务端必须永远先给出回答。
    # 超时就返回 ok=False（设备会显示"获取失败，短按重试"），而不是让设备
    # 傻等到自己超时——那样连"失败"这个信息都拿不到。
    try:
        payload = await asyncio.wait_for(_fetch(city), timeout=6.5)
    except asyncio.TimeoutError:
        logger.warning(f"[Weather] {city}: 上游超时，返回失败")
        payload = {"ok": False, "error": "天气服务超时"}
    # 成功才缓存：出错时让下一次请求重新试，避免把错误缓存 10 分钟
    if payload.get("ok"):
        _CACHE[city] = (now, payload)
    logger.info(
        f"[Weather] {city}: {payload.get('weather')} {payload.get('temp')}°C "
        f"体感{payload.get('feels')} 湿度{payload.get('humidity')}% "
        f"风{payload.get('wind_speed')}m/s 气压{payload.get('pressure') or '--'}"
    )
    return payload


# ============================================================
#  模拟天气（预览用，不依赖高德/Open-Meteo，也不走缓存）
# ============================================================
#  为什么放在服务端：天光模型在固件里，按设备本地时钟算。想在 PC 上
#  一眼看完"每个时间段长什么样"，要么刷固件、要么长按 A 按 11 次；
#  这里把同一套公式复刻出来，用参数就能拨到任意时刻。
#  公式与坐标见 src/infrastructure/sky_model.py（固件 sky_calc 的副本）。

def _parse_day(s: str):
    from datetime import date as _date
    if not s:
        return None
    try:
        y, m, d = (int(x) for x in s.split("-"))
        return _date(y, m, d)
    except Exception:
        return None


@router.get("/sdk/weather/sim")
async def sim_weather(
    hour: float = Query(default=-1, description="0~24 的小时，可带小数（18.5=18:30）；-1 用当前时间"),
    date: str = Query(default="", description="YYYY-MM-DD，影响昼长（季节）；留空用今天"),
    icon: str = Query(default="sun", description="sun/moon/cloud/overcast/fog/snow/rain/storm/sun_cloud/moon_cloud"),
):
    """模拟天气：拨到任意时刻，返回那一刻的天光/太阳/月亮状态 + 一份合理的数据。

    返回里的 `sky` 段是给预览台和排障用的关键信息：
      sky.color / sky.opa    天光层颜色与浓度（浓度 0 = 白天不染色）
      sun{x,y,ele,color}     太阳位置与日色
      moon{x,y,ele}          月亮位置
      tint.color / tint.opa  天气遮罩（已按夜色打折）
    """
    from src.infrastructure import sky_model

    if hour < 0:
        hour = time.localtime().tm_hour + time.localtime().tm_min / 60.0
    hour = hour % 24.0
    if icon not in sky_model.ICONS:
        icon = "sun"
    payload = sky_model.simulate(hour, _parse_day(date), icon)
    logger.info(
        f"[Weather][SIM] {hour:05.2f}h {icon}: 天光={payload['sky']['sky']['color']:06x}/"
        f"{payload['sky']['sky']['opa']} 太阳={payload['sky']['sun']['up']}"
        f"({payload['sky']['sun']['x']},{payload['sky']['sun']['y']}) 月亮={payload['sky']['moon']['up']}"
        f"({payload['sky']['moon']['x']},{payload['sky']['moon']['y']})"
    )
    return payload


@router.get("/sdk/weather/sim/timeline")
async def sim_timeline(
    step: float = Query(default=0.5, description="采样步长（小时），0.25~2"),
    date: str = Query(default="", description="YYYY-MM-DD，影响昼长；留空用今天"),
    icon: str = Query(default="sun", description="天气状态"),
):
    """一整天的时间轴：每个采样点的天光色/浓度、太阳与月亮坐标。

    给 `tools/weather_sim/index.html` 做数值对照用 —— 把 JS 端算出来的
    "24 小时条"和服务端这份逐点比对，任何一边改了公式立刻能发现。
    """
    from src.infrastructure import sky_model

    if step <= 0 or step > 2:
        step = 0.5
    if icon not in sky_model.ICONS:
        icon = "sun"
    day = _parse_day(date)
    return {
        "ok": True,
        "step": step,
        "date": (day.isoformat() if day else time.strftime("%Y-%m-%d")),
        "day_len": round(sky_model.day_length((day or __import__("datetime").date.today()).timetuple().tm_yday), 2),
        "points": sky_model.timeline(step, day, icon),
    }
