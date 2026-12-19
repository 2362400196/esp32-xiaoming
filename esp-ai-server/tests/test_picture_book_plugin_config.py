"""绘本工坊插件配置化改造测试。

覆盖：
- manifest 声明生图模型 / 故事大模型配置字段，权限审计通过
- 插件配置读取（get_plugin_config 与裸 plugin_configs 两种上下文）
- 生图配置优先级与插件配置覆盖（含漏填地址不误用对话模型 base_url）
- 故事大模型三项填齐时直连，缺失时回退设备大模型
- 图像生成尺寸透传
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from src.infrastructure.plugin_manifest import load_manifest_from_dir
from src.infrastructure.plugin_security import check_permissions


def _load_plugin_module():
    plugin_path = (
        Path(__file__).resolve().parents[1]
        / "src" / "plugins" / "picture_book" / "plugin.py"
    )
    spec = importlib.util.spec_from_file_location("test_picture_book_mod", plugin_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


plugin = _load_plugin_module()
PLUGIN_DIR = Path(__file__).resolve().parents[1] / "src" / "plugins" / "picture_book"


class _FakeUserConfig:
    def __init__(self, creds: dict | None = None, llm_type: str = "openai"):
        self.llm_type = llm_type
        self._creds = creds or {}

    def get_llm_config(self, provider=None):
        return dict(self._creds)


class _FakeChannel:
    connected = True


class _FakeTM:
    def __init__(self, plugin_cfg: dict | None = None, creds: dict | None = None):
        self.device_id = "dev-1"
        self.channel = _FakeChannel()
        self.plugin_configs = {"picture_book": dict(plugin_cfg or {})}
        self.user_config = _FakeUserConfig(creds or {})

    def get_plugin_config(self, plugin_name: str, key: str, default: str = "") -> str:
        return str((self.plugin_configs.get(plugin_name) or {}).get(key) or default)


class _BareTM:
    """没有 get_plugin_config 方法，只有裸 plugin_configs（模拟后台/测试上下文）。"""

    def __init__(self, plugin_cfg: dict | None = None):
        self.device_id = "dev-2"
        self.channel = _FakeChannel()
        self.plugin_configs = {"picture_book": dict(plugin_cfg or {})}
        self.user_config = _FakeUserConfig({})


class TestManifest:
    def test_config_fields_declared(self):
        manifest = load_manifest_from_dir(PLUGIN_DIR)
        assert manifest is not None
        keys = {f["key"] for f in manifest.config_fields}
        assert {"image_api_key", "image_base_url", "image_model", "image_size",
                "llm_api_key", "llm_base_url", "llm_model"} <= keys
        by_key = {f["key"]: f for f in manifest.config_fields}
        assert by_key["image_api_key"]["type"] == "password"
        assert by_key["image_model"]["type"] == "text"
        # 下拉字段选项结构完整（前端 SchemaConfigForm 依赖 value/label）
        opts = by_key["image_size"]["options"]
        assert opts and all("value" in o and "label" in o for o in opts)

    def test_permissions_audit_passes(self):
        manifest = load_manifest_from_dir(PLUGIN_DIR)
        ok, undeclared = check_permissions(PLUGIN_DIR, manifest.permissions)
        assert ok, f"未声明的权限: {undeclared}"


class TestPluginConfigRead:
    def test_reads_plugin_cfg_via_getter(self):
        tm = _FakeTM({"image_model": "wan2.2-t2i-flash"})
        assert plugin._plugin_cfg(tm, "image_model") == "wan2.2-t2i-flash"
        assert plugin._plugin_cfg(tm, "missing", "dft") == "dft"

    def test_reads_bare_plugin_configs(self):
        tm = _BareTM({"image_model": "gpt-image-1"})
        assert plugin._plugin_cfg(tm, "image_model") == "gpt-image-1"


class TestImageConfig:
    def test_plugin_config_has_top_priority(self):
        tm = _FakeTM(
            {
                "image_api_key": "plug-img-key",
                "image_base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
                "image_model": "wan2.2-t2i-flash",
                "image_size": "768x768",
            },
            creds={
                "api_key": "chat-key",
                "base_url": "https://ark.cn-beijing.volces.com/api/v3",
                "image_api_key": "cred-img-key",
                "image_model": "cred-model",
            },
        )
        cfg, size = plugin._resolve_image_config(tm)
        assert cfg["image_api_key"] == "plug-img-key"
        assert cfg["image_base_url"].startswith("https://dashscope")
        assert cfg["image_model"] == "wan2.2-t2i-flash"
        assert size == "768x768"

    def test_plugin_key_without_base_url_does_not_use_chat_base_url(self):
        tm = _FakeTM(
            {"image_api_key": "plug-img-key", "image_model": "wan2.2-t2i-flash"},
            creds={
                "api_key": "chat-key",
                "base_url": "https://api.deepseek.com/v1",
            },
        )
        cfg, _ = plugin._resolve_image_config(tm)
        assert cfg["image_api_key"] == "plug-img-key"
        assert "deepseek" not in cfg["image_base_url"]

    def test_empty_plugin_config_falls_back_to_device_creds(self):
        tm = _FakeTM({}, creds={
            "api_key": "chat-key",
            "base_url": "https://ark.cn-beijing.volces.com/api/v3",
        })
        cfg, size = plugin._resolve_image_config(tm)
        assert cfg["image_api_key"] == "chat-key"
        assert cfg["image_base_url"].startswith("https://ark.cn-beijing")
        assert size == ""


class TestPluginLlm:
    def test_llm_config_requires_all_three(self):
        tm = _FakeTM({"llm_api_key": "k", "llm_model": "m"})
        assert plugin._plugin_llm_config(tm) == {}
        tm = _FakeTM({
            "llm_api_key": "k",
            "llm_base_url": "https://api.deepseek.com/v1",
            "llm_model": "deepseek-v4-flash",
        })
        cfg = plugin._plugin_llm_config(tm)
        assert cfg == {
            "api_key": "k",
            "base_url": "https://api.deepseek.com/v1",
            "model": "deepseek-v4-flash",
        }

    @pytest.mark.asyncio
    async def test_make_llm_uses_plugin_config_directly(self, monkeypatch):
        captured = {}

        class FakeGateway:
            def __init__(self, config=None, tool_manager=None):
                captured["config"] = config
                captured["tool_manager"] = tool_manager

            async def generate_ex(self, msgs, **kwargs):
                captured["kwargs"] = kwargs
                return {"content": "故事正文"}

            async def aclose(self):
                captured["closed"] = True

        monkeypatch.setattr(
            "src.interfaces.llm_gateways.OpenAILLMGateway", FakeGateway)
        tm = _FakeTM({
            "llm_api_key": "k",
            "llm_base_url": "https://api.deepseek.com/v1",
            "llm_model": "deepseek-v4-flash",
        })
        ask, close = plugin._make_llm(tm)
        text = await ask("写个故事", "系统提示")
        await close()
        assert text == "故事正文"
        assert captured["config"]["model"] == "deepseek-v4-flash"
        assert captured["config"]["base_url"] == "https://api.deepseek.com/v1"
        assert captured["config"]["api_key"] == "k"
        assert captured["tool_manager"] is None
        assert captured["kwargs"].get("no_thinking") is True
        assert captured["closed"] is True


class TestImageGeneratorSize:
    @pytest.mark.asyncio
    async def test_generate_and_save_passes_size(self, tmp_path, monkeypatch):
        from src.use_cases.image_generator import ImageGenerator

        gen = ImageGenerator(api_key="k", base_url="https://x/v1", model="m")
        seen = {}

        async def fake_generate(prompt, device_llm_config=None, size=None):
            seen["prompt"] = prompt
            seen["size"] = size
            return b"jpeg-bytes", None

        monkeypatch.setattr(gen, "generate", fake_generate)
        url, err = await gen.generate_and_save(
            "一只小熊", save_dir=str(tmp_path), size="512x512")
        assert err is None
        assert url.startswith("/picture_book_images/")
        assert seen["size"] == "512x512"
        saved = Path(tmp_path) / url.rsplit("/", 1)[-1]
        assert saved.read_bytes() == b"jpeg-bytes"


class TestPluginFrontend:
    """插件独立页面：manifest 声明 + 前端 API 挂载 + 掩码处理。"""

    def test_manifest_declares_frontend(self):
        manifest = load_manifest_from_dir(PLUGIN_DIR)
        assert manifest is not None
        assert manifest.frontend is True
        fc = manifest.frontend_config or {}
        assert fc.get("nav_label") == "绘本工坊"
        assert fc.get("width") == "full"
        # 前端目录存在入口，服务端才能挂到导航
        index = PLUGIN_DIR / "frontend" / "index.html"
        assert index.is_file(), "缺少 frontend/index.html"
        html = index.read_text("utf-8")
        assert "postMessage" in html and "api/v1/plugins/picture_book/exec" in html

    def test_frontend_api_registered(self):
        expected = {"get_config", "save_config", "list_image_models",
                    "test_image", "test_story", "get_limits"}
        assert expected.issubset(set(plugin.frontend_api.keys()))

    def test_public_cfg_masks_secrets(self):
        out = plugin._public_cfg({
            "image_api_key": "sk-secret",
            "image_model": "wan2.2-t2i-flash",
            "image_size": "768x768",
        })
        assert out["image_api_key"] == "••••••••"
        assert out["image_api_key_set"] is True
        assert out["image_model"] == "wan2.2-t2i-flash"

    def test_merge_secrets_keeps_old_on_mask(self):
        merged = plugin._merge_secrets(
            {"image_api_key": "••••••••", "image_model": "m1"},
            {"image_api_key": "sk-old"},
        )
        assert merged["image_api_key"] == "sk-old"
        assert merged["image_model"] == "m1"
        # 明确传空串 = 清空
        cleared = plugin._merge_secrets(
            {"image_api_key": ""},
            {"image_api_key": "sk-old"},
        )
        assert cleared["image_api_key"] == ""

    async def test_get_config_empty_device(self, monkeypatch):
        """无设备也能返回带默认尺寸的空配置，前端不至于白屏。"""
        async def fake_load(mac):
            return {}
        monkeypatch.setattr(plugin, "_load_device_plugin_configs", fake_load)
        cfg = await plugin._api_get_config("dev-x")
        assert cfg["image_size"] == "1024x1024"
        assert cfg["image_api_key_set"] is False
        assert "_effective" in cfg

    async def test_save_config_writes_and_hot_reload(self, monkeypatch):
        saved = {}

        class _Repo:
            async def find_by_mac(self, mac):
                return ("db-1",)

            async def get_device_config(self, db_id):
                return {"plugin_configs": {}}

            async def update_device_partial(self, db_id, patch):
                saved.update(patch)
                return True

        monkeypatch.setattr(
            "src.infrastructure.db.repositories.device_repository.DeviceRepository",
            _Repo)
        reloaded = []
        monkeypatch.setattr(
            "src.infrastructure.web._hot_reload_device_config",
            lambda mac: reloaded.append(mac))

        cfg = await plugin._api_save_config("dev-x", {
            "image_api_key": "sk-new",
            "image_base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1/",
            "image_model": "wan2.2-t2i-flash",
            "image_size": "768x768",
        })
        # 接口地址末尾斜杠被去掉
        stored = saved["plugin_configs"]["picture_book"]
        assert stored["image_base_url"] == (
            "https://dashscope.aliyuncs.com/compatible-mode/v1")
        # 密钥以掩码返回，不明文外泄
        assert cfg["image_api_key"] == "••••••••"
        assert stored["image_api_key"] == "sk-new"
        assert reloaded == ["dev-x"]

    async def test_list_image_models_covers_vendors(self):
        models = await plugin._api_list_image_models()
        assert len(models) >= 3
        for m in models:
            assert m.get("model") and m.get("base_url")

    async def test_get_limits(self):
        lim = await plugin._api_get_limits()
        assert lim["pages_min"] <= lim["pages_max"]
        assert lim["sizes"] and all("value" in s for s in lim["sizes"])
