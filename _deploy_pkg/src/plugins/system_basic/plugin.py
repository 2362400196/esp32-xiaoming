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
async def screen_off(tool_manager=None) -> str:
    """关闭设备屏幕（只关背光，设备仍在线，可以继续语音对话）。
    当用户说"关屏"、"熄屏"、"把屏幕关掉"、"黑屏"、"屏幕关一下"时调用。"""
    err = await send_device_command(tool_manager, "screen_off")
    if err:
        return f"关屏指令已生成（{err}）"
    return "已关闭屏幕"


@tool()
async def screen_on(tool_manager=None) -> str:
    """点亮/打开设备屏幕，自动恢复到关屏前的亮度。
    当用户说"亮屏"、"开屏"、"把屏幕点亮"、"屏幕打开"、"屏幕亮起来"时调用。"""
    err = await send_device_command(tool_manager, "screen_on")
    if err:
        return f"亮屏指令已生成（{err}）"
    return "已点亮屏幕"


@tool()
async def clear_screen(tool_manager=None) -> str:
    """清除设备屏幕上所有 Lua 绘制的图案，让屏幕恢复到正常显示状态。
    当用户说"清屏"、"恢复"、"变回原来的样子"、"擦掉画的"时调用。
    注意：清除后，设备的表情、状态文字等系统界面会恢复正常显示。"""
    err = await send_device_command(tool_manager, "clear_screen")
    if err:
        return f"清屏指令已生成（{err}）"
    return "已发送清屏指令到设备"


@tool()
async def get_ip(tool_manager=None) -> str:
    """获取**设备（ESP32 语音终端）自己**的局域网 IP 地址、MAC、所连 WiFi 名称和信号强度。
    注意：这是设备本机的地址，不是服务器的 IP。
    当用户问"你的 IP 是多少"、"你在哪个网络"、"WiFi 连的什么"，
    以及"你能查 IP 吗"这类能力询问时，都必须调用本工具，不要凭猜测回答。"""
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
    当用户问"还有多少电"、"现在有多少电"、"电量剩多少"、"是不是在充电"、"充满了没有"，
    以及"你能查电量吗"、"能不能看电量"这类能力询问时，都必须调用本工具拿真实数据，
    不要凭猜测判断自己有没有这个能力。"""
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


@tool()
async def status_led_on(tool_manager=None) -> str:
    """打开设备的状态指示灯（WS2812）：打开后聆听中亮蓝色、说话中亮绿色；关闭时完全不亮。
    当用户说"打开状态灯"、"把指示灯打开"、"开一下灯"、"灯亮起来"时调用。"""
    err = await send_device_command(tool_manager, "status_led", "on")
    if err:
        return f"打开状态灯指令已生成（{err}）"
    return "已打开状态灯"


@tool()
async def status_led_off(tool_manager=None) -> str:
    """关闭设备的状态指示灯（默认就是关闭的，觉得晃眼时也可以关）。
    当用户说"关掉状态灯"、"把指示灯关了"、"灯太亮/晃眼"、"晚上别亮灯"时调用。"""
    err = await send_device_command(tool_manager, "status_led", "off")
    if err:
        return f"关闭状态灯指令已生成（{err}）"
    return "已关闭状态灯"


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


# ══════════════════════════════════════════════════════════════
# 设备操作：表情 / 卡片 / 桌面 / 通用指令桥
# ══════════════════════════════════════════════════════════════

# 固件表情映射表里的全部名字（gif_downloader.cpp 的 g_gif_files）
EMOTION_NAMES = [
    "快乐", "伤心", "愤怒", "意外", "否定",
    "休息中", "聆听中", "说话中", "唱歌中", "联网中",
]


@tool()
async def set_emotion(emotion: str, tool_manager=None) -> str:
    """切换设备屏幕上显示的表情（立即生效）。

    参数 emotion 必须是下列之一：快乐 / 伤心 / 愤怒 / 意外 / 否定 /
    休息中 / 聆听中 / 说话中 / 唱歌中 / 联网中。
    用户说"开心一点"→ 快乐；"别难过"→ 无情绪(休息中)；"生气了吗"→ 愤怒。
    注意：这张表是「切表情」，不是「重新下载表情包」，切换是瞬时的。
    """
    name = (emotion or "").strip()
    if name not in EMOTION_NAMES:
        return f"不支持的表情「{name}」，可用：{'、'.join(EMOTION_NAMES)}"
    err = await send_device_command(tool_manager, "set_emotion", name)
    if err:
        return f"切换表情指令已生成（{err}）"
    return f"表情已切换为「{name}」"


@tool()
async def show_card(
    title: str,
    detail: str = "",
    big_number: str = "",
    duration_seconds: int = 30,
    tool_manager=None,
) -> str:
    """在设备屏幕上显示一张卡片（适合展示天气、比分、倒计时、待办、提示信息）。

    参数：
        title: 卡片标题/主文字，如 "北京 晴" 或 "该吃药了"
        detail: 副文字（可空），如 "26℃ 微风"
        big_number: 需要醒目显示的大号数字（可空），如 "3" 表示倒计时 3 天
        duration_seconds: 卡片停留秒数，0 表示一直显示到下次唤醒或清屏

    卡片刻度是 240x240 小屏，文字别超过 8 个字；显示完会自动消失，不需要手动清。
    """
    try:
        hold_sec = max(0, int(duration_seconds))
    except (TypeError, ValueError):
        hold_sec = 30
    card = {
        "ttl": hold_sec * 1000,
        "card": {"x": 18, "y": 40, "w": 204, "h": 132, "bg": "1E1E1E",
                 "radius": 12, "border": "444444"},
        "items": [
            {"t": "label", "text": (title or "")[:16], "align": "center",
             "y": 12, "color": "FFFFFF", "font": "puhui"},
        ],
    }
    if detail:
        card["items"].append({"t": "label", "text": detail[:16], "align": "center",
                              "y": 40, "color": "BBBBBB", "font": "puhui"})
    if big_number:
        card["items"].append({"t": "label", "text": str(big_number)[:5], "align": "center",
                              "y": 64, "color": "34D399", "font": "mont48"})

    err = await send_device_command(tool_manager, "show_card",
                                    json.dumps(card, ensure_ascii=False))
    if err:
        return f"显示卡片指令已生成（{err}）"
    hold = f"{hold_sec} 秒后自动消失" if hold_sec else "会一直显示到下次唤醒"
    return f"已在设备屏幕显示卡片「{title}」，{hold}"


@tool()
async def refresh_launcher(tool_manager=None) -> str:
    """让设备桌面立刻重读应用列表并重建图标。

    装好/卸载了应用、或者桌面上图标和实际列表对不上时调用。
    用户说"桌面上没有那个图标"、"刷新一下桌面"时也可调用。
    """
    err = await send_device_command(tool_manager, "refresh_launcher")
    if err:
        return f"刷新桌面指令已生成（{err}）"
    return "已通知设备刷新桌面图标"


def _device_report(tool_manager):
    """取当前设备上报的指令清单（没连/老固件不上报 → None，回退内置兜底）。"""
    try:
        from src.infrastructure.web import get_device_registry
        from src.use_cases.sdk.utils import get_device_key

        registry = get_device_registry()
        key = get_device_key(tool_manager)
        if registry and key:
            return registry.get_device_commands(key)
    except Exception:
        pass
    return None


def _current_commands(tool_manager) -> dict:
    """Agent 可调指令集：优先按设备上报的真实清单（固件新增指令自动可用）。"""
    from src.use_cases.device_capabilities import agent_safe_commands, commands_from_report

    report = _device_report(tool_manager)
    parsed = commands_from_report(report) if report else None
    return agent_safe_commands(parsed)


@tool()
async def device_command(command_id: str, params: str = "", tool_manager=None) -> str:
    """通用设备指令桥：向设备下发任意一条「安全等级」内的指令。

    常规的语义化工具（set_volume / set_emotion / show_card…）能覆盖的场景优先用它们；
    本工具用于覆盖其余所有日常指令（旋转、LED、音乐、Lua、SD 卡、配置等）。
    不确定有哪些指令时，先调 list_device_commands 查。

    参数：
        command_id: 指令名，如 "set_rotation" / "play_music" / "status_led"
        params: 参数 JSON 文本，如 '{"rotate": 180}'、'{"state": "on"}'；
                无参数留空。单键参数会被自动拆成裸值（{"volume": 60} → 60）。

    受限于安全边界：会话内部的自动指令（tts_subtitle 等）与不可逆的
    可信指令（restart / ota_update / sd_delete…）不在此工具可调用范围内。
    """
    from src.use_cases.device_capabilities import (
        DeviceDataError,
        commands_from_report,
        to_device_data,
    )

    safe = _current_commands(tool_manager)
    cid = (command_id or "").strip()
    cmd = safe.get(cid)
    if not cmd:
        # 区分「不存在 / 内部自动指令 / 危险指令」，别让模型误以为拼错了。
        # 清单用设备上报的那份，否则新固件的指令会被误报成未知。
        from src.use_cases.device_capabilities import DEVICE_COMMANDS

        report = _device_report(tool_manager)
        all_cmds = {c["id"]: c for c in (commands_from_report(report) if report else DEVICE_COMMANDS)}
        if cid not in all_cmds:
            sample = "、".join(sorted(safe)[:12])
            return f"未知指令「{cid}」。可用示例：{sample}…（完整清单见 list_device_commands）"
        if all_cmds[cid].get("internal"):
            return f"「{cid}」是会话内部自动下发的指令，手动调用不会有效果，也不需要调用。"
        return f"「{cid}」属于不可逆的高风险指令，不允许由 Agent 自动执行。"

    payload = None
    if isinstance(params, (dict, list)):
        # LLM 有时直接给对象而不是 JSON 文本，两种都要能接
        payload = params
    else:
        text = str(params or "").strip()
        if text:
            try:
                payload = json.loads(text)
            except Exception as e:
                return f"参数不是合法 JSON：{e}。请传对象形式，如 '{{\"rotate\": 180}}'"
    try:
        data = to_device_data(payload, cid, cmd.get("param"))
    except DeviceDataError as e:
        # 形态不符就明确拒绝，别把错数据送下去让设备静默执行坏动作
        return f"参数形态不对：{e}。{cid} 的参数示例：{cmd.get('params_example') or '（无参数）'}"

    if cmd.get("expects_reply"):
        result, status, detail = await request_device_result(
            tool_manager, cid, "_pending_device_state_future", timeout=5.0, data=data or "",
        )
        if status != "ok":
            if status == "offline":
                return "设备未连接"
            if status == "timeout":
                return f"{cid} 已下发，但设备 5 秒内没有回执"
            return f"{cid} 执行失败：{detail}"
        return f"{cid} 回执：{str(result).strip()}"

    err = await send_device_command(tool_manager, cid, data or "")
    if err:
        return f"{cid} 指令已生成（{err}）"
    return f"已下发 {cid}" + (f"（{data}）" if data else "") + f"，{cmd['desc']}"


@tool()
def list_device_commands(tool_manager=None) -> str:
    """列出 Agent 可以自主调用的全部设备指令（含参数示例与说明）。

    当用户问"你能控制设备做什么"、"都有哪些指令"、"能不能调 XX"，
    或在用 device_command 之前不确定指令名 / 参数格式时调用。
    """
    from src.use_cases.device_capabilities import LEVEL_LABELS

    safe = _current_commands(tool_manager)
    lines = [f"可调用设备指令共 {len(safe)} 条："]
    for cid, c in safe.items():
        param = f" 参数 {c['params_example']}" if c.get("params_example") else ""
        reply = "（有回执）" if c.get("expects_reply") else ""
        lines.append(f"- {cid}｜{LEVEL_LABELS[c['level']]}｜{c['desc']}{reply}{param}")
    return "\n".join(lines)
