"""Lua 脚本在线开发路由（开发者页 · Lua 脚本 Tab）

与 app_store.py 共用 data/apps/<app_id>/ 存储与 store_meta.json 上架元数据：
- 保存/新建  : 直接写 manifest.json + <id>.lua + store_meta.json
- 发布/下架  : store_meta.published 开关（上架后出现在应用商店，所有设备可装）
- 在线运行   : 复用 /api/v1/lua_trigger/run（execute_lua 指令 + lua_result 回传）

与插件市场（服务端 Python 插件）无关；featured（游戏菜单/商店等系统入口）与
builtin（电子书、平衡球等系统内置应用，随商店分发）的 APP 不可经此通道
查看/编辑/删除——这里只出现用户自己开发的脚本（每用户的脚本互不干扰）。
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from src.infrastructure.logging import get_logger
# 开发者通道只要求登录（不要求 admin 角色）：产品定位是「每个用户都可以
# 开发、发布自己的脚本」，用户自己的内容之间互不影响（builtin/featured
# 的系统应用另有内容级保护）。
from src.infrastructure.security_jwt import get_current_user
from src.infrastructure.routes.app_store import (
    APP_STORE_DIR,
    APP_CATEGORIES,
    _APP_ID_RE,
    _dir_files,
    _read_manifest,
    _read_meta,
    _write_meta,
    _app_kind,
    APP_KINDS,
    ensure_apps_dir,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/api/v1/lua/dev", tags=["lua-dev"])

_ENTRY_MAX_CHARS = 256 * 1024  # 单脚本上限 256KB（设备 SPIFFS/SD 均绰绰有余）


def _require_editable_app(app_id: str) -> Path:
    """校验 app 存在、可经开发者通道编辑（featured/builtin 系统内置除外）。"""
    if not _APP_ID_RE.match(app_id):
        raise HTTPException(status_code=400, detail="非法的脚本 ID")
    app_dir = APP_STORE_DIR / app_id
    if not app_dir.is_dir():
        raise HTTPException(status_code=404, detail="脚本不存在")
    meta = _read_meta(app_dir)
    if meta.get("featured"):
        raise HTTPException(status_code=403, detail="系统内置入口不可在此编辑")
    if meta.get("builtin"):
        raise HTTPException(status_code=403, detail="系统内置应用不可在此编辑，请通过应用商店分发")
    manifest = _read_manifest(app_dir)
    if manifest is None:
        raise HTTPException(status_code=404, detail="APP 清单不存在")
    return app_dir


def _entry_path(app_dir: Path, manifest: dict) -> Path:
    entry = str(manifest.get("entry") or "").strip().replace("\\", "/")
    if not entry or entry.startswith("/"):
        raise HTTPException(status_code=400, detail="manifest.entry 配置异常")
    path = app_dir / entry
    if path.parent != app_dir or not path.is_file():
        raise HTTPException(status_code=400, detail="入口脚本文件不存在")
    return path


def _item(app_id: str, app_dir: Path, manifest: dict, meta: dict) -> dict:
    _files, total = _dir_files(app_dir)
    return {
        "id": app_id,
        "name": str(manifest.get("title") or app_id),
        "version": str(manifest.get("version") or "1.0.0"),
        "kind": _app_kind(manifest),
        "desc": str(manifest.get("desc") or ""),
        "category": str(manifest.get("category") or "other"),
        "entry": str(manifest.get("entry") or ""),
        # device_flat=false = 多文件设备应用（如电子书），入口是常驻循环，
        # execute_lua 等脚本结束才回传 → 在线运行必然超时，只能装到设备用
        "device_flat": bool(manifest.get("device_flat", True)),
        "published": bool(meta.get("published", False)),
        "size": total,
        "updated_at": int(meta.get("updated_at") or 0),
    }


# ==================== 脚本列表 / 详情 ====================

@router.get("/scripts")
async def list_scripts(_: object = Depends(get_current_user)):
    """用户自己的 Lua 脚本列表（排除 featured 系统入口与 builtin 系统内置应用）。"""
    ensure_apps_dir()
    items = []
    for app_dir in sorted(APP_STORE_DIR.iterdir()):
        if not app_dir.is_dir() or app_dir.name.startswith("."):
            continue
        manifest = _read_manifest(app_dir)
        if manifest is None:
            continue
        meta = _read_meta(app_dir)
        if meta.get("featured") or meta.get("builtin"):
            continue
        items.append(_item(app_dir.name, app_dir, manifest, meta))
    items.sort(key=lambda x: (-x["updated_at"], x["id"]))
    return {"items": items}


@router.get("/scripts/{app_id}")
async def get_script(app_id: str, _: object = Depends(get_current_user)):
    """脚本详情（含入口 Lua 源码）。"""
    app_dir = _require_editable_app(app_id)
    manifest = _read_manifest(app_dir)
    meta = _read_meta(app_dir)
    entry = _entry_path(app_dir, manifest)
    try:
        code = entry.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="入口脚本不是 UTF-8 文本")
    data = _item(app_id, app_dir, manifest, meta)
    data["code"] = code
    return data


# ==================== 新建 / 保存 ====================

class ScriptCreateReq(BaseModel):
    id: str = Field(default="", description="脚本 ID（小写字母/数字/下划线，1-32）；留空自动生成")
    name: str = Field(..., min_length=1, max_length=48)
    desc: str = Field(default="", max_length=120)
    category: str = Field(default="other")
    kind: str = Field(default="app", description="app=带界面的应用，script=无界面能力脚本")
    code: str = Field(default="", max_length=_ENTRY_MAX_CHARS)


class ScriptUpdateReq(BaseModel):
    """code/name/desc/kind/published 均可选，传了才更新。"""
    name: str | None = Field(default=None, min_length=1, max_length=48)
    desc: str | None = Field(default=None, max_length=120)
    category: str | None = None
    kind: str | None = None
    code: str | None = Field(default=None, max_length=_ENTRY_MAX_CHARS)
    published: bool | None = None


def _check_category(category: str) -> None:
    if category not in APP_CATEGORIES:
        raise HTTPException(400, f"非法分类（可选: {', '.join(sorted(APP_CATEGORIES))}）")


def _check_kind(kind: str) -> None:
    if kind not in APP_KINDS:
        raise HTTPException(400, f"非法脚本类型（可选: {', '.join(sorted(APP_KINDS))}）")


def _sync_script_tools() -> None:
    """脚本增删改后重建 Agent 可用的脚本工具（失败不影响接口返回）。"""
    try:
        from src.use_cases.lua_scripts import reload_script_tools

        reload_script_tools()
    except Exception as e:  # pragma: no cover
        logger.warning(f"[LuaDev] 重建脚本工具失败: {e}")


def _write_manifest(app_dir: Path, app_id: str, name: str, desc: str, category: str,
                    old: dict | None, version: str | None = None,
                    kind: str | None = None) -> None:
    manifest = {
        "schema": 1,
        "id": app_id,
        "title": name,
        "version": version or (old.get("version") if old else None) or "1.0.0",
        # app=带界面的应用，script=无界面能力脚本（商店里单独归到「能力」）
        "kind": kind or (old.get("kind") if old else None) or "app",
        "category": category,
        "entry": f"{app_id}.lua",
        "author": (old.get("author") if old else None) or "developer",
        "desc": desc,
        "permissions": ["lcd", "keys", "storage"],
    }
    (app_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")


@router.post("/scripts")
async def create_script(req: ScriptCreateReq, _: object = Depends(get_current_user)):
    """新建 Lua 脚本 APP（默认未上架；ID 留空则自动生成）。"""
    ensure_apps_dir()
    import secrets
    app_id = (req.id or "").strip()
    if not app_id:
        # 自动生成：s + 8 位随机十六进制（如 s3f9a2c1d0），撞车重试
        while True:
            app_id = "s" + secrets.token_hex(4)
            if not (APP_STORE_DIR / app_id).exists():
                break
    if not _APP_ID_RE.match(app_id):
        raise HTTPException(400, "脚本 ID 非法（仅允许小写字母/数字/下划线，长度 1-32）")
    _check_category(req.category)
    _check_kind(req.kind)
    app_dir = APP_STORE_DIR / app_id
    if app_dir.is_dir():
        raise HTTPException(409, f"脚本 ID 已存在: {app_id}")
    app_dir.mkdir(parents=True, exist_ok=False)
    try:
        _write_manifest(app_dir, app_id, req.name, req.desc, req.category, None, kind=req.kind)
        (app_dir / f"{app_id}.lua").write_text(req.code, encoding="utf-8")
        _write_meta(app_dir, {
            "published": False,
            "featured": False,
            "builtin": False,
            "created_at": int(time.time()),
            "updated_at": int(time.time()),
        })
    except Exception:
        import shutil
        shutil.rmtree(app_dir, ignore_errors=True)
        raise
    logger.info(f"[LuaDev] 脚本已创建: id={app_id} name={req.name}")
    _sync_script_tools()
    return {"id": app_id}


@router.put("/scripts/{app_id}")
async def update_script(app_id: str, req: ScriptUpdateReq, _: object = Depends(get_current_user)):
    """保存脚本源码 / 元信息 / 上架状态（featured 已在 _require_editable_app 拒绝）。"""
    app_dir = _require_editable_app(app_id)
    manifest = _read_manifest(app_dir)
    meta = _read_meta(app_dir)
    now = int(time.time())

    if req.code is not None:
        entry = _entry_path(app_dir, manifest)
        entry.write_text(req.code, encoding="utf-8")

    name = req.name if req.name is not None else str(manifest.get("title") or app_id)
    desc = req.desc if req.desc is not None else str(manifest.get("desc") or "")
    category = req.category if req.category is not None else str(manifest.get("category") or "other")
    kind = req.kind if req.kind is not None else _app_kind(manifest)
    _check_category(category)
    _check_kind(kind)
    _write_manifest(app_dir, app_id, name, desc, category, manifest, kind=kind)

    if req.published is not None:
        meta["published"] = bool(req.published)
    meta["updated_at"] = now
    _write_meta(app_dir, meta)

    if req.published:
        logger.info(f"[LuaDev] 脚本已上架应用商店: id={app_id}")
    _sync_script_tools()
    return {"id": app_id, "published": bool(meta["published"])}


@router.delete("/scripts/{app_id}")
async def delete_script(app_id: str, _: object = Depends(get_current_user)):
    """删除脚本 APP 包（不可撤销；卸载设备端需走应用商店卸载）。

    先改名再删：Windows 上有进程持有目录内文件句柄时 rename 仍会成功，
    rmtree 失败也不影响「对外已删除」的语义。
    """
    import shutil
    import uuid
    app_dir = _require_editable_app(app_id)
    trash = app_dir.parent / f".deleted-{uuid.uuid4().hex}"
    app_dir.rename(trash)
    shutil.rmtree(trash, ignore_errors=True)
    logger.info(f"[LuaDev] 脚本已删除: id={app_id}")
    _sync_script_tools()
    return {"deleted": app_id}
