"""语音合成大模型 3.0（Seed TTS 3.0）单元测试

覆盖范围：
- 3.0 版本识别（resolve_tts_api_version / is_tts3 / get_resource_id）
- 3.0 请求体构造（build_tts3_request：音色格式、采样率、语速/音调、方言）
- 3.0 URL 构造（voice_id 路径编码）
- alignment 事件解析（字级时间戳）
- VolcEngineTTS3Session.synthesize 的 JSONL 事件流处理（httpx MockTransport）
- 鉴权失败（未开通 3.0 / Key 无权限）的错误归因、熔断与 2.0 兜底
- create_tts_gateway 工厂按音色路由到 3.0 网关
"""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from src.interfaces.tts_gateways import (
    TTS3_MODEL_ID,
    TTSSynthEvent,
    VolcEngineTTS3Gateway,
    VolcEngineTTS3Session,
    VolcEngineTTSGateway,
    build_tts3_request,
    build_tts3_url,
    create_tts_gateway,
    get_resource_id,
    is_tts3,
    is_tts3_auth_blocked,
    parse_tts3_alignment,
    resolve_tts_api_version,
    tts3_auth_hint,
    tts3_language_code,
)

V3_VOICE = "multi_female_tuanzi_v3_uranus_bigtts"
V2_VOICE = "zh_female_xiaohe_uranus_bigtts"


def make_mock_settings():
    settings = MagicMock()
    settings.tts.api_key = "test-tts-key"
    settings.tts.resource_id = ""
    settings.tts.voice_type = V2_VOICE
    settings.tts.sample_rate = 24000
    settings.tts.speed_ratio = 1.0
    settings.tts.volume_ratio = 1.0
    settings.tts.pitch_ratio = 1.0
    settings.tts.explicit_dialect = ""
    settings.tts.enable_subtitle = True
    settings.tts.provider = "volcengine"
    settings.tts.enable_pool = False
    settings.tts.pool_max_size = 10
    settings.tts.pool_min_size = 0
    settings.tts.pool_heartbeat_interval = 30
    settings.tts.pool_idle_timeout = 300
    settings.tts.pool_connection_timeout = 15
    return settings


# ─── 版本识别 ──────────────────────────────────────────────

class TestVersionDetection:
    def test_v3_voice_detected(self):
        assert is_tts3("", V3_VOICE) is True
        assert resolve_tts_api_version("", V3_VOICE) == "3.0"

    def test_v2_voice_uses_v2_api(self):
        assert is_tts3("", V2_VOICE) is False
        assert resolve_tts_api_version("seed-tts-2.0", V2_VOICE) == "2.0"

    def test_explicit_resource_id(self):
        assert is_tts3("seed-tts-3.0", "") is True
        assert is_tts3("doubao-seed-tts-3.0", "") is True
        assert is_tts3("seed-tts-3.0-concurr", "") is True
        assert is_tts3("seed-icl-2.0", "") is False

    def test_v3_voice_wins_over_stale_resource_id(self):
        # 3.0 音色无法在 2.0 接口合成：残留的旧 resource_id 不应把请求拉回 2.0
        assert resolve_tts_api_version("seed-tts-2.0", V3_VOICE) == "3.0"

    def test_get_resource_id_for_v3_voice(self):
        assert get_resource_id(V3_VOICE) == "seed-tts-3.0"
        assert get_resource_id(V2_VOICE) == "seed-tts-2.0"
        assert get_resource_id("S_clone") == "seed-icl-2.0"


# ─── 鉴权错误归因与兜底 ────────────────────────────────────

class TestAuthErrorHandling:
    RESOURCE_DENIED = {
        "event": "error",
        "error": {
            "type": "authorization_error",
            "code": "forbidden",
            "message": "[resource_id=volc.seedtts3.default] requested resource not granted",
        },
    }

    def test_resource_not_granted_hint(self):
        hint = tts3_auth_hint(403, self.RESOURCE_DENIED)
        assert "3.0" in hint and "开通" in hint
        assert "volc.seedtts3.default" in hint

    def test_invalid_api_key_hint(self):
        hint = tts3_auth_hint(401, {"error": {"code": "invalid_api_key"}})
        assert "API Key" in hint
        assert "无效" in hint

    def test_non_auth_error_has_no_hint(self):
        assert tts3_auth_hint(500, {"error": {"code": "internal"}}) == ""

    def test_fallback_follows_global_v1_voice(self):
        settings = make_mock_settings()
        settings.tts.voice_type = "zh_female_wanwanxiaohe_moon_bigtts"
        settings.tts.resource_id = "seed-tts-1.0"
        with patch("src.interfaces.tts_gateways.get_settings", return_value=settings):
            gateway = VolcEngineTTS3Gateway({"api_key": "k", "voice_type": V3_VOICE})
        assert gateway.fallback_voice == "zh_female_wanwanxiaohe_moon_bigtts"
        assert gateway.fallback_resource_id == "seed-tts-1.0"

    def test_fallback_voice_derives_its_own_resource(self):
        settings = make_mock_settings()
        settings.tts.resource_id = "seed-tts-1.0"  # 全局是 1.0，但显式换了 2.0 音色
        with patch("src.interfaces.tts_gateways.get_settings", return_value=settings):
            gateway = VolcEngineTTS3Gateway({
                "api_key": "k",
                "voice_type": V3_VOICE,
                "fallback_voice": V2_VOICE,
            })
        assert gateway.fallback_voice == V2_VOICE
        assert gateway.fallback_resource_id == "seed-tts-2.0"


# ─── URL / 请求体 ──────────────────────────────────────────

class TestRequestBuilding:
    def test_url_contains_voice_path(self):
        url = build_tts3_url(V3_VOICE, "https://voice.cn-beijing.volces.com/")
        assert url == (
            "https://voice.cn-beijing.volces.com/api/v3/text-to-speech/"
            f"{V3_VOICE}/streaming"
        )

    def test_url_encodes_voice(self):
        url = build_tts3_url("a b/c", "https://example.com")
        assert url.endswith("/a%20b%2Fc/streaming")

    def test_default_payload(self):
        payload = build_tts3_request({"audio_format": "mp3", "sample_rate": 24000}, "你好")
        assert payload["text"] == "你好"
        assert payload["model_id"] == TTS3_MODEL_ID
        assert payload["output_format"] == {
            "format": "mp3", "sample_rate": 24000, "bit_rate": 64000,
        }
        # 默认语速/音量/音调不传，避免覆盖服务端默认效果
        assert "voice_settings" not in payload
        assert "enable_subtitle" not in payload

    def test_pcm_payload_drops_bit_rate(self):
        payload = build_tts3_request(
            {"audio_format": "pcm", "sample_rate": 16000}, "hello"
        )
        assert payload["output_format"] == {"format": "pcm", "sample_rate": 16000}

    def test_opus_forces_48k(self):
        payload = build_tts3_request({"audio_format": "ogg_opus", "sample_rate": 16000}, "hi")
        assert payload["output_format"]["sample_rate"] == 48000
        assert payload["output_format"]["bit_rate"] == 64000

    def test_unknown_format_falls_back_to_mp3(self):
        payload = build_tts3_request({"audio_format": "wav"}, "hi")
        assert payload["output_format"]["format"] == "mp3"

    def test_voice_settings_and_pitch_semitones(self):
        payload = build_tts3_request(
            {"speed_ratio": 1.2, "volume_ratio": 0.8, "pitch_ratio": 2.0}, "hi"
        )
        settings = payload["voice_settings"]
        assert settings["speed"] == 1.2
        assert settings["volume"] == 0.8
        # 2.0 的 pitch_ratio=2.0（高八度）→ 3.0 的 +12 半音
        assert settings["pitch"] == 12

    def test_pitch_ratio_one_is_omitted(self):
        payload = build_tts3_request({"pitch_ratio": 1.0}, "hi")
        assert "voice_settings" not in payload

    def test_dialect_mapped_to_language_code(self):
        assert tts3_language_code("sichuan") == "zh-CN-x-sichuan"
        payload = build_tts3_request({"explicit_dialect": "sichuan"}, "hi")
        assert payload["language_code"] == "zh-CN-x-sichuan"

    def test_unknown_dialect_ignored(self):
        assert tts3_language_code("klingon") == ""
        payload = build_tts3_request({"explicit_dialect": "klingon"}, "hi")
        assert "language_code" not in payload

    def test_enable_subtitle(self):
        payload = build_tts3_request({"enable_subtitle": True}, "hi")
        assert payload["enable_subtitle"] is True


# ─── 字幕解析 ──────────────────────────────────────────────

class TestAlignmentParsing:
    def test_words_converted_to_ms(self):
        event = parse_tts3_alignment(2, {
            "words": [
                {"word": "今天", "startTime": 0.08, "endTime": 0.38},
                {"word": "天气", "startTime": 0.38, "endTime": 0.72},
            ]
        })
        assert event.kind == "subtitle"
        assert event.data["seq"] == 2
        assert event.data["words"][0] == {"word": "今天", "start_ms": 80, "end_ms": 380}

    def test_empty_words_returns_none(self):
        assert parse_tts3_alignment(1, {"words": []}) is None
        assert parse_tts3_alignment(1, {}) is None


# ─── Session 事件流 ────────────────────────────────────────

class TestTTS3Session:
    def _make_gateway(self, api_key: str = "k"):
        with patch("src.interfaces.tts_gateways.get_settings", return_value=make_mock_settings()):
            return VolcEngineTTS3Gateway({
                "api_key": api_key,
                "voice_type": V3_VOICE,
                "resource_id": "seed-tts-3.0",
                "enable_subtitle": True,
            })

    async def test_synthesize_yields_audio_and_subtitle(self):
        import base64

        gateway = self._make_gateway()
        session = VolcEngineTTS3Session(gateway)

        lines = [
            json.dumps({"event": "ready", "session_id": "s1"}),
            json.dumps({"event": "audio", "audio": base64.b64encode(b"AAA").decode()}),
            json.dumps({"event": "alignment", "words": [
                {"word": "你", "startTime": 0.0, "endTime": 0.2},
            ]}),
            json.dumps({"event": "audio", "audio": base64.b64encode(b"BBB").decode()}),
            json.dumps({"event": "final", "is_final": True,
                        "reason": "TTS_STREAM_FINAL_REASON_CLOSED"}),
            # final 之后不应再被处理
            json.dumps({"event": "audio", "audio": base64.b64encode(b"CCC").decode()}),
        ]
        body = ("\n".join(lines) + "\n").encode()

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.headers["X-Api-Key"] == "k"
            assert "/api/v3/text-to-speech/" in str(request.url)
            assert json.loads(request.content)["model_id"] == TTS3_MODEL_ID
            return httpx.Response(200, content=body)

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with patch("src.interfaces.tts_gateways.get_tts3_client",
                   new=AsyncMock(return_value=client)):
            events = [e async for e in session.synthesize("你好")]

        audio = [e.data for e in events if e.kind == "audio"]
        subtitles = [e for e in events if e.kind == "subtitle"]
        assert audio == [b"AAA", b"BBB"]
        assert len(subtitles) == 1
        assert subtitles[0].data["words"][0]["word"] == "你"
        await client.aclose()

    async def test_http_error_is_logged_not_raised(self):
        gateway = self._make_gateway()
        session = VolcEngineTTS3Session(gateway)

        # 500 属于服务端临时错误（非鉴权类），不触发兜底、不抛给上层
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, content=b'{"event":"error","error":{"code":"internal"}}')

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with patch("src.interfaces.tts_gateways.get_tts3_client",
                   new=AsyncMock(return_value=client)):
            events = [e async for e in session.synthesize("你好")]
        assert events == []
        await client.aclose()

    async def test_forbidden_falls_back_to_v2(self):
        """未开通 3.0（403 resource not granted）时自动用 2.0 兜底出音频。"""
        gateway = self._make_gateway(api_key="key-forbidden-1")
        session = VolcEngineTTS3Session(gateway)
        calls = {"http": 0}

        body = json.dumps({
            "event": "error",
            "error": {
                "type": "authorization_error",
                "code": "forbidden",
                "message": "[resource_id=volc.seedtts3.default] requested resource not granted",
            },
        }).encode()

        def handler(request: httpx.Request) -> httpx.Response:
            calls["http"] += 1
            return httpx.Response(403, content=body)

        class FakeFallbackSession:
            async def synthesize(self, text, cancel_event=None, **kwargs):
                yield TTSSynthEvent("audio", b"FALLBACK")
                yield TTSSynthEvent("audio", b"AUDIO")

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with patch("src.interfaces.tts_gateways.get_tts3_client",
                   new=AsyncMock(return_value=client)), \
                patch.object(gateway, "get_fallback_session",
                             new=AsyncMock(return_value=FakeFallbackSession())):
            events = [e async for e in session.synthesize("你好")]

        assert [e.data for e in events] == [b"FALLBACK", b"AUDIO"]
        assert calls["http"] == 1
        # 鉴权失败后进入熔断窗口
        assert is_tts3_auth_blocked(gateway.api_key, gateway.voice_type) is True
        await client.aclose()

    async def test_auth_block_skips_http_on_next_sentence(self):
        """熔断窗口内不再请求 3.0 接口，直接用兜底。"""
        gateway = self._make_gateway(api_key="key-forbidden-2")
        session = VolcEngineTTS3Session(gateway)
        calls = {"http": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["http"] += 1
            return httpx.Response(403, content=b'{"event":"error","error":'
                                                   b'{"code":"forbidden","message":"not granted"}}')

        class FakeFallbackSession:
            async def synthesize(self, text, cancel_event=None, **kwargs):
                yield TTSSynthEvent("audio", b"FB")

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with patch("src.interfaces.tts_gateways.get_tts3_client",
                   new=AsyncMock(return_value=client)), \
                patch.object(gateway, "get_fallback_session",
                             new=AsyncMock(return_value=FakeFallbackSession())):
            first = [e async for e in session.synthesize("第一句")]
            second = [e async for e in session.synthesize("第二句")]

        assert [e.data for e in first] == [b"FB"]
        assert [e.data for e in second] == [b"FB"]
        assert calls["http"] == 1
        await client.aclose()

    async def test_probe_raises_actionable_error_on_forbidden(self):
        """管理端探测要能直接暴露「未开通 3.0」，而不是把 403 当连通。"""
        gateway = self._make_gateway(api_key="key-probe-1")
        body = json.dumps({
            "event": "error",
            "error": {
                "type": "authorization_error",
                "code": "forbidden",
                "message": "[resource_id=volc.seedtts3.default] requested resource not granted",
            },
        }).encode()

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(403, content=body)

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with patch("src.interfaces.tts_gateways.get_tts3_client",
                   new=AsyncMock(return_value=client)):
            with pytest.raises(RuntimeError) as exc:
                await gateway.probe()
        assert "3.0" in str(exc.value)
        assert "开通" in str(exc.value)
        await client.aclose()

    async def test_error_event_stops_stream(self):
        gateway = self._make_gateway()
        session = VolcEngineTTS3Session(gateway)
        body = (json.dumps({"event": "error", "error": {"code": 45000010, "message": "bad"}}) + "\n").encode()

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=body)

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with patch("src.interfaces.tts_gateways.get_tts3_client",
                   new=AsyncMock(return_value=client)):
            events = [e async for e in session.synthesize("你好")]
        assert events == []
        await client.aclose()

    async def test_empty_text_skipped(self):
        gateway = self._make_gateway()
        session = VolcEngineTTS3Session(gateway)
        assert [e async for e in session.synthesize("   ")] == []


# ─── 工厂路由 ──────────────────────────────────────────────

class TestFactory:
    def test_v3_voice_routes_to_tts3_gateway(self):
        with patch("src.interfaces.tts_gateways.get_settings", return_value=make_mock_settings()):
            gateway = create_tts_gateway({"voice_type": V3_VOICE, "api_key": "k"})
        assert isinstance(gateway, VolcEngineTTS3Gateway)
        assert gateway.voice_type == V3_VOICE

    def test_v2_voice_routes_to_legacy_gateway(self):
        with patch("src.interfaces.tts_gateways.get_settings", return_value=make_mock_settings()):
            gateway = create_tts_gateway({"voice_type": V2_VOICE, "api_key": "k"})
        assert isinstance(gateway, VolcEngineTTSGateway)

    def test_tts3_gateway_has_pipeline_attributes(self):
        with patch("src.interfaces.tts_gateways.get_settings", return_value=make_mock_settings()):
            gateway = create_tts_gateway({
                "voice_type": V3_VOICE, "api_key": "k", "audio_format": "mp3",
                "sample_rate": 16000,
            })
        # pipeline/sender 会读这两个属性决定帧格式
        assert gateway.audio_format == "mp3"
        assert gateway.sample_rate == 16000
        assert VolcEngineTTS3Gateway._pools == {}


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
