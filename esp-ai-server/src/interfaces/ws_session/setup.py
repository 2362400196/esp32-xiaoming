"""WS 会话初始化：网关创建、Session 组装与设备注册。"""
from __future__ import annotations

import asyncio

from src.infrastructure.config import get_settings
from src.infrastructure.db.repositories.short_term_memory_repo import SqlShortTermMemoryRepository
from src.infrastructure.logging import get_logger, set_device_id, set_session_id, set_trace_id
from src.infrastructure.monitoring import get_metrics
from src.infrastructure.task_manager import background_task
from src.infrastructure.web import get_app, get_device_registry
from src.interfaces.gateways import create_asr_gateway
from src.interfaces.llm_gateways import create_llm_gateway
from src.interfaces.plugin_gateways import (
    create_plugin_asr_gateway,
    create_plugin_llm_gateway,
)
from src.interfaces.tts_factory import build_tts_route
from src.interfaces.tts_gateways import VoiceGenerator
from src.use_cases.session import Session
from src.use_cases.session_fsm import SessionFSM, WSChannel
from src.use_cases.tools_system import PerUserToolManager, _shared_tool_manager

from .helpers import _get_wake_enable_audio

logger = get_logger(__name__)


class SetupMixin:
    """连接初始化相关方法。"""

    def _make_channel(self) -> WSChannel:
        """创建会话通道；不同设备协议可覆盖此方法返回自定义通道。"""
        return WSChannel()

    async def initialize(self) -> None:
        """初始化会话：接收连接、创建网关、Session、启动后台任务

        对应原 handle_websocket 中 websocket.accept() 之后到主循环之前的全部逻辑。
        """
        settings = self.settings
        websocket = self.websocket
        device_key = self.device_key
        device_mac = self.device_mac
        device_firmware_version = self.device_firmware_version
        device_bin_id = self.device_bin_id
        trace_id = self.trace_id

        # 将 trace_id / device_id 写入 contextvar，确保本会话所有日志都携带这些字段。
        # 必须在第一条日志之前设置（下方的 accept 日志即依赖之）。
        try:
            set_trace_id(trace_id)
        except Exception:
            pass
        try:
            set_device_id(device_mac or device_key)
        except Exception:
            pass
        # 业务指标：WebSocket 连接打开
        try:
            get_metrics().track_ws_connection_opened()
        except Exception:
            pass

        is_multi_mode = settings.deploy_mode == "multi"
        self.is_multi_mode = is_multi_mode
        user_config = self.user_config

        await websocket.accept()
        logger.info(f"[WS] Connection accepted for device: {device_key[:16]}")

        channel = self._make_channel()
        fsm = SessionFSM(on_change=lambda s: self._broadcast_device_state(True, s.value))
        channel.bind(websocket)
        self.channel = channel
        self.fsm = fsm

        shared_tool_mgr = getattr(get_app().state, 'shared_tool_manager', _shared_tool_manager)
        shared_tool_mgr.ensure_discovered()
        tool_mgr = PerUserToolManager(shared=shared_tool_mgr, channel=channel, device_id=device_mac)
        tool_mgr.user_config = user_config
        self.tool_mgr = tool_mgr

        if user_config:
            if getattr(user_config, "disabled_tools", None):
                tool_mgr._disabled_tools = set(user_config.disabled_tools)
            # 设备级插件白名单：None/空 = 无限制（插件全部启用），非空 = 仅白名单内生效
            if getattr(user_config, "enabled_plugins", None):
                tool_mgr._enabled_plugins = set(user_config.enabled_plugins)
                logger.info(f"[WS] 设备插件白名单: {sorted(tool_mgr._enabled_plugins)}")
            else:
                logger.info("[WS] 设备插件白名单: 无限制（所有插件启用）")
            # 设备级插件配置（天气 Key 等）
            if getattr(user_config, "plugin_configs", None):
                tool_mgr.plugin_configs = dict(user_config.plugin_configs)
                logger.info(f"[WS] 设备插件配置: {list(tool_mgr.plugin_configs.keys())}")
            # 设备能力：优先固件 URL 上报（has_display=0/1），其次设备配置 has_display；
            # 均缺失时默认有屏（向后兼容，不隐藏任何工具）
            reported = getattr(self, "reported_has_display", None)
            if reported is not None:
                tool_mgr.device_has_display = reported
            elif getattr(user_config, "has_display", None) is not None:
                tool_mgr.device_has_display = bool(user_config.has_display)
            logger.info(f"[WS] 设备屏幕能力: has_display={tool_mgr.device_has_display}")
            if getattr(user_config, "skills", None):
                tool_mgr.active_skills = set(user_config.skills)

        # 设备连接/重连时同步显示配置（机器人模式）。
        # 若设备在离线期间被改过这些配置，指令无法下发，重连后需按服务端 DB 状态重新同步，
        # 否则设备会一直停留在旧的机器人模式状态。
        if user_config:
            display_sync = {
                "robot_mode": "true" if str(getattr(user_config, "robot_mode", "false")) in ("true", "1") else "false",
                "power_save_enabled": "true" if str(getattr(user_config, "power_save_enabled", "false")) in ("true", "1") else "false",
                "power_save_dim_sec": str(getattr(user_config, "power_save_dim_sec", "30") or "30"),
                "power_save_off_sec": str(getattr(user_config, "power_save_off_sec", "60") if getattr(user_config, "power_save_off_sec", None) is not None else "60"),
            }
            try:
                from src.use_cases.sdk.device import send_device_command
                await send_device_command(tool_mgr, "update_config", display_sync)
                logger.info(f"[WS] 已同步显示配置到设备: {display_sync}")
            except Exception as e:
                logger.warning(f"[WS] 同步显示配置失败: {e}")

        # 设备连接/重连时同步设备级音频配置（实时打断开关/唤醒灵敏度）。
        # 与显示配置同理：后台改开关时若设备离线，API 的 WS 推送会被静默跳过
        # （devices.py 里 resolve 不到在线设备就直接 return），DB 已更新而设备
        # NVS 还是旧值。2026-12-05 08:12 VOX3 事故：DB vad_barge_in_enabled=false
        # 但设备仍按 true 跑 VAD 打断，TTS 播放中回声自打断。重连即纠正。
        if device_mac:
            try:
                from src.infrastructure.db.repositories.device_repository import DeviceRepository
                dev_cfg = await DeviceRepository().get_device_config(device_mac)
                if dev_cfg:
                    audio_sync = {
                        "vad_barge_in_enabled": str(dev_cfg.get("vad_barge_in_enabled", "true")),
                        "wake_sensitivity": str(dev_cfg.get("wake_sensitivity", "0.55")),
                    }
                    from src.use_cases.sdk.device import send_device_command
                    await send_device_command(tool_mgr, "update_config", audio_sync)
                    logger.info(f"[WS] 已同步设备音频配置到设备: {audio_sync}")
            except Exception as e:
                logger.warning(f"[WS] 同步设备音频配置失败: {e}")

        user_mcp_servers = user_config.mcp_servers if user_config and user_config.mcp_servers else None
        _disabled_mcp_servers = getattr(user_config, 'disabled_mcp_servers', None) if user_config else None
        _disabled_mcp_tools = getattr(user_config, 'disabled_mcp_tools', None) if user_config else None

        # 调试日志：检查配置加载
        logger.info(f"[WS] MCP config: servers={list(user_mcp_servers.keys()) if user_mcp_servers else None}, disabled_servers={_disabled_mcp_servers}, disabled_tools={_disabled_mcp_tools}")

        startup_tool_mgr = getattr(get_app().state, 'tool_manager', None)
        if user_mcp_servers:
            # 后台初始化 MCP，避免阻塞事件循环导致设备 HTTP 请求超时
            self._mcp_init_task = background_task(
                tool_mgr.initialize_mcp(user_mcp_servers, disabled_servers=_disabled_mcp_servers, disabled_tools=_disabled_mcp_tools),
                name="mcp_init",
            )
        elif startup_tool_mgr and startup_tool_mgr._mcp_tool_map:
            tool_mgr._mcp_clients = startup_tool_mgr._mcp_clients
            tool_mgr._mcp_pools = startup_tool_mgr._mcp_pools
            tool_mgr._circuit_breakers = startup_tool_mgr._circuit_breakers
            # 标记共享全局 MCP 池：设备断连 cleanup 时只清引用、不 close 池
            # （池生命周期归 app.state 全局管理，否则会误杀所有在线设备的 MCP 连接）
            tool_mgr._shares_global_mcp = True
            # 过滤禁用的服务器和工具
            _ds = set(_disabled_mcp_servers or [])
            _dt = _disabled_mcp_tools or {}
            schemas = {}
            tool_map = {}
            for sname, slist in startup_tool_mgr._mcp_tool_schemas.items():
                if sname in _ds:
                    continue
                server_disabled = set(_dt.get(sname, []) or [])
                filtered = [s for s in slist if s["function"]["name"] not in server_disabled]
                schemas[sname] = filtered
            for fname, val in startup_tool_mgr._mcp_tool_map.items():
                if isinstance(val, tuple):
                    sname = val[0]
                    if sname not in _ds and fname not in set(_dt.get(sname, []) or []):
                        tool_map[fname] = val
                else:
                    tool_map[fname] = val
            tool_mgr._mcp_tool_schemas = schemas
            tool_mgr._mcp_tool_map = tool_map
            logger.info(f"[WS] Reusing pre-connected MCP clients ({len(tool_mgr._mcp_tool_map)} tools, filtered)")
        else:
            mcp_cfg = getattr(settings, 'mcp', None)
            if mcp_cfg:
                servers = mcp_cfg.get_servers() if hasattr(mcp_cfg, 'get_servers') else {}
                if servers:
                    # 后台初始化 MCP，避免阻塞事件循环
                    background_task(tool_mgr.initialize_mcp(servers), name="mcp_init")

        asr_client = None
        try:
            # ASR provider 决定用哪个插件（volcengine / tencent …）。
            # 多用户模式取设备配置，单用户模式取 .env 的 ASR_PROVIDER。
            if is_multi_mode and user_config and user_config.asr_provider:
                asr_provider = user_config.asr_provider
            else:
                asr_provider = settings.asr.provider or "volcengine"
            asr_plugin_config = {"provider": asr_provider}
            if is_multi_mode and user_config and user_config.asr_provider:
                user_asr_cfg = user_config.get_asr_config(asr_provider) or {}
                asr_plugin_config.update({
                    "api_key": user_asr_cfg.get("api_key", ""),
                    "resource_id": user_asr_cfg.get("resource_id", "volc.bigasr.sauc.duration"),
                    "model_name": user_asr_cfg.get("model_name", "bigmodel"),
                    # 腾讯云：AppID + SecretID/SecretKey 签名鉴权
                    "app_id": user_asr_cfg.get("app_id", ""),
                    "secret_id": user_asr_cfg.get("secret_id", ""),
                    "secret_key": user_asr_cfg.get("secret_key", ""),
                    "engine_model_type": user_asr_cfg.get("engine_model_type", "16k_zh"),
                })
            else:
                asr_plugin_config.update({
                    "api_key": settings.asr.volcengine_api_key,
                    "resource_id": settings.asr.volcengine_resource_id,
                    "model_name": settings.asr.volcengine_model,
                    "app_id": settings.asr.tencent_app_id,
                    "secret_id": settings.asr.tencent_secret_id,
                    "secret_key": settings.asr.tencent_secret_key,
                    "engine_model_type": settings.asr.tencent_engine,
                })
            # 设备插件白名单决定"可选服务插件是否已安装"：
            # 未安装的第三方 ASR 插件即使已注册 provider，也不能接手本设备的识别，
            # 否则用户只是把 asr_provider 写成 tencent、却没装插件时，会拿空凭据
            # 去调插件而静默失败。传 None 表示单用户/无配置场景不校验。
            _enabled_for_service = (
                getattr(user_config, "enabled_plugins", None) if user_config else None
            )
            asr_client = create_plugin_asr_gateway(
                config=asr_plugin_config,
                enabled_plugins=_enabled_for_service,
            )
            if asr_client is None:
                # 回退到传统网关
                if is_multi_mode and user_config and user_config.asr_provider:
                    asr_provider = user_config.asr_provider
                    user_asr_cfg = user_config.get_asr_config(asr_provider) or {}
                    asr_config = {
                        "provider": asr_provider,
                        "api_key": user_asr_cfg.get("api_key", ""),
                        "resource_id": user_asr_cfg.get("resource_id", "volc.bigasr.sauc.duration"),
                        "model_name": user_asr_cfg.get("model_name", "bigmodel"),
                        "app_id": user_asr_cfg.get("app_id", ""),
                        "secret_id": user_asr_cfg.get("secret_id", ""),
                        "secret_key": user_asr_cfg.get("secret_key", ""),
                        "engine_model_type": user_asr_cfg.get("engine_model_type", "16k_zh"),
                        "enable_pool": user_asr_cfg.get("enable_pool", settings.asr.enable_pool),
                        "no_speech_timeout": user_asr_cfg.get("no_speech_timeout"),
                        "silence_timeout": user_asr_cfg.get("silence_timeout"),
                        "max_concurrency": user_asr_cfg.get("max_concurrency"),
                        "pool_max_size": user_asr_cfg.get("pool_max_size"),
                        "pool_min_size": user_asr_cfg.get("pool_min_size"),
                        "pool_heartbeat_interval": user_asr_cfg.get("pool_heartbeat_interval"),
                        "pool_idle_timeout": user_asr_cfg.get("pool_idle_timeout"),
                        "pool_connection_timeout": user_asr_cfg.get("pool_connection_timeout"),
                    }
                else:
                    asr_config = {
                        "provider": settings.asr.provider,
                        "app_id": settings.asr.tencent_app_id,
                        "secret_id": settings.asr.tencent_secret_id,
                        "secret_key": settings.asr.tencent_secret_key,
                        "engine_model_type": settings.asr.tencent_engine,
                        "api_key": settings.asr.volcengine_api_key,
                        "resource_id": settings.asr.volcengine_resource_id,
                        "model_name": settings.asr.volcengine_model,
                        "enable_pool": settings.asr.enable_pool,
                    }
                asr_client = create_asr_gateway(provider=asr_config["provider"], config=asr_config)
                logger.info(f"[WS] ASR client created (mode={'multi' if is_multi_mode else 'single'})")
            else:
                logger.info("[WS] 使用 ASR 插件网关")
        except Exception as e:
            logger.warning(f"[WS] ASR client initialization failed: {e}")
        if asr_client and getattr(asr_client, 'is_plugin', False):
            asr_client.set_tool_manager(tool_mgr)
        self.asr_client = asr_client

        llm_processor = None
        try:
            # 优先尝试 LLM 服务插件
            # provider 决定调哪个 LLM 插件：设备级 llm_type 优先，其次 .env 的 LLM_PROVIDER
            llm_provider = (
                (getattr(user_config, "llm_type", "") if user_config else "")
                or settings.llm.provider
                or "openai"
            )
            _enabled_for_service = (
                getattr(user_config, "enabled_plugins", None) if user_config else None
            )
            llm_plugin_config = {"provider": llm_provider}
            # 凭据按 provider 从分块配置里取（切到别的 provider 不会读到上一家的 Key）
            _llm_creds = user_config.get_llm_config(llm_provider) if user_config else {}
            # 设备级 LLM 是否已配置：openai 保持旧语义（必须有 api_key，避免把设置页
            # 只保存了默认 base_url/model 的空配置当成生效配置）；其他 provider
            # （如通用 OpenAI 兼容插件）允许 key 为空（本地免鉴权服务），填了
            # base_url 或 model 即视为已配置。
            _use_device_llm = bool(
                is_multi_mode and user_config and (
                    _llm_creds.get("api_key")
                    or (
                        llm_provider != "openai"
                        and (_llm_creds.get("base_url") or _llm_creds.get("model"))
                    )
                )
            )
            if _use_device_llm:
                # 先透传整块配置：插件自述的扩展字段（temperature / max_tokens /
                # extra_headers / extra_body / image_model 等）需要原样到达插件
                llm_plugin_config.update(dict(_llm_creds))
                llm_plugin_config.update({
                    "api_key": _llm_creds.get("api_key") or "",
                    "base_url": _llm_creds.get("base_url") or "",
                    "model": _llm_creds.get("model") or "",
                    "system_prompt": user_config.llm_system_prompt or "",
                    # Agent 模式为设备级开关：None=未设置（运行时回退服务端默认）
                    "agent_mode": getattr(user_config, "agent_mode", None),
                })
            else:
                llm_plugin_config.update({
                    "api_key": settings.llm.api_key,
                    "base_url": settings.llm.base_url,
                    "model": settings.llm.model,
                    "system_prompt": settings.llm.system_prompt,
                    "agent_mode": getattr(user_config, "agent_mode", None) if user_config else None,
                })
            llm_processor = create_plugin_llm_gateway(
                config=llm_plugin_config,
                tool_manager=tool_mgr,
                enabled_plugins=_enabled_for_service,
            )
            if llm_processor is None:
                # 回退到传统网关
                if _use_device_llm:
                    llm_config = {
                        "api_key": _llm_creds.get("api_key") or "",
                        "base_url": _llm_creds.get("base_url") or "",
                        "model": _llm_creds.get("model") or "",
                        "system_prompt": user_config.llm_system_prompt or "",
                        # Agent 模式为设备级开关：None=未设置（网关回退服务端默认）
                        "agent_mode": getattr(user_config, "agent_mode", None),
                    }
                    logger.info(f"[WS] LLM using user_config: api_key={'***' + llm_config['api_key'][-4:] if llm_config['api_key'] else 'EMPTY'}, model={llm_config['model']}")
                else:
                    llm_config = {
                        "api_key": settings.llm.api_key,
                        "base_url": settings.llm.base_url,
                        "model": settings.llm.model,
                        "system_prompt": settings.llm.system_prompt,
                        "agent_mode": getattr(user_config, "agent_mode", None) if user_config else None,
                    }
                    logger.info(f"[WS] LLM using global settings: api_key={'***' + llm_config['api_key'][-4:] if llm_config['api_key'] else 'EMPTY'}")
                llm_processor = create_llm_gateway(config=llm_config, tool_manager=tool_mgr)
            else:
                logger.info("[WS] 使用 LLM 插件网关")
        except Exception as e:
            logger.warning(f"[WS] LLM processor initialization failed: {e}")
            llm_processor = None
        self.llm_processor = llm_processor

        tts_processor = None
        # 设备协议可能要求不同的 TTS 输出格式（小智需要 PCM16/16k → Opus）
        _tts_audio_format = getattr(self, "tts_audio_format", "mp3") or "mp3"
        try:
            # 装配统一走 tts_factory：设备 provider → 取该 provider 的配置块 →
            # 插件优先 → 内置回退。唤醒音频、闹钟播报用的是同一条路由，
            # 两处各写一份装配逻辑必然会漂移（凭据字段还会被写死成火山的）。
            tts_route = build_tts_route(
                user_config,
                sample_rate=self.spk_sample_rate or None,
                audio_format=_tts_audio_format,
                purpose="对话",
            )
            if tts_route is not None:
                tts_processor = tts_route.gateway
                logger.info(
                    f"[WS] 使用{'TTS 插件' if tts_route.is_plugin else '内置 TTS'}网关"
                    f"（provider={tts_route.provider}）"
                )
            else:
                logger.error(
                    "[WS] 该 provider 既无 TTS 插件也无内置网关，本次会话将无语音输出"
                )
        except Exception as e:
            logger.warning(f"[WS] TTS processor initialization failed: {e}")
            tts_processor = None
        self.tts_processor = tts_processor

        voice_generator = VoiceGenerator()
        self.voice_generator = voice_generator

        # 性能优化：将 LTM 服务、Growth 系统、Skill catalog 预渲染三个独立任务并行化
        # 这三个任务之间没有依赖关系，串行执行耗时 ~100-200ms，并行后 ~50-80ms

        async def _init_ltm_service():
            _ltm = None
            try:
                from src.infrastructure.db.repositories.ltm_repository import SqlLongTermMemoryRepository
                from src.use_cases.memory import LongTermMemoryServiceImpl
                _ltm_repo = SqlLongTermMemoryRepository()
                _llm_cfg = getattr(settings, "llm", None)
                _ltm = LongTermMemoryServiceImpl(
                    repository=_ltm_repo,
                    scan_limit=getattr(_llm_cfg, "memory_ltm_scan_limit", 50) or 50,
                    catalog_labels=getattr(_llm_cfg, "memory_ltm_catalog_labels", 20) or 20,
                    inject_limit=getattr(_llm_cfg, "memory_ltm_inject_limit", 3) or 3,
                    recall_limit=getattr(_llm_cfg, "memory_ltm_recall_limit", 8) or 8,
                    recency_half_life_days=getattr(
                        _llm_cfg, "memory_ltm_recency_half_life_days", 14.0
                    ) or 14.0,
                )
            except Exception as e:
                logger.debug(f"[WS] 长期记忆服务初始化失败: {e}")
            return _ltm

        async def _init_growth_system(ltm_svc):
            _growth = None
            try:
                # 成长系统是可选插件：未加载或未加入设备插件白名单时不得运行，
                # 否则即使后台显示「未安装」，也会照常自动总结日记/画像。
                from src.infrastructure.plugin_loader import (
                    get_loaded_plugins,
                    is_optional_plugin,
                    is_system_plugin,
                )
                if "growth" not in get_loaded_plugins():
                    logger.info("[WS] 成长系统插件未加载，跳过初始化")
                    return None
                if is_optional_plugin("growth") and not is_system_plugin("growth"):
                    _enabled = getattr(user_config, "enabled_plugins", None) if user_config else None
                    if not _enabled or "growth" not in _enabled:
                        logger.info("[WS] 成长系统插件未启用（不在设备插件白名单），跳过初始化")
                        return None
                from src.plugins.growth.engine import GrowthSystem
                _growth = GrowthSystem(
                    data_dir="src/data",
                    llm_call_func=self._llm_call_for_growth,
                    memory_service=ltm_svc,
                )
                logger.info(f"[WS] Growth system initialized for device: {device_key[:16]}, cooldown={self._growth_cooldown_seconds}s")
            except Exception as e:
                logger.warning(f"[WS] Growth system initialization failed: {e}")
            return _growth

        def _precompute_skill_catalog():
            try:
                # 技能系统是可选插件：未加载或不在设备插件白名单时，不注入技能目录
                from src.infrastructure.plugin_loader import (
                    get_loaded_plugins,
                    is_optional_plugin,
                    is_system_plugin,
                )
                if "skill_system" not in get_loaded_plugins():
                    return ""
                if is_optional_plugin("skill_system") and not is_system_plugin("skill_system"):
                    _enabled = getattr(user_config, "enabled_plugins", None) if user_config else None
                    if not _enabled or "skill_system" not in _enabled:
                        logger.info("[WS] 技能系统插件未启用（不在设备插件白名单），跳过技能目录注入")
                        return ""
                from src.use_cases import skill_system
                _skills = getattr(user_config, 'skills', None) if user_config else None
                _disabled = getattr(user_config, 'disabled_skills', None) if user_config else None
                return skill_system.render_skills_catalog(
                    device_id=device_key,
                    skills=_skills,
                    disabled_skills=_disabled,
                )
            except Exception as e:
                logger.debug(f"[WS] Skill catalog pre-render failed: {e}")
                return ""

        # ── 组合根：创建AI成长系统 ────────────────────────
        self._growth_cooldown_seconds = settings.growth_cooldown_seconds  # 从配置读取冷却时间

        # 并行执行：LTM 服务初始化 + Skill catalog 预渲染
        # 使用 asyncio.gather 而非 create_task，便于测试 mock
        _ltm_service, _precomputed_skill_catalog = await asyncio.gather(
            _init_ltm_service(),
            asyncio.to_thread(_precompute_skill_catalog),
        )
        self._ltm_service = _ltm_service
        tool_mgr.ltm_service = _ltm_service

        # Growth 系统依赖 LTM 服务，在 LTM 完成后启动
        self._growth_system = await _init_growth_system(_ltm_service)

        _settings = get_settings()
        # 无人说话超时：设备级 asr_config 优先，回退全局
        _no_speech_timeout = _settings.asr.no_speech_timeout
        _silence_timeout = _settings.asr.silence_timeout
        if is_multi_mode and user_config and user_config.asr_provider:
            _uasr = user_config.get_asr_config(user_config.asr_provider) or {}
            if _uasr.get("no_speech_timeout") is not None:
                _no_speech_timeout = _uasr["no_speech_timeout"]
            if _uasr.get("silence_timeout") is not None:
                _silence_timeout = _uasr["silence_timeout"]
        session = Session(
            device_id=device_key,
            ltm_service=_ltm_service,
            channel=channel,
            fsm=fsm,
            voice_generator=voice_generator,
            llm_processor=llm_processor,
            tts_processor=tts_processor,
            asr_client=asr_client,
            tool_mgr=tool_mgr,
            user_config=user_config,
            client_max_buffer=self.client_audio_buffer_size,
            no_speech_timeout=_no_speech_timeout,
            silence_timeout=_silence_timeout,
            memory_repository=SqlShortTermMemoryRepository(),
        )

        session.trace_id = trace_id
        self.session = session

        # 将 session_id 写入 contextvar，使后续日志（含 Pipeline/ASR/LLM/TTS）携带 session_id
        try:
            set_session_id(session.session_id)
        except Exception:
            pass

        # 预渲染 skill catalog（已在上面并行任务中完成，直接使用结果）
        if _precomputed_skill_catalog:
            session._precomputed_skill_catalog = _precomputed_skill_catalog
            logger.info(f"[WS] Skill catalog pre-rendered ({len(_precomputed_skill_catalog)} chars)")

        registry = get_device_registry()
        if registry:
            mac_addr = device_mac
            await registry.register(
                device_key, channel, session, fsm,
                user_config=user_config,
                asr_client=asr_client,
                tool_manager=tool_mgr,
                mac=mac_addr,
                firmware_version=device_firmware_version,
                bin_id=device_bin_id,
            )

        # 设备上线 → 推送 Web 前端
        self._broadcast_device_state(True, "idle")

        if asr_client:
            background_task(session.pre_connect_asr(), name="pre_connect_asr")

        # 预热唤醒音频缓存，避免首次唤醒时 585ms TTS 合成延迟
        if _get_wake_enable_audio(settings, user_config):
            wam = getattr(get_app().state, 'wake_audio_manager', None)
            if wam:
                background_task(wam.ensure_cache(user_config=user_config), name="wake_audio_cache")

        # 启动空闲保活任务
        self.keepalive_task = background_task(self.idle_keepalive(), name="idle_keepalive")

        await channel.send_json({"type": "play_audio_ws_conntceed"})
        logger.info(f"[WS] Sent play_audio_ws_conntceed, waiting for device response...")

