"""绘本工坊：用户说想听故事，现场生成一本会讲话的插画绘本。

为什么走 game_mode 而不是 execute_lua_file
-----------------------------------------
固件对非游戏脚本有 **5 秒**超时（`lua_exec_task` 里 `req.game ? 0 : 5000`），
一本绘本要播两三分钟，走普通脚本必然被掐断。`game_mode play:<path>` 那一路
`timeout_ms = 0`（不限时长），而且会先隐藏启动器、挂起后台 UI，屏幕是干净的。
脚本正常结束后固件会自动 `lua_lvgl_reset` + `game_mode_exit` + 回桌面，所以
绘本不需要自己处理"退出"。

为什么每次生成一个新文件
-----------------------
绘本是一次性内容，用户很少重看同一本。固定在 `/sdcard/books/` 下用时间戳
命名，装一串也不会覆盖；太旧的由设备空间不足时自然清理（FATFS 会返回失败，
这里会提示"存储满了"）。
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import re
import time

from src.plugins.picture_book import book as book_mod
from src.use_cases._plugin_helpers import get_logger
from src.use_cases.image_generator import (
    DEVICE_IMAGE_MAX_SIDE,
    _resize_jpeg_for_device,
    normalize_size,
)
from src.use_cases.tools_system import tool

# 用 SDK 的 get_logger（带时间戳、按服务端格式输出）。别用
# logging.getLogger(__name__)：那样打出来的 INFO 在 docker logs 里根本看不见
# （只有 WARNING 以上被转发），排查循环播放时吃过这个亏。
logger = get_logger(__name__)

# 单条 sd_write 报文的转义后字节预算。固件 WebSocket 接收缓冲 4KB，留出
# 指令外壳的余量后按 2600 切（app_factory 用的是 3000，这里更保守一点：
# 绘本脚本里中文多，转义成 \uXXXX 后膨胀明显）。
SD_WRITE_MAX = 2600

# 设备上的存放目录
BOOK_DIR = "/sdcard/books"

# 服务端绘本图片目录（/picture_book_images 静态挂载的那个）
_IMAGE_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "data", "picture_book_images")

# 设备在空闲时会自己挂断 WS（播完一段就直接 disconnect），而生成一本绘本
# 要一两分钟——轮到写文件时很可能正好夹在断线窗口里。实测一次断开后 26 秒
# 自己回来，所以先等它重连，别把已经生成好的故事白扔掉。
ONLINE_WAIT = 45.0

# 整文件重试次数（半路断线时从第一块重写，sd_write 首块 append=false 会截断）
WRITE_ATTEMPTS = 3

# 设备正在播报/聆听时先让一下路：sd_write 和音频抢同一条 WS 通道，
# 边放音边写会让播报卡顿（app_factory 2026-12-13 踩过）
IDLE_WAIT = 8.0

# 单次模型调用的输出预算（故事 JSON / 单页 SVG 都用这个）。
# 思考型模型的 reasoning 和 content 共用它——绘本这种"几百 token 就够"的
# 小请求最容易被思考吃光、返回空串（现场 2026-12-14 22:59：6 页里第 2/4/5
# 页 "SVG 为空"）。所以调用时一律 no_thinking=True，这个数字是关掉思考后的量。
# 8 页故事 JSON 实测约 1200 token，留一倍余量。
ASK_MAX_TOKENS = 2048


# ────────────────────────── 下发 ──────────────────────────


def _live_tool_manager(tool_manager, device_id: str = ""):
    """取设备**当前**会话的 tool_manager。

    为什么不能直接用传进来的那个：绘本生成要一两分钟，期间设备会自己挂断
    WS、稍后重连。重连后设备注册表里的 tool_manager 换成了新会话的对象，
    而派发那一刻拿到的旧对象 channel 已经死了——拿它下发，回执永远等不到，
    表现就是"设备没响应（timeout）"（2026-12-14 22:31 现场）。
    """
    key = device_id or getattr(tool_manager, "device_id", "") or ""
    if not key:
        return tool_manager
    try:
        from src.use_cases._plugin_helpers import get_device_registry

        registry = get_device_registry()
        entry = registry.resolve(key) if registry else None
        if isinstance(entry, dict):
            fresh = entry.get("tool_manager")
            if fresh is not None and getattr(fresh, "channel", None) is not None:
                return fresh
    except Exception as e:              # 注册表异常不该让整个任务失败
        logger.debug(f"[picture_book] 解析设备会话失败: {e}")
    return tool_manager


PLUGIN_ID = "picture_book"


def _plugin_cfg(tool_manager, field: str, default: str = "") -> str:
    """读取绘本工坊插件自身配置（插件「绘本工坊」独立页面 → 生图模型 / 故事大模型）。

    优先读在线会话的 tool_manager（保存配置后热重载会同步 plugin_configs），
    读不到再回退传入的 tool_manager；两者都兼容 get_plugin_config 与裸属性
    plugin_configs（后台任务 / 模拟上下文）。
    """
    candidates = []
    try:
        live = _live_tool_manager(
            tool_manager, getattr(tool_manager, "device_id", "") or "")
        if live is not None:
            candidates.append(live)
    except Exception:
        pass
    if tool_manager is not None and all(tool_manager is not c for c in candidates):
        candidates.append(tool_manager)

    for tm in candidates:
        val = ""
        try:
            getter = getattr(tm, "get_plugin_config", None)
            if callable(getter):
                val = getter(PLUGIN_ID, field, "")
        except Exception:
            val = ""
        if not val:
            try:
                val = ((getattr(tm, "plugin_configs", {}) or {}).get(PLUGIN_ID) or {}).get(field, "")
            except Exception:
                val = ""
        if val:
            return str(val).strip()
    return default


def _plugin_llm_config(tool_manager) -> dict:
    """插件自身配置的故事大模型（可选）。

    三项都填齐才启用，任一项缺失视为未配置并回退设备当前大模型，避免
    Key 配了却漏地址导致一直打错接口。
    """
    api_key = _plugin_cfg(tool_manager, "llm_api_key")
    base_url = _plugin_cfg(tool_manager, "llm_base_url")
    model = _plugin_cfg(tool_manager, "llm_model")
    if not any((api_key, base_url, model)):
        return {}
    if not (api_key and base_url and model):
        logger.warning(
            "[picture_book] 插件故事大模型配置不完整（需同时填 llm_api_key / "
            "llm_base_url / llm_model），已回退设备当前大模型")
        return {}
    return {"api_key": api_key, "base_url": base_url, "model": model}


def _resolve_image_config(tool_manager) -> tuple[dict, str]:
    """解析绘本插画的生图配置，返回 (配置字典, 尺寸)。

    优先级：绘本工坊插件自身配置（插件独立页面 → 生图模型）
        → 设备 LLM 配置块里的 image_* 扩展字段（通用 OpenAI 兼容插件）
        → 服务端 IMAGE_* 环境变量
        → 设备 LLM 的对话凭据（同厂商共享 Key 时兜底）。
    注意：插件单独填了生图 Key/模型却漏填接口地址时，不拿设备对话模型的
    base_url（可能是不支持生图的 DeepSeek 等）去猜，回退 OpenAI 默认地址。
    """
    from src.infrastructure.config import get_settings
    s = get_settings()

    creds: dict = {}
    try:
        uc = getattr(tool_manager, "user_config", None)
        if uc is not None and hasattr(uc, "get_llm_config"):
            prov = (getattr(uc, "llm_type", "") or "").strip() or None
            creds = uc.get_llm_config(prov) or {}
    except Exception:
        creds = {}

    p_key = _plugin_cfg(tool_manager, "image_api_key")
    p_url = _plugin_cfg(tool_manager, "image_base_url")
    p_model = _plugin_cfg(tool_manager, "image_model")
    p_size = _plugin_cfg(tool_manager, "image_size")
    p_size = normalize_size(p_size) if p_size else ""

    if p_key or p_model:
        base_url = p_url or s.llm.image_base_url or "https://api.openai.com/v1"
    else:
        base_url = (
            p_url
            or creds.get("image_base_url")
            or s.llm.image_base_url
            or creds.get("base_url", "")
        )

    cfg = {
        "image_api_key": (
            p_key
            or creds.get("image_api_key")
            or s.llm.image_api_key
            or creds.get("api_key", "")
        ),
        "image_base_url": base_url,
        "image_model": p_model or creds.get("image_model") or s.llm.image_model or "",
    }
    if not cfg["image_api_key"]:
        logger.warning(
            "[picture_book] 未配置图像生成 API Key（插件「绘本工坊」页面 → 生图模型，"
            "或 IMAGE_API_KEY / 设备 LLM Key）")
    if not cfg["image_model"]:
        logger.warning(
            "[picture_book] 未配置图像生成模型（插件「绘本工坊」页面的生图模型，"
            "或 IMAGE_MODEL），插画将降级为纯文字")
    return cfg, p_size


# ─────────────────────── 带配置的运行上下文 ───────────────────────
#
# 工具（make_picture_book）走的是"真实会话"的 tool_manager，配置从
# tool_mgr.plugin_configs 里读；而插件独立页面调 exec 桥时走的是
# 「构造一个只带配置的上下文 + 直连网关」这条轻量路径——不需要设备在线，
# 也能测试生图、试编故事。下面这组函数是那条路径的实现。


def _plugin_cfg_of(cfg: dict, field: str, default: str = "") -> str:
    """从纯字典配置里取字段（缺省值、None 都当空串）。"""
    val = (cfg or {}).get(field)
    if val is None:
        return default
    s = str(val).strip()
    return s or default


class _PluginUiContext:
    """给插件前端 API 用的极简上下文。

    只提供 _plugin_cfg / _resolve_image_config 需要的两个属性，不依赖设备
    是否在线、也不进工具循环。``plugin_configs`` 就放在这里，热更新后
    前端每次调用都会重新拉一遍 DB，所以这里每次构造都是最新的。
    """

    def __init__(self, plugin_configs: dict | None = None, device_id: str = ""):
        self.plugin_configs = plugin_configs or {}
        self.device_id = device_id
        self.channel = None
        self.user_config = None

    def get_plugin_config(self, plugin: str, key: str, default: str = "") -> str:
        from_res = self.plugin_configs.get(plugin) or {}
        val = from_res.get(key)
        if val is None or str(val).strip() == "":
            return default
        return str(val).strip()


async def _load_device_plugin_configs(device_id: str) -> dict:
    """读设备配置里的 plugin_configs（按 MAC / device_key / id 都能解析）。"""
    from src.infrastructure.db.repositories.device_repository import DeviceRepository

    repo = DeviceRepository()
    found = await repo.find_by_mac(device_id)
    if found is None:
        found = await repo.find_by_key(device_id)
    if found is None:
        return {}
    cfg = await repo.get_device_config(found[0]) or {}
    return dict(cfg.get("plugin_configs") or {})


def _is_online(tool_manager, device_id: str = "") -> bool:
    tm = _live_tool_manager(tool_manager, device_id)
    channel = getattr(tm, "channel", None)
    return channel is not None and getattr(channel, "connected", True)


async def _wait_online(tool_manager, device_id: str = "",
                       max_wait: float = ONLINE_WAIT):
    """等设备连回来，返回 (是否在线, 可用的 tool_manager)。"""
    t0 = time.monotonic()
    while True:
        tm = _live_tool_manager(tool_manager, device_id)
        channel = getattr(tm, "channel", None)
        if channel is not None and getattr(channel, "connected", True):
            waited = time.monotonic() - t0
            if waited > 1.0:
                logger.info(f"[picture_book] 设备重连成功，等了 {waited:.1f}s")
            return True, tm
        if time.monotonic() - t0 >= max_wait:
            return False, tm
        await asyncio.sleep(0.5)


async def _wait_idle(tool_manager, max_wait: float = IDLE_WAIT) -> None:
    """设备在说话/聆听时让一下路再推文件，最多等 max_wait 秒。"""
    fsm = getattr(tool_manager, "fsm", None)
    if fsm is None:
        return
    t0 = time.monotonic()
    while time.monotonic() - t0 < max_wait:
        try:
            if not fsm.is_busy():
                return
        except Exception:
            return
        await asyncio.sleep(0.2)


def _escaped_len(ch: str) -> int:
    """一个字符在 JSON 里占多少字节。中文转义成 \\uXXXX 是 6 字节。"""
    if ch in '"\\' or ch in "\n\r\t":
        return 2
    o = ord(ch)
    if o < 0x20:
        return 6
    if o < 0x80:
        return 1
    return 6


def _split_bytes(text: str, limit: int) -> list[str]:
    """按 JSON 转义后的字节数切块，不切断 UTF-8 字符。"""
    out, buf, size = [], [], 0
    for ch in text:
        b = _escaped_len(ch)
        if size + b > limit and buf:
            out.append("".join(buf))
            buf, size = [], 0
        buf.append(ch)
        size += b
    if buf:
        out.append("".join(buf))
    return out or [""]


async def _write_chunks(tool_manager, device_id: str, path: str,
                        content: str) -> tuple[bool, str]:
    """单次尝试：把内容分块写进设备。返回 (成功, 失败原因)。"""
    from src.use_cases.sdk.device import request_device_result

    ok, _tm = await _wait_online(tool_manager, device_id)
    if not ok:
        return False, "设备没连上"

    chunks = _split_bytes(content, SD_WRITE_MAX)
    for i, chunk in enumerate(chunks):
        payload = json.dumps(
            {"path": path, "content": chunk, "append": i > 0},
            ensure_ascii=False,
        )
        # 【必须走 device_state_result 这个回执通道】
        # 固件对 instruct 只回一条**空的** instruct_ack（{"type":"instruct_ack"}，
        # 没有 data）；sd_write 的真实结果由 sd_commands.c 的 reply_state() 以
        # command_id=device_state_result 发出。早先用 device_command_ack 等
        # instruct_ack，等到的永远是空串，就算写成功也会被判成"写入被拒绝"。
        tm = _live_tool_manager(tool_manager, device_id)
        result, status, detail = await request_device_result(
            tm, "sd_write", "_pending_device_state_future",
            timeout=15.0, data=payload,
        )
        if status != "ok":
            return False, f"设备没响应（{status}）{detail}".strip()
        if not str(result or "").startswith("sd_write=ok"):
            return False, f"写入被拒绝：{result}"
        if i + 1 < len(chunks):
            await asyncio.sleep(0.05)
    return True, ""


async def _sd_write(tool_manager, path: str, content: str,
                    device_id: str = "") -> tuple[bool, str]:
    """分块写到设备，断线自动重试整文件。返回 (成功, 失败原因)。"""
    await _wait_idle(tool_manager)
    last = "设备没连上"
    for attempt in range(WRITE_ATTEMPTS):
        ok, why = await _write_chunks(tool_manager, device_id, path, content)
        if ok:
            if attempt:
                logger.info(f"[picture_book] 第 {attempt + 1} 次写入成功: {path}")
            return True, ""
        last = why
        logger.warning(f"[picture_book] 写 {path} 失败（第 {attempt + 1} 次）: {why}")
        # 设备明确拒绝了（没空间 / 路径不合法）就别再重试：
        # 一本 10 块的书写满 SD 会白白来回 30 趟。
        if not (why.startswith("设备没响应") or "没连上" in why):
            return False, why
        if attempt + 1 < WRITE_ATTEMPTS:
            await asyncio.sleep(0.5)
    return False, last


def _image_data_url(rel_url: str) -> str:
    """把 /picture_book_images/xxx.jpg 读成 data URL（服务端本地转，不联网）。

    顺手再按设备屏幕尺度压一遍：新图本来就已是 240x240（会原样返回），
    但历史图/改过配置的大图也走这条路——一张 1024 的图 base64 后有 515K
    字符，得切 200 个分块写 SD，既慢又多占设备 PSRAM。
    """
    name = (rel_url or "").rstrip("/").rsplit("/", 1)[-1]
    if not name:
        raise FileNotFoundError("空图片路径")
    with open(os.path.join(_IMAGE_DIR, name), "rb") as f:
        raw = f.read()
    raw = _resize_jpeg_for_device(raw, DEVICE_IMAGE_MAX_SIDE)
    return "data:image/jpeg;base64," + base64.b64encode(raw).decode("ascii")


async def _write_page_images(tool_manager, device_id: str, book: dict,
                             slug: str) -> None:
    """把每页插画以 base64 data URL 写到设备 SD，播放时本地解码。

    为什么不在播放时下载：设备端 show_image 走 HTTP 得为每张图新建一条
    HTTPS 连接，内部 RAM 只剩十几 KB 时 TLS 握手越到后面越慢（现场串口：
    第 3 页开始卡、第 4 页极慢），而且下载和 TTS 的 WS 抢 CPU/内存，声音
    跟着欠载。落盘后翻页是纯本地解码（240x240 几十毫秒），既不占网络，
    也不会因为"越翻越慢"把整本书拖垮。

    单页失败不影响整本：那一页保留 HTTP URL 兜底。
    """
    stored = 0
    total = 0
    for idx, page in enumerate(book["pages"], start=1):
        rel = page.get("image_url") or ""
        if not rel:
            continue
        try:
            data_url = _image_data_url(rel)
        except OSError as e:
            logger.warning(f"[picture_book] 第 {idx} 页插画读取失败（HTTP 兜底）: {e}")
            continue
        dev_path = f"{BOOK_DIR}/{slug}_p{idx}.b64"
        ok, why = await _sd_write(tool_manager, dev_path, data_url, device_id)
        if not ok:
            logger.warning(f"[picture_book] 第 {idx} 页插画落盘失败（HTTP 兜底）: {why}")
            continue
        page["image_data_path"] = dev_path
        stored += 1
        total += len(data_url)
    if stored:
        logger.info(
            f"[picture_book] 插画已落盘 {stored} 页 / {total // 1024}KB"
            f"（播放期间不再下载）")


async def _start_playback(tool_manager, path: str,
                          device_id: str = "") -> tuple[bool, str]:
    """进游戏模式跑绘本脚本。这一路不限时长，且会自动退出并回桌面。

    这里用 device_command_ack 是对的：cmd_game_mode 只返回 ESP_OK，固件只补
    一条空的 instruct_ack（没有 device_state_result），等于"收到了"。
    """
    from src.use_cases.sdk.device import device_command_ack

    ok, tm = await _wait_online(tool_manager, device_id)
    if not ok:
        return False, "设备没连上"
    result, status, detail = await device_command_ack(
        tm, "game_mode", f"play:{path}", timeout=10.0)
    if status != "ok":
        return False, f"设备没响应（{status}）{detail}".strip()
    return True, ""


async def _wait_speaking_done(device_id: str, max_wait: float = 20.0,
                              grace: float = 0.5) -> None:
    """等这一轮 Agent 回复**真的播完**，再让绘本开口念第一页。

    为什么只看 session.tts_playing 不够（现场踩过）：
    "讲个故事"走的是**派发**——LLM 调 make_picture_book 后立刻把它转给
    绘本 AgentTask 在后台跑，而那句"故事交给绘本 Agent…"是随后才由
    pipeline 合成下发的。绘本这边 2 秒内就查到历史、开播了，此刻回复
    还没开口，tts_playing 是 False——等到的其实是"假安静"，于是两条 TTS
    又撞在一起。
    所以这里看的是**真实在跑的东西**：
      - session._current_pipeline 是否还在跑（这一轮 LLM/TTS 没结束）；
      - session._pending_out_audio_over（音频已下发、还没收到设备"播完了"回执）。
    不看 FSM：这一轮 pipeline 结束后 FSM 会停在 TTS 不回落（实测 audio_over
    之后 16 秒仍是 TTS），拿它当忙闲会白等到超时。
    另外要求"连续安静 0.5 秒"才放行（回复是在派发之后才下发的），最多等
    max_wait 秒，超时照常开播，别把整本书卡死。
    """
    from src.use_cases.session_fsm import SessionState

    session = fsm = None
    with contextlib.suppress(Exception):
        from src.use_cases._plugin_helpers import get_device_registry

        registry = get_device_registry()
        entry = registry.resolve(device_id) if registry else None
        if isinstance(entry, dict):
            session = entry.get("session")
            fsm = entry.get("fsm")
    if session is None and fsm is None:
        return

    t0 = time.monotonic()
    quiet_since = None
    announced = False
    while time.monotonic() - t0 < max_wait:
        # 只用"真的有人在说话"的信号，别看 FSM 的 TTS：
        # 这一轮的 pipeline 走完后 FSM 会一直停在 TTS 不回落（实测 audio_over
        # 之后 16 秒还是 TTS），拿它当忙闲会白等到超时。
        pending = bool(getattr(session, "_pending_out_audio_over", False))
        in_turn = getattr(session, "_current_pipeline", None) is not None
        st = None
        with contextlib.suppress(Exception):
            st = fsm.get() if fsm is not None else None
        busy = pending or in_turn or st == SessionState.LLM
        if busy:
            quiet_since = None
            if not announced:
                announced = True
                logger.info(f"[picture_book] Agent 回复还没播完"
                            f"（pipeline={in_turn} 等回执={pending} fsm={st}），"
                            f"先等它播完再念绘本")
        elif time.monotonic() - t0 >= grace:
            if quiet_since is None:
                quiet_since = time.monotonic()
            elif time.monotonic() - quiet_since >= 0.5:
                # 设备的 client_out_audio_over 比真正播完早 2.4~3.6 秒（现场串口
                # 对齐：服务端 16:45:33.35 收到回执，设备 16:45:37 才"播放结束"）
                # ——那是"WS 流被消费完"不是"I2S 播完"。这里补一段静默，等设备
                # 真的把喇叭放干净，第一页才不会插在回复的尾巴上。
                if announced:
                    await asyncio.sleep(3.0)
                logger.info(f"[picture_book] Agent 回复已播完，开始念绘本"
                            f"（等了 {time.monotonic() - t0:.1f}s）")
                return
        await asyncio.sleep(0.2)
    logger.info(f"[picture_book] 等了 {max_wait:.0f}s 仍有音频占用，"
                f"照常念绘本（避免整本书卡住）")


# ────────────────────────── 历史绘本 ──────────────────────────
#
# "想听绘本"先找历史：设备 SD 上的 /sdcard/books 就是书库，服务端不另存
# 索引——服务端重启/换机器都不影响，用户从网页上传的自制绘本（见上传接口）
# 也落在同一个目录，天然进历史。
#
# 每本书 = {slug}.lua（播放脚本）+ {slug}.json（书名/主题/页数）+ {slug}_pN.b64（插画）。
# 老版本生成的只有 .lua，标题从脚本第一行注释 "-- 绘本《xxx》" 里抠。

# 每台设备最多保留几本书。固件 sd_list 单次最多回 40 项，一本 4~6 页的书
# 要占 6~8 项，留 4 本才不会把列表顶爆（顶爆了老书会"看不见"，反而像丢了）。
HISTORY_KEEP = 4

# 一次最多看几本（读 .json 是逐本一次设备指令，别让"找本书"变成几十趟）
HISTORY_LIST_MAX = 6

# 用户明确要"新的"的说法：命中就不翻历史，直接重做。LLM 传 force_new 更准，
# 这里是模型没传时的兜底（用户原话里通常带这些词）。
_NEW_BOOK_HINTS = (
    "重新", "重做", "再生成", "再做一本", "再来一本", "再编", "新故事", "新的",
    "换个", "换一个", "换本", "另讲", "另一个", "不要这本", "别放这本",
)

_TITLE_RE = re.compile(r"^--\s*绘本《(.+?)》")

# 用户"没指定"的说法：这时按"最近做的那本"放，而不是当成一个新主题去匹配
_ANY_HINTS = ("随便", "都行", "你定", "你选", "听你的", "随你", "任意",
              "都可以", "啥都", "无所谓")


def _wants_new_book(topic: str) -> bool:
    t = topic or ""
    return any(h in t for h in _NEW_BOOK_HINTS)


def _topic_is_any(topic: str) -> bool:
    """主题是不是"随便来一本"（没指定）。"""
    if not _clean_text(topic):
        return True
    return any(h in (topic or "") for h in _ANY_HINTS)


def _clean_text(s: str) -> str:
    """去掉标点空白，只留字，用于主题匹配。"""
    return "".join(ch for ch in (s or "") if ch.isalnum())


def _match_score(topic: str, book: dict) -> int:
    """主题与历史书的匹配分。0 = 不相关。

    没有分词器，用"整串包含 + 双字词命中"两档：
    - "小熊" vs《小熊的蜂蜜罐》→ 整串包含，高分；
    - "讲个小熊的故事" vs 同上 → 双字词命中 小熊，及格分。
    """
    q = _clean_text(topic)
    if not q:
        return 0
    hay = _clean_text(f"{book.get('title', '')} {book.get('topic', '')}")
    if not hay:
        return 0
    if q in hay or hay in q:
        return 100 + min(len(q), len(hay))
    grams = {q[i:i + 2] for i in range(len(q) - 1)}
    hit = sum(1 for g in grams if g in hay)
    return hit * 2


def _pick_history_book(books: list[dict], topic: str) -> dict | None:
    """在历史里挑最贴合主题的一本。挑不到返回 None（调用方去生成新的）。"""
    if not books:
        return None
    best, best_score = None, 0
    for book in books:
        score = _match_score(topic, book)
        # books 已按时间倒序，同分保留先出现的（= 更新的那本）
        if score > best_score:
            best, best_score = book, score
    if best_score >= 2:
        return best
    # 没点名要什么（"讲个故事""随便来一本"）→ 放最近做的那本，别让用户白等一分钟
    if _topic_is_any(topic):
        return books[0]
    return None


async def _sd_list(tool_manager, device_id: str,
                   path: str) -> dict[str, tuple[bool, int]]:
    """列设备目录，返回 {名字: (是否目录, 字节数)}。失败返回空 dict。"""
    from src.use_cases.sdk.device import request_device_result

    ok, _tm = await _wait_online(tool_manager, device_id)
    if not ok:
        return {}
    tm = _live_tool_manager(tool_manager, device_id)
    result, status, detail = await request_device_result(
        tm, "sd_list", "_pending_device_state_future", timeout=8.0, data=path,
    )
    if status != "ok" or not str(result or "").startswith("sd_list=path="):
        logger.debug(f"[picture_book] 列目录失败 {path}: {status} {detail} {result}")
        return {}
    items: dict[str, tuple[bool, int]] = {}
    for part in str(result).split(";"):
        if not part.startswith("item="):
            continue
        fields = part[len("item="):].split("|")
        if len(fields) < 3:
            continue
        size = fields[2]
        items[fields[0]] = (fields[1] == "dir", int(size) if size.isdigit() else 0)
    return items


async def _sd_read(tool_manager, device_id: str, path: str) -> str | None:
    """读设备上的小文件（固件只回前 SD_READ_MAX 字节，够读书头注释/.json）。"""
    from src.use_cases.sdk.device import request_device_result

    ok, _tm = await _wait_online(tool_manager, device_id)
    if not ok:
        return None
    tm = _live_tool_manager(tool_manager, device_id)
    result, status, _detail = await request_device_result(
        tm, "sd_read", "_pending_device_state_future", timeout=8.0, data=path,
    )
    if status != "ok":
        return None
    text = str(result or "")
    if not text.startswith("sd_read=path="):
        return None
    marker = ";content="
    idx = text.find(marker)
    return text[idx + len(marker):] if idx >= 0 else None


async def _list_history(tool_manager, device_id: str) -> list[dict]:
    """把设备上的绘本列出来（新的在前）。"""
    items = await _sd_list(tool_manager, device_id, BOOK_DIR)
    if not items:
        return []
    slugs = sorted(
        {n[:-4] for n in items if n.endswith(".lua") and n.startswith("bk_")},
        reverse=True,
    )[:HISTORY_LIST_MAX]
    books: list[dict] = []
    for slug in slugs:
        meta: dict = {}
        if f"{slug}.json" in items:
            raw = await _sd_read(tool_manager, device_id, f"{BOOK_DIR}/{slug}.json")
            if raw:
                with contextlib.suppress(Exception):
                    loaded = json.loads(raw)
                    if isinstance(loaded, dict):
                        meta = loaded
        title = str(meta.get("title") or "").strip()
        if not title:
            # 老格式（没有 .json）：从脚本第一行注释里抠书名
            head = await _sd_read(tool_manager, device_id, f"{BOOK_DIR}/{slug}.lua") or ""
            m = _TITLE_RE.search(head.splitlines()[0]) if head else None
            # 早期故事模型偶尔把书名写成带引号的（"小熊的蜂蜜罐"），去掉壳
            title = (m.group(1) if m else "").strip().strip('"\'“”「」')
        books.append({
            "slug": slug,
            "path": f"{BOOK_DIR}/{slug}.lua",
            "title": title or slug,
            "topic": str(meta.get("topic") or ""),
            "page_count": int(meta.get("page_count") or 0),
            "created": str(meta.get("created") or ""),
            "arts": int(meta.get("arts") or 0),
            "source": str(meta.get("source") or ""),
            "has_images": f"{slug}_p1.b64" in items,
            "legacy": not meta,
        })
    return books


async def _save_book_meta(tool_manager, device_id: str, book: dict,
                          slug: str, source: str = "ai") -> None:
    """写 {slug}.json：历史列表靠它认出书名/主题，不用再读整份脚本。"""
    pages = book.get("pages") or []
    meta = {
        "title": book.get("title", ""),
        "topic": book.get("topic", ""),
        "page_count": len(pages),
        "arts": sum(1 for p in pages if p.get("image_data_path") or p.get("image_url")),
        "created": time.strftime("%Y-%m-%d %H:%M:%S"),
        "source": source,
    }
    ok, why = await _sd_write(
        tool_manager, f"{BOOK_DIR}/{slug}.json",
        json.dumps(meta, ensure_ascii=False), device_id)
    if not ok:
        logger.warning(f"[picture_book] 写书目清单失败（不影响播放）: {why}")


async def _sd_delete(tool_manager, device_id: str, path: str) -> str:
    """删设备上的一个文件，返回 ok / missing / error。

    固件对不存在的路径回 `sd_delete=error:not found`——清理场景下"本来就没有"
    也该算干净，但删除接口要报准数，所以这里把两者分开。
    """
    from src.use_cases.sdk.device import request_device_result

    tm = _live_tool_manager(tool_manager, device_id)
    result, status, _detail = await request_device_result(
        tm, "sd_delete", "_pending_device_state_future", timeout=8.0, data=path,
    )
    text = str(result or "")
    if status == "ok" and text.startswith("sd_delete=ok"):
        return "ok"
    if "not found" in text:
        return "missing"
    return "error"


async def _prune_history(tool_manager, device_id: str,
                         keep_slug: str = "") -> None:
    """只留最近 HISTORY_KEEP 本，顺带清掉没有 .lua 的孤儿插画。

    为什么不在播完就删插画：历史绘本要能重放，插画删了就只能退回 HTTP
    逐页下载（那正是卡顿/重启的老路）。空间靠"只留 4 本"控制。
    """
    items = await _sd_list(tool_manager, device_id, BOOK_DIR)
    if not items:
        return
    slugs = sorted({n[:-4] for n in items if n.endswith(".lua") and n.startswith("bk_")},
                   reverse=True)
    keep = set(slugs[:HISTORY_KEEP]) | ({keep_slug} if keep_slug else set())
    doomed: list[str] = []
    for name in items:
        m = re.match(r"^(bk_.+)_p\d+\.b64$", name)
        if m:
            if m.group(1) not in keep:
                doomed.append(name)
            continue
        if name.endswith(".lua") or name.endswith(".json"):
            if name.rsplit(".", 1)[0] not in keep:
                doomed.append(name)
    if not doomed:
        return
    deleted = 0
    for name in doomed:
        if await _sd_delete(tool_manager, device_id, f"{BOOK_DIR}/{name}") != "error":
            deleted += 1
    logger.info(f"[picture_book] 清理旧绘本 {deleted}/{len(doomed)} 个文件"
                f"（保留 {sorted(keep)}）")


# ────────────────────────── LLM ──────────────────────────


def _make_llm(tool_manager):
    """后台生成专用的 LLM 调用器，返回 (ask, close)。

    后台任务不能复用前台会话的插件网关：用户说完话 session 就结束了，
    再拿同一个 chat_id 去轮询会得到 "session not found"，然后插件进程被
    超时强杀，一次生成白烧一分钟（这是 agent_tasks 里记录过的现场事故）。
    优先用「绘本工坊插件配置的故事大模型」（直连 OpenAI 兼容接口），
    没配再回退设备自己配置的 Key，最后才回退插件网关。

    整个生成过程复用一个网关：一本 6 页的书要调 7 次模型，每次重新建连
    既慢又容易被限流。
    """
    gw = None
    gw_err = ""
    # 1) 插件自身配置的故事大模型（三项填齐才启用）
    _pc = _plugin_llm_config(tool_manager)
    if _pc:
        try:
            from src.interfaces.llm_gateways import OpenAILLMGateway
            # 不挂 tool_manager：纯文本生成，避免后台再触发工具循环
            gw = OpenAILLMGateway(
                config={
                    "api_key": _pc["api_key"],
                    "base_url": _pc["base_url"],
                    "model": _pc["model"],
                    "max_tokens": ASK_MAX_TOKENS,
                    "request_timeout": 120,
                },
                tool_manager=None,
            )
            logger.info(
                f"[picture_book] 使用插件配置的故事大模型: model={_pc['model']} "
                f"base_url={_pc['base_url']}")
        except Exception as e:
            gw = None
            gw_err = str(e)
            logger.warning(f"[picture_book] 插件故事大模型初始化失败: {e}")
    # 2) 设备当前配置的 LLM 凭据
    if gw is None:
        try:
            from src.use_cases.agent_tasks import _make_llm_gateway
            # 这里的 max_tokens 只是网关默认值，每次调用还会显式传（见 ask）
            gw = _make_llm_gateway(tool_manager, max_tokens=ASK_MAX_TOKENS)
        except Exception as e:             # 没配 Key / 没装 LLM 插件
            if not gw_err:
                gw_err = str(e)

    if gw is None:
        async def ask_fallback(prompt: str, system: str) -> str:
            from src.use_cases.sdk.services import llm_generate
            return await llm_generate(prompt, system_prompt=system,
                                      tool_manager=tool_manager)

        async def noop() -> None:
            return None

        if gw_err:
            logger.info(f"[picture_book] 直连 LLM 不可用（{gw_err}），改用插件网关")
        return ask_fallback, noop

    async def ask(prompt: str, system: str) -> str:
        msgs = [
            {"role": "system", "content": system},
            {"role": "user", "content": prompt},
        ]
        gen_ex = getattr(gw, "generate_ex", None)
        if gen_ex is None:
            # 老网关/插件网关只有 generate，拿不到 finish_reason
            return str(await gw.generate(msgs) or "")

        # 关思考是必须的：思考型模型（deepseek-v4-flash 这类）的 reasoning 和
        # content 共用 max_tokens，绘本这种"几百 token 就够"的小请求最容易被
        # 思考吃光，返回一个空串。现场（2026-12-14 22:59）：6 页里第 2/4/5 页
        # 报 "SVG 为空"，其余页正常 —— 典型的思考和正文抢预算。
        # 同一招在后台代码生成上把 88 秒/空结果变成了 9 秒/10508 字。
        resp = await gen_ex(msgs, no_thinking=True, max_tokens=ASK_MAX_TOKENS)
        text = str((resp or {}).get("content") or "").strip()
        if text:
            return text

        logger.warning(
            f"[picture_book] 模型返回空内容（finish_reason={(resp or {}).get('finish_reason')}，"
            f"思考 {(resp or {}).get('reasoning_tokens')} tokens），放大预算重试一次")
        # 只重试一次：有些服务对 thinking 参数静默忽略，关不关都一样，那就靠预算。
        # 不无限重试——绘本一本 7 次调用，每次都翻倍会把一分钟变成五分钟。
        resp2 = await gen_ex(msgs, max_tokens=ASK_MAX_TOKENS * 3)
        text2 = str((resp2 or {}).get("content") or "").strip()
        if text2:
            return text2
        logger.warning(f"[picture_book] 重试后仍为空"
                       f"（finish_reason={(resp2 or {}).get('finish_reason')}）")
        return ""

    async def close() -> None:
        aclose = getattr(gw, "aclose", None)
        if aclose:
            # 直连网关持有 HTTP 客户端，不关会在进程退出时刷
            # "Event loop is closed"；但收尾失败不该影响这次生成的结果
            with contextlib.suppress(Exception):
                await aclose()

    return ask, close


# ────────────────────────── 工具 ──────────────────────────


def _slug() -> str:
    return "bk_" + time.strftime("%m%d_%H%M%S")


@tool(cache=False)
async def make_picture_book(topic: str = "", pages: int = 6, age: int = 4,
                            force_new: bool = False, tool_manager=None) -> str:
    """给孩子讲一本会讲话的插画绘本：优先播设备里已有的，找不到才现做。

    用户说"讲个故事""给孩子讲绘本""我想看小熊的故事""有没有睡前故事"
    这类需求都用它，**不要**用文字直接念一段故事（那样屏幕是空的）。

    行为：**先在设备 SD 的绘本库里按主题找**，找到就直接播放（秒开，不用等）；
    找不到才现场生成。两个例外必须传 force_new=true：
      - 用户明确要新的："重新生成一个""给我编个新的""换一个""再做一个"；
      - 用户对正在放/刚放的那本不满意（"这个不好，换一个"）。
    只是"再讲一次""再听一遍"不算，仍然走历史。

    topic: 故事主题或主角。用户没说就用"一个温暖的小故事"；
           用户说"随便讲个"也传空字符串（= 播最近做的那本），不要反问。
    pages: 页数，默认 6。3~10 之间。只在需要新生成时生效。
    age: 目标年龄，默认 4。用户提到"我家三岁"就传 3。
    force_new: 是否强制重新生成（见上）。

    生成需要几十秒（要逐页画插画），调用后会立刻返回"已交给绘本 Agent"，
    做好后设备自动开始播放，不需要用户再点任何东西。
    """
    if tool_manager is None:
        return "绘本生成器缺少设备上下文，这次没法做。"

    channel = getattr(tool_manager, "channel", None)
    if channel is None or not getattr(channel, "connected", True):
        return "设备当前没连上，没法把绘本送过去。等设备联网后再说一次。"

    topic = (topic or "").strip()[:60]
    device_id_hint = getattr(tool_manager, "device_id", "") or ""

    # 意图兜底：模型没传 force_new，但用户原话里就是"重新来一个"。
    # 优先看用户原话（ToolManager.current_user_text，pipeline 每次对话都会写），
    # 因为模型会把"重新/新的"这类词从 topic 里裁掉（现场 05:20：
    # 用户说"重新给我生成一个小熊的绘本"，模型只传了 topic="小熊"）。
    if not force_new:
        user_said = ""
        with contextlib.suppress(Exception):
            # 只认 2 分钟内的原话：ToolManager 是长期对象，久以前的文本不能当本次意图
            if time.time() - float(getattr(tool_manager, "current_user_text_at", 0) or 0) < 120:
                user_said = str(getattr(tool_manager, "current_user_text", "") or "")
        if _wants_new_book(user_said) or _wants_new_book(topic):
            logger.info(f"[picture_book] 用户要新的（原话={user_said[:30]!r} "
                        f"topic={topic!r}），跳过历史")
            force_new = True

    # ── 先翻历史：找到就直接播，不用等生成 ──
    if not force_new:
        try:
            history = await _list_history(tool_manager, device_id_hint)
            hit = _pick_history_book(history, topic)
        except Exception as e:            # 翻历史失败不该挡住生成
            logger.warning(f"[picture_book] 读取历史绘本失败，改为新生成: {e}")
            hit = None
        if hit:
            logger.info(f"[picture_book] 命中历史绘本《{hit['title']}》"
                        f"({hit['slug']}, 老格式={hit['legacy']})")
            # 这是一次"单本播放"：别让上一轮的循环接着往下走
            await _clear_loop(tool_manager, device_id_hint)
            ok, why = await _start_playback(tool_manager, hit["path"], device_id_hint)
            if ok:
                pages_txt = f"共 {hit['page_count']} 页" if hit["page_count"] else "之前的书"
                logger.info(f"[picture_book] 历史绘本《{hit['title']}》{pages_txt} 开播")
                return (f"设备里已经有绘本《{hit['title']}》（{pages_txt}），"
                        f"已经直接开始播放了，不用重新生成。"
                        f"请用自然的话告诉用户：找到之前那本了，现在就放。"
                        f"如果用户想要的是没听过的新故事，让他说「重新生成一个」。")
            logger.warning(f"[picture_book] 历史绘本播放失败，改为新生成: {why}")

    try:
        pages = int(pages)
    except (TypeError, ValueError):
        pages = 6
    try:
        age = int(age)
    except (TypeError, ValueError):
        age = 4

    ask, close = _make_llm(tool_manager)

    # 构造图像生成器（用于绘本插画）
    image_gen = None
    try:
        from src.use_cases.image_generator import get_image_generator
        _img_gen = get_image_generator()
        # 图像生成配置：插件自身配置优先（插件「绘本工坊」页 → 生图模型），
        # 缺省回退设备 LLM 配置块里的 image_* → 全局 IMAGE_* 环境变量 →
        # 设备 LLM 对话凭据。线上环境 LLM_API_KEY 环境变量为空（Key 存在
        # 设备配置里），之前只读 settings.llm 导致 image_api_key 为空 →
        # 所有插画瞬间失败、绘本 4 秒结束。
        _device_llm_cfg = None
        _img_size = ""
        try:
            _device_llm_cfg, _img_size = _resolve_image_config(tool_manager)
        except Exception as e:
            logger.warning(f"[picture_book] 解析生图配置失败: {e}")
            _device_llm_cfg = None

        # 插件页填了生图 Key 却没填接口地址时，上面已经回退到默认地址，
        # 这里只把"到底用的什么"记下来，方便前端/日志对账。
        logger.info(
            f"[picture_book] 生图配置: model={_device_llm_cfg.get('image_model') or '(空)'} "
            f"base_url={_device_llm_cfg.get('image_base_url') or '(空)'} "
            f"key={'已配置' if _device_llm_cfg.get('image_api_key') else '缺失'} "
            f"size={_img_size or '(默认)'}")

        # 注意：book.generate_book 调 image_gen 时传的 device_llm_config 恒为
        # None，所以配置必须在这里闭包捕获——早先写成参数透传，插件页填的
        # 生图 Key 全被 image_generator 当成"没配"，一张图都出不来。
        # max_side 必须传：模型只能出 1024x1024（再小会被厂商拒绝），而设备
        # 是 240x240 屏，整帧解码 + LVGL 软件缩放会把音频拖到卡顿、第二三页
        # 就内存吃紧重启（详见 image_generator.DEVICE_IMAGE_MAX_SIDE 注释）。
        async def _gen_image(prompt: str, device_llm_config=None) -> tuple[str | None, str | None]:
            return await _img_gen.generate_and_save(
                prompt,
                device_llm_config=_device_llm_cfg,
                size=_img_size or None,
                max_side=DEVICE_IMAGE_MAX_SIDE,
            )
        image_gen = _gen_image
    except Exception as e:
        logger.info(f"[picture_book] 图像生成器不可用，绘本将降级为纯文字: {e}")

    try:
        book = await book_mod.generate_book(topic, pages, age, ask, image_gen=image_gen)
        book["topic"] = topic
    except ValueError as e:
        # 模型没按格式给故事：这是可预期的失败，说人话就好
        logger.warning(f"[picture_book] 故事生成失败: {e}")
        return f"故事没编出来（{e}）。换个主题再说一次，或者让我直接给你讲一段。"
    except Exception as e:
        logger.exception("[picture_book] 生成过程异常")
        return f"绘本没做成：{str(e)[:80]}。过一会再试一次。"
    finally:
        await close()

    # 取服务端基址，用于把图片相对路径拼成设备可直接访问的绝对 URL。
    # 优先级：SERVER_BASE_URL 环境变量 → 设备配置里的 server_url → 留空。
    # 必须拼成绝对 URL：设备端 show_image 收到相对路径时，若固件未实现
    # 服务器地址补全（或补全的地址不对），图片就下载不到 → 播放时不显示图。
    device_id = getattr(tool_manager, "device_id", "") or ""
    server_base = ""
    try:
        from src.infrastructure.config import get_settings
        _s = get_settings()
        server_base = getattr(_s, "server_base_url", "") or ""
    except Exception:
        pass
    if not server_base and device_id:
        # 兜底：从设备配置里取 server_url（设备连服务端时保存的地址）
        try:
            from src.infrastructure.db.repositories.device_repository import DeviceRepository
            repo = DeviceRepository()
            _found = await repo.find_by_mac(device_id)
            if _found is None:
                _found = await repo.find_by_key(device_id)
            if _found:
                _dev_cfg = await repo.get_device_config(_found[0]) or {}
                _srv = str(_dev_cfg.get("server_url") or "").strip()
                # server_url 可能是 ws:// / wss:// 协议，转成 http(s)
                if _srv:
                    if _srv.startswith("wss://"):
                        server_base = "https://" + _srv[len("wss://"):]
                    elif _srv.startswith("ws://"):
                        server_base = "http://" + _srv[len("ws://"):]
                    else:
                        server_base = _srv
                    server_base = server_base.rstrip("/")
        except Exception as e:
            logger.debug(f"[picture_book] 从设备配置取 server_url 失败: {e}")
    if server_base:
        logger.info(f"[picture_book] 服务端基址: {server_base}")
    else:
        logger.warning(
            "[picture_book] 未配置服务端基址（SERVER_BASE_URL / 设备 server_url），"
            "图片将下发相对路径，若设备端未实现补全则可能不显示插画")
    slug = _slug()
    # 插画先以 base64 落到设备 SD：播放时本地解码，翻页不联网。
    # 必须在写脚本之前完成——脚本里记的是这些文件的路径。
    await _write_page_images(tool_manager, device_id, book, slug)

    script = book_mod.build_script(book, server_base=server_base, slug=slug)
    total_chars = len(script)
    logger.info(f"[picture_book] 《{book['title']}》{len(book['pages'])} 页 "
                f"/ 脚本 {total_chars} 字符")

    # 目录先写一个 .keep 带出来：固件 sd_write 只建一级父目录，
    # 第一次用时 /sdcard/books 还不存在。
    await _sd_write(tool_manager, BOOK_DIR + "/.keep", "", device_id)

    path = f"{BOOK_DIR}/{slug}.lua"
    ok, why = await _sd_write(tool_manager, path, script, device_id)
    if not ok:
        logger.warning(f"[picture_book] 写脚本失败: {why}")
        if "没连上" in why or "timeout" in why:
            return (f"绘本已经编好了，但设备这会儿不在线，送不过去（{why[:40]}）。"
                    f"等设备连上以后再让我讲一次，我重新做一本。")
        return f"绘本做好了但存不进设备：{why[:60]}。可能是存储满了，清理一下再试。"

    # 书目清单 + 裁剪旧书：都在开播前做完，别在放音时抢 WS 通道
    await _save_book_meta(tool_manager, device_id, book, slug)
    await _prune_history(tool_manager, device_id, keep_slug=slug)

    # 新书是"单本播放"：放完就停在结束语，不要接上一轮的循环
    await _clear_loop(tool_manager, device_id)
    ok, why = await _start_playback(tool_manager, path, device_id)
    if not ok:
        logger.warning(f"[picture_book] 启动播放失败: {why}")
        return f"绘本已存到设备，但没能启动播放：{why[:60]}。让用户从桌面重新打开一次。"

    drawn = sum(1 for p in book["pages"] if p.get("image_url"))
    if drawn == 0:
        _err = next((p.get("art_error") for p in book["pages"] if p.get("art_error")), "")
        logger.warning(f"[picture_book] 全书 0 页插画（{_err}），纯文字版开播")
        return (f"绘本《{book['title']}》的文字部分已经做好并在设备上开始播放了，"
                f"共 {len(book['pages'])} 页，但插画没生成：{_err[:60]}。"
                f"请到「绘本工坊」页面的生图模型卡片里检查配置"
                f"（API Key / 接口地址 / 模型）。"
                f"告诉用户：故事已经开始放了，这一版暂时是纯文字绘本。")
    return (f"绘本《{book['title']}》已经做好并在设备上开始播放了，"
            f"共 {len(book['pages'])} 页，其中 {drawn} 页配了插画。"
            f"每一页会先念出来，再自动翻到下一页；孩子想快点翻可以按 A 键。"
            f"请用自然的话告诉用户：故事已经在里面了，现在就能听。")


@tool(cache=False)
async def stop_picture_book(tool_manager=None) -> str:
    """停止正在播放的绘本，回到桌面。用户说"停了""不听了""关掉故事"时调用。"""
    from src.use_cases.sdk.device import device_command_ack

    if tool_manager is None:
        return "没有设备上下文。"
    tm = _live_tool_manager(tool_manager)
    device_id = getattr(tm, "device_id", "") or ""
    # 先掐掉循环顺序：否则这本书放完，服务端还会接着下发下一本
    await _clear_loop(tm, device_id)
    result, status, detail = await device_command_ack(
        tm, "game_mode", "off", timeout=8.0)
    if status != "ok":
        return f"停止失败：设备没响应（{status}）{detail}".strip()
    return "已经停了，回到桌面了。"


# ────────────────── 循环播放：按书库顺序一本接一本 ──────────────────
#
# 顺序（放哪几本、现在第几本）落在**设备 SD** 上：/sdcard/books/_loop.json。
#
# 为什么不放服务端内存：一本书放完是设备脚本回来报的（picture_book_book_end），
# 而同一个设备在两个入口的标识写法不一样——网页 exec 接口传 MAC
# （1C:29:04:D7:A6:D2），Lua 脚本 ai.call 进来的是 bound_xxx。内存队列
# 以标识为 key，两边一对不上就"接不上下一本"（现场踩过：结束语走了
# "没有下一本"的分支）。改存设备文件后，谁读都是同一份顺序，服务重启、
# 插件热重载也不丢。
#
# 顺序 = _list_history 的顺序（最新在前），不随机不重排，用户能预期下一本。
LOOP_FILE = f"{BOOK_DIR}/_loop.json"

# 最近几本放完的情况，给网页「我的绘本库」排查用（不影响播放）
_BOOK_END_LOG: list[str] = []


async def _read_loop(tool_manager, device_id: str) -> dict | None:
    """读设备上的循环顺序，返回 {"slugs": [...], "idx": n}；没有/坏了返回 None。"""
    raw = await _sd_read(tool_manager, device_id, LOOP_FILE)
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    slugs = [str(s).strip() for s in (data.get("slugs") or [])
             if str(s).strip().startswith("bk_")]
    if not slugs:
        return None
    try:
        idx = int(data.get("idx") or 0)
    except (TypeError, ValueError):
        idx = 0
    return {"slugs": slugs, "idx": idx % len(slugs)}


async def _write_loop(tool_manager, device_id: str,
                      slugs: list[str], idx: int) -> bool:
    ok, why = await _sd_write(
        tool_manager, LOOP_FILE,
        json.dumps({"slugs": slugs[:HISTORY_LIST_MAX], "idx": idx}),
        device_id)
    if not ok:
        logger.warning(f"[picture_book] 写循环顺序失败: {why}")
    return ok


async def _clear_loop(tool_manager, device_id: str) -> None:
    """撤掉循环顺序：单本播放、用户喊停、循环切书失败时调用。"""
    with contextlib.suppress(Exception):
        await _sd_delete(tool_manager, device_id, LOOP_FILE)


@tool(cache=False)
async def picture_book_book_end(phase: str = "ask", tool_manager=None) -> str:
    """（绘本播放器内部用，LLM 不要调用）一本书放完时向服务端报到。

    phase="ask"：问还有没有下一本，返回 "next" 或 "stop"（决定结束语说什么）；
    phase="done"：结束语真的念完了，服务端开始放下一本。
    """
    device_id = getattr(tool_manager, "device_id", "") or ""
    if not device_id:
        return "stop"
    st = await _read_loop(tool_manager, device_id)
    line = (f"{time.strftime('%H:%M:%S')} phase={phase} dev={device_id} "
            f"loop={'yes' if st else 'no'} "
            f"idx={(st['idx'] if st else '-')} n={(len(st['slugs']) if st else 0)}")
    _BOOK_END_LOG.append(line)
    del _BOOK_END_LOG[:-6]
    logger.info(f"[picture_book] book_end {line}")

    # 只有一本不算循环（等于重复念同一本），别折腾
    if st is None or len(st["slugs"]) < 2:
        return "stop"
    if phase != "done":
        return "next"

    slugs = st["slugs"]
    nxt = (st["idx"] + 1) % len(slugs)
    await _write_loop(tool_manager, device_id, slugs, nxt)
    # 等这一页脚本退干净（done 之后脚本还要放一声音效、700ms 后 return）
    await asyncio.sleep(1.5)
    tm = _live_tool_manager(tool_manager, device_id)
    slug = slugs[nxt]
    # 一台设备刚放完一本时直接下发 play 会被固件收尾动作掐掉——现场：
    # play 之后 ~2.5s 设备回 `lua_result: error: stopped`，脚本等于没开。
    # 所以下发后盯着"新脚本有没有来要第一页的朗读"，没来就再下一次
    # （第二次下发在收尾之后，能正常起来，实测手工重放同样能起）。
    for attempt in (1, 2):
        before = _PAGE_CALLS
        ok, why = await _start_playback(tm, f"{BOOK_DIR}/{slug}.lua", device_id)
        if not ok:
            logger.warning(f"[picture_book] 循环播放切下一本失败: {why}")
            await _clear_loop(tm, device_id)
            return "stop"
        if await _wait_first_page(before, 6.0):
            logger.info(f"[picture_book] 循环播放：下一本 {slug}"
                        f"（第 {nxt + 1}/{len(slugs)} 本，第 {attempt} 次下发）")
            return "ok"
        logger.warning(f"[picture_book] 循环下一本 {slug} 没开起来（第 {attempt} 次），重试")
        await asyncio.sleep(1.0)
    await _clear_loop(tm, device_id)
    return "stop"


@tool(cache=False)
async def picture_book_loop(tool_manager=None) -> str:
    """按顺序循环播放设备里的绘本：一本读完接着下一本，最后一本之后回到开头。

    用户说"循环播放绘本""把绘本都放一遍""一直放绘本""连着讲"时调用。
    """
    if tool_manager is None:
        return "没有设备上下文。"
    tm = _live_tool_manager(tool_manager)
    device_id = getattr(tm, "device_id", "") or ""
    books = await _list_history(tm, device_id)
    if not books:
        return ("设备里还没有绘本，先用 make_picture_book 生成一本，"
                "之后再循环播放就有内容了。")
    slugs = [b["slug"] for b in books]
    if not await _write_loop(tm, device_id, slugs, 0):
        return "循环播放没能开始：设备上的书库清单写不进去。"
    ok, why = await _start_playback(tm, books[0]["path"], device_id)
    if not ok:
        await _clear_loop(tm, device_id)
        return f"循环播放没能开始：{why}"
    if len(slugs) < 2:
        logger.info(f"[picture_book] 循环播放只有 1 本《{books[0]['title']}》，放完就停")
        return (f"开始播放《{books[0]['title']}》。只有这一本，放完就停；"
                f"再做一本就能一本接一本地轮着放了。")
    logger.info(f"[picture_book] 开始循环播放 {len(slugs)} 本，从《{books[0]['title']}》开始")
    return (f"开始循环播放，一共 {len(slugs)} 本，从《{books[0]['title']}》开始，"
            f"按顺序接着放，最后一本之后回到第一本。")


# ────────────────── 逐页朗读（翻页等真播完） ──────────────────
#
# 为什么不用"按字数估时长"：TTS 一卡（网络抖动、设备忙），估算的等待就先
# 到期，画面翻到下一页而上一页还在念，用户看到的就是"声画不同步"。
# 设备其实会在**真正播完**时回一条 client_out_audio_over（带 tts_task_id），
# speak_direct(confirm_playback=True) 就是等这条回执才返回。
#
# 但 ai.tts 是 fire-and-forget，Lua 拿不到"播完了没"。所以绘本脚本改成
# 调这个工具：传 text 开始朗读，之后每 ~1.4s 问一次状态（期间 Lua 还能
# 轮询按键做"按 A 快进"），返回 "playing"/"done"/"failed"。

# device_id -> {"seq","event","status","task"}；只保留当前这一页，播完即弃
_PAGE_AUDIO: dict[str, dict] = {}
# 同一台设备的页间朗读串行：用户连按 A 快进时，新一页不能和上一页叠着念
_PAGE_LOCKS: dict[str, asyncio.Lock] = {}


def _page_lock(device_id: str) -> asyncio.Lock:
    lock = _PAGE_LOCKS.get(device_id)
    if lock is None:
        lock = asyncio.Lock()
        _PAGE_LOCKS[device_id] = lock
    return lock


# 每收到一次 page_audio 调用 +1：循环切书时用它判断"新脚本真的开播了"
# （脚本起来第一件事就是问第一页的朗读状态，没问就是没起来）
_PAGE_CALLS = 0


async def _wait_first_page(before: int, max_wait: float) -> bool:
    t0 = time.monotonic()
    while time.monotonic() - t0 < max_wait:
        if _PAGE_CALLS != before:
            return True
        await asyncio.sleep(0.3)
    return _PAGE_CALLS != before


async def _speak_page_audio(device_id: str, text: str, st: dict, seq: int) -> None:
    """后台朗读一页，真的播完（或确认不到回执）后置状态。

    注意别用 speak_direct(confirm_playback=True)：那条路会把会话的
    _pending_out_audio_over 打开，设备回 client_out_audio_over 后服务端会
    把 FSM 切 IDLE、甚至起下一轮 ASR（游戏模式下开麦）。真机现场
    （2026-12-17 05:30）：第一页播完后服务端这一串动作下去，第二页播到一半
    设备就掉线重启了。这里只挂一个旁路监听拿"播完了"这个事实，不碰会话状态。

    第一页特殊：它前面要等 Agent 回复播完，"紧接着"下发的这条音频偶尔会
    被设备吞掉（回执一直不来）。第一页是整本书的开头，静默跳过去用户会以为
    绘本没声音，所以等不到回执就再念一次（最多两遍）。
    """
    from src.use_cases._plugin_helpers import get_device_registry
    from src.use_cases.sdk.infrastructure import speak_to_device

    def _session():
        try:
            registry = get_device_registry()
            entry = registry.resolve(device_id) if registry else None
            if isinstance(entry, dict):
                return entry.get("session")
        except Exception:
            pass
        return None

    status = "failed"
    try:
        async with _page_lock(device_id):
            # 书的第一句要排在 Agent 回复之后：否则"找到那本了，现在就放"
            # 和第一页朗读同时下发，两条 TTS 抢喇叭（真机现场）
            if seq == 1:
                await _wait_speaking_done(device_id)
                if st.get("seq") != seq:
                    # 等回复的这十几秒里用户已经翻页/退出了，别再补念第一页
                    return
            tries = 2 if seq == 1 else 1
            for attempt in range(1, tries + 1):
                t_submit = time.monotonic()
                ok = await speak_to_device(device_id, text)
                if not ok:
                    status = "failed"
                    break
                session = _session()
                listeners = getattr(session, "audio_over_listeners", None) if session else None
                if listeners is None:
                    status = "done"
                    break
                event = asyncio.Event()

                def _on_over(ev=event) -> None:
                    ev.set()

                listeners.append(_on_over)
                played = False
                try:
                    # 文本越长播得越久；给足余量，超时算播完（别把整本书卡死）
                    deadline = 12.0 + len(text) * 0.5
                    await asyncio.wait_for(event.wait(), timeout=deadline)
                    played = True
                except asyncio.TimeoutError:
                    logger.warning(f"[picture_book] 第 {seq} 页没等到播放完成回执"
                                   f"（第 {attempt}/{tries} 次）")
                finally:
                    with contextlib.suppress(ValueError):
                        listeners.remove(_on_over)
                if played or attempt == tries:
                    # 回执比真正播完早（设备侧是"WS 流消费完"就上报，实测早
                    # 2.4~3.6 秒），再按字数兜一个最短播放时长，避免画面抢在
                    # 声音前面翻页。0.25s/字 ≈ 实测中文语速（22 字约 5 秒）。
                    floor_s = 0.6 + len(text) * 0.25
                    left = floor_s - (time.monotonic() - t_submit)
                    if left > 0:
                        await asyncio.sleep(left)
                    status = "done"
                    break
                # 没播出来：让设备把上一段收尾，再念一遍
                await asyncio.sleep(0.8)
    except Exception as e:
        logger.warning(f"[picture_book] 第 {seq} 页朗读失败: {e}")
    if st.get("seq") == seq:          # 期间用户翻页了就别覆盖新页的状态
        st["status"] = status
    st["event"].set()


@tool(cache=False)
async def picture_book_page_audio(seq: int = 0, text: str = "", wait_ms: int = 1400,
                                  tool_manager=None) -> str:
    """（绘本播放器内部用，LLM 不要调用）朗读一页并等设备真的播完。

    text 非空 = 开始念这一页；text 为空 = 只查状态。
    返回 "playing"（还在念）/ "done"（真播完了）/ "failed"（设备没回执）。
    """
    device_id = getattr(tool_manager, "device_id", "") or ""
    if not device_id:
        return "failed"
    global _PAGE_CALLS
    _PAGE_CALLS += 1
    try:
        seq = int(seq)
    except (TypeError, ValueError):
        seq = 0
    try:
        wait_ms = max(200, min(8000, int(wait_ms)))
    except (TypeError, ValueError):
        wait_ms = 1400
    text = (text or "").strip()

    st = _PAGE_AUDIO.get(device_id)
    if st is None:
        st = {"seq": -1, "event": asyncio.Event(), "status": "idle"}
        _PAGE_AUDIO[device_id] = st

    if text and seq != st.get("seq"):
        # 新的一页：重置状态再起朗读任务
        st["seq"] = seq
        st["status"] = "playing"
        st["event"] = asyncio.Event()
        from src.infrastructure.task_manager import background_task
        background_task(
            _speak_page_audio(device_id, text, st, seq),
            name=f"pb_page_audio_{seq}",
        )

    if st.get("seq") == seq and st.get("status") in ("done", "failed"):
        return st["status"]

    event = st["event"]
    try:
        await asyncio.wait_for(event.wait(), timeout=wait_ms / 1000)
    except asyncio.TimeoutError:
        return "playing"
    if st.get("seq") != seq:
        return "playing"
    return st.get("status", "playing")


# ────────────────────── 插件独立页面的前端 API ──────────────────────
#
# 绘本工坊有自己的页面（frontend/index.html，导航「我的插件 → 绘本工坊」），
# 不走设备设置的通用配置表单——生图要试、故事要试，表单填完才知道对不对。
# 这些方法由 exec 桥（POST /api/v1/plugins/picture_book/exec）调用。


_SECRET_MASK = "••••••••"
_SECRET_FIELDS = ("image_api_key", "llm_api_key")


def _public_cfg(cfg: dict) -> dict:
    """给前端看的配置：密钥不回传明文，只回"是否已设置"。

    前端提交时若字段值仍是掩码，视作"没改"，保留库里原值——否则保存一次
    就把 Key 抹成了 8 个圆点。
    """
    out = {}
    for k, v in (cfg or {}).items():
        out[k] = v
    for k in _SECRET_FIELDS:
        has = bool(str(out.get(k) or "").strip())
        out[k] = _SECRET_MASK if has else ""
        out[f"{k}_set"] = has
    return out


def _merge_secrets(new_cfg: dict, old_cfg: dict) -> dict:
    """掩码值视为"保持不变"。"""
    merged = dict(new_cfg or {})
    for k in _SECRET_FIELDS:
        if str(merged.get(k) or "").strip() in ("", _SECRET_MASK):
            if k in merged:
                # 明确传了空串 = 用户清空；传掩码 = 没改
                if str(merged.get(k) or "").strip() == _SECRET_MASK:
                    merged[k] = str(old_cfg.get(k) or "")
                else:
                    merged[k] = ""
    return merged


async def _api_get_config(mac: str) -> dict:
    """读取本设备的绘本工坊配置（密钥打码）。"""
    cfgs = await _load_device_plugin_configs(mac) if mac else {}
    mine = cfgs.get(PLUGIN_ID) or {}
    defaults = {"image_size": "1024x1024"}
    payload = _public_cfg({**defaults, **mine})
    # 顺带给前端一个"当前实际生效来源"的说明，省得用户猜为什么没配也能画
    payload["_effective"] = _describe_effective_source(mine)
    return payload


def _describe_effective_source(mine: dict) -> dict:
    """说明当前配置最终会落到哪里（插件配置 / 环境变量 / 设备对话模型）。"""
    from src.infrastructure.config import get_settings
    s = get_settings()
    has_plugin_key = bool(_plugin_cfg_of(mine, "image_api_key"))
    has_plugin_model = bool(_plugin_cfg_of(mine, "image_model"))
    env_key = bool(getattr(s.llm, "image_api_key", "") or "")
    env_model = bool(getattr(s.llm, "image_model", "") or "")
    return {
        "plugin_key": has_plugin_key,
        "plugin_model": has_plugin_model,
        "env_key": env_key,
        "env_model": env_model,
        # 设备对话模型的 Key 会在插件没配时兜底，但只对同厂商生图接口有意义
        "fallback_device_llm": not (has_plugin_key or env_key),
    }


async def _api_save_config(mac: str, config: dict = None) -> dict:
    """保存本设备的绘本工坊配置。

    和 PUT /devices/{id}/plugins/{name}/config 等价，但多做了两件事：
    掩码字段保留原值、保存后热重载在线会话（配置立即对下一次绘本生效）。
    """
    from src.infrastructure.db.repositories.device_repository import DeviceRepository
    from src.infrastructure.web import _hot_reload_device_config

    if not mac:
        raise ValueError("缺少设备 ID")
    declared = {"image_api_key", "image_base_url", "image_model", "image_size",
                "llm_api_key", "llm_base_url", "llm_model"}
    incoming = {k: v for k, v in (config or {}).items() if k in declared}

    repo = DeviceRepository()
    found = await repo.find_by_mac(mac)
    if found is None:
        found = await repo.find_by_key(mac)
    if found is None:
        raise ValueError(f"设备不存在: {mac}")
    real_id = found[0]

    device_cfg = await repo.get_device_config(real_id) or {}
    plugin_configs = dict(device_cfg.get("plugin_configs") or {})
    old = dict(plugin_configs.get(PLUGIN_ID) or {})

    cleaned = {}
    for k, v in incoming.items():
        cleaned[k] = "" if v is None else str(v).strip()
    # 接口地址末尾的斜杠统一去掉，避免拼出 //images/generations
    if cleaned.get("image_base_url"):
        cleaned["image_base_url"] = cleaned["image_base_url"].rstrip("/")
    if cleaned.get("llm_base_url"):
        cleaned["llm_base_url"] = cleaned["llm_base_url"].rstrip("/")
    # 低于生图模型最小面积要求的旧尺寸（512x512/768x768）保存时纠正
    if cleaned.get("image_size"):
        fixed_size = normalize_size(cleaned["image_size"])
        if fixed_size != cleaned["image_size"]:
            logger.warning(
                f"[picture_book] 插画尺寸 {cleaned['image_size']} 低于模型最小面积"
                f"要求，已改为 {fixed_size}")
            cleaned["image_size"] = fixed_size

    cleaned = _merge_secrets(cleaned, old)
    plugin_configs[PLUGIN_ID] = {**old, **cleaned}
    await repo.update_device_partial(real_id, {"plugin_configs": plugin_configs})

    try:
        _hot_reload_device_config(mac)
    except Exception as e:      # 设备没在线时热重载可能拿不到会话，不算失败
        logger.info(f"[picture_book] 配置已存库，热重载跳过: {e}")

    logger.info(
        f"[picture_book] 设备 {mac} 插件配置已更新: "
        f"{sorted(cleaned.keys())}（密钥{'有' if old.get('image_api_key') or cleaned.get('image_api_key') else '无'}）")
    saved = _public_cfg(plugin_configs[PLUGIN_ID])
    saved["_effective"] = _describe_effective_source(plugin_configs[PLUGIN_ID])
    return saved


async def _api_list_image_models() -> list:
    """常见 OpenAI 兼容生图模型清单（前端下拉提示用）。

    生图没有统一的服务发现接口，这里给的是主流可用的几款 + 各家的
    接口地址，用户点一下就填好，避免手抄 base_url 抄错。
    """
    return [
        {"label": "通义万相 wan2.2-t2i-flash", "model": "wan2.2-t2i-flash",
         "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
         "note": "便宜快速，适合绘本；阿里云百炼 Key"},
        {"label": "通义万相 wan2.2-t2i-plus", "model": "wan2.2-t2i-plus",
         "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
         "note": "质量更好，单价更高"},
        {"label": "火山 Seedream 4.0", "model": "doubao-seedream-4-0-250828",
         "base_url": "https://ark.cn-beijing.volces.com/api/v3",
         "note": "与设备对话模型同厂时可用同一个 Key"},
        {"label": "OpenAI gpt-image-1", "model": "gpt-image-1",
         "base_url": "https://api.openai.com/v1",
         "note": "需海外网络"},
        {"label": "OpenAI dall-e-3", "model": "dall-e-3",
         "base_url": "https://api.openai.com/v1",
         "note": "老模型，仅 1 张/次"},
    ]


async def _api_test_image(mac: str, prompt: str = "", config: dict = None) -> dict:
    """用当前配置试画一张（保存前就能验证 Key / 地址 / 模型对不对）。

    返回 {ok, url, error, model, base_url, elapsed}。图片落在服务端
    /picture_book_images 下，前端直接 <img> 显示——和真正绘本用的是同一条管线。
    """
    from src.use_cases.image_generator import get_image_generator

    t0 = time.monotonic()
    # 前端传的是"表单当前值"（可能含掩码），先和库里的真实值合并
    cfgs = await _load_device_plugin_configs(mac) if mac else {}
    stored = dict(cfgs.get(PLUGIN_ID) or {})
    form = {k: v for k, v in (config or {}).items()
            if k in {"image_api_key", "image_base_url", "image_model", "image_size"}}
    form = _merge_secrets(form, stored)

    ctx = _PluginUiContext({PLUGIN_ID: {**stored, **form}}, device_id=mac or "")
    img_cfg, size = _resolve_image_config(ctx)

    prompt = (prompt or "").strip() or (
        "一本儿童绘本的内页插画，一只戴红围巾的小熊坐在窗台上看雪，"
        "暖色台灯，扁平插画风，无文字")
    gen = get_image_generator()
    # 和正式绘本走同一条管线：出图后立刻缩到设备屏幕尺度，所见即设备所见
    url, err = await gen.generate_and_save(
        prompt, device_llm_config=img_cfg, size=size or None,
        max_side=DEVICE_IMAGE_MAX_SIDE)
    elapsed = round(time.monotonic() - t0, 1)
    return {
        "ok": bool(url),
        "url": url or "",
        "error": (err or "")[:300],
        "model": img_cfg.get("image_model") or "",
        "base_url": img_cfg.get("image_base_url") or "",
        "size": size or "1024x1024",
        "elapsed": elapsed,
    }


async def _api_test_story(mac: str) -> dict:
    """试编一段故事（不画图、不上设备），验证故事大模型配置是否可用。"""
    cfgs = await _load_device_plugin_configs(mac) if mac else {}
    stored = dict(cfgs.get(PLUGIN_ID) or {})
    ctx = _PluginUiContext({PLUGIN_ID: stored}, device_id=mac or "")
    t0 = time.monotonic()
    ask, close = _make_llm(ctx)
    try:
        raw = await ask(
            "写一个 2 页的儿童小故事，主角是一只小猫，每页一句话。"
            "严格返回 JSON：{\"title\":\"...\",\"pages\":[{\"text\":\"...\","
            "\"scene\":\"...\",\"bg\":16772011}]}",
            "你是儿童绘本作者，只输出 JSON，不要解释。")
        obj = book_mod._extract_json(raw) or {}
        pages = obj.get("pages") if isinstance(obj.get("pages"), list) else []
        return {
            "ok": bool(pages),
            "title": str(obj.get("title") or ""),
            "pages": pages[:3],
            "raw": "" if pages else str(raw)[:400],
            "elapsed": round(time.monotonic() - t0, 1),
        }
    finally:
        await close()


async def _api_get_limits() -> dict:
    """前端展示用的口径：页数范围、默认页数、推荐的尺寸选项。"""
    return {
        "pages_min": book_mod.PAGES_MIN,
        "pages_max": book_mod.PAGES_MAX,
        "pages_default": 6,
        "sizes": [
            {"label": "1024×1024（推荐）", "value": "1024x1024"},
            {"label": "1280×1280（高清，较慢）", "value": "1280x1280"},
        ],
    }


# ────────────────── 自制绘本：上传 / 列表 / 删除 / 播放 ──────────────────


def _tm_for_device(mac: str):
    """按 MAC 取在线设备的 tool_manager。返回 (tm, 错误信息)。"""
    from src.use_cases._plugin_helpers import get_device_registry

    registry = get_device_registry()
    entry = registry.resolve(mac) if registry else None
    if not isinstance(entry, dict):
        return None, "设备不在线：先让设备连上 WiFi 再操作"
    tm = entry.get("tool_manager")
    if tm is None:
        return None, "设备还没准备好，稍等几秒再试"
    return tm, ""


async def _api_list_books(mac: str) -> dict:
    """列出设备 SD 上的绘本（含自制上传的）。"""
    tm, err = _tm_for_device(mac)
    if tm is None:
        return {"online": False, "books": [], "message": err}
    device_id = getattr(tm, "device_id", "") or mac
    books = await _list_history(tm, device_id)
    return {
        "online": True,
        "books": books,
        "dir": BOOK_DIR,
        "keep": HISTORY_KEEP,
        "message": "" if books else "SD 卡里还没有绘本",
        "loop_log": list(_BOOK_END_LOG),
    }


async def _api_upload_book(mac: str, title: str = "", pages: list = None) -> dict:
    """把用户自己做的绘本（每页一张图 + 一段文字）写到设备 SD 并可直接播放。

    pages: [{"text": "...", "image": "data:image/jpeg;base64,..."}]
           图片可以没有（纯文字页）；服务端统一压到 240x240 再落盘。
    """
    tm, err = _tm_for_device(mac)
    if tm is None:
        return {"ok": False, "message": err}
    device_id = getattr(tm, "device_id", "") or mac

    title = (title or "").strip()[:40] or "我的绘本"
    pages = pages or []
    if not isinstance(pages, list) or not pages:
        return {"ok": False, "message": "至少要有 1 页"}
    if len(pages) > book_mod.PAGES_MAX:
        return {"ok": False, "message": f"最多 {book_mod.PAGES_MAX} 页"}

    slug = "bk_" + time.strftime("%m%d_%H%M%S")
    built: list[dict] = []
    for idx, raw in enumerate(pages, start=1):
        if not isinstance(raw, dict):
            continue
        text = str(raw.get("text") or "").strip()[:200]
        image = str(raw.get("image") or "")
        data_path = ""
        if image:
            b64 = image.split(",", 1)[1] if image.startswith("data:") else image
            try:
                jpeg = _resize_jpeg_for_device(base64.b64decode(b64), DEVICE_IMAGE_MAX_SIDE)
            except Exception as e:
                logger.warning(f"[picture_book] 上传第 {idx} 页图片解析失败: {e}")
                jpeg = b""
            if jpeg:
                path = f"{BOOK_DIR}/{slug}_p{idx}.b64"
                payload = "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")
                ok, why = await _sd_write(tm, path, payload, device_id)
                if ok:
                    data_path = path
                else:
                    logger.warning(f"[picture_book] 上传第 {idx} 页写 SD 失败: {why}")
        if not text and not data_path:
            continue
        built.append({"text": text, "bg": 0x101A2B, "image_url": "",
                      "image_data_path": data_path})

    if not built:
        return {"ok": False, "message": "没有可用的页（文字和图片都是空的）"}

    book = {"title": title, "pages": built, "topic": title}
    # 插画全部在 SD 上，server_base 留空即可（模板里 file 优先，url 只是兜底）
    script = book_mod.build_script(book, server_base="", slug=slug)
    ok, why = await _sd_write(tm, f"{BOOK_DIR}/{slug}.lua", script, device_id)
    if not ok:
        return {"ok": False, "message": f"写 SD 失败：{why[:60]}"}
    await _save_book_meta(tm, device_id, book, slug, source="upload")
    await _prune_history(tm, device_id, keep_slug=slug)
    return {"ok": True, "slug": slug, "title": title,
            "page_count": len(built), "message": f"已存到设备：{title}（{len(built)} 页）"}


async def _api_delete_book(mac: str, slug: str = "") -> dict:
    """删除 SD 上的一本绘本（脚本 + 书目 + 所有插画）。"""
    tm, err = _tm_for_device(mac)
    if tm is None:
        return {"ok": False, "message": err}
    device_id = getattr(tm, "device_id", "") or mac
    slug = (slug or "").strip()
    if not re.fullmatch(r"bk_[0-9A-Za-z_]+", slug):
        return {"ok": False, "message": "书名标识不合法"}

    items = await _sd_list(tm, device_id, BOOK_DIR)
    targets = [f"{slug}.lua", f"{slug}.json"]
    targets += [n for n in items if re.fullmatch(rf"{re.escape(slug)}_p\d+\.b64", n)]
    deleted = 0
    missing = 0
    for name in targets:
        st = await _sd_delete(tm, device_id, f"{BOOK_DIR}/{name}")
        if st == "ok":
            deleted += 1
        elif st == "missing":
            missing += 1
    logger.info(f"[picture_book] 删除绘本 {slug}: 删掉 {deleted} 个，"
                f"原本就没有 {missing} 个")
    if deleted == 0:
        return {"ok": False, "message": "没找到这本书（可能已经删了）"}
    return {"ok": True, "deleted": deleted, "slug": slug,
            "message": f"已删除 {slug}（{deleted} 个文件）"}


async def _api_play_book(mac: str, slug: str = "", loop: bool = False) -> dict:
    """播放 SD 上指定的一本绘本。loop=True 时按书库顺序接着放、放完回到开头。"""
    tm, err = _tm_for_device(mac)
    if tm is None:
        return {"ok": False, "message": err}
    device_id = getattr(tm, "device_id", "") or mac
    slug = (slug or "").strip()
    if not re.fullmatch(r"bk_[0-9A-Za-z_]+", slug):
        return {"ok": False, "message": "书名标识不合法"}

    if loop:
        books = await _list_history(tm, device_id)
        slugs = [b["slug"] for b in books]
        if slug not in slugs:
            slugs.insert(0, slug)
        # 顺序写进设备（_loop.json），脚本放完由 picture_book_book_end 接着放
        if not await _write_loop(tm, device_id, slugs, slugs.index(slug)):
            return {"ok": False, "message": "循环顺序写不进设备，稍后再试"}
        logger.info(f"[picture_book] 建循环顺序 设备={device_id} "
                    f"顺序={slugs} 起点={slug}")
    else:
        await _clear_loop(tm, device_id)

    ok, why = await _start_playback(tm, f"{BOOK_DIR}/{slug}.lua", device_id)
    if not ok:
        await _clear_loop(tm, device_id)
        return {"ok": False, "message": f"播放失败：{why}"}
    if loop:
        if len(slugs) < 2:
            return {"ok": True, "slug": slug, "loop": True,
                    "message": "开始播放（只有这一本，放完就停）"}
        return {"ok": True, "slug": slug, "loop": True,
                "message": f"开始循环播放（共 {len(slugs)} 本）"}
    return {"ok": True, "slug": slug, "message": "开始播放"}


frontend_api = {
    "get_config": _api_get_config,
    "save_config": _api_save_config,
    "list_image_models": _api_list_image_models,
    "test_image": _api_test_image,
    "test_story": _api_test_story,
    "get_limits": _api_get_limits,
    "list_books": _api_list_books,
    "upload_book": _api_upload_book,
    "delete_book": _api_delete_book,
    "play_book": _api_play_book,
}


# picture_book_page_audio / picture_book_book_end 是给播放脚本用 ai.call 调的：
# 它们要"当前这一页的 seq"、"这本放完了没"，模型不可能知道。docstring 已写明
# LLM 不要调用，靠描述约束即可。
TOOLS = [make_picture_book, stop_picture_book, picture_book_page_audio,
         picture_book_book_end, picture_book_loop]
