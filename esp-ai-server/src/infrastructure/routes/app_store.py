"""Lua APP 应用商店路由

与插件市场（marketplace.py）是两套独立体系：
- 插件市场管理服务端 Python 插件
- 本模块管理可安装到设备的 Lua APP（一个 APP 一个目录）

存储约定：
  ``APP_STORE_DIR / <app_id> / manifest.json``   manifest 与全部资源文件
  ``APP_STORE_DIR / <app_id> / store_meta.json`` 上架/推荐等运营元数据

manifest.json 字段约定：
  {
    "schema": 1,
    "id": "snake",              # [a-z0-9_]{1,32}
    "title": "贪吃蛇",
    "version": "1.2.0",
    "category": "game",         # game/tool/reader/other
    "entry": "main.lua",
    "icon": "icon.png",         # 可选
    "author": "xxx",
    "desc": "一句话简介",
    "min_fw": "1.0.0",
    "permissions": ["lcd", "keys", "storage"]
  }

公开接口只暴露 published=true 的 APP；管理接口沿用 admin 鉴权（require_admin）。
"""
from __future__ import annotations

import io
import json
import mimetypes
import re
import shutil
import time
import uuid
import zipfile
from pathlib import Path, PurePosixPath
from typing import Optional

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

from src.infrastructure.logging import get_logger
from src.infrastructure.security_jwt import require_admin

logger = get_logger(__name__)

router = APIRouter(tags=["app-store"])

# 存储根目录：esp-ai-server/data/apps（routes -> infrastructure -> src -> esp-ai-server）
APP_STORE_DIR = Path(__file__).resolve().parents[3] / "data" / "apps"

# 上传校验限额
MAX_UNCOMPRESSED_SIZE = 20 * 1024 * 1024  # 解压后总大小上限 20MB
MAX_FILES = 100                           # 文件数上限
MAX_UPLOAD_SIZE = 50 * 1024 * 1024        # 原始 zip 大小上限 50MB

# APP id 合法字符：小写字母/数字/下划线
_APP_ID_RE = re.compile(r"^[a-z0-9_]{1,32}$")
# 合法分类
APP_CATEGORIES = {"game", "tool", "reader", "other"}

# 脚本形态：
#   app    — 带界面的应用（默认）：有 lvgl 绘制/交互，进商店，装后在桌面出图标
#   script — 无界面的能力脚本：只是执行动作（设音量/读 IP/组合指令），
#            在商店里单独归到「能力」分组，更适合被 Agent / 语音调用
# 只影响展示与归类，不影响安装链路（两类都能装到设备）。
APP_KINDS = {"app", "script"}

# 图标响应 Content-Type 白名单（拒绝 svg/html，防存储型 XSS）
_ICON_MIME_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}

_META_FILENAME = "store_meta.json"


def ensure_apps_dir() -> None:
    """确保 APP 存储根目录存在（幂等）。"""
    APP_STORE_DIR.mkdir(parents=True, exist_ok=True)



# ==================== 文件系统辅助 ====================

def _now_ts() -> int:
    return int(time.time())


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _read_manifest(app_dir: Path) -> Optional[dict]:
    """读取 APP 的 manifest.json（不存在/非法返回 None）。"""
    data = _read_json(app_dir / "manifest.json", None)
    return data if isinstance(data, dict) else None


def _read_meta(app_dir: Path) -> dict:
    """读取 store_meta.json，缺省视为未上架。"""
    raw = _read_json(app_dir / _META_FILENAME, {})
    if not isinstance(raw, dict):
        raw = {}
    return {
        "published": bool(raw.get("published", False)),
        "featured": bool(raw.get("featured", False)),
        "builtin": bool(raw.get("builtin", False)),
        "created_at": int(raw.get("created_at") or 0),
        "updated_at": int(raw.get("updated_at") or 0),
    }


def _write_meta(app_dir: Path, meta: dict) -> None:
    (app_dir / _META_FILENAME).write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _normalize_rel_path(name: str) -> str:
    """规范化相对路径：统一正斜杠，拒绝绝对路径与 ..（防目录穿越 / zip slip）。"""
    rel = str(name or "").replace("\\", "/").strip()
    if not rel:
        raise ValueError("文件名为空")
    if rel.startswith("/") or re.match(r"^[A-Za-z]:", rel):
        raise ValueError(f"不允许绝对路径: {name}")
    parts = PurePosixPath(rel).parts
    if any(p == ".." for p in parts):
        raise ValueError(f"不允许路径穿越: {name}")
    cleaned = PurePosixPath(*[p for p in parts if p not in ("", ".")]).as_posix()
    if not cleaned or cleaned == ".":
        raise ValueError(f"非法文件路径: {name}")
    return cleaned


def _safe_join(base: Path, rel: str) -> Optional[Path]:
    """把相对路径拼到 base 下，解析后必须仍在 base 内；非法返回 None。"""
    try:
        cleaned = _normalize_rel_path(rel)
    except ValueError:
        return None
    base_resolved = base.resolve()
    target = (base_resolved / cleaned).resolve()
    if target != base_resolved and base_resolved not in target.parents:
        return None
    return target


def _dir_files(app_dir: Path) -> tuple[list[dict], int]:
    """递归列出 APP 目录内文件（排除运营元数据），name 为相对路径（正斜杠）。"""
    files: list[dict] = []
    total = 0
    for p in sorted(app_dir.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(app_dir).as_posix()
        if rel == _META_FILENAME:
            continue
        size = p.stat().st_size
        files.append({"name": rel, "size": size})
        total += size
    return files, total


def _valid_app_id(app_id: str) -> bool:
    return bool(_APP_ID_RE.match(str(app_id or "")))


def _require_app(app_id: str) -> Path:
    """校验 app_id 并返回目录；不存在则 404。"""
    if not _valid_app_id(app_id):
        raise HTTPException(status_code=404, detail="APP 不存在")
    app_dir = APP_STORE_DIR / app_id
    if not app_dir.is_dir():
        raise HTTPException(status_code=404, detail="APP 不存在")
    return app_dir


def _media_type(path: Path) -> str:
    mime, _ = mimetypes.guess_type(str(path))
    return mime or "application/octet-stream"


def _icon_url(app_id: str, app_dir: Path, manifest: dict) -> str:
    icon = str(manifest.get("icon") or "").strip()
    if not icon:
        return ""
    icon_path = _safe_join(app_dir, icon)
    if icon_path is None or not icon_path.is_file():
        return ""
    return f"/api/v1/apps/{app_id}/icon"


def _app_kind(manifest: dict) -> str:
    """脚本形态（app/script）。缺省或非法值一律当 app，保持历史行为。"""
    kind = str(manifest.get("kind") or "").strip().lower()
    return kind if kind in APP_KINDS else "app"


def _manifest_item(app_id: str, app_dir: Path, manifest: dict, meta: dict) -> dict:
    """公开商店列表项。"""
    _files, total = _dir_files(app_dir)
    return {
        "id": app_id,
        "title": str(manifest.get("title") or app_id),
        "version": str(manifest.get("version") or ""),
        "kind": _app_kind(manifest),
        "category": str(manifest.get("category") or "other"),
        "desc": str(manifest.get("desc") or ""),
        "author": str(manifest.get("author") or ""),
        "size": total,
        "featured": bool(meta.get("featured", False)),
        "icon_url": _icon_url(app_id, app_dir, manifest),
        "updated_at": int(meta.get("updated_at") or 0),
    }


# ==================== 公开接口 ====================

@router.get("/api/v1/apps/store")
async def list_store_apps():
    """已上架 APP 列表（按推荐、名称排序）。"""
    ensure_apps_dir()
    items = []
    for app_dir in sorted(APP_STORE_DIR.iterdir()):
        if not app_dir.is_dir() or app_dir.name.startswith("."):
            continue
        manifest = _read_manifest(app_dir)
        if manifest is None:
            continue
        meta = _read_meta(app_dir)
        if not meta["published"]:
            continue
        items.append(_manifest_item(app_dir.name, app_dir, manifest, meta))
    items.sort(key=lambda x: (0 if x["featured"] else 1, x["title"].lower()))
    return {"items": items}


@router.get("/api/v1/apps/{app_id}/manifest")
async def get_app_manifest(app_id: str):
    """APP 清单 + 文件列表与总大小。"""
    app_dir = _require_app(app_id)
    manifest = _read_manifest(app_dir)
    if manifest is None:
        raise HTTPException(status_code=404, detail="APP 清单不存在")
    files, total = _dir_files(app_dir)
    data = dict(manifest)
    data["size"] = total
    data["files"] = files
    return data


@router.get("/api/v1/apps/{app_id}/icon")
async def get_app_icon(app_id: str):
    """返回 APP 图标文件（未配置/不存在返回 404）。"""
    app_dir = _require_app(app_id)
    manifest = _read_manifest(app_dir)
    if manifest is None:
        raise HTTPException(status_code=404, detail="APP 清单不存在")
    icon = str(manifest.get("icon") or "").strip()
    icon_path = _safe_join(app_dir, icon) if icon else None
    if icon_path is None or not icon_path.is_file():
        raise HTTPException(status_code=404, detail="图标文件不存在")
    media_type = _ICON_MIME_TYPES.get(icon_path.suffix.lower())
    if media_type is None:
        raise HTTPException(status_code=404, detail="不支持的图标类型")
    return FileResponse(
        path=str(icon_path),
        media_type=media_type,
        headers={
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        },
    )


@router.get("/api/v1/apps/{app_id}/files/{file_path:path}")
async def get_app_file(app_id: str, file_path: str):
    """返回 APP 目录内资源文件（仅已上架 APP，防目录穿越）。"""
    app_dir = _require_app(app_id)
    if not _read_meta(app_dir)["published"]:
        raise HTTPException(status_code=404, detail="APP 不存在")
    if file_path == _META_FILENAME:
        raise HTTPException(status_code=404, detail="文件不存在")
    target = _safe_join(app_dir, file_path)
    if target is None or not target.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")
    return FileResponse(
        path=str(target),
        media_type=_media_type(target),
        headers={"X-Content-Type-Options": "nosniff"},
    )


# ==================== 管理接口 ====================

class AppMetaUpdateReq(BaseModel):
    published: bool | None = None
    featured: bool | None = None


@router.get("/api/v1/admin/apps")
async def admin_list_apps(_: object = Depends(require_admin)):
    """全部 APP（含未上架），附带 store_meta。"""
    ensure_apps_dir()
    items = []
    for app_dir in sorted(APP_STORE_DIR.iterdir()):
        if not app_dir.is_dir() or app_dir.name.startswith("."):
            continue
        manifest = _read_manifest(app_dir)
        if manifest is None:
            continue
        meta = _read_meta(app_dir)
        item = _manifest_item(app_dir.name, app_dir, manifest, meta)
        item["store_meta"] = meta
        items.append(item)
    return {"items": items}


def _validate_manifest(manifest: dict, names: set[str]) -> str:
    """校验 manifest 并返回 app_id，非法时抛 ValueError。"""
    app_id = str(manifest.get("id") or "").strip()
    if not _APP_ID_RE.match(app_id):
        raise ValueError("manifest.id 非法（仅允许小写字母/数字/下划线，长度 1-32）")

    title = str(manifest.get("title") or "").strip()
    if not title:
        raise ValueError("manifest.json 缺少 title 字段")

    version = str(manifest.get("version") or "").strip()
    if not version:
        raise ValueError("manifest.json 缺少 version 字段")

    category = str(manifest.get("category") or "").strip()
    if category not in APP_CATEGORIES:
        raise ValueError(f"manifest.category 非法: {category}（可选 game/tool/reader/other）")

    kind = manifest.get("kind")
    if kind is not None and str(kind).strip().lower() not in APP_KINDS:
        raise ValueError(f"manifest.kind 非法: {kind}（可选 app/script）")

    entry_raw = str(manifest.get("entry") or "").strip()
    if not entry_raw:
        raise ValueError("manifest.json 缺少 entry 字段")
    entry = _normalize_rel_path(entry_raw)
    if entry not in names:
        raise ValueError(f"manifest.entry 指向的文件不存在: {entry_raw}")

    icon = str(manifest.get("icon") or "").strip()
    if icon:
        _normalize_rel_path(icon)  # 路径非法直接拒绝

    permissions = manifest.get("permissions")
    if permissions is not None and not isinstance(permissions, list):
        raise ValueError("permissions 必须是数组")

    return app_id


def _read_zip_members(zf: zipfile.ZipFile, names: list[str]) -> None:
    """校验 zip 成员路径与大小（防 zip slip / zip 炸弹）。"""
    total = 0
    count = 0
    for name in names:
        if name.endswith("/"):
            continue
        _normalize_rel_path(name)
        count += 1
        if count > MAX_FILES:
            raise ValueError(f"zip 内文件数超过上限（{MAX_FILES} 个）")
        info = zf.getinfo(name)
        total += info.file_size
        if total > MAX_UNCOMPRESSED_SIZE:
            raise ValueError(
                f"zip 解压后总大小超过上限（{MAX_UNCOMPRESSED_SIZE // 1024 // 1024}MB）"
            )


def _install_app_zip(zip_bytes: bytes) -> tuple[str, bool]:
    """解压并安装 APP 到 data/apps/<id>，返回 (app_id, published)。

    以临时目录解压、校验通过后再替换目标目录；已存在则覆盖并保留上架状态。
    """
    ensure_apps_dir()
    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except zipfile.BadZipFile as e:
        raise ValueError(f"无效的 zip 文件: {e}")

    with zf:
        names = zf.namelist()
        _read_zip_members(zf, names)
        file_names = {n for n in names if not n.endswith("/")}

        if "manifest.json" not in file_names:
            raise ValueError("zip 根目录缺少 manifest.json")

        try:
            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        except Exception as e:
            raise ValueError(f"manifest.json 解析失败: {e}")
        if not isinstance(manifest, dict):
            raise ValueError("manifest.json 必须是 JSON 对象")

        app_id = _validate_manifest(manifest, file_names)

        tmp_dir = APP_STORE_DIR / f".upload-{uuid.uuid4().hex}"
        tmp_dir.mkdir(parents=True, exist_ok=False)
        try:
            for name in file_names:
                rel = _normalize_rel_path(name)
                dest = _safe_join(tmp_dir, rel)
                if dest is None:
                    raise ValueError(f"非法文件路径: {name}")
                dest.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(name) as src:
                    dest.write_bytes(src.read())

            if not (tmp_dir / manifest["entry"].replace("\\", "/")).is_file():
                raise ValueError("manifest.entry 指向的文件不存在")
        except Exception:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise

    target = APP_STORE_DIR / app_id
    old_meta = _read_meta(target) if target.is_dir() else None
    backup: Path | None = None
    try:
        if target.is_dir():
            backup = APP_STORE_DIR / f".old-{app_id}-{uuid.uuid4().hex}"
            target.rename(backup)
        tmp_dir.rename(target)
    except Exception:
        # 替换失败：恢复旧目录
        if backup is not None and not target.exists():
            backup.rename(target)
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise

    if backup is not None:
        shutil.rmtree(backup, ignore_errors=True)

    now = _now_ts()
    meta = {
        "published": bool(old_meta.get("published")) if old_meta else False,
        "featured": bool(old_meta.get("featured")) if old_meta else False,
        "created_at": int(old_meta.get("created_at") or now) if old_meta else now,
        "updated_at": now,
    }
    _write_meta(target, meta)

    logger.info(f"[AppStore] APP 已安装: id={app_id} published={meta['published']}")
    return app_id, meta["published"]


@router.post("/api/v1/admin/apps/upload")
async def admin_upload_app(
    file: UploadFile = File(...),
    _: object = Depends(require_admin),
):
    """上传 APP zip 包（需 admin 鉴权）。"""
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="上传文件为空")
    if len(data) > MAX_UPLOAD_SIZE:
        raise HTTPException(
            status_code=400,
            detail=f"文件过大，最大支持 {MAX_UPLOAD_SIZE // 1024 // 1024}MB",
        )
    try:
        app_id, published = _install_app_zip(data)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    _sync_script_tools()
    return {"id": app_id, "published": published}


@router.put("/api/v1/admin/apps/{app_id}")
async def admin_update_app(
    app_id: str,
    body: AppMetaUpdateReq,
    _: object = Depends(require_admin),
):
    """更新 APP 运营元数据（上架/推荐）。"""
    app_dir = _require_app(app_id)
    meta = _read_meta(app_dir)
    if body.published is not None:
        meta["published"] = bool(body.published)
    if body.featured is not None:
        meta["featured"] = bool(body.featured)
    meta["updated_at"] = _now_ts()
    _write_meta(app_dir, meta)
    return {"id": app_id, "store_meta": meta}


@router.delete("/api/v1/admin/apps/{app_id}")
async def admin_delete_app(app_id: str, _: object = Depends(require_admin)):
    """删除 APP 目录。"""
    app_dir = _require_app(app_id)
    shutil.rmtree(app_dir)
    logger.info(f"[AppStore] APP 已删除: id={app_id}")
    _sync_script_tools()
    return {"id": app_id, "deleted": True}


def _sync_script_tools() -> None:
    """APP 增删后重建 Agent 可挂的脚本工具（失败不影响接口返回）。"""
    try:
        from src.use_cases.lua_scripts import reload_script_tools

        reload_script_tools()
    except Exception as e:  # pragma: no cover
        logger.warning(f"[AppStore] 重建脚本工具失败: {e}")


__all__ = [
    "router",
    "APP_STORE_DIR",
    "ensure_apps_dir",
    "_install_app_zip",
    "_validate_manifest",
    "_normalize_rel_path",
]
