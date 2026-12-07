"""设备端应用商店路由测试（games 插件退役后的统一数据源）

覆盖：
- index.json：系统脚本 + 动态 titles.lua + 应用脚本 + 封面；installed 过滤
- store.json：与旧 _games_store 输出同构（items/preinstalled/category）
- 平铺文件下载：<id>.lua 映射到包内 entry；titles.lua 动态生成
- 老固件兼容路径 /api/v1/plugins/games/content/... 与新路径等价
- device_flat=False 的多文件应用不进平铺视图
- 路径穿越拒绝
"""
from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.infrastructure.routes import device_store


def _make_app(apps_dir, app_id: str, title: str, *, entry: str | None = None,
              category: str = "game", published: bool = True,
              featured: bool = False, device_flat: bool = True,
              extra: dict[str, bytes] | None = None) -> None:
    entry = entry or f"{app_id}.lua"
    d = apps_dir / app_id
    d.mkdir(parents=True, exist_ok=True)
    manifest = {
        "id": app_id, "title": title, "version": "1.0.0",
        "category": category, "desc": f"{title}简介", "author": "tester",
        "entry": entry,
    }
    if not device_flat:
        manifest["device_flat"] = False
    (d / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), "utf-8")
    (d / "store_meta.json").write_text(json.dumps({
        "published": published, "featured": featured,
        "created_at": 1, "updated_at": 1,
    }), "utf-8")
    (d / entry).write_text(f"-- {title}\nprint('{app_id}')\n", "utf-8")
    for name, content in (extra or {}).items():
        (d / name).write_bytes(content)


@pytest.fixture
def env(tmp_path, monkeypatch):
    apps = tmp_path / "apps"
    assets = apps / "_device"
    assets.mkdir(parents=True)
    (assets / "menu.lua").write_text("-- menu", "utf-8")
    (assets / "store.lua").write_text("-- store", "utf-8")
    monkeypatch.setattr(device_store, "APPS_DIR", apps)
    monkeypatch.setattr(device_store, "DEVICE_ASSETS_DIR", assets)
    monkeypatch.setattr(device_store, "_INSTALLED_DB", apps / "_device_installed.json")

    def fake_admin():
        return object()

    app = FastAPI()
    app.include_router(device_store.router)
    app.dependency_overrides[device_store.require_admin] = fake_admin
    return {"client": TestClient(app), "apps": apps}


# ==================== index.json ====================

def test_index_full(env):
    _make_app(env["apps"], "flappy", "像素小鸟", featured=True)
    _make_app(env["apps"], "snake", "贪吃蛇")
    r = env["client"].get("/api/v1/apps/device/index.json")
    assert r.status_code == 200
    data = r.json()
    names = {f["name"] for f in data["files"]}
    # 系统脚本永远下发
    assert {"menu.lua", "store.lua", "titles.lua"} <= names
    # installed 为空 → 全量
    assert "flappy.lua" in names and "snake.lua" in names


def test_index_installed_filter(env):
    _make_app(env["apps"], "flappy", "像素小鸟")
    _make_app(env["apps"], "snake", "贪吃蛇")
    r = env["client"].get("/api/v1/apps/device/index.json?installed=flappy")
    names = {f["name"] for f in r.json()["files"]}
    assert "flappy.lua" in names
    assert "snake.lua" not in names          # 未安装不下发
    assert "menu.lua" in names               # 基础设施脚本永远下发
    assert "titles.lua" in names


def test_index_entry_mapping(env):
    """上传 zip 常用 main.lua 入口：清单里仍以 <id>.lua 平铺名下发。"""
    _make_app(env["apps"], "runner", "跑步游戏", entry="main.lua")
    r = env["client"].get("/api/v1/apps/device/index.json")
    files = {f["name"]: f["size"] for f in r.json()["files"]}
    assert "runner.lua" in files
    assert files["runner.lua"] == (env["apps"] / "runner" / "main.lua").stat().st_size


def test_index_excludes_device_flat_false(env):
    _make_app(env["apps"], "ebook", "电子书", entry="books.lua",
              category="reader", device_flat=False)
    names = {f["name"] for f in env["client"].get("/api/v1/apps/device/index.json").json()["files"]}
    assert "ebook.lua" not in names


def test_index_unpublished_excluded(env):
    _make_app(env["apps"], "ghost", "未上架", published=False)
    names = {f["name"] for f in env["client"].get("/api/v1/apps/device/index.json").json()["files"]}
    assert "ghost.lua" not in names


# ==================== store.json ====================

def test_store_catalog(env):
    _make_app(env["apps"], "flappy", "像素小鸟", featured=True)
    _make_app(env["apps"], "calendar", "日历", category="tool")
    _make_app(env["apps"], "ebook", "电子书", entry="books.lua",
              category="reader", device_flat=False)
    r = env["client"].get("/api/v1/apps/device/store.json")
    data = r.json()
    assert data["preinstalled"] == ["flappy"]
    by_id = {i["id"]: i for i in data["items"]}
    assert by_id["flappy"]["category"] == "game"
    assert by_id["flappy"]["preinstalled"] is True
    assert by_id["calendar"]["category"] == "app"      # 非游戏 → 软件类
    assert "ebook" not in by_id                        # 不进设备平铺商店
    # 游戏在前、软件在后
    cats = [i["category"] for i in data["items"]]
    assert cats == sorted(cats, key=lambda c: c != "game")


# ==================== 文件下载 ====================

def test_file_entry_mapping(env):
    _make_app(env["apps"], "runner", "跑步游戏", entry="main.lua")
    r = env["client"].get("/api/v1/apps/device/file/runner.lua")
    assert r.status_code == 200
    assert b"runner" in r.content


def test_file_titles_dynamic(env):
    _make_app(env["apps"], "flappy", "像素小鸟")
    r = env["client"].get("/api/v1/apps/device/file/titles.lua")
    assert r.status_code == 200
    assert "像素小鸟" in r.text
    assert '["flappy"]' in r.text


def test_file_system_script(env):
    r = env["client"].get("/api/v1/apps/device/file/menu.lua")
    assert r.status_code == 200
    assert b"menu" in r.content


def test_file_traversal_rejected(env):
    for bad in ("../etc/passwd", "a/b.lua", "..\\x.lua", "cover_../x.bin"):
        assert env["client"].get(f"/api/v1/apps/device/file/{bad}").status_code in (404, 400)


def test_file_missing(env):
    assert env["client"].get("/api/v1/apps/device/file/nope.lua").status_code == 404


# ==================== 老固件兼容路径 ====================

def test_compat_paths_equivalent(env):
    _make_app(env["apps"], "flappy", "像素小鸟")
    new_idx = env["client"].get("/api/v1/apps/device/index.json").json()
    old_idx = env["client"].get("/api/v1/plugins/games/content/lua/index.json").json()
    assert new_idx == old_idx

    new_cat = env["client"].get("/api/v1/apps/device/store.json").json()
    old_cat = env["client"].get("/api/v1/plugins/games/content/lua/store.json").json()
    assert new_cat == old_cat

    new_f = env["client"].get("/api/v1/apps/device/file/flappy.lua")
    old_f = env["client"].get("/api/v1/plugins/games/content/lua/flappy.lua")
    assert new_f.status_code == old_f.status_code == 200
    assert new_f.content == old_f.content


def test_compat_books(env):
    d = env["apps"] / "ebook" / "books"
    d.mkdir(parents=True, exist_ok=True)
    (d / "test.txt").write_text("书的内容", "utf-8")
    _make_app(env["apps"], "ebook", "电子书", entry="books.lua",
              category="reader", device_flat=False)
    r = env["client"].get("/api/v1/plugins/games/content/books/test.txt")
    assert r.status_code == 200
    assert "书的内容" in r.text


# ==================== 已装登记与远程卸载 ====================

def _sent_messages(monkeypatch, entry=None):
    """替换设备注册表，返回捕获 instruct 的列表与注册表。"""
    import src.infrastructure.device_api as device_api
    sent = []

    class FakeChannel:
        connected = True
        async def send_json(self, msg):
            sent.append(msg)

    fake_registry = None
    if entry is not None:
        class FakeRegistry:
            def resolve(self, key):
                return entry if key in ("AABBCCDDEEFF", "AA:BB:CC:DD:EE:FF") else None
            def get_by_mac(self, mac):
                return entry if mac in ("AABBCCDDEEFF", "AA:BB:CC:DD:EE:FF") else None
        fake_registry = FakeRegistry()
    monkeypatch.setattr(device_api, "get_device_registry", lambda: fake_registry)
    return sent


def test_index_records_installed(env):
    r = env["client"].get(
        "/api/v1/apps/device/index.json?installed=flappy,snake&device=AABBCCDDEEFF")
    assert r.status_code == 200
    db = json.loads(device_store._INSTALLED_DB.read_text("utf-8"))
    assert db["AABBCCDDEEFF"]["apps"] == ["flappy", "snake"]
    assert db["AABBCCDDEEFF"]["updated_at"] > 0


def test_index_no_device_no_record(env):
    env["client"].get("/api/v1/apps/device/index.json?installed=flappy")
    assert not device_store._INSTALLED_DB.exists()


def test_installed_endpoint_alias(env):
    """登记用紧凑 MAC，查询用冒号 MAC，应命中同一份记录。"""
    env["client"].get(
        "/api/v1/apps/device/index.json?installed=flappy&device=AABBCCDDEEFF")
    r = env["client"].get("/api/v1/apps/installed/AA:BB:CC:DD:EE:FF")
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["reported"] is True
    assert data["apps"] == ["flappy"]


def test_installed_endpoint_unknown_device(env):
    r = env["client"].get("/api/v1/apps/installed/112233445566")
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["reported"] is False and data["apps"] == []


def test_uninstall_featured_rejected(env):
    _make_app(env["apps"], "flappy", "像素小鸟", featured=True)
    r = env["client"].post("/api/v1/apps/uninstall/AABBCCDDEEFF/flappy")
    assert r.status_code == 400


def test_uninstall_invalid_id(env):
    assert env["client"].post("/api/v1/apps/uninstall/AABBCCDDEEFF/../evil").status_code in (400, 404)
    assert env["client"].post("/api/v1/apps/uninstall/AABBCCDDEEFF/UPPER").status_code in (400, 404)


def test_uninstall_device_offline(env, monkeypatch):
    _make_app(env["apps"], "snake", "贪吃蛇")
    _sent_messages(monkeypatch, entry=None)   # 注册表为空 → 设备不在线
    r = env["client"].post("/api/v1/apps/uninstall/AABBCCDDEEFF/snake")
    assert r.status_code == 409


def _setup_fake_channel():
    class FakeChannel:
        connected = True

        def __init__(self):
            self.sent = []

        async def send_json(self, msg):
            self.sent.append(msg)
    return FakeChannel()


def test_uninstall_online_full_flow(env, monkeypatch):
    """端到端：登记 → 卸载下发指令 → 登记移除。"""
    _make_app(env["apps"], "flappy", "像素小鸟")
    _make_app(env["apps"], "snake", "贪吃蛇")
    env["client"].get(
        "/api/v1/apps/device/index.json?installed=flappy,snake&device=AABBCCDDEEFF")

    chan = _setup_fake_channel()
    import src.infrastructure.device_api as device_api
    monkeypatch.setattr(device_api, "get_device_registry", lambda: type(
        "R", (), {
            "resolve": lambda self, k: {"channel": chan}
            if k in ("AABBCCDDEEFF", "AA:BB:CC:DD:EE:FF") else None,
            "get_by_mac": lambda self, m: None,
        })())

    r = env["client"].post("/api/v1/apps/uninstall/AABBCCDDEEFF/flappy")
    assert r.status_code == 200
    assert chan.sent == [{"type": "instruct", "command_id": "uninstall_app", "data": "flappy"}]
    db = json.loads(device_store._INSTALLED_DB.read_text("utf-8"))
    assert db["AABBCCDDEEFF"]["apps"] == ["snake"]

    # 查询端点也同步反映
    q = env["client"].get("/api/v1/apps/installed/AA:BB:CC:DD:EE:FF").json()
    assert q["data"]["apps"] == ["snake"]


# ==================== 远程安装 ====================

def test_install_app_missing(env, monkeypatch):
    _sent_messages(monkeypatch, entry=None)
    assert env["client"].post("/api/v1/apps/install/AABBCCDDEEFF/nocode").status_code == 404


def test_install_unpublished_rejected(env, monkeypatch):
    _make_app(env["apps"], "snake", "贪吃蛇", published=False)
    _sent_messages(monkeypatch, entry=None)
    assert env["client"].post("/api/v1/apps/install/AABBCCDDEEFF/snake").status_code == 404


def test_install_device_flat_rejected(env, monkeypatch):
    _make_app(env["apps"], "ebook", "电子书", entry="books.lua",
              category="reader", device_flat=False)
    r = env["client"].post("/api/v1/apps/install/AABBCCDDEEFF/ebook")
    assert r.status_code == 400
    assert "多文件" in r.json()["detail"]


def test_install_offline_rejected(env, monkeypatch):
    _make_app(env["apps"], "snake", "贪吃蛇")
    _sent_messages(monkeypatch, entry=None)
    assert env["client"].post("/api/v1/apps/install/AABBCCDDEEFF/snake").status_code == 409


def test_install_online_full_flow(env, monkeypatch):
    """端到端：下发 install_app 指令 + 登记追加。"""
    _make_app(env["apps"], "flappy", "像素小鸟")
    _make_app(env["apps"], "snake", "贪吃蛇")
    env["client"].get(
        "/api/v1/apps/device/index.json?installed=flappy&device=AABBCCDDEEFF")

    chan = _setup_fake_channel()
    import src.infrastructure.device_api as device_api
    monkeypatch.setattr(device_api, "get_device_registry", lambda: type(
        "R", (), {
            "resolve": lambda self, k: {"channel": chan}
            if k in ("AABBCCDDEEFF", "AA:BB:CC:DD:EE:FF") else None,
            "get_by_mac": lambda self, m: None,
        })())

    r = env["client"].post("/api/v1/apps/install/AABBCCDDEEFF/snake")
    assert r.status_code == 200
    assert chan.sent == [{"type": "instruct", "command_id": "install_app", "data": "snake"}]
    db = json.loads(device_store._INSTALLED_DB.read_text("utf-8"))
    assert db["AABBCCDDEEFF"]["apps"] == ["flappy", "snake"]
