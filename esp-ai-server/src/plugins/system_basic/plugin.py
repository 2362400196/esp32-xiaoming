from src.use_cases._plugin_helpers import get_logger
import json

from src.use_cases.tools_system import StopPipeline, tool
from src.use_cases._plugin_helpers import send_device_command, request_device_result

logger = get_logger(__name__)


@tool()
def get_current_time() -> str:
    """获取当前日期和时间"""
    from datetime import datetime

    now = datetime.now()
    return now.strftime("%Y年%m月%d日 %H时%M分")


@tool()
def get_current_date() -> str:
    """获取今天的日期和星期几"""
    from datetime import datetime

    now = datetime.now()
    weekdays = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]
    return f"{now.strftime('%Y年%m月%d日')} {weekdays[now.weekday()]}"

@tool()
async def set_volume(level: int, tool_manager=None) -> str:
    """设置设备音量到指定值。
    参数 level 为 0-100 的整数，0 静音，100 最大。
    用户说"音量调到 80"→ level=80
    用户说"声音最大"→ level=100
    用户说"静音"→ level=0
    用户说"声音调小/最小"→ level=10"""

    level = max(0, min(100, level))
    volume = level / 100.0
    err = await send_device_command(tool_manager, "set_volume", str(volume))
    if err:
        return f"音量设置指令已生成: {level}%（{err}）"
    return f"已将音量设置为 {level}%"


@tool()
async def volume_down(tool_manager=None) -> str:
    """把音量调小一点（每次降低 10%）"""
    err = await send_device_command(tool_manager, "subtract_volume", "0.1")
    if err:
        return f"调小音量指令已生成（{err}）"
    return "已调小音量"


@tool()
async def volume_up(tool_manager=None) -> str:
    """把音量调大一点（每次增加 10%）"""
    err = await send_device_command(tool_manager, "add_volume", "0.1")
    if err:
        return f"调大音量指令已生成（{err}）"
    return "已调大音量"


@tool()
async def set_brightness(level: int, tool_manager=None) -> str:
    """设置屏幕亮度。
    参数 level 为 0-100 的整数，0 最暗（关屏），100 最亮。
    用户说"亮度调到 50"→ level=50
    用户说"屏幕最亮"→ level=100
    用户说"屏幕调暗一点"→ level=30"""
    level = max(0, min(100, level))
    err = await send_device_command(tool_manager, "set_brightness", str(level))
    if err:
        return f"亮度设置指令已生成: {level}%（{err}）"
    return f"已将屏幕亮度设置为 {level}%"


@tool()
async def standby(tool_manager=None) -> str:
    """当用户说休息，退下，退出，关机等词的时候将设备设置为待机状态，不响应语音指令"""
    if not tool_manager or not tool_manager.channel:
        return "已进入待机状态"
    # 先清除工具状态显示
    await send_device_command(tool_manager, "on_tool_status", "")
    await tool_manager.channel.send_json({"type": "session_status", "status": "session_end"})
    await tool_manager.channel.send_text("session_end")
    raise StopPipeline()


async def _query_device_state(tool_manager, command_id: str, data: str = "") -> str:
    """下发设备状态查询指令，等待设备回复（5 秒超时）。
    设备回复格式: data 为 "volume=80" / "brightness=60" 形式的字符串。
    使用独立的 _pending_device_state_future，避免与 execute_lua 的 future 冲突。"""
    result, status, detail = await request_device_result(
        tool_manager, command_id, "_pending_device_state_future", timeout=5.0, data=data,
    )
    if status != "ok":
        return detail if status == "offline" else (f"设备未在 5 秒内响应" if status == "timeout" else f"查询失败: {detail}")
    return result.strip()


@tool()
async def get_volume(tool_manager=None) -> str:
    """获取设备当前的音量（百分比 0-100）。当用户问"现在音量多大"、"音量是多少"、"当前音量"时调用。"""
    result = await _query_device_state(tool_manager, "get_volume")
    if result.startswith("volume="):
        return f"当前音量是 {result[len('volume='):]}%"
    return result


@tool()
async def get_brightness(tool_manager=None) -> str:
    """获取设备屏幕当前的亮度（百分比 0-100）。当用户问"屏幕亮度多少"、"现在亮度"时调用。"""
    result = await _query_device_state(tool_manager, "get_brightness")
    if result.startswith("brightness="):
        return f"当前屏幕亮度是 {result[len('brightness='):]}%"
    return result


@tool()
async def get_ip(tool_manager=None) -> str:
    """获取**设备（ESP32 语音终端）自己**的局域网 IP 地址、MAC、所连 WiFi 名称和信号强度。
    注意：这是设备本机的地址，不是服务器的 IP。
    当用户问"你的 IP 是多少"、"你在哪个网络"、"WiFi 连的什么"时调用。"""
    result = await _query_device_state(tool_manager, "get_ip")
    if not result.startswith("ip="):
        return result
    # 设备回复格式: ip=192.168.31.123,mac=28:84:85:5A:23:D4,ssid=MyWiFi,rssi=-52
    parts = result.split(",")
    fields = {}
    for part in parts:
        if "=" in part:
            key, value = part.split("=", 1)
            fields[key.strip()] = value.strip()
    ip = fields.get("ip", "")
    if not ip or ip == "none":
        return "设备当前没有联网，拿不到 IP 地址"
    extras = []
    if fields.get("ssid"):
        extras.append(f"WiFi 名称 {fields['ssid']}")
    rssi = fields.get("rssi", "")
    if rssi.lstrip("-").isdigit():
        extras.append(f"信号强度 {rssi} dBm")
    if fields.get("mac"):
        extras.append(f"MAC {fields['mac']}")
    suffix = ("，".join(extras))
    return f"设备当前 IP 是 {ip}" + (f"，{suffix}" if suffix else "")


@tool()
async def get_battery(tool_manager=None) -> str:
    """获取设备当前的电池状态（电量百分比、电压、是否在充电、是否已充满）。
    当用户问"还有多少电"、"电量剩多少"、"是不是在充电"、"充满了没有"时调用。"""
    result = await _query_device_state(tool_manager, "get_battery")
    if result == "battery=unknown":
        return "这台设备没有电池，或当前板型不支持电池检测"
    if not result.startswith("battery="):
        return result
    # 设备回复格式: battery=88,voltage=4227,charging=1,full=0
    parts = result[len("battery="):].split(",")
    try:
        percent = int(parts[0])
    except ValueError:
        return result
    fields = {}
    for part in parts[1:]:
        if "=" in part:
            key, value = part.split("=", 1)
            fields[key.strip()] = value.strip()
    charging = fields.get("charging") == "1"
    full = fields.get("full") == "1"
    if full:
        state = "已充满（接着充电器）"
    elif charging:
        state = "正在充电"
    else:
        state = "正在使用电池供电"
    voltage = fields.get("voltage", "")
    voltage_text = f"，电压 {voltage} mV" if voltage.isdigit() else ""
    return f"当前电量 {percent}%{voltage_text}，{state}"


def _human_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / 1024 / 1024:.1f} MB"


@tool()
async def list_sd_files(path: str = "/", tool_manager=None) -> str:
    """列出设备 SD 卡（内存卡）指定目录里的文件和文件夹。
    当用户问"内存卡里有什么"、"看看 SD 卡"、"列一下卡里的文件"、"这个目录下有什么"时调用。
    path：设备内目录路径，默认 "/"（SD 卡根目录）；子目录可传 "/音乐" 这类以 / 开头的路径。"""
    result = await _query_device_state(tool_manager, "sd_list", data=path or "/")
    if result == "sd_list=unmounted":
        return "设备没有插 SD 卡（或没挂载成功），读不到卡里的内容"
    if not result.startswith("sd_list=path="):
        return result

    body = result[len("sd_list="):]
    items = []
    path_value = "/"
    count = 0
    for part in body.split(";"):
        if part.startswith("path="):
            path_value = part[len("path="):]
        elif part.startswith("item="):
            items.append(part[len("item="):])
        elif part.startswith("count="):
            count = int(part[len("count="):] or 0)
        elif part.startswith("error:"):
            return f"读取 SD 卡目录失败：{part[len('error:'):]}"

    if not items:
        return f"SD 卡 {path_value} 目录是空的"

    lines = [f"SD 卡 {path_value} 目录下共 {count} 项："]
    for item in items:
        fields = item.split("|")
        if len(fields) < 3:
            continue
        name, kind, size = fields[0], fields[1], fields[2]
        if kind == "dir":
            lines.append(f"- {name}/（文件夹）")
        else:
            lines.append(f"- {name}（文件，{_human_size(int(size or 0))}）")
    return "\n".join(lines)


@tool()
async def read_sd_file(path: str, tool_manager=None) -> str:
    """读取设备 SD 卡（内存卡）里的一个文本文件内容。
    当用户说"读一下卡里的 xxx 文件"、"看看这个文件写了什么"时调用。
    path：文件路径，如 "/abc.txt" 或 "/doc/note.md"（相对 SD 卡根目录）。
    只返回前 1500 字节，超出部分会被截断；二进制文件可能显示为乱码。"""
    if not path or not path.strip():
        return "请提供要读取的文件路径"
    result = await _query_device_state(tool_manager, "sd_read", data=path.strip())
    if result == "sd_read=unmounted":
        return "设备没有插 SD 卡（或没挂载成功），读不到文件"
    if not result.startswith("sd_read=path="):
        # 设备返回 sd_read=error:xxx（文件不存在/是目录等）
        return result.replace("sd_read=error:", "读取失败：", 1) if "error:" in result else result

    body = result[len("sd_read="):]
    header, _, content = body.partition("content=")
    fields = {}
    for part in header.split(";"):
        if "=" in part:
            key, value = part.split("=", 1)
            fields[key] = value

    truncated = fields.get("truncated") == "1"
    if not content.strip():
        return f"文件 {fields.get('path', path)} 是空的（{_human_size(int(fields.get('size', 0)))}）"
    suffix = "\n\n（文件较长，以上为前 1500 字节的内容）" if truncated else ""
    return f"文件 {fields.get('path', path)} 的内容：\n{content}{suffix}"


@tool()
async def write_sd_file(path: str, content: str, append: bool = False, tool_manager=None) -> str:
    """把文本内容写入设备 SD 卡（内存卡）里的文件（覆盖或追加）。
    当用户说"把 xxx 写到卡里"、"记到内存卡"、"追加到某个文件"时调用。
    path：文件路径，如 "/note.txt" 或 "/doc/todo.md"（相对 SD 卡根目录，父目录不存在会自动创建）。
    content：要写入的文本（单次最多 4096 字节）。
    append：true 表示追加到文件末尾，false（默认）表示覆盖。"""
    if not path or not path.strip():
        return "请提供要写入的文件路径"
    if len((content or "").encode("utf-8")) > 4096:
        return "内容太长（超过 4096 字节），请拆分后分批写入"

    payload = json.dumps(
        {"path": path.strip(), "content": content or "", "append": bool(append)},
        ensure_ascii=False,
    )
    result = await _query_device_state(tool_manager, "sd_write", data=payload)
    if result == "sd_write=unmounted":
        return "设备没有插 SD 卡（或没挂载成功），写不进去"
    if not result.startswith("sd_write=ok"):
        err = result.split("error:", 1)[1] if "error:" in result else result
        return f"写入 SD 卡失败：{err}"

    fields = {}
    for part in result[len("sd_write="):].split(";"):
        if "=" in part:
            key, value = part.split("=", 1)
            fields[key] = value
    action = "追加到" if append else "写入"
    return f"已{action} {fields.get('path', path)}，共 {fields.get('bytes', '?')} 字节"
