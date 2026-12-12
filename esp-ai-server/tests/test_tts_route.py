"""统一 TTS 路由（tts_factory）单元测试。

覆盖要点：
- 插件优先、内置回退的选择顺序
- 新 provider（腾讯这类非 api_key 字段）的凭据要能被取到
- 该 provider 既无插件也无内置实现时，明确返回 None（不静默回退到火山）
- synthesize_once 兼容内置/插件两种 session API
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.interfaces.tts_factory import (
    TTSRoute,
    build_tts_route,
    stream_audio,
    synthesize_once,
)


def _device(tts_type="volcengine", block=None, enabled=None):
    """构造最小的设备配置替身（只实现路由需要的接口）。"""
    block = block if block is not None else {}
    return SimpleNamespace(
        tts_type=tts_type,
        enabled_plugins=enabled,
        get_tts_config=lambda provider=None: dict(block),
    )


def _settings():
    s = MagicMock()
    s.tts.provider = "volcengine"
    s.tts.api_key = "global_key"
    s.tts.resource_id = "seed-tts-2.0"
    s.tts.voice_type = "global_voice"
    s.tts.speed_ratio = 1.0
    s.tts.volume_ratio = 1.0
    s.tts.pitch_ratio = 1.0
    s.tts.explicit_dialect = ""
    s.tts.sample_rate = 24000
    s.tts.enable_pool = True
    s.tts.enable_subtitle = True
    return s


# ============================================================
# build_tts_route
# ============================================================


class TestBuildTtsRoute:
    def test_plugin_preferred(self):
        """有插件时优先用插件，且 provider 来自设备的 tts_type"""
        gw = MagicMock()
        device = _device("volcengine", {"api_key": "k", "voice_type": "v"})
        with patch("src.interfaces.tts_factory.get_settings", return_value=_settings()), \
                patch("src.interfaces.tts_factory.create_plugin_tts_gateway",
                      return_value=gw) as mock_plugin, \
                patch("src.interfaces.tts_factory.create_tts_gateway") as mock_builtin:
            route = build_tts_route(device)
        assert route is not None
        assert route.is_plugin is True
        assert route.provider == "volcengine"
        assert route.gateway is gw
        mock_builtin.assert_not_called()
        assert mock_plugin.call_args.kwargs["config"]["provider"] == "volcengine"

    def test_new_provider_uses_its_own_credential_fields(self):
        """腾讯 provider 的凭据是 app_id/secret_id/secret_key，不能被 api_key 逻辑吞掉"""
        gw = MagicMock()
        block = {"app_id": "1300000000", "secret_id": "sid", "secret_key": "skey"}
        device = _device("tencent", block)
        with patch("src.interfaces.tts_factory.get_settings", return_value=_settings()), \
                patch("src.interfaces.tts_factory.create_plugin_tts_gateway", return_value=gw):
            route = build_tts_route(device)
        assert route.provider == "tencent"
        assert route.config["secret_id"] == "sid"
        assert route.config["secret_key"] == "skey"
        assert route.config["app_id"] == "1300000000"

    def test_fallback_to_builtin_for_volcengine(self):
        """没有插件时火山回退内置网关"""
        builtin = MagicMock()
        device = _device("volcengine", {"api_key": "k"})
        with patch("src.interfaces.tts_factory.get_settings", return_value=_settings()), \
                patch("src.interfaces.tts_factory.create_plugin_tts_gateway", return_value=None), \
                patch("src.interfaces.tts_factory.create_tts_gateway", return_value=builtin):
            route = build_tts_route(device)
        assert route is not None
        assert route.is_plugin is False
        assert route.gateway is builtin

    def test_unknown_provider_without_plugin_returns_none(self):
        """既无插件也无内置实现的 provider 必须返回 None，由调用方明确报错"""
        device = _device("tencent", {"app_id": "1"})
        with patch("src.interfaces.tts_factory.get_settings", return_value=_settings()), \
                patch("src.interfaces.tts_factory.create_plugin_tts_gateway", return_value=None), \
                patch("src.interfaces.tts_factory.create_tts_gateway") as mock_builtin:
            route = build_tts_route(device)
        assert route is None
        mock_builtin.assert_not_called()

    def test_global_defaults_fill_missing_fields(self):
        """设备块缺字段时用全局 .env 兜底（保持旧行为）"""
        device = _device("volcengine", {"voice_type": "only_voice"})
        with patch("src.interfaces.tts_factory.get_settings", return_value=_settings()), \
                patch("src.interfaces.tts_factory.create_plugin_tts_gateway",
                      return_value=MagicMock()):
            route = build_tts_route(device)
        assert route.config["voice_type"] == "only_voice"
        assert route.config["api_key"] == "global_key"
        assert route.config["resource_id"] == "seed-tts-2.0"

    def test_accepts_raw_dict_config(self):
        """部分播报链路传的是原始配置字典，不能因此静默回落到全局默认"""
        device = {
            "tts_type": "volcengine",
            "tts_config": {"volcengine": {"api_key": "k1", "voice_type": "v1"}},
            "enabled_plugins": ["tts_volcengine"],
        }
        with patch("src.interfaces.tts_factory.get_settings", return_value=_settings()), \
                patch("src.interfaces.tts_factory.create_plugin_tts_gateway",
                      return_value=MagicMock()) as mock_plugin:
            route = build_tts_route(device)
        assert route.config["api_key"] == "k1"
        assert route.config["voice_type"] == "v1"
        assert mock_plugin.call_args.kwargs["enabled_plugins"] == ["tts_volcengine"]

    def test_signature_changes_with_voice(self):
        """音色变化要让签名变化（唤醒音频缓存的失效依据）"""
        a = TTSRoute(provider="volcengine", gateway=MagicMock(), config={"voice_type": "v1"})
        b = TTSRoute(provider="volcengine", gateway=MagicMock(), config={"voice_type": "v2"})
        assert a.signature() != b.signature()

    def test_non_builtin_provider_not_given_volc_global_keys(self):
        """全局 .env 只给内置网关兜底；把火山的 api_key 塞进腾讯块是跨 provider 串味"""
        device = _device("tencent", {"app_id": "1", "secret_id": "sid"})
        with patch("src.interfaces.tts_factory.get_settings", return_value=_settings()), \
                patch("src.interfaces.tts_factory.create_plugin_tts_gateway",
                      return_value=MagicMock()):
            route = build_tts_route(device)
        assert "api_key" not in route.config
        assert "resource_id" not in route.config
        assert route.config["secret_id"] == "sid"

    def test_enable_subtitle_passthrough(self):
        """字幕开关要透传（设备块优先，缺省用全局）"""
        device = _device("volcengine", {"api_key": "k", "enable_subtitle": False})
        with patch("src.interfaces.tts_factory.get_settings", return_value=_settings()), \
                patch("src.interfaces.tts_factory.create_plugin_tts_gateway",
                      return_value=MagicMock()):
            route = build_tts_route(device)
        assert route.config["enable_subtitle"] is False

    def test_non_mp3_falls_back_to_builtin_for_volc_2_0(self):
        """火山 2.0 插件网关只能出 mp3；设备要 pcm 时必须改用内置网关"""
        builtin = MagicMock()
        device = _device("volcengine", {"api_key": "k", "resource_id": "seed-tts-2.0",
                                       "voice_type": "zh_female_vv_uranus_bigtts"})
        with patch("src.interfaces.tts_factory.get_settings", return_value=_settings()), \
                patch("src.interfaces.tts_factory.create_plugin_tts_gateway",
                      return_value=MagicMock()), \
                patch("src.interfaces.tts_factory.create_tts_gateway", return_value=builtin):
            route = build_tts_route(device, audio_format="pcm")
        assert route.is_plugin is False
        assert route.gateway is builtin
        assert route.config["audio_format"] == "pcm"

    def test_non_mp3_keeps_plugin_for_tts3(self):
        """火山 3.0 原生支持 pcm/ogg_opus，插件网关可留用"""
        device = _device("volcengine", {"api_key": "k", "resource_id": "seed-tts-3.0",
                                       "voice_type": "multi_female_tuanzi_v3"})
        with patch("src.interfaces.tts_factory.get_settings", return_value=_settings()), \
                patch("src.interfaces.tts_factory.create_plugin_tts_gateway",
                      return_value=MagicMock()), \
                patch("src.interfaces.tts_factory.create_tts_gateway") as mock_builtin:
            route = build_tts_route(device, audio_format="pcm")
        assert route.is_plugin is True
        mock_builtin.assert_not_called()

    def test_non_mp3_keeps_plugin_for_other_providers(self):
        """非火山 provider 的插件能力未知，不能按火山的规则拦掉"""
        device = _device("tencent", {"app_id": "1", "secret_id": "sid"})
        with patch("src.interfaces.tts_factory.get_settings", return_value=_settings()), \
                patch("src.interfaces.tts_factory.create_plugin_tts_gateway",
                      return_value=MagicMock()):
            route = build_tts_route(device, audio_format="pcm")
        assert route.is_plugin is True


def test_ws_setup_reuses_factory():
    """对话链路必须复用 tts_factory，不得再自建一份 TTS 装配（两份必然漂移）"""
    from pathlib import Path

    src = Path("src/interfaces/ws_session/setup.py").read_text(encoding="utf-8")
    assert "build_tts_route(" in src
    assert "create_plugin_tts_gateway" not in src
    assert "create_tts_gateway" not in src


def test_bypass_tts_paths_reuse_factory():
    """播报、闹钟这些旁路也要走 tts_factory，否则切到腾讯/千问就哑了"""
    from pathlib import Path

    for rel in ("src/use_cases/speaker.py", "src/use_cases/alarm_manager.py"):
        src = Path(rel).read_text(encoding="utf-8")
        assert "build_tts_route(" in src, rel
        assert "create_tts_gateway" not in src, rel
        # 不能自己直连 session 的火山专用接口
        assert ".synthesize_audio(" not in src, rel


# ============================================================
# stream_audio
# ============================================================


class TestStreamAudio:
    async def _collect(self, route, text="hi"):
        return [chunk async for chunk in stream_audio(route, text)]

    async def test_builtin_stream(self):
        """内置网关：synthesize_audio 的 bytes 原样流出"""
        session = MagicMock()
        session.close = AsyncMock()

        async def gen(text):
            yield b"aa"
            yield None
            yield b"bb"

        session.synthesize_audio = gen
        gateway = MagicMock()
        gateway.create_session = AsyncMock(return_value=session)
        route = TTSRoute(provider="volcengine", gateway=gateway, is_plugin=False)

        assert await self._collect(route) == [b"aa", b"bb"]
        session.close.assert_awaited()

    async def test_plugin_stream(self):
        """插件网关：只取 audio 事件，字幕等其它事件忽略"""

        class PluginSession:
            # 刻意不定义 synthesize_audio（MagicMock 会自动长出该属性，走错分支）
            def __init__(self):
                self.closed = False

            async def synthesize(self, text, **kwargs):
                yield SimpleNamespace(kind="audio", data=b"x")
                yield SimpleNamespace(kind="subtitle", data={"words": []})
                yield SimpleNamespace(kind="audio", data=b"y")

            async def close(self):
                self.closed = True

        session = PluginSession()
        gateway = MagicMock()
        gateway.create_session = AsyncMock(return_value=session)
        route = TTSRoute(provider="tencent", gateway=gateway, is_plugin=True)

        assert await self._collect(route) == [b"x", b"y"]
        assert session.closed is True

    async def test_none_route(self):
        assert await self._collect(None) == []

    async def test_error_closes_session(self):
        """合成中途报错也要关 session，并结束流"""
        session = MagicMock()
        session.close = AsyncMock()

        async def gen(text):
            yield b"aa"
            raise RuntimeError("boom")

        session.synthesize_audio = gen
        gateway = MagicMock()
        gateway.create_session = AsyncMock(return_value=session)
        route = TTSRoute(provider="volcengine", gateway=gateway, is_plugin=False)

        assert await self._collect(route) == [b"aa"]
        session.close.assert_awaited()


# ============================================================
# synthesize_once
# ============================================================


class TestSynthesizeOnce:
    async def test_builtin_session_api(self):
        """内置网关：synthesize_audio(text) 产出 bytes"""
        session = MagicMock()
        session.close = AsyncMock()

        async def gen(text):
            yield b"aa"
            yield None
            yield b"bb"

        session.synthesize_audio = gen
        gateway = MagicMock()
        gateway.create_session = AsyncMock(return_value=session)
        route = TTSRoute(provider="volcengine", gateway=gateway, is_plugin=False)

        assert await synthesize_once(route, "hi") == b"aabb"
        session.close.assert_awaited()

    async def test_plugin_session_api(self):
        """插件网关：synthesize(text) 产出 TTSSynthEvent，只取 audio 事件"""

        class PluginSession:
            # 刻意不定义 synthesize_audio，模拟插件 session 的接口
            def __init__(self):
                self.closed = False

            async def synthesize(self, text, **kwargs):
                yield SimpleNamespace(kind="audio", data=b"x" * 10)
                yield SimpleNamespace(kind="subtitle", data={"words": []})
                yield SimpleNamespace(kind="audio", data=b"y" * 10)

            async def close(self):
                self.closed = True

        session = PluginSession()
        gateway = MagicMock()
        gateway.create_session = AsyncMock(return_value=session)
        route = TTSRoute(provider="tencent", gateway=gateway, is_plugin=True)

        assert await synthesize_once(route, "hi") == b"x" * 10 + b"y" * 10
        assert session.closed is True

    async def test_error_returns_empty(self):
        gateway = MagicMock()
        gateway.create_session = AsyncMock(side_effect=RuntimeError("down"))
        route = TTSRoute(provider="volcengine", gateway=gateway)
        assert await synthesize_once(route, "hi") == b""

    async def test_none_route(self):
        assert await synthesize_once(None, "hi") == b""
