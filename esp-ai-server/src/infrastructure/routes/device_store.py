"""设备端应用商店：从 data/apps 统一应用库生成设备需要的清单与文件。

历史背景：设备端商店（launcher → store.lua + 固件 game_sync）原先由
games 插件供数（/api/v1/plugins/games/content/lua/...）。games 插件退役后，
内容统一迁入 data/apps/<app_id>/，本路由成为设备端唯一数据源：

    固件 game_sync（开机同步）:
        GET /api/v1/apps/device/index.json?installed=a,b
            → {"files":[{"name","size"}...]}   平铺清单（menu/store/…+已装游戏+封面）
        GET /api/v1/apps/device/file/<name>
            → 文件内容（<id>.lua / cover_<id>.bin / 系统脚本 / 动态 titles.lua）

    设备端 store.lua（商店 UI）:
        GET /api/v1/apps/device/store.json
            → {"version","preinstalled","items":[...]}  与旧 _games_store 输出同构

    电子书直下（阅读器拉书籍）:
        GET /api/v1/apps/device/books/<name>

兼容路径：老固件把 URL 硬编码在 game_mode.c / 旧 store.lua 里
（/api/v1/plugins/games/content/lua/... 与 .../content/books/...），
这些路径在同一 handler 上原样保留，老设备不烧录新固件也能正常同步。
"""
from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from urllib.parse import unquote

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse

from src.infrastructure.security_jwt import require_admin

logger = logging.getLogger(__name__)

router = APIRouter(tags=["device-store"])

# 存储根目录：esp-ai-server/data/apps（routes -> infrastructure -> src -> esp-ai-server）
APPS_DIR = Path(__file__).resolve().parents[3] / "data" / "apps"
# 设备端系统脚本（menu/store/apps/gamekit），不属于任何应用
DEVICE_ASSETS_DIR = APPS_DIR / "_device"

_META_FILENAME = "store_meta.json"

# 设备已装应用登记（固件同步时上报）：device_id → {"apps": [...], "updated_at": ts}
_INSTALLED_DB = APPS_DIR / "_device_installed.json"

_APP_ID_RE = re.compile(r"^[a-z0-9_]{1,64}$")


def _read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text("utf-8"))
    except Exception:
        return default


def _published_apps() -> list[dict]:
    """已上架应用：[(app_id, manifest, app_dir)]。"""
    out = []
    if not APPS_DIR.is_dir():
        return out
    for app_dir in sorted(APPS_DIR.iterdir()):
        if not app_dir.is_dir() or app_dir.name.startswith((".", "_")):
            continue
        manifest = _read_json(app_dir / "manifest.json")
        if not isinstance(manifest, dict):
            continue
        meta = _read_json(app_dir / _META_FILENAME, {}) or {}
        if not meta.get("published", False):
            continue
        out.append({"id": app_dir.name, "manifest": manifest, "dir": app_dir,
                    "featured": bool(meta.get("featured", False))})
    return out


def _entry_path(app: dict) -> Path | None:
    """设备端主脚本真实路径：manifest.entry（缺省 <id>.lua）。

    设备端 /games 是平铺视图，无论包内脚本叫什么名字，
    对设备统一暴露为 /games/<id>.lua。
    device_flat=False 的多文件应用（如电子书）不进平铺视图。
    """
    if app["manifest"].get("device_flat") is False:
        return None
    entry = str(app["manifest"].get("entry") or "").strip() or f"{app['id']}.lua"
    p = app["dir"] / entry
    return p if p.is_file() else None


def _titles_lua() -> bytes:
    """动态生成 titles.lua（游戏中文名映射，菜单据此显示）。

    原 games 插件把它落盘在 lua/ 目录；应用库统一后按 manifest.title 现生成，
    应用改名/新增无需重新同步脚本文件。
    """
    lines = ["-- 自动生成：应用中文名，请勿手改", "return {"]
    for app in _published_apps():
        title = str(app["manifest"].get("title") or app["id"])
        safe = title.replace("\\", "\\\\").replace('"', '\\"')
        lines.append(f'  ["{app["id"]}"] = "{safe}",')
    lines.append("}")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _system_scripts() -> list[Path]:
    """_device 下的系统脚本（menu/store/apps/gamekit）。"""
    if not DEVICE_ASSETS_DIR.is_dir():
        return []
    return sorted(p for p in DEVICE_ASSETS_DIR.glob("*.lua") if p.is_file())


# ==================== 清单与目录 ====================

def _device_index(installed: set[str]) -> dict:
    """固件同步清单。installed 为空 → 全量；否则只下发系统脚本 + 已装应用脚本。

    封面不按 installed 过滤：商店页展示的条目都是「未安装」的，必须有图标
    （与旧 _games_index 行为一致）。设备按 size 判重，重复下载为零成本。
    """
    files: list[dict] = []
    for p in _system_scripts():
        files.append({"name": p.name, "size": p.stat().st_size})
    files.append({"name": "titles.lua", "size": len(_titles_lua())})
    for app in _published_apps():
        entry = _entry_path(app)
        # 电子书这类多文件应用不在 /games 平铺视图里（由语音工具安装到 /sdcard/ebook）
        if entry is None:
            continue
        if installed and app["id"] not in installed:
            continue
        files.append({"name": f"{app['id']}.lua", "size": entry.stat().st_size})
    for app in _published_apps():
        cover = app["dir"] / f"cover_{app['id']}.bin"
        if cover.is_file():
            files.append({"name": cover.name, "size": cover.stat().st_size})
    return {"files": files}


def _device_store_catalog() -> dict:
    """商店 UI 目录：与旧 _games_store 输出同构。

    games 段 → category=game，apps（tool）段 → category=app；
    分类只影响客户端分组展示（store.lua 里 CATS 固定映射中文名）。
    """
    pre: list[str] = []
    items: list[dict] = []
    for app in _published_apps():
        entry = _entry_path(app)
        if entry is None:
            continue          # 电子书等不在设备商店平铺列表里
        m = app["manifest"]
        files = [{"name": f"{app['id']}.lua", "size": entry.stat().st_size}]
        cover = app["dir"] / f"cover_{app['id']}.bin"
        if cover.is_file():
            files.append({"name": cover.name, "size": cover.stat().st_size})
        if app["featured"]:
            pre.append(app["id"])
        items.append({
            "id": app["id"],
            "title": str(m.get("title") or app["id"]),
            "desc": str(m.get("desc") or ""),
            "tag": {"game": "游戏", "tool": "工具", "reader": "阅读"}.get(
                str(m.get("category") or ""), str(m.get("category") or "")),
            "category": "app" if str(m.get("category")) != "game" else "game",
            "size": sum(f["size"] for f in files),
            "preinstalled": app["featured"],
            "files": files,
        })
    items.sort(key=lambda x: (x["category"] != "game", 0 if x["preinstalled"] else 1, x["id"]))
    return {"version": 1, "preinstalled": sorted(pre), "items": items}


# ==================== 文件解析 ====================

def _resolve_device_file(name: str) -> Path | None:
    """平铺文件名 → data/apps 内真实文件。拒绝路径穿越。"""
    name = (name or "").strip()
    if not name or "/" in name or "\\" in name or ".." in name:
        return None
    if name == "titles.lua":
        # FileResponse 需要真实路径：写到点文件（发布列表与清单都会忽略它），
        # 内容是确定性的，并发请求互相覆盖也无害
        tmp = APPS_DIR / ".titles.generated.lua"
        tmp.write_bytes(_titles_lua())
        return tmp
    p = DEVICE_ASSETS_DIR / name
    if p.is_file():
        return p
    # <id>.lua / cover_<id>.bin → data/apps/<id>/
    app_id = name[:-4] if name.endswith(".lua") else (
        name[6:] if name.startswith("cover_") and name.endswith(".bin") else None)
    if app_id:
        app_dir = APPS_DIR / app_id
        if app_dir.is_dir():
            if name.endswith(".lua"):
                # 多文件应用不暴露平铺脚本
                manifest = _read_json(app_dir / "manifest.json") or {}
                if manifest.get("device_flat") is False:
                    return None
                # 平铺名映射到包内 entry（上传的 zip 常用 main.lua）
                entry = str(manifest.get("entry") or "").strip() or f"{app_id}.lua"
                p = app_dir / entry
            else:
                p = app_dir / name
            if p.is_file():
                return p
    return None


# ==================== 路由（新路径） ====================

@router.get("/api/v1/apps/device/index.json")
async def device_index(
    installed: str = Query("", description="设备已安装应用 id，逗号分隔"),
    device: str = Query("", description="设备标识（MAC），上报后服务端登记已装清单"),
):
    """固件开机同步清单（game_sync_run_once 消费）。"""
    want = {n.strip() for n in (installed or "").split(",") if n.strip()}
    try:
        _record_installed(device, want)
    except Exception as e:
        logger.debug(f"[DeviceStore] 已装清单登记失败: {e}")
    return JSONResponse(_device_index(want))


@router.get("/api/v1/apps/device/store.json")
async def device_store_catalog():
    """设备端商店 UI 目录（store.lua 消费）。"""
    return JSONResponse(_device_store_catalog())


@router.get("/api/v1/apps/device/file/{name}")
async def device_file(name: str):
    """平铺文件下载（固件 game_sync 与 store.lua 消费）。"""
    p = _resolve_device_file(unquote(name))
    if p is None:
        raise HTTPException(404, f"文件不存在: {name}")
    return FileResponse(str(p), media_type="text/plain; charset=utf-8")


@router.get("/api/v1/apps/device/books/{name}")
async def device_book(name: str):
    """电子书直下（阅读器拉书籍大文件）。"""
    return _serve_book(name)


# ==================== 兼容路径（老固件 / 旧 store.lua 硬编码） ====================

@router.get("/api/v1/plugins/games/content/lua/index.json")
async def compat_index(
    installed: str = Query("", description="设备已安装应用 id，逗号分隔"),
    device: str = Query("", description="设备标识（MAC），上报后服务端登记已装清单"),
):
    want = {n.strip() for n in (installed or "").split(",") if n.strip()}
    try:
        _record_installed(device, want)
    except Exception as e:
        logger.debug(f"[DeviceStore] 已装清单登记失败: {e}")
    return JSONResponse(_device_index(want))


@router.get("/api/v1/plugins/games/content/lua/store.json")
async def compat_store():
    return JSONResponse(_device_store_catalog())


@router.get("/api/v1/plugins/games/content/lua/{name}")
async def compat_file(name: str):
    p = _resolve_device_file(unquote(name))
    if p is None:
        raise HTTPException(404, f"文件不存在: {name}")
    return FileResponse(str(p), media_type="text/plain; charset=utf-8")


@router.get("/api/v1/plugins/games/content/books/{name}")
async def compat_book(name: str):
    return _serve_book(name)


def _serve_book(name: str):
    """书籍文件：data/apps/ebook/books/。"""
    name = (name or "").strip()
    if not name or "/" in name or "\\" in name or ".." in name:
        raise HTTPException(404, "文件不存在")
    book = APPS_DIR / "ebook" / "books" / unquote(name)
    if not book.is_file():
        raise HTTPException(404, f"文件不存在: {name}")
    return PlainTextResponse(book.read_text("utf-8", errors="replace"))


# ==================== 设备已装应用登记（Web 后台展示/远程卸载） ====================
#
# 固件开机同步（game_sync_run_once）会带 installed=<已装id> 上报；带 device=<MAC>
# 时服务端把这份清单落到 _device_installed.json，供 Web 后台「应用商店」展示
# 当前设备的已装应用并发起远程卸载。老固件不上报 device 参数，不记录也不影响同步。

def _load_installed_db() -> dict:
    db = _read_json(_INSTALLED_DB, {})
    return db if isinstance(db, dict) else {}


def _save_installed_db(db: dict) -> None:
    tmp = APPS_DIR / ".device_installed.tmp"
    tmp.write_text(json.dumps(db, ensure_ascii=False, indent=2), "utf-8")
    tmp.replace(_INSTALLED_DB)


def _mac_aliases(device_id: str) -> set[str]:
    """同一 MAC 的几种书写形式：AA:BB:... / AABB... / 小写。"""
    raw = (device_id or "").strip()
    if not raw:
        return set()
    compact = raw.replace(":", "").replace("-", "").upper()
    if re.fullmatch(r"[0-9A-F]{12}", compact):
        return {compact, ":".join(compact[i:i + 2] for i in range(0, 12, 2))}
    return {raw}


def _record_installed(device_id: str, want: set[str]) -> None:
    if not device_id or not want:
        return
    db = _load_installed_db()
    key = device_id.replace(":", "").upper()
    db[key] = {"apps": sorted(want), "updated_at": int(time.time())}
    _save_installed_db(db)


def _device_record(device_id: str) -> dict | None:
    db = _load_installed_db()
    for alias in _mac_aliases(device_id):
        key = alias.replace(":", "").upper()
        if key in db:
            return db[key]
    return None


def _remove_installed(device_id: str, app_id: str) -> None:
    db = _load_installed_db()
    for alias in _mac_aliases(device_id):
        key = alias.replace(":", "").upper()
        if key in db:
            apps = [a for a in db[key].get("apps", []) if a != app_id]
            db[key]["apps"] = apps
            db[key]["updated_at"] = int(time.time())
    _save_installed_db(db)


def _add_installed(device_id: str, app_id: str) -> None:
    db = _load_installed_db()
    for alias in _mac_aliases(device_id):
        key = alias.replace(":", "").upper()
        if key in db:
            apps = db[key].get("apps", [])
            if app_id not in apps:
                apps.append(app_id)
                db[key]["apps"] = sorted(apps)
            db[key]["updated_at"] = int(time.time())
    _save_installed_db(db)


def _resolve_channel(device_id: str):
    """按 device_id / MAC / device_key 找在线设备的 WS 通道；不在线返回 None。"""
    from src.infrastructure.device_api import get_device_registry
    registry = get_device_registry()
    if not registry:
        return None
    entry = None
    for candidate in _mac_aliases(device_id):
        entry = registry.resolve(candidate) or registry.get_by_mac(candidate)
        if entry:
            break
    if not entry:
        return None
    channel = entry.get("channel")
    return channel if channel and getattr(channel, "connected", False) else None


@router.get("/api/v1/apps/installed/{device_id}")
async def admin_device_installed(device_id: str, _: object = Depends(require_admin)):
    """查询某设备的已装应用（固件开机同步时上报的快照）。"""
    rec = _device_record(device_id)
    return {"code": 0, "message": "ok", "data": {
        "device_id": device_id,
        "apps": (rec or {}).get("apps", []),
        "updated_at": (rec or {}).get("updated_at"),
        "reported": bool(rec),
    }}


@router.post("/api/v1/apps/uninstall/{device_id}/{app_id}")
async def admin_device_uninstall(device_id: str, app_id: str,
                                 _: object = Depends(require_admin)):
    """远程卸载：向在线设备下发 instruct uninstall_app，设备删除脚本并更新 installed.json。"""
    if not _APP_ID_RE.fullmatch(app_id):
        raise HTTPException(400, f"非法应用 id: {app_id}")
    # 预装（featured）应用与设备端商店行为一致：不可卸载
    app = next((a for a in _published_apps() if a["id"] == app_id), None)
    if app and app["featured"]:
        raise HTTPException(400, "预装应用不可卸载")
    channel = _resolve_channel(device_id)
    if channel is None:
        raise HTTPException(409, "设备不在线，无法远程卸载（可在设备端商店长按 B 卸载）")
    try:
        await channel.send_json({"type": "instruct", "command_id": "uninstall_app",
                                 "data": app_id})
    except Exception as e:
        logger.warning(f"[DeviceStore] 卸载指令下发失败: {device_id} {app_id}: {e}")
        raise HTTPException(502, "卸载指令下发失败")
    _remove_installed(device_id, app_id)
    logger.info(f"[DeviceStore] 远程卸载已下发: device={device_id} app={app_id}")
    return {"code": 0, "message": "ok", "data": {"device_id": device_id,
                                                 "app_id": app_id, "sent": True}}


@router.post("/api/v1/apps/install/{device_id}/{app_id}")
async def admin_device_install(device_id: str, app_id: str,
                               _: object = Depends(require_admin)):
    """远程安装：向在线设备下发 instruct install_app，设备从商店拉取脚本并登记。"""
    if not _APP_ID_RE.fullmatch(app_id):
        raise HTTPException(400, f"非法应用 id: {app_id}")
    app = next((a for a in _published_apps() if a["id"] == app_id), None)
    if app is None:
        raise HTTPException(404, f"应用不存在或未上架: {app_id}")
    if app["manifest"].get("device_flat") is False:
        raise HTTPException(400, "多文件应用不支持远程安装（请在设备端商店或语音工具安装）")
    channel = _resolve_channel(device_id)
    if channel is None:
        raise HTTPException(409, "设备不在线，无法远程安装")
    try:
        await channel.send_json({"type": "instruct", "command_id": "install_app",
                                 "data": app_id})
    except Exception as e:
        logger.warning(f"[DeviceStore] 安装指令下发失败: {device_id} {app_id}: {e}")
        raise HTTPException(502, "安装指令下发失败")
    _add_installed(device_id, app_id)
    logger.info(f"[DeviceStore] 远程安装已下发: device={device_id} app={app_id}")
    return {"code": 0, "message": "ok", "data": {"device_id": device_id,
                                                 "app_id": app_id, "sent": True}}
