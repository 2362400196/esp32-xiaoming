"""天气插件：高德天气 API，只做语音播报。

问天气时**不再往屏幕上推卡片**：屏幕天气由桌面「天气」应用（weather_app.c，
全屏天光/太阳/雨雪动画）负责，语音问答只管把数据说清楚。
历史上这里往屏幕推过一张深色简易卡片，和现在的浅色主题不搭，
属于残留实现，已移除。

配置：高德 Key 通过设备插件商店「⚙ 配置」设置，或环境变量 WEATHER_AMAP_KEY 提供
（兼容旧变量名 AMAP_WEATHER_KEY，需在 PLUGIN_ENV_ALLOWLIST 中显式放行）。
文档：https://lbs.amap.com/api/webservice/guide/api-advanced/weatherinfo
"""

from src.use_cases._plugin_helpers import json_dumps

from src.use_cases.tools_system import tool
from src.use_cases._plugin_helpers import http_get_json
from src.use_cases.sdk.storage import kv_get, kv_set

AMAP_WEATHER_URL = "https://restapi.amap.com/v3/weather/weatherInfo"


def _get_amap_key(tool_manager) -> str:
    """获取高德 Key：从插件专属 KV 存储读取（前端配置 → 插件存储，不经过主数据库）。"""
    return kv_get("amap_key", default="", tool_manager=tool_manager) or ""


@tool(cache=False)
async def get_weather(city: str = "", tool_manager=None) -> str:
    """查询指定城市的实时天气，用一句中文口语播报（不弹屏幕卡片）。
    只要用户询问任何与天气/气温/冷暖/雨雪/带伞相关的问题，【必须】调用此工具获取实时数据，
    绝不可以用历史对话中的旧天气信息、记忆或常识猜测回答——天气实时变化，必须每次重新查询！
    即使之前的对话里已经查过同一城市的天气，用户再次问天气也必须重新调用本工具。
    参数 city: 城市名称，如"北京"、"上海"、"广州"。用户明确说城市时用用户说的城市；
    用户只说"这里/本地/今天"等未指定城市时，city 留空（默认使用西安）。"""
    # 未指定城市时的默认城市（可改为设备所在城市）
    if not city or not city.strip():
        city = "西安"
    amap_key = _get_amap_key(tool_manager)
    if not amap_key:
        return "天气服务未配置，请在 App 插件商店中为「天气」插件配置高德 API Key，或联系管理员在 .env 中设置 WEATHER_AMAP_KEY"
    # 实测高德：extensions=base 只返回实况(lives)，all 只返回预报(forecasts)，需分别请求
    live_data, err = await http_get_json(
        AMAP_WEATHER_URL, params={"key": amap_key, "city": city, "extensions": "base"},
    )
    if err:
        return f"天气查询失败（网络错误）: {err}"
    fc_data, err = await http_get_json(
        AMAP_WEATHER_URL, params={"key": amap_key, "city": city, "extensions": "all"},
    )
    if err:
        return f"天气查询失败（网络错误）: {err}"

    if live_data.get("status") != "1" or not live_data.get("lives"):
        info = live_data.get("info", "未知错误")
        return f"查询{city}天气失败: {info}（请确认城市名称是否正确）"

    live = live_data["lives"][0]
    # 城市显示名用工具参数（用户原话提取，如"西安"），不用高德返回的 city 字段——
    # 高德对部分城市返回下级区划名（如"西安区"），直接显示不友好
    city_name = city
    weather_cn = live.get("weather", "")
    temp = live.get("temperature", "?")   # 当前温度（实况）
    humidity = live.get("humidity", "?")
    wind_dir = live.get("winddirection", "")
    wind_power = live.get("windpower", "")
    # ≤/≥ 符号读起来别扭，语音换成自然说法（"小于等于 3 级"）
    wind_power = wind_power.replace("≤", "小于等于").replace("≥", "大于等于")

    # 今日预报（forecasts[0].casts[0]）——仅用于"今日最高/最低"次要信息
    today_cast = None
    if fc_data.get("forecasts"):
        casts = fc_data["forecasts"][0].get("casts", [])
        if casts:
            today_cast = casts[0]

    speech = (f"{city_name}当前{weather_cn}，气温{temp}度，"
              f"{wind_dir}{wind_power}级，湿度{humidity}%")
    if today_cast:
        day_temp = today_cast.get("daytemp", "?")
        night_temp = today_cast.get("nighttemp", "?")
        day_weather = today_cast.get("dayweather", "")
        night_weather = today_cast.get("nightweather", "")
        speech += (f"。今天白天{day_weather}，最高{day_temp}度，"
                   f"夜间{night_weather}，最低{night_temp}度")

    return speech


@tool(cache=False)
async def test_weather_query(city: str = "北京", tool_manager=None) -> str:
    """测试天气查询（前端测试用，返回 JSON 格式天气数据，通过 SDK 调用高德 API）。"""
    amap_key = _get_amap_key(tool_manager)
    if not amap_key:
        return json_dumps({"error": "请先配置高德 API Key"})
    data, err = await http_get_json(
        AMAP_WEATHER_URL, params={"key": amap_key, "city": city, "extensions": "base"},
    )
    if err:
        return json_dumps({"error": f"网络错误: {err}"})
    return json_dumps(data)


@tool(cache=False)
def save_config(amap_key: str = "", tool_manager=None) -> str:
    """保存天气插件配置到插件专属 KV 存储（不经过主数据库）。
    参数 amap_key: 高德 API Key。不传则返回当前配置。"""
    if not amap_key:
        current = kv_get("amap_key", default="", tool_manager=tool_manager)
        return json_dumps({"ok": True, "amap_key": current})
    kv_set("amap_key", amap_key, tool_manager=tool_manager)
    return json_dumps({"ok": True, "message": "配置已保存"})
