"""AsrMixin.on_vad_end 的 Lua 听写分支测试。

ai.listen 流程中 lua_ai_bridge 标记 handler.lua_listen_mode 后，
VAD 断句应把识别文本经 lua_ai_response 直接回给设备脚本，
不走 LLM/TTS 管线（与 intercom_dictation 同构）。
"""

import asyncio
import time

import pytest

from src.interfaces.ws_session.asr import AsrMixin


class FakeChannel:
    def __init__(self):
        self.sent = []

    async def send_json(self, data: dict):
        self.sent.append(data)


class FakeRuntime:
    def __init__(self, asr_full_text=""):
        self.asr_full_text = asr_full_text
        self.asr_processed = False


class FakeBilling:
    def __init__(self):
        self.added = []

    def add_asr(self, minutes):
        self.added.append(minutes)


class FakeSession:
    def __init__(self, text=""):
        self.runtime = FakeRuntime(text)
        self.billing = FakeBilling()
        self.session_id = "test"
        self.ended = False

    async def drain_asr(self):
        pass

    async def send_session_end(self):
        self.ended = True


def make_mixin(session):
    """构造仅含 on_vad_end 所需属性的最小 handler。"""
    h = AsrMixin.__new__(AsrMixin)  # 跳过 __init__（依赖完整会话）
    h.session = session
    h.channel = FakeChannel()
    h._vad_end_lock = asyncio.Lock()
    h.tts_done_waiter = None
    h.settings = type("S", (), {})()
    h.user_config = None
    return h


@pytest.mark.asyncio
async def test_vad_end_listen_mode_replies_text():
    session = FakeSession("打开客厅的灯")
    h = make_mixin(session)
    ev = asyncio.Event()
    h.lua_listen_mode = {"req_id": 9, "event": ev}

    await h.on_vad_end()

    assert ev.is_set()
    assert h.lua_listen_mode is None
    resp = h.channel.sent[-1]
    assert resp["command_id"] == "lua_ai_response"
    assert resp["req_id"] == 9
    assert resp["ok"] is True
    assert resp["text"] == "打开客厅的灯"
    assert session.ended is True
    assert session.runtime.asr_processed is True
    # 计费已累加（不抛异常即可，_billing_asr_minutes 未 mock 时走 except 分支）
    assert session.billing.added == [] or isinstance(session.billing.added[0], float)


@pytest.mark.asyncio
async def test_vad_end_listen_mode_empty_text_still_replies():
    """没人说话（ASR 空结果）也要回执，设备脚本才能结束等待。"""
    session = FakeSession("")
    h = make_mixin(session)
    ev = asyncio.Event()
    h.lua_listen_mode = {"req_id": 10, "event": ev}

    await h.on_vad_end()

    resp = h.channel.sent[-1]
    assert resp["ok"] is True
    assert resp["text"] == ""
    assert session.ended is True


@pytest.mark.asyncio
async def test_vad_end_without_listen_mode_no_lua_reply():
    """非听写会话不受影响：不发 lua_ai_response。"""
    session = FakeSession("现在几点")
    session._billing_asr_minutes = lambda: 0.1
    h = make_mixin(session)
    # rate_limit=1 且 call_times 已满（当前时间戳，避开 60s 窗口过滤）→
    # 走限流分支提前 return，避免拉起完整 pipeline（本测试只关心不发 lua_ai_response）
    h.settings.rate_limit = type("R", (), {"max_rpm": 1})()
    now = time.time()
    h.call_times = [now, now]

    await h.on_vad_end()

    assert not any(m.get("command_id") == "lua_ai_response" for m in h.channel.sent)
    assert session.ended is True
