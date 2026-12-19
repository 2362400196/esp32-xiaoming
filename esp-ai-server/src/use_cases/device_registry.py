from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import socket
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, List, Optional

from src.infrastructure.config import get_settings, SID_TTS, SID_CONNECTED, SCREEN_WIDTH, SCREEN_HEIGHT
from src.infrastructure.logging import get_logger
from src.interfaces.tts_gateways import create_tts_gateway, VoiceGenerator
from src.domain.services import MemoryService
from src.domain.entities import Conversation, Message
from src.use_cases.session_fsm import SessionState
from src.use_cases.sdk.events import publish, EVENT_DEVICE_ONLINE, EVENT_DEVICE_OFFLINE

logger = get_logger(__name__)

_CHUNK_SIZE = 2048


async def _notify_intercom_presence(device_id: str) -> None:
    """设备上下线后通知其好友刷新好友名单（好友页/聊天页在线状态实时更新）。

    延迟导入避免 use_cases 内部循环依赖；异常只记日志，不影响注册流程。
    """
    try:
        from src.use_cases.intercom import get_intercom_manager

        await get_intercom_manager().notify_presence(device_id)
    except Exception as e:
        logger.debug(f"[DeviceRegistry] 推送好友在线状态失败: {e}")


class DeviceRegistry:
    """设备注册表（优化支持500+并发）- 使用高效索引和无锁读取"""
    
    def __init__(self):
        self._devices: dict = {}
        self._mac_index: dict = {}
        self._lock = asyncio.Lock()
        self._stats = {
            "register_count": 0,
            "unregister_count": 0,
            "lookup_count": 0,
        }
        # 后台任务引用（防止被 GC 回收导致协程中途取消且无告警）
        self._bg_tasks: set = set()

    async def register(
        self,
        device_id: str,
        channel,
        session,
        fsm,
        user_config=None,
        asr_client=None,
        tool_manager=None,
        mac: str = "",
        firmware_version: str = "",
        bin_id: str = "",
    ):
        async with self._lock:
            # 清理旧条目（设备重连时避免资源泄漏）
            old_device = self._devices.get(device_id)
            if old_device:
                logger.info(f"[DeviceRegistry] 设备 {device_id} 重连，清理旧条目")
                old_mac = old_device.get("mac", "")
                if old_mac and old_mac in self._mac_index:
                    del self._mac_index[old_mac]
                # 异步清理旧资源（不阻塞注册）
                try:
                    old_session = old_device.get("session")
                    if old_session and hasattr(old_session, "cancel_event"):
                        old_session.cancel_event.set()
                    old_tm = old_device.get("tool_manager")
                    if old_tm and hasattr(old_tm, "cleanup"):
                        _t = asyncio.create_task(old_tm.cleanup())
                        self._bg_tasks.add(_t)
                        _t.add_done_callback(self._bg_tasks.discard)
                    old_channel = old_device.get("channel")
                    if old_channel:
                        _t2 = asyncio.create_task(old_channel.close())
                        self._bg_tasks.add(_t2)
                        _t2.add_done_callback(self._bg_tasks.discard)
                except Exception as e:
                    logger.warning(f"[DeviceRegistry] 清理旧设备资源异常: {e}")

            self._devices[device_id] = {
                "channel": channel,
                "session": session,
                "fsm": fsm,
                "user_config": user_config,
                "asr_client": asr_client,
                "tool_manager": tool_manager,
                "llm_processor": getattr(session, "llm_processor", None),
                "mac": mac,
                "firmware_version": firmware_version,
                "bin_id": bin_id,
                "ota_updating": False,
                "ota_progress": 0.0,
                "pending_ota": None,
                "last_ota_url": "",
                "pending_wifi_config": None,
                "pending_instruct": None,
                # 设备握手上报的指令清单（含等级/资源），为空表示用内置兜底清单
                "device_commands": None,
                # 设备握手上报的板型信息（板名/屏幕宽高/音频编解码器/扩展组件）
                "device_info": None,
                "register_time": time.time(),
            }
            if mac:
                self._mac_index[mac] = device_id
            self._stats["register_count"] += 1
            logger.info(f"[DeviceRegistry] 已注册设备: key={device_id} mac={mac or device_id}, firmware={firmware_version}, 总数: {len(self._devices)}")

        # 后台落库设备在线状态（devices.last_seen / is_online，管理后台展示用）
        _t = asyncio.create_task(self._sync_online_state(device_id, True))
        self._bg_tasks.add(_t)
        _t.add_done_callback(self._bg_tasks.discard)

        # 好友在线状态实时推送：上线后通知其好友刷新名单（不阻塞注册）
        _tn = asyncio.create_task(_notify_intercom_presence(mac or device_id))
        self._bg_tasks.add(_tn)
        _tn.add_done_callback(self._bg_tasks.discard)

        # 注册成功 → 发布设备上线事件（publish 内部容错，不影响注册流程）
        publish(EVENT_DEVICE_ONLINE, device_id=device_id)

    async def _sync_online_state(self, device_id: str, online: bool) -> None:
        """同步设备在线状态到数据库（last_seen + is_online），失败仅记日志"""
        try:
            import time as _time
            from src.infrastructure.db.session import get_session_ctx
            from src.infrastructure.db.models.device import DeviceModel
            from sqlalchemy import or_, select as _select
            async with get_session_ctx() as session:
                row = (await session.execute(
                    _select(DeviceModel).where(
                        or_(DeviceModel.device_key == device_id, DeviceModel.device_id == device_id)
                    )
                )).scalar_one_or_none()
                if row:
                    row.last_seen = _time.time()
                    row.is_online = online
                    session.add(row)
        except Exception as e:
            logger.debug(f"[DeviceRegistry] 更新设备在线状态失败: {e}")

    async def unregister(self, device_id: str, session=None):
        """注销设备。

        Args:
            device_id: 设备 key
            session: 调用方持有的 session 对象，用于属主校验。
                     传入时与注册表中当前条目的 session 做 ``is`` 比对：
                     不一致说明是旧会话迟到的清理（重连竞态），跳过注销，避免误杀新会话；
                     传 None 保持旧行为（无条件注销，兼容其他调用点）。
        """
        async with self._lock:
            if device_id not in self._devices:
                return

            device = self._devices[device_id]
            mac = device.get("mac", "")

            # 属主校验：注册表中的 session 已被新会话覆盖 → 旧会话迟到的 cleanup，跳过
            if session is not None and device.get("session") is not session:
                logger.debug(
                    f"[DeviceRegistry] 设备 {device_id} 已被新会话接管，跳过旧会话的注销"
                )
                return

            logger.info(f"[DeviceRegistry] 开始注销设备: key={device_id}")

            try:
                session = device.get("session")
                if session and hasattr(session, "cancel_event"):
                    session.cancel_event.set()

                # 关闭设备的 LLM 网关（释放 AsyncOpenAI 的 SSL 连接，
                # 避免进程退出时 GC 在已关闭的事件循环上报错）
                llm_processor = None
                if session is not None:
                    llm_processor = getattr(session, "llm_processor", None)
                if llm_processor is not None and hasattr(llm_processor, "aclose"):
                    try:
                        await asyncio.wait_for(llm_processor.aclose(), timeout=2.0)
                    except Exception as e:
                        logger.debug(f"[DeviceRegistry] 关闭 LLM 网关异常: {e}")

                tool_manager = device.get("tool_manager")
                if tool_manager and hasattr(tool_manager, "cleanup"):
                    try:
                        await asyncio.wait_for(tool_manager.cleanup(), timeout=2.0)
                    except Exception as e:
                        logger.warning(f"[DeviceRegistry] 关闭 MCP 客户端异常: {e}")

                channel = device.get("channel")
                if channel:
                    await channel.close()

            except Exception as e:
                logger.warning(f"[DeviceRegistry] 清理设备资源时异常: {e}")
            finally:
                del self._devices[device_id]
                if mac and mac in self._mac_index:
                    del self._mac_index[mac]
                self._stats["unregister_count"] += 1
                logger.info(f"[DeviceRegistry] 已注销设备: {device_id}, 剩余: {len(self._devices)}")
                # 实际删除后 → 发布设备离线事件（publish 内部容错）
                publish(EVENT_DEVICE_OFFLINE, device_id=device_id)

            # 后台落库离线状态（在锁外执行，避免持锁做 DB IO）
            _t = asyncio.create_task(self._sync_online_state(device_id, False))
            self._bg_tasks.add(_t)
            _t.add_done_callback(self._bg_tasks.discard)

            # 好友在线状态实时推送：下线后通知其好友刷新名单
            _tn = asyncio.create_task(_notify_intercom_presence(mac or device_id))
            self._bg_tasks.add(_tn)
            _tn.add_done_callback(self._bg_tasks.discard)

    def get(self, device_id: str):
        self._stats["lookup_count"] += 1
        return self._devices.get(device_id)

    def get_by_mac(self, mac: str):
        self._stats["lookup_count"] += 1
        api_key = self._mac_index.get(mac)
        if api_key:
            return self._devices.get(api_key)
        return self._devices.get(mac)

    def resolve(self, device_id: str):
        self._stats["lookup_count"] += 1
        api_key = self._mac_index.get(device_id)
        if api_key:
            return self._devices.get(api_key)
        return self._devices.get(device_id)

    def has(self, device_id: str) -> bool:
        return device_id in self._devices

    def get_all_ids(self) -> list[str]:
        return list(self._devices.keys())

    def find_by_channel(self, channel):
        """按 channel 对象反查设备记录（插件 speak_direct 老接口缺 user_config 时兜底用）。"""
        if channel is None:
            return None
        for d in self._devices.values():
            if d.get("channel") is channel:
                return d
        return None

    def count(self) -> int:
        return len(self._devices)

    def get_all_sessions(self):
        return [d["session"] for d in self._devices.values() if d.get("session")]

    async def close_all(self) -> None:
        """关闭所有设备连接（服务端退出时调用，避免残留 WebSocket/SSL 连接）。"""
        devices = list(self._devices.values())
        for d in devices:
            try:
                session = d.get("session")
                if session and hasattr(session, "cancel_event"):
                    session.cancel_event.set()
                # 关闭设备的 LLM 网关（释放 AsyncOpenAI 的 SSL 连接）
                llm_processor = getattr(session, "llm_processor", None) if session else None
                if llm_processor is not None and hasattr(llm_processor, "aclose"):
                    try:
                        await asyncio.wait_for(llm_processor.aclose(), timeout=2.0)
                    except Exception as e:
                        logger.debug(f"[DeviceRegistry] 关闭 LLM 网关异常: {e}")
                channel = d.get("channel")
                if channel and hasattr(channel, "close"):
                    await channel.close()
            except Exception as e:
                logger.warning(f"[DeviceRegistry] 关闭设备连接异常: {e}")
        self._devices.clear()
        self._mac_index.clear()
        if devices:
            logger.info(f"[DeviceRegistry] 已关闭 {len(devices)} 个设备连接")
    
    def get_stats(self) -> dict:
        return {
            "total_devices": len(self._devices),
            "mac_index_size": len(self._mac_index),
            **self._stats,
        }

    def update_ota_progress(self, device_id: str, progress: float):
        device = self.resolve(device_id)
        if device:
            device["ota_progress"] = progress
            if progress >= 100:
                device["ota_updating"] = False
            logger.debug(f"[OTA] 设备 {device_id} 升级进度: {progress}%")

    def set_device_commands(self, device_id: str, commands: list) -> None:
        """存设备握手上报的指令清单。

        设备上报的是精简条目 {"id","lv","param","res","desc"}；这里只存不解析，
        解析交给 use_cases.device_capabilities，避免把格式知识塞进注册表。
        注意 param（参数形态 0/1/2/3）必须原样留着——服务端下发指令时靠它
        决定 data 怎么编码，丢了就只能退回「参数个数」启发式（已知会猜错）。
        """
        device = self.resolve(device_id)
        if not device:
            logger.warning(f"[DeviceRegistry] 收到未注册设备的指令清单: {device_id}")
            return
        valid = [c for c in (commands or []) if isinstance(c, dict) and c.get("id")]
        device["device_commands"] = valid
        logger.info(
            f"[DeviceRegistry] 设备 {device_id} 上报指令清单: {len(valid)} 条"
            + ("" if valid else "（空，将用内置兜底）")
        )

    def get_device_commands(self, device_id: str) -> list | None:
        """取设备上报的清单；未上报返回 None（调用方回退内置兜底）。"""
        device = self.resolve(device_id)
        if not device:
            return None
        return device.get("device_commands") or None

    def set_device_info(self, device_id: str, info: dict) -> None:
        """存设备握手上报的板型信息（device_info 消息）。

        只留用得上的字段，宽高做范围校验：非法值直接丢掉，读取方（如
        video_player）按默认 240x240 兜底。老固件没有这条消息就一直是 None。
        """
        device = self.resolve(device_id)
        if not device or not isinstance(info, dict):
            return
        clean = {
            "name": str(info.get("name") or "")[:64],
            "display": str(info.get("display") or "")[:16],
            "audio_codec": str(info.get("audio_codec") or "")[:16],
            "extras": info.get("extras") if isinstance(info.get("extras"), list) else [],
        }
        for key in ("display_w", "display_h"):
            try:
                value = int(info.get(key))
            except (TypeError, ValueError):
                continue
            if 0 < value <= 4096:
                clean[key] = value
        device["device_info"] = clean
        logger.info(
            f"[DeviceRegistry] 设备 {device_id} 上报板型: "
            f"{clean['display'] or 'unknown'} {clean.get('display_w')}x{clean.get('display_h')}"
        )

    def get_device_info(self, device_id: str) -> dict:
        """取设备上报的板型信息；未上报返回空字典（调用方自行兜底）。"""
        device = self.resolve(device_id)
        if not device:
            return {}
        return device.get("device_info") or {}

    def set_ota_updating(self, device_id: str, updating: bool):
        device = self.resolve(device_id)
        if device:
            device["ota_updating"] = updating
            if updating:
                device["ota_progress"] = 0.0
            logger.info(f"[OTA] 设备 {device_id} OTA状态: {'升级中' if updating else '空闲'}")

    def set_pending_ota(self, device_id: str, ota_command: Optional[dict]):
        device = self.resolve(device_id)
        if device:
            device["pending_ota"] = ota_command
            if ota_command:
                logger.info(f"[OTA] 设备 {device_id} 已设置待推送OTA: {ota_command}")
            else:
                logger.info(f"[OTA] 设备 {device_id} 已清除待推送OTA")

    def get_pending_ota(self, device_id: str) -> Optional[dict]:
        device = self.resolve(device_id)
        if device:
            return device.get("pending_ota")
        return None

    def set_pending_wifi_config(self, device_id: str, config: Optional[dict]):
        device = self.resolve(device_id)
        if device:
            device["pending_wifi_config"] = config
            if config:
                logger.info(f"[Wifi] 设备 {device_id} 已设置待推送WiFi配置: {config.get('wifi_name', '')}")
            else:
                logger.info(f"[Wifi] 设备 {device_id} 已清除待推送WiFi配置")

    def get_pending_wifi_config(self, device_id: str) -> Optional[dict]:
        device = self.resolve(device_id)
        if device:
            return device.get("pending_wifi_config")
        return None

    def set_pending_instruct(self, device_id: str, command: Optional[dict]):
        device = self.resolve(device_id)
        if device:
            device["pending_instruct"] = command
            if command:
                logger.info(f"[Instruct] 设备 {device_id} 已设置待推送指令: {command.get('command_id', '')}")
            else:
                logger.info(f"[Instruct] 设备 {device_id} 已清除待推送指令")

    def get_pending_instruct(self, device_id: str) -> Optional[dict]:
        device = self.resolve(device_id)
        if device:
            return device.get("pending_instruct")
        return None
