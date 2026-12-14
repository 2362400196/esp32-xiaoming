"""小智 AI（xiaozhi-esp32）接入路由。

- ``POST /xiaozhi/ota/``：设备启动时拉取 WebSocket 地址（OTA 配置）
- ``POST /xiaozhi/ota/activate``：激活接口（本服务不做设备激活，直接返回成功）
- ``WS  /xiaozhi/v1/``：语音会话长连接

设备只需把 OTA 地址指向本服务，即可复用现有 ASR / LLM / TTS / 插件工具链。
"""
from __future__ import annotations

import hashlib
import re
import time
import uuid
from contextlib import suppress

from fastapi import APIRouter, HTTPException, Request, WebSocket
from starlette.websockets import WebSocketDisconnect

from src.infrastructure.concurrency import release_global_slot, try_acquire_global_slot
from src.infrastructure.config import get_settings
from src.infrastructure.logging import get_logger, set_trace_id
from src.infrastructure.xiaozhi.codec import is_available
from src.infrastructure.xiaozhi.handler import XiaozhiSessionHandler

logger = get_logger(__name__)

router = APIRouter(tags=["xiaozhi"])

# 设备标识只允许安全字符（会写数据库并在管理界面渲染，避免存储型 XSS）
_DEVICE_ID_RE = re.compile(r"^[0-9A-Za-z:_\-\.]{1,64}$")


def _sanitize_device_id(raw: str) -> str:
    value = (raw or "").strip()
    if not value or not _DEVICE_ID_RE.match(value):
        return ""
    return value


def _extract_device_id(request: Request) -> tuple[str, str]:
    """从请求头提取 Device-Id / Client-Id。"""
    device_id = _sanitize_device_id(
        request.headers.get("device-id")
        or request.headers.get("mac-address")
        or request.query_params.get("device_id", "")
    )
    client_id = (request.headers.get("client-id") or "").strip()
    return device_id, client_id


def _build_ws_url(request: Request) -> str:
    settings = get_settings()
    if settings.xiaozhi_websocket_url:
        return settings.xiaozhi_websocket_url
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
    if not host:
        host = f"{settings.server.host or '127.0.0.1'}:{settings.server.port or 8088}"
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "http").lower()
    scheme = "wss" if proto in ("https", "wss") else "ws"
    return f"{scheme}://{host}/xiaozhi/v1/"


def _timezone_offset_minutes() -> int:
    offset = -time.timezone
    if time.daylight and time.localtime().tm_isdst > 0:
        offset = -time.altzone
    return int(offset // 60)


async def _read_json_body(request: Request) -> dict:
    try:
        body = await request.json()
        return body if isinstance(body, dict) else {}
    except Exception:
        return {}


def _firmware_version_from_request(body: dict, request: Request) -> str:
    application = body.get("application") or {}
    version = ""
    if isinstance(application, dict):
        version = str(application.get("version") or "")
    if not version:
        user_agent = request.headers.get("user-agent") or ""
        if "/" in user_agent:
            version = user_agent.split("/", 1)[1].strip()
    return version or get_settings().xiaozhi_firmware_version


@router.post("/xiaozhi/ota")
@router.post("/xiaozhi/ota/")
async def xiaozhi_ota(request: Request) -> dict:
    """OTA 配置接口：返回 WebSocket 地址、令牌与服务器时间。"""
    settings = get_settings()
    if not settings.xiaozhi_enabled:
        raise HTTPException(status_code=404, detail="xiaozhi endpoint disabled")

    device_id, client_id = _extract_device_id(request)
    if not device_id:
        raise HTTPException(status_code=400, detail="missing or invalid Device-Id")

    body = await _read_json_body(request)
    firmware_version = _firmware_version_from_request(body, request)
    logger.info(
        f"[Xiaozhi][OTA] device_id={device_id}, client_id={client_id or 'N/A'}, "
        f"board={body.get('board') or 'N/A'}, version={firmware_version}"
    )

    return {
        "websocket": {
            "url": _build_ws_url(request),
            "token": settings.xiaozhi_token or "",
        },
        "server_time": {
            "timestamp": int(time.time() * 1000),
            "timezone_offset": _timezone_offset_minutes(),
        },
        # 版本与设备当前版本一致、url 为空 → 设备不会触发升级
        "firmware": {
            "version": firmware_version,
            "url": "",
        },
    }


@router.post("/xiaozhi/ota/activate")
async def xiaozhi_ota_activate(request: Request) -> dict:
    """激活接口：本服务不需要设备激活，直接返回成功。"""
    if not get_settings().xiaozhi_enabled:
        raise HTTPException(status_code=404, detail="xiaozhi endpoint disabled")
    return {"code": 200, "message": "success"}


async def _ensure_device(mac: str) -> tuple[str, bool]:
    """确保设备在数据库中（autobind），返回 (device_key, is_banned)。"""
    from sqlalchemy import or_, select

    from src.infrastructure.db.models.device import DeviceModel
    from src.infrastructure.db.session import get_session_ctx

    async with get_session_ctx() as session:
        result = await session.execute(
            select(DeviceModel).where(
                or_(DeviceModel.mac_address == mac, DeviceModel.device_id == mac)
            )
        )
        device = result.scalar_one_or_none()
        if device is None:
            device_key = "xiao_" + hashlib.md5(mac.encode()).hexdigest()[:16]
            device = DeviceModel(
                device_id=mac,
                name=f"Xiaozhi-{mac[-6:]}",
                device_key=device_key,
                mac_address=mac,
            )
            session.add(device)
            await session.flush()
            logger.info(f"[Xiaozhi] 自动注册设备: {mac} -> {device_key}")
        return device.device_key, bool(device.is_banned)


async def _load_user_config(device_key: str):
    """按 device_key 加载设备级配置（multi 模式）。"""
    from src.infrastructure.db.repositories.device_repository import DeviceRepository
    from src.use_cases.device_config import DeviceConfig

    try:
        cfg = await DeviceRepository().get_device_config(device_key)
    except Exception as e:
        logger.warning(f"[Xiaozhi] 加载设备配置失败: {e}")
        return None
    if not cfg:
        return None

    llm = cfg.get("llm") or {}
    ota = cfg.get("ota") or {}
    from src.use_cases.provider_config import resolve_device_service_blocks
    tts_blocks, tts_current, llm_blocks = resolve_device_service_blocks(cfg)
    return DeviceConfig(
        device_id=device_key,
        name=cfg.get("name") or "",
        key=cfg.get("key") or device_key,
        asr_provider=cfg.get("asr_provider") or None,
        llm_type=cfg.get("llm_type") or None,
        tts_type=cfg.get("tts_type") or None,
        asr_config=dict(cfg.get("asr_config") or {}),
        tts_config=tts_current,
        tts_config_blocks=tts_blocks,
        llm_config_blocks=llm_blocks,
        music_config=dict(cfg.get("music") or {}),
        llm_api_key=llm.get("api_key") or "",
        llm_base_url=llm.get("base_url") or "",
        llm_model=llm.get("model") or "",
        llm_system_prompt=llm.get("system_prompt") or "",
        llm_memory_enabled=llm.get("memory_enabled", True),
        llm_memory_max_messages=llm.get("memory_max_messages", 20),
        llm_memory_long_term_enabled=llm.get("memory_long_term_enabled", True),
        llm_memory_long_term_auto_extract=llm.get("memory_long_term_auto_extract", True),
        mcp_servers=dict(cfg.get("mcp_servers") or {}),
        rate_limit_rpm=cfg.get("rate_limit_rpm"),
        wakeup_config=dict(cfg.get("wakeup") or {}),
        ota_enabled=ota.get("enabled", True),
        ota_bin_url=ota.get("bin_url") or "",
        ota_version=ota.get("version") or "",
        ota_bin_id=ota.get("bin_id") or "",
        ota_is_official=ota.get("is_official") or "0",
        disabled_tools=list(cfg.get("disabled_tools") or []),
        disabled_mcp_servers=list(cfg.get("disabled_mcp_servers") or []),
        disabled_mcp_tools=dict(cfg.get("disabled_mcp_tools") or {}),
        disabled_skills=list(cfg.get("disabled_skills") or []),
        skills=list(cfg.get("skills") or []),
        enabled_plugins=cfg.get("enabled_plugins"),
        plugin_configs=dict(cfg.get("plugin_configs") or {}),
        has_display=cfg.get("has_display"),
        hw_profile=dict(cfg.get("hw_profile") or {}),
        agent_mode=cfg.get("agent_mode"),
        robot_mode=cfg.get("robot_mode") or "false",
        screensaver_enabled=cfg.get("screensaver_enabled") or "true",
        screensaver_timeout=cfg.get("screensaver_timeout") or "30",
        power_save_enabled=cfg.get("power_save_enabled") or "false",
        power_save_dim_sec=cfg.get("power_save_dim_sec") or "30",
        power_save_off_sec=cfg.get("power_save_off_sec") or "60",
    )


@router.websocket("/xiaozhi/v1")
@router.websocket("/xiaozhi/v1/")
async def xiaozhi_websocket(websocket: WebSocket):
    """小智设备语音长连接。"""
    settings = get_settings()
    if not settings.xiaozhi_enabled:
        await websocket.close(code=4004, reason="xiaozhi endpoint disabled")
        return

    device_id = _sanitize_device_id(
        websocket.headers.get("device-id")
        or websocket.query_params.get("device_id", "")
        or websocket.query_params.get("mac", "")
    )
    if not device_id:
        await websocket.close(code=4001, reason="Missing or invalid Device-Id")
        return

    # 配置了全局令牌时强制校验；未配置时局域网即插即用
    if settings.xiaozhi_token:
        auth = websocket.headers.get("authorization") or ""
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        if not token:
            token = websocket.query_params.get("token", "")
        if token != settings.xiaozhi_token:
            logger.warning(f"[Xiaozhi] 鉴权失败: device_id={device_id}")
            await websocket.close(code=4003, reason="Authentication failed")
            return

    if not is_available():
        logger.error("[Xiaozhi] libopus 不可用，拒绝连接（请安装 libopus 或 pyogg）")
        await websocket.close(code=1011, reason="Opus codec unavailable")
        return

    user_agent = websocket.headers.get("user-agent") or ""
    firmware_version = user_agent.split("/", 1)[1].strip() if "/" in user_agent else ""

    is_multi = settings.deploy_mode == "multi"
    user_config = None
    if is_multi:
        try:
            device_key, banned = await _ensure_device(device_id)
        except Exception as e:
            logger.error(f"[Xiaozhi] 设备注册失败: {e}")
            await websocket.close(code=1011, reason="Device register failed")
            return
        if banned:
            await websocket.close(code=4003, reason="Device banned")
            return
        user_config = await _load_user_config(device_key)
    else:
        # 单机模式无需入库，用 MAC 派生稳定 key 供注册表/记忆使用
        device_key = "xiao_" + hashlib.md5(device_id.encode()).hexdigest()[:16]

    acquired = await try_acquire_global_slot(timeout=5.0)
    if not acquired:
        logger.warning(f"[Xiaozhi] 服务过载，拒绝连接: {device_id}")
        await websocket.close(code=1013, reason="Server overloaded")
        return

    trace_id = str(uuid.uuid4())
    with suppress(Exception):
        set_trace_id(trace_id)

    logger.info(
        f"[Xiaozhi] 新连接: device_id={device_id}, key={device_key[:16]}, "
        f"version={firmware_version or 'N/A'}, mode={'multi' if is_multi else 'single'}"
    )

    handler = XiaozhiSessionHandler(
        websocket, device_key, device_id, firmware_version, trace_id
    )
    handler.is_multi_mode = is_multi
    handler.user_config = user_config

    try:
        await handler.initialize()
        await handler.run()
    except WebSocketDisconnect as e:
        logger.info(f"[Xiaozhi] 设备断开: code={e.code}")
    except Exception as e:
        logger.error(f"[Xiaozhi] 会话异常: {e}", exc_info=True)
    finally:
        await handler.cleanup()
        release_global_slot()


__all__ = ["router"]
