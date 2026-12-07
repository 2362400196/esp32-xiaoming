"""小智 AI 通道：把现有会话协议翻译成小智协议。

复用 :class:`WSChannel` 的双优先级队列与发送循环，只在收发两侧做协议转换：

下行（服务端 → 设备）
- 现有 ``instruct/on_iat_cb`` → ``stt``
- 现有 ``instruct/on_llm_cb`` → ``llm``（字幕/文本）
- 现有 ``emotion`` → ``llm.emotion``（中文情绪映射为固件认识的情绪名）
- 现有 ``session_status/tts_chunk_start`` → ``tts start``
- 现有 TTS 音频帧（4 字节会话 ID + 2 字节状态 + 音频）→ 去掉帧头、PCM 切 60ms 帧、
  Opus 编码后按 hello 协商的版本封装为二进制下发
- 现有 TTS 结束帧（``02``/``03``）→ 延时等待设备播放完再发 ``tts stop``，避免尾音被截断

上行（设备 → 服务端）由 :mod:`handler` 处理。
"""
from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from contextlib import suppress

from src.infrastructure.logging import get_logger
from src.use_cases.session_fsm import WSChannel

from .codec import FRAME_BYTES, OpusEncoder
from .protocol import msg_llm, msg_stt, msg_tts, pack_audio_frame

logger = get_logger(__name__)

# 中文情绪 → 小智固件情绪名
_EMOTION_MAP = {
    "快乐": "happy",
    "伤心": "sad",
    "愤怒": "angry",
    "意外": "surprised",
    "否定": "neutral",
    "无情绪": "neutral",
}

# PCM 缓冲上限（约 10s 16k PCM），防止异常数据无限增长
_PCM_BUFFER_LIMIT = 320000


class XiaozhiChannel(WSChannel):
    """小智 AI 协议通道。

    :param version: hello 协商的协议版本（1/2/3）
    :param on_playback_end: 设备侧音频播放结束回调（用于触发会话下一轮）
    """

    def __init__(
        self,
        version: int = 1,
        on_playback_end: Callable[[], None] | None = None,
        pcm_sample_rate: int = 16000,
        playback_margin: float = 0.25,
    ) -> None:
        super().__init__()
        self.version = version
        self.on_playback_end = on_playback_end
        self.pcm_sample_rate = pcm_sample_rate
        # 播放结束后的安全余量，避免 tts stop 早于设备真正播完
        self.playback_margin = playback_margin

        self._encoder: OpusEncoder | None = None
        self._decoder = None  # 上行 OpusDecoder，由 handler 注入
        self._encoder_failed = False
        self._mp3_warned = False
        self._pcm_buf = bytearray()

        # 播放进度估算：首帧发送时刻 + 已排队音频时长
        self._playback_started_at: float | None = None
        self._queued_ms = 0.0
        self._playback_timer: asyncio.TimerHandle | None = None

    # ─────────────────────────── 下行：JSON ───────────────────────────

    async def send_json(self, data: dict):
        for mapped in self._translate_json(data):
            await super().send_json(mapped)

    def send_json_nowait(self, data: dict):
        for mapped in self._translate_json(data):
            super().send_json_nowait(mapped)

    async def send_raw_json(self, data: dict):
        """不做协议转换，直接下发 JSON（hello / pong / mcp 等协议消息）。"""
        await super().send_json(data)

    def send_raw_json_nowait(self, data: dict):
        super().send_json_nowait(data)

    async def send_text(self, data: str):
        # 小智协议没有文本帧；session_end 已由 session_status 映射为 tts stop
        return

    def _translate_json(self, data: dict) -> list[dict]:
        if not isinstance(data, dict):
            return []
        msg_type = data.get("type")

        if msg_type == "session_status":
            status = data.get("status")
            if status == "tts_chunk_start":
                return [msg_tts("start")]
            if status == "session_end":
                # 本轮结束，立即停止播放（通常此时没有音频在播）
                self._stop_playback_now()
            return []

        if msg_type == "instruct":
            command = data.get("command_id")
            if command == "on_iat_cb":
                text = str(data.get("data") or "")
                return [msg_stt(text)] if text else []
            if command == "on_llm_cb":
                text = ""
                raw = data.get("data")
                if isinstance(raw, str):
                    try:
                        payload = json.loads(raw)
                        text = str(payload.get("text") or "")
                    except (ValueError, TypeError):
                        text = raw
                elif isinstance(raw, dict):
                    text = str(raw.get("text") or "")
                return [msg_llm(text)] if text else []
            # 其他设备指令（update_config / lcd 等）小智固件不识别，忽略
            return []

        if msg_type == "emotion":
            raw = data.get("data")
            if not raw:
                return []
            emotion = _EMOTION_MAP.get(str(raw), str(raw))
            return [msg_llm("", emotion)]

        # play_audio / stc_time / session_start / keepalive 等一律不下发
        return []

    # ─────────────────────────── 下行：音频 ───────────────────────────

    async def send_bytes(self, data: bytes):
        if not self.connected or not data:
            return
        payload, status = self._parse_tts_frame(data)
        if status in ("02", "03"):
            await self._flush_pcm()
            if status == "03":
                # 打断/会话结束：立即停播
                self._cancel_playback_timer()
                self._stop_playback_now()
            else:
                self._schedule_playback_end()
            return
        await self._feed_audio(payload)

    @staticmethod
    def _parse_tts_frame(data: bytes) -> tuple[bytes, str]:
        """拆分现有 TTS 帧头（4 字节会话 ID + 2 字节状态）。"""
        if len(data) >= 6 and data[4:6] in (b"00", b"01", b"02", b"03"):
            try:
                session_id = data[:4].decode("ascii")
            except UnicodeDecodeError:
                session_id = ""
            if len(session_id) == 4:
                status = data[4:6].decode("ascii")
                return data[6:], status
        return data, "00"

    async def _feed_audio(self, payload: bytes) -> None:
        """把 TTS 音频载荷转成 Opus 帧下发。"""
        if not payload:
            return
        if self._looks_like_mp3(payload):
            if not self._mp3_warned:
                self._mp3_warned = True
                logger.warning(
                    "[Xiaozhi] TTS 输出为 MP3，无法直接编码为 Opus。"
                    "请为小智设备配置 PCM 输出（volcengine format=pcm, sample_rate=16000）"
                )
            return
        if payload[:4] == b"RIFF":
            logger.warning("[Xiaozhi] TTS 输出为 WAV，已忽略（需要 PCM16/16k）")
            return

        self._pcm_buf.extend(payload)
        if len(self._pcm_buf) > _PCM_BUFFER_LIMIT:
            logger.warning("[Xiaozhi] PCM 缓冲过大，丢弃最旧数据")
            del self._pcm_buf[: len(self._pcm_buf) - _PCM_BUFFER_LIMIT]

        while len(self._pcm_buf) >= FRAME_BYTES:
            frame = bytes(self._pcm_buf[:FRAME_BYTES])
            del self._pcm_buf[:FRAME_BYTES]
            await self._send_pcm_frame(frame)

    async def _send_pcm_frame(self, pcm: bytes) -> None:
        encoder = self._get_encoder()
        if encoder is None:
            return
        opus = encoder.encode(pcm)
        if not opus:
            return
        await super().send_bytes(pack_audio_frame(self.version, opus))
        self._track_audio_progress()

    async def _flush_pcm(self) -> None:
        """把不足一帧的 PCM 补静音后编码下发，避免尾音丢失。"""
        if not self._pcm_buf:
            return
        tail = bytes(self._pcm_buf)
        self._pcm_buf.clear()
        await self._send_pcm_frame(tail)

    def _get_encoder(self) -> OpusEncoder | None:
        if self._encoder is not None or self._encoder_failed:
            return self._encoder
        try:
            self._encoder = OpusEncoder(sample_rate=self.pcm_sample_rate, channels=1)
        except Exception as e:
            self._encoder_failed = True
            logger.error(f"[Xiaozhi] Opus 编码器初始化失败，本次连接无法输出语音: {e}")
            return None
        return self._encoder

    @staticmethod
    def _looks_like_mp3(payload: bytes) -> bool:
        if payload[:3] == b"ID3":
            return True
        return len(payload) >= 2 and payload[0] == 0xFF and payload[1] in (0xFB, 0xF3, 0xF2, 0xFA)

    # ─────────────────────────── 播放完成估算 ───────────────────────────

    def _track_audio_progress(self) -> None:
        loop = asyncio.get_event_loop()
        now = loop.time()
        if self._playback_started_at is None:
            self._playback_started_at = now
        self._queued_ms += 60.0

    def _schedule_playback_end(self) -> None:
        """音频帧已全部下发，按估算等待设备播完后发送 tts stop。"""
        self._cancel_playback_timer()
        loop = asyncio.get_event_loop()
        now = loop.time()
        if self._playback_started_at is None or self._queued_ms <= 0:
            self._stop_playback_now()
            return
        end_at = self._playback_started_at + self._queued_ms / 1000.0
        delay = max(0.0, end_at - now) + self.playback_margin
        self._playback_timer = loop.call_later(delay, self._on_playback_timeout)

    def _on_playback_timeout(self) -> None:
        self._playback_timer = None
        self._stop_playback_now()

    def _stop_playback_now(self) -> None:
        """发送 tts stop 并通知会话可以进入下一轮。"""
        self._cancel_playback_timer()
        super().send_json_nowait(msg_tts("stop"))
        self._playback_started_at = None
        self._queued_ms = 0.0
        if self.on_playback_end is not None:
            try:
                self.on_playback_end()
            except Exception as e:
                logger.debug(f"[Xiaozhi] 播放结束回调异常: {e}")

    def _cancel_playback_timer(self) -> None:
        if self._playback_timer is not None:
            with suppress(Exception):
                self._playback_timer.cancel()
            self._playback_timer = None

    # ─────────────────────────── 生命周期 ───────────────────────────

    def clear_queue(self) -> int:
        self._cancel_playback_timer()
        self._pcm_buf.clear()
        self._playback_started_at = None
        self._queued_ms = 0.0
        return super().clear_queue()

    async def close(self):
        self._cancel_playback_timer()
        if self._encoder is not None:
            self._encoder.close()
            self._encoder = None
        if self._decoder is not None:
            self._decoder.close()
            self._decoder = None
        await super().close()


__all__ = ["XiaozhiChannel"]
