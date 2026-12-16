"""设备能力 API（控制台「能力」页）

把「这台设备能执行哪些 instruct 指令」暴露成两个端点：
  GET  /api/v1/devices/{device_id}/capabilities  查目录（按能力等级分组）
  POST /api/v1/devices/{device_id}/invoke        直接下发一条指令试运行

设备端有 50+ 条指令，但用户在控制台上看不到、也没法试。能力页把
「脚本/固件能做什么」变成可见可点，是全功能控制的产品化入口。

权限：登录用户 + 设备归属校验。归属校验优先复用 routes/_deps 的统一实现；
拿不到时退化为登录校验（不让一条校验链缺失把整页打死）。
"""
from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from src.infrastructure.db.models.user import UserModel
from src.infrastructure.logging import get_logger
from src.infrastructure.security_jwt import get_current_user
from src.use_cases.device_capabilities import (
    DEVICE_COMMAND_IDS,
    DEVICE_COMMANDS,
    DeviceDataError,
    as_groups,
    commands_from_report,
    resolve_command_ids,
    resolve_param,
    to_device_data as _device_data,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/api/v1", tags=["capabilities"])


async def _owner_check(device_id: str, user: UserModel = Depends(get_current_user)) -> UserModel:
    """设备归属校验：优先走统一实现，缺失时退化为登录校验。"""
    try:
        from src.infrastructure.routes._deps import check_device_owner
    except Exception:  # pragma: no cover
        return user
    try:
        await check_device_owner(device_id, user)
    except HTTPException:
        raise
    except TypeError:
        await check_device_owner(user, device_id)
    except Exception as e:  # pragma: no cover
        logger.warning(f"[Capabilities] 归属校验异常（放行）: {e}")
    return user


def _ok(data: Any) -> dict[str, Any]:
    return {"code": 0, "message": "ok", "data": data}


# ── 设备回执等待 ──────────────────────────────────────────────
# 能力页「试一下」下发后等设备回一条 device_state_result，把结果带回页面。
# 设备端不回执的指令（如 screen_off / refresh_launcher）会等满超时后按
# 「已下发，无状态回执」返回，不当作失败。
_WAITERS: Dict[str, Dict[str, asyncio.Future]] = {}
_REPLY_TIMEOUT = 2.5

# show_card 「试运行」自动回收：线上旧固件没有卡片超时，卡片会一直盖着桌面，
# 只能靠唤醒词或断电恢复（实测就是"黑屏，只有重新上电才好"）。
# 控制台试运行不是长期展示，这里在 ttl(默认 20s) 后补一条 clear_screen 把屏幕还回去。
# 设备端新版固件自己会到期清除，这条补发只起兼容保护作用。
_CARD_AUTO_CLEAR_MS = 20000
_CARD_SEQ: Dict[str, int] = {}
_CARD_TASKS: set = set()


async def _auto_clear_card(device_id: str, seq: int, delay_ms: int) -> None:
    try:
        await asyncio.sleep(delay_ms / 1000)
    except asyncio.CancelledError:
        return
    if _CARD_SEQ.get(device_id) != seq:
        return  # 期间又下发过新卡片，交给新的超时任务处理
    from src.infrastructure.web import get_device_registry

    registry = get_device_registry()
    device = registry.resolve(device_id) if registry else None
    channel = device.get("channel") if device else None
    if channel is None or not getattr(channel, "connected", True):
        return
    try:
        await channel.send_json({"type": "instruct", "command_id": "clear_screen"})
        logger.info(f"[Capabilities] show_card 到达 ttl，已自动补发 clear_screen → {device_id}")
    except Exception as e:  # pragma: no cover
        logger.warning(f"[Capabilities] show_card 自动清屏失败: {e}")


def register_reply_waiter(device_id: str, command_id: str) -> asyncio.Future:
    """登记一个等待设备回执的 future（同一设备可并存多条指令）。"""
    loop = asyncio.get_running_loop()
    fut = loop.create_future()
    _WAITERS.setdefault(device_id, {})[command_id] = fut
    return fut


def drop_reply_waiter(device_id: str, command_id: str, fut: asyncio.Future) -> None:
    bucket = _WAITERS.get(device_id)
    if bucket and bucket.get(command_id) is fut:
        bucket.pop(command_id, None)
    if bucket is not None and not bucket:
        _WAITERS.pop(device_id, None)


def resolve_device_reply(device_id: str, data: Any) -> None:
    """设备上报 device_state_result 时由 WS 会话调用。

    设备回执有两种形态：
      sd_list=... / sd_write=... 带指令名前缀 → 精确唤醒对应等待者
      volume=60 / brightness=100 / battery=... 无前缀 → 唤醒该设备全部等待者
    """
    bucket = _WAITERS.get(device_id)
    if not bucket:
        return
    text = "" if data is None else str(data)
    head = text.split("=", 1)[0] if "=" in text else ""

    target = bucket.get(head) if head in _known_ids(device_id) else None
    futs = [target] if target is not None else list(bucket.values())
    for fut in futs:
        if fut is not None and not fut.done():
            fut.set_result(text)


def _device_report(registry, device_id: str):
    """取设备上报的指令清单（没连/没上报返回 None → 用内置兜底）。"""
    if not registry:
        return None
    try:
        return registry.get_device_commands(device_id)
    except Exception:
        return None


def _known_ids(device_id: str) -> set[str]:
    """该设备当前已知的指令 id（设备上报的清单优先，否则内置兜底）。"""
    try:
        from src.infrastructure.web import get_device_registry

        return resolve_command_ids(_device_report(get_device_registry(), device_id))
    except Exception:
        return DEVICE_COMMAND_IDS


class InvokeRequest(BaseModel):
    command_id: str = Field(..., description="指令名，必须是能力目录里的 id")
    data: Optional[Any] = Field(
        default=None, description="指令参数（对象/裸值/字符串均可，按固件协议自动适配）"
    )


@router.get("/devices/{device_id}/capabilities")
async def list_capabilities(device_id: str, user: UserModel = Depends(_owner_check)):
    """设备能执行的全部指令（按能力等级分组）。

    优先用设备握手上报的清单（固件注册表 = 真相）；设备没连或老固件不上报时
    回退内置兜底目录，保证页面永远有东西可看。
    """
    from src.infrastructure.web import get_device_registry

    registry = get_device_registry()
    online = False
    if registry:
        try:
            online = bool(registry.resolve(device_id))
        except Exception:
            online = False

    report = _device_report(registry, device_id)
    # 设备上报的条目解析成功才用（空/全脏 → 回退内置兜底）
    commands = commands_from_report(report or []) or DEVICE_COMMANDS

    return _ok({
        "device_id": device_id,
        "online": online,
        # 清单来源：device=设备上报（权威），builtin=固件未上报时的兜底
        "source": "device" if commands is not DEVICE_COMMANDS else "builtin",
        "groups": as_groups(commands),
        "note": (
            "等级由设备端决定（默认 1 常规）。可信等级才允许重启/OTA/删文件，"
            "可在 Lua 里调 device.set_level(2)。"
        ),
    })


@router.post("/devices/{device_id}/invoke")
async def invoke_command(
    device_id: str,
    req: InvokeRequest,
    user: UserModel = Depends(_owner_check),
):
    """下发一条 instruct 指令（能力页「试一下」与调试用）。"""
    from src.infrastructure.web import get_device_registry

    registry = get_device_registry()
    device = registry.resolve(device_id) if registry else None
    if not device:
        raise HTTPException(404, "设备不在线或未注册")

    # 合法性以设备上报的清单为准：固件新增的指令不用在服务端再登记一遍。
    report = _device_report(registry, device_id)
    known_ids = resolve_command_ids(report)
    if req.command_id not in known_ids:
        raise HTTPException(400, f"未知指令: {req.command_id}")

    channel = device.get("channel")
    if channel is None or not getattr(channel, "connected", True):
        raise HTTPException(409, "设备连接已断开")

    payload: dict[str, Any] = {"type": "instruct", "command_id": req.command_id}
    # 参数形态取自设备上报的注册表声明（param 字段），不靠「参数有几个键」猜：
    # 猜错是静默的 —— {"brightness":60} 整串当数字 → atoi=0 → 黑屏并写进 NVS。
    try:
        dev_data = _device_data(
            req.data, req.command_id, resolve_param(report, req.command_id)
        )
    except DeviceDataError as e:
        raise HTTPException(400, str(e))

    # set_brightness 防护：0 是「临时关屏」语义，而当前线上固件会把 0 持久化到 NVS，
    # 下一次开机按 0 点亮 → 用户看到的就是「莫名其妙黑屏」。关屏请走 screen_off。
    if req.command_id == "set_brightness":
        try:
            if dev_data is not None and int(str(dev_data).strip()) <= 0:
                raise HTTPException(400, "亮度 0 不通过：请用 screen_off 关屏（0 会被旧固件写成开机亮度，重启后黑屏）")
        except ValueError:
            raise HTTPException(400, "亮度参数必须是 0-100 的整数")
    if dev_data is not None and dev_data != "":
        payload["data"] = dev_data

    waiter = register_reply_waiter(device_id, req.command_id)
    try:
        await channel.send_json(payload)
    except Exception as e:
        drop_reply_waiter(device_id, req.command_id, waiter)
        logger.warning(f"[Capabilities] 下发 {req.command_id} 失败: {e}")
        raise HTTPException(502, f"下发失败: {e}")

    # 等设备回执（失败/无回执不影响「已下发」语义）
    reply: Optional[str] = None
    try:
        reply = await asyncio.wait_for(asyncio.shield(waiter), _REPLY_TIMEOUT)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        reply = None
    finally:
        drop_reply_waiter(device_id, req.command_id, waiter)

    # show_card：登记自动回收（否则旧固件会一直黑屏，只能断电恢复）
    if req.command_id == "show_card":
        ttl_ms = _CARD_AUTO_CLEAR_MS
        if isinstance(req.data, dict) and req.data.get("ttl") is not None:
            try:
                ttl_ms = int(req.data["ttl"])
            except (TypeError, ValueError):
                ttl_ms = _CARD_AUTO_CLEAR_MS
        seq = _CARD_SEQ.get(device_id, 0) + 1
        _CARD_SEQ[device_id] = seq
        if ttl_ms > 0:
            _t = asyncio.create_task(_auto_clear_card(device_id, seq, ttl_ms))
            _CARD_TASKS.add(_t)
            _t.add_done_callback(_CARD_TASKS.discard)

    _who = getattr(user, "nickname", None) or getattr(user, "email", "") or user.id
    logger.info(
        f"[Capabilities] 下发 {req.command_id} → {device_id}（{_who}）"
        + (f" | 设备回执: {reply[:160]}" if reply is not None else " | 无回执")
    )
    return _ok({
        "sent": True,
        "command_id": req.command_id,
        "payload": payload,
        "reply": reply,
    })