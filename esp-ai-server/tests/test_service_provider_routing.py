"""ASR / LLM / TTS 三类服务插件的 provider 路由与安装门控。

设计约定（三者一致）：
1. provider 精确匹配：设备配的是 tencent，就不能被 volcengine 插件接走；
2. 可选插件必须"已安装"（在设备 enabled_plugins 白名单内）才可用，
   未安装时回退内置网关，而不是拿空凭据去调插件；
3. 系统核心插件（author=system 且提供 asr/llm/tts）免安装、永远可用。
"""

from __future__ import annotations

from unittest.mock import patch

import pytest


@pytest.fixture()
def clean_registry():
    from src.infrastructure import plugin_loader

    saved = dict(plugin_loader._service_registry)
    plugin_loader._service_registry.clear()
    yield plugin_loader
    plugin_loader._service_registry.clear()
    plugin_loader._service_registry.update(saved)


def _meta(optional: set[str], system: set[str]):
    """伪造插件元数据：哪些是可选插件、哪些是系统插件。"""
    return (
        patch("src.infrastructure.plugin_loader.is_optional_plugin",
              side_effect=lambda n: n in optional),
        patch("src.infrastructure.plugin_loader.is_system_plugin",
              side_effect=lambda n: n in system),
    )


class TestProviderRoutingParity:
    """三类服务的工厂都按 provider 精确命中。"""

    def test_llm_provider_mismatch_falls_back(self, clean_registry):
        from src.interfaces.plugin_gateways import create_plugin_llm_gateway

        clean_registry.register_service("llm", "openai", "llm_openai")
        assert create_plugin_llm_gateway({"provider": "deepseek"}) is None
        gateway = create_plugin_llm_gateway({"provider": "openai"})
        assert gateway is not None and gateway.provider == "openai"

    def test_tts_provider_mismatch_falls_back(self, clean_registry):
        from src.interfaces.plugin_gateways import create_plugin_tts_gateway

        clean_registry.register_service("tts", "volcengine", "tts_volcengine")
        assert create_plugin_tts_gateway({"provider": "aliyun"}) is None
        gateway = create_plugin_tts_gateway({"provider": "volcengine"})
        assert gateway is not None and gateway.provider == "volcengine"

    def test_empty_provider_keeps_legacy_behaviour(self, clean_registry):
        from src.interfaces.plugin_gateways import (
            create_plugin_llm_gateway,
            create_plugin_tts_gateway,
        )

        clean_registry.register_service("llm", "openai", "llm_openai")
        clean_registry.register_service("tts", "volcengine", "tts_volcengine")
        assert create_plugin_llm_gateway({}) is not None
        assert create_plugin_tts_gateway({}) is not None


class TestInstallGatingParity:
    """可选服务插件必须已安装才允许接手。"""

    def test_llm_optional_plugin_not_installed(self, clean_registry):
        from src.interfaces.plugin_gateways import create_plugin_llm_gateway

        clean_registry.register_service("llm", "deepseek", "llm_deepseek")
        p_opt, p_sys = _meta({"llm_deepseek"}, set())
        with p_opt, p_sys:
            assert create_plugin_llm_gateway(
                {"provider": "deepseek"}, enabled_plugins=["memory"]
            ) is None
            assert create_plugin_llm_gateway(
                {"provider": "deepseek"}, enabled_plugins=["memory", "llm_deepseek"]
            ) is not None

    def test_tts_optional_plugin_not_installed(self, clean_registry):
        from src.interfaces.plugin_gateways import create_plugin_tts_gateway

        clean_registry.register_service("tts", "aliyun", "tts_aliyun")
        p_opt, p_sys = _meta({"tts_aliyun"}, set())
        with p_opt, p_sys:
            assert create_plugin_tts_gateway({"provider": "aliyun"}, []) is None
            assert create_plugin_tts_gateway({"provider": "aliyun"}, ["tts_aliyun"]) is not None

    def test_system_plugins_need_no_install(self, clean_registry):
        from src.interfaces.plugin_gateways import (
            create_plugin_llm_gateway,
            create_plugin_tts_gateway,
        )

        clean_registry.register_service("llm", "openai", "llm_openai")
        clean_registry.register_service("tts", "volcengine", "tts_volcengine")
        p_opt, p_sys = _meta(set(), {"llm_openai", "tts_volcengine"})
        with p_opt, p_sys:
            assert create_plugin_llm_gateway({"provider": "openai"}, []) is not None
            assert create_plugin_tts_gateway({"provider": "volcengine"}, []) is not None


class TestProviderPassthrough:
    """网关必须把 provider 透传给适配器，否则会退化成"第一个注册的插件"。"""

    @pytest.mark.asyncio
    async def test_tts_session_passes_provider(self, clean_registry):
        from src.interfaces import plugin_gateways

        clean_registry.register_service("tts", "volcengine", "tts_volcengine")
        gateway = plugin_gateways.PluginTTSGateway({"provider": "volcengine"})
        session = await gateway.create_session()

        async def fake_synth(*args, **kwargs):
            assert kwargs.get("provider") == "volcengine"
            if False:
                yield None

        with patch.object(plugin_gateways, "call_tts_synthesize", new=fake_synth):
            async for _ in session.synthesize("你好"):
                pass

    @pytest.mark.asyncio
    async def test_llm_gateway_passes_provider(self, clean_registry):
        from src.interfaces import plugin_gateways

        clean_registry.register_service("llm", "openai", "llm_openai")
        gateway = plugin_gateways.PluginLLMGateway({"provider": "openai"})

        async def fake_chat(*args, **kwargs):
            assert kwargs.get("provider") == "openai"
            yield "好"

        with patch.object(plugin_gateways, "call_llm_chat", new=fake_chat):
            assert await gateway.generate([{"role": "user", "content": "hi"}]) == "好"
