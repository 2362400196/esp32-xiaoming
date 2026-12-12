"""腾讯云 ASR 插件（asr_tencent）单元测试。

覆盖：
- manifest 声明 provides.asr = ["tencent"]，可被插件仓库识别为可卸载插件
- 腾讯云签名 URL 构造（参数集合 / 签名算法 / voice_id 唯一）
- 会话生命周期：start / send_audio / get_result / end_session（注入假 WS）
- 错误帧、缺配置、累积文本与增量文本两种合并方式
- 按 provider 路由：只装火山插件时，选腾讯不能被火山插件接走
- 系统核心插件（asr/llm/tts）不可卸载
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import importlib.util
import json
import urllib.parse
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

PLUGIN_PATH = (
    Path(__file__).resolve().parents[1]
    / "src" / "plugins" / "asr_tencent" / "plugin.py"
)


def _load_plugin():
    """加载插件模块，但不污染全局工具注册表（tool 装饰器替换为直通）。"""
    import src.use_cases.tools_system as ts

    spec = importlib.util.spec_from_file_location("asr_tencent_plugin_under_test", PLUGIN_PATH)
    module = importlib.util.module_from_spec(spec)
    with patch.object(ts, "tool", lambda **kwargs: (lambda fn: fn)):
        spec.loader.exec_module(module)
    return module


class FakeWS:
    """最小 WebSocket 假实现：按队列返回文本帧，记录发出的数据。"""

    def __init__(self, frames: list[dict] | None = None):
        self.frames = list(frames or [])
        self.sent: list[bytes] = []
        self.closed = False
        self.connected_url = ""
        self.connect_error: Exception | None = None

    async def connect(self, url, headers=None, **kwargs):
        if self.connect_error:
            raise self.connect_error
        self.connected_url = url
        return "ws-test"

    async def send(self, sid, data):
        self.sent.append(data)

    async def recv(self, sid, timeout=0.1):
        return json.dumps(self.frames.pop(0)).encode() if self.frames else None

    async def close(self, sid, discard=False):
        self.closed = True


@pytest.fixture()
def plugin():
    mod = _load_plugin()
    mod._sessions.clear()
    return mod


def _bind_ws(plugin, ws: FakeWS):
    plugin.ws_connect = ws.connect
    plugin.ws_send = ws.send
    plugin.ws_recv = ws.recv
    plugin.ws_close = ws.close


CFG = {
    "app_id": "1300000000",
    "secret_id": "AKIDexample",
    "secret_key": "secret-key",
    "engine_model_type": "16k_zh",
}


# ══════════════════════════════════════════════════════════════
# 清单与签名
# ══════════════════════════════════════════════════════════════


class TestManifest:
    def test_provides_tencent_asr(self):
        from src.infrastructure.plugin_manifest import load_manifest_from_dir

        manifest = load_manifest_from_dir(PLUGIN_PATH.parent)
        assert manifest is not None
        assert manifest.provides == {"asr": ["tencent"]}
        # author 非 system → 属于可安装/可卸载的第三方提供商插件
        assert (manifest.author or "").lower() != "system"
        # optional=true → 才会出现在插件商店（未安装时显示"安装"按钮）
        assert manifest.optional is True
        assert "network" in manifest.permissions

    def test_tool_names_follow_service_contract(self, plugin):
        names = {
            "asr_tencent_start_session",
            "asr_tencent_send_audio",
            "asr_tencent_get_result",
            "asr_tencent_end_session",
        }
        for name in names:
            assert callable(getattr(plugin, name)), name


class TestSignedUrl:
    def test_url_carries_signed_params(self, plugin):
        url = plugin._build_url(CFG)
        parsed = urllib.parse.urlparse(url)
        assert parsed.scheme == "wss"
        assert parsed.netloc == "asr.cloud.tencent.com"
        assert parsed.path == "/asr/v2/1300000000"

        query = dict(urllib.parse.parse_qsl(parsed.query))
        for key in ("secretid", "timestamp", "expired", "nonce", "voice_id",
                    "engine_model_type", "voice_format", "needvad", "signature"):
            assert key in query, key
        assert query["secretid"] == "AKIDexample"
        assert query["engine_model_type"] == "16k_zh"

    def test_signature_matches_hmac_sha1(self, plugin):
        url = plugin._build_url(CFG)
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))
        params = {k: v for k, v in query.items() if k != "signature"}
        param_str = "&".join(
            f"{k}={v}" for k, v in sorted(
                {k: (int(v) if v.isdigit() else v) for k, v in params.items()}.items()
            )
        )
        origin = f"asr.cloud.tencent.com/asr/v2/1300000000?{param_str}"
        expected = base64.b64encode(
            hmac.new(b"secret-key", origin.encode(), hashlib.sha1).digest()
        ).decode()
        assert query["signature"] == expected

    def test_voice_id_unique_per_session(self, plugin):
        first = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(plugin._build_url(CFG)).query))
        second = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(plugin._build_url(CFG)).query))
        assert first["voice_id"] != second["voice_id"]

    def test_hotword_signed(self, plugin):
        url = plugin._build_url({**CFG, "hotword_id": "hw-001"})
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))
        assert query["hotword_id"] == "hw-001"
        params = {k: v for k, v in query.items() if k != "signature"}
        assert params  # 签名覆盖了 hotword_id，仍能算出签名
        assert query["signature"]


# ══════════════════════════════════════════════════════════════
# 会话生命周期
# ══════════════════════════════════════════════════════════════


class TestTencentASRSession:
    @pytest.mark.asyncio
    async def test_streams_text_until_final(self, plugin):
        ws = FakeWS([
            {"code": 0, "result": {"slice_type": 0, "voice_text_str": "今天"}, "final": 0},
            {"code": 0, "result": {"slice_type": 1, "voice_text_str": "今天天气"}, "final": 0},
            {"code": 0, "result": {"slice_type": 2, "voice_text_str": "今天天气不错"}, "final": 1},
        ])
        _bind_ws(plugin, ws)

        started = await plugin.asr_tencent_start_session(CFG)
        assert started["error"] is None
        sid = started["session_id"]
        assert ws.connected_url.startswith("wss://asr.cloud.tencent.com/asr/v2/1300000000?")

        audio = base64.b64encode(b"\x00" * 640).decode()
        sent = await plugin.asr_tencent_send_audio(sid, audio)
        assert sent["is_final"] is False
        assert ws.sent[-1] == b"\x00" * 640

        result = await plugin.asr_tencent_get_result(sid)
        assert result["text"] == "今天天气不错"
        assert result["is_final"] is True

        ended = await plugin.asr_tencent_end_session(sid)
        assert ended["final_text"] == "今天天气不错"
        assert ws.closed is True
        # 结束帧是空二进制帧
        assert ws.sent[-1] == b""

    @pytest.mark.asyncio
    async def test_end_reads_remaining_frames(self, plugin):
        ws = FakeWS([])
        _bind_ws(plugin, ws)
        sid = (await plugin.asr_tencent_start_session(CFG))["session_id"]

        ws.frames = [{"code": 0, "result": {"slice_type": 2, "voice_text_str": "收尾"}, "final": 1}]
        ended = await plugin.asr_tencent_end_session(sid)
        assert ended["final_text"] == "收尾"
        assert ws.closed is True

    @pytest.mark.asyncio
    async def test_error_frame_ends_session(self, plugin):
        ws = FakeWS([{"code": 4001, "message": "鉴权失败", "result": None}])
        _bind_ws(plugin, ws)
        sid = (await plugin.asr_tencent_start_session(CFG))["session_id"]
        result = await plugin.asr_tencent_get_result(sid)
        assert result["is_final"] is True
        assert "鉴权失败" in (result["error"] or "")

    @pytest.mark.asyncio
    async def test_missing_credentials(self, plugin):
        result = await plugin.asr_tencent_start_session({"app_id": "1"})
        assert result["session_id"] == ""
        assert "secret_id" in result["error"]

    @pytest.mark.asyncio
    async def test_connect_failure(self, plugin):
        ws = FakeWS()
        ws.connect_error = OSError("connection refused")
        _bind_ws(plugin, ws)
        result = await plugin.asr_tencent_start_session(CFG)
        assert result["session_id"] == ""
        assert "WebSocket 连接失败" in result["error"]

    @pytest.mark.asyncio
    async def test_unknown_session(self, plugin):
        assert (await plugin.asr_tencent_get_result("nope"))["is_final"] is True
        assert (await plugin.asr_tencent_end_session("nope"))["final_text"] == ""
        assert (await plugin.asr_tencent_send_audio("nope", ""))["error"] == "session not found"

    @pytest.mark.asyncio
    async def test_prewarm_is_noop(self, plugin):
        assert await plugin.asr_tencent_prewarm(CFG) == {"created": 0, "error": None}


class TestTextMerge:
    def test_cumulative_replaces(self, plugin):
        assert plugin._merge_text("今天", "今天天气") == "今天天气"

    def test_incremental_appends(self, plugin):
        assert plugin._merge_text("今天", "天气") == "今天天气"

    def test_identical_keeps(self, plugin):
        assert plugin._merge_text("今天", "今天") == "今天"

    def test_revision_replaces(self, plugin):
        # 同一句被修正（既非前缀也非增量）时以新文本为准，避免重复拼接
        assert plugin._merge_text("今天天气", "今天天汽") == "今天天汽"

    def test_suffix_repeat_keeps(self, plugin):
        assert plugin._merge_text("今天天气", "天气") == "今天天气"

    def test_empty_new_keeps_prev(self, plugin):
        assert plugin._merge_text("今天", "") == "今天"


# ══════════════════════════════════════════════════════════════
# Provider 路由
# ══════════════════════════════════════════════════════════════


@pytest.fixture()
def clean_registry():
    from src.infrastructure import plugin_loader

    saved = dict(plugin_loader._service_registry)
    plugin_loader._service_registry.clear()
    yield plugin_loader
    plugin_loader._service_registry.clear()
    plugin_loader._service_registry.update(saved)


class TestProviderRouting:
    def test_no_plugin_for_tencent_when_only_volcengine(self, clean_registry):
        from src.interfaces.plugin_gateways import create_plugin_asr_gateway

        clean_registry.register_service("asr", "volcengine", "asr_volcengine")
        assert create_plugin_asr_gateway({"provider": "tencent"}) is None
        assert create_plugin_asr_gateway({"provider": "volcengine"}) is not None

    def test_tencent_plugin_routes_to_tencent(self, clean_registry):
        from src.interfaces.plugin_gateways import create_plugin_asr_gateway

        clean_registry.register_service("asr", "volcengine", "asr_volcengine")
        clean_registry.register_service("asr", "tencent", "asr_tencent")
        gateway = create_plugin_asr_gateway({"provider": "tencent", "app_id": "1"})
        assert gateway is not None
        assert gateway.provider == "tencent"

    @pytest.mark.asyncio
    async def test_gateway_passes_provider_to_session(self, clean_registry):
        from src.interfaces import plugin_gateways

        clean_registry.register_service("asr", "tencent", "asr_tencent")
        gateway = plugin_gateways.PluginASRGateway({"provider": "tencent"})

        fake_session = AsyncMock()
        with patch.object(plugin_gateways, "create_asr_session",
                          new=AsyncMock(return_value=fake_session)) as mocked:
            assert await gateway.init_connection(None) is True
        assert mocked.await_args.kwargs["provider"] == "tencent"

    def test_empty_provider_keeps_legacy_behaviour(self, clean_registry):
        from src.interfaces.plugin_gateways import create_plugin_asr_gateway

        clean_registry.register_service("asr", "volcengine", "asr_volcengine")
        gateway = create_plugin_asr_gateway({})
        assert gateway is not None
        assert gateway.provider is None


class TestInstallGating:
    """可选服务插件必须"已安装"（在设备白名单内）才允许接手识别。

    背景：内置可选插件在服务端启动时就全部加载并注册了 provider，若路由只看
    注册表，用户只把 asr_provider 写成 tencent、却没在商店安装插件，就会拿
    空凭据去调插件，而不是回退内置网关。
    """

    @staticmethod
    def _fake_meta():
        return (
            patch("src.infrastructure.plugin_loader.is_optional_plugin",
                  side_effect=lambda n: n == "asr_tencent"),
            patch("src.infrastructure.plugin_loader.is_system_plugin",
                  side_effect=lambda n: n == "asr_volcengine"),
        )

    def test_not_installed_falls_back_to_builtin(self, clean_registry):
        from src.interfaces.plugin_gateways import create_plugin_asr_gateway

        clean_registry.register_service("asr", "volcengine", "asr_volcengine")
        clean_registry.register_service("asr", "tencent", "asr_tencent")
        p_opt, p_sys = self._fake_meta()
        with p_opt, p_sys:
            assert create_plugin_asr_gateway({"provider": "tencent"}, ["memory", "alarm"]) is None
            # 白名单为空（老设备没配 enabled_plugins）同样视为未安装
            assert create_plugin_asr_gateway({"provider": "tencent"}, []) is None

    def test_installed_uses_plugin(self, clean_registry):
        from src.interfaces.plugin_gateways import create_plugin_asr_gateway

        clean_registry.register_service("asr", "volcengine", "asr_volcengine")
        clean_registry.register_service("asr", "tencent", "asr_tencent")
        p_opt, p_sys = self._fake_meta()
        with p_opt, p_sys:
            gateway = create_plugin_asr_gateway(
                {"provider": "tencent", "app_id": "1"}, ["memory", "asr_tencent"]
            )
        assert gateway is not None
        assert gateway.provider == "tencent"

    def test_system_plugin_needs_no_install(self, clean_registry):
        from src.interfaces.plugin_gateways import create_plugin_asr_gateway

        clean_registry.register_service("asr", "volcengine", "asr_volcengine")
        p_opt, p_sys = self._fake_meta()
        with p_opt, p_sys:
            assert create_plugin_asr_gateway({"provider": "volcengine"}, []) is not None

    def test_has_service_provider_without_whitelist_keeps_old_behaviour(self, clean_registry):
        from src.interfaces.service_plugin_adapter import has_service_provider

        clean_registry.register_service("asr", "tencent", "asr_tencent")
        # 不传白名单 = 不做安装校验（供 CLi/探测等内部调用）
        assert has_service_provider("asr", "tencent") is True
        assert has_service_provider("asr", "unknown") is False


class TestAsrConfigMerge:
    """两家 provider 的凭据要能共存：切引擎只替换自己那一块配置。"""

    def test_switch_tencent_keeps_volcengine(self):
        from src.infrastructure.device_api import _apply_config_update

        cfg = {"asr_config": {"volcengine": {"api_key": "vk"}}}
        _apply_config_update(
            cfg, "asr_config",
            {"tencent": {"app_id": "a", "secret_id": "b", "secret_key": "c"}},
        )
        assert cfg["asr_config"]["volcengine"] == {"api_key": "vk"}
        assert cfg["asr_config"]["tencent"]["app_id"] == "a"

    def test_switch_back_keeps_both(self):
        from src.infrastructure.device_api import _apply_config_update

        cfg = {"asr_config": {}}
        _apply_config_update(cfg, "asr_config", {"tencent": {"app_id": "a"}})
        _apply_config_update(cfg, "asr_config", {"volcengine": {"api_key": "vk"}})
        assert set(cfg["asr_config"]) == {"tencent", "volcengine"}

    def test_empty_block_removes_provider(self):
        from src.infrastructure.device_api import _apply_config_update

        cfg = {"asr_config": {"volcengine": {"api_key": "vk"}, "tencent": {"app_id": "a"}}}
        _apply_config_update(cfg, "asr_config", {"tencent": {}})
        assert "tencent" not in cfg["asr_config"]
        assert cfg["asr_config"]["volcengine"] == {"api_key": "vk"}


class TestUninstallResetsProvider:
    """卸载服务插件后，设备的 provider 选择必须复位，避免配置悬空。"""

    @pytest.mark.asyncio
    async def test_provider_reset_on_uninstall(self):
        import types

        from src.infrastructure.routes import plugins as routes

        class FakeModel:
            def __init__(self, dev_id, provider):
                self.device_id = dev_id
                self.asr_provider = provider

        models = [FakeModel("AA", "tencent"), FakeModel("BB", "volcengine")]

        class FakeResult:
            def scalars(self):
                return models

        class FakeSession:
            def __init__(self):
                self.added = []

            async def execute(self, _stmt):
                return FakeResult()

            def add(self, obj):
                self.added.append(obj)

        class FakeCtx:
            async def __aenter__(self):
                self.session = FakeSession()
                return self.session

            async def __aexit__(self, *a):
                return False

        manifest = types.SimpleNamespace(provides={"asr": ["tencent"]})
        with patch("src.infrastructure.plugin_loader.get_plugin_manifest", return_value=manifest), \
             patch("src.infrastructure.db.session.get_session_ctx", return_value=FakeCtx()):
            affected = await routes._reset_device_service_provider("asr_tencent")

        assert affected == ["AA"]
        assert models[0].asr_provider == ""
        assert models[1].asr_provider == "volcengine"

    @pytest.mark.asyncio
    async def test_non_service_plugin_is_noop(self):
        import types

        from src.infrastructure.routes import plugins as routes

        manifest = types.SimpleNamespace(provides={"tools": ["whatever"]})
        with patch("src.infrastructure.plugin_loader.get_plugin_manifest", return_value=manifest):
            assert await routes._reset_device_service_provider("alarm") == []


# ══════════════════════════════════════════════════════════════
# 系统核心插件不可卸载
# ══════════════════════════════════════════════════════════════


class TestSystemPluginProtection:
    @pytest.mark.asyncio
    async def test_uninstall_system_plugin_blocked(self, tmp_path):
        from src.infrastructure.plugin_manager import PluginManager

        manager = PluginManager()
        manager.INSTALLED_DIR = tmp_path
        plugin_dir = tmp_path / "asr_volcengine"
        plugin_dir.mkdir()
        (plugin_dir / "plugin.py").write_text("x = 1", encoding="utf-8")

        with patch("src.infrastructure.plugin_loader.is_system_plugin", return_value=True), \
             patch("src.infrastructure.plugin_loader.is_builtin_plugin", return_value=False), \
             patch("src.infrastructure.plugin_loader.is_installed_plugin", return_value=True):
            result = await manager.uninstall("asr_volcengine")

        assert result["success"] is False
        assert "不可卸载" in result["message"]
        assert plugin_dir.is_dir()
