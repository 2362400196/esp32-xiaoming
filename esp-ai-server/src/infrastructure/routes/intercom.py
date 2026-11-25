"""对讲好友管理 API。

好友关系按设备维度维护（设备 MAC），供网页后台添加/删除对方设备。
设备端通过 WebSocket 的 ``intercom_join`` 取回同一份好友列表。

- GET    /api/v1/intercom/friends?device_id=<MAC>      - 好友列表（含在线状态）
- POST   /api/v1/intercom/friends                       - 添加好友
- PUT    /api/v1/intercom/friends/{friend_device_id}   - 修改好友备注名
- DELETE /api/v1/intercom/friends/{friend_device_id}   - 删除好友
- GET    /api/v1/intercom/state?device_id=<MAC>         - 当前通话状态
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import or_, select

from src.infrastructure.db.models.device import DeviceModel
from src.infrastructure.db.models.user import UserModel
from src.infrastructure.db.session import get_session_ctx
from src.infrastructure.logging import get_logger
from src.infrastructure.routes._deps import check_device_owner
from src.infrastructure.security_jwt import get_current_user
from src.infrastructure.web import get_device_registry
from src.use_cases.intercom import get_intercom_manager, normalize_mac

logger = get_logger(__name__)

router = APIRouter(prefix="/api/v1/intercom", tags=["intercom"])


class AddFriendRequest(BaseModel):
    device_id: str = Field(max_length=32)
    friend_device_id: str = Field(max_length=32)
    name: Optional[str] = Field(default="", max_length=32)


class RenameFriendRequest(BaseModel):
    device_id: str = Field(max_length=32)
    name: str = Field(default="", max_length=32)


def _mac_or_400(value: str, field: str) -> str:
    mac = normalize_mac(value)
    if not mac:
        raise HTTPException(status_code=400, detail=f"{field} 必须是合法的 MAC 地址")
    return mac


@router.get("/friends")
async def list_friends(
    device_id: str = Query(..., max_length=32),
    user: UserModel = Depends(get_current_user),
):
    """获取指定设备的好友列表。"""
    mac = _mac_or_400(device_id, "device_id")
    if not await check_device_owner(mac, user):
        raise HTTPException(status_code=403, detail="无权访问该设备")
    friends = await get_intercom_manager().list_friends(mac)
    return {"code": 0, "message": "ok", "data": {"device_id": mac, "friends": friends}}


@router.post("/friends")
async def add_friend(body: AddFriendRequest, user: UserModel = Depends(get_current_user)):
    """为设备添加一个对讲好友（双向生效，对方列表会自动加入本机）。"""
    mac = _mac_or_400(body.device_id, "device_id")
    friend_mac = _mac_or_400(body.friend_device_id, "friend_device_id")
    if not await check_device_owner(mac, user):
        raise HTTPException(status_code=403, detail="无权访问该设备")

    async with get_session_ctx() as session:
        rows = (await session.execute(
            select(DeviceModel).where(or_(
                DeviceModel.device_id.in_([mac, friend_mac]),
                DeviceModel.mac_address.in_([mac, friend_mac]),
            ))
        )).scalars().all()
    devices = {}
    for d in rows:
        for key in (d.device_id, d.mac_address):
            if key:
                devices[key.upper()] = d
    if friend_mac not in devices:
        raise HTTPException(status_code=400, detail="对方设备不存在，请检查设备 ID")
    self_name = (devices.get(mac).name if devices.get(mac) else "") or ""

    manager = get_intercom_manager()
    try:
        entry = await manager.add_friend(mac, friend_mac, body.name or "")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    # 好友关系双向：对方列表也加入本机，避免两端都要手动配置
    try:
        await manager.add_friend(friend_mac, mac, self_name)
    except ValueError:
        pass  # 已存在则忽略
    return {"code": 0, "message": "ok", "data": {"friend": entry}}


@router.put("/friends/{friend_device_id}")
async def rename_friend(
    friend_device_id: str,
    body: RenameFriendRequest,
    user: UserModel = Depends(get_current_user),
):
    """修改设备某个好友的备注名（只改本机视角，不影响对方的备注）。"""
    mac = _mac_or_400(body.device_id, "device_id")
    friend_mac = _mac_or_400(friend_device_id, "friend_device_id")
    if not await check_device_owner(mac, user):
        raise HTTPException(status_code=403, detail="无权访问该设备")
    manager = get_intercom_manager()
    try:
        entry = await manager.rename_friend(mac, friend_mac, body.name or "")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"code": 0, "message": "ok", "data": {"friend": entry}}


@router.delete("/friends/{friend_device_id}")
async def remove_friend(
    friend_device_id: str,
    device_id: str = Query(..., max_length=32),
    user: UserModel = Depends(get_current_user),
):
    """删除设备的一个对讲好友。"""
    mac = _mac_or_400(device_id, "device_id")
    friend_mac = _mac_or_400(friend_device_id, "friend_device_id")
    if not await check_device_owner(mac, user):
        raise HTTPException(status_code=403, detail="无权访问该设备")
    removed = await get_intercom_manager().remove_friend(mac, friend_mac)
    # 双向删除，避免对方列表残留
    await get_intercom_manager().remove_friend(friend_mac, mac)
    if not removed:
        raise HTTPException(status_code=404, detail="好友不存在")
    return {"code": 0, "message": "ok", "data": {"removed": friend_mac}}


@router.get("/candidates")
async def list_candidates(
    device_id: str = Query(..., max_length=32),
    user: UserModel = Depends(get_current_user),
):
    """可作为好友的设备列表（排除自己）。

    普通用户返回自己绑定的设备；管理员返回全部设备（便于给不同账号的设备互加好友）。
    """
    mac = _mac_or_400(device_id, "device_id")
    if not await check_device_owner(mac, user):
        raise HTTPException(status_code=403, detail="无权访问该设备")

    async with get_session_ctx() as session:
        stmt = select(DeviceModel)
        if getattr(user, "role", "user") != "admin":
            stmt = stmt.where(DeviceModel.user_id == user.id)
        rows = (await session.execute(stmt)).scalars().all()

    registry = get_device_registry()
    result = []
    for d in rows:
        peer = (d.mac_address or d.device_id or "").upper()
        if not peer or peer == mac:
            continue
        info = registry.resolve(peer) if registry else None
        if not info and registry and d.device_id:
            info = registry.resolve(d.device_id)
        channel = info.get("channel") if info else None
        result.append({
            "device_id": peer,
            "name": d.name or "",
            "online": bool(channel and getattr(channel, "connected", False)),
        })
    return {"code": 0, "message": "ok", "data": {"devices": result}}


@router.get("/state")
async def get_call_state(
    device_id: str = Query(..., max_length=32),
    user: UserModel = Depends(get_current_user),
):
    """查询设备当前对讲状态（idle / ringing / talking）。"""
    mac = _mac_or_400(device_id, "device_id")
    if not await check_device_owner(mac, user):
        raise HTTPException(status_code=403, detail="无权访问该设备")
    state = get_intercom_manager().get_state(mac)
    return {"code": 0, "message": "ok", "data": state}
