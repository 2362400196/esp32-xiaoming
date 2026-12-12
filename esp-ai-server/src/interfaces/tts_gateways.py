from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import math
import os
import struct
import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import suppress
from dataclasses import dataclass
from enum import IntEnum
from typing import Any, Optional
from urllib.parse import quote

import httpx
import websockets

from src.domain.exceptions import TTSError
from src.domain.repositories import TTSRepository
from src.infrastructure.config import get_settings
from src.infrastructure.connection_pool import ConnectionPoolBase, ConnectionWrapper
from src.infrastructure.logging import get_logger, trace_id_var
from src.infrastructure.monitoring import get_metrics

logger = get_logger("tts_gateway")


class MsgType(IntEnum):
    Invalid = 0
    FullClientRequest = 0b1
    AudioOnlyClient = 0b10
    FullServerResponse = 0b1001
    AudioOnlyServer = 0b1011
    FrontEndResultServer = 0b1100
    Error = 0b1111


class MsgTypeFlagBits(IntEnum):
    NoSeq = 0
    PositiveSeq = 0b1
    LastNoSeq = 0b10
    NegativeSeq = 0b11
    WithEvent = 0b100


class VersionBits(IntEnum):
    Version1 = 1


class HeaderSizeBits(IntEnum):
    HeaderSize4 = 1


class SerializationBits(IntEnum):
    Raw = 0
    JSON = 0b1


class CompressionBits(IntEnum):
    None_ = 0


class EventType(IntEnum):
    None_ = 0
    StartConnection = 1
    FinishConnection = 2
    ConnectionStarted = 50
    ConnectionFailed = 51
    ConnectionFinished = 52
    StartSession = 100
    CancelSession = 101
    FinishSession = 102
    SessionStarted = 150
    SessionCanceled = 151
    SessionFinished = 152
    SessionFailed = 153
    TaskRequest = 200
    AudioMuted = 250
    SayHello = 300
    TTSSentenceStart = 350
    TTSSentenceEnd = 351
    TTSResponse = 352
    TTSSubtitle = 364
    TTSEnded = 359


@dataclass
class TTSSynthEvent:
    """TTS 合成事件：kind="audio" 时 data 为音频字节；kind="subtitle" 时 data 为 {seq, words}"""
    kind: str
    data: Any


@dataclass
class Message:
    version: VersionBits = VersionBits.Version1
    header_size: HeaderSizeBits = HeaderSizeBits.HeaderSize4
    type: MsgType = MsgType.Invalid
    flag: MsgTypeFlagBits = MsgTypeFlagBits.NoSeq
    serialization: SerializationBits = SerializationBits.JSON
    compression: CompressionBits = CompressionBits.None_
    event: EventType = EventType.None_
    session_id: str = ""
    connect_id: str = ""
    sequence: int = 0
    error_code: int = 0
    payload: bytes = b""

    @classmethod
    def from_bytes(cls, data: bytes) -> Message:
        if len(data) < 3:
            raise ValueError(f"Data too short: expected at least 3 bytes, got {len(data)}")
        type_and_flag = data[1]
        msg_type = MsgType(type_and_flag >> 4)
        flag = MsgTypeFlagBits(type_and_flag & 0b00001111)
        msg = cls(type=msg_type, flag=flag)
        msg.unmarshal(data)
        return msg

    def marshal(self) -> bytes:
        buffer = io.BytesIO()
        header = [
            (self.version << 4) | self.header_size,
            (self.type << 4) | self.flag,
            (self.serialization << 4) | self.compression,
        ]
        header_size = 4 * self.header_size
        if padding := header_size - len(header):
            header.extend([0] * padding)
        buffer.write(bytes(header))
        writers = self._get_writers()
        for writer in writers:
            writer(buffer)
        return buffer.getvalue()

    def unmarshal(self, data: bytes) -> None:
        buffer = io.BytesIO(data)
        version_and_header_size = buffer.read(1)[0]
        self.version = VersionBits(version_and_header_size >> 4)
        self.header_size = HeaderSizeBits(version_and_header_size & 0b00001111)
        buffer.read(1)
        serialization_compression = buffer.read(1)[0]
        self.serialization = SerializationBits(serialization_compression >> 4)
        self.compression = CompressionBits(serialization_compression & 0b00001111)
        header_size = 4 * self.header_size
        read_size = 3
        if padding_size := header_size - read_size:
            buffer.read(padding_size)
        readers = self._get_readers()
        for reader in readers:
            reader(buffer)

    def _get_writers(self) -> list[Callable[[io.BytesIO], None]]:
        writers = []
        if self.flag == MsgTypeFlagBits.WithEvent:
            writers.extend([self._write_event, self._write_session_id])
        if self.type in [
            MsgType.FullClientRequest,
            MsgType.FullServerResponse,
            MsgType.FrontEndResultServer,
            MsgType.AudioOnlyClient,
            MsgType.AudioOnlyServer,
        ]:
            if self.flag in [MsgTypeFlagBits.PositiveSeq, MsgTypeFlagBits.NegativeSeq]:
                writers.append(self._write_sequence)
        elif self.type == MsgType.Error:
            writers.append(self._write_error_code)
        writers.append(self._write_payload)
        return writers

    def _get_readers(self) -> list[Callable[[io.BytesIO], None]]:
        readers = []
        if self.type in [
            MsgType.FullClientRequest,
            MsgType.FullServerResponse,
            MsgType.FrontEndResultServer,
            MsgType.AudioOnlyClient,
            MsgType.AudioOnlyServer,
        ]:
            if self.flag in [MsgTypeFlagBits.PositiveSeq, MsgTypeFlagBits.NegativeSeq]:
                readers.append(self._read_sequence)
        elif self.type == MsgType.Error:
            readers.append(self._read_error_code)
        if self.flag == MsgTypeFlagBits.WithEvent:
            readers.extend([self._read_event, self._read_session_id, self._read_connect_id])
        readers.append(self._read_payload)
        return readers

    def _write_event(self, buffer: io.BytesIO) -> None:
        buffer.write(struct.pack(">i", self.event))

    def _write_session_id(self, buffer: io.BytesIO) -> None:
        if self.event in [
            EventType.StartConnection,
            EventType.FinishConnection,
            EventType.ConnectionStarted,
            EventType.ConnectionFailed,
        ]:
            return
        session_id_bytes = self.session_id.encode("utf-8")
        size = len(session_id_bytes)
        buffer.write(struct.pack(">I", size))
        if size > 0:
            buffer.write(session_id_bytes)

    def _write_sequence(self, buffer: io.BytesIO) -> None:
        buffer.write(struct.pack(">i", self.sequence))

    def _write_error_code(self, buffer: io.BytesIO) -> None:
        buffer.write(struct.pack(">I", self.error_code))

    def _write_payload(self, buffer: io.BytesIO) -> None:
        size = len(self.payload)
        buffer.write(struct.pack(">I", size))
        buffer.write(self.payload)

    def _read_event(self, buffer: io.BytesIO) -> None:
        event_bytes = buffer.read(4)
        if event_bytes:
            self.event = EventType(struct.unpack(">i", event_bytes)[0])

    def _read_session_id(self, buffer: io.BytesIO) -> None:
        if self.event in [
            EventType.StartConnection,
            EventType.FinishConnection,
            EventType.ConnectionStarted,
            EventType.ConnectionFailed,
            EventType.ConnectionFinished,
        ]:
            return
        size_bytes = buffer.read(4)
        if size_bytes:
            size = struct.unpack(">I", size_bytes)[0]
            if size > 0:
                session_id_bytes = buffer.read(size)
                if len(session_id_bytes) == size:
                    self.session_id = session_id_bytes.decode("utf-8")

    def _read_connect_id(self, buffer: io.BytesIO) -> None:
        if self.event in [EventType.ConnectionStarted, EventType.ConnectionFailed, EventType.ConnectionFinished]:
            size_bytes = buffer.read(4)
            if size_bytes:
                size = struct.unpack(">I", size_bytes)[0]
                if size > 0:
                    self.connect_id = buffer.read(size).decode("utf-8")

    def _read_sequence(self, buffer: io.BytesIO) -> None:
        sequence_bytes = buffer.read(4)
        if sequence_bytes:
            self.sequence = struct.unpack(">i", sequence_bytes)[0]

    def _read_error_code(self, buffer: io.BytesIO) -> None:
        error_code_bytes = buffer.read(4)
        if error_code_bytes:
            self.error_code = struct.unpack(">I", error_code_bytes)[0]

    def _read_payload(self, buffer: io.BytesIO) -> None:
        size_bytes = buffer.read(4)
        if size_bytes:
            size = struct.unpack(">I", size_bytes)[0]
            if size > 0:
                self.payload = buffer.read(size)


async def receive_message(websocket) -> Message:
    data = await websocket.recv()
    if isinstance(data, str):
        raise ValueError(f"Unexpected text message: {data}")
    elif isinstance(data, bytes):
        return Message.from_bytes(data)
    else:
        raise ValueError(f"Unexpected message type: {type(data)}")


async def full_client_request(websocket, payload: bytes) -> None:
    msg = Message(type=MsgType.FullClientRequest, flag=MsgTypeFlagBits.NoSeq)
    msg.payload = payload
    await websocket.send(msg.marshal())


async def finish_connection(websocket) -> None:
    msg = Message(type=MsgType.FullClientRequest, flag=MsgTypeFlagBits.WithEvent)
    msg.event = EventType.FinishConnection
    msg.payload = b"{}"
    await websocket.send(msg.marshal())


# ════════════════════════════════════════════════════════════════
# 语音合成大模型 3.0（Seed TTS 3.0）
#
# 3.0 不再是 openspeech 的二进制 WebSocket 协议，而是独立产品线：
#   POST https://voice.cn-beijing.volces.com/api/v3/text-to-speech/{voice_id}/streaming
#   请求头：X-Api-Key（无 X-Api-Resource-Id，版本由 voice_id 决定）
#   响应：JSONL 事件流（ready / audio / alignment / final / error）
#
# 2.0 与 3.0 的音色互不通用：3.0 音色命名形如
# ``multi_female_tuanzi_v3_uranus_bigtts``，只能走 3.0 接口；
# 2.0/1.0 音色走原有 WebSocket 单向流式接口。
# ════════════════════════════════════════════════════════════════

# 3.0 版本标记（沿用 resource_id 字段承载"用哪个模型版本"的语义）
TTS3_API_VERSION = "3.0"
TTS3_RESOURCE_ID = "seed-tts-3.0"
TTS3_MODEL_ID = "doubao-seed-tts-3.0"
# 3.0 接口域名（可用环境变量覆盖，便于走代理/私有网关）
TTS3_BASE_URL = (os.getenv("TTS3_BASE_URL") or "").strip() or "https://voice.cn-beijing.volces.com"

# 3.0 resource_id 前缀（seed-tts-3.0 / doubao-seed-tts-3.0 / 复刻 seed-icl-3.0）
_TTS3_RESOURCE_PREFIXES = ("seed-tts-3", "doubao-seed-tts-3", "seed-icl-3")

# 3.0 鉴权失败（未开通服务/Key 无权限）后的熔断窗口（秒）：
# 窗口内不再打 3.0 接口，直接走 2.0 兜底，避免每句都先吃一次 403 增加首字延迟。
TTS3_AUTH_COOLDOWN = float(os.getenv("TTS3_AUTH_COOLDOWN") or 600)
# 3.0 不可用时是否用 2.0 音色兜底合成（默认开启，避免设备直接静音）
TTS3_FALLBACK_TO_V2 = (os.getenv("TTS3_FALLBACK_TO_V2") or "1").strip().lower() not in (
    "0", "false", "no", "off",
)
# 兜底用的 2.0 音色（3.0 音色无法在 2.0 接口上合成，必须换成 2.0 音色）
TTS3_FALLBACK_VOICE = (os.getenv("TTS3_FALLBACK_VOICE") or "").strip()

# 进程级 3.0 鉴权熔断表：key = "api_key 指纹:音色"，value = 熔断截止时间戳
_tts3_auth_blocked: dict[str, float] = {}

# 3.0 方言 -> language_code（见官方"语种列表"）
TTS3_DIALECT_LANGUAGE_CODES: dict[str, str] = {
    "beijing": "zh-CN-x-beijing",
    "changsha": "zh-CN-x-changsha",
    "dongbei": "zh-CN-x-dongbei",
    "henan": "zh-CN-x-henan",
    "hubei": "zh-CN-x-hubei",
    "kejia": "zh-CN-x-kejia",
    "minnan": "zh-CN-x-minnan",
    "nanchang": "zh-CN-x-nanchang",
    "nanjing": "zh-CN-x-nanjing",
    "shaanxi": "zh-CN-x-shaanxi",
    "shandong": "zh-CN-x-shandong",
    "shanghai": "zh-CN-x-shanghai",
    "sichuan": "zh-CN-x-sichuan",
    "taiwan": "zh-CN-x-taiwan",
    "tangshan": "zh-CN-x-tangshan",
    "tianjin": "zh-CN-x-tianjin",
    "yue": "yue",
}


def is_tts3_voice(voice: str) -> bool:
    """按音色名判断是否为语音合成大模型 3.0 音色（multi_*_v3_uranus_bigtts）。"""
    return "_v3_" in (voice or "").lower()


def resolve_tts_api_version(resource_id: str = "", voice: str = "") -> str:
    """判定本次合成使用 2.0 还是 3.0 接口。

    判定顺序：
      1. resource_id 显式指定 3.x（seed-tts-3.0 / doubao-seed-tts-3.0 / seed-icl-3.0）→ 3.0
      2. 音色名是 3.0 音色（``_v3_``）→ 3.0（3.0 音色无法在 2.0 接口上合成，
         即使 resource_id 还写着旧值也以音色为准，否则必然鉴权/参数失败）
      3. 其余 → 2.0（原有 WebSocket 单向流式）
    """
    rid = (resource_id or "").strip().lower()
    if rid.startswith(_TTS3_RESOURCE_PREFIXES):
        return TTS3_API_VERSION
    if is_tts3_voice(voice):
        return TTS3_API_VERSION
    return "2.0"


def is_tts3(resource_id: str = "", voice: str = "") -> bool:
    """便捷判断：本次合成是否走 3.0 接口。"""
    return resolve_tts_api_version(resource_id, voice) == TTS3_API_VERSION


def build_tts3_url(voice_id: str, base_url: str = "") -> str:
    """构造 3.0 单向流式（HTTP JSONL）合成地址。

    voice_id 作为单个路径段参与 URL，需完整百分号编码。
    """
    base = (base_url or TTS3_BASE_URL).rstrip("/")
    return f"{base}/api/v3/text-to-speech/{quote(voice_id, safe='')}/streaming"


def tts3_language_code(explicit_dialect: str = "", language_code: str = "") -> str:
    """把 2.0 的 explicit_dialect（beijing/sichuan/...）换成 3.0 的 language_code。"""
    if language_code:
        return language_code
    return TTS3_DIALECT_LANGUAGE_CODES.get((explicit_dialect or "").strip().lower(), "")


def _ratio_to_semitones(ratio: float) -> int:
    """把 2.0 的音调倍率（0.5~2.0）折算成 3.0 的半音数（-12~12）。"""
    try:
        if ratio <= 0:
            return 0
        semitones = int(round(12 * math.log2(ratio)))
    except (TypeError, ValueError):
        return 0
    return max(-12, min(12, semitones))


def build_tts3_request(config: dict | None, text: str) -> dict:
    """构造 3.0 合成请求体（HTTP JSON / WS init 共用）。"""
    cfg = config or {}
    fmt = str(cfg.get("audio_format") or "mp3").lower()
    if fmt not in ("mp3", "pcm", "ogg_opus"):
        fmt = "mp3"
    try:
        sample_rate = int(cfg.get("sample_rate") or 24000)
    except (TypeError, ValueError):
        sample_rate = 24000
    if fmt == "ogg_opus":
        sample_rate = 48000

    output_format: dict[str, Any] = {"format": fmt, "sample_rate": sample_rate}
    if fmt in ("mp3", "ogg_opus"):
        # 3.0 默认 64000 bps；opus 固定 48kHz
        output_format["bit_rate"] = int(cfg.get("bit_rate") or 64000)

    request: dict[str, Any] = {
        "text": text,
        "model_id": cfg.get("model_id") or TTS3_MODEL_ID,
        "output_format": output_format,
    }

    voice_settings: dict[str, Any] = {}
    try:
        speed = float(cfg.get("speed_ratio") or 1.0)
    except (TypeError, ValueError):
        speed = 1.0
    if abs(speed - 1.0) > 1e-3:
        voice_settings["speed"] = round(speed, 2)
    try:
        volume = float(cfg.get("volume_ratio") or 1.0)
    except (TypeError, ValueError):
        volume = 1.0
    if abs(volume - 1.0) > 1e-3:
        voice_settings["volume"] = round(volume, 2)
    try:
        pitch_ratio = float(cfg.get("pitch_ratio") or 1.0)
    except (TypeError, ValueError):
        pitch_ratio = 1.0
    if abs(pitch_ratio - 1.0) > 1e-3:
        # 3.0 的 pitch 是整数半音（0 为原声），与 2.0 的 pitch_ratio 语义不同
        voice_settings["pitch"] = _ratio_to_semitones(pitch_ratio)
    if voice_settings:
        request["voice_settings"] = voice_settings
    if cfg.get("instructions"):
        request.setdefault("voice_settings", {})["instructions"] = list(cfg["instructions"])

    language_code = tts3_language_code(
        str(cfg.get("explicit_dialect") or ""),
        str(cfg.get("language_code") or ""),
    )
    if language_code:
        request["language_code"] = language_code

    if cfg.get("enable_subtitle"):
        request["enable_subtitle"] = True
    if cfg.get("enable_inline_tag") is not None:
        request["enable_inline_tag"] = bool(cfg["enable_inline_tag"])
    return request


def parse_tts3_alignment(seq: int, obj: dict) -> TTSSynthEvent | None:
    """把 3.0 alignment 事件（字级时间戳，单位秒）转成统一字幕事件。"""
    words = obj.get("words") or []
    if not words:
        return None
    word_list = []
    for w in words:
        try:
            start_ms = int(float(w.get("startTime", 0)) * 1000)
            end_ms = int(float(w.get("endTime", 0)) * 1000)
        except (TypeError, ValueError):
            continue
        word_list.append({
            "word": w.get("word", ""),
            "start_ms": start_ms,
            "end_ms": end_ms,
        })
    if not word_list:
        return None
    return TTSSynthEvent("subtitle", {"seq": seq, "words": word_list})


def tts3_error_message(obj: dict) -> str:
    """从 3.0 error 事件里提取可读错误信息。"""
    err = obj.get("error")
    if isinstance(err, dict):
        code = err.get("code") or err.get("error_code") or ""
        message = err.get("message") or err.get("msg") or ""
        return f"{code} {message}".strip() or json.dumps(err, ensure_ascii=False)[:200]
    if err:
        return str(err)[:200]
    return json.dumps(obj, ensure_ascii=False)[:200]


def parse_tts3_error(raw: str | bytes) -> dict:
    """解析 3.0 错误响应体。

    错误响应形如 ``{"event":"error","error":{"type":...,"code":...,"message":...}}``，
    按行读取时取第一行可解析的 JSON。
    """
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    for line in (raw or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            return obj
    return {}


def tts3_auth_hint(status_code: int, obj: dict) -> str:
    """把 3.0 鉴权/权限类错误翻译成可操作的中文提示（非权限类返回空串）。"""
    err = obj.get("error") if isinstance(obj, dict) else None
    err = err if isinstance(err, dict) else {}
    code = str(err.get("code") or "")
    etype = str(err.get("type") or "")
    message = str(err.get("message") or "")
    request_id = str(err.get("request_id") or "")

    if status_code == 401 or code in ("invalid_api_key", "missing_api_key", "unauthorized"):
        return ("API Key 无效或未被识别。请在火山引擎控制台「API Key 管理」确认 Key 正确、"
                "且与接入站点（cn-beijing）一致")
    is_authz = (
        status_code == 403
        or etype == "authorization_error"
        or code in ("forbidden", "insufficient_permissions", "resource_not_granted")
        or "not granted" in message
    )
    if is_authz:
        if "resource" in message:
            return ("账号未开通「语音合成大模型 3.0（Seed TTS 3.0）」，或当前 API Key 未被授权该资源"
                    f"（{message}）。请到火山引擎控制台开通该服务、并在 API Key 管理中勾选 3.0 权限；"
                    "未开通前请改用 2.0 音色（如 zh_female_xiaohe_uranus_bigtts）")
        if code == "voice_access_denied":
            return "当前账号无权使用该 3.0 音色，请在控制台开通该音色的使用权限，或换用已开通的音色"
        if code == "model_access_denied":
            return "当前账号无权使用 doubao-seed-tts-3.0 模型，请先在控制台开通语音合成 3.0"
        return "账号无此操作权限，请确认已开通语音合成 3.0 且 API Key 已授权"
    if status_code == 402 or code == "insufficient_credits":
        return "账户可用额度不足，请充值后重试"
    if request_id:
        logger.debug(f"[TTS3] request_id={request_id}")
    return ""


def tts3_auth_block_key(api_key: str, voice: str) -> str:
    """熔断表的 key：同一 Key + 同一音色共用一条熔断记录（跨网关实例生效）。"""
    digest = hashlib.sha1((api_key or "").encode("utf-8")).hexdigest()[:12]
    return f"{digest}:{(voice or '').lower()}"


def is_tts3_auth_blocked(api_key: str, voice: str) -> bool:
    """3.0 是否处于鉴权失败熔断窗口内。"""
    until = _tts3_auth_blocked.get(tts3_auth_block_key(api_key, voice), 0.0)
    if until <= time.time():
        _tts3_auth_blocked.pop(tts3_auth_block_key(api_key, voice), None)
        return False
    return True


def mark_tts3_auth_blocked(api_key: str, voice: str, seconds: float | None = None) -> None:
    """标记 3.0 鉴权失败，窗口内直接走兜底（避免每句重复 403）。"""
    ttl = TTS3_AUTH_COOLDOWN if seconds is None else seconds
    _tts3_auth_blocked[tts3_auth_block_key(api_key, voice)] = time.time() + ttl


# 3.0 走 HTTP：用共享 httpx 客户端做连接复用（keep-alive），
# 避免每句合成重新 TCP+TLS 握手（约 100~200ms/句）。
_tts3_client: "httpx.AsyncClient | None" = None
_tts3_client_lock: asyncio.Lock | None = None


def _get_tts3_client_lock() -> asyncio.Lock:
    global _tts3_client_lock
    if _tts3_client_lock is None:
        _tts3_client_lock = asyncio.Lock()
    return _tts3_client_lock


async def get_tts3_client() -> "httpx.AsyncClient":
    """获取（惰性创建）3.0 合成用的共享 HTTP 客户端。"""
    global _tts3_client
    if _tts3_client is None or _tts3_client.is_closed:
        async with _get_tts3_client_lock():
            if _tts3_client is None or _tts3_client.is_closed:
                _tts3_client = httpx.AsyncClient(
                    timeout=httpx.Timeout(connect=10.0, read=30.0, write=10.0, pool=5.0),
                    limits=httpx.Limits(max_connections=32, max_keepalive_connections=16,
                                        keepalive_expiry=90.0),
                )
    return _tts3_client


async def close_tts3_client() -> None:
    """关闭共享 HTTP 客户端（服务关闭时调用）。"""
    global _tts3_client
    client = _tts3_client
    _tts3_client = None
    if client is not None:
        try:
            await client.aclose()
        except Exception as e:
            logger.debug(f"[TTS3] 关闭 HTTP 客户端异常: {e}")


class VolcEngineTTS3Session:
    """3.0 合成会话：每次 synthesize 是一句独立的 HTTP 流式请求。

    与 2.0 的 WS 会话不同，3.0 的 HTTP 接口天然是"一句一请求"，
    连接复用由共享 httpx 客户端（keep-alive）承担，因此这里不做连接池。
    """

    def __init__(self, gateway: "VolcEngineTTS3Gateway"):
        self._gateway = gateway
        self._seq = 0
        self._closed = False
        self._fallback_logged = False

    @property
    def session_id(self) -> str:
        return f"tts3-{id(self):x}"

    async def synthesize(self, text: str, cancel_event=None, **kwargs) -> AsyncIterator[TTSSynthEvent]:
        """流式合成一句文本，产出 audio / subtitle 事件。"""
        if self._closed or not (text or "").strip():
            return
        self._seq += 1
        seq = self._seq

        gateway = self._gateway

        # 熔断窗口内（此前已确认 3.0 未开通/Key 无权限）：不再打 3.0 接口，
        # 直接用 2.0 兜底，避免每句都先吃一次 403 增加首字延迟。
        if is_tts3_auth_blocked(gateway.api_key, gateway.voice_type):
            if gateway.fallback_available:
                logger.debug(f"[TTS3] 合成 #{seq} 处于鉴权熔断窗口，直接使用 2.0 兜底")
                async for ev in self.synthesize_via_fallback(text, cancel_event):
                    yield ev
            else:
                logger.warning(f"[TTS3] 合成 #{seq} 处于鉴权熔断窗口且未启用兜底，跳过合成")
            return

        client = await get_tts3_client()
        headers = {
            "X-Api-Key": gateway.api_key,
            "Content-Type": "application/json",
            "X-Request-Id": str(uuid.uuid4()),
        }
        try:
            _tid = trace_id_var.get()
            if _tid:
                headers["X-Trace-Id"] = _tid
        except Exception:
            pass
        payload = build_tts3_request(gateway.request_config(), text)
        url = build_tts3_url(gateway.voice_type, gateway.base_url)

        need_fallback = False
        try:
            async with client.stream("POST", url, headers=headers, json=payload) as response:
                if response.status_code >= 400:
                    raw = (await response.aread()).decode("utf-8", "replace")
                    obj = parse_tts3_error(raw)
                    hint = tts3_auth_hint(response.status_code, obj)
                    if hint:
                        # 鉴权/权限类错误短时间内不会自愈，进熔断窗口
                        mark_tts3_auth_blocked(gateway.api_key, gateway.voice_type)
                        logger.error(f"[TTS3] 合成 #{seq} 鉴权/权限失败：{hint}")
                        logger.error(f"[TTS3] 服务端响应 #{seq}: {raw[:300]}")
                        need_fallback = True
                    else:
                        logger.error(f"[TTS3] 合成 #{seq} HTTP {response.status_code}: {raw[:300]}")
                else:
                    async for raw_line in response.aiter_lines():
                        if cancel_event and cancel_event.is_set():
                            logger.info(f"[TTS3] 合成 #{seq} 被取消信号中断")
                            return
                        line = (raw_line or "").strip()
                        if not line:
                            continue
                        try:
                            obj = json.loads(line)
                        except json.JSONDecodeError:
                            logger.debug(f"[TTS3] 跳过非法 JSONL 行: {line[:120]}")
                            continue
                        event = obj.get("event")
                        if event == "audio":
                            data = obj.get("audio") or ""
                            if data:
                                try:
                                    yield TTSSynthEvent("audio", base64.b64decode(data))
                                except Exception as e:
                                    logger.warning(f"[TTS3] 音频 base64 解码失败 #{seq}: {e}")
                        elif event == "alignment":
                            subtitle = parse_tts3_alignment(seq, obj)
                            if subtitle:
                                yield subtitle
                        elif event == "final":
                            reason = obj.get("reason") or ""
                            if reason == "TTS_STREAM_FINAL_REASON_FLUSHED":
                                continue  # 批次结束，后面还有音频
                            logger.debug(f"[TTS3] 句子 #{seq} 合成完成（{reason}）")
                            return
                        elif event == "error":
                            msg = tts3_error_message(obj)
                            hint = tts3_auth_hint(response.status_code, obj)
                            if hint:
                                mark_tts3_auth_blocked(gateway.api_key, gateway.voice_type)
                                logger.error(f"[TTS3] 合成 #{seq} 鉴权/权限失败：{hint}")
                                need_fallback = True
                            else:
                                logger.error(f"[TTS3] 合成错误 #{seq}: {msg}")
                            return
        except asyncio.CancelledError:
            raise
        except (httpx.HTTPError, asyncio.TimeoutError) as e:
            logger.error(f"[TTS3] 合成 #{seq} 网络异常: {e}")
        except Exception as e:
            logger.error(f"[TTS3] 合成 #{seq} 异常: {e}")

        if need_fallback:
            if gateway.fallback_available:
                if not self._fallback_logged:
                    logger.warning(
                        "[TTS3] 语音合成 3.0 不可用，本轮改用 2.0 音色兜底合成（请先在控制台开通 3.0）"
                    )
                    self._fallback_logged = True
                async for ev in self.synthesize_via_fallback(text, cancel_event):
                    yield ev
            else:
                logger.error("[TTS3] 语音合成 3.0 不可用，且未启用 2.0 兜底，本轮无音频输出")

    async def synthesize_via_fallback(self, text: str, cancel_event=None) -> AsyncIterator[TTSSynthEvent]:
        """3.0 不可用时用 2.0 网关合成同一句文本（音色不同，仅保证设备有声音）。"""
        session = await self._gateway.get_fallback_session()
        if session is None:
            return
        async for ev in session.synthesize(text, cancel_event=cancel_event):
            yield ev

    async def synthesize_audio(self, text: str, cancel_event=None) -> AsyncIterator[bytes]:
        """仅产出音频字节（忽略字幕事件）。"""
        async for event in self.synthesize(text, cancel_event=cancel_event):
            if event.kind == "audio" and event.data:
                yield event.data

    async def close(self) -> None:
        self._closed = True


class VolcEngineTTS3Gateway(TTSRepository):
    """语音合成大模型 3.0 网关（HTTP 单向流式 JSONL）。

    与 ``VolcEngineTTSGateway`` 保持相同的 duck-typing 接口：
    ``create_session`` / ``synthesize`` / ``synthesize_stream`` / ``close``，
    供 pipeline 的 TTS Worker 无差别调用。
    """

    # 与 2.0 网关对齐的类属性（管理端健康检查会读取）
    _pools: dict[str, Any] = {}
    _pool_warmed: set[str] = set()

    def __init__(self, config: dict | None = None):
        settings = get_settings()
        tts_config = settings.tts
        effective = config or {}

        self.api_version = TTS3_API_VERSION
        self.api_key = effective.get("api_key") or tts_config.api_key
        self.resource_id = effective.get("resource_id") or tts_config.resource_id or TTS3_RESOURCE_ID
        self.model_id = effective.get("model_id") or TTS3_MODEL_ID
        self.voice_type = effective.get("voice_type") or tts_config.voice_type or ""
        self.base_url = (effective.get("base_url") or "").strip() or TTS3_BASE_URL

        try:
            self.sample_rate = int(effective.get("sample_rate") or tts_config.sample_rate or 24000)
        except (ValueError, TypeError):
            self.sample_rate = 24000
        if self.sample_rate not in (8000, 16000, 22050, 24000, 32000, 44100, 48000):
            logger.warning(f"[TTS3] 非法采样率 {self.sample_rate}，回退到 24000")
            self.sample_rate = 24000

        self.speed_ratio = effective.get("speed_ratio", tts_config.speed_ratio) or 1.0
        self.volume_ratio = effective.get("volume_ratio", tts_config.volume_ratio) or 1.0
        self.pitch_ratio = effective.get("pitch_ratio", tts_config.pitch_ratio) or 1.0
        self.explicit_dialect = effective.get("explicit_dialect", tts_config.explicit_dialect) or ""
        self.language_code = effective.get("language_code") or ""
        self.audio_format = str(effective.get("audio_format") or "mp3").lower()
        # 3.0 的字幕是 JSON alignment 事件，与音频格式无关（PCM 同样可用）
        self.enable_subtitle = bool(effective.get("enable_subtitle", tts_config.enable_subtitle))
        self.instructions = effective.get("instructions") or []
        self._enable_pool = False  # 3.0 用 HTTP keep-alive，无需 WS 连接池

        # 3.0 不可用（未开通/Key 无权限）时的 2.0 兜底音色：
        # 3.0 音色无法在 2.0 接口合成，必须换成账号里可用的 1.0/2.0 音色。
        # 优先级：设备配置 fallback_voice > 环境变量 TTS3_FALLBACK_VOICE > 全局 voice_type
        cfg_fb_voice = str(effective.get("fallback_voice") or "").strip()
        global_voice = tts_config.voice_type or ""
        if cfg_fb_voice:
            self.fallback_voice = cfg_fb_voice
            self._fallback_follows_global = False
        elif TTS3_FALLBACK_VOICE:
            self.fallback_voice = TTS3_FALLBACK_VOICE
            self._fallback_follows_global = False
        elif global_voice and not is_tts3_voice(global_voice):
            # 复用全局音色时，resource_id 也应与其配套（如 1.0 音色配 seed-tts-1.0）
            self.fallback_voice = global_voice
            self._fallback_follows_global = True
        else:
            self.fallback_voice = "zh_female_xiaohe_uranus_bigtts"
            self._fallback_follows_global = False
        self.fallback_resource_id = self._resolve_fallback_resource_id(tts_config)
        self._fallback_gw: Any = None
        self._fallback_session: Any = None
        self._fallback_lock: asyncio.Lock | None = None
        self._fallback_warned = False

    def _resolve_fallback_resource_id(self, tts_config: Any) -> str:
        """兜底用的 X-Api-Resource-Id：跟随账号原有的 1.0/2.0 配置。

        不能直接沿用 3.0 的 resource_id（seed-tts-3.0），否则 2.0 接口同样会鉴权失败；
        也不能无条件用 seed-tts-2.0——1.0 音色（``*_moon_bigtts``）在 2.0 资源下会报
        "resource ID is mismatched with speaker"。
        """
        if self._fallback_follows_global:
            cfg_rid = str(getattr(tts_config, "resource_id", "") or "").strip()
            if cfg_rid and not cfg_rid.lower().startswith(_TTS3_RESOURCE_PREFIXES):
                return cfg_rid
        if "_moon_bigtts" in self.fallback_voice.lower():
            return "seed-tts-1.0"
        return get_resource_id(self.fallback_voice)

    # ── 配置 ────────────────────────────────────────────────
    def request_config(self) -> dict:
        """组装 build_tts3_request 需要的配置。"""
        return {
            "model_id": self.model_id,
            "audio_format": self.audio_format,
            "sample_rate": self.sample_rate,
            "speed_ratio": self.speed_ratio,
            "volume_ratio": self.volume_ratio,
            "pitch_ratio": self.pitch_ratio,
            "explicit_dialect": self.explicit_dialect,
            "language_code": self.language_code,
            "enable_subtitle": self.enable_subtitle,
            "instructions": self.instructions,
        }

    # ── 生命周期 ────────────────────────────────────────────
    async def probe(self) -> None:
        """连通性探测：发起一次极短文本的真实合成，验证鉴权与服务开通状态。

        只合成 2 个字符（成本可忽略），但能直接暴露「3.0 未开通 / Key 无权限」这类
        问题——单纯 HEAD 域名只能验证可达性，403 也会被当成"连通"。
        """
        if not self.api_key:
            raise RuntimeError("未配置 TTS API Key")
        client = await get_tts3_client()
        headers = {
            "X-Api-Key": self.api_key,
            "Content-Type": "application/json",
            "X-Request-Id": str(uuid.uuid4()),
        }
        payload = {
            "text": "你好",
            "model_id": self.model_id,
            "output_format": {"format": "mp3", "sample_rate": 24000, "bit_rate": 64000},
        }
        url = build_tts3_url(self.voice_type, self.base_url)
        async with client.stream("POST", url, headers=headers, json=payload, timeout=10.0) as response:
            if response.status_code >= 400:
                body = (await response.aread()).decode("utf-8", "replace")
                obj = parse_tts3_error(body)
                hint = tts3_auth_hint(response.status_code, obj)
                if hint:
                    mark_tts3_auth_blocked(self.api_key, self.voice_type)
                    raise RuntimeError(hint)
                detail = tts3_error_message(obj) if obj else body[:200]
                raise RuntimeError(f"HTTP {response.status_code}: {detail}")
            # 收到 ready 事件即说明鉴权与资源校验通过
            async for raw in response.aiter_lines():
                if (raw or "").strip().startswith("{"):
                    break
        logger.debug("[TTS3] probe 通过（鉴权与资源校验正常）")

    @property
    def fallback_available(self) -> bool:
        """是否可在 3.0 不可用时用 2.0 音色兜底合成。"""
        return TTS3_FALLBACK_TO_V2 and bool(self.fallback_voice)

    async def get_fallback_session(self) -> Any:
        """获取 2.0 兜底会话（懒创建，同一网关实例内复用，并发只建一次）。"""
        if not self.fallback_available:
            return None
        if self._fallback_session is not None:
            return self._fallback_session
        if self._fallback_lock is None:
            self._fallback_lock = asyncio.Lock()
        async with self._fallback_lock:
            if self._fallback_session is not None:
                return self._fallback_session
            cfg = {
                "api_key": self.api_key,
                "voice_type": self.fallback_voice,
                "resource_id": self.fallback_resource_id,
                "sample_rate": self.sample_rate,
                "audio_format": self.audio_format,
                "speed_ratio": self.speed_ratio,
                "volume_ratio": self.volume_ratio,
                "pitch_ratio": self.pitch_ratio,
                "explicit_dialect": self.explicit_dialect,
                "enable_subtitle": self.enable_subtitle,
            }
            try:
                self._fallback_gw = VolcEngineTTSGateway(cfg)
                # 兜底是"救火"路径，失败重试只会拖慢首字，重试一次即可
                self._fallback_gw._max_retries = 1
                self._fallback_session = await self._fallback_gw.create_session()
                if not self._fallback_warned:
                    logger.warning(
                        f"[TTS3] 3.0 不可用，改用 2.0 兜底音色 {self.fallback_voice}"
                        f"（注意：音色与 3.0 音色不同）"
                    )
                    self._fallback_warned = True
                return self._fallback_session
            except Exception as e:
                logger.error(f"[TTS3] 创建 2.0 兜底会话失败: {e}")
                self._fallback_gw = None
                self._fallback_session = None
                return None

    @classmethod
    async def close_pool(cls) -> None:
        await close_tts3_client()
        cls._pools.clear()
        cls._pool_warmed.clear()

    async def create_session(self, cancel_event=None, tool_manager=None) -> VolcEngineTTS3Session:
        if cancel_event and cancel_event.is_set():
            raise asyncio.CancelledError("Session creation cancelled")
        if not self.api_key:
            logger.error("[TTS3] 未配置 api_key，合成会失败")
        logger.info(
            f"[TTS3] Session 已建立（HTTP 流式）: voice={self.voice_type}, "
            f"format={self.audio_format}, rate={self.sample_rate}"
        )
        return VolcEngineTTS3Session(self)

    async def synthesize(self, text: str, **kwargs) -> AsyncIterator[bytes]:
        """兼容接口：直接产出音频字节。"""
        _start = time.time()
        _status = "success"
        try:
            session = VolcEngineTTS3Session(self)
            async for chunk in session.synthesize_audio(text, cancel_event=kwargs.get("cancel_event")):
                yield chunk
        except Exception:
            _status = "error"
            raise
        finally:
            try:
                get_metrics().track_tts_request("volcengine_tts3", _status, time.time() - _start)
            except Exception:
                pass

    async def synthesize_stream(self, text: str, cancel_event=None) -> AsyncIterator[bytes]:
        async for chunk in self.synthesize(text, cancel_event=cancel_event):
            yield chunk

    async def synthesize_stream_with_pool(self, text: str, cancel_event=None) -> AsyncIterator[bytes]:
        async for chunk in self.synthesize(text, cancel_event=cancel_event):
            yield chunk

    async def close_session(self, session: Any) -> None:
        if session:
            await session.close()

    async def _close_fallback(self) -> None:
        """释放 2.0 兜底会话与其网关实例。"""
        session, gw = self._fallback_session, self._fallback_gw
        self._fallback_session = None
        self._fallback_gw = None
        if session is not None:
            with suppress(Exception):
                await session.close()
        close = getattr(gw, "aclose", None)
        if callable(close):
            with suppress(Exception):
                await close()

    async def aclose(self) -> None:
        await self._close_fallback()
        await close_tts3_client()

    async def close(self) -> None:
        await self._close_fallback()
        await close_tts3_client()


def get_resource_id(voice: str) -> str:
    """根据音色名推导 V3 单向流式接口对应的 X-Api-Resource-Id。

    服务端连接的是 V3 端点 ``wss://openspeech.bytedance.com/api/v3/tts/unidirectional/stream``，
    该端点合法的资源 ID 为 ``seed-tts-2.0`` / ``seed-tts-1.0``(豆包语音合成大模型)、
    ``seed-icl-2.0`` / ``seed-icl-1.0``(豆包声音复刻大模型)。
    旧 v1 接口的资源 ID(如 ``volc.megatts.default`` / ``volc.service_type.10029``)
    在 V3 端点上会鉴权失败(握手 HTTP 401)。

    声音复刻音色前缀:``S_``(复刻 speakerid)、``icl_``(复刻查询接口返回)、
    ``saturn_``(声音复刻 2.0)、``DiT_``(DIT 复刻)，均使用 ``seed-icl-2.0``，
    复刻 1.0 音色需显式配置 ``seed-icl-1.0``；
    大模型音色默认对应模型 2.0，使用 ``seed-tts-2.0``，
    模型 1.0 音色(如 ``zh_female_wanwanxiaohe_moon_bigtts``)需显式配置 ``seed-tts-1.0``。

    语音合成大模型 3.0 音色(命名特征 ``multi_*_v3_uranus_bigtts``)走独立的
    HTTP 流式接口(见 ``TTS3_API_VERSION``)，返回 ``seed-tts-3.0`` 作为版本标记。
    """
    _voice = voice.lower()
    if _voice.startswith(("s_", "icl_", "saturn_", "dit_")):
        return "seed-icl-2.0"
    if is_tts3_voice(_voice):
        return TTS3_RESOURCE_ID
    return "seed-tts-2.0"


class VolcEngineTTSConnectionPool(ConnectionPoolBase):

    def __init__(
        self,
        api_key: str,
        resource_id: str = "seed-tts-2.0",
        voice_type: str = "BV001_streaming",
        speed_ratio: float = 1.0,
        volume_ratio: float = 1.0,
        pitch_ratio: float = 1.0,
        **kwargs,
    ):
        super().__init__(pool_name="volcengine_tts", **kwargs)
        self._api_key = api_key
        self._resource_id = resource_id
        self._voice_type = voice_type
        self._speed_ratio = speed_ratio
        self._volume_ratio = volume_ratio
        self._pitch_ratio = pitch_ratio
        self._ping_interval = 30

    async def _create_connection(self) -> Any:
        headers = {
            "X-Api-Key": self._api_key,
            "X-Api-Resource-Id": self._resource_id,
            "X-Api-Connect-Id": str(uuid.uuid4()),
        }
        # 向下游 TTS 服务传播 trace_id
        try:
            _tid = trace_id_var.get()
            if _tid:
                headers["X-Trace-Id"] = _tid
        except Exception:
            pass
        url = "wss://openspeech.bytedance.com/api/v3/tts/unidirectional/stream"
        conn = await asyncio.wait_for(
            websockets.connect(
                url,
                additional_headers=headers,
                max_size=20 * 1024 * 1024,
                ping_interval=self._ping_interval,
                ping_timeout=15,
                open_timeout=self._connection_timeout,
            ),
            timeout=self._connection_timeout,
        )
        return conn

    async def _heartbeat(self, conn: Any) -> None:
        while True:
            if self._closed:
                break
            await asyncio.sleep(self._heartbeat_interval)
            if self._is_ws_closed(conn):
                break
            try:
                await asyncio.wait_for(conn.ping(), timeout=5)
            except Exception:
                break

    def _is_ws_closed(self, conn: Any) -> bool:
        try:
            close_code = getattr(conn, "close_code", None)
            if close_code is not None:
                return True
            return False
        except Exception:
            return True

    async def _is_healthy(self, conn: Any) -> bool:
        if self._is_ws_closed(conn):
            return False
        try:
            return getattr(conn, "open", False)
        except Exception:
            return False

    async def _close_connection(self, conn: Any) -> None:
        try:
            if not self._is_ws_closed(conn):
                await conn.close()
        except Exception as e:
            logger.debug(f"[TTS Pool] 关闭连接异常: {e}")


class TTSSession:

    def __init__(self, gateway: VolcEngineTTSGateway, websocket, session_id: str, pool_wrapper=None):
        self._gateway = gateway
        self._websocket = websocket
        self._session_id = session_id
        self._pool_wrapper = pool_wrapper
        self._seq = 0
        self._closed = False
        self._released = False
        self._close_on_release = False
        self._created_at = time.time()

    @property
    def websocket(self):
        return self._websocket

    @property
    def session_id(self):
        return self._session_id

    def _is_expired(self, max_idle: float = 30.0) -> bool:
        return time.time() - self._created_at > max_idle

    async def _reconnect(self):
        old_ws = self._websocket
        try:
            await old_ws.close()
        except Exception as e:
            logger.debug(f"[TTS] 关闭旧 websocket 异常: {e}")
        with suppress(ValueError):
            self._gateway._active_websockets.remove(old_ws)
        if self._pool_wrapper:
            pool = self._gateway.get_pool(self._gateway._get_pool_config())
            if pool:
                try:
                    await pool.release(self._pool_wrapper)
                except Exception as e:
                    logger.debug(f"[TTS] 重连归还旧连接异常: {e}")
                try:
                    self._pool_wrapper = await pool.acquire(timeout=10.0)
                    self._websocket = self._pool_wrapper.connection
                    self._gateway._active_websockets.append(self._websocket)
                    self._created_at = time.time()
                    self._seq = 0
                    logger.info("[TTS] Session WS 已从连接池重连")
                    return
                except Exception as e:
                    logger.error(f"[TTS] 重连从池取连接失败: {e}")
            self._pool_wrapper = None
        self._websocket = await self._gateway._create_connection()
        self._gateway._active_websockets.append(self._websocket)
        self._created_at = time.time()
        self._seq = 0
        logger.info("[TTS] Session WS 已重连")

    async def synthesize(self, text: str, cancel_event=None) -> AsyncIterator[TTSSynthEvent]:
        if self._closed:
            return

        if len(text) > 500:
            logger.warning(f"[TTS] 文本长度过长: {len(text)}字符")

        self._seq += 1
        seq = self._seq

        request = {
            "user": {"uid": str(uuid.uuid4())},
            "req_params": {
                "speaker": self._gateway.voice_type,
                "audio_params": {
                    "format": self._gateway.audio_format,
                    "sample_rate": self._gateway.sample_rate,
                    "speed_ratio": self._gateway.speed_ratio,
                    "volume_ratio": self._gateway.volume_ratio,
                    "pitch_ratio": self._gateway.pitch_ratio,
                },
                "text": text,
            },
        }
        if self._gateway.enable_subtitle:
            request["req_params"]["audio_params"]["enable_subtitle"] = True
        if self._gateway.explicit_dialect:
            request["req_params"]["explicit_dialect"] = self._gateway.explicit_dialect

        try:
            await full_client_request(self._websocket, json.dumps(request).encode())
        except Exception as e:
            if isinstance(e, websockets.exceptions.ConnectionClosed):
                logger.error(f"[TTS] WS 已断开 #{seq}，尝试重连: {e}")
                try:
                    await self._reconnect()
                    await full_client_request(self._websocket, json.dumps(request).encode())
                except Exception as e2:
                    logger.error(f"[TTS] 重连后发送仍失败 #{seq}: {e2}")
                    self._closed = True
                    self._close_on_release = True
                    return
            else:
                logger.error(f"[TTS] 发送请求失败 #{seq}: {e}")
                self._closed = True
                self._close_on_release = True
                return

        try:
            while True:
                if cancel_event and cancel_event.is_set():
                    logger.info(f"[TTS] 合成 #{seq} 被取消信号中断")
                    self._close_on_release = True
                    return
                try:
                    msg = await asyncio.wait_for(receive_message(self._websocket), timeout=self._gateway._message_timeout)
                except asyncio.TimeoutError:
                    logger.error(f"[TTS] 接收消息超时 #{seq}")
                    self._close_on_release = True
                    return

                if msg.type == MsgType.AudioOnlyServer:
                    if msg.payload:
                        yield TTSSynthEvent("audio", msg.payload)
                elif msg.type == MsgType.FullServerResponse:
                    if msg.event == EventType.TTSSubtitle:
                        yield self._parse_subtitle_event(seq, msg)
                    elif msg.event == EventType.SessionFinished:
                        logger.debug(f"[TTS] 句子 #{seq} 合成完成")
                        return
                    elif msg.event == EventType.SessionFailed:
                        payload_str = msg.payload.decode("utf-8", "ignore") if msg.payload else "Unknown"
                        logger.error(f"[TTS] 合成失败 #{seq}: {payload_str}")
                        self._close_on_release = True
                        return
                elif msg.type == MsgType.Error:
                    payload_str = msg.payload.decode("utf-8", "ignore") if msg.payload else "Unknown"
                    logger.error(f"[TTS] 合成错误 #{seq}: {payload_str}")
                    self._close_on_release = True
                    return

        except (websockets.exceptions.ConnectionClosed, OSError, ConnectionError) as e:
            logger.error(f"[TTS] WS 连接异常 #{seq}: {e}")
            self._closed = True
            self._close_on_release = True
        except asyncio.CancelledError:
            self._close_on_release = True
            raise

    async def synthesize_audio(self, text: str, cancel_event=None) -> AsyncIterator[bytes]:
        """合成并仅产出音频字节（忽略字幕事件），供不关心字级时间戳的调用方使用。"""
        async for event in self.synthesize(text, cancel_event=cancel_event):
            if event.kind == "audio" and event.data:
                yield event.data

    def _parse_subtitle_event(self, seq: int, msg: Message) -> TTSSynthEvent:
        """解析 TTSSubtitle 事件（EventType=364），提取字级时间戳。

        words 时间戳单位为秒，且是整句累计的绝对时间（实测每个子句批次
        的首字 startTime 都大于上一批次末字 endTime，为子句间自然停顿），
        因此直接换算为毫秒即可，无需累加子句偏移。
        """
        try:
            payload = json.loads(msg.payload.decode("utf-8", "ignore"))
            words = payload.get("words") or []
            if not words:
                return TTSSynthEvent("subtitle", {"seq": seq, "words": []})
            word_list = []
            for w in words:
                try:
                    start_ms = int(float(w.get("startTime", 0)) * 1000)
                    end_ms = int(float(w.get("endTime", 0)) * 1000)
                except (TypeError, ValueError):
                    continue
                word_list.append({
                    "word": w.get("word", ""),
                    "start_ms": start_ms,
                    "end_ms": end_ms,
                })
            return TTSSynthEvent("subtitle", {"seq": seq, "words": word_list})
        except Exception as e:
            logger.warning(f"[TTS] 解析字幕事件异常 #{seq}: {e}")
            return TTSSynthEvent("subtitle", {"seq": seq, "words": []})

    async def close(self):
        if self._released:
            return
        self._released = True
        self._closed = True
        if self._pool_wrapper:
            # 连接池模式：不发送 FinishConnection、不关闭 WS，直接归还池供跨轮复用
            pool = self._gateway.get_pool(self._gateway._get_pool_config())
            if pool:
                if self._close_on_release:
                    # 合成异常/中断：连接状态不确定，先关闭再归还（池会检测不健康并清理）
                    try:
                        await self._websocket.close()
                    except Exception as e:
                        logger.debug(f"[TTS] 关闭异常 WS 异常: {e}")
                try:
                    await pool.release(self._pool_wrapper)
                except Exception as e:
                    logger.debug(f"[TTS] 归还连接池异常: {e}")
            self._pool_wrapper = None
            with suppress(ValueError):
                self._gateway._active_websockets.remove(self._websocket)
            logger.info(f"[TTS] Session {self._session_id} 已归还连接池")
            return
        try:
            await finish_connection(self._websocket)
        except Exception as e:
            logger.debug(f"[TTS] finish_connection 异常: {e}")
        try:
            await self._websocket.close()
        except Exception as e:
            logger.debug(f"[TTS] 关闭 websocket 异常: {e}")
        with suppress(ValueError):
            self._gateway._active_websockets.remove(self._websocket)
        logger.info(f"[TTS] Session {self._session_id} 已关闭")


class VolcEngineTTSGateway(TTSRepository):

    # 按配置键隔离的连接池字典（避免跨设备串用其他设备的 api_key 连接池）
    _pools: dict[str, VolcEngineTTSConnectionPool] = {}
    # 已触发过 warm_up 的池键集合
    _pool_warmed: set[str] = set()

    def __init__(self, config: dict | None = None):
        settings = get_settings()
        tts_config = settings.tts
        effective = config or {}

        self.api_version = "2.0"
        self.api_key = effective.get("api_key", tts_config.api_key)
        self.resource_id = effective.get("resource_id", tts_config.resource_id) or get_resource_id(
            effective.get("voice_type", tts_config.voice_type or "BV001_streaming")
        )
        self.voice_type = effective.get("voice_type", tts_config.voice_type or "BV001_streaming")
        # 采样率优先取设备上报的 spk_sample_rate（经 effective["sample_rate"] 传入），
        # 否则用全局配置，默认 24000。火山大模型 TTS 合法值：8000/16000/22050/24000/32000/44100/48000
        try:
            self.sample_rate = int(effective.get("sample_rate") or tts_config.sample_rate or 24000)
        except (ValueError, TypeError):
            self.sample_rate = 24000
        if self.sample_rate not in (8000, 16000, 22050, 24000, 32000, 44100, 48000):
            logger.warning(f"[TTS] 非法采样率 {self.sample_rate}，回退到 24000")
            self.sample_rate = 24000
        self.speed_ratio = effective.get("speed_ratio", tts_config.speed_ratio)
        self.volume_ratio = effective.get("volume_ratio", tts_config.volume_ratio)
        self.pitch_ratio = effective.get("pitch_ratio", tts_config.pitch_ratio)
        self.explicit_dialect = effective.get("explicit_dialect", tts_config.explicit_dialect) or ""
        # 输出音频格式：mp3（默认，兼容现有设备）/ pcm（小智等需要裸 PCM 的场景）
        self.audio_format = str(effective.get("audio_format") or "mp3").lower()
        # 字级字幕依赖 MP3 流解析，PCM 模式关闭字幕，改由时长估算生成时间戳
        self.enable_subtitle = (
            bool(effective.get("enable_subtitle", tts_config.enable_subtitle))
            and self.audio_format == "mp3"
        )
        self._max_retries = 3
        self._ping_interval = 30
        self._connection_timeout = 15
        self._message_timeout = 20
        self._active_websockets: list = []
        self._enable_pool = effective.get("enable_pool", tts_config.enable_pool) and bool(self.api_key)
        # 设备级连接池参数（回退全局）
        self._pool_max_size = effective.get("pool_max_size") or tts_config.pool_max_size
        self._pool_min_size = effective.get("pool_min_size") or tts_config.pool_min_size
        self._pool_heartbeat_interval = effective.get("pool_heartbeat_interval") or tts_config.pool_heartbeat_interval
        self._pool_idle_timeout = effective.get("pool_idle_timeout") or tts_config.pool_idle_timeout
        self._pool_connection_timeout = effective.get("pool_connection_timeout") or tts_config.pool_connection_timeout

    async def aclose(self) -> None:
        """释放本网关实例持有的 WS 连接（服务关闭/设备会话关闭时调用）。

        注意：连接池连接由 close_pool() 统一管理，此处只处理本实例
        直接持有的活跃 websocket（非池会话）。
        """
        for ws in list(self._active_websockets):
            try:
                await ws.close()
            except Exception as e:
                logger.debug(f"[TTS] aclose 关闭 WS 异常: {e}")
        self._active_websockets.clear()

    @classmethod
    def get_pool(cls, config: dict | None = None) -> VolcEngineTTSConnectionPool | None:
        settings = get_settings()
        tts_config = settings.tts

        if config is None:
            config = {
                "api_key": tts_config.api_key,
                "resource_id": tts_config.resource_id,
                "voice_type": tts_config.voice_type,
                "speed_ratio": tts_config.speed_ratio,
                "volume_ratio": tts_config.volume_ratio,
                "pitch_ratio": tts_config.pitch_ratio,
                "enable_pool": tts_config.enable_pool,
                "pool_max_size": tts_config.pool_max_size,
                "pool_min_size": tts_config.pool_min_size,
                "pool_heartbeat_interval": tts_config.pool_heartbeat_interval,
                "pool_idle_timeout": tts_config.pool_idle_timeout,
                "pool_connection_timeout": tts_config.pool_connection_timeout,
            }
        # enable_pool 优先从 config（设备级）读取，回退全局
        enable_pool = config.get("enable_pool", tts_config.enable_pool)
        if not enable_pool:
            return None
        if not config.get("api_key"):
            return None

        # 按当前配置生成稳定的池键：api_key 做短 hash 避免内存中明文暴露
        # 不同设备（api_key/resource_id/voice_type 不同）各自持有独立连接池
        config_key = (
            f"{config.get('api_key', '')}:"
            f"{config.get('resource_id', 'seed-tts-2.0')}:"
            f"{config.get('voice_type', 'BV001_streaming')}"
        )
        pool_key = hashlib.md5(config_key.encode()).hexdigest()

        pool = cls._pools.get(pool_key)
        if pool is None or pool.is_closed:
            # 连接池尺寸参数优先从 config（设备级）读取，回退全局
            pool_config = {
                "max_size": config.get("pool_max_size") or tts_config.pool_max_size,
                "min_size": config.get("pool_min_size") or tts_config.pool_min_size,
                "heartbeat_interval": config.get("pool_heartbeat_interval") or tts_config.pool_heartbeat_interval,
                "idle_timeout": config.get("pool_idle_timeout") or tts_config.pool_idle_timeout,
                "connection_timeout": config.get("pool_connection_timeout") or tts_config.pool_connection_timeout,
            }
            pool = VolcEngineTTSConnectionPool(
                api_key=config.get("api_key", ""),
                resource_id=config.get("resource_id", "seed-tts-2.0"),
                voice_type=config.get("voice_type", "BV001_streaming"),
                speed_ratio=config.get("speed_ratio", 1.0),
                volume_ratio=config.get("volume_ratio", 1.0),
                pitch_ratio=config.get("pitch_ratio", 1.0),
                **pool_config,
            )
            cls._pools[pool_key] = pool
            cls._pool_warmed.discard(pool_key)

        if pool_key not in cls._pool_warmed:
            asyncio.create_task(pool.warm_up())
            cls._pool_warmed.add(pool_key)

        return pool

    @classmethod
    async def close_pool(cls) -> None:
        for pool in list(cls._pools.values()):
            if not pool.is_closed:
                await pool.close()
        cls._pools.clear()
        cls._pool_warmed.clear()

    async def _create_connection(self):
        headers = {
            "X-Api-Key": self.api_key,
            "X-Api-Resource-Id": self.resource_id,
            "X-Api-Connect-Id": str(uuid.uuid4()),
        }
        # 向下游 TTS 服务传播 trace_id
        try:
            _tid = trace_id_var.get()
            if _tid:
                headers["X-Trace-Id"] = _tid
        except Exception:
            pass
        url = "wss://openspeech.bytedance.com/api/v3/tts/unidirectional/stream"

        websocket = await asyncio.wait_for(
            websockets.connect(
                url,
                additional_headers=headers,
                max_size=20 * 1024 * 1024,
                ping_interval=self._ping_interval,
                ping_timeout=15,
                open_timeout=self._connection_timeout,
            ),
            timeout=self._connection_timeout,
        )
        return websocket

    def _get_pool_config(self) -> dict:
        return {
            "api_key": self.api_key,
            "resource_id": self.resource_id,
            "voice_type": self.voice_type,
            "speed_ratio": self.speed_ratio,
            "volume_ratio": self.volume_ratio,
            "pitch_ratio": self.pitch_ratio,
            "enable_pool": self._enable_pool,
            "pool_max_size": self._pool_max_size,
            "pool_min_size": self._pool_min_size,
            "pool_heartbeat_interval": self._pool_heartbeat_interval,
            "pool_idle_timeout": self._pool_idle_timeout,
            "pool_connection_timeout": self._pool_connection_timeout,
        }

    async def probe(self) -> None:
        """连通性探测：建一条 WS 连接（握手即校验鉴权）后立即关闭。"""
        conn = await asyncio.wait_for(self._create_connection(), timeout=10)
        try:
            await conn.close()
        except Exception:
            pass

    async def create_session(self, cancel_event=None, tool_manager=None) -> TTSSession:
        # 连接池模式：从池中取 WS，实现跨轮次复用
        if self._enable_pool:
            pool = self.get_pool(self._get_pool_config())
            if pool is not None:
                try:
                    wrapped = await pool.acquire(timeout=10.0)
                    if cancel_event and cancel_event.is_set():
                        await pool.release(wrapped)
                        raise asyncio.CancelledError("Session creation cancelled")
                    websocket = wrapped.connection
                    self._active_websockets.append(websocket)
                    session_id = str(uuid.uuid4())
                    logger.info(f"[TTS] Session 已建立 (连接池复用): {session_id}")
                    return TTSSession(self, websocket, session_id, pool_wrapper=wrapped)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.error(f"[TTS] 从连接池获取 WS 失败，回退普通建连: {e}")
            else:
                logger.warning("[TTS] 连接池不可用，回退普通模式")

        last_error = None

        for attempt in range(self._max_retries):
            websocket = None
            session_id = str(uuid.uuid4())
            try:
                websocket = await self._create_connection()
                self._active_websockets.append(websocket)

                if cancel_event and cancel_event.is_set():
                    await websocket.close()
                    raise asyncio.CancelledError("Session creation cancelled")

                logger.info(f"[TTS] Session 已建立 (WS 复用): {session_id}")
                return TTSSession(self, websocket, session_id)

            except (websockets.exceptions.ConnectionClosed, asyncio.TimeoutError, OSError, ConnectionError) as e:
                last_error = e
                if attempt < self._max_retries - 1:
                    logger.warning(f"[TTS] 连接异常，正在重试 ({attempt + 1}/{self._max_retries}): {e}")
                    await asyncio.sleep(1.0)
                    continue
                logger.error(f"[TTS] 重试 {self._max_retries} 次后仍失败: {e}")
            except Exception as e:
                logger.error(f"[TTS] 创建 session 异常: {e}")
                raise
            finally:
                if websocket and attempt >= self._max_retries - 1:
                    try:
                        await websocket.close()
                    except Exception as e:
                        logger.debug(f"[TTS] 重试关闭 ws 异常: {e}")
                    with suppress(ValueError):
                        self._active_websockets.remove(websocket)

        if last_error:
            raise last_error
        raise RuntimeError("Failed to create TTS session")

    async def synthesize(self, text: str, **kwargs) -> AsyncIterator[bytes]:
        # 业务指标：TTS 请求计时起点
        _tts_track_start = time.time()
        _tts_track_status = "success"
        try:
            async for chunk in self.synthesize_stream(text, cancel_event=kwargs.get("cancel_event")):
                yield chunk
        except Exception:
            _tts_track_status = "error"
            raise
        finally:
            # 业务指标：TTS 请求结果与耗时
            try:
                get_metrics().track_tts_request("volcengine", _tts_track_status, time.time() - _tts_track_start)
            except Exception:
                pass

    async def close_session(self, session: Any) -> None:
        if session:
            await session.close()

    async def synthesize_stream(self, text: str, cancel_event=None) -> AsyncIterator[bytes]:
        if len(text) > 500:
            logger.warning(f"[TTS] 文本长度过长: {len(text)}字符，可能会导致合成失败")

        websocket = None
        last_error = None

        for attempt in range(self._max_retries):
            try:
                websocket = await self._create_connection()
                self._active_websockets.append(websocket)

                request = {
                    "user": {"uid": str(uuid.uuid4())},
                    "req_params": {
                        "speaker": self.voice_type,
                        "audio_params": {
                            "format": self.audio_format,
                            "sample_rate": self.sample_rate,
                            "speed_ratio": self.speed_ratio,
                            "volume_ratio": self.volume_ratio,
                            "pitch_ratio": self.pitch_ratio,
                        },
                        "text": text,
                    },
                }
                if self.enable_subtitle:
                    request["req_params"]["audio_params"]["enable_subtitle"] = True
                if self.explicit_dialect:
                    request["req_params"]["explicit_dialect"] = self.explicit_dialect

                await full_client_request(websocket, json.dumps(request).encode())
                if attempt > 0:
                    logger.info("[TTS] 重试发送文本合成请求成功")

                while True:
                    if cancel_event and cancel_event.is_set():
                        logger.info("[TTS] 合成被取消信号中断")
                        return
                    try:
                        msg = await asyncio.wait_for(receive_message(websocket), timeout=self._message_timeout)
                    except asyncio.TimeoutError:
                        logger.error("[TTS] 接收消息超时，重新建立连接")
                        raise

                    if msg.type == MsgType.FullServerResponse:
                        if msg.event == EventType.SessionFinished:
                            logger.info("[TTS] 语音合成完成")
                            return
                        elif msg.event == EventType.SessionFailed:
                            payload_str = msg.payload.decode("utf-8", "ignore") if msg.payload else "Unknown"
                            logger.error(f"[TTS] 合成会话失败: {payload_str}")
                            return
                    elif msg.type == MsgType.AudioOnlyServer:
                        if msg.payload:
                            yield msg.payload
                    elif msg.type == MsgType.Error:
                        payload_str = msg.payload.decode("utf-8", "ignore") if msg.payload else "Unknown"
                        logger.error(f"[TTS] 合成错误: {payload_str}")
                        return

            except (websockets.exceptions.ConnectionClosed, asyncio.TimeoutError, OSError, ConnectionError) as e:
                last_error = e
                if attempt < self._max_retries - 1:
                    logger.warning(f"[TTS] 连接异常，正在重试 ({attempt + 1}/{self._max_retries}): {e}")
                    if websocket:
                        try:
                            await websocket.close()
                        except Exception as e:
                            logger.debug(f"[TTS] 合成重试关闭 ws 异常: {e}")
                    await asyncio.sleep(1.0)
                    continue
                logger.error(f"[TTS] 重试 {self._max_retries} 次后仍失败: {e}")
                raise

            except Exception as e:
                logger.error(f"[TTS] 合成异常: {e}")
                raise

            finally:
                if websocket:
                    try:
                        await finish_connection(websocket)
                        await websocket.close()
                    except Exception as e:
                        logger.debug(f"[TTS] 最终重试清理 ws 异常: {e}")
                    with suppress(ValueError):
                        self._active_websockets.remove(websocket)

        if last_error:
            raise last_error

    async def synthesize_stream_with_pool(self, text: str, cancel_event=None) -> AsyncIterator[bytes]:
        if not self._enable_pool:
            async for chunk in self.synthesize_stream(text, cancel_event):
                yield chunk
            return

        pool = self.get_pool(self._get_pool_config())
        if pool is None:
            logger.warning("[TTS] 连接池不可用，回退到普通模式")
            async for chunk in self.synthesize_stream(text, cancel_event):
                yield chunk
            return

        if len(text) > 500:
            logger.warning(f"[TTS] 文本长度过长: {len(text)}字符，可能会导致合成失败")

        wrapped = None

        try:
            wrapped = await pool.acquire(timeout=10.0)
            websocket = wrapped.connection

            request = {
                "user": {"uid": str(uuid.uuid4())},
                "req_params": {
                    "speaker": self.voice_type,
                    "audio_params": {
                        "format": self.audio_format,
                        "sample_rate": self.sample_rate,
                        "speed_ratio": self.speed_ratio,
                        "volume_ratio": self.volume_ratio,
                        "pitch_ratio": self.pitch_ratio,
                    },
                    "text": text,
                },
            }
            if self.enable_subtitle:
                request["req_params"]["audio_params"]["enable_subtitle"] = True
            if self.explicit_dialect:
                request["req_params"]["explicit_dialect"] = self.explicit_dialect

            await full_client_request(websocket, json.dumps(request).encode())

            while True:
                if cancel_event and cancel_event.is_set():
                    logger.info("[TTS] 合成被取消信号中断")
                    return

                try:
                    msg = await asyncio.wait_for(receive_message(websocket), timeout=self._message_timeout)
                except asyncio.TimeoutError:
                    logger.error("[TTS] 接收消息超时")
                    return

                if msg.type == MsgType.FullServerResponse:
                    if msg.event == EventType.SessionFinished:
                        logger.info("[TTS] 语音合成完成")
                        return
                    elif msg.event == EventType.SessionFailed:
                        payload_str = msg.payload.decode("utf-8", "ignore") if msg.payload else "Unknown"
                        logger.error(f"[TTS] 合成会话失败: {payload_str}")
                        return
                elif msg.type == MsgType.AudioOnlyServer:
                    if msg.payload:
                        yield msg.payload
                elif msg.type == MsgType.Error:
                    payload_str = msg.payload.decode("utf-8", "ignore") if msg.payload else "Unknown"
                    logger.error(f"[TTS] 合成错误: {payload_str}")
                    return

        except (websockets.exceptions.ConnectionClosed, asyncio.TimeoutError, OSError, ConnectionError) as e:
            logger.error(f"[TTS] 连接池合成异常: {e}")
            if wrapped:
                await pool.release(wrapped)
                wrapped = None
            async for chunk in self.synthesize_stream(text, cancel_event):
                yield chunk

        except Exception as e:
            logger.error(f"[TTS] 连接池合成异常: {e}")

        finally:
            if wrapped:
                await pool.release(wrapped)

    async def close(self):
        ws_list = list(self._active_websockets)
        self._active_websockets.clear()
        for ws in ws_list:
            try:
                await ws.close()
            except Exception as e:
                logger.debug(f"[TTS] 批量关闭 ws 异常: {e}")
        if ws_list:
            logger.info(f"[TTS] 已关闭 {len(ws_list)} 个活跃连接")


class VoiceGenerator:

    def make_tts_frame(self, session_id: str, audio_data: bytes, status: str = "00") -> bytes:
        sid = session_id.encode("utf-8")
        ss = status.encode("utf-8")
        return sid + ss + audio_data

    def make_end_frame(self, session_id: str, status: str = "03") -> bytes:
        """构造 TTS 结束帧。

        与 esp-ai-idf-client 的 SID_TTS_END_RESTART/SID_TTS_END 语义对齐：
        - status="02"：继续对话（设备 drain 后无缝进入下一轮聆听，不恢复唤醒监听）
        - status="03"：会话结束（设备 drain 后恢复语音唤醒，回到待机）
        """
        sid = session_id.encode("utf-8")
        return sid + status.encode("utf-8")


def create_tts_gateway(config: dict | None = None) -> VolcEngineTTSGateway | VolcEngineTTS3Gateway:
    """按配置创建 TTS 网关。

    语音合成大模型 3.0（``seed-tts-3.0`` / ``doubao-seed-tts-3.0`` 或 3.0 音色）
    走 HTTP 单向流式 JSONL 接口；其余仍走原 WebSocket 单向流式接口。
    """
    settings = get_settings()
    cfg = config or {}
    provider = cfg.get("provider", settings.tts.provider)

    if provider == "volcengine":
        resource_id = cfg.get("resource_id") or settings.tts.resource_id or ""
        voice = cfg.get("voice_type") or settings.tts.voice_type or ""
        if is_tts3(resource_id, voice):
            logger.info(f"[TTS] 使用语音合成大模型 3.0（voice={voice}）")
            return VolcEngineTTS3Gateway(config=cfg)
        return VolcEngineTTSGateway(config=config)

    return VolcEngineTTSGateway(config=config)
