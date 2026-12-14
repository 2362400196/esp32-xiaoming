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
import contextlib
import json
import logging
import time

from src.plugins.picture_book import book as book_mod
from src.use_cases.tools_system import tool

logger = logging.getLogger(__name__)

# 单条 sd_write 报文的转义后字节预算。固件 WebSocket 接收缓冲 4KB，留出
# 指令外壳的余量后按 2600 切（app_factory 用的是 3000，这里更保守一点：
# 绘本脚本里中文多，转义成 \uXXXX 后膨胀明显）。
SD_WRITE_MAX = 2600

# 设备上的存放目录
BOOK_DIR = "/sdcard/books"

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


# ────────────────────────── LLM ──────────────────────────


def _make_llm(tool_manager):
    """后台生成专用的 LLM 调用器，返回 (ask, close)。

    后台任务不能复用前台会话的插件网关：用户说完话 session 就结束了，
    再拿同一个 chat_id 去轮询会得到 "session not found"，然后插件进程被
    超时强杀，一次生成白烧一分钟（这是 agent_tasks 里记录过的现场事故）。
    优先直连设备自己配置的 Key，没有 Key 才回退插件网关。

    整个生成过程复用一个网关：一本 6 页的书要调 7 次模型，每次重新建连
    既慢又容易被限流。
    """
    gw = None
    gw_err = ""
    try:
        from src.use_cases.agent_tasks import _make_llm_gateway
        # 这里的 max_tokens 只是网关默认值，每次调用还会显式传（见 ask）
        gw = _make_llm_gateway(tool_manager, max_tokens=ASK_MAX_TOKENS)
    except Exception as e:             # 没配 Key / 没装 LLM 插件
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
                            tool_manager=None) -> str:
    """给孩子现场做一本会讲话的插画绘本，做好后立刻在设备屏幕上一页页播放。

    用户说"讲个故事""给孩子讲绘本""我想看小熊的故事""有没有睡前故事"
    这类需求都用它，**不要**用文字直接念一段故事（那样屏幕是空的）。

    topic: 故事主题或主角。用户没说就用"一个温暖的小故事"；
           用户说"随便讲个"也传空字符串，不要反问。
    pages: 页数，默认 6。3~10 之间。
    age: 目标年龄，默认 4。用户提到"我家三岁"就传 3。

    生成需要几十秒（要逐页画插画），调用后会立刻返回"已交给绘本 Agent"，
    做好后设备自动开始播放，不需要用户再点任何东西。
    """
    if tool_manager is None:
        return "绘本生成器缺少设备上下文，这次没法做。"

    channel = getattr(tool_manager, "channel", None)
    if channel is None or not getattr(channel, "connected", True):
        return "设备当前没连上，没法把绘本送过去。等设备联网后再说一次。"

    topic = (topic or "").strip()[:60]
    try:
        pages = int(pages)
    except (TypeError, ValueError):
        pages = 6
    try:
        age = int(age)
    except (TypeError, ValueError):
        age = 4

    ask, close = _make_llm(tool_manager)
    try:
        book = await book_mod.generate_book(topic, pages, age, ask)
    except ValueError as e:
        # 模型没按格式给故事：这是可预期的失败，说人话就好
        logger.warning(f"[picture_book] 故事生成失败: {e}")
        return f"故事没编出来（{e}）。换个主题再说一次，或者让我直接给你讲一段。"
    except Exception as e:
        logger.exception("[picture_book] 生成过程异常")
        return f"绘本没做成：{str(e)[:80]}。过一会再试一次。"
    finally:
        await close()

    script = book_mod.build_script(book)
    total_chars = len(script)
    logger.info(f"[picture_book] 《{book['title']}》{len(book['pages'])} 页 "
                f"/ 脚本 {total_chars} 字符")

    # 目录先写一个 .keep 带出来：固件 sd_write 只建一级父目录，
    # 第一次用时 /sdcard/books 还不存在。
    device_id = getattr(tool_manager, "device_id", "") or ""
    await _sd_write(tool_manager, BOOK_DIR + "/.keep", "", device_id)

    path = f"{BOOK_DIR}/{_slug()}.lua"
    ok, why = await _sd_write(tool_manager, path, script, device_id)
    if not ok:
        logger.warning(f"[picture_book] 写脚本失败: {why}")
        if "没连上" in why or "timeout" in why:
            return (f"绘本已经编好了，但设备这会儿不在线，送不过去（{why[:40]}）。"
                    f"等设备连上以后再让我讲一次，我重新做一本。")
        return f"绘本做好了但存不进设备：{why[:60]}。可能是存储满了，清理一下再试。"

    ok, why = await _start_playback(tool_manager, path, device_id)
    if not ok:
        logger.warning(f"[picture_book] 启动播放失败: {why}")
        return f"绘本已存到设备，但没能启动播放：{why[:60]}。让用户从桌面重新打开一次。"

    drawn = sum(1 for p in book["pages"] if p.get("art"))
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
    result, status, detail = await device_command_ack(
        tm, "game_mode", "off", timeout=8.0)
    if status != "ok":
        return f"停止失败：设备没响应（{status}）{detail}".strip()
    return "已经停了，回到桌面了。"


TOOLS = [make_picture_book, stop_picture_book]
