"""后台壁纸接口回归测试。

覆盖：
- 上传图片 → 落盘为 JPEG → 返回 /admin-wallpapers/xxx.jpg
- 超过大小 / 非图片 → 400
- 删除：只允许删自己目录下的随机名文件（挡路径穿越）
"""
import io

import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from src.infrastructure.routes import admin as admin_routes


@pytest_asyncio.fixture
async def client(tmp_path, monkeypatch):
    # 壁纸目录隔离到临时目录，别污染 data/
    monkeypatch.setattr(admin_routes, "ADMIN_WALLPAPER_DIR", tmp_path / "wp")
    monkeypatch.setattr(
        admin_routes, "OPLOG_FILE", str(tmp_path / "oplogs.json")
    )

    app = FastAPI()
    app.include_router(admin_routes.router)

    class _Admin:
        email = "admin@test.local"

    async def fake_admin():
        return _Admin()

    app.dependency_overrides[admin_routes.require_admin] = fake_admin
    return TestClient(app)


def _png_bytes(size=(400, 300), color=(20, 120, 200)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


def test_upload_and_delete(client, tmp_path):
    res = client.post(
        "/api/v1/admin/wallpaper",
        files={"file": ("bg.png", _png_bytes(), "image/png")},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["code"] == 0
    url = body["data"]["url"]
    assert url.startswith("/admin-wallpapers/")
    assert url.endswith(".jpg")

    saved = tmp_path / "wp" / url.rsplit("/", 1)[-1]
    assert saved.exists()
    # 统一转成 JPEG，前端不用关心原格式
    with Image.open(saved) as im:
        assert im.format == "JPEG"
        assert im.size == (400, 300)

    # 删除
    res = client.delete("/api/v1/admin/wallpaper", params={"url": url})
    assert res.status_code == 200, res.text
    assert not saved.exists()


def test_reject_non_image(client):
    res = client.post(
        "/api/v1/admin/wallpaper",
        files={"file": ("a.txt", b"not an image", "text/plain")},
    )
    assert res.status_code == 400


def test_reject_path_traversal(client):
    res = client.delete("/api/v1/admin/wallpaper", params={"url": "/admin-wallpapers/../../etc/passwd"})
    assert res.status_code == 400


def test_downscale_huge_image(client, tmp_path):
    res = client.post(
        "/api/v1/admin/wallpaper",
        files={"file": ("big.png", _png_bytes(size=(4000, 3000)), "image/png")},
    )
    assert res.status_code == 200, res.text
    name = res.json()["data"]["url"].rsplit("/", 1)[-1]
    with Image.open(tmp_path / "wp" / name) as im:
        assert max(im.size) <= admin_routes.ADMIN_WALLPAPER_MAX_SIDE


def test_reject_oversize(client):
    payload = b"x" * (admin_routes.ADMIN_WALLPAPER_MAX_BYTES + 1)
    res = client.post(
        "/api/v1/admin/wallpaper",
        files={"file": ("big.jpg", payload, "image/jpeg")},
    )
    assert res.status_code == 400
