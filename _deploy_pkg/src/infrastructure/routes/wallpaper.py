"""壁纸路由（服务端下发的图片壁纸）

设计要点
--------
* 设备端没有图片解码器（固件 app 分区只剩两百多 KB，塞不下 JPEG/PNG 解码库），
  所以**由服务端解码**：用户上传 JPG/PNG/WebP，服务端按设备屏幕尺寸做 cover 裁剪，
  转成 RGB565（小端）裸像素缓存，设备拿到直接当 LVGL true_color 图用，零解码。
* 尺寸按请求参数 w/h 生成并分别缓存：VOX3 是 240x240，2.8 寸面包板是 240x320，
  同一张原图两边各自裁一份，互不影响。
* 240x240 一张 112KB，WiFi 下 1 秒内下完；有 SD 卡的板型会落盘缓存，没有就开机重下。

路由
----
设备端（无认证，设备只带 id 不涉及用户数据）：
  GET  /sdk/wallpapers?w=&h=              壁纸清单
  GET  /sdk/wallpaper/{wid}.bin?w=&h=     RGB565 裸像素

管理端（JWT）：
  GET    /api/v1/wallpapers               列表
  POST   /api/v1/wallpapers/upload        上传（multipart: file, name）
  DELETE /api/v1/wallpapers/{wid}         删除
  GET    /api/v1/wallpapers/{wid}/preview 原图预览（前端 fetch 成 blob 显示）

管理界面由独立前端工程 esp-ai-web 提供（导航「壁纸」），这里只出接口。
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import time
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import Response

from src.infrastructure.logging import get_logger
from src.infrastructure.security_jwt import get_current_user
from src.infrastructure.db.models.user import UserModel

logger = get_logger(__name__)

router = APIRouter(tags=["wallpaper"])

# src/wallpapers/
WALLPAPER_DIR = Path(__file__).resolve().parent.parent.parent / "wallpapers"
GEN_DIR = WALLPAPER_DIR / "gen"
INDEX_FILE = WALLPAPER_DIR / "index.json"

MAX_UPLOAD_SIZE = 15 * 1024 * 1024      # 15MB
MAX_DIM = 1024                          # 生成尺寸上限（防手滑传个 4000x4000 请求）
MIN_DIM = 16
DEFAULT_NAME = "壁纸"


# ────────────────────────── 存储 ──────────────────────────

def _ensure_dirs() -> None:
    WALLPAPER_DIR.mkdir(parents=True, exist_ok=True)
    GEN_DIR.mkdir(parents=True, exist_ok=True)


def _load_index() -> dict:
    _ensure_dirs()
    if not INDEX_FILE.exists():
        return {"items": []}
    try:
        data = json.loads(INDEX_FILE.read_text("utf-8"))
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            return data
    except Exception as exc:      # noqa: BLE001 索引损坏时从空开始，不影响设备端
        logger.warning("[Wallpaper] 索引解析失败，重置: %s", exc)
    return {"items": []}


def _save_index(data: dict) -> None:
    _ensure_dirs()
    tmp = INDEX_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
    os.replace(tmp, INDEX_FILE)


def _make_id(name: str) -> str:
    """同名重复上传视为替换：id 只由名字决定，设备端缓存随之失效。"""
    h = hashlib.md5(name.encode("utf-8")).hexdigest()[:10]
    return f"w{h}"


def _find(data: dict, wid: str) -> dict | None:
    for it in data.get("items", []):
        if it.get("id") == wid:
            return it
    return None


# ────────────────────────── 像素转换 ──────────────────────────

def _to_rgb565le(rgb: bytes) -> bytes:
    """RGB888 → RGB565 小端。

    LVGL 内部颜色是 native uint16（小端），flush 时统一由
    lv_draw_sw_rgb565_swap() 转成大端给 SPI 屏，所以这里必须给小端。
    """
    out = bytearray(len(rgb) // 3 * 2)
    j = 0
    for i in range(0, len(rgb), 3):
        v = ((rgb[i] & 0xF8) << 8) | ((rgb[i + 1] & 0xFC) << 3) | (rgb[i + 2] >> 3)
        out[j] = v & 0xFF
        out[j + 1] = (v >> 8) & 0xFF
        j += 2
    return bytes(out)


def _gen_path(wid: str, w: int, h: int) -> Path:
    return GEN_DIR / f"{wid}_{w}x{h}.bin"


def _build_rgb565(item: dict, w: int, h: int) -> bytes | None:
    """按目标尺寸 cover 裁剪 + 缩放，产出 RGB565 小端；带磁盘缓存。"""
    path = _gen_path(item["id"], w, h)
    if path.exists():
        try:
            return path.read_bytes()
        except OSError:
            pass

    src = WALLPAPER_DIR / item["file"]
    if not src.exists():
        return None
    try:
        from PIL import Image, ImageOps
    except ImportError:
        logger.error("[Wallpaper] 缺少 Pillow，无法生成壁纸像素")
        return None

    try:
        with Image.open(src) as im:
            im = ImageOps.exif_transpose(im).convert("RGB")
            # fit = 等比放大到铺满，再居中裁掉多余部分（不变形、不留黑边）
            im = ImageOps.fit(im, (w, h), Image.LANCZOS, centering=(0.5, 0.5))
            raw = _to_rgb565le(im.tobytes())
    except Exception as exc:      # noqa: BLE001
        logger.warning("[Wallpaper] 生成 %s@%dx%d 失败: %s", item["id"], w, h, exc)
        return None

    try:
        _ensure_dirs()
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(raw)
        os.replace(tmp, path)
    except OSError as exc:
        logger.warning("[Wallpaper] 写入像素缓存失败（不影响本次下发）: %s", exc)
    return raw


def _clamp_dims(w: int, h: int) -> tuple[int, int]:
    w = max(MIN_DIM, min(int(w), MAX_DIM))
    h = max(MIN_DIM, min(int(h), MAX_DIM))
    return w, h


# ────────────────────────── 设备端接口 ──────────────────────────

@router.get("/sdk/wallpapers")
async def sdk_list_wallpapers(request: Request, w: int = 240, h: int = 240):
    w, h = _clamp_dims(w, h)
    data = _load_index()
    host = request.headers.get("host", "localhost:8088")
    scheme = request.headers.get("x-forwarded-proto", "http")
    items = []
    for it in data.get("items", []):
        src = WALLPAPER_DIR / it["file"]
        if not src.exists():
            continue
        items.append({
            "id": it["id"],
            "name": it.get("name") or DEFAULT_NAME,
            # 设备端按 w*h*2 校验，拿不到准确值就跳过
            "w": w,
            "h": h,
            "size": w * h * 2,
            "path": f"/sdk/wallpaper/{it['id']}.bin?w={w}&h={h}",
            "url": f"{scheme}://{host}/sdk/wallpaper/{it['id']}.bin?w={w}&h={h}",
        })
    return {"code": 0, "message": "ok", "data": {"items": items, "w": w, "h": h}}


@router.get("/sdk/wallpaper/{wid}.bin")
async def sdk_get_wallpaper(wid: str, w: int = 240, h: int = 240):
    w, h = _clamp_dims(w, h)
    data = _load_index()
    item = _find(data, wid)
    if not item:
        raise HTTPException(status_code=404, detail="wallpaper not found")

    raw = _build_rgb565(item, w, h)
    if raw is None:
        raise HTTPException(status_code=500, detail="wallpaper render failed")

    etag = '"%s-%dx%d"' % (item["id"], w, h)
    return Response(
        content=raw,
        media_type="application/octet-stream",
        headers={
            "ETag": etag,
            "Content-Length": str(len(raw)),
            "Cache-Control": "public, max-age=86400",
        },
    )


# ────────────────────────── 管理端接口 ──────────────────────────

@router.get("/api/v1/wallpapers")
async def api_list_wallpapers(user: UserModel = Depends(get_current_user)):
    data = _load_index()
    items = []
    for it in data.get("items", []):
        if not (WALLPAPER_DIR / it["file"]).exists():
            continue
        items.append({
            "id": it["id"],
            "name": it.get("name") or DEFAULT_NAME,
            "width": it.get("width"),
            "height": it.get("height"),
            "bytes": it.get("bytes"),
            "created": it.get("created"),
        })
    return {"code": 0, "items": items}


@router.post("/api/v1/wallpapers/upload")
async def api_upload_wallpaper(
    file: UploadFile = File(...),
    name: str = Form(""),
    user: UserModel = Depends(get_current_user),
):
    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="空文件")
    if len(raw) > MAX_UPLOAD_SIZE:
        raise HTTPException(status_code=413, detail="图片超过 15MB")

    try:
        from PIL import Image, ImageOps
    except ImportError:
        raise HTTPException(status_code=500, detail="服务端缺少 Pillow")

    try:
        with Image.open(io.BytesIO(raw)) as im:
            im = ImageOps.exif_transpose(im).convert("RGB")
            sw, sh = im.size
            # 原图按最长边 1024 压一下，避免管理页缩略图太大
            if max(sw, sh) > MAX_DIM:
                im.thumbnail((MAX_DIM, MAX_DIM), Image.LANCZOS)
                sw, sh = im.size
            label = (name or "").strip() or Path(file.filename or "").stem or DEFAULT_NAME
            label = label[:24]
            wid = _make_id(label)
            _ensure_dirs()
            src_path = WALLPAPER_DIR / f"{wid}.jpg"
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=92)
            src_path.write_bytes(buf.getvalue())
    except HTTPException:
        raise
    except Exception as exc:      # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"图片无法解析: {exc}")

    data = _load_index()
    items = [it for it in data.get("items", []) if it.get("id") != wid]
    items.insert(0, {
        "id": wid,
        "name": label,
        "file": f"{wid}.jpg",
        "width": sw,
        "height": sh,
        "bytes": src_path.stat().st_size,
        "created": int(time.time()),
    })
    data["items"] = items
    _save_index(data)

    # 替换同名壁纸时把旧的生成缓存也清掉（尺寸键相同，否则设备拿到的还是旧图）
    for p in GEN_DIR.glob(f"{wid}_*.bin"):
        try:
            p.unlink()
        except OSError:
            pass

    logger.info("[Wallpaper] 已上传壁纸 %s (%s) %dx%d", wid, label, sw, sh)
    return {"code": 0, "id": wid, "name": label}


@router.delete("/api/v1/wallpapers/{wid}")
async def api_delete_wallpaper(wid: str, user: UserModel = Depends(get_current_user)):
    data = _load_index()
    item = _find(data, wid)
    if not item:
        raise HTTPException(status_code=404, detail="wallpaper not found")

    data["items"] = [it for it in data["items"] if it.get("id") != wid]
    _save_index(data)
    for p in list(WALLPAPER_DIR.glob(f"{wid}.*")) + list(GEN_DIR.glob(f"{wid}_*.bin")):
        try:
            p.unlink()
        except OSError:
            pass
    logger.info("[Wallpaper] 已删除壁纸 %s", wid)
    return {"code": 0}


@router.get("/api/v1/wallpapers/{wid}/preview")
async def api_preview_wallpaper(wid: str, user: UserModel = Depends(get_current_user)):
    data = _load_index()
    item = _find(data, wid)
    if not item:
        raise HTTPException(status_code=404, detail="wallpaper not found")
    path = WALLPAPER_DIR / item["file"]
    if not path.exists():
        raise HTTPException(status_code=404, detail="file missing")
    return Response(content=path.read_bytes(), media_type="image/jpeg",
                    headers={"Cache-Control": "public, max-age=600"})
