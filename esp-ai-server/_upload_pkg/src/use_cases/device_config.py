from __future__ import annotations
from dataclasses import dataclass, field
from typing import Any, List

import asyncio
import base64
import io
import socket
import uuid
from dataclasses import dataclass, field
from typing import Any, List, Optional

from src.infrastructure.config import get_settings, SID_TTS, SID_CONNECTED, SCREEN_WIDTH, SCREEN_HEIGHT
from src.interfaces.tts_gateways import create_tts_gateway, VoiceGenerator
from src.domain.services import MemoryService
from src.domain.entities import Conversation, Message
from src.use_cases.provider_config import (
    DEFAULT_PROVIDERS,
    normalize_provider_blocks,
    resolve_device_service_blocks,
    select_provider_block,
)
from src.use_cases.session_fsm import SessionState

from src.infrastructure.logging import get_logger
logger = get_logger(__name__)

_CHUNK_SIZE = 2048


@dataclass
class DeviceConfig:
    device_id: str = ""
    name: str = ""
    key: str = ""
    api_key: str = ""  # 独立的管理 REST API 密钥（与 WS key 分离）
    asr_provider: str | None = None
    llm_type: str | None = None
    tts_type: str | None = None
    asr_config: dict | None = None
    # TTS 配置：tts_config 为「当前 provider 的扁平块」（兼容既有消费端），
    # tts_config_blocks 保留全部 provider 的完整配置（{"volcengine": {...}}）。
    tts_config: dict | None = None
    tts_config_blocks: dict = field(default_factory=dict)
    # LLM 配置分块：{"openai": {"api_key","base_url","model"}}
    llm_config_blocks: dict = field(default_factory=dict)
    music_config: dict | None = None
    llm_api_key: str | None = None
    llm_base_url: str | None = None
    llm_model: str | None = None
    llm_system_prompt: str | None = None
    mcp_servers: dict | None = None
    rate_limit_rpm: int | None = None
    llm_memory_enabled: bool | None = None
    llm_memory_max_messages: int | None = None
    llm_memory_long_term_enabled: bool | None = None
    llm_memory_long_term_auto_extract: bool | None = None
    ota_enabled: bool = True
    ota_bin_url: str = ""
    ota_version: str = ""
    ota_bin_id: str = ""
    ota_is_official: str = "0"
    disabled_tools: list[str] = field(default_factory=list)
    disabled_mcp_servers: list[str] = field(default_factory=list)
    disabled_mcp_tools: dict = field(default_factory=dict)
    disabled_skills: list[str] = field(default_factory=list)
    skills: list[str] = field(default_factory=list)
    # Agent 模式开关（设备级）：None=未设置（回退服务端默认），"1"=开，"0"=关
    agent_mode: str | None = None
    # 插件商店：设备已安装插件列表（None/空 = 未安装任何插件）
    enabled_plugins: list[str] | None = None
    # 插件配置：{插件名: {配置项: 值}}
    plugin_configs: dict = field(default_factory=dict)
    # 设备屏幕能力（None = 未知，回退固件上报/默认有屏）
    has_display: bool | None = None
    # 设备硬件档案（DIY 板因人而异）：{"screen","keys","extra"}，生成应用时注入写法指南
    hw_profile: dict = field(default_factory=dict)
    wakeup_config: dict | None = None
    # 显示配置（机器人模式 / 屏保），字符串形式与 DB 列一致
    robot_mode: str = "false"
    screensaver_enabled: str = "true"
    screensaver_timeout: str = "30"
    # 省电模式：待机后 dim_sec 秒变暗 50%，再过 off_sec 秒灭屏；唤醒恢复原亮度
    power_save_enabled: str = "false"
    power_save_dim_sec: str = "30"
    power_save_off_sec: str = "60"

    def __post_init__(self) -> None:
        """把服务配置归一化为「分块全量 + 当前 provider 扁平投影」。

        DeviceConfig 有三个构造点（load_devices / websocket_handler / xiaozhi），
        历史上各自手工拼装。只要有一个漏掉「分块 → 扁平」的投影，旧消费端
        （wake_audio / speaker / alarm_manager 里的 ``tts_config.get("api_key")``）
        就会拿到 ``{"volcengine": {...}}`` 这个分块字典，取不到 api_key 而静默
        回退到 .env 默认值。归一化收到这里，任何构造点都不会漏。
        """
        tts_provider = self.tts_type or DEFAULT_PROVIDERS["tts"]
        if self.tts_config_blocks:
            # 调用方给了全量分块：以它为准，把 tts_config 投影成当前 provider 的块
            self.tts_config = select_provider_block(
                self.tts_config_blocks, tts_provider, tts_provider
            )
        elif self.tts_config:
            # 只给了配置本体（可能是旧扁平数据，也可能是分块）：先归一再投影
            self.tts_config_blocks = normalize_provider_blocks(
                self.tts_config, tts_provider
            )
            self.tts_config = select_provider_block(
                self.tts_config_blocks, tts_provider, tts_provider
            )
        if self.llm_config_blocks is None:
            self.llm_config_blocks = {}

    def get_asr_config(self, provider: str) -> dict:
        if self.asr_config and provider in self.asr_config:
            return self.asr_config[provider]
        return {}

    def get_tts_config(self, provider: str | None = None) -> dict:
        """取指定 provider 的 TTS 配置块。

        传 provider 时按块精确取；不传时返回当前生效 provider（tts_type）的块。
        已分块时切换 provider 不会串味；旧扁平数据会被归到默认 provider 名下。
        """
        blocks = self.tts_config_blocks or {}
        if not blocks:
            return dict(self.tts_config or {})
        return select_provider_block(
            blocks, provider or self.tts_type, DEFAULT_PROVIDERS["tts"]
        )

    def get_llm_config(self, provider: str | None = None) -> dict:
        """取指定 provider 的 LLM 凭据（分块优先，旧列兜底）。"""
        blocks = self.llm_config_blocks or {}
        blk = select_provider_block(
            blocks, provider or self.llm_type, DEFAULT_PROVIDERS["llm"]
        )
        return {
            "api_key": blk.get("api_key") or self.llm_api_key or "",
            "base_url": blk.get("base_url") or self.llm_base_url or "",
            "model": blk.get("model") or self.llm_model or "",
        }

    def get_effective_tts_config(self, device_id: str = None) -> dict:
        return self.get_tts_config()

    def get_effective_llm_model(self, device_id: str = None) -> str | None:
        return self.llm_model

    def get_effective_llm_system_prompt(self, device_id: str = None) -> str | None:
        return self.llm_system_prompt

    def get_effective_rate_limit(self, device_id: str = None) -> int | None:
        return self.rate_limit_rpm

    def get_ota_config(self) -> dict:
        return {
            "enabled": self.ota_enabled,
            "bin_url": self.ota_bin_url,
            "version": self.ota_version,
            "bin_id": self.ota_bin_id,
            "is_official": self.ota_is_official,
        }

@dataclass
class DeviceManager:
    devices: dict[str, DeviceConfig] = field(default_factory=dict)

    def resolve(self, key: str) -> DeviceConfig | None:
        if not key:
            return None
        for device_id, cfg in self.devices.items():
            if cfg.key == key:
                cfg.device_id = device_id
                return cfg
        return None

    def has_users(self) -> bool:
        return len(self.devices) > 0

    def has_devices(self) -> bool:
        return len(self.devices) > 0


def load_devices() -> DeviceManager:
    """加载所有设备配置，构建 DeviceManager。

    数据源为 DB（通过 DeviceRepository.load_all_devices_sync）。
    DB 不可用时记录错误日志并返回空 DeviceManager。
    """
    device_data: dict = {}
    try:
        from src.infrastructure.db.repositories.device_repository import DeviceRepository
        device_data = DeviceRepository().load_all_devices_sync() or {}
    except Exception as e:
        logger.error(f"从 DB 加载设备配置失败: {e}")
        device_data = {}

    devices = {}

    for device_id, raw in device_data.items():
        llm = raw.get("llm") or {}
        ota = raw.get("ota", {})

        # TTS/LLM 配置：归一化为按 provider 分块，当前 provider 的块投影给旧消费端
        tts_blocks, tts_current, llm_blocks = resolve_device_service_blocks(raw)

        devices[device_id] = DeviceConfig(
            device_id=device_id,
            name=raw.get("name", ""),
            key=raw.get("key", ""),
            api_key=raw.get("management_api_key", raw.get("api_key", "")),
            asr_provider=raw.get("asr_provider"),
            llm_type=raw.get("llm_type"),
            tts_type=raw.get("tts_type"),
            asr_config=raw.get("asr_config"),
            tts_config=tts_current,
            tts_config_blocks=tts_blocks,
            llm_config_blocks=llm_blocks,
            music_config=raw.get("music_config") or raw.get("music"),
            llm_api_key=llm.get("api_key"),
            llm_base_url=llm.get("base_url"),
            llm_model=llm.get("model"),
            llm_system_prompt=llm.get("system_prompt"),
            mcp_servers=raw.get("mcp_servers"),
            rate_limit_rpm=raw.get("rate_limit_rpm"),
            llm_memory_enabled=llm.get("memory_enabled"),
            llm_memory_max_messages=llm.get("memory_max_messages"),
            llm_memory_long_term_enabled=llm.get("memory_long_term_enabled"),
            llm_memory_long_term_auto_extract=llm.get("memory_long_term_auto_extract"),
            ota_enabled=ota.get("enabled", True),
            ota_bin_url=ota.get("bin_url", ""),
            ota_version=ota.get("version", ""),
            ota_bin_id=ota.get("bin_id", ""),
            ota_is_official=ota.get("is_official", "0"),
            disabled_tools=raw.get("disabled_tools", []),
            disabled_mcp_servers=raw.get("disabled_mcp_servers", []),
            disabled_mcp_tools=raw.get("disabled_mcp_tools", {}),
            disabled_skills=raw.get("disabled_skills", []),
            skills=raw.get("skills", []),
            agent_mode=raw.get("agent_mode"),
            enabled_plugins=raw.get("enabled_plugins"),
            plugin_configs=raw.get("plugin_configs") or {},
            has_display=raw.get("has_display"),
            hw_profile=raw.get("hw_profile") or {},
            wakeup_config=raw.get("wakeup") or raw.get("wakeup_config"),
            robot_mode=raw.get("robot_mode", "false"),
            screensaver_enabled=raw.get("screensaver_enabled", "true"),
            screensaver_timeout=raw.get("screensaver_timeout", "30"),
            power_save_enabled=raw.get("power_save_enabled", "false"),
            power_save_dim_sec=raw.get("power_save_dim_sec", "30"),
            power_save_off_sec=raw.get("power_save_off_sec", "60"),
        )

    if devices:
        logger.info(f"加载了 {len(devices)} 个设备配置")
    return DeviceManager(devices=devices)

