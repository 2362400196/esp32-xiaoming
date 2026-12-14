"""app_factory：改应用必须原地覆盖，不能每改一次就在桌面多一格。

现场问题：用户让 AI 改刚做好的「大鱼吃小鱼」，模型重写时把名字写成「大鱼吃鱼」，
`_slug(name)` 按名字哈希 → 新目录、新注册项 → 桌面上出现两个几乎一样的图标。
这里锁住三条行为：
1. 名字只差一个字（模型换名字）→ 复用原 id，注册表条数不变
2. 显式传 app_id → 精确覆盖
3. 名字差得远（用户想要另一个应用）→ 正常新增
"""
from __future__ import annotations

import asyncio
import json

import pytest

from src.plugins.app_factory import plugin as af


DEV = "bound_test"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """把设备 I/O、校验、图标生成全部换成内存桩。"""
    store: dict[str, str] = {}
    writes: list[str] = []

    monkeypatch.setattr(af, "_data_dir", lambda: tmp_path)
    monkeypatch.setattr(af, "_icons_dir", lambda: tmp_path)
    monkeypatch.setattr(af, "resolve_device_key", lambda *a, **k: DEV)

    # 签名要跟真实的 lua_check.verify 对齐：make_app 现在会带 known_files
    # （多文件应用把自带模块名一起传进去），桩少一个参数就直接 TypeError。
    def fake_verify(code: str, frames: int = 90, timeout: float = 15.0,
                    known_files=None) -> str:
        return ""

    monkeypatch.setattr(af.lua_check, "verify", fake_verify)
    monkeypatch.setattr(af.icon_gen, "save_icon",
                        lambda path, ch, slug: path.write_bytes(b"icon"))

    async def fake_ensure_dir(tm, d):
        return None

    async def fake_write_text(tm, path, text):
        writes.append(path)
        store[path] = text
        return True

    async def fake_download(tm, url, path):
        store[path] = "icon"
        return True

    async def fake_list_dir(tm, path):
        # 回读校验：返回当前内存里的文件大小
        out = {}
        for p, v in store.items():
            if p.startswith(path.rstrip("/") + "/"):
                out[p.rsplit("/", 1)[-1]] = len(v.encode("utf-8"))
        return out

    async def fake_refresh(tm):
        return None

    monkeypatch.setattr(af, "_ensure_dir", fake_ensure_dir)
    monkeypatch.setattr(af, "_write_text", fake_write_text)
    monkeypatch.setattr(af, "_download_file", fake_download)
    monkeypatch.setattr(af, "_list_dir", fake_list_dir)
    monkeypatch.setattr(af, "_refresh_launcher", fake_refresh)
    return store, writes


def _run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def _registry(store) -> dict:
    return json.loads(store["/apps/registry.json"])


def test_rename_on_edit_reuses_same_app(env):
    store, _ = env

    r1 = _run(af.make_app(name="大鱼吃小鱼", code="print(1)\n", description="吃小鱼"))
    assert "装好了" in r1
    reg = _registry(store)
    assert len(reg["apps"]) == 1
    old_id = reg["apps"][0]["id"]

    # 模型重写时把名字改成「大鱼吃鱼」：应该覆盖同一个应用
    r2 = _run(af.make_app(name="大鱼吃鱼", code="print(2)\n", description="改了画法"))
    assert "改好了" in r2 and "原地更新" in r2
    reg = _registry(store)
    assert len(reg["apps"]) == 1, reg
    assert reg["apps"][0]["id"] == old_id
    assert reg["apps"][0]["name"] == "大鱼吃鱼"
    assert store[f"/apps/{old_id}/main.lua"] == "print(2)\n"


def test_explicit_app_id_overrides_name(env):
    store, _ = env
    _run(af.make_app(name="记账本", code="print(1)\n"))
    aid = _registry(store)["apps"][0]["id"]

    # 名字完全不同，但传了 app_id → 仍然覆盖原应用（用户就是改名）
    r = _run(af.make_app(name="随手记", code="print(3)\n", app_id=aid))
    assert "改好了" in r
    reg = _registry(store)
    assert len(reg["apps"]) == 1
    assert reg["apps"][0]["id"] == aid
    assert reg["apps"][0]["name"] == "随手记"


def test_different_app_still_adds(env):
    store, _ = env
    _run(af.make_app(name="记账本", code="print(1)\n"))
    r = _run(af.make_app(name="计算器", code="print(2)\n"))
    assert "装好了" in r
    reg = _registry(store)
    assert len(reg["apps"]) == 2
    assert {a["name"] for a in reg["apps"]} == {"记账本", "计算器"}


def test_unknown_app_id_is_rejected(env):
    store, _ = env
    r = _run(af.make_app(name="记账本", code="print(1)\n", app_id="app_deadbeef"))
    assert "没有 id" in r
    assert "/apps/registry.json" not in store


def test_list_my_apps_exposes_id(env):
    store, _ = env
    _run(af.make_app(name="记账本", code="print(1)\n"))
    out = _run(af.list_my_apps())
    aid = _registry(store)["apps"][0]["id"]
    assert aid in out
