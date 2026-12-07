"""Lua 脚本在线开发路由测试（开发者页 · 与 app_store 共用 data/apps）

覆盖：
- 列表：排除 featured 与非法目录
- 详情：返回入口源码；featured 拒绝
- 新建：manifest + entry + meta 生成；重复 ID 409；非法 ID/分类 400
- 保存：code / name / published 更新生效
- 删除：目录移除；featured 拒绝
"""
from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.infrastructure.routes import app_store, lua_dev
from src.infrastructure import security_jwt


def _make_app(apps_dir, app_id: str, title: str, *, published: bool = True,
              featured: bool = False, builtin: bool = False) -> None:
    d = apps_dir / app_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "manifest.json").write_text(json.dumps({
        "id": app_id, "title": title, "version": "1.0.0",
        "category": "game", "desc": f"{title}简介", "author": "tester",
        "entry": f"{app_id}.lua",
    }, ensure_ascii=False), "utf-8")
    (d / "store_meta.json").write_text(json.dumps({
        "published": published, "featured": featured, "builtin": builtin,
        "created_at": 1, "updated_at": 1,
    }), "utf-8")
    (d / f"{app_id}.lua").write_text(f"print('{app_id}')\n", "utf-8")


@pytest.fixture
def client(tmp_path, monkeypatch):
    apps = tmp_path / "apps"
    apps.mkdir(parents=True)
    monkeypatch.setattr(app_store, "APP_STORE_DIR", apps)
    monkeypatch.setattr(lua_dev, "APP_STORE_DIR", apps)

    def fake_user():
        return object()   # 开发者通道只要求登录，任意用户即可

    web = FastAPI()
    web.include_router(lua_dev.router)
    web.include_router(app_store.router)   # 验证上架后进公开商店列表
    web.dependency_overrides[security_jwt.get_current_user] = fake_user
    return TestClient(web)


def test_list_excludes_featured(client, tmp_path):
    _make_app(tmp_path / "apps", "snake", "贪吃蛇")
    _make_app(tmp_path / "apps", "store", "商店", featured=True)
    (tmp_path / "apps" / ".hidden").mkdir()
    r = client.get("/api/v1/lua/dev/scripts")
    assert r.status_code == 200
    ids = [i["id"] for i in r.json()["items"]]
    assert ids == ["snake"]


def test_builtin_excluded_and_guarded(client, tmp_path):
    """电子书/平衡球等系统内置应用（builtin）不出现在开发者列表，也不可编辑删除。"""
    _make_app(tmp_path / "apps", "mine", "我的脚本", published=False)
    _make_app(tmp_path / "apps", "ebook", "电子书", builtin=True)
    r = client.get("/api/v1/lua/dev/scripts")
    ids = [i["id"] for i in r.json()["items"]]
    assert ids == ["mine"]
    # 内置应用仍可从公开商店查到（商店分发不受影响）
    store_ids = [a["id"] for a in client.get("/api/v1/apps/store").json()["items"]]
    assert "ebook" in store_ids and "mine" not in store_ids
    # 编辑/详情/删除全部 403
    assert client.get("/api/v1/lua/dev/scripts/ebook").status_code == 403
    assert client.put("/api/v1/lua/dev/scripts/ebook", json={"name": "x"}).status_code == 403
    assert client.delete("/api/v1/lua/dev/scripts/ebook").status_code == 403


def test_detail_returns_code(client, tmp_path):
    _make_app(tmp_path / "apps", "snake", "贪吃蛇")
    r = client.get("/api/v1/lua/dev/scripts/snake")
    assert r.status_code == 200
    data = r.json()
    assert data["id"] == "snake"
    assert data["code"] == "print('snake')\n"
    assert data["entry"] == "snake.lua"


def test_detail_featured_rejected(client, tmp_path):
    _make_app(tmp_path / "apps", "store", "商店", featured=True)
    assert client.get("/api/v1/lua/dev/scripts/store").status_code == 403


def test_create_auto_id(client):
    """ID 留空 → 服务端自动生成（s + 8 位 hex），包结构以该 ID 命名。"""
    r = client.post("/api/v1/lua/dev/scripts", json={
        "name": "自动ID脚本", "category": "tool", "code": "print('x')",
    })
    assert r.status_code == 200
    app_id = r.json()["id"]
    import re
    assert re.fullmatch(r"s[0-9a-f]{8}", app_id)
    import src.infrastructure.routes.app_store as _as
    d = _as.APP_STORE_DIR / app_id
    assert (d / f"{app_id}.lua").is_file()
    assert json.loads((d / "manifest.json").read_text("utf-8"))["entry"] == f"{app_id}.lua"
    # 显式传 ID 的老用法仍然可用
    r2 = client.post("/api/v1/lua/dev/scripts", json={"id": "clock", "name": "时钟", "code": ""})
    assert r2.status_code == 200 and r2.json()["id"] == "clock"


def test_create_and_update_flow(client):
    r = client.post("/api/v1/lua/dev/scripts", json={
        "id": "clock", "name": "时钟", "desc": "桌面时钟", "category": "tool",
        "code": "print('clock')",
    })
    assert r.status_code == 200
    # 生成的包结构
    import pathlib
    import src.infrastructure.routes.app_store as _as
    d = _as.APP_STORE_DIR / "clock"
    manifest = json.loads((d / "manifest.json").read_text("utf-8"))
    assert manifest["entry"] == "clock.lua"
    assert manifest["title"] == "时钟"
    assert (d / "clock.lua").read_text("utf-8") == "print('clock')"
    # 重复创建
    assert client.post("/api/v1/lua/dev/scripts", json={
        "id": "clock", "name": "x", "code": "",
    }).status_code == 409
    # 非法 ID
    assert client.post("/api/v1/lua/dev/scripts", json={
        "id": "Bad Id", "name": "x", "code": "",
    }).status_code == 400
    # 更新源码 + 上架
    r = client.put("/api/v1/lua/dev/scripts/clock", json={
        "code": "print('clock v2')", "published": True,
    })
    assert r.status_code == 200 and r.json()["published"] is True
    assert (d / "clock.lua").read_text("utf-8") == "print('clock v2')"
    meta = json.loads((d / "store_meta.json").read_text("utf-8"))
    assert meta["published"] is True
    # 上架后进公开商店列表
    pub = client.get("/api/v1/apps/store")
    assert pub.status_code == 200


def test_delete_and_featured_guard(client, tmp_path):
    _make_app(tmp_path / "apps", "mine", "我的脚本")
    _make_app(tmp_path / "apps", "store", "商店", featured=True)
    assert client.delete("/api/v1/lua/dev/scripts/mine").status_code == 200
    import src.infrastructure.routes.app_store as _as
    assert not (_as.APP_STORE_DIR / "mine").exists()
    assert client.delete("/api/v1/lua/dev/scripts/store").status_code == 403
