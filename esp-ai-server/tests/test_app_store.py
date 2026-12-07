"""应用商店（Lua APP）路由测试

覆盖：
- 空目录 catalog
- 上传合法 zip 后 manifest/文件/图标可读
- 未上架不出现在公开商店，上架后出现
- zip slip（../、绝对路径）被拒绝
- 非法 manifest 被拒绝
- 未上架 APP 资源不可读、路径穿越被拒绝
- 重复上传保留原上架状态
"""
from __future__ import annotations

import io
import json
import zipfile

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.infrastructure.routes import app_store


def _make_zip(files: dict[str, bytes]) -> bytes:
    """构建内存 zip 包。"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


def _manifest(**overrides) -> dict:
    m = {
        "schema": 1,
        "id": "snake",
        "title": "贪吃蛇",
        "version": "1.2.0",
        "category": "game",
        "entry": "main.lua",
        "icon": "icon.png",
        "author": "tester",
        "desc": "经典贪吃蛇",
        "min_fw": "1.0.0",
        "permissions": ["lcd", "keys"],
    }
    m.update(overrides)
    return m


def _app_zip(manifest: dict | None = None, extra: dict[str, bytes] | None = None) -> bytes:
    files = {
        "manifest.json": json.dumps(manifest or _manifest(), ensure_ascii=False).encode("utf-8"),
        "main.lua": b"print('snake')",
        "icon.png": _PNG,
    }
    files.update(extra or {})
    return _make_zip(files)


@pytest.fixture
def apps_dir(tmp_path, monkeypatch):
    d = tmp_path / "apps"
    d.mkdir()
    monkeypatch.setattr(app_store, "APP_STORE_DIR", d)
    return d


@pytest.fixture
def client(apps_dir):
    app = FastAPI()
    app.include_router(app_store.router)

    async def fake_admin():
        return object()

    app.dependency_overrides[app_store.require_admin] = fake_admin
    return TestClient(app)


def _upload(client: TestClient, data: bytes):
    return client.post(
        "/api/v1/admin/apps/upload",
        files={"file": ("app.zip", data, "application/zip")},
    )


class TestCatalog:
    def test_empty_catalog(self, client):
        res = client.get("/api/v1/apps/store")
        assert res.status_code == 200
        assert res.json() == {"items": []}


class TestUploadAndStore:
    def test_upload_then_manifest_files_icon(self, client):
        res = _upload(client, _app_zip())
        assert res.status_code == 200
        body = res.json()
        assert body == {"id": "snake", "published": False}

        manifest = client.get("/api/v1/apps/snake/manifest").json()
        assert manifest["id"] == "snake"
        assert manifest["title"] == "贪吃蛇"
        names = {f["name"] for f in manifest["files"]}
        assert {"manifest.json", "main.lua", "icon.png"} <= names
        assert manifest["size"] > 0

        icon = client.get("/api/v1/apps/snake/icon")
        assert icon.status_code == 200
        assert icon.headers["content-type"] == "image/png"

    def test_unpublished_not_in_store_then_publish(self, client):
        assert _upload(client, _app_zip()).status_code == 200

        # 未上架：公开商店为空
        assert client.get("/api/v1/apps/store").json() == {"items": []}
        # 未上架：资源文件不可读
        assert client.get("/api/v1/apps/snake/files/main.lua").status_code == 404
        # 管理端可见（含 store_meta）
        admin_items = client.get("/api/v1/admin/apps").json()["items"]
        assert len(admin_items) == 1
        assert admin_items[0]["store_meta"]["published"] is False

        # 上架
        res = client.put("/api/v1/admin/apps/snake", json={"published": True, "featured": True})
        assert res.status_code == 200
        assert res.json()["store_meta"]["published"] is True

        items = client.get("/api/v1/apps/store").json()["items"]
        assert len(items) == 1
        assert items[0]["id"] == "snake"
        assert items[0]["featured"] is True
        assert items[0]["icon_url"] == "/api/v1/apps/snake/icon"

        # 上架后资源可读
        f = client.get("/api/v1/apps/snake/files/main.lua")
        assert f.status_code == 200
        assert f.content == b"print('snake')"

        # 内部元数据不对外
        assert client.get("/api/v1/apps/snake/files/store_meta.json").status_code == 404

    def test_reupload_preserves_published(self, client):
        assert _upload(client, _app_zip()).status_code == 200
        client.put("/api/v1/admin/apps/snake", json={"published": True})

        new_zip = _app_zip(_manifest(version="1.3.0"))
        res = _upload(client, new_zip)
        assert res.status_code == 200
        assert res.json()["published"] is True

        items = client.get("/api/v1/apps/store").json()["items"]
        assert items[0]["version"] == "1.3.0"

    def test_delete_app(self, client):
        assert _upload(client, _app_zip()).status_code == 200
        res = client.delete("/api/v1/admin/apps/snake")
        assert res.status_code == 200
        assert client.get("/api/v1/apps/snake/manifest").status_code == 404


class TestZipSecurity:
    def test_zip_slip_rejected(self, client):
        data = _app_zip(extra={"../evil.txt": b"pwned"})
        res = _upload(client, data)
        assert res.status_code == 400
        # 不应安装出任何 APP
        assert client.get("/api/v1/apps/store").json() == {"items": []}
        assert client.get("/api/v1/apps/snake/manifest").status_code == 404

    def test_absolute_path_rejected(self, client):
        data = _app_zip(extra={"/tmp/evil.txt": b"pwned"})
        res = _upload(client, data)
        assert res.status_code == 400

    def test_too_many_files_rejected(self, client):
        extra = {f"f{i}.lua": b"x=1" for i in range(app_store.MAX_FILES + 1)}
        data = _app_zip(extra=extra)
        res = _upload(client, data)
        assert res.status_code == 400

    def test_invalid_manifest_rejected(self, client):
        # 非法分类
        bad_cat = _app_zip(_manifest(category="hack"))
        assert _upload(client, bad_cat).status_code == 400

        # entry 指向不存在的文件
        bad_entry = _app_zip(_manifest(entry="missing.lua"))
        assert _upload(client, bad_entry).status_code == 400

        # 非法 id
        bad_id = _app_zip(_manifest(id="Snake-App"))
        assert _upload(client, bad_id).status_code == 400

        # 缺 manifest.json
        no_manifest = _make_zip({"main.lua": b"x=1"})
        assert _upload(client, no_manifest).status_code == 400

    def test_safe_join_blocks_traversal(self, apps_dir):
        app_dir = apps_dir / "snake"
        app_dir.mkdir()
        assert app_store._safe_join(app_dir, "../secret.txt") is None
        assert app_store._safe_join(app_dir, "ok/main.lua") is not None
