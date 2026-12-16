"""Lua 触发引擎 — 服务端事件/定时器自动执行设备 Lua 脚本

通路：事件 publish（sdk.events）/ 定时器循环
      → 命中启用中的规则（事件匹配 + 过滤 + 防抖）
      → 解析目标设备的 session.tool_mgr
      → sdk.device.lua_execute 下发脚本（正常 Lua 队列/超时/print 回传链路）

规则存储在 DB（lua_triggers 表），内存持有缓存；增删改经 CRUD 方法同步双写。
触发时脚本前部注入 ``__event`` 变量（表），脚本可读取事件载荷：
    local t = __event.text            -- wechat_message 的消息文本
    ai.tts("收到消息: " .. t)

支持的事件：
    wechat_message   微信消息（payload: chat_id, text；device_id 留空时按绑定关系解析）
    device_online    设备上线（payload: device_id）
    session_start    语音会话开始（payload: device_key）
    timer_interval   定时间隔（interval_seconds 秒）
    timer_daily      每日定时（daily_time "HH:MM"，10 分钟错过窗口内补触发一次）
"""

from __future__ import annotations

import asyncio
import json as _json
import uuid
from datetime import datetime, timedelta
from typing import Any

from src.infrastructure.logging import get_logger
from src.infrastructure.task_manager import background_task
from src.use_cases.sdk.device import lua_execute

logger = get_logger(__name__)

# 可订阅的事件常量（timer_* 由本引擎内部循环产生）
EVENT_WECHAT_MESSAGE = "wechat_message"
EVENT_DEVICE_ONLINE = "device_online"
EVENT_SESSION_START = "session_start"
EVENT_TIMER_INTERVAL = "timer_interval"
EVENT_TIMER_DAILY = "timer_daily"

VALID_EVENTS = {
    EVENT_WECHAT_MESSAGE,
    EVENT_DEVICE_ONLINE,
    EVENT_SESSION_START,
    EVENT_TIMER_INTERVAL,
    EVENT_TIMER_DAILY,
}

# 定时循环的检查周期（秒）
_TIMER_TICK_S = 15
# timer_daily 的错过容忍窗口（分钟）：停机/重启跨过 HH:MM 仍能补一次
_DAILY_WINDOW_MIN = 10
# 设备 Lua 应答文本最大长度（与 lua_ai_bridge 一致，日志截断用）
_LOG_RESULT_MAX = 200


# ══════════════════════════════════════════════════════════════
# 纯函数（可单测）
# ══════════════════════════════════════════════════════════════


def inject_vars(code: str, event_vars: dict[str, Any] | None) -> str:
    """在脚本前部注入 ``__event`` 变量（json.decode 解析的 Lua 表）。

    无变量或空变量时原样返回。JSON 字符串字面量中对反斜杠/单引号转义，
    控制字符由 json.dumps 转义保证 Lua 字符串字面量安全。
    """
    if not event_vars:
        return code
    payload = _json.dumps(event_vars, ensure_ascii=False, default=str)
    # Lua 单引号字符串字面量安全化
    payload = payload.replace("\\", "\\\\").replace("'", "\\'")
    header = f'local __event = require("json").decode(\'{payload}\')\n'
    return header + code


def match_rule(rule: dict, event: str, payload: dict) -> bool:
    """规则是否命中事件（事件名一致 + match_text 过滤）。

    wechat_message：match_text 是消息文本的包含式过滤（忽略大小写）。
    其余事件：match_text 为空才命中（当前仅 wechat_message 支持过滤）。
    """
    if rule.get("event") != event:
        return False
    match_text = (rule.get("match_text") or "").strip()
    if not match_text:
        return True
    if event == EVENT_WECHAT_MESSAGE:
        text = str(payload.get("text") or "")
        return match_text.lower() in text.lower()
    return False


def rule_due_interval(rule: dict, now_ts: float) -> bool:
    """interval 规则是否到期（间隔 >= 一个 tick 才有意义）。"""
    interval = int(rule.get("interval_seconds") or 0)
    if interval < _TIMER_TICK_S:
        return False
    return (now_ts - float(rule.get("last_fired_at") or 0.0)) >= interval


def rule_due_daily(rule: dict, now: datetime) -> bool:
    """daily 规则是否到期：当前时刻落在 [HH:MM, HH:MM+窗口) 且今天未触发过。"""
    daily = (rule.get("daily_time") or "").strip()
    try:
        hh, mm = daily.split(":")
        hour, minute = int(hh), int(mm)
    except (ValueError, AttributeError):
        return False
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return False
    today = now.strftime("%Y-%m-%d")
    if rule.get("last_fired_day") == today:
        return False
    trigger = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    window_end = trigger + timedelta(minutes=_DAILY_WINDOW_MIN)
    return trigger <= now < window_end


def cooldown_active(rule: dict, now_ts: float) -> bool:
    """事件防抖：距上次触发不足 cooldown_seconds 秒时抑制。"""
    cooldown = int(rule.get("cooldown_seconds") or 0)
    if cooldown <= 0:
        return False
    return (now_ts - float(rule.get("last_fired_at") or 0.0)) < cooldown


# ══════════════════════════════════════════════════════════════
# 引擎
# ══════════════════════════════════════════════════════════════


class LuaTriggerEngine:
    """单例引擎：lifespan 启动 / 关闭，事件订阅 + 定时循环 + 规则 CRUD"""

    def __init__(self):
        self._rules: dict[str, dict] = {}       # id → rule dict（内存缓存）
        self._sub_ids: list[str] = []
        self._timer_task = None
        self._running = False

    # ── 生命周期 ────────────────────────────────────────────

    async def start(self) -> None:
        if self._running:
            return
        await self.reload()
        from src.use_cases.sdk.events import subscribe
        self._sub_ids = [
            subscribe(EVENT_WECHAT_MESSAGE, self._on_wechat_message, plugin_name="lua_trigger"),
            subscribe(EVENT_DEVICE_ONLINE, self._on_device_event, plugin_name="lua_trigger"),
            subscribe(EVENT_SESSION_START, self._on_device_event, plugin_name="lua_trigger"),
        ]
        self._timer_task = background_task(self._timer_loop(), name="lua_trigger_timer")
        self._running = True
        logger.info(f"[LuaTrigger] 引擎已启动: 规则 {len(self._rules)} 条")

    async def stop(self) -> None:
        if not self._running:
            return
        from src.use_cases.sdk.events import unsubscribe
        for sid in self._sub_ids:
            unsubscribe(sid)
        self._sub_ids = []
        if self._timer_task is not None:
            self._timer_task.cancel()
            self._timer_task = None
        self._running = False
        logger.info("[LuaTrigger] 引擎已停止")

    # ── 规则 CRUD（DB + 内存缓存双写） ──────────────────────

    def _to_dict(self, m) -> dict:
        return {
            "id": m.id,
            "device_id": m.device_id or "",
            "event": m.event,
            "match_text": m.match_text or "",
            "code": m.code or "",
            "interval_seconds": int(m.interval_seconds or 0),
            "daily_time": m.daily_time or "",
            "enabled": bool(m.enabled),
            "timeout": float(m.timeout or 8.0),
            "cooldown_seconds": int(m.cooldown_seconds or 0),
            "last_fired_at": float(m.last_fired_at or 0.0),
            "last_fired_day": m.last_fired_day or "",
            "note": m.note or "",
        }

    async def reload(self) -> None:
        """从 DB 重新加载全部规则到内存缓存。"""
        from sqlalchemy import select
        from src.infrastructure.db.models.lua_trigger import LuaTriggerModel
        from src.infrastructure.db.session import get_session_ctx
        try:
            async with get_session_ctx() as session:
                rows = (await session.execute(select(LuaTriggerModel))).scalars().all()
            self._rules = {m.id: self._to_dict(m) for m in rows}
        except Exception as e:
            # DB 未初始化（单测等场景）不致命：保留内存规则
            logger.warning(f"[LuaTrigger] 规则加载失败（保留内存缓存）: {e}")

    async def add_rule(self, **fields) -> dict:
        from src.infrastructure.db.models.lua_trigger import LuaTriggerModel
        from src.infrastructure.db.session import get_session_ctx
        rule_id = uuid.uuid4().hex
        m = LuaTriggerModel(id=rule_id, **fields)
        async with get_session_ctx() as session:
            session.add(m)
        rule = self._to_dict(m)
        self._rules[rule_id] = rule
        return rule

    async def update_rule(self, rule_id: str, **fields) -> dict | None:
        from sqlalchemy import select
        from src.infrastructure.db.models.lua_trigger import LuaTriggerModel
        from src.infrastructure.db.session import get_session_ctx
        async with get_session_ctx() as session:
            m = (await session.execute(
                select(LuaTriggerModel).where(LuaTriggerModel.id == rule_id)
            )).scalar_one_or_none()
            if m is None:
                return None
            for k, v in fields.items():
                if v is not None and hasattr(m, k):
                    setattr(m, k, v)
        rule = self._to_dict(m)
        self._rules[rule_id] = rule
        return rule

    async def remove_rule(self, rule_id: str) -> bool:
        from sqlalchemy import delete
        from src.infrastructure.db.models.lua_trigger import LuaTriggerModel
        from src.infrastructure.db.session import get_session_ctx
        async with get_session_ctx() as session:
            result = await session.execute(
                delete(LuaTriggerModel).where(LuaTriggerModel.id == rule_id)
            )
        existed = self._rules.pop(rule_id, None) is not None
        if result.rowcount and not existed:
            existed = True
        return existed or bool(result.rowcount)

    def list_rules(self, device_id: str = "") -> list[dict]:
        rules = list(self._rules.values())
        if device_id:
            rules = [r for r in rules if r["device_id"] == device_id]
        return rules

    async def get_rule(self, rule_id: str) -> dict | None:
        if rule_id in self._rules:
            return self._rules[rule_id]
        await self.reload()
        return self._rules.get(rule_id)

    async def _mark_fired(self, rule_id: str, now_ts: float, now_day: str) -> None:
        """记录触发时间（DB + 缓存；失败不影响触发主流程）。"""
        rule = self._rules.get(rule_id)
        if rule is not None:
            rule["last_fired_at"] = now_ts
            rule["last_fired_day"] = now_day
        try:
            await self.update_rule(rule_id, last_fired_at=now_ts, last_fired_day=now_day)
        except Exception as e:
            logger.debug(f"[LuaTrigger] 记录触发时间失败（规则 {rule_id[:8]}）: {e}")

    # ── 事件入口（subscribe 的协程回调，自动后台任务化） ────

    async def _on_wechat_message(self, chat_id: str = "", text: str = "", **_) -> None:
        await self._dispatch(EVENT_WECHAT_MESSAGE, {"chat_id": chat_id, "text": text})

    async def _on_device_event(self, device_id: str = "", device_key: str = "", **_) -> None:
        # device_online: device_id；session_start: device_key → 统一叫 device
        if device_key:
            await self._dispatch(EVENT_SESSION_START, {"device": device_key})
        else:
            await self._dispatch(EVENT_DEVICE_ONLINE, {"device": device_id})

    async def _dispatch(self, event: str, payload: dict) -> None:
        try:
            now_ts = datetime.now().timestamp()
            for rule in list(self._rules.values()):
                if not rule.get("enabled"):
                    continue
                if not match_rule(rule, event, payload):
                    continue
                if cooldown_active(rule, now_ts):
                    logger.debug(f"[LuaTrigger] 规则 {rule['id'][:8]} 防抖抑制")
                    continue
                background_task(
                    self._fire(rule, payload, event=event),
                    name=f"lua_trigger:{rule['id'][:8]}",
                )
        except Exception as e:
            logger.warning(f"[LuaTrigger] 事件分发异常: event={event}: {e}")

    # ── 定时循环 ────────────────────────────────────────────

    async def _timer_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(_TIMER_TICK_S)
                now_dt = datetime.now()
                now_ts = now_dt.timestamp()
                for rule in list(self._rules.values()):
                    if not rule.get("enabled"):
                        continue
                    event = rule.get("event")
                    if event == EVENT_TIMER_INTERVAL and rule_due_interval(rule, now_ts):
                        background_task(
                            self._fire(rule, {"triggered_at": now_dt.isoformat(timespec="seconds")},
                                       event=event),
                            name=f"lua_trigger:{rule['id'][:8]}",
                        )
                    elif event == EVENT_TIMER_DAILY and rule_due_daily(rule, now_dt):
                        background_task(
                            self._fire(rule, {"triggered_at": now_dt.isoformat(timespec="seconds")},
                                       event=event),
                            name=f"lua_trigger:{rule['id'][:8]}",
                        )
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"[LuaTrigger] 定时循环异常（继续运行）: {e}")

    # ── 触发执行 ────────────────────────────────────────────

    def _resolve_target(self, rule: dict, payload: dict) -> tuple[str | None, str]:
        """解析目标 device_key。返回 (device_id or None, 不可触发原因)。"""
        device_id = (rule.get("device_id") or "").strip()
        if device_id:
            return device_id, ""
        # wechat_message 且未指定设备：从消息绑定关系解析
        if rule.get("event") == EVENT_WECHAT_MESSAGE:
            chat_id = payload.get("chat_id") or ""
            try:
                from src.use_cases.wechat_binding import get_wechat_binding_manager
                binding = get_wechat_binding_manager().get_by_wechat(chat_id)
                if binding and binding.device_key:
                    return binding.device_key, ""
            except Exception as e:
                logger.debug(f"[LuaTrigger] 绑定解析异常: {e}")
            return None, "无法解析消息所属设备（未绑定）"
        return None, "未指定目标设备"

    async def _fire(self, rule: dict, payload: dict, *, event: str = "",
                    persist: bool = True) -> tuple[Any, str, str]:
        """执行一次触发。返回 (result, status, detail) 便于测试与手动触发回显。"""
        now = datetime.now()
        now_ts = now.timestamp()
        now_day = now.strftime("%Y-%m-%d")

        device_id, reason = self._resolve_target(rule, payload)
        if not device_id:
            logger.info(f"[LuaTrigger] 规则 {rule['id'][:8]} 跳过: {reason}")
            return None, "skip", reason

        registry = None
        try:
            from src.infrastructure.web import get_device_registry
            registry = get_device_registry()
        except Exception:
            pass
        device = registry.resolve(device_id) if registry else None
        session = device.get("session") if device else None
        tool_mgr = getattr(session, "tool_mgr", None) if session else None
        if tool_mgr is None:
            logger.info(f"[LuaTrigger] 设备 {device_id} 离线，规则 {rule['id'][:8]} 跳过")
            return None, "offline", "设备未连接"

        code = inject_vars(rule.get("code") or "", payload)
        timeout = float(rule.get("timeout") or 8.0)
        try:
            result, status, detail = await lua_execute(tool_mgr, code, timeout=timeout)
        except Exception as e:
            result, status, detail = None, "error", f"执行异常: {e}"

        snippet = str(result)[:_LOG_RESULT_MAX] if result is not None else ""
        log_line = f"[LuaTrigger] 规则 {rule['id'][:8]} ({event}) → 设备 {device_id}: status={status}"
        if detail:
            log_line += f" detail={detail[:_LOG_RESULT_MAX]}"
        if snippet:
            log_line += f" result={snippet}"
        (logger.info if status == "ok" else logger.warning)(log_line)

        if persist:
            await self._mark_fired(rule["id"], now_ts, now_day)
        return result, status, detail


# 进程级单例
_engine: LuaTriggerEngine | None = None


def get_lua_trigger_engine() -> LuaTriggerEngine:
    global _engine
    if _engine is None:
        _engine = LuaTriggerEngine()
    return _engine
