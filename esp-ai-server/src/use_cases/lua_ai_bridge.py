"""设备 Lua ai 模块的服务端桥。

固件 Lua 脚本通过 `ai.tts/ai.ask/ai.call/ai.listen` 发起 WS 指令
`lua_ai_request`（flat 字段：req_id / op / text / system_prompt / params / timeout），
由 ws_session messages.py 分发到这里：

- op=tts    : 复用 speaker 播报通路（TTS 合成 → 正常音频下行/打断/播放完成回报）
- op=ask    : 用当前设备的 LLM 网关做一次非流式补全，文本原样回传
- op=tool   : 调用服务端插件工具（与 LLM 使用同一套 ToolManager：权限/校验/熔断/缓存
              全部生效），params 为 JSON 对象，结果文本回传（最长 3500 字节）
- op=listen : 设备听写——复用整套 ASR 会话（_start_next_asr 下发 iat_start 开麦，
              设备上行音频进流式 ASR），VAD 断句后由 asr.py 的 lua_listen 分支把
              识别文本经 lua_ai_response 回给 Lua；watchdog 覆盖"没人说话"兜底

应答统一为 `lua_ai_response` 指令（req_id / ok / text / error），
设备端 lua_module_ai.c 按 req_id 配对唤醒阻塞中的脚本。
"""

from __future__ import annotations

import asyncio

from src.infrastructure.logging import get_logger

logger = get_logger(__name__)

_ASK_TIMEOUT_S = 25.0   # LLM 非流式补全上限；设备端默认等 15s，服务端略长避免设备先超时
_TOOL_TIMEOUT_S = 30.0  # 插件工具调用上限
_LISTEN_MAX_S = 35.0    # 听写等待上限（设备端最长 30s + 缓冲）
_LISTEN_TAIL_S = 8.0    # 听写超时兜底：设备超时之后再等一段，处理服务端收尾
_RESP_TEXT_MAX = 3500   # 设备端响应缓冲 4096 字节，留余量


async def handle_lua_ai_request(handler, req: dict) -> None:
    """处理设备 Lua 发起的 ai 请求。

    Args:
        handler: ws_session 会话处理器（WebSocketSessionHandler，含 channel /
                 device_key / device_mac / llm_processor / tool_mgr / fsm 等）。
        req:     设备上报的原始 JSON（顶层含 op / req_id / text / system_prompt / params）。
    """
    channel = handler.channel
    device_id = handler.device_key or handler.device_mac
    op = str(req.get("op") or "").strip().lower()
    req_id = req.get("req_id")
    text = str(req.get("text") or "").strip()

    async def reply(ok: bool, payload: str = "") -> None:
        try:
            await channel.send_json({
                "type": "instruct",
                "command_id": "lua_ai_response",
                "req_id": req_id,
                "ok": bool(ok),
                **({"text": payload} if ok else {"error": payload}),
            })
        except Exception as e:
            logger.warning(f"[LuaAI] 响应下发失败 req_id={req_id}: {e}")

    if op == "tts":
        if not text:
            await reply(False, "empty text")
            return
        from src.use_cases.sdk.infrastructure import speak_to_device
        logger.info(f"[LuaAI] 设备 {device_id} 请求播报: {text[:50]}")
        # 同一条设备连接上的 ai.tts 串行执行：绘本连翻页/小游戏连触发时，
        # 三次请求会同时开三条 TTS 流，音频交错下发会把设备的 WS 连接顶掉
        # （真机实测：三页 TTS 同时开始的那一瞬间掉线重连）。排队播不影响
        # 正常节奏——脚本按字数估算等待时长，正常情况下队列里最多一条。
        lock = getattr(handler, "_lua_tts_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            try:
                handler._lua_tts_lock = lock
            except AttributeError:
                pass
        async with lock:
            ok = await speak_to_device(device_id, text)
        if not ok:
            logger.warning(f"[LuaAI] 设备 {device_id} 播报提交失败")
        await reply(bool(ok), "" if ok else "speak failed")
        return

    if op == "ask":
        if not text:
            await reply(False, "empty text")
            return
        llm = getattr(handler, "llm_processor", None)
        if llm is None:
            await reply(False, "llm not configured")
            return
        messages = [{"role": "user", "content": text}]
        system_prompt = str(req.get("system_prompt") or "").strip()
        if system_prompt:
            messages.insert(0, {"role": "system", "content": system_prompt})
        logger.info(f"[LuaAI] 设备 {device_id} 请求 LLM: {text[:50]}")
        try:
            answer = await asyncio.wait_for(
                llm.generate(messages), timeout=_ASK_TIMEOUT_S
            )
        except asyncio.TimeoutError:
            await reply(False, "llm timeout")
            return
        except Exception as e:
            logger.warning(f"[LuaAI] 设备 {device_id} LLM 调用失败: {e}")
            await reply(False, f"llm error: {e}")
            return
        await reply(True, str(answer or ""))
        return

    if op == "tool":
        # text 字段复用为工具名；params 为 JSON 对象（设备端 Lua table 转来）
        if not text:
            await reply(False, "missing tool name")
            return
        tool_mgr = getattr(handler, "tool_mgr", None)
        if tool_mgr is None:
            await reply(False, "tool manager not ready")
            return
        params = req.get("params")
        if not isinstance(params, dict):
            params = {}
        logger.info(f"[LuaAI] 设备 {device_id} 调用工具 {text} params={list(params.keys())}")
        try:
            result = await asyncio.wait_for(
                tool_mgr.call_tool(text, params), timeout=_TOOL_TIMEOUT_S
            )
        except asyncio.TimeoutError:
            await reply(False, "tool timeout")
            return
        except Exception as e:
            logger.warning(f"[LuaAI] 设备 {device_id} 工具 {text} 调用失败: {e}")
            await reply(False, f"tool error: {e}")
            return
        result = str(result or "")
        if len(result) > _RESP_TEXT_MAX:
            result = result[:_RESP_TEXT_MAX] + "…(已截断)"
        await reply(True, result)
        return

    if op == "listen":
        from src.domain.entities import SessionState
        fsm = getattr(handler, "fsm", None)
        if fsm is None or fsm.get() != SessionState.IDLE:
            await reply(False, "device busy")
            return
        if getattr(handler, "asr_client", None) is None:
            await reply(False, "asr not configured")
            return
        # 设备端最长等 30s；服务端再放宽一点，让设备几乎总是先超时
        try:
            timeout_s = min(max(float(req.get("timeout") or 0) / 1000.0, 0.0), 30.0)
        except (TypeError, ValueError):
            timeout_s = 12.0
        wait_s = min((timeout_s if timeout_s > 0 else 12.0) + _LISTEN_TAIL_S, _LISTEN_MAX_S)
        logger.info(f"[LuaAI] 设备 {device_id} 请求听写 (wait {wait_s:.1f}s)")
        # 标记听写模式：on_vad_end 拦截识别结果回给 Lua，不走 LLM/TTS
        handler.lua_listen_mode = {"req_id": req_id, "event": asyncio.Event()}
        try:
            await handler._start_next_asr()
        except Exception as e:
            handler.lua_listen_mode = None
            logger.warning(f"[LuaAI] 设备 {device_id} 听写 ASR 启动失败: {e}")
            await reply(False, f"asr start failed: {e}")
            return
        try:
            await asyncio.wait_for(handler.lua_listen_mode["event"].wait(), timeout=wait_s)
            # 事件已触发：on_vad_end 分支已回执，这里无事可做
        except asyncio.TimeoutError:
            mode = getattr(handler, "lua_listen_mode", None)
            if mode is not None and not mode["event"].is_set():
                handler.lua_listen_mode = None
                logger.info(f"[LuaAI] 设备 {device_id} 听写超时，收尾会话")
                try:
                    session = handler.session
                    session.runtime.asr_processed = True
                    await session.drain_asr()
                    await session.send_session_end()
                except Exception as e:
                    logger.warning(f"[LuaAI] 听写超时收尾失败: {e}")
                await reply(False, "listen timeout")
        return

    await reply(False, f"unknown op: {op or '(none)'}")
