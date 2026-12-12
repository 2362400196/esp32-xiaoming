"""LLM 网关连接失败重试测试。

背景（2026-12-05 实测日志）：
  02:36:01 用户「你这个鱼做的一点都不像」→ 意图识别正确、过渡语已播，
  02:36:03 ``[PluginLLM] LLM error: All connection attempts failed``，
  整轮直接结束 —— 用户听到"好，我这就改"后再无下文。

覆盖：
- 连接类错误在未出字时重试，恢复后继续正常输出
- 重试用尽仍失败 → 抛出错误 token（由 pipeline 转成兜底播报）
- 已经吐过正文再失败 → 不重试，避免重复半句话
- 非连接类错误（401 等）→ 不重试，快速失败
- 402 友好文本 → 直接透传，不重试
"""
import pytest

import src.interfaces.plugin_gateways as pg
from src.interfaces.plugin_gateways import PluginLLMGateway
from src.use_cases.pipeline import LLM_ERROR_PREFIX

CONN_ERR = f"{LLM_ERROR_PREFIX}: All connection attempts failed"


def _patch_call_llm_chat(monkeypatch, behaviors):
    """behaviors: 每次调用的行为列表。

    元素是 list[str]（正常 token 序列）或 str（错误 token）。
    """
    calls = []
    seq = iter(behaviors)

    async def fake_call_llm_chat(messages, config, tool_manager,
                                 provider=None,
                                 usage_sink=None, progress_hook=None):
        calls.append(1)
        behavior = next(seq)
        if progress_hook:
            progress_hook()
        if isinstance(behavior, str):
            yield behavior
            return
        for tok in behavior:
            if progress_hook:
                progress_hook()
            yield tok

    monkeypatch.setattr(pg, "call_llm_chat", fake_call_llm_chat)
    # 去掉退避等待，测试不需要真等
    monkeypatch.setattr(pg, "_LLM_RETRY_BACKOFF", (0.0, 0.0))
    return calls


async def _collect(gateway, messages=None):
    out = []
    async for tok in gateway.stream_chat(messages or [{"role": "user", "content": "hi"}]):
        out.append(tok)
    return out


class TestStreamChatRetry:
    async def test_retry_then_success(self, monkeypatch):
        calls = _patch_call_llm_chat(monkeypatch, [CONN_ERR, CONN_ERR, ["好", "的"]])
        gw = PluginLLMGateway(config={"api_key": "k"})
        out = await _collect(gw)
        assert out == ["好", "的"]
        assert len(calls) == 3

    async def test_give_up_after_max_attempts(self, monkeypatch):
        calls = _patch_call_llm_chat(monkeypatch, [CONN_ERR] * 3)
        gw = PluginLLMGateway(config={"api_key": "k"})
        out = await _collect(gw)
        assert len(calls) == 3
        assert out and out[-1].startswith(LLM_ERROR_PREFIX)

    async def test_no_retry_after_emitting_text(self, monkeypatch):
        """已经出字后失败不能重放，否则用户会听到重复内容。"""
        calls = _patch_call_llm_chat(monkeypatch, [["你", "好", CONN_ERR]])
        gw = PluginLLMGateway(config={"api_key": "k"})
        out = await _collect(gw)
        assert len(calls) == 1
        assert out[:2] == ["你", "好"]
        assert out[-1].startswith(LLM_ERROR_PREFIX)

    async def test_non_retryable_error_fails_fast(self, monkeypatch):
        err = f"{LLM_ERROR_PREFIX}: HTTP 401: invalid api key"
        calls = _patch_call_llm_chat(monkeypatch, [err])
        gw = PluginLLMGateway(config={"api_key": "k"})
        out = await _collect(gw)
        assert len(calls) == 1
        assert out == [err]

    async def test_402_friendly_text_passthrough(self, monkeypatch):
        calls = _patch_call_llm_chat(monkeypatch, ["大模型欠费啦"])
        gw = PluginLLMGateway(config={"api_key": "k"})
        out = await _collect(gw)
        assert len(calls) == 1
        assert out == ["大模型欠费啦"]

    async def test_exception_is_retried(self, monkeypatch):
        """适配器直接抛异常（而非错误 token）也要走同一条重试路径。"""
        calls = []

        async def fake(messages, config, tool_manager, provider=None,
                       usage_sink=None, progress_hook=None):
            calls.append(1)
            if len(calls) == 1:
                raise OSError("All connection attempts failed")
            yield "恢复"

        monkeypatch.setattr(pg, "call_llm_chat", fake)
        monkeypatch.setattr(pg, "_LLM_RETRY_BACKOFF", (0.0, 0.0))
        gw = PluginLLMGateway(config={"api_key": "k"})
        out = await _collect(gw)
        assert out == ["恢复"]
        assert len(calls) == 2
