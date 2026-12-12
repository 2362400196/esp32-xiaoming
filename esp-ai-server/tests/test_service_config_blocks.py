"""服务配置按 provider 分块：存储结构与路由行为测试。

覆盖：扁平旧数据归一化、分块读写不串味、设备级取值方法、
以及 device_api 平面字段按「当前 provider」落库。
"""
from __future__ import annotations

import pytest

from src.use_cases.provider_config import (
    DEFAULT_PROVIDERS,
    is_blocked,
    normalize_provider_blocks,
    resolve_device_service_blocks,
    select_provider_block,
)


class TestNormalize:
    def test_flat_tts_config_falls_into_default_provider(self):
        flat = {"api_key": "k", "voice_type": "v", "volc_openapi": {"ak": "1"}}
        assert normalize_provider_blocks(flat, "volcengine") == {"volcengine": flat}

    def test_blocked_config_passes_through(self):
        blocked = {"volcengine": {"api_key": "k"}, "tencent": {"app_id": "t"}}
        assert normalize_provider_blocks(blocked, "volcengine") == blocked

    def test_empty_and_invalid(self):
        assert normalize_provider_blocks(None, "volcengine") == {}
        assert normalize_provider_blocks({}, "volcengine") == {}
        assert normalize_provider_blocks("oops", "volcengine") == {}

    def test_empty_provider_gives_empty(self):
        assert normalize_provider_blocks({"api_key": "k"}, "") == {}

    def test_is_blocked_requires_all_dict_values(self):
        assert is_blocked({"a": {}}) is True
        assert is_blocked({"a": {}, "b": "x"}) is False
        assert is_blocked({}) is False


class TestSelect:
    def test_exact_provider(self):
        blocks = {"volcengine": {"api_key": "v"}, "tencent": {"app_id": "t"}}
        assert select_provider_block(blocks, "tencent", "volcengine") == {"app_id": "t"}

    def test_fallback_to_default(self):
        blocks = {"volcengine": {"api_key": "v"}, "tencent": {"app_id": "t"}}
        assert select_provider_block(blocks, "unknown", "volcengine") == {"api_key": "v"}

    def test_flat_passthrough(self):
        flat = {"api_key": "k", "volc_openapi": {"ak": "1"}}
        # 未分块的扁平结构应原样返回，不能被当成 {provider: value} 取第一个 value
        assert select_provider_block(flat, "tencent", "volcengine") == flat

    def test_empty(self):
        assert select_provider_block({}, "tencent", "volcengine") == {}
        assert select_provider_block(None, "tencent", "volcengine") == {}


class TestResolveDeviceBlocks:
    def test_two_providers_kept_apart(self):
        raw = {
            "tts_type": "volcengine",
            "tts_config": {
                "volcengine": {"api_key": "volc", "voice_type": "v1"},
                "tencent": {"secret_id": "t"},
            },
            "llm_type": "openai",
            "llm": {"api_key": "sk-1", "base_url": "u", "model": "m"},
        }
        tts_blocks, tts_current, llm_blocks = resolve_device_service_blocks(raw)
        assert set(tts_blocks) == {"volcengine", "tencent"}
        assert tts_current == {"api_key": "volc", "voice_type": "v1"}
        assert llm_blocks == {"openai": {"api_key": "sk-1", "base_url": "u", "model": "m"}}

    def test_legacy_flat_tts(self):
        raw = {"tts_type": "volcengine", "tts_config": {"api_key": "old", "voice_type": "v0"}}
        tts_blocks, tts_current, _ = resolve_device_service_blocks(raw)
        assert tts_blocks == {"volcengine": {"api_key": "old", "voice_type": "v0"}}
        assert tts_current == {"api_key": "old", "voice_type": "v0"}

    def test_llm_block_wins_over_legacy_columns(self):
        raw = {
            "llm_type": "openai",
            "llm_config": {"openai": {"api_key": "from-block"}},
            "llm": {"api_key": "from-column", "model": "m"},
        }
        _, _, llm_blocks = resolve_device_service_blocks(raw)
        assert llm_blocks["openai"]["api_key"] == "from-block"
        assert llm_blocks["openai"]["model"] == "m"


class TestDeviceConfigAccessors:
    def _make(self, **kw):
        from src.use_cases.device_config import DeviceConfig
        raw = {
            "tts_type": "volcengine",
            "tts_config": {
                "volcengine": {"api_key": "volc", "voice_type": "v1"},
                "tencent": {"secret_id": "t"},
            },
            "llm_type": "openai",
            "llm_config": {
                "openai": {"api_key": "sk-openai", "model": "gpt"},
                "tencent": {"api_key": "sk-tencent", "model": "hunyuan"},
            },
        }
        raw.update(kw)
        tts_blocks, tts_current, llm_blocks = resolve_device_service_blocks(raw)
        return DeviceConfig(
            tts_type=raw["tts_type"],
            llm_type=raw["llm_type"],
            tts_config=tts_current,
            tts_config_blocks=tts_blocks,
            llm_config_blocks=llm_blocks,
        )

    def test_tts_default_provider(self):
        cfg = self._make()
        assert cfg.get_tts_config()["api_key"] == "volc"

    def test_tts_switch_provider_picks_other_block(self):
        cfg = self._make()
        assert cfg.get_tts_config("tencent") == {"secret_id": "t"}
        # 切走再切回，火山配置仍在
        assert cfg.get_tts_config("volcengine")["api_key"] == "volc"

    def test_llm_switch_provider(self):
        cfg = self._make()
        assert cfg.get_llm_config()["model"] == "gpt"
        assert cfg.get_llm_config("tencent")["model"] == "hunyuan"

    def test_unknown_provider_falls_back_to_current(self):
        cfg = self._make()
        assert cfg.get_tts_config("nope")["api_key"] == "volc"


class TestApplyConfigUpdate:
    def test_tts_flat_field_goes_to_current_provider(self):
        from src.infrastructure.device_api import _apply_config_update

        cfg = {"tts_config": {"volcengine": {"api_key": "volc"}, "tencent": {"secret_id": "t"}}}
        _apply_config_update(cfg, "tts_api_key", "new-volc", tts_provider="volcengine")
        assert cfg["tts_config"]["volcengine"]["api_key"] == "new-volc"
        # 另一家完全不受影响
        assert cfg["tts_config"]["tencent"] == {"secret_id": "t"}

    def test_tts_flat_field_targets_switched_provider(self):
        from src.infrastructure.device_api import _apply_config_update

        cfg = {"tts_config": {"volcengine": {"api_key": "volc"}, "tencent": {}}}
        _apply_config_update(cfg, "tts_api_key", "t-key", tts_provider="tencent")
        assert cfg["tts_config"]["tencent"]["api_key"] == "t-key"
        assert cfg["tts_config"]["volcengine"]["api_key"] == "volc"

    def test_tts_block_submit_merges(self):
        from src.infrastructure.device_api import _apply_config_update

        cfg = {"tts_config": {"volcengine": {"api_key": "volc"}}}
        _apply_config_update(
            cfg, "tts_config", {"tencent": {"secret_id": "t"}}, tts_provider="tencent"
        )
        assert cfg["tts_config"] == {
            "volcengine": {"api_key": "volc"},
            "tencent": {"secret_id": "t"},
        }

    def test_asr_block_submit_merges(self):
        from src.infrastructure.device_api import _apply_config_update

        cfg = {"asr_config": {"volcengine": {"api_key": "volc"}}}
        _apply_config_update(cfg, "asr_config", {"tencent": {"app_id": "a"}})
        assert set(cfg["asr_config"]) == {"volcengine", "tencent"}

    def test_provider_map_fields_include_all_services(self):
        from src.infrastructure.device_api import _CONFIG_PROVIDER_MAP_FIELDS

        assert {"asr_config", "tts_config", "llm_config"} <= _CONFIG_PROVIDER_MAP_FIELDS
