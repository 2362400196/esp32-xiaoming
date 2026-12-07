"""用户控制台背景壁纸接口测试

覆盖：
- 设置读写：白名单过滤、数值收敛、每个用户互相隔离
- 上传：落盘为 JPEG、超大图缩到 2560、非图片/超限拒绝
- 删除：只能删自己目录下的文件（跨用户 403、路径穿越 400）
- 外链地址写不进去（防止被塞 javascript:/https:// 到 CSS background-image）
"""
import io
from contextlib import asynccontextmanager

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from src.infrastructure.db.base import Base
from src.infrastructure.routes import user_ui


class _User:
    def __init__(self, uid):
        self.id = uid
        self.email = f"{uid}@test.local"
        self.role = "user"


@pytest.fixture
def client(tmp_path, monkeypatch):
    """内存 SQLite + 绕过鉴权（用 header 指定当前用户，方便测隔离）"""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    ready = {"done": False}

    @asynccontextmanager
    async def fake_ctx():
        # 引擎在 TestClient 自己的事件循环里第一次用到时才建表，
        # 避免 aiosqlite 跨事件循环使用同一连接
        if not ready["done"]:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            ready["done"] = True
        async with factory() as s:
            try:
                yield s
                await s.commit()
            except Exception:
                await s.rollback()
                raise

    monkeypatch.setattr(user_ui, "get_session_ctx", fake_ctx)
    monkeypatch.setattr(user_ui, "UI_WALLPAPER_DIR", tmp_path / "uiwp")

    app = FastAPI()
    app.include_router(user_ui.router)

    async def fake_user(request: Request):
        return _User(request.headers.get("x-test-uid", "u1"))

    app.dependency_overrides[user_ui.get_current_user] = fake_user
    return TestClient(app)


def _png(size=(400, 300), color=(20, 120, 200)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


def _h(uid="u1"):
    return {"x-test-uid": uid}


# ────────────────────────── 设置读写 ──────────────────────────

def test_defaults(client):
    res = client.get("/api/v1/user/ui-settings", headers=_h())
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert data["ui_wallpaper"] == ""
    assert data["ui_wallpaper_opacity"] == "35"


def test_save_and_isolated_per_user(client):
    res = client.put("/api/v1/user/ui-settings",
                     json={"ui_wallpaper_opacity": "70"},
                     headers=_h("u1"))
    assert res.status_code == 200, res.text
    assert res.json()["data"]["ui_wallpaper_opacity"] == "70"

    # 同一个用户再读，值还在
    assert client.get("/api/v1/user/ui-settings", headers=_h("u1")).json()["data"]["ui_wallpaper_opacity"] == "70"
    # 另一个用户不受影响
    assert client.get("/api/v1/user/ui-settings", headers=_h("u2")).json()["data"]["ui_wallpaper_opacity"] == "35"


def test_normalize_clamps_and_blocks_foreign_url(client):
    res = client.put("/api/v1/user/ui-settings",
                     json={"ui_wallpaper": "https://evil.example/a.jpg",
                           "ui_wallpaper_opacity": "999",
                           "ui_wallpaper_blur": "-3",
                           "site_name": "不该被写进去"},
                     headers=_h())
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    # 外链被清空（CSS background-image 里塞 javascript:/外链都不允许）
    assert data["ui_wallpaper"] == ""
    assert data["ui_wallpaper_opacity"] == "100"
    assert data["ui_wallpaper_blur"] == "0"
    # 别的模块的字段不会串进来
    assert "site_name" not in data


def test_partial_save_keeps_other_fields(client):
    client.put("/api/v1/user/ui-settings",
               json={"ui_wallpaper_opacity": "60", "ui_wallpaper_blur": "8"}, headers=_h())
    res = client.put("/api/v1/user/ui-settings",
                     json={"ui_wallpaper_opacity": "20"}, headers=_h())
    data = res.json()["data"]
    assert data["ui_wallpaper_opacity"] == "20"
    assert data["ui_wallpaper_blur"] == "8"      # 没传的字段保持原值


# ────────────────────────── 上传 / 删除 ──────────────────────────

def test_upload_and_delete(client, tmp_path):
    res = client.post("/api/v1/user/ui-wallpaper",
                      files={"file": ("bg.png", _png(), "image/png")},
                      headers=_h("u1"))
    assert res.status_code == 200, res.text
    body = res.json()
    url = body["data"]["url"]
    # 地址里必须带自己的 user_id
    assert url.startswith("/ui-wallpapers/u1/")
    assert url.endswith(".jpg")

    saved = tmp_path / "uiwp" / "u1" / url.rsplit("/", 1)[-1]
    assert saved.exists()
    with Image.open(saved) as im:
        assert im.format == "JPEG"
        assert im.size == (400, 300)

    res = client.delete("/api/v1/user/ui-wallpaper", params={"url": url}, headers=_h("u1"))
    assert res.status_code == 200, res.text
    assert not saved.exists()


def test_cannot_delete_other_users_wallpaper(client):
    res = client.post("/api/v1/user/ui-wallpaper",
                      files={"file": ("bg.png", _png(), "image/png")},
                      headers=_h("u1"))
    url = res.json()["data"]["url"]
    # u2 拿着 u1 的地址也删不掉
    res = client.delete("/api/v1/user/ui-wallpaper", params={"url": url}, headers=_h("u2"))
    assert res.status_code == 403


def test_delete_rejects_traversal(client):
    res = client.delete("/api/v1/user/ui-wallpaper",
                        params={"url": "/ui-wallpapers/u1/../../etc/passwd"},
                        headers=_h("u1"))
    assert res.status_code == 400


def test_reject_non_image(client):
    res = client.post("/api/v1/user/ui-wallpaper",
                      files={"file": ("a.txt", b"not an image", "text/plain")},
                      headers=_h())
    assert res.status_code == 400


def test_reject_oversize(client):
    payload = b"x" * (user_ui.UI_WALLPAPER_MAX_BYTES + 1)
    res = client.post("/api/v1/user/ui-wallpaper",
                      files={"file": ("big.jpg", payload, "image/jpeg")},
                      headers=_h())
    assert res.status_code == 400


def test_downscale_huge_image(client, tmp_path):
    res = client.post("/api/v1/user/ui-wallpaper",
                      files={"file": ("big.png", _png(size=(4000, 3000)), "image/png")},
                      headers=_h())
    assert res.status_code == 200, res.text
    name = res.json()["data"]["url"].rsplit("/", 1)[-1]
    with Image.open(tmp_path / "uiwp" / "u1" / name) as im:
        assert max(im.size) <= user_ui.UI_WALLPAPER_MAX_SIDE
