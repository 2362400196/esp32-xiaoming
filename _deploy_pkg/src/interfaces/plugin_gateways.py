"""插件网关包装器

实现与现有网关（OpenAILLMGateway / VolcEngineTTSGateway / BaseASRGateway）
相同的接口，但委托给 ServicePluginAdapter。

设计目标：
  插件开发者只需在 plugin.py 中实现工具函数，框架通过此包装器透明集成。
  Session/Pipeline 代码无需修改，因为包装器实现了相同的 duck-typing 接口。
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, AsyncIterator, Optional

from src.infrastructure.logging import get_logger
from src.infrastructure.monitoring import get_metrics
from src.interfaces.service_plugin_adapter import (
    call_llm_chat,
    call_tts_synthesize,
    create_asr_session,
    prewarm_asr,
    ASRPluginSession,
    has_llm_plugin,
    has_tts_plugin,
    has_asr_plugin,
)
from src.interfaces.tts_gateways import TTSSynthEvent
from src.use_cases.pipeline import (
    LLM_ERROR_PREFIX,
    LLM_RETRYABLE_MARKERS,
    llm_stream_error_token,
)

logger = get_logger(__name__)

# 连接类错误的重试次数（含首次）。只在前几个 token 还没吐出去时重试，
# 一旦已经出声就不能重放，否则用户会听到重复的半句话。
_LLM_MAX_ATTEMPTS = 3
# 第 n 次失败后的等待：0.4s、0.9s。够让瞬时的代理/网络抖动过去，又不会让用户等太久。
_LLM_RETRY_BACKOFF = (0.4, 0.9)


def _is_retryable_llm_error(text: str) -> bool:
    low = text.lower()
    return any(marker in low for marker in LLM_RETRYABLE_MARKERS)

# ═══════════════════════════════════════════════════════════════
# LLM 插件网关
# ═══════════════════════════════════════════════════════════════


class PluginLLMGateway:
    """LLM 插件网关包装器

    实现与 OpenAILLMGateway 兼容的 duck-typing 接口：
      - stream_chat(messages, user_config, device_id) -> AsyncIterator[str]
      - generate(messages, **kwargs) -> str
      - system_prompt / tool_manager 属性
      - _resolve_config(user_config, device_id) -> (None, None, system_prompt)

    Pipeline 和 Growth 系统可直接使用此对象，无需区分是插件还是直连模式。
    """

    def __init__(self, config: dict | None = None, tool_manager=None):
        self.config = dict(config or {})
        self.tool_manager = tool_manager
        self.system_prompt = (config or {}).get("system_prompt", "")
        # provider 决定调用哪个 LLM 插件（openai / deepseek / 第三方 …）。
        # 不传就会退化成"第一个注册的插件"，装了第二个 provider 后所有设备
        # 都会被它接管——与 ASR 是同一类问题。
        self.provider = (self.config.get("provider") or "").strip() or None
        # 进度心跳：pipeline 启动时挂进来。工具调用参数是插件内部流式累积的，
        # 那一段既不产出 token 也不产出音频，pipeline 只看得到"没动静"，
        # 长代码生成会被 30s 硬超时误杀（2026-12-05 实测：写大鱼吃小鱼 23s 被杀）。
        self._progress_hook = None

    def set_progress_hook(self, fn) -> None:
        """注册进度心跳回调（由 ConversationPipeline 在 run() 时挂载）。"""
        self._progress_hook = fn

    def _tick(self) -> None:
        """刷新一次进度心跳。回调异常绝不影响主流程。"""
        _fn = self._progress_hook
        if _fn is None:
            # 插桩：心跳从未被 pipeline 挂载时一次性报警——没有这条，
            # "tick 空转导致 30s 死线砍轮"会被完全掩盖
            if not getattr(self, "_tick_warned", False):
                self._tick_warned = True
                logger.warning("[PluginLLM] 进度心跳未挂载（_progress_hook=None），tick 将空转")
            return
        try:
            _fn()
        except Exception:
            pass

    def _resolve_config(self, user_config=None, device_id=None):
        """返回 (None, None, system_prompt)

        插件模式下没有 OpenAI client，返回 None 让调用方（如 Growth 系统）
        回退到 stream_chat 路径。
        """
        sp = self.system_prompt
        if user_config:
            if hasattr(user_config, "llm_system_prompt") and user_config.llm_system_prompt:
                sp = user_config.llm_system_prompt
        return None, None, sp

    async def stream_chat(self, messages, user_config=None, device_id=None):
        """流式对话 - 委托给 LLM 服务插件

        注意：与 OpenAILLMGateway.stream_chat 不同，此方法不处理工具调用链。
        插件目前只返回纯文本。如需工具调用支持，可在插件内部实现或后续扩展。
        """
        config = self._build_plugin_config(user_config)
        _start = time.time()
        _status = "success"
        # 计费：收集本轮 tokens，流结束后暴露给 pipeline
        _usage_sink: dict = {}

        emitted = False          # 是否已经向 pipeline 吐过正文
        err_token: str | None = None
        try:
            for attempt in range(1, _LLM_MAX_ATTEMPTS + 1):
                err_token = None
                try:
                    async for token in call_llm_chat(messages, config, self.tool_manager,
                                                     provider=self.provider,
                                                     usage_sink=_usage_sink,
                                                     progress_hook=self._tick):
                        if token.startswith(LLM_ERROR_PREFIX):
                            err_token = token
                            break
                        emitted = True
                        yield token
                except Exception as e:
                    logger.error(f"[PluginLLM] stream_chat 异常（第 {attempt} 次）: {e}")
                    err_token = llm_stream_error_token(e)

                if err_token is None:
                    break  # 正常结束

                # 402 之类已经转成正常播报文本的，不走错误分支
                if not err_token.startswith(LLM_ERROR_PREFIX):
                    yield err_token
                    break

                retryable = _is_retryable_llm_error(err_token)
                if emitted or not retryable or attempt >= _LLM_MAX_ATTEMPTS:
                    _status = "error"
                    logger.warning(f"[PluginLLM] {err_token}（已重试 {attempt - 1} 次，放弃）")
                    yield err_token
                    break

                delay = _LLM_RETRY_BACKOFF[min(attempt - 1, len(_LLM_RETRY_BACKOFF) - 1)]
                logger.warning(
                    f"[PluginLLM] LLM 连接失败（第 {attempt}/{_LLM_MAX_ATTEMPTS} 次），"
                    f"{delay:.1f}s 后重试: {err_token}"
                )
                # 重试期间也要喂心跳，否则 pipeline 的 30s 硬超时会把整轮判死
                self._tick()
                await asyncio.sleep(delay)
                self._tick()
        finally:
            try:
                get_metrics().track_llm_request("plugin", _status, time.time() - _start)
            except Exception:
                pass
            # 计费：暴露本轮累计 tokens，供 pipeline 读取
            self.last_prompt_tokens = _usage_sink.get("input_tokens", 0)
            self.last_completion_tokens = _usage_sink.get("output_tokens", 0)
            self.last_cache_hit_tokens = _usage_sink.get("cache_hit_tokens", 0)

    async def generate(self, messages, **kwargs):
        """非流式生成 - 收集所有 token 后返回完整文本。

        nudges=False：不插入"让我想一想 / 还在弄"之类口头安抚。这个方法主要给
        后台 Agent 代码生成用，安抚话术会被拼进产物（现场事故：Lua 源码开头多出
        "让我想一想。"，校验白烧两轮）。对话场景走 stream_chat，那边照旧。
        """
        result = ""
        config = self._build_plugin_config(kwargs.get("user_config"))
        async for token in call_llm_chat(messages, config, self.tool_manager,
                                         provider=self.provider, nudges=False):
            if not token.startswith("[LLM"):
                result += token
        return result or "LLM not configured"

    def _build_plugin_config(self, user_config=None) -> dict:
        config = dict(self.config)
        if user_config:
            if hasattr(user_config, "llm_api_key") and user_config.llm_api_key:
                config["api_key"] = user_config.llm_api_key
            if hasattr(user_config, "llm_base_url") and user_config.llm_base_url:
                config["base_url"] = user_config.llm_base_url
            if hasattr(user_config, "llm_model") and user_config.llm_model:
                config["model"] = user_config.llm_model
            if hasattr(user_config, "llm_system_prompt") and user_config.llm_system_prompt:
                config["system_prompt"] = user_config.llm_system_prompt
        return config


# ═══════════════════════════════════════════════════════════════
# TTS 插件网关
# ═══════════════════════════════════════════════════════════════


class PluginTTSSession:
    """TTS 插件会话

    实现与 VolcEngineTTS session 兼容的接口：
      - synthesize(text, cancel_event) -> AsyncIterator[TTSSynthEvent]
      - close()
    """

    def __init__(self, config: dict | None = None, tool_manager=None):
        self._config = config or {}
        self._tool_manager = tool_manager
        # provider 决定用哪个 TTS 插件；不传会退化成"第一个注册的插件"
        self.provider = (self._config.get("provider") or "").strip() or None

    async def synthesize(self, text: str, cancel_event=None, **kwargs) -> AsyncIterator[TTSSynthEvent]:
        """流式合成 - 委托给 TTS 服务插件，逐事件产出（audio/subtitle）"""
        try:
            async for event in call_tts_synthesize(
                text, self._config, self._tool_manager,
                provider=self.provider,
            ):
                if cancel_event and cancel_event.is_set():
                    break
                if event:
                    yield event
        except Exception as e:
            logger.error(f"[PluginTTS] synthesize 异常: {e}")

    async def close(self):
        pass


class PluginTTSGateway:
    """TTS 插件网关包装器

    实现与 VolcEngineTTSGateway 兼容的 duck-typing 接口：
      - create_session(cancel_event, tool_manager) -> PluginTTSSession
    """

    def __init__(self, config: dict | None = None):
        self.config = dict(config or {})
        # provider 决定用哪个 TTS 插件（volcengine / 第三方 …），与 ASR/LLM 同规则
        self.provider = (self.config.get("provider") or "").strip() or None
        # 供 pipeline 的 Sender/_audio_duration_ms 判断帧格式（3.0 可原生输出 pcm）
        self.audio_format = str(self.config.get("audio_format") or "mp3").lower()
        try:
            self.sample_rate = int(self.config.get("sample_rate") or 24000)
        except (TypeError, ValueError):
            self.sample_rate = 24000

    async def create_session(self, cancel_event=None, tool_manager=None):
        """创建 TTS 合成会话"""
        return PluginTTSSession(config=self.config, tool_manager=tool_manager)


# ═══════════════════════════════════════════════════════════════
# ASR 插件网关
# ═══════════════════════════════════════════════════════════════


class PluginASRGateway:
    """ASR 插件网关包装器

    实现与 BaseASRGateway 兼容的 duck-typing 接口。
    注意：此网关不管理 WebSocket 连接，所有 WS 逻辑在插件内部。
    Session.py 的 _asr_streaming_loop 会检测 is_plugin 标志并走专有路径。

    属性:
      is_plugin: True，供 Session.py 检测
      binary_protocol: False，插件内部处理二进制协议
    """

    is_plugin: bool = True
    binary_protocol: bool = False
    _enable_pool: bool = False

    def __init__(self, config: dict | None = None):
        self.config = config or {}
        # provider 决定用哪个 ASR 插件（volcengine / tencent ...）；
        # 不传时由适配器回退到"第一个注册的插件"
        self.provider = (self.config.get("provider") or "").strip() or None
        self._plugin_session: ASRPluginSession | None = None
        self._tool_manager = None
        self._audio_ended: bool = False          # 音频发送是否已结束
        self._final_text: str = ""               # 最终识别文本
        self._final_set: bool = False             # 是否已获取最终结果

    def set_tool_manager(self, tm):
        self._tool_manager = tm

    # ── BaseASRGateway 兼容方法 ────────────────────────────────

    def _build_url(self) -> str:
        return ""

    def _get_headers(self) -> dict:
        return {}

    async def init_connection(self, ws: Any) -> bool:
        """创建插件 ASR 会话。

        ws 参数保留以兼容接口，实际不使用。
        """
        # 上一轮可能残留已结束的标志位，新一轮必须重置
        self._audio_ended = False
        self._final_set = False
        self._final_text = ""
        self._plugin_session = await create_asr_session(
            self.config, self._tool_manager, provider=self.provider,
        )
        return self._plugin_session is not None

    async def send_audio_data(self, ws: Any, audio_data: bytes) -> None:
        """发送音频数据到插件，结果由 get_result 获取。"""
        if self._plugin_session and not self._audio_ended:
            result = await self._plugin_session.send_audio(audio_data, self._tool_manager)
            if isinstance(result, dict) and result.get("error"):
                logger.error(f"[PluginASR] 发送音频失败: {result['error']}")

    async def send_audio_end(self, ws: Any) -> str:
        """通知插件音频发送结束，关闭插件会话并缓存最终结果。"""
        if self._plugin_session and not self._audio_ended:
            self._audio_ended = True
            self._final_text = await self._plugin_session.close(self._tool_manager)
            self._plugin_session = None
            self._final_set = True
        return self._final_text

    def parse_response(self, response: Any) -> Optional[dict]:
        """插件模式下不应调用此方法，由专有循环处理。"""
        return None

    def take_pre_ws(self):
        """插件模式不支持预连接"""
        return None, None

    async def pre_connect(self):
        """设备连接时预热 ASR 连接池，确保首次语音输入免建连。

        预热在后台异步执行，不阻塞设备连接流程；连接由框架连接池统一管理。
        """
        async def _warm():
            try:
                created = await prewarm_asr(
                    self.config, self._tool_manager, provider=self.provider
                )
                if created:
                    logger.info(f"[PluginASR] 设备连接预热 {created} 个 ASR 连接")
            except Exception as e:
                logger.debug(f"[PluginASR] 预热连接失败: {e}")

        try:
            asyncio.get_running_loop().create_task(_warm())
        except Exception:
            pass
        return None

    # ── 插件专有方法 ───────────────────────────────────────────

    async def plugin_get_result(self) -> dict:
        """获取当前 ASR 识别结果

        如果音频已结束且有最终文本 -> 返回 is_final=True
        如果会话活跃 -> 调用 get_result 轮询
        其他 -> 返回 is_final=True
        """
        if self._final_set:
            return {"text": self._final_text, "is_final": True}
        if self._plugin_session and not self._plugin_session._closed:
            return await self._plugin_session.get_result(self._tool_manager)
        return {"text": "", "is_final": True}

    def plugin_session_active(self) -> bool:
        return self._plugin_session is not None and not self._plugin_session._closed


# ═══════════════════════════════════════════════════════════════
# 工厂函数
# ═══════════════════════════════════════════════════════════════


def create_plugin_llm_gateway(config=None, tool_manager=None, enabled_plugins=None) -> PluginLLMGateway | None:
    """当该 provider 的 LLM 服务插件可用时创建插件网关，否则返回 None。

    与 ASR 同样的两层判定：provider 精确匹配 + （可选插件）已安装。
    只按"有任意 LLM 插件"来判断的话，装了第二个 provider 的插件后所有设备
    都会被它接管，设备配置里选的模型形同虚设。
    """
    provider = ((config or {}).get("provider") or "").strip() or None
    if has_llm_plugin(provider, enabled_plugins):
        logger.info(f"[PluginGateway] 使用 LLM 插件网关（provider={provider or '默认'}）")
        return PluginLLMGateway(config=config, tool_manager=tool_manager)
    if provider:
        logger.info(
            f"[PluginGateway] 未找到可用的 provider={provider} LLM 插件"
            f"（未注册或未安装），回退内置网关"
        )
    return None


def create_plugin_tts_gateway(config=None, enabled_plugins=None) -> PluginTTSGateway | None:
    """当该 provider 的 TTS 服务插件可用时创建插件网关，否则返回 None。

    判定规则与 ASR / LLM 一致：provider 精确匹配 + （可选插件）已安装。
    """
    provider = ((config or {}).get("provider") or "").strip() or None
    if has_tts_plugin(provider, enabled_plugins):
        logger.info(f"[PluginGateway] 使用 TTS 插件网关（provider={provider or '默认'}）")
        return PluginTTSGateway(config=config)
    if provider:
        logger.info(
            f"[PluginGateway] 未找到可用的 provider={provider} TTS 插件"
            f"（未注册或未安装），回退内置网关"
        )
    return None


def create_plugin_asr_gateway(config=None, enabled_plugins=None) -> PluginASRGateway | None:
    """当该 provider 的 ASR 服务插件可用时创建插件网关，否则返回 None。

    必须按 provider 判断：只装了火山 ASR 插件时，选腾讯应回退到腾讯内置网关，
    而不是被火山插件"顶替"。

    enabled_plugins 传入设备插件白名单时，可选服务插件还要"已安装"才生效
    （见 has_asr_plugin）——否则未安装的插件会带着空凭据被调用。
    """
    provider = ((config or {}).get("provider") or "").strip() or None
    if has_asr_plugin(provider, enabled_plugins):
        logger.info(
            f"[PluginGateway] 使用 ASR 插件网关（provider={provider or '默认'}）"
        )
        return PluginASRGateway(config=config)
    if provider:
        logger.info(
            f"[PluginGateway] 未找到可用的 provider={provider} ASR 插件"
            f"（未注册或未安装），回退内置网关"
        )
    return None