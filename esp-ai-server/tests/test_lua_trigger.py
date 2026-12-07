"""Lua 触发引擎测试。

覆盖：
1. inject_vars 变量注入与转义安全
2. match_rule 事件匹配与 wechat_message 文本过滤
3. rule_due_interval / rule_due_daily / cooldown_active 到期与防抖逻辑
4. _dispatch → _fire 全链路（假 registry / tool_mgr，桩 lua_execute）
5. wechat_message 未指定设备时按绑定关系解析
"""

import asyncio
from datetime import datetime
from unittest.mock import patch

import pytest

from src.use_cases.lua_trigger import (
    EVENT_DEVICE_ONLINE,
    EVENT_SESSION_START,
    EVENT_TIMER_DAILY,
    EVENT_TIMER_INTERVAL,
    EVENT_WECHAT_MESSAGE,
    LuaTriggerEngine,
    cooldown_active,
    inject_vars,
    match_rule,
    rule_due_daily,
    rule_due_interval,
)


# ══════════════════════════════════════════════════════════════
# 纯函数
# ══════════════════════════════════════════════════════════════


def test_inject_vars_none_passthrough():
    code = "print(1)"
    assert inject_vars(code, None) == code
    assert inject_vars(code, {}) == code


def test_inject_vars_json_literal_safety():
    """载荷含单引号/反斜杠时注入的 Lua 字符串字面量必须安全。"""
    code = 'ai.tts("ok")'
    out = inject_vars(code, {"text": "it's a \\ test"})
    assert out.startswith("local __event = require(\"json\").decode('")
    # 反斜杠和单引号都被转义（不提前终止字面量）
    payload = out.split("('", 1)[1].rsplit("')", 1)[0]
    assert "\\'" in payload
    assert "\\\\" in payload
    assert out.endswith(code)


def test_match_rule_event_filter():
    rule = {"event": EVENT_WECHAT_MESSAGE, "match_text": ""}
    assert match_rule(rule, EVENT_WECHAT_MESSAGE, {"text": "你好"})
    assert not match_rule(rule, EVENT_DEVICE_ONLINE, {})

    rule_kw = {"event": EVENT_WECHAT_MESSAGE, "match_text": "天气"}
    assert match_rule(rule_kw, EVENT_WECHAT_MESSAGE, {"text": "今天天气怎么样"})
    assert match_rule(rule_kw, EVENT_WECHAT_MESSAGE, {"text": "天气"})
    assert not match_rule(rule_kw, EVENT_WECHAT_MESSAGE, {"text": "你好"})
    # 过滤仅对 wechat_message 生效：其它事件带 match_text 不命中
    rule_other = {"event": EVENT_DEVICE_ONLINE, "match_text": "x"}
    assert not match_rule(rule_other, EVENT_DEVICE_ONLINE, {"device": "d1"})


def test_interval_due():
    rule = {"interval_seconds": 60, "last_fired_at": 1000.0}
    assert not rule_due_interval(rule, 1050.0)   # 未到间隔
    assert rule_due_interval(rule, 1060.0)       # 恰好到期
    assert not rule_due_interval({"interval_seconds": 10, "last_fired_at": 0}, 100)  # 小于 tick


def test_daily_due():
    rule = {"daily_time": "08:30", "last_fired_day": ""}
    now = datetime(2026, 12, 6, 8, 31, 0)
    assert rule_due_daily(rule, now)
    # 当日已触发过 → 不再触发
    assert not rule_due_daily({**rule, "last_fired_day": "2026-12-06"}, now)
    # 窗口外
    assert not rule_due_daily(rule, datetime(2026, 12, 6, 8, 45, 0))
    assert not rule_due_daily(rule, datetime(2026, 12, 6, 8, 0, 0))
    # 非法格式安全返回 False
    assert not rule_due_daily({"daily_time": "bad"}, now)
    assert not rule_due_daily({"daily_time": "25:00"}, now)


def test_cooldown():
    rule = {"cooldown_seconds": 30, "last_fired_at": 1000.0}
    assert cooldown_active(rule, 1015.0)
    assert not cooldown_active(rule, 1031.0)
    assert not cooldown_active({"cooldown_seconds": 0, "last_fired_at": 1000.0}, 1001.0)


# ══════════════════════════════════════════════════════════════
# 分发与触发（假对象）
# ══════════════════════════════════════════════════════════════


class FakeToolMgr:
    def __init__(self):
        self.channel = object()


class FakeSession:
    def __init__(self):
        self.tool_mgr = FakeToolMgr()


class FakeRegistry:
    def __init__(self, online=True):
        self._online = online

    def resolve(self, device_id):
        if not self._online:
            return None
        return {"session": FakeSession(), "device_id": device_id}


def _make_engine(rules: list[dict], online=True, monkeypatch=None) -> LuaTriggerEngine:
    engine = LuaTriggerEngine()
    for r in rules:
        engine._rules[r["id"]] = r
    # 单测环境不打 DB：_mark_fired 只更新内存（_fire 用 persist=False 时也不会碰 DB）
    async def fake_update(rule_id, **fields):
        engine._rules[rule_id].update({k: v for k, v in fields.items()})
        return engine._rules.get(rule_id)
    engine.update_rule = fake_update  # type: ignore[method-assign]
    # 假 registry（monkeypatch 自动还原，避免跨测试泄漏）
    fake_registry = FakeRegistry(online)
    if monkeypatch is not None:
        monkeypatch.setattr("src.infrastructure.web.get_device_registry",
                            lambda: fake_registry)
    return engine


@pytest.mark.asyncio
async def test_dispatch_wechat_message_fires(monkeypatch):
    fired = []

    async def fake_lua_execute(tool_mgr, code, timeout=8.0):
        fired.append({"code": code, "timeout": timeout})
        return "done", "ok", ""

    rule = {
        "id": "r1", "device_id": "dev1", "event": EVENT_WECHAT_MESSAGE,
        "match_text": "天气", "code": 'ai.tts("收到")',
        "enabled": True, "timeout": 8.0, "cooldown_seconds": 0,
        "last_fired_at": 0.0, "last_fired_day": "",
    }
    engine = _make_engine([rule], monkeypatch=monkeypatch)
    with patch("src.use_cases.lua_trigger.lua_execute", side_effect=fake_lua_execute):
        await engine._dispatch(EVENT_WECHAT_MESSAGE, {"chat_id": "c1", "text": "今天天气如何"})
        await asyncio.sleep(0)  # background_task 排程

    assert len(fired) == 1
    assert "__event" in fired[0]["code"]
    assert fired[0]["code"].endswith('ai.tts("收到")')
    assert rule["last_fired_at"] > 0  # persist 更新了内存规则


@pytest.mark.asyncio
async def test_dispatch_no_match_no_fire(monkeypatch):
    fired = []

    async def fake_lua_execute(tool_mgr, code, timeout=8.0):
        fired.append(code)
        return None, "ok", ""

    rule = {
        "id": "r2", "device_id": "dev1", "event": EVENT_WECHAT_MESSAGE,
        "match_text": "天气", "code": "print(1)", "enabled": True,
        "timeout": 8.0, "cooldown_seconds": 0,
        "last_fired_at": 0.0, "last_fired_day": "",
    }
    engine = _make_engine([rule], monkeypatch=monkeypatch)
    with patch("src.use_cases.lua_trigger.lua_execute", side_effect=fake_lua_execute):
        await engine._dispatch(EVENT_WECHAT_MESSAGE, {"chat_id": "c1", "text": "你好"})
        await engine._dispatch(EVENT_DEVICE_ONLINE, {"device_id": "dev1"})
        await asyncio.sleep(0)

    assert fired == []


@pytest.mark.asyncio
async def test_dispatch_device_offline_skips(monkeypatch):
    fired = []

    async def fake_lua_execute(tool_mgr, code, timeout=8.0):
        fired.append(code)
        return None, "ok", ""

    rule = {
        "id": "r3", "device_id": "dev9", "event": EVENT_DEVICE_ONLINE,
        "match_text": "", "code": "print(1)", "enabled": True,
        "timeout": 8.0, "cooldown_seconds": 0,
        "last_fired_at": 0.0, "last_fired_day": "",
    }
    engine = _make_engine([rule], online=False, monkeypatch=monkeypatch)
    with patch("src.use_cases.lua_trigger.lua_execute", side_effect=fake_lua_execute):
        result, status, detail = await engine._fire(rule, {"device": "dev9"},
                                                    event=EVENT_DEVICE_ONLINE, persist=False)
    assert status == "offline"
    assert fired == []


@pytest.mark.asyncio
async def test_wechat_device_resolved_from_binding(monkeypatch):
    """未指定 device_id 的 wechat_message 规则：从绑定管理器解析目标设备。"""
    fired = []

    class FakeBinding:
        device_key = "bound_dev2"

    class FakeBindMgr:
        def get_by_wechat(self, chat_id):
            return FakeBinding() if chat_id == "chat_x" else None

    async def fake_lua_execute(tool_mgr, code, timeout=8.0):
        fired.append(code)
        return None, "ok", ""

    rule = {
        "id": "r4", "device_id": "", "event": EVENT_WECHAT_MESSAGE,
        "match_text": "", "code": "print(1)", "enabled": True,
        "timeout": 8.0, "cooldown_seconds": 0,
        "last_fired_at": 0.0, "last_fired_day": "",
    }
    engine = _make_engine([rule], monkeypatch=monkeypatch)
    with patch("src.use_cases.lua_trigger.lua_execute", side_effect=fake_lua_execute), \
         patch("src.use_cases.wechat_binding.get_wechat_binding_manager",
               return_value=FakeBindMgr()):
        result, status, _ = await engine._fire(rule, {"chat_id": "chat_x", "text": "hi"},
                                               event=EVENT_WECHAT_MESSAGE, persist=False)
    assert status == "ok"
    assert len(fired) == 1


@pytest.mark.asyncio
async def test_disabled_rule_never_fires(monkeypatch):
    fired = []

    async def fake_lua_execute(tool_mgr, code, timeout=8.0):
        fired.append(code)
        return None, "ok", ""

    rule = {
        "id": "r5", "device_id": "dev1", "event": EVENT_SESSION_START,
        "match_text": "", "code": "print(1)", "enabled": False,
        "timeout": 8.0, "cooldown_seconds": 0,
        "last_fired_at": 0.0, "last_fired_day": "",
    }
    engine = _make_engine([rule], monkeypatch=monkeypatch)
    with patch("src.use_cases.lua_trigger.lua_execute", side_effect=fake_lua_execute):
        await engine._dispatch(EVENT_SESSION_START, {"device_key": "dev1"})
        await asyncio.sleep(0)
    assert fired == []
