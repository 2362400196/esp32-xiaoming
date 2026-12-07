"""用户个性化界面设置（每个用户只管自己的控制台外观）

和 `site.py`（全站共享，只有管理员能改）刻意分开：
用户控制台的背景壁纸是「我自己看我自己」，A 用户设了不影响 B 用户。

路由
----
  GET    /api/v1/user/ui-settings          读取（未设置返回默认值）
  PUT    /api/v1/user/ui-settings          保存（白名单字段）
  POST   /api/v1/user/ui-wallpaper         上传背景图（multipart: file）
  DELETE /api/v1/user/ui-wallpaper?url=    删除背景图文件

图片落盘 data/ui_wallpapers/<user_id>/<hex>.jpg，
通过 /ui-wallpapers/<user_id>/<hex>.jpg 静态访问（web.py 里挂载）。
"""
from __future__ import annotations

import io
import json
import re
import secrets
from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from sqlalchemy import select

from src.infrastructure.db.models.user import UserModel
from src.infrastructure.db.models.user_setting import UserSettingModel
from src.infrastructure.db.session import get_session_ctx
from src.infrastructure.logging import get_logger
from src.infrastructure.security_jwt import get_current_user

logger = get_logger(__name__)

router = APIRouter(prefix="/api/v1/user", tags=["user-ui"])

# 每用户独立目录：data/ui_wallpapers/<user_id>/
UI_WALLPAPER_DIR = Path(__file__).resolve().parents[3] / "data" / "ui_wallpapers"
UI_WALLPAPER_URL_PREFIX = "/ui-wallpapers"
UI_WALLPAPER_MAX_BYTES = 8 * 1024 * 1024     # 8MB：一张网页背景图，再大就是没压过
UI_WALLPAPER_MAX_SIDE = 2560                 # 最长边缩到这个尺寸，4K 原图没必要

# 用户界面设置默认值
UI_SETTING_DEFAULTS = {
    # 控制台背景图地址（/ui-wallpapers/<uid>/xxx.jpg，空 = 用默认极光渐变）
    "ui_wallpaper": "",
    # 不透明度 0-100：默认 35，背景能看出来但玻璃面板上的字仍然清楚
    "ui_wallpaper_opacity": "35",
    # 背景模糊（0-20px）：糊一点更像壁纸，不会跟卡片抢注意力
    "ui_wallpaper_blur": "0",
}
UI_SETTING_KEYS = set(UI_SETTING_DEFAULTS)


def _normalize(data: dict) -> dict:
    """白名单 + 取值收敛，挡掉前端传脏值"""
    out: dict = {}
    for k, v in (data or {}).items():
        if k not in UI_SETTING_KEYS:
            continue
        s = "" if v is None else str(v).strip()
        if k == "ui_wallpaper":
            # 只接受本站 /ui-wallpapers/ 下的地址，防止被塞 javascript: 或外链
            out[k] = s if s.startswith(UI_WALLPAPER_URL_PREFIX + "/") else ""
        elif k == "ui_wallpaper_opacity":
            try:
                out[k] = str(max(0, min(100, int(float(s or 0)))))
            except (TypeError, ValueError):
                out[k] = UI_SETTING_DEFAULTS[k]
        elif k == "ui_wallpaper_blur":
            try:
                out[k] = str(max(0, min(20, int(float(s or 0)))))
            except (TypeError, ValueError):
                out[k] = UI_SETTING_DEFAULTS[k]
        else:
            out[k] = s
    return out


async def _load(user_id: str) -> dict:
    """读取用户设置（合并默认值）"""
    try:
        async with get_session_ctx() as session:
            row = (await session.execute(
                select(UserSettingModel).where(UserSettingModel.user_id == user_id)
            )).scalar_one_or_none()
            if row is None:
                return dict(UI_SETTING_DEFAULTS)
            stored = json.loads(row.settings_json or "{}")
            merged = dict(UI_SETTING_DEFAULTS)
            merged.update({k: v for k, v in stored.items() if k in UI_SETTING_KEYS})
            return merged
    except Exception as e:
        logger.warning(f"[UserUI] 读取用户设置失败 user={user_id}: {e}")
        return dict(UI_SETTING_DEFAULTS)


async def _save(user_id: str, data: dict) -> dict:
    """增量保存（只覆盖传进来的字段），返回合并后的完整设置"""
    patch = _normalize(data)
    async with get_session_ctx() as session:
        row = (await session.execute(
            select(UserSettingModel).where(UserSettingModel.user_id == user_id)
        )).scalar_one_or_none()
        stored = json.loads(row.settings_json) if row and row.settings_json else {}
        stored.update(patch)
        text = json.dumps(stored, ensure_ascii=False)
        if row is None:
            session.add(UserSettingModel(user_id=user_id, settings_json=text))
        else:
            row.settings_json = text
    merged = dict(UI_SETTING_DEFAULTS)
    merged.update({k: v for k, v in stored.items() if k in UI_SETTING_KEYS})
    return merged


@router.get("/ui-settings")
async def get_ui_settings(user: UserModel = Depends(get_current_user)):
    return {"code": 0, "message": "ok", "data": await _load(user.id)}


@router.put("/ui-settings")
async def update_ui_settings(data: dict, user: UserModel = Depends(get_current_user)):
    if not isinstance(data, dict) or not data:
        raise HTTPException(400, "请求体不能为空")
    settings = await _save(user.id, data)
    logger.info(f"[UserUI] 更新界面设置 user={user.id}: {sorted(_normalize(data))}")
    return {"code": 0, "message": "已保存", "data": settings}


@router.post("/ui-wallpaper")
async def upload_ui_wallpaper(
    file: UploadFile = File(...),
    user: UserModel = Depends(get_current_user),
):
    """上传控制台背景壁纸。

    只上传文件、不自动写设置：前端拿到 url 后调 PUT /ui-settings 落库，
    这样"换图"和"应用"分开，用户可以先看预览再决定。
    """
    from PIL import Image

    raw = await file.read()
    if not raw:
        raise HTTPException(400, "文件为空")
    if len(raw) > UI_WALLPAPER_MAX_BYTES:
        raise HTTPException(400, f"图片不能超过 {UI_WALLPAPER_MAX_BYTES // 1024 // 1024}MB")

    try:
        img = Image.open(io.BytesIO(raw))
        img.load()
    except Exception as e:
        raise HTTPException(400, f"不是有效的图片文件: {e}")

    # 统一转 JPEG：PNG/WebP 的透明区域直接压 JPEG 会变黑，先垫白底
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        bg = Image.new("RGB", img.size, (255, 255, 255))
        bg.paste(img, mask=img.split()[-1])
        img = bg
    else:
        img = img.convert("RGB")

    if max(img.size) > UI_WALLPAPER_MAX_SIDE:
        img.thumbnail((UI_WALLPAPER_MAX_SIDE, UI_WALLPAPER_MAX_SIDE), Image.LANCZOS)

    user_dir = UI_WALLPAPER_DIR / user.id
    user_dir.mkdir(parents=True, exist_ok=True)
    name = f"{secrets.token_hex(8)}.jpg"
    out = user_dir / name
    img.save(out, "JPEG", quality=88, optimize=True)

    url = f"{UI_WALLPAPER_URL_PREFIX}/{user.id}/{name}"
    logger.info(f"[UserUI] 上传背景壁纸 user={user.id} {name} "
                f"({out.stat().st_size // 1024}KB, {img.size[0]}x{img.size[1]})")
    return {"code": 0, "message": "上传成功",
            "data": {"url": url, "width": img.size[0], "height": img.size[1]}}


@router.delete("/ui-wallpaper")
async def delete_ui_wallpaper(
    url: str = Query(..., description="要删除的壁纸地址"),
    user: UserModel = Depends(get_current_user),
):
    """删除自己的壁纸文件。

    路径里必须带自己的 user_id：拿到别人的地址也删不掉（跨用户隔离）。
    """
    parts = [p for p in (url or "").split("/") if p]
    # 期望形状：ui-wallpapers / <user_id> / <hex>.jpg
    if len(parts) != 3 or parts[0] != "ui-wallpapers":
        raise HTTPException(400, "壁纸地址不合法")
    if parts[1] != user.id:
        raise HTTPException(403, "只能删除自己的壁纸")
    if not re.fullmatch(r"[0-9a-f]{8,32}\.jpg", parts[2]):
        raise HTTPException(400, "壁纸地址不合法")

    target = UI_WALLPAPER_DIR / user.id / parts[2]
    try:
        if target.exists():
            target.unlink()
    except Exception as e:
        logger.warning(f"[UserUI] 删除壁纸失败 user={user.id}: {e}")
        raise HTTPException(500, f"删除失败: {e}")
    logger.info(f"[UserUI] 删除背景壁纸 user={user.id} {parts[2]}")
    return {"code": 0, "message": "已删除", "data": {"url": url}}
