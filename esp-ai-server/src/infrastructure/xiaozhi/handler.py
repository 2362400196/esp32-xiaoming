"""小智 AI WebSocket 会话处理器。

复用现有 :class:`WebSocketSessionHandler` 的初始化（网关 / Session / 工具 / 注册），
只替换两处协议相关逻辑：

- 通道：使用 :class:`XiaozhiChannel` 把小智协议与现有会话协议互转；
- 消息循环：处理小智的 ``hello`` / ``listen`` / ``abort`` / ``mcp`` 与 Opus 二进制帧。

设备上行 Opus → 解码为 16k PCM → ``session.queue_audio`` → 现有 ASR 链路；
ASR 结束（``listen stop``）→ 复用 ``on_vad_end`` 触发 LLM/TTS 流水线；
TTS 音频由通道编码为 Opus 下发，播完后 ``tts stop`` 让设备回到聆听。
"""
from __future__ import annotations

import asyncio
import json
import uuid

from src.domain.entities import SessionState
from src.infrastructure.logging import get_logger
from src.infrastructure.task_manager import background_task
from src.interfaces.ws_session_handler import WebSocketSessionHandler

from .channel import XiaozhiChannel
from .codec import OpusDecoder, is_available
from .protocol import (
    HelloInfo,
    build_hello,
    mcp_error,
    mcp_result,
    msg_mcp,
    parse_hello,
    unpack_audio_frame,
)

logger = get_logger(__name__)


class XiaozhiSessionHandler(WebSocketSessionHandler):
    """单个小智设备连接的完整生命周期。"""

    def __init__(self, websocket, device_key, device_mac, device_firmware_version, trace_id, device_bin_id="") -> None:
        super().__init__(
            websocket, device_key, device_mac, device_firmware_version, trace_id, device_bin_id
        )
        # 小智设备固定 16k 单声道 Opus；TTS 也按 16k PCM 合成
        self.spk_sample_rate = 16000
        self.tts_audio_format = "pcm"
        self.hello: HelloInfo | None = None
        self._decoder: OpusDecoder | None = None
        try:
            self._decoder = OpusDecoder()
        except Exception as e:  # noqa: BLE001 - 编解码不可用时仍允许连接，但语音功能会降级
            logger.error(f"[Xiaozhi] Opus 解码器初始化失败: {e}")

    # ─────────────────────────── 通道 ───────────────────────────

    def _make_channel(self) -> XiaozhiChannel:
        channel = XiaozhiChannel(on_playback_end=self._on_playback_end)
        channel._decoder = self._decoder
        return channel

    def _on_playback_end(self) -> None:
        """设备侧播放结束：放行 ``_on_tts_complete`` 进入下一轮。"""
        session = self.session
        if session is None:
            return
        try:
            session.tts_playback_done.set()
            session._pending_out_audio_over = False
        except Exception as e:
            logger.debug(f"[Xiaozhi] 设置播放结束事件异常: {e}")
        # 复用现有播放完成路径需要把 tts_playing 复位
        background_task(session.set_tts_playing(False), name="xiao_tts_playing_off")

    # ─────────────────────────── 主循环 ───────────────────────────

    async def run(self) -> None:
        session = self.session
        websocket = self.websocket

        while not session._closed:
            try:
                message = await websocket.receive()
                if isinstance(message, dict):
                    msg_type = message.get("type", "")
                    if msg_type in ("websocket.disconnect", "websocket.close"):
                        logger.info(f"[Xiaozhi] 设备断开: {msg_type}")
                        break
                    if "text" in message:
                        await self._handle_text(message["text"])
                    elif "bytes" in message and message["bytes"]:
                        await self._handle_binary(message["bytes"])
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"[Xiaozhi] 消息循环异常: {e}")
                break

    async def _handle_text(self, raw: str) -> None:
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            logger.debug(f"[Xiaozhi] 忽略非法 JSON: {raw[:120]}")
            return
        if not isinstance(data, dict):
            return

        msg_type = data.get("type", "")
        if msg_type == "hello":
            await self._handle_hello(data)
        elif msg_type == "listen":
            await self._handle_listen(data)
        elif msg_type == "abort":
            await self._handle_abort(data)
        elif msg_type == "mcp":
            await self._handle_mcp(data)
        elif msg_type == "ping":
            self.channel.send_raw_json_nowait({"type": "pong"})
        elif msg_type in ("pong", "detect"):
            return
        else:
            logger.debug(f"[Xiaozhi] 未处理消息: {msg_type}")

    async def _handle_hello(self, data: dict) -> None:
        info = parse_hello(data)
        self.hello = info
        if isinstance(self.channel, XiaozhiChannel):
            self.channel.version = info.version
        logger.info(
            f"[Xiaozhi] hello: version={info.version}, audio={info.audio_format}/"
            f"{info.sample_rate}Hz/{info.channels}ch/{info.frame_duration}ms, "
            f"features={info.features}"
        )
        if info.sample_rate != 16000 or info.channels != 1:
            logger.warning(
                f"[Xiaozhi] 设备音频参数为 {info.sample_rate}Hz/{info.channels}ch，"
                "服务端按 16k 单声道处理，可能出现识别异常"
            )
        session_id = self.session.session_id if self.session else str(uuid.uuid4())[:8]
        await self.channel.send_raw_json(
            build_hello(session_id, sample_rate=16000, frame_duration=60)
        )

    async def _handle_listen(self, data: dict) -> None:
        state = data.get("state")
        mode = data.get("mode") or "auto"
        if state == "start":
            logger.info(f"[Xiaozhi] listen start (mode={mode})")
            # 播放中收到 start = 设备侧打断，先停掉当前播报
            if self.session is not None and self.session.tts_playing:
                await self.session.interrupt()
            await self._start_listening_now()
        elif state == "stop":
            logger.info("[Xiaozhi] listen stop")
            if self.session is not None and not self.session.runtime.asr_processed:
                background_task(self.on_vad_end(), name="xiao_on_vad_end")
        elif state == "detect":
            logger.info("[Xiaozhi] 检测到唤醒词")
            if self.session is not None and self.fsm.get() != SessionState.IDLE:
                await self.session.interrupt()

    async def _handle_abort(self, data: dict) -> None:
        reason = data.get("reason") or ""
        logger.info(f"[Xiaozhi] abort (reason={reason})")
        if self.session is None:
            return
        self.channel.clear_queue()
        # 先把状态机切到 IDLE，避免 interrupt() 触发的 _on_tts_complete 又启动一轮 ASR
        try:
            await self.fsm.set(SessionState.IDLE)
        except Exception as e:
            logger.debug(f"[Xiaozhi] 重置状态机异常: {e}")
        await self.session.interrupt()

    async def _start_listening_now(self) -> None:
        """立刻开始接收上行音频（不等 pre_connect，避免开头丢字）。"""
        session = self.session
        if session is None:
            return
        if session.runtime.asr_task is not None and not session.runtime.asr_task.done():
            return
        if self.fsm.get() == SessionState.ASR and session.runtime.audio_queue is not None:
            return
        if self.asr_client is None:
            logger.warning("[Xiaozhi] 未配置 ASR 网关，无法识别语音")
            return
        await self.fsm.set(SessionState.ASR)
        self._start_asr_session()
        # 让出事件循环，确保 ASR 任务与音频队列就绪
        await asyncio.sleep(0)

    async def _handle_mcp(self, data: dict) -> None:
        payload = data.get("payload")
        if not isinstance(payload, dict):
            return
        request_id = payload.get("id")
        method = payload.get("method")
        if method is None and "result" in payload:
            return
        if method == "initialize":
            result = {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "esp-ai-server", "version": "1.0.0"},
            }
        elif method in ("tools/list", "resources/list", "prompts/list"):
            result = {"tools": [], "resources": [], "prompts": []}
        elif method == "notifications/initialized":
            return
        else:
            await self.channel.send_raw_json(
                msg_mcp(mcp_error(request_id, -32601, f"Method not found: {method}"))
            )
            return
        await self.channel.send_raw_json(msg_mcp(mcp_result(request_id, result)))

    async def _handle_binary(self, data: bytes) -> None:
        session = self.session
        if session is None or self._decoder is None:
            return
        version = getattr(self.channel, "version", 1)
        opus = unpack_audio_frame(version, data)
        if not opus:
            return
        pcm = self._decoder.decode(opus)
        if not pcm:
            return
        if session.can_queue_audio():
            await session.queue_audio(pcm)

    # ─────────────────────────── 生命周期 ───────────────────────────

    async def cleanup(self) -> None:
        if self._decoder is not None:
            self._decoder.close()
            self._decoder = None
        await super().cleanup()


def ensure_opus_available() -> bool:
    """连接前快速检查编解码依赖是否就绪。"""
    return is_available()
