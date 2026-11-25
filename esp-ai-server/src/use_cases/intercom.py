"""设备间语音对讲（好友打电话）。

职责：
- 好友关系存储（data/intercom_friends.json，按设备 MAC 维度）
- 呼叫信令状态机（ringing → talking，30 秒无人接听自动取消）
- 通话期间把一端的 PCM 上行帧直接转发给对端（不经 ASR/TTS）

设备标识统一使用 MAC（与设备列表的 device_id 一致，形如
``28:84:85:5A:23:D4``），注册表 ``resolve(mac)`` 可通过 MAC 索引找到在线设备。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
import uuid
from typing import Any, Optional

from src.infrastructure.logging import get_logger
from src.infrastructure.task_manager import background_task

logger = get_logger(__name__)

# 对讲下行帧的 session_id：与 TTS 的 0001/0010 等区分，固件据此走 PCM 播放通道
INTERCOM_SID = b"3000"
INTERCOM_STATUS = b"00"

# 振铃超时（秒）：无人接听自动挂断
RING_TIMEOUT_SECONDS = 30

_MAC_RE = re.compile(r"^([0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}$")


def normalize_mac(value: str) -> str:
    """规范化设备标识为大写 MAC。非法标识返回空字符串。"""
    value = (value or "").strip()
    if not _MAC_RE.match(value):
        return ""
    return value.replace("-", ":").upper()


def _default_name(mac: str) -> str:
    """好友未命名时的展示名：取 MAC 后 4 位。"""
    tail = mac.replace(":", "")[-4:] if mac else "????"
    return f"设备 {tail}"


class IntercomManager:
    """进程级对讲管理器（好友 + 呼叫状态 + 音频中继）。"""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._friends: dict[str, list[dict[str, Any]]] = {}
        self._loaded = False
        self._calls: dict[str, dict[str, Any]] = {}
        self._device_call: dict[str, str] = {}
        self._timers: dict[str, asyncio.Task] = {}

    # ==================== 好友存储 ====================

    def _data_file(self) -> str:
        root = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
        return os.path.join(root, "data", "intercom_friends.json")

    def _load_friends_sync(self) -> dict[str, list[dict[str, Any]]]:
        path = self._data_file()
        if not os.path.isfile(path):
            return {}
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            raw = data.get("friends", data) if isinstance(data, dict) else {}
            out: dict[str, list[dict[str, Any]]] = {}
            if isinstance(raw, dict):
                for mac, items in raw.items():
                    key = normalize_mac(str(mac))
                    if not key or not isinstance(items, list):
                        continue
                    cleaned = []
                    for item in items:
                        if not isinstance(item, dict):
                            continue
                        friend_mac = normalize_mac(str(item.get("device_id", "")))
                        if not friend_mac or friend_mac == key:
                            continue
                        cleaned.append({
                            "device_id": friend_mac,
                            "name": str(item.get("name", ""))[:32],
                            "created_at": float(item.get("created_at", 0) or 0),
                        })
                    out[key] = cleaned
            return out
        except Exception as e:
            logger.warning(f"[Intercom] 读取好友文件失败: {e}")
            return {}

    def _save_friends_sync(self) -> None:
        path = self._data_file()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"friends": self._friends}, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)

    async def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        self._friends = await asyncio.to_thread(self._load_friends_sync)
        self._loaded = True
        logger.info(f"[Intercom] 好友数据已加载: {sum(len(v) for v in self._friends.values())} 条")

    # ==================== 好友读写 ====================

    async def list_friends(self, device_mac: str) -> list[dict[str, Any]]:
        """返回该设备的好友列表（含在线状态）。"""
        mac = normalize_mac(device_mac)
        if not mac:
            return []
        async with self._lock:
            await self._ensure_loaded()
            items = list(self._friends.get(mac, []))
        registry = self._registry()
        result = []
        for item in items:
            peer = item["device_id"]
            member = registry.resolve(peer) if registry else None
            channel = member.get("channel") if member else None
            result.append({
                "device_id": peer,
                "name": item.get("name") or _default_name(peer),
                "online": bool(channel and getattr(channel, "connected", False)),
            })
        return result

    async def add_friend(self, device_mac: str, friend_mac: str, name: str = "") -> dict[str, Any]:
        """新增好友。返回好友条目；非法或重复时抛 ValueError。"""
        mac = normalize_mac(device_mac)
        friend = normalize_mac(friend_mac)
        if not mac or not friend:
            raise ValueError("设备标识必须是合法 MAC 地址")
        if mac == friend:
            raise ValueError("不能把自己添加为好友")
        async with self._lock:
            await self._ensure_loaded()
            items = self._friends.setdefault(mac, [])
            for item in items:
                if item["device_id"] == friend:
                    raise ValueError("该好友已存在")
            entry = {
                "device_id": friend,
                "name": (name or "").strip()[:32] or _default_name(friend),
                "created_at": time.time(),
            }
            items.append(entry)
            await asyncio.to_thread(self._save_friends_sync)
        logger.info(f"[Intercom] {mac} 新增好友 {friend} ({entry['name']})")
        return entry

    async def rename_friend(self, device_mac: str, friend_mac: str, name: str) -> dict[str, Any]:
        """修改好友备注名（只改自己的列表，备注是本机视角）。返回更新后的条目。"""
        mac = normalize_mac(device_mac)
        friend = normalize_mac(friend_mac)
        if not mac or not friend:
            raise ValueError("设备标识必须是合法 MAC 地址")
        new_name = (name or "").strip()[:32] or _default_name(friend)
        async with self._lock:
            await self._ensure_loaded()
            items = self._friends.get(mac, [])
            entry = next((i for i in items if i["device_id"] == friend), None)
            if entry is None:
                raise ValueError("好友不存在")
            entry["name"] = new_name
            await asyncio.to_thread(self._save_friends_sync)
        logger.info(f"[Intercom] {mac} 修改好友 {friend} 备注为 {new_name}")
        return {"device_id": friend, "name": new_name}

    async def remove_friend(self, device_mac: str, friend_mac: str) -> bool:
        """删除好友，并顺带结束与对方进行中的通话。"""
        mac = normalize_mac(device_mac)
        friend = normalize_mac(friend_mac)
        if not mac or not friend:
            raise ValueError("设备标识必须是合法 MAC 地址")
        async with self._lock:
            await self._ensure_loaded()
            items = self._friends.get(mac, [])
            kept = [i for i in items if i["device_id"] != friend]
            if len(kept) == len(items):
                return False
            self._friends[mac] = kept
            await asyncio.to_thread(self._save_friends_sync)
        await self.hangup(mac, reason="friend_removed")
        logger.info(f"[Intercom] {mac} 删除好友 {friend}")
        return True

    # ==================== 好友文字消息 ====================
    # 设备口述 → 服务端 ASR → 文字下发本机确认 → 转发给好友。
    # 对方在线直接转发；离线入队（data/intercom_messages.json），下次进入好友页补投。

    MSG_MAX_PER_DEVICE = 20   # 每台设备离线消息缓存上限（超出丢最旧）
    MSG_TEXT_MAX = 200        # 单条消息最大长度

    def _msg_file(self) -> str:
        root = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
        return os.path.join(root, "data", "intercom_messages.json")

    def _load_messages_sync(self) -> dict[str, list[dict[str, Any]]]:
        path = self._msg_file()
        if not os.path.isfile(path):
            return {}
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            raw = data.get("messages", data) if isinstance(data, dict) else {}
            out: dict[str, list[dict[str, Any]]] = {}
            if isinstance(raw, dict):
                for mac, items in raw.items():
                    key = normalize_mac(str(mac))
                    if not key or not isinstance(items, list):
                        continue
                    cleaned = []
                    for item in items:
                        if not isinstance(item, dict):
                            continue
                        sender = normalize_mac(str(item.get("from", "")))
                        text = str(item.get("text", ""))[:self.MSG_TEXT_MAX]
                        if not sender or not text:
                            continue
                        cleaned.append({
                            "from": sender,
                            "from_name": str(item.get("from_name", ""))[:32],
                            "text": text,
                            "ts": float(item.get("ts", 0) or 0),
                        })
                    out[key] = cleaned
            return out
        except Exception as e:
            logger.warning(f"[Intercom] 读取离线消息文件失败: {e}")
            return {}

    def _save_messages_sync(self, data: dict[str, list[dict[str, Any]]]) -> None:
        path = self._msg_file()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"messages": data}, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)

    def _queue_message_sync(self, to: str, entry: dict[str, Any]) -> None:
        data = self._load_messages_sync()
        items = data.setdefault(to, [])
        items.append(entry)
        if len(items) > self.MSG_MAX_PER_DEVICE:
            items = items[-self.MSG_MAX_PER_DEVICE:]
        data[to] = items
        self._save_messages_sync(data)

    def _pop_messages_sync(self, mac: str) -> list[dict[str, Any]]:
        data = self._load_messages_sync()
        items = data.pop(mac, [])
        self._save_messages_sync(data)
        return items

    async def send_text(self, sender_mac: str, to_mac: str, text: str) -> dict[str, Any]:
        """发送好友文字消息。在线直接转发，离线入队。返回投递结果。"""
        sender = normalize_mac(sender_mac)
        to = normalize_mac(to_mac)
        if not sender or not to:
            raise ValueError("设备标识必须是合法 MAC 地址")
        text = (text or "").strip()[:self.MSG_TEXT_MAX]
        if not text:
            raise ValueError("消息内容为空")

        async with self._lock:
            await self._ensure_loaded()
            friends = self._friends.get(sender, [])
            if not any(i["device_id"] == to for i in friends):
                raise ValueError("对方不在好友列表中")
            # 发送方显示名用"接收方给发送方起的备注"（与来电命名同视角）
            from_name = ""
            for item in self._friends.get(to, []):
                if item["device_id"] == sender:
                    from_name = item.get("name") or ""
                    break
        if not from_name:
            from_name = _default_name(sender)

        entry = {"from": sender, "from_name": from_name, "text": text, "ts": time.time()}
        # 聊天记录在投递前落盘：在线/离线都进历史（离线补投时不再重复记录）
        await asyncio.to_thread(self._record_chat_sync, sender, to, entry)
        if self._channel(to) is not None:
            ok = await self._send(to, {"type": "intercom_text_in", "data": entry})
            if ok:
                logger.info(f"[Intercom] 文字消息 {sender} → {to}（在线投递）")
                return {"delivered": True, "queued": False}
        await asyncio.to_thread(self._queue_message_sync, to, entry)
        logger.info(f"[Intercom] 文字消息 {sender} → {to}（对方离线，已入队）")
        return {"delivered": False, "queued": True}

    async def deliver_pending(self, device_mac: str) -> int:
        """补投离线期间收到的消息（设备上线/进入好友页时调用）。返回补投条数。"""
        mac = normalize_mac(device_mac)
        if not mac:
            return 0
        try:
            msgs = await asyncio.to_thread(self._pop_messages_sync, mac)
        except Exception as e:
            logger.warning(f"[Intercom] 补投离线消息失败: {e}")
            return 0
        for m in msgs:
            await self._send(mac, {"type": "intercom_text_in", "data": m, "pending": True})
        if msgs:
            logger.info(f"[Intercom] 已补投 {mac} 的 {len(msgs)} 条离线消息")
        return len(msgs)

    # ==================== 好友聊天记录（微信风格） ====================
    # 每条消息按"发送方-接收方"配对永久保存（data/intercom_chat.json），
    # 双方设备都能拉取同一份记录渲染聊天页：from==自己 的渲染为右侧气泡。

    CHAT_MAX_PER_PAIR = 200   # 每对好友聊天记录上限（超出丢最旧）

    def _chat_file(self) -> str:
        root = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
        return os.path.join(root, "data", "intercom_chat.json")

    @staticmethod
    def _chat_pair_key(a: str, b: str) -> str:
        x, y = sorted([a, b])
        return f"{x}|{y}"

    def _load_chat_sync(self, a: str, b: str) -> list[dict[str, Any]]:
        path = self._chat_file()
        if not os.path.isfile(path):
            return []
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            key = self._chat_pair_key(a, b)
            items = data.get(key, []) if isinstance(data, dict) else []
            out = []
            for it in items if isinstance(items, list) else []:
                if not isinstance(it, dict):
                    continue
                sender = normalize_mac(str(it.get("from", "")))
                text = str(it.get("text", ""))
                if not sender or not text:
                    continue
                out.append({
                    "from": sender,
                    "from_name": str(it.get("from_name", ""))[:32],
                    "text": text[:self.MSG_TEXT_MAX],
                    "ts": float(it.get("ts", 0) or 0),
                })
            return out
        except Exception as e:
            logger.warning(f"[Intercom] 读取聊天记录失败: {e}")
            return []

    def _record_chat_sync(self, a: str, b: str, entry: dict[str, Any]) -> None:
        path = self._chat_file()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            if os.path.isfile(path):
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if not isinstance(data, dict):
                    data = {}
            else:
                data = {}
            key = self._chat_pair_key(a, b)
            items = data.get(key, [])
            if not isinstance(items, list):
                items = []
            items.append(entry)
            if len(items) > self.CHAT_MAX_PER_PAIR:
                items = items[-self.CHAT_MAX_PER_PAIR:]
            data[key] = items
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
        except Exception as e:
            logger.warning(f"[Intercom] 写入聊天记录失败: {e}")

    async def get_history(self, device_mac: str, peer_mac: str, count: int = 20) -> list[dict[str, Any]]:
        """拉取与好友的聊天记录（最近 count 条，时间正序）。"""
        a = normalize_mac(device_mac)
        b = normalize_mac(peer_mac)
        if not a or not b:
            raise ValueError("设备标识必须是合法 MAC 地址")
        async with self._lock:
            items = await asyncio.to_thread(self._load_chat_sync, a, b)
        n = max(1, min(int(count or 20), 50))
        return items[-n:]

    # ==================== 呼叫信令 ====================

    def _registry(self):
        try:
            from src.infrastructure.web import get_device_registry
            return get_device_registry()
        except Exception:
            return None

    def _channel(self, mac: str):
        registry = self._registry()
        member = registry.resolve(mac) if registry else None
        channel = member.get("channel") if member else None
        if channel is None or not getattr(channel, "connected", True):
            return None
        return channel

    async def _send(self, mac: str, payload: dict[str, Any]) -> bool:
        channel = self._channel(mac)
        if channel is None:
            return False
        try:
            await channel.send_json(payload)
            return True
        except Exception as e:
            logger.warning(f"[Intercom] 向 {mac} 发送 {payload.get('type')} 失败: {e}")
            return False

    def _call_for(self, mac: str) -> Optional[dict[str, Any]]:
        call_id = self._device_call.get(mac)
        return self._calls.get(call_id) if call_id else None

    async def notify_presence(self, device_mac: str) -> None:
        """某台设备上线/下线后，向把它加为好友且当前在线的设备推送最新名单。

        设备端据此实时刷新好友列表与聊天页顶部的在线状态；
        推送内容与 intercom_join 的响应完全一致，设备端可无差别覆盖。
        """
        mac = normalize_mac(device_mac)
        if not mac:
            return
        async with self._lock:
            await self._ensure_loaded()
            owners = [
                owner for owner, items in self._friends.items()
                if any(i.get("device_id") == mac for i in items)
            ]
        for owner in owners:
            if owner == mac:
                continue
            friends = await self.list_friends(owner)
            if await self._send(owner, {"type": "intercom_friends", "friends": friends}):
                logger.info(f"[Intercom] 好友上下线 → 已推送最新名单给 {owner}")

    def is_talking(self, device_mac: str) -> bool:
        """该设备是否正在对讲通话中（用于截获上行音频）。"""
        mac = normalize_mac(device_mac)
        call = self._call_for(mac) if mac else None
        return bool(call and call["state"] == "talking")

    def get_state(self, device_mac: str) -> dict[str, Any]:
        mac = normalize_mac(device_mac)
        call = self._call_for(mac) if mac else None
        if not call:
            return {"state": "idle"}
        peer = call["callee"] if call["caller"] == mac else call["caller"]
        return {
            "state": call["state"],
            "call_id": call["id"],
            "peer": peer,
            "peer_name": call.get("caller_name" if call["caller"] == mac else "callee_name", ""),
        }

    async def start_call(self, caller_mac: str, callee_mac: str) -> dict[str, Any]:
        """发起呼叫。返回呼叫信息；失败抛 ValueError（消息可直接展示）。"""
        caller = normalize_mac(caller_mac)
        callee = normalize_mac(callee_mac)
        if not caller or not callee:
            raise ValueError("设备标识必须是合法 MAC 地址")
        if caller == callee:
            raise ValueError("不能呼叫自己")

        # 好友校验：只允许呼叫自己列表里的设备
        async with self._lock:
            await self._ensure_loaded()
            caller_friends = self._friends.get(caller, [])
            peer_entry = next((i for i in caller_friends if i["device_id"] == callee), None)
            if peer_entry is None:
                raise ValueError("对方不在好友列表中，请先在后台添加好友")
            if self._device_call.get(caller):
                raise ValueError("当前设备正在通话中")
            if self._device_call.get(callee):
                raise ValueError("对方正在通话中")
            if self._channel(callee) is None:
                raise ValueError("对方设备不在线")

            callee_name = ""
            for item in self._friends.get(callee, []):
                if item["device_id"] == caller:
                    callee_name = item.get("name") or ""
                    break

            call_id = uuid.uuid4().hex[:12]
            call = {
                "id": call_id,
                "caller": caller,
                "callee": callee,
                "caller_name": peer_entry.get("name") or _default_name(caller),
                "callee_name": callee_name or _default_name(callee),
                "state": "ringing",
                "created_at": time.time(),
            }
            self._calls[call_id] = call
            self._device_call[caller] = call_id
            self._device_call[callee] = call_id

        # 备注是各自视角：caller_name 是主叫给对方起的备注，callee_name 是被叫给主叫起的备注。
        # 被叫来电弹窗必须显示"被叫自己的备注"（callee_name），否则显示的是对方起的备注，
        # 后台改备注后来电还是显示旧名字。
        await self._send(callee, {
            "type": "intercom_incoming",
            "call_id": call_id,
            "from": caller,
            "from_name": call["callee_name"],
        })
        await self._send(caller, {
            "type": "intercom_calling",
            "call_id": call_id,
            "to": callee,
            "to_name": call["caller_name"],
        })
        self._schedule_timeout(call_id)
        logger.info(f"[Intercom] {caller} 呼叫 {callee} (call={call_id})")
        return dict(call)

    async def accept_call(self, callee_mac: str, call_id: str = "") -> bool:
        """被叫接听。"""
        callee = normalize_mac(callee_mac)
        async with self._lock:
            call = self._pick_call(callee, call_id)
            if not call or call["state"] != "ringing" or call["callee"] != callee:
                return False
            call["state"] = "talking"
            call["accepted_at"] = time.time()
            caller = call["caller"]
        self._cancel_timeout(call["id"])
        await self._send(caller, {"type": "intercom_accepted", "call_id": call["id"]})
        await self._send(callee, {
            "type": "intercom_talking",
            "call_id": call["id"],
            "peer": caller,
            "peer_name": call["callee_name"],
        })
        logger.info(f"[Intercom] 通话接通: {call['caller']} <-> {call['callee']}")
        return True

    async def reject_call(self, callee_mac: str, call_id: str = "", reason: str = "rejected") -> bool:
        """被叫拒接。"""
        callee = normalize_mac(callee_mac)
        async with self._lock:
            call = self._pick_call(callee, call_id)
            if not call or call["state"] != "ringing" or call["callee"] != callee:
                return False
            caller = call["caller"]
            self._finish_locked(call["id"])
        self._cancel_timeout(call["id"])
        await self._send(caller, {
            "type": "intercom_rejected",
            "call_id": call["id"],
            "reason": reason,
        })
        logger.info(f"[Intercom] {callee} 拒接 {caller} ({reason})")
        return True

    async def hangup(self, device_mac: str, call_id: str = "", reason: str = "hangup") -> bool:
        """挂断（通话中或取消呼叫）。返回是否命中了进行中的呼叫。"""
        mac = normalize_mac(device_mac)
        async with self._lock:
            call = self._pick_call(mac, call_id)
            if not call:
                return False
            peer = call["callee"] if call["caller"] == mac else call["caller"]
            self._finish_locked(call["id"])
        self._cancel_timeout(call["id"])
        await self._send(peer, {
            "type": "intercom_ended",
            "call_id": call["id"],
            "reason": reason,
        })
        logger.info(f"[Intercom] {mac} 挂断与 {peer} 的通话 ({reason})")
        return True

    async def relay(self, device_mac: str, data: bytes) -> bool:
        """把设备上行 PCM 直接转发给对端（带 6 字节帧头）。"""
        if not data or not self.is_talking(device_mac):
            return False
        mac = normalize_mac(device_mac)
        call = self._call_for(mac)
        if not call:
            return False
        peer = call["callee"] if call["caller"] == mac else call["caller"]
        channel = self._channel(peer)
        if channel is None:
            return False
        try:
            await channel.send_bytes(INTERCOM_SID + INTERCOM_STATUS + data)
            return True
        except Exception as e:
            logger.warning(f"[Intercom] 音频转发到 {peer} 失败: {e}")
            return False

    async def on_disconnect(self, device_mac: str) -> None:
        """设备断线：结束其参与的通话并通知对端。"""
        mac = normalize_mac(device_mac)
        if not mac:
            return
        await self.hangup(mac, reason="peer_offline")

    # ==================== 内部工具 ====================

    def _pick_call(self, mac: str, call_id: str) -> Optional[dict[str, Any]]:
        if call_id:
            call = self._calls.get(call_id)
            if call and mac in (call["caller"], call["callee"]):
                return call
            return None
        return self._call_for(mac)

    def _finish_locked(self, call_id: str) -> None:
        call = self._calls.pop(call_id, None)
        if not call:
            return
        self._device_call.pop(call["caller"], None)
        self._device_call.pop(call["callee"], None)

    def _schedule_timeout(self, call_id: str) -> None:
        async def _timeout() -> None:
            try:
                await asyncio.sleep(RING_TIMEOUT_SECONDS)
            except asyncio.CancelledError:
                return
            call = self._calls.get(call_id)
            if not call or call["state"] != "ringing":
                return
            async with self._lock:
                call = self._calls.get(call_id)
                if not call or call["state"] != "ringing":
                    return
                caller, callee = call["caller"], call["callee"]
                self._finish_locked(call_id)
            self._timers.pop(call_id, None)
            await self._send(callee, {"type": "intercom_cancelled", "call_id": call_id, "reason": "timeout"})
            await self._send(caller, {"type": "intercom_rejected", "call_id": call_id, "reason": "timeout"})
            logger.info(f"[Intercom] 呼叫超时自动取消: {caller} -> {callee}")

        self._timers[call_id] = background_task(_timeout(), name=f"intercom_timeout_{call_id}")

    def _cancel_timeout(self, call_id: str) -> None:
        task = self._timers.pop(call_id, None)
        if task and not task.done():
            task.cancel()


_manager: Optional[IntercomManager] = None


def get_intercom_manager() -> IntercomManager:
    """获取进程级对讲管理器。"""
    global _manager
    if _manager is None:
        _manager = IntercomManager()
    return _manager
