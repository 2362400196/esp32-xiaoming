"""插件配置自描述（config_schema）链路测试。

链路：插件 manifest 声明 config_schema → plugin_loader 记录到 _plugin_meta
→ /api/v1/plugins/providers 下发 → 设置页按 schema 渲染表单。

这里验证前两段（manifest 校验 + provider 列表透出），前端渲染另测。
"""
import pytest

from src.infrastructure import plugin_loader
from src.infrastructure.plugin_manifest import PluginManifest
from src.use_cases.provider_schemas import get_builtin_schema


def _manifest(**over):
    data = {
        "id": "tts_demo",
        "name": "示例 TTS",
        "version": "1.0.0",
        "provides": {"tts": ["demo"]},
    }
    data.update(over)
    return PluginManifest.model_validate(data)


# ============================================================
# manifest 校验
# ============================================================


class TestConfigSchemaValidation:
    def test_valid_schema_kept(self):
        m = _manifest(config_schema={
            "tts": {"demo": [
                {"key": "api_key", "label": "API Key", "type": "password", "secret": True},
                {"key": "region", "label": "区域", "type": "select",
                 "options": [{"label": "国内", "value": "cn"}]},
            ]}
        })
        fields = m.config_schema["tts"]["demo"]
        assert [f["key"] for f in fields] == ["api_key", "region"]
        assert fields[0]["type"] == "password"

    def test_type_defaults_to_text(self):
        m = _manifest(config_schema={"tts": {"demo": [{"key": "foo"}]}})
        f = m.config_schema["tts"]["demo"][0]
        assert f["type"] == "text"
        assert f["label"] == "foo"      # 没给 label 时用 key 兜底，避免渲染空白

    def test_unknown_service_kind_rejected(self):
        with pytest.raises(ValueError, match="asr/llm/tts"):
            _manifest(config_schema={"image": {"demo": []}})

    def test_unknown_field_type_rejected(self):
        with pytest.raises(ValueError, match="type 非法"):
            _manifest(config_schema={"tts": {"demo": [{"key": "a", "type": "color"}]}})

    def test_missing_key_rejected(self):
        with pytest.raises(ValueError, match="缺少 key"):
            _manifest(config_schema={"tts": {"demo": [{"label": "没有 key"}]}})

    def test_schema_in_meta_dict(self):
        m = _manifest(config_schema={"tts": {"demo": [{"key": "api_key"}]}})
        assert m.to_meta_dict()["config_schema"]["tts"]["demo"][0]["key"] == "api_key"


# ============================================================
# provider 列表透出 schema
# ============================================================


class TestProviderItemsSchema:
    def test_plugin_declared_schema_wins(self, monkeypatch):
        monkeypatch.setattr(
            plugin_loader, "_service_registry", {"tts": {"demo": "tts_demo"}}
        )
        monkeypatch.setattr(
            plugin_loader, "_plugin_meta",
            {"tts_demo": {"name": "示例 TTS", "config_schema": {
                "tts": {"demo": [{"key": "token", "label": "Token", "type": "password"}]}
            }}},
        )
        items = plugin_loader.get_service_provider_items("tts")
        assert items[0]["provider"] == "demo"
        assert items[0]["config_schema"][0]["key"] == "token"
        assert items[0]["config_schema_source"] == "plugin"

    def test_fallback_to_builtin_schema(self, monkeypatch):
        """插件没声明 schema 时回落到内置声明，设置页不会空白"""
        monkeypatch.setattr(
            plugin_loader, "_service_registry", {"asr": {"volcengine": "asr_volcengine"}}
        )
        monkeypatch.setattr(
            plugin_loader, "_plugin_meta",
            {"asr_volcengine": {"name": "火山 ASR"}},
        )
        items = plugin_loader.get_service_provider_items("asr")
        assert items[0]["config_schema_source"] == "builtin"
        keys = [f["key"] for f in items[0]["config_schema"]]
        assert "api_key" in keys
        assert keys == [f["key"] for f in get_builtin_schema("asr", "volcengine")]

    def test_unknown_provider_gets_empty_schema(self, monkeypatch):
        monkeypatch.setattr(
            plugin_loader, "_service_registry", {"tts": {"whatever": "x"}}
        )
        monkeypatch.setattr(plugin_loader, "_plugin_meta", {"x": {"name": "X"}})
        items = plugin_loader.get_service_provider_items("tts")
        assert items[0]["config_schema"] == []
