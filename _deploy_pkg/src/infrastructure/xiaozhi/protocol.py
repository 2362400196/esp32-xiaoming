"""小智 AI WebSocket 协议：hello 协商、二进制分帧与下行消息构造。

协议要点（与 xiaozhi-esp32 固件一致）：

- 连接建立后设备先发 JSON ``hello``，服务端须在 10s 内回 ``hello``；
- ``hello.version`` 决定二进制帧格式：
  * v1：裸 Opus 包；
  * v2：16 字节头（version/type/reserved/timestamp/payload_size，大端）+ Opus；
  * v3：4 字节头（type/reserved/payload_size，大端）+ Opus；
- 设备上行 JSON：``listen`` / ``abort`` / ``mcp``；
- 服务端下行 JSON：``stt`` / ``llm`` / ``tts`` / ``mcp`` / ``alert`` / ``system``。
"""
from __future__ import annotations

import struct
import time
from dataclasses import dataclass, field

DEFAULT_SAMPLE_RATE = 16000
DEFAULT_FRAME_DURATION = 60

# 二进制帧类型（v2/v3 头部的 type 字段）
BINARY_TYPE_AUDIO = 0


@dataclass
class HelloInfo:
    """设备 hello 中与本服务相关的字段。"""

    version: int = 1
    transport: str = "websocket"
    audio_format: str = "opus"
    sample_rate: int = DEFAULT_SAMPLE_RATE
    channels: int = 1
    frame_duration: int = DEFAULT_FRAME_DURATION
    features: dict = field(default_factory=dict)
    raw: dict = field(default_factory=dict)


def parse_hello(data: dict) -> HelloInfo:
    """解析设备 hello 消息，字段缺失时使用协议默认值。"""
    audio = data.get("audio_params") or {}
    try:
        version = int(data.get("version") or 1)
    except (TypeError, ValueError):
        version = 1
    try:
        sample_rate = int(audio.get("sample_rate") or DEFAULT_SAMPLE_RATE)
    except (TypeError, ValueError):
        sample_rate = DEFAULT_SAMPLE_RATE
    try:
        channels = int(audio.get("channels") or 1)
    except (TypeError, ValueError):
        channels = 1
    try:
        frame_duration = int(audio.get("frame_duration") or DEFAULT_FRAME_DURATION)
    except (TypeError, ValueError):
        frame_duration = DEFAULT_FRAME_DURATION
    return HelloInfo(
        version=version,
        transport=str(data.get("transport") or "websocket"),
        audio_format=str(audio.get("format") or "opus"),
        sample_rate=sample_rate,
        channels=channels,
        frame_duration=frame_duration,
        features=dict(data.get("features") or {}),
        raw=data,
    )


def build_hello(
    session_id: str,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    frame_duration: int = DEFAULT_FRAME_DURATION,
) -> dict:
    """构造服务端 hello 响应（必须与设备 hello 的音频参数一致）。"""
    return {
        "type": "hello",
        "transport": "websocket",
        "session_id": session_id,
        "audio_params": {
            "format": "opus",
            "sample_rate": sample_rate,
            "channels": 1,
            "frame_duration": frame_duration,
        },
    }


def unpack_audio_frame(version: int, data: bytes) -> bytes | None:
    """按协议版本剥离二进制头，返回 Opus 载荷；数据不完整时返回 None。"""
    if not data:
        return None
    if version <= 1:
        return data
    if version == 2:
        if len(data) < 16:
            return None
        _version, _type, _reserved, _timestamp, payload_size = struct.unpack(">HHIII", data[:16])
        body = data[16:]
        if payload_size and payload_size <= len(body):
            return body[:payload_size]
        return body or None
    if version == 3:
        if len(data) < 4:
            return None
        _type, _reserved, payload_size = struct.unpack(">BBH", data[:4])
        body = data[4:]
        if payload_size and payload_size <= len(body):
            return body[:payload_size]
        return body or None
    # 未知版本：按裸 Opus 处理，尽量兼容
    return data


def pack_audio_frame(version: int, opus_data: bytes, timestamp_ms: int | None = None) -> bytes:
    """按协议版本封装 Opus 包为下行二进制帧。"""
    if version <= 1:
        return opus_data
    if version == 2:
        ts = int(time.time() * 1000) if timestamp_ms is None else int(timestamp_ms)
        header = struct.pack(">HHIII", 2, BINARY_TYPE_AUDIO, 0, ts & 0xFFFFFFFF, len(opus_data))
        return header + opus_data
    if version == 3:
        header = struct.pack(">BBH", BINARY_TYPE_AUDIO, 0, len(opus_data))
        return header + opus_data
    return opus_data


def msg_stt(text: str) -> dict:
    return {"type": "stt", "text": text}


def msg_llm(text: str = "", emotion: str | None = None) -> dict:
    payload: dict = {"type": "llm"}
    if emotion:
        payload["emotion"] = emotion
    if text:
        payload["text"] = text
    return payload


def msg_tts(state: str, text: str | None = None) -> dict:
    """构造 TTS 状态消息：start / stop / sentence_start。"""
    payload: dict = {"type": "tts", "state": state}
    if text:
        payload["text"] = text
    return payload


def msg_alert(status: str, message: str, emotion: str | None = None) -> dict:
    payload: dict = {"type": "alert", "status": status, "message": message}
    if emotion:
        payload["emotion"] = emotion
    return payload


def msg_mcp(payload: dict) -> dict:
    return {"type": "mcp", "payload": payload}


def mcp_result(request_id, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def mcp_error(request_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


__all__ = [
    "BINARY_TYPE_AUDIO",
    "DEFAULT_FRAME_DURATION",
    "DEFAULT_SAMPLE_RATE",
    "HelloInfo",
    "build_hello",
    "mcp_error",
    "mcp_result",
    "msg_alert",
    "msg_llm",
    "msg_mcp",
    "msg_stt",
    "msg_tts",
    "pack_audio_frame",
    "parse_hello",
    "unpack_audio_frame",
]
