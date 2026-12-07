"""设备 Lua ai 模块服务端桥测试。

覆盖 handle_lua_ai_request 场景：
1. op=ask 成功 → lua_ai_response{ok=true, text}
2. op=ask 带 system_prompt → LLM 收到 system + user 消息
3. op=tts → 走 speak_to_device 播报并回执
4. 空文本 / 未知 op → ok=false + 错误信息
5. LLM 异常 → ok=false + 错误信息
6. op=tool 成功 / 缺工具名 / tool_mgr 未就绪 / 结果截断
7. op=listen：fsm 忙 / ASR 未配置 / 超时收尾 / 正常成功（on_vad_end 侧 event 唤醒）
"""

import asyncio
from unittest.mock import patch

import pytest

import src.use_cases.lua_ai_bridge as lua_ai_bridge
from src.use_cases.lua_ai_bridge import handle_lua_ai_request


class FakeChannel:
    def __init__(self):
        self.sent = []

    async def send_json(self, data: dict):
        self.sent.append(data)

    @property
    def last(self) -> dict:
        assert self.sent, "未发送任何应答"
        return self.sent[-1]


class FakeHandler:
    def __init__(self, llm=None):
        self.channel = FakeChannel()
        self.device_key = "bound_testdev"
        self.device_mac = ""
        self.llm_processor = llm


class FakeLLM:
    def __init__(self, answer="好的", error=None):
        self._answer = answer
        self._error = error
        self.calls = []

    async def generate(self, messages, **kwargs):
        self.calls.append(messages)
        if self._error:
            raise self._error
        return self._answer


def _req(**kw):
    base = {"type": "instruct", "command_id": "lua_ai_request", "req_id": 7}
    base.update(kw)
    return base


@pytest.mark.asyncio
async def test_ask_success_returns_text():
    llm = FakeLLM("今天晴，25 度")
    h = FakeHandler(llm)
    await handle_lua_ai_request(h, _req(op="ask", text="今天天气怎么样"))
    resp = h.channel.last
    assert resp["command_id"] == "lua_ai_response"
    assert resp["req_id"] == 7
    assert resp["ok"] is True
    assert resp["text"] == "今天晴，25 度"


@pytest.mark.asyncio
async def test_ask_passes_system_prompt():
    llm = FakeLLM("好的")
    h = FakeHandler(llm)
    await handle_lua_ai_request(
        h, _req(op="ask", text="自我介绍", system_prompt="你是桌面小机器人")
    )
    messages = llm.calls[-1]
    assert messages[0] == {"role": "system", "content": "你是桌面小机器人"}
    assert messages[1] == {"role": "user", "content": "自我介绍"}


@pytest.mark.asyncio
async def test_tts_uses_speak_to_device():
    h = FakeHandler()
    with patch(
        "src.use_cases.sdk.infrastructure.speak_to_device",
        new=make_async_stub(True),
    ) as stub:
        await handle_lua_ai_request(h, _req(op="tts", text="已为您打开灯"))
    assert stub.awaited == ["bound_testdev", "已为您打开灯"]
    assert h.channel.last["ok"] is True


def make_async_stub(result):
    async def _stub(*args):
        _stub.awaited = list(args)
        return result
    _stub.awaited = []
    return _stub


@pytest.mark.asyncio
async def test_empty_text_rejected():
    h = FakeHandler(FakeLLM())
    await handle_lua_ai_request(h, _req(op="ask", text=""))
    resp = h.channel.last
    assert resp["ok"] is False
    assert "empty" in resp["error"]


@pytest.mark.asyncio
async def test_unknown_op_rejected():
    h = FakeHandler()
    await handle_lua_ai_request(h, _req(op="dance", text="跳一个"))
    resp = h.channel.last
    assert resp["ok"] is False
    assert "unknown op" in resp["error"]


@pytest.mark.asyncio
async def test_ask_llm_error_returns_error():
    llm = FakeLLM(error=RuntimeError("boom"))
    h = FakeHandler(llm)
    await handle_lua_ai_request(h, _req(op="ask", text="hi"))
    resp = h.channel.last
    assert resp["ok"] is False
    assert "boom" in resp["error"]


def test_bridge_importable_without_asyncio_loop():
    """模块可导入（语法/依赖完整性）。"""
    from src.use_cases import lua_ai_bridge  # noqa: F401
    assert hasattr(lua_ai_bridge, "handle_lua_ai_request")


# ── op=tool（ai.call / server.call）────────────────────────────


class FakeToolMgr:
    def __init__(self, result="ok: 25 度", error=None):
        self._result = result
        self._error = error
        self.calls = []

    async def call_tool(self, tool_name, arguments):
        self.calls.append((tool_name, arguments))
        if self._error:
            raise self._error
        return self._result


class FakeFSM:
    def __init__(self, state):
        self._state = state

    def get(self):
        return self._state


@pytest.mark.asyncio
async def test_tool_call_success():
    tm = FakeToolMgr("杭州 25 度")
    h = FakeHandler()
    h.tool_mgr = tm
    await handle_lua_ai_request(h, _req(op="tool", text="weather", params={"city": "杭州"}))
    assert tm.calls == [("weather", {"city": "杭州"})]
    resp = h.channel.last
    assert resp["ok"] is True
    assert resp["text"] == "杭州 25 度"


@pytest.mark.asyncio
async def test_tool_call_missing_name():
    h = FakeHandler()
    h.tool_mgr = FakeToolMgr()
    await handle_lua_ai_request(h, _req(op="tool", text=""))
    resp = h.channel.last
    assert resp["ok"] is False
    assert "tool name" in resp["error"]


@pytest.mark.asyncio
async def test_tool_call_mgr_not_ready():
    h = FakeHandler()
    h.tool_mgr = None
    await handle_lua_ai_request(h, _req(op="tool", text="weather"))
    resp = h.channel.last
    assert resp["ok"] is False
    assert "tool manager" in resp["error"]


@pytest.mark.asyncio
async def test_tool_call_params_not_dict_ignored():
    tm = FakeToolMgr("res")
    h = FakeHandler()
    h.tool_mgr = tm
    await handle_lua_ai_request(h, _req(op="tool", text="weather", params="bad"))
    assert tm.calls == [("weather", {})]
    assert h.channel.last["ok"] is True


@pytest.mark.asyncio
async def test_tool_call_result_truncated():
    tm = FakeToolMgr("x" * 5000)
    h = FakeHandler()
    h.tool_mgr = tm
    await handle_lua_ai_request(h, _req(op="tool", text="memory", params={}))
    resp = h.channel.last
    assert resp["ok"] is True
    assert len(resp["text"]) <= 3600
    assert resp["text"].endswith("…(已截断)")


@pytest.mark.asyncio
async def test_tool_call_error_returned():
    tm = FakeToolMgr(error=RuntimeError("插件炸了"))
    h = FakeHandler()
    h.tool_mgr = tm
    await handle_lua_ai_request(h, _req(op="tool", text="weather"))
    resp = h.channel.last
    assert resp["ok"] is False
    assert "插件炸了" in resp["error"]


# ── op=listen（ai.listen 听写）─────────────────────────────────


class FakeSession:
    def __init__(self):
        self.runtime = type("R", (), {"asr_processed": False})()
        self.ended = False

    async def drain_asr(self):
        pass

    async def send_session_end(self):
        self.ended = True


def _listen_handler(fsm_state=None, asr=True):
    from src.domain.entities import SessionState
    h = FakeHandler()
    h.fsm = FakeFSM(fsm_state if fsm_state is not None else SessionState.IDLE)
    if asr:
        h.asr_client = object()
    h.session = FakeSession()
    return h


@pytest.mark.asyncio
async def test_listen_busy_when_not_idle():
    from src.domain.entities import SessionState
    h = _listen_handler(fsm_state=SessionState.TTS)
    await handle_lua_ai_request(h, _req(op="listen", timeout=3000))
    resp = h.channel.last
    assert resp["ok"] is False
    assert "busy" in resp["error"]


@pytest.mark.asyncio
async def test_listen_no_asr_client():
    h = _listen_handler(asr=False)
    await handle_lua_ai_request(h, _req(op="listen", timeout=3000))
    resp = h.channel.last
    assert resp["ok"] is False
    assert "asr" in resp["error"]


@pytest.mark.asyncio
async def test_listen_timeout_cleanup():
    """无人说话超时：标记 asr_processed、发 session_end、回 listen timeout。"""
    h = _listen_handler()

    async def fake_start_next_asr():
        pass  # ASR 启动后无人触发 on_vad_end

    h._start_next_asr = fake_start_next_asr
    with patch.object(lua_ai_bridge, "_LISTEN_TAIL_S", 0.05):
        await handle_lua_ai_request(h, _req(op="listen", timeout=100))
    resp = h.channel.last
    assert resp["ok"] is False
    assert resp["error"] == "listen timeout"
    assert h.session.runtime.asr_processed is True
    assert h.session.ended is True
    assert getattr(h, "lua_listen_mode", None) is None


@pytest.mark.asyncio
async def test_listen_success_event_wakeup():
    """ASR 会话启动后 on_vad_end 侧（此处用 event 模拟）set 唤醒等待。"""
    h = _listen_handler()

    async def fake_start_next_asr():
        # 模拟 VAD 断句：识别完成，唤醒 bridge 等待（真实由 asr.py on_vad_end 触发）
        await asyncio.sleep(0.01)
        h.lua_listen_mode["event"].set()

    h._start_next_asr = fake_start_next_asr
    with patch.object(lua_ai_bridge, "_LISTEN_TAIL_S", 1.0):
        await handle_lua_ai_request(h, _req(op="listen", timeout=100))
    # 成功路径回执由 on_vad_end 发（真实链路），bridge 不重复回执
    assert h.channel.sent == []
    assert getattr(h, "lua_listen_mode", None) is not None  # 等待中未清理，由 on_vad_end 置空


@pytest.mark.asyncio
async def test_listen_asr_start_failure():
    h = _listen_handler()

    async def fail_start():
        raise RuntimeError("iat fail")

    h._start_next_asr = fail_start
    await handle_lua_ai_request(h, _req(op="listen", timeout=3000))
    resp = h.channel.last
    assert resp["ok"] is False
    assert "asr start failed" in resp["error"]
    assert getattr(h, "lua_listen_mode", None) is None
