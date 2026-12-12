"""蓝牙音箱语音工具。

交互流程（用户语音 → LLM 选工具 → 设备指令 → 结果播报）：
- 用户："打开蓝牙" / "连接蓝牙音箱" → bt_speaker_connect
  设备自动回连上次配对的音箱；没有记录则扫描附近音箱并连接信号最强的。
  结果（成功/未找到/失败）通过设备回发 bt_speaker_result 获取后直接播报。
- 用户："关闭蓝牙" / "断开蓝牙音箱" → bt_speaker_disconnect

设备固件侧要求：esp-ai-idf-client 编译于 ESP32-S31（经典蓝牙 + Bluedroid），
指令注册见 main/commands/bt_speaker_commands.c。其他目标设备会超时/无响应，
工具会提示不支持。
"""
from src.use_cases.tools_system import StopPipeline, tool
from src.use_cases._plugin_helpers import send_device_command, request_device_result, speak_direct

import asyncio
import time

# ── 迟到结果兜底 ──────────────────────────────────────────────
# S31 蓝牙 ACL 会把 WiFi 挤瘫约 1-2 分钟：连接结果首次上报大概率丢失，
# 且外层 call_tool 对每个工具只有 15s×2 的超时（插件根本等不到 60s）。
# 策略：工具开始时就武装迟到监听；设备 WiFi 自愈重连后会补发结果，
# messages.py 检测到无 pending future 时调用 handle_late_result 直接播报。
_LATE_GRACE_SEC = 240.0
_late_result_state = {"expected": False, "deadline": 0.0}


def arm_late_result_listener():
    """工具开始时调用：宽限期内等待设备补发的迟到结果。"""
    _late_result_state["expected"] = True
    _late_result_state["deadline"] = time.time() + _LATE_GRACE_SEC


def disarm_late_result_listener():
    """结果已按时收到时调用：避免设备重复补发导致二次播报。"""
    _late_result_state["expected"] = False
    _late_result_state["deadline"] = 0.0


def handle_late_result(raw_data: str, device_id: str = ""):
    """设备补发的迟到连接结果：直接向该设备语音播报确认（不经 LLM）。"""
    if not _late_result_state["expected"] or time.time() > _late_result_state["deadline"]:
        return
    disarm_late_result_listener()
    # 迟到结果到达时可能已过去 1-2 分钟：期间设备为救 WiFi 可能已让蓝牙断链
    # （有音频时自动回连），所以措辞不能声称"现在连着/现在从音箱出声"，
    # 用中性准确的表述。
    status = raw_data.partition(":")[0] if ":" in raw_data else raw_data
    name = raw_data.partition(":")[2] if ":" in raw_data else ""
    if status == "connected" or status == "reconnected":
        text = f"蓝牙音箱{name}连接成功，之后播放的声音都会从音箱出声"
    else:
        text = _friendly_text(raw)

    async def _speak():
        try:
            from src.infrastructure.web import get_app
            app = get_app()
            speaker = getattr(app.state, "speaker", None) if app else None
            if speaker is None:
                return
            if device_id:
                await speaker.speak(device_id, text)
            else:
                await speaker.speak_all(text)
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning(f"[蓝牙] 迟到结果播报失败: {e}")

    asyncio.get_running_loop().create_task(_speak())


def _friendly_text(raw: str) -> str:
    """把设备回发的状态串转成人话。"""
    if ":" in raw:
        status, _, name = raw.partition(":")
    else:
        status, name = raw, ""
    if status == "connected":
        return f"好的，蓝牙音箱{name}已经连上了，现在声音从音箱播放"
    if status == "reconnected":
        return f"已连接到之前配对过的音箱{name}"
    if status == "not_found":
        return "附近没有找到蓝牙音箱，请确认音箱已开机并处于配对模式，然后再说一次打开蓝牙"
    if status == "disconnected":
        return "蓝牙已断开"
    if status.startswith("error"):
        return f"蓝牙连接失败了{('，' + name) if name else ''}，请检查音箱状态后重试"
    return f"蓝牙状态：{raw}"


@tool()
async def bt_speaker_connect(channel=None, ctx=None, fsm=None, tool_manager=None) -> str:
    """打开蓝牙并连接蓝牙音箱。当用户说"打开蓝牙"、"连接蓝牙音箱"、"连蓝牙"等时调用此工具。

设备会优先回连上次配对过的音箱；没有配对记录时自动扫描附近的蓝牙音箱并连接信号最强的。
连接成功后，设备的所有声音（对话回复、音乐）都会从蓝牙音箱播放。
执行完成后会自动语音播报结果，不需要再调用其他工具。"""
    # 外层 call_tool 每次尝试只有 15 秒超时，这里最多等 8 秒（回连通常 1.5-2 秒足够）。
    # 结果迟到（WiFi 被蓝牙挤瘫）时由迟到监听兜底播报，设备会自动补发。
    arm_late_result_listener()
    result, status, detail = await request_device_result(
        tool_manager, "bt_speaker_connect", "_pending_bt_speaker_future", timeout=8.0,
    )
    if status == "offline":
        disarm_late_result_listener()
        text = "设备不在线，无法连接蓝牙音箱"
    elif status == "timeout":
        text = "正在连接蓝牙音箱，网络有点拥堵，连接结果稍后自动通知你"
    elif status != "ok":
        disarm_late_result_listener()
        text = f"蓝牙指令发送失败：{detail}"
    else:
        disarm_late_result_listener()
        text = _friendly_text(result)

    if channel:
        ok = await speak_direct(channel, ctx, fsm, text)
        if ok:
            raise StopPipeline()
    return text


@tool()
async def bt_speaker_disconnect(channel=None, ctx=None, fsm=None, tool_manager=None) -> str:
    """断开蓝牙音箱连接。当用户说"关闭蓝牙"、"断开蓝牙音箱"、"别用音箱了"等时调用此工具。

断开后声音恢复从设备本机喇叭播放，配对记录保留（下次"打开蓝牙"可直接回连）。
执行完成后会自动语音播报结果。"""
    result, status, detail = await request_device_result(
        tool_manager, "bt_speaker_disconnect", "_pending_bt_speaker_future", timeout=10.0,
    )
    if status == "offline":
        text = "设备不在线"
    elif status == "timeout":
        # 断开指令设备端无回执也视为已执行（未连接时立即回 disconnected，一般不会超时）
        text = "蓝牙已断开"
    elif status != "ok":
        text = f"蓝牙指令发送失败：{detail}"
    else:
        text = _friendly_text(result)

    if channel:
        ok = await speak_direct(channel, ctx, fsm, text)
        if ok:
            raise StopPipeline()
    return text
