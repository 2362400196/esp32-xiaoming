"""通用 OpenAI 兼容 LLM 服务插件测试。

覆盖：
- manifest / config_schema / 权限审计
- base_url 归一化
- 请求体构建（temperature / max_tokens / extra_headers / extra_body / tools）
- SSE 真流式：正文、reasoning_content、finish_reason 后的 usage 归一化、[DONE]
- 工具调用：函数名提前上报 tool_name、分片参数累积
- 非流式 JSON 响应兜底
- stream_options 不被支持时自动去掉重试
- 设备配置块保留插件扩展字段（DeviceConfig.get_llm_config）
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from src.infrastructure.plugin_manifest import PluginManifest
from src.infrastructure.plugin_security import check_permissions
from src.use_cases.device_config import DeviceConfig


def _load_plugin_module():
    plugin_path = (
        Path(__file__).resolve().parents[1]
        / "src" / "plugins" / "llm_openai_compatible" / "plugin.py"
    )
    spec = importlib.util.spec_from_file_location("test_llm_openai_compatible_mod", plugin_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


plugin = _load_plugin_module()


@pytest.fixture(autouse=True)
def _clear_sessions():
    plugin._sessions.clear()
    yield
    plugin._sessions.clear()


def _mock_stream(monkeypatch, lines, open_error=None):
    """挂载假的 http_stream_* 助手，返回记录器。"""
    record = {"opened": [], "read": 0, "closed": []}
    queue = list(lines)
    calls = {"n": 0}

    async def fake_open(method, url, headers=None, content=None, timeout=30.0):
        calls["n"] += 1
        record["opened"].append({
            "method": method, "url": url, "headers": headers or {},
            "body": json.loads(content) if content else None, "timeout": timeout,
        })
        if open_error and calls["n"] == 1:
            return None, open_error
        return "stream-1", None

    async def fake_read(stream_id, timeout=0.5):
        record["read"] += 1
        if queue:
            return queue.pop(0), None
        return None, None

    async def fake_close(stream_id):
        record["closed"].append(stream_id)

    monkeypatch.setattr(plugin, "http_stream_open", fake_open)
    monkeypatch.setattr(plugin, "http_stream_read", fake_read)
    monkeypatch.setattr(plugin, "http_stream_close", fake_close)
    return record


class TestManifestAndAudit:
    def test_manifest_valid(self):
        plugin_dir = (
            Path(__file__).resolve().parents[1]
            / "src" / "plugins" / "llm_openai_compatible"
        )
        data = json.loads((plugin_dir / "manifest.json").read_text(encoding="utf-8"))
        manifest = PluginManifest.model_validate(data)
        assert manifest.id == "llm_openai_compatible"
        assert manifest.provides == {"llm": ["openai_compatible"]}
        assert manifest.optional is True
        fields = manifest.config_schema["llm"]["openai_compatible"]
        keys = {f["key"] for f in fields}
        assert {"api_key", "base_url", "model"} <= keys
        assert {"temperature", "max_tokens", "image_model"} <= keys

    def test_permissions_declared(self):
        plugin_dir = (
            Path(__file__).resolve().parents[1]
            / "src" / "plugins" / "llm_openai_compatible"
        )
        ok, undeclared = check_permissions(plugin_dir, ["network"])
        assert ok, f"未声明的权限: {undeclared}"


class TestUrlNormalize:
    def test_cases(self):
        n = plugin._normalize_chat_url
        assert n("") == "https://api.openai.com/v1/chat/completions"
        assert n("https://api.openai.com") == "https://api.openai.com/v1/chat/completions"
        assert n("https://api.openai.com/") == "https://api.openai.com/v1/chat/completions"
        assert (
            n("https://dashscope.aliyuncs.com/compatible-mode/v1")
            == "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
        )
        assert (
            n("https://api.deepseek.com/v1/")
            == "https://api.deepseek.com/v1/chat/completions"
        )
        assert (
            n("http://localhost:11434/v1/chat/completions")
            == "http://localhost:11434/v1/chat/completions"
        )


class TestStartChat:
    async def test_missing_model_errors(self, monkeypatch):
        _mock_stream(monkeypatch, [])
        r = await plugin.llm_openai_compatible_start_chat(
            [{"role": "user", "content": "hi"}],
            {"base_url": "https://api.openai.com/v1", "model": ""},
        )
        assert r["chat_id"] == ""
        assert "模型" in r["error"]

    async def test_builds_payload_and_headers(self, monkeypatch):
        rec = _mock_stream(monkeypatch, ["data: [DONE]"])
        r = await plugin.llm_openai_compatible_start_chat(
            [{"role": "user", "content": "hi"}],
            {
                "api_key": "sk-abc",
                "base_url": "https://example.com/v1",
                "model": "gpt-4o-mini",
                "temperature": "0.3",
                "max_tokens": 512,
                "extra_headers": '{"X-Trace": "1"}',
                "extra_body": '{"enable_thinking": false}',
                "tools": [{"type": "function", "function": {"name": "foo"}}],
            },
        )
        assert r["error"] is None and r["chat_id"]
        opened = rec["opened"][0]
        assert opened["url"] == "https://example.com/v1/chat/completions"
        assert opened["headers"]["Authorization"] == "Bearer sk-abc"
        assert opened["headers"]["X-Trace"] == "1"
        body = opened["body"]
        assert body["model"] == "gpt-4o-mini"
        assert body["stream"] is True
        assert body["stream_options"] == {"include_usage": True}
        assert body["temperature"] == 0.3
        assert body["max_tokens"] == 512
        assert body["enable_thinking"] is False
        assert body["tools"][0]["function"]["name"] == "foo"
        assert body["tool_choice"] == "auto"

    async def test_empty_api_key_omits_auth_header(self, monkeypatch):
        rec = _mock_stream(monkeypatch, ["data: [DONE]"])
        r = await plugin.llm_openai_compatible_start_chat(
            [{"role": "user", "content": "hi"}],
            {"base_url": "http://localhost:11434/v1", "model": "qwen2.5"},
        )
        assert r["error"] is None
        headers = rec["opened"][0]["headers"]
        assert "Authorization" not in headers

    async def test_invalid_extra_body_errors(self, monkeypatch):
        _mock_stream(monkeypatch, [])
        r = await plugin.llm_openai_compatible_start_chat(
            [{"role": "user", "content": "hi"}],
            {"base_url": "https://example.com/v1", "model": "m", "extra_body": "{bad"},
        )
        assert r["chat_id"] == ""
        assert "JSON" in r["error"]

    async def test_stream_options_retry(self, monkeypatch):
        rec = _mock_stream(
            monkeypatch,
            ["data: [DONE]"],
            open_error=RuntimeError("HTTP 400: unknown field: stream_options"),
        )
        r = await plugin.llm_openai_compatible_start_chat(
            [{"role": "user", "content": "hi"}],
            {"base_url": "https://example.com/v1", "model": "m", "api_key": "k"},
        )
        assert r["error"] is None
        assert len(rec["opened"]) == 2
        assert "stream_options" in rec["opened"][0]["body"]
        assert "stream_options" not in rec["opened"][1]["body"]


class TestStreaming:
    async def test_content_reasoning_usage(self, monkeypatch):
        lines = [
            'data: {"choices":[{"delta":{"reasoning_content":"先想想"}}]}',
            'data: {"choices":[{"delta":{"content":"你好"}}]}',
            'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}',
            'data: {"choices":[],"usage":{"prompt_tokens":10,"completion_tokens":5,'
            '"prompt_tokens_details":{"cached_tokens":3}}}',
            "data: [DONE]",
        ]
        _mock_stream(monkeypatch, lines)
        r = await plugin.llm_openai_compatible_start_chat(
            [{"role": "user", "content": "hi"}],
            {"base_url": "https://example.com/v1", "model": "m", "api_key": "k"},
        )
        chat_id = r["chat_id"]

        first = await plugin.llm_openai_compatible_get_next(chat_id)
        assert first["token"] == "你好" and not first["done"]

        second = await plugin.llm_openai_compatible_get_next(chat_id)
        assert second["done"] is True
        assert second["error"] is None
        assert second["tool_calls"] == []
        assert second["reasoning_content"] == "先想想"
        assert second["usage"]["prompt_tokens"] == 10
        assert second["usage"]["prompt_cache_hit_tokens"] == 3

    async def test_tool_call_stream_and_early_name(self, monkeypatch):
        lines = [
            'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_1",'
            '"function":{"name":"make_app","arguments":""}}]}}]}',
            'data: {"choices":[{"delta":{"tool_calls":[{"index":0,'
            '"function":{"arguments":"{\\"name\\":"}}]}}]}',
            'data: {"choices":[{"delta":{"tool_calls":[{"index":0,'
            '"function":{"arguments":"\\"鱼\\"}"}}]}}]}',
            'data: {"choices":[{"delta":{},"finish_reason":"tool_calls"}]}',
            "data: [DONE]",
        ]
        _mock_stream(monkeypatch, lines)
        r = await plugin.llm_openai_compatible_start_chat(
            [{"role": "user", "content": "做个游戏"}],
            {"base_url": "https://example.com/v1", "model": "m", "api_key": "k"},
        )
        chat_id = r["chat_id"]

        name_chunk = await plugin.llm_openai_compatible_get_next(chat_id)
        assert name_chunk.get("tool_name") == "make_app"
        assert name_chunk["token"] == ""

        nxt = await plugin.llm_openai_compatible_get_next(chat_id)
        while not nxt.get("done"):
            nxt = await plugin.llm_openai_compatible_get_next(chat_id)
        assert len(nxt["tool_calls"]) == 1
        tc = nxt["tool_calls"][0]
        assert tc["id"] == "call_1"
        assert tc["function_name"] == "make_app"
        assert json.loads(tc["arguments"]) == {"name": "鱼"}

    async def test_non_sse_json_fallback(self, monkeypatch):
        lines = [
            '{"choices":[{"message":{"role":"assistant","content":"完整回答"}}]}'
        ]
        _mock_stream(monkeypatch, lines)
        r = await plugin.llm_openai_compatible_start_chat(
            [{"role": "user", "content": "hi"}],
            {"base_url": "https://example.com/v1", "model": "m", "api_key": "k"},
        )
        chat_id = r["chat_id"]
        first = await plugin.llm_openai_compatible_get_next(chat_id)
        assert first["token"] == "完整回答"
        second = await plugin.llm_openai_compatible_get_next(chat_id)
        assert second["done"] is True

    async def test_content_and_finish_same_chunk(self, monkeypatch):
        lines = [
            'data: {"choices":[{"delta":{"content":"最后一句"},'
            '"finish_reason":"stop"}]}',
            "data: [DONE]",
        ]
        _mock_stream(monkeypatch, lines)
        r = await plugin.llm_openai_compatible_start_chat(
            [{"role": "user", "content": "hi"}],
            {"base_url": "https://example.com/v1", "model": "m", "api_key": "k"},
        )
        chat_id = r["chat_id"]
        first = await plugin.llm_openai_compatible_get_next(chat_id)
        assert first["token"] == "最后一句"
        second = await plugin.llm_openai_compatible_get_next(chat_id)
        assert second["done"] is True

    async def test_end_chat_closes_stream(self, monkeypatch):
        rec = _mock_stream(monkeypatch, ["data: [DONE]"])
        r = await plugin.llm_openai_compatible_start_chat(
            [{"role": "user", "content": "hi"}],
            {"base_url": "https://example.com/v1", "model": "m", "api_key": "k"},
        )
        await plugin.llm_openai_compatible_end_chat(r["chat_id"])
        assert "stream-1" in rec["closed"]
        assert r["chat_id"] not in plugin._sessions


class TestDeviceConfigExtras:
    def test_get_llm_config_keeps_plugin_fields(self):
        cfg = DeviceConfig(
            device_id="d1",
            llm_type="openai_compatible",
            llm_config_blocks={
                "openai_compatible": {
                    "api_key": "sk-x",
                    "base_url": "https://example.com/v1",
                    "model": "gpt-4o-mini",
                    "temperature": 0.3,
                    "max_tokens": 1024,
                    "image_model": "gpt-image-1",
                    "image_base_url": "https://img.example.com/v1",
                }
            },
        )
        out = cfg.get_llm_config("openai_compatible")
        assert out["api_key"] == "sk-x"
        assert out["temperature"] == 0.3
        assert out["max_tokens"] == 1024
        assert out["image_model"] == "gpt-image-1"
        assert out["image_base_url"] == "https://img.example.com/v1"

    def test_legacy_fallback_fills_credentials(self):
        cfg = DeviceConfig(
            device_id="d2",
            llm_type="openai_compatible",
            llm_api_key="sk-legacy",
            llm_model="m-legacy",
        )
        out = cfg.get_llm_config("openai_compatible")
        assert out["api_key"] == "sk-legacy"
        assert out["model"] == "m-legacy"
