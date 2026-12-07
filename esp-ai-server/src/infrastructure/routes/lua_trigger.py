"""Lua 触发规则路由 — 事件/定时器自动执行设备 Lua 脚本的管理 API

- list  : 查看设备（或全部）规则
- save  : 新建/更新规则
- remove: 删除规则
- test  : 手动触发一次（忽略防抖，回显执行结果）
- run   : 临时脚本立即执行（不落库）
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from src.infrastructure.logging import get_logger
from src.infrastructure.security_jwt import get_current_user
from src.infrastructure.db.models.user import UserModel
from src.infrastructure.routes._deps import check_device_owner as _check_device_access
from src.infrastructure.routes._deps import resolve_device_key as _resolve_device_key
from src.use_cases.lua_trigger import (
    VALID_EVENTS,
    get_lua_trigger_engine,
)
from src.use_cases.sdk.device import lua_execute

logger = get_logger(__name__)

router = APIRouter(prefix="/api/v1/lua_trigger", tags=["lua_trigger"])


class TriggerSaveRequest(BaseModel):
    """新建/更新规则。带 id = 更新，不带 = 新建。"""
    id: str = ""
    device_id: str = Field(default="", description="目标设备（MAC 或 device_key）；wechat_message 事件可留空，按消息绑定解析")
    event: str = Field(..., description="触发事件: wechat_message/device_online/session_start/timer_interval/timer_daily")
    match_text: str = Field(default="", description="wechat_message 文本包含过滤（空=不过滤）")
    code: str = Field(..., min_length=1, description="Lua 脚本（可用 __event 变量读事件载荷）")
    interval_seconds: int = Field(default=0, ge=0, le=86400 * 7)
    daily_time: str = Field(default="", description='每日触发时刻 "HH:MM"')
    enabled: bool = True
    timeout: float = Field(default=8.0, ge=1.0, le=60.0)
    cooldown_seconds: int = Field(default=0, ge=0, le=86400)
    note: str = ""


def _validate(req: TriggerSaveRequest) -> None:
    if req.event not in VALID_EVENTS:
        raise HTTPException(400, f"不支持的事件: {req.event}（可选: {', '.join(sorted(VALID_EVENTS))}）")
    if req.event == "timer_interval" and req.interval_seconds < 15:
        raise HTTPException(400, "timer_interval 间隔至少 15 秒")
    if req.event == "timer_daily" and not req.daily_time:
        raise HTTPException(400, "timer_daily 需要提供 daily_time (HH:MM)")
    if req.event == "wechat_message" and not req.device_id and not req.match_text:
        # 不强制，但空匹配 = 任何消息都触发，提示即可（不拦截）
        pass


@router.get("/list")
async def list_triggers(
    device_id: str = Query(default="", description="设备 MAC 或 device_key；空 = 全部规则"),
    user: UserModel = Depends(get_current_user),
):
    engine = get_lua_trigger_engine()
    if device_id:
        device_key = _resolve_device_key(device_id)
        if not device_key:
            return {"code": 1, "message": "设备未找到", "data": []}
        if not await _check_device_access(device_key, user):
            raise HTTPException(403, "Device not bound to you")
        rules = engine.list_rules(device_key)
        # MAC 存储的规则也要带上
        rules = rules + [r for r in engine.list_rules(device_id) if r not in rules]
    else:
        rules = engine.list_rules()
    return {"code": 0, "message": "ok", "data": rules}


@router.post("/save")
async def save_trigger(req: TriggerSaveRequest, user: UserModel = Depends(get_current_user)):
    _validate(req)
    # 设备归属校验（device_id 可空 = wechat_message 动态解析）
    if req.device_id:
        device_key = _resolve_device_key(req.device_id)
        if not device_key:
            raise HTTPException(404, "设备未找到")
        if not await _check_device_access(device_key, user):
            raise HTTPException(403, "Device not bound to you")
    engine = get_lua_trigger_engine()
    fields = {
        "device_id": req.device_id.strip(),
        "event": req.event,
        "match_text": req.match_text or "",
        "code": req.code,
        "interval_seconds": req.interval_seconds,
        "daily_time": req.daily_time.strip(),
        "enabled": req.enabled,
        "timeout": req.timeout,
        "cooldown_seconds": req.cooldown_seconds,
        "note": req.note or "",
    }
    try:
        if req.id:
            rule = await engine.update_rule(req.id, **fields)
            if rule is None:
                raise HTTPException(404, "规则不存在")
            message = "已更新"
        else:
            rule = await engine.add_rule(**fields)
            message = "已创建"
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[LuaTrigger] 规则保存失败: {e}")
        raise HTTPException(500, f"保存失败: {e}")
    return {"code": 0, "message": message, "data": rule}


@router.post("/remove")
async def remove_trigger(id: str = Query(..., description="规则 id"),
                         user: UserModel = Depends(get_current_user)):
    rule = await get_lua_trigger_engine().get_rule(id)
    if rule is None:
        return {"code": 1, "message": "规则不存在"}
    if rule.get("device_id"):
        if not await _check_device_access(rule["device_id"], user):
            raise HTTPException(403, "Device not bound to you")
    ok = await get_lua_trigger_engine().remove_rule(id)
    return {"code": 0 if ok else 1, "message": "已删除" if ok else "删除失败"}


@router.post("/test")
async def test_trigger(id: str = Query(..., description="规则 id"),
                       user: UserModel = Depends(get_current_user)):
    """手动触发一次：忽略防抖与 enabled，回显执行结果。"""
    engine = get_lua_trigger_engine()
    rule = await engine.get_rule(id)
    if rule is None:
        return {"code": 1, "message": "规则不存在"}
    if rule.get("device_id"):
        if not await _check_device_access(rule["device_id"], user):
            raise HTTPException(403, "Device not bound to you")
    payload = {"chat_id": "", "text": rule.get("match_text") or "", "manual": True}
    result, status, detail = await engine._fire(rule, payload, event="manual_test", persist=False)
    return {
        "code": 0 if status == "ok" else 1,
        "message": status,
        "data": {"status": status, "detail": detail, "result": result},
    }


class TriggerRunRequest(BaseModel):
    """临时脚本立即执行（不落库、不订阅事件）。"""
    device_id: str
    code: str = Field(..., min_length=1)
    timeout: float = Field(default=8.0, ge=1.0, le=60.0)


@router.post("/run")
async def run_script(req: TriggerRunRequest, user: UserModel = Depends(get_current_user)):
    device_key = _resolve_device_key(req.device_id)
    if not device_key:
        raise HTTPException(404, "设备未找到")
    if not await _check_device_access(device_key, user):
        raise HTTPException(403, "Device not bound to you")
    from src.infrastructure.web import get_device_registry
    registry = get_device_registry()
    device = registry.resolve(device_key) if registry else None
    session = device.get("session") if device else None
    tool_mgr = getattr(session, "tool_mgr", None) if session else None
    if tool_mgr is None:
        return {"code": 1, "message": "offline", "data": {"detail": "设备未连接"}}
    result, status, detail = await lua_execute(tool_mgr, req.code, timeout=req.timeout)
    return {
        "code": 0 if status == "ok" else 1,
        "message": status,
        "data": {"status": status, "detail": detail, "result": result},
    }


@router.post("/stop")
async def stop_script(device_id: str = Query(..., description="目标设备"),
                      user: UserModel = Depends(get_current_user)):
    """停止设备上的 Lua：中断正在执行的脚本，并清理脚本留下的后台资源（如 HTTP 服务器）。

    即发即弃（fire-and-forget），不等待设备回执。
    """
    device_key = _resolve_device_key(device_id)
    if not device_key:
        raise HTTPException(404, "设备未找到")
    if not await _check_device_access(device_key, user):
        raise HTTPException(403, "Device not bound to you")
    from src.infrastructure.web import get_device_registry
    from src.use_cases.sdk.device import send_device_command
    registry = get_device_registry()
    device = registry.resolve(device_key) if registry else None
    session = device.get("session") if device else None
    tool_mgr = getattr(session, "tool_mgr", None) if session else None
    if tool_mgr is None:
        return {"code": 1, "message": "offline", "data": {"detail": "设备未连接"}}
    err = await send_device_command(tool_mgr, "stop_lua")
    if err:
        return {"code": 1, "message": "error", "data": {"detail": err}}
    return {"code": 0, "message": "已发送停止指令", "data": {"status": "ok"}}
