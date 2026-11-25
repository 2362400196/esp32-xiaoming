"""对讲管理器单元测试：好友存储、呼叫信令、PCM 转发。"""
import asyncio

import pytest

from src.use_cases.intercom import (
    INTERCOM_SID,
    INTERCOM_STATUS,
    IntercomManager,
    normalize_mac,
)

MAC_A = "28:84:85:5A:23:D4"
MAC_B = "D8:3B:DA:6D:D9:3C"


class FakeChannel:
    def __init__(self):
        self.connected = True
        self.json = []
        self.bytes = []

    async def send_json(self, data):
        self.json.append(data)

    async def send_bytes(self, data):
        self.bytes.append(data)


class FakeRegistry:
    def __init__(self, devices):
        self.devices = devices

    def resolve(self, mac):
        return self.devices.get(normalize_mac(mac))


def _build(tmp_path):
    mgr = IntercomManager()
    mgr._data_file = lambda: str(tmp_path / "friends.json")
    ch_a, ch_b = FakeChannel(), FakeChannel()
    registry = FakeRegistry({
        MAC_A: {"channel": ch_a},
        MAC_B: {"channel": ch_b},
    })
    mgr._registry = lambda: registry
    return mgr, ch_a, ch_b, registry


def test_normalize_mac():
    assert normalize_mac("28-84-85-5a-23-d4") == MAC_A
    assert normalize_mac("  d8:3b:da:6d:d9:3c ") == MAC_B
    assert normalize_mac("not-a-mac") == ""


async def test_friend_add_list_remove(tmp_path):
    mgr, ch_a, ch_b, _ = _build(tmp_path)

    entry = await mgr.add_friend(MAC_A, MAC_B, "客厅")
    assert entry["device_id"] == MAC_B
    assert entry["name"] == "客厅"

    friends = await mgr.list_friends(MAC_A)
    assert len(friends) == 1
    assert friends[0]["online"] is True

    # 重复添加
    with pytest.raises(ValueError):
        await mgr.add_friend(MAC_A, MAC_B, "重复")

    # 不能加自己
    with pytest.raises(ValueError):
        await mgr.add_friend(MAC_A, MAC_A, "自己")

    assert await mgr.remove_friend(MAC_A, MAC_B) is True
    assert await mgr.list_friends(MAC_A) == []
    assert await mgr.remove_friend(MAC_A, MAC_B) is False


async def test_friend_persisted_to_file(tmp_path):
    mgr, _, _, _ = _build(tmp_path)
    await mgr.add_friend(MAC_A, MAC_B, "卧室")

    # 新实例从同一文件加载
    mgr2 = IntercomManager()
    mgr2._data_file = mgr._data_file
    mgr2._registry = mgr._registry
    friends = await mgr2.list_friends(MAC_A)
    assert friends[0]["device_id"] == MAC_B
    assert friends[0]["name"] == "卧室"


async def test_call_requires_friend_and_online(tmp_path):
    mgr, ch_a, ch_b, registry = _build(tmp_path)

    with pytest.raises(ValueError, match="好友"):
        await mgr.start_call(MAC_A, MAC_B)

    await mgr.add_friend(MAC_A, MAC_B, "客厅")
    ch_b.connected = False
    with pytest.raises(ValueError, match="不在线"):
        await mgr.start_call(MAC_A, MAC_B)

    ch_b.connected = True
    call = await mgr.start_call(MAC_A, MAC_B)
    assert call["state"] == "ringing"


async def test_call_accept_relay_hangup(tmp_path):
    mgr, ch_a, ch_b, _ = _build(tmp_path)
    await mgr.add_friend(MAC_A, MAC_B, "客厅")
    await mgr.add_friend(MAC_B, MAC_A, "书房")

    call = await mgr.start_call(MAC_A, MAC_B)
    assert any(m["type"] == "intercom_incoming" for m in ch_b.json)
    assert any(m["type"] == "intercom_calling" for m in ch_a.json)
    assert mgr.is_talking(MAC_A) is False

    assert await mgr.accept_call(MAC_B, call["id"]) is True
    assert mgr.is_talking(MAC_A) is True
    assert mgr.is_talking(MAC_B) is True
    assert any(m["type"] == "intercom_talking" for m in ch_b.json)
    assert any(m["type"] == "intercom_accepted" for m in ch_a.json)

    # A 说的话原样转发给 B，带 6 字节头
    await mgr.relay(MAC_A, b"\x01\x02\x03")
    assert ch_b.bytes[-1] == INTERCOM_SID + INTERCOM_STATUS + b"\x01\x02\x03"

    # B 挂断 → A 收到结束通知，之后不再转发
    assert await mgr.hangup(MAC_B, call["id"]) is True
    assert any(m["type"] == "intercom_ended" for m in ch_a.json)
    assert mgr.is_talking(MAC_A) is False
    assert await mgr.relay(MAC_A, b"\x04") is False


async def test_busy_device_rejects_new_call(tmp_path):
    mgr, ch_a, ch_b, _ = _build(tmp_path)
    await mgr.add_friend(MAC_A, MAC_B, "客厅")
    await mgr.start_call(MAC_A, MAC_B)
    with pytest.raises(ValueError, match="通话中"):
        await mgr.start_call(MAC_A, MAC_B)


async def test_disconnect_notifies_peer(tmp_path):
    mgr, ch_a, ch_b, _ = _build(tmp_path)
    await mgr.add_friend(MAC_A, MAC_B, "客厅")
    await mgr.add_friend(MAC_B, MAC_A, "书房")
    call = await mgr.start_call(MAC_A, MAC_B)
    await mgr.accept_call(MAC_B, call["id"])

    await mgr.on_disconnect(MAC_B)
    assert mgr.is_talking(MAC_A) is False
    assert any(m["type"] == "intercom_ended" for m in ch_a.json)


async def test_ring_timeout(monkeypatch, tmp_path):
    import src.use_cases.intercom as intercom_mod

    monkeypatch.setattr(intercom_mod, "RING_TIMEOUT_SECONDS", 0.05)
    mgr, ch_a, ch_b, _ = _build(tmp_path)
    await mgr.add_friend(MAC_A, MAC_B, "客厅")
    await mgr.start_call(MAC_A, MAC_B)

    await asyncio.sleep(0.2)
    assert mgr.get_state(MAC_A)["state"] == "idle"
    assert any(m["type"] == "intercom_rejected" and m.get("reason") == "timeout" for m in ch_a.json)
    assert any(m["type"] == "intercom_cancelled" for m in ch_b.json)


async def test_rename_friend(tmp_path):
    mgr, _, _, _ = _build(tmp_path)
    await mgr.add_friend(MAC_A, MAC_B, "客厅")

    entry = await mgr.rename_friend(MAC_A, MAC_B, "卧室的小明")
    assert entry["name"] == "卧室的小明"
    friends = await mgr.list_friends(MAC_A)
    assert friends[0]["name"] == "卧室的小明"

    # 备注不存在的好友报错
    with pytest.raises(ValueError, match="不存在"):
        await mgr.rename_friend(MAC_A, "11:22:33:44:55:66", "x")

    # 备注持久化到文件
    mgr2 = IntercomManager()
    mgr2._data_file = mgr._data_file
    mgr2._registry = mgr._registry
    friends = await mgr2.list_friends(MAC_A)
    assert friends[0]["name"] == "卧室的小明"


async def test_call_names_use_receiver_perspective(tmp_path):
    """来电/呼叫消息里的名字必须是接收方自己起的备注，不是对方起的。"""
    mgr, ch_a, ch_b, _ = _build(tmp_path)
    await mgr.add_friend(MAC_A, MAC_B, "主叫给B的备注")
    await mgr.add_friend(MAC_B, MAC_A, "被叫给A的备注")

    call = await mgr.start_call(MAC_A, MAC_B)

    incoming = next(m for m in ch_b.json if m["type"] == "intercom_incoming")
    assert incoming["from_name"] == "被叫给A的备注"
    calling = next(m for m in ch_a.json if m["type"] == "intercom_calling")
    assert calling["to_name"] == "主叫给B的备注"

    assert await mgr.accept_call(MAC_B, call["id"]) is True
    talking = next(m for m in ch_b.json if m["type"] == "intercom_talking")
    assert talking["peer_name"] == "被叫给A的备注"

    # get_state 同样按视角返回
    assert mgr.get_state(MAC_A)["peer_name"] == "主叫给B的备注"
    assert mgr.get_state(MAC_B)["peer_name"] == "被叫给A的备注"
