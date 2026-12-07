"""思考模式 reasoning_content 回传测试。

背景（2026-12-05 11:30 复现）：
  deepseek-v4-flash 是思考模式模型，多轮工具调用时回传带 tool_calls 的
  assistant 消息必须原样带回 reasoning_content，否则下一轮 start_chat 被
  供应商 400 拒绝："The reasoning_content in the thinking mode must be
  passed back to the API."。适配层之前把 reasoning_content 丢了，导致
  「改一下应用」这类需要 2+ 轮工具往返的请求整轮静默失败。

覆盖：
- 插件返回 reasoning_content 时，回传的 assistant 消息带上它
- 插件没返回（非思考模型）时，不带该字段，行为不变
- start_chat 报 reasoning_content 校验错时，补空字符串自动重试
- 其他 400 错误不触发补字段重试
"""
import json

import src.interfaces.service_plugin_adapter as spa


class FakeTM:
    plugin_configs = {}

    def get_all_tools_schema(self):
        return [{
            "type": "function",
            "function": {"name": "echo_tool", "parameters": {"type": "object", "properties": {}}},
        }]

    async def call_tool(self, name, args):
        return "ok"


def _install_mocks(monkeypatch, start_payloads, get_next_seq):
    """挂 _call_plugin_tool 桩。返回 start_chat 收到的消息快照列表。"""
    start_payloads = iter(start_payloads)
    get_next_seq = iter(get_next_seq)
    start_msgs = []

    async def fake_call(plugin_name, tool_suffix, args, tool_manager=None):
        if tool_suffix == "start_chat":
            start_msgs.append(json.loads(json.dumps(args["messages"])))
            return json.dumps(next(start_payloads))
        if tool_suffix == "get_next":
            return next(get_next_seq)
        if tool_suffix == "end_chat":
            return json.dumps({})
        return json.dumps({})

    monkeypatch.setattr(spa, "_call_plugin_tool", fake_call)
    # 测试进程没加载 LLM 服务插件，把插件解析也桩掉
    monkeypatch.setattr(spa, "get_service_plugin", lambda *a, **k: "llm_openai")
    return start_msgs


async def _collect(messages):
    out = []
    async for tok in spa.call_llm_chat(messages, {"api_key": "k"}, FakeTM()):
        out.append(tok)
    return out


def _tool_call_chunk(reasoning=None):
    chunk = {"token": "", "done": True, "error": None,
             "tool_calls": [{"id": "call_1", "function_name": "echo_tool",
                             "arguments": "{}", "index": 0}],
             "usage": {}}
    if reasoning is not None:
        chunk["reasoning_content"] = reasoning
    return json.dumps(chunk)


class TestReasoningPassback:
    async def test_reasoning_passed_back_on_second_round(self, monkeypatch):
        """两轮工具：第一轮返回 reasoning_content，第二轮 start_chat 的
        assistant 回传消息必须带 reasoning_content。"""
        start_msgs = _install_mocks(
            monkeypatch,
            [{"chat_id": "c1", "error": None}, {"chat_id": "c2", "error": None}],
            [
                _tool_call_chunk(reasoning="第一轮思考"),
                json.dumps({"token": "好", "done": False, "error": None}),
                json.dumps({"token": "了", "done": True, "error": None}),
            ],
        )
        out = await _collect([{"role": "user", "content": "改一下应用"}])

        assert "好" in out and "了" in out
        assert len(start_msgs) == 2
        assistants = [m for m in start_msgs[1]
                      if m.get("role") == "assistant" and m.get("tool_calls")]
        assert len(assistants) == 1
        assert assistants[0]["reasoning_content"] == "第一轮思考"

    async def test_no_reasoning_field_when_absent(self, monkeypatch):
        """非思考模型：不返回 reasoning_content，回传消息也不带该字段。"""
        start_msgs = _install_mocks(
            monkeypatch,
            [{"chat_id": "c1", "error": None}, {"chat_id": "c2", "error": None}],
            [
                _tool_call_chunk(),
                json.dumps({"token": "ok", "done": True, "error": None}),
            ],
        )
        await _collect([{"role": "user", "content": "改一下应用"}])

        assert len(start_msgs) == 2
        assistants = [m for m in start_msgs[1]
                      if m.get("role") == "assistant" and m.get("tool_calls")]
        assert len(assistants) == 1
        assert "reasoning_content" not in assistants[0]

    async def test_retry_on_reasoning_validation_error(self, monkeypatch):
        """start_chat 报 reasoning_content 校验错 → 补空字符串重试成功。"""
        start_msgs = _install_mocks(
            monkeypatch,
            [
                {"chat_id": "", "error": "HTTP 400: The `reasoning_content` "
                                         "in the thinking mode must be passed back"},
                {"chat_id": "c_ok", "error": None},
            ],
            [json.dumps({"token": "好", "done": True, "error": None})],
        )
        messages = [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": None,
             "tool_calls": [{"id": "call_0", "type": "function",
                             "function": {"name": "echo_tool", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "call_0", "content": "ok"},
        ]
        out = await _collect(messages)

        assert out == ["好"]
        assert len(start_msgs) == 2
        patched = [m for m in start_msgs[1]
                   if m.get("role") == "assistant" and m.get("tool_calls")]
        assert patched and patched[0]["reasoning_content"] == ""

    async def test_other_400_errors_do_not_retry(self, monkeypatch):
        """非 reasoning_content 错误不触发补字段重试。"""
        start_msgs = _install_mocks(
            monkeypatch,
            [{"chat_id": "", "error": "HTTP 401: invalid api key"}],
            [],
        )
        out = await _collect([{"role": "user", "content": "hi"}])

        assert len(start_msgs) == 1  # 只调了一次
        assert any("401" in t for t in out)
