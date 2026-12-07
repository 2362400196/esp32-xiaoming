"""小智 AI 协议接入测试：编解码、协议分帧、通道映射与 OTA 接口。"""
from __future__ import annotations

import asyncio
import json
import math
import struct

import pytest

from src.infrastructure.xiaozhi import protocol
from src.infrastructure.xiaozhi.channel import XiaozhiChannel
from src.infrastructure.xiaozhi.codec import (
    FRAME_BYTES,
    OpusDecoder,
    OpusEncoder,
    is_available,
)

# ─────────────────────────── 协议 ───────────────────────────


class TestProtocol:
    def test_parse_hello_defaults(self):
        info = protocol.parse_hello({"type": "hello"})
        assert info.version == 1
        assert info.sample_rate == 16000
        assert info.channels == 1
        assert info.frame_duration == 60

    def test_parse_hello_v2(self):
        info = protocol.parse_hello({
            "type": "hello",
            "version": 2,
            "transport": "websocket",
            "audio_params": {"format": "opus", "sample_rate": 16000, "channels": 1, "frame_duration": 60},
            "features": {"mcp": True},
        })
        assert info.version == 2
        assert info.features == {"mcp": True}

    def test_build_hello(self):
        msg = protocol.build_hello("abcd1234", 16000, 60)
        assert msg["type"] == "hello"
        assert msg["session_id"] == "abcd1234"
        assert msg["audio_params"]["format"] == "opus"
        assert msg["audio_params"]["frame_duration"] == 60

    @pytest.mark.parametrize("version", [1, 2, 3])
    def test_pack_unpack_roundtrip(self, version):
        payload = b"\x01\x02\x03opus"
        packed = protocol.pack_audio_frame(version, payload)
        assert protocol.unpack_audio_frame(version, packed) == payload

    def test_unpack_v2_uses_payload_size(self):
        packed = protocol.pack_audio_frame(2, b"abc")
        assert protocol.unpack_audio_frame(2, packed + b"trailing") == b"abc"

    def test_unpack_incomplete_headers(self):
        assert protocol.unpack_audio_frame(2, b"\x00\x02") is None
        assert protocol.unpack_audio_frame(3, b"\x00") is None

    def test_msg_builders(self):
        assert protocol.msg_stt("你好") == {"type": "stt", "text": "你好"}
        assert protocol.msg_llm("你好", "happy") == {"type": "llm", "text": "你好", "emotion": "happy"}
        assert protocol.msg_tts("stop") == {"type": "tts", "state": "stop"}


# ─────────────────────────── Opus 编解码 ───────────────────────────


@pytest.mark.skipif(not is_available(), reason="libopus 不可用")
class TestOpusCodec:
    def test_encode_decode_roundtrip(self):
        samples = 960
        pcm = b"".join(
            struct.pack("<h", int(6000 * math.sin(2 * math.pi * 440 * i / 16000)))
            for i in range(samples)
        )
        encoder = OpusEncoder()
        decoder = OpusDecoder()
        try:
            opus = encoder.encode(pcm)
            assert 0 < len(opus) < len(pcm)
            decoded = decoder.decode(opus)
            assert len(decoded) == FRAME_BYTES
        finally:
            encoder.close()
            decoder.close()

    def test_encoder_pads_short_frame(self):
        encoder = OpusEncoder()
        try:
            opus = encoder.encode(b"\x00\x00" * 100)
            assert opus
        finally:
            encoder.close()


# ─────────────────────────── 通道映射 ───────────────────────────


def _drain_queue(queue: asyncio.Queue) -> list[dict]:
    items = []
    while not queue.empty():
        items.append(queue.get_nowait())
        queue.task_done()
    return items


class TestChannelMapping:
    def _channel(self, **kwargs) -> XiaozhiChannel:
        channel = XiaozhiChannel(**kwargs)
        channel.connected = True
        return channel

    @pytest.mark.asyncio
    async def test_asr_text_to_stt(self):
        channel = self._channel()
        await channel.send_json({"type": "instruct", "command_id": "on_iat_cb", "data": "今天天气"})
        sent = [m["data"] for m in _drain_queue(channel._hi)]
        assert sent == [{"type": "stt", "text": "今天天气"}]

    @pytest.mark.asyncio
    async def test_llm_text_to_llm(self):
        channel = self._channel()
        payload = json.dumps({"text": "你好呀", "duration_ms": 500, "seq": 1}, ensure_ascii=False)
        await channel.send_json({"type": "instruct", "command_id": "on_llm_cb", "data": payload})
        sent = [m["data"] for m in _drain_queue(channel._hi)]
        assert sent == [{"type": "llm", "text": "你好呀"}]

    @pytest.mark.asyncio
    async def test_emotion_mapped_to_english(self):
        channel = self._channel()
        await channel.send_json({"type": "emotion", "data": "快乐"})
        sent = [m["data"] for m in _drain_queue(channel._hi)]
        assert sent == [{"type": "llm", "emotion": "happy"}]

    @pytest.mark.asyncio
    async def test_tts_chunk_start_to_tts_start(self):
        channel = self._channel()
        await channel.send_json({"type": "session_status", "status": "tts_chunk_start"})
        sent = [m["data"] for m in _drain_queue(channel._hi)]
        assert sent == [{"type": "tts", "state": "start"}]

    @pytest.mark.asyncio
    async def test_unknown_messages_ignored(self):
        channel = self._channel()
        await channel.send_json({"type": "play_audio", "tts_task_id": "0001"})
        await channel.send_json({"type": "session_status", "status": "iat_start"})
        await channel.send_text("session_end")
        assert _drain_queue(channel._hi) == []
        assert _drain_queue(channel._lo) == []

    @pytest.mark.asyncio
    @pytest.mark.skipif(not is_available(), reason="libopus 不可用")
    async def test_pcm_frame_encoded_to_opus_binary(self):
        channel = self._channel(version=2)
        pcm = b"\x00\x01" * 960  # 1920 字节 PCM16
        await channel.send_bytes(b"0000" + b"00" + pcm)
        items = _drain_queue(channel._lo)
        assert len(items) == 1
        opus = protocol.unpack_audio_frame(2, items[0]["data"])
        assert opus
        decoder = OpusDecoder()
        try:
            assert len(decoder.decode(opus)) == FRAME_BYTES
        finally:
            decoder.close()

    @pytest.mark.asyncio
    async def test_end_frame_stops_playback_immediately(self):
        ended = []
        channel = self._channel(version=1, on_playback_end=lambda: ended.append(True))
        await channel.send_bytes(b"0010" + b"03")
        sent = [m["data"] for m in _drain_queue(channel._hi)]
        assert {"type": "tts", "state": "stop"} in sent
        assert ended == [True]

    @pytest.mark.asyncio
    async def test_mp3_payload_is_ignored_without_crash(self):
        channel = self._channel(version=1)
        await channel.send_bytes(b"0010" + b"00" + b"ID3" + b"\x00" * 100)
        assert _drain_queue(channel._lo) == []


# ─────────────────────────── OTA 接口 ───────────────────────────


class TestXiaozhiOta:
    @pytest.fixture()
    def client(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from src.infrastructure.routes.xiaozhi import router

        app = FastAPI()
        app.include_router(router)
        return TestClient(app)

    def test_ota_returns_websocket_config(self, client):
        resp = client.post(
            "/xiaozhi/ota/",
            headers={"Device-Id": "AA:BB:CC:DD:EE:FF", "User-Agent": "esp32-s3/1.0.0"},
            json={"application": {"version": "1.0.0"}, "board": "esp32-s3"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["websocket"]["url"].endswith("/xiaozhi/v1/")
        assert data["firmware"]["version"] == "1.0.0"
        assert "mqtt" not in data
        assert data["server_time"]["timestamp"] > 0

    def test_ota_rejects_missing_device_id(self, client):
        resp = client.post("/xiaozhi/ota/", json={})
        assert resp.status_code == 400

    def test_activate_returns_success(self, client):
        resp = client.post("/xiaozhi/ota/activate")
        assert resp.status_code == 200
        assert resp.json()["code"] == 200


# ─────────────────────────── 处理器 ───────────────────────────


class TestHandlerMessages:
    def _handler(self):
        from src.infrastructure.xiaozhi.handler import XiaozhiSessionHandler

        handler = XiaozhiSessionHandler(None, "xiao_test", "AA:BB:CC:DD:EE:FF", "", "trace")
        handler.channel = XiaozhiChannel()
        handler.channel.connected = True
        return handler

    @pytest.mark.asyncio
    async def test_hello_reply(self):
        handler = self._handler()
        handler.session = type("S", (), {"session_id": "abcd1234"})()
        await handler._handle_text(
            json.dumps({"type": "hello", "version": 2, "audio_params": {"sample_rate": 16000}})
        )
        sent = [m["data"] for m in _drain_queue(handler.channel._hi)]
        assert handler.channel.version == 2
        assert sent[0]["type"] == "hello"
        assert sent[0]["session_id"] == "abcd1234"

    @pytest.mark.asyncio
    async def test_mcp_initialize(self):
        handler = self._handler()
        await handler._handle_text(json.dumps({
            "type": "mcp",
            "payload": {"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        }))
        sent = [m["data"] for m in _drain_queue(handler.channel._hi)]
        assert sent[0]["type"] == "mcp"
        assert sent[0]["payload"]["id"] == 1
        assert sent[0]["payload"]["result"]["protocolVersion"]

    @pytest.mark.asyncio
    async def test_mcp_unknown_method_returns_error(self):
        handler = self._handler()
        await handler._handle_text(json.dumps({
            "type": "mcp",
            "payload": {"jsonrpc": "2.0", "id": 7, "method": "tools/call"},
        }))
        sent = [m["data"] for m in _drain_queue(handler.channel._hi)]
        assert sent[0]["payload"]["error"]["code"] == -32601

    @pytest.mark.asyncio
    @pytest.mark.skipif(not is_available(), reason="libopus 不可用")
    async def test_binary_feeds_session_pcm(self):
        from unittest.mock import AsyncMock, MagicMock

        handler = self._handler()
        handler.channel.version = 1
        session = MagicMock()
        session.can_queue_audio = MagicMock(return_value=True)
        session.queue_audio = AsyncMock()
        handler.session = session

        encoder = OpusEncoder()
        try:
            pcm = b"\x00\x01" * 960
            opus = encoder.encode(pcm)
        finally:
            encoder.close()
        await handler._handle_binary(opus)
        assert session.queue_audio.await_count == 1
        fed = session.queue_audio.await_args.args[0]
        assert len(fed) == FRAME_BYTES

    @pytest.mark.asyncio
    async def test_listen_start_starts_asr(self):
        from unittest.mock import AsyncMock, MagicMock

        from src.domain.entities import SessionState

        handler = self._handler()
        session = MagicMock()
        session.tts_playing = False
        session.runtime.asr_task = None
        session.runtime.audio_queue = None
        handler.session = session
        handler.asr_client = MagicMock()
        handler.fsm = MagicMock()
        handler.fsm.get = MagicMock(return_value=SessionState.IDLE)
        handler.fsm.set = AsyncMock()
        handler._start_asr_session = MagicMock()

        await handler._handle_listen({"state": "start", "mode": "auto"})
        handler.fsm.set.assert_awaited_once_with(SessionState.ASR)
        handler._start_asr_session.assert_called_once()

    @pytest.mark.asyncio
    async def test_listen_stop_triggers_vad_end(self):
        from unittest.mock import AsyncMock, MagicMock

        handler = self._handler()
        session = MagicMock()
        session.runtime.asr_processed = False
        handler.session = session
        handler.on_vad_end = AsyncMock()

        await handler._handle_listen({"state": "stop"})
        await asyncio.sleep(0)
        handler.on_vad_end.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_abort_interrupts_and_resets(self):
        from unittest.mock import AsyncMock, MagicMock

        from src.domain.entities import SessionState

        handler = self._handler()
        session = MagicMock()
        session.interrupt = AsyncMock()
        handler.session = session
        handler.fsm = MagicMock()
        handler.fsm.set = AsyncMock()

        await handler._handle_abort({"reason": "wake_word_detected"})
        handler.fsm.set.assert_awaited_once_with(SessionState.IDLE)
        session.interrupt.assert_awaited_once()
