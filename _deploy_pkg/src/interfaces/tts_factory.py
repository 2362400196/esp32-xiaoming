"""设备级 TTS 网关的统一路由与单次合成工具。

背景：对话链路的 TTS 早就走"插件优先、内置回退"（见 ws_session/setup.py），
但唤醒音频、闹钟播报这类"合成一句话就要结果"的旁路，之前是直接拼火山字段
（api_key / resource_id / voice_type）再 create_tts_gateway，等于把 provider
写死成火山。等腾讯、千问、讯飞的 TTS 插件做出来，这些旁路要么根本不会用它，
要么拿不到该插件的凭据字段（腾讯是 app_id/secret_id/secret_key，不是 api_key）。

这里把「按设备 → 取该 provider 的配置块 → 插件优先 → 内置回退」收敛成一处，
再提供 synthesize_once() 抹平两种 session API：

  - 内置网关：``session.synthesize_audio(text)`` → AsyncIterator[bytes]
  - 插件网关：``session.synthesize(text)`` → AsyncIterator[TTSSynthEvent]

调用方不需要知道背后是哪个 provider、是不是插件。
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from src.infrastructure.config import get_settings
from src.infrastructure.logging import get_logger
from src.interfaces.plugin_gateways import create_plugin_tts_gateway
from src.interfaces.tts_gateways import create_tts_gateway, is_tts3
from src.use_cases.provider_config import (
    DEFAULT_PROVIDERS,
    normalize_provider_blocks,
    select_provider_block,
)

logger = get_logger(__name__)

# 目前只有火山有内置网关实现；其他 provider 必须由插件提供
_BUILTIN_TTS_PROVIDERS = frozenset({"volcengine"})

# 从全局 .env 配置里补空字段的键（设备块缺字段时用全局值，保持旧行为）
_GLOBAL_FALLBACK_KEYS = (
    "api_key",
    "resource_id",
    "voice_type",
    "speed_ratio",
    "volume_ratio",
    "pitch_ratio",
    "explicit_dialect",
)


@dataclass
class TTSRoute:
    """一条可用路由：provider + 网关实例 + 实际生效的配置。"""

    provider: str
    gateway: Any
    config: dict = field(default_factory=dict)
    is_plugin: bool = False

    def signature(self) -> str:
        """配置签名：provider / 凭据 / 音色 / 模型 任一变化都需要重建网关。

        用签名而不是逐个比对网关属性，是因为不同 provider 的网关字段完全不同
        （火山有 resource_id，腾讯有 app_id/secret_id），逐个比对必然会漏。
        """
        cfg = self.config or {}
        keys = sorted(
            k for k, v in cfg.items()
            if k not in ("provider", "sample_rate", "audio_format") and not isinstance(v, (dict, list))
        )
        parts = [self.provider, "plugin" if self.is_plugin else "builtin"]
        parts += [f"{k}={cfg.get(k)}" for k in keys]
        return "|".join(str(p) for p in parts)


def _global_tts_defaults() -> dict:
    s = get_settings()
    return {
        "api_key": s.tts.api_key or "",
        "resource_id": s.tts.resource_id or "",
        "voice_type": s.tts.voice_type or "",
        "speed_ratio": s.tts.speed_ratio,
        "volume_ratio": s.tts.volume_ratio,
        "pitch_ratio": s.tts.pitch_ratio,
        "explicit_dialect": s.tts.explicit_dialect or "",
    }


def _plugin_can_emit(provider: str, cfg: dict, audio_format: str) -> bool:
    """插件网关能否直接产出设备要求的音频格式。

    只有火山插件网关有这个限制：2.0 接口固定输出 MP3，3.0（HTTP JSONL）才支持
    pcm/ogg_opus。其他 provider 的插件能力未知，交给插件自己决定，不做猜测性拦截。
    """
    fmt = (audio_format or "mp3").lower()
    if fmt == "mp3" or provider != "volcengine":
        return True
    return is_tts3(str(cfg.get("resource_id") or ""), str(cfg.get("voice_type") or ""))


def build_tts_route(
    user_config=None,
    *,
    sample_rate: int | None = None,
    audio_format: str = "mp3",
    purpose: str = "",
) -> TTSRoute | None:
    """按设备配置解析出 TTS 路由（插件优先，内置回退）。

    Args:
        user_config: 设备配置（DeviceConfig），为 None 时用全局 .env 配置
        sample_rate: 采样率，缺省用全局配置
        audio_format: 期望输出格式（唤醒音频/对话都是 mp3）
        purpose: 仅用于日志，标明是谁在合成

    Returns:
        TTSRoute；该 provider 既没有插件也没有内置实现时返回 None
    """
    settings = get_settings()
    tag = f"[TTSRoute{'/' + purpose if purpose else ''}]"

    raw = user_config if isinstance(user_config, dict) else None
    provider = (
        (raw or {}).get("tts_type") if raw else getattr(user_config, "tts_type", None)
    ) or settings.tts.provider or DEFAULT_PROVIDERS["tts"]
    enabled_plugins = (
        raw.get("enabled_plugins") if raw else getattr(user_config, "enabled_plugins", None)
    )

    # 设备级配置块（分块结构里取当前 provider 那一块），缺字段用全局兜底。
    # 注意：不能用 tts_config.get("api_key") 直接判断——腾讯块里根本没有 api_key。
    block: dict = {}
    if raw is not None:
        # 兼容直接传 dict 的调用方（部分播报链路传的是原始配置字典）
        blocks = normalize_provider_blocks(raw.get("tts_config"), provider)
        block = select_provider_block(blocks, provider, provider)
    elif user_config is not None and hasattr(user_config, "get_tts_config"):
        try:
            block = user_config.get_tts_config(provider) or {}
        except Exception as e:  # 配置异常不应让唤醒直接失败
            logger.warning(f"{tag} 读取 provider={provider} 配置块失败: {e}")
            block = {}

    # block 里的字段原样透传给插件——每家插件的凭据字段都不一样
    # （腾讯是 app_id/secret_id/secret_key），路由层不能只认火山的 api_key。
    effective = dict(block)
    # 全局 .env 只兜底“内置网关”的字段：把火山的 api_key 塞进别人的配置块
    # 属于跨 provider 串味，插件会拿到不该拿的凭据。
    if provider in _BUILTIN_TTS_PROVIDERS:
        defaults = _global_tts_defaults()
        for key in _GLOBAL_FALLBACK_KEYS:
            if not effective.get(key):
                effective[key] = defaults.get(key)

    cfg = {
        "provider": provider,
        **effective,
        "sample_rate": sample_rate or settings.tts.sample_rate or 24000,
        "audio_format": audio_format,
        "enable_pool": block.get("enable_pool", settings.tts.enable_pool),
        "enable_subtitle": block.get(
            "enable_subtitle", settings.tts.enable_subtitle
        ),
    }
    for pool_key in (
        "pool_max_size",
        "pool_min_size",
        "pool_heartbeat_interval",
        "pool_idle_timeout",
        "pool_connection_timeout",
    ):
        if block.get(pool_key) is not None:
            cfg[pool_key] = block[pool_key]

    # 1) 插件优先：与对话链路一致，新 provider 只要有插件就能用
    gw = create_plugin_tts_gateway(config=cfg, enabled_plugins=enabled_plugins)
    if gw is not None and _plugin_can_emit(provider, cfg, audio_format):
        return TTSRoute(provider=provider, gateway=gw, config=cfg, is_plugin=True)
    if gw is not None:
        # 插件在，但产不出设备要的格式：落到内置网关（仅内置 provider 有）
        logger.info(
            f"{tag} 设备要求 TTS 输出 {audio_format}，provider={provider} 的插件网关"
            f"仅支持 mp3，改用内置网关"
        )

    # 2) 内置网关回退（目前只有火山）
    if provider in _BUILTIN_TTS_PROVIDERS:
        return TTSRoute(
            provider=provider,
            gateway=create_tts_gateway(config=cfg),
            config=cfg,
            is_plugin=False,
        )

    logger.error(
        f"{tag} provider={provider} 既没有可用的 TTS 插件，也没有内置实现，"
        f"无法合成（请安装对应 TTS 插件）"
    )
    return None


async def stream_audio(route: TTSRoute | None, text: str):
    """逐块产出音频，抹平内置/插件两种 session API。

    给需要"边合边发"的旁路（播报、闹钟）用：调用方拿到的是 bytes 流，
    不需要知道背后是内置网关还是插件。
    """
    if route is None:
        return
    session = None
    try:
        session = await route.gateway.create_session()
        if session is None:
            logger.error(
                f"[TTSRoute] create_session 返回空（provider={route.provider}，"
                f"{'插件' if route.is_plugin else '内置'}）"
            )
            return
        if hasattr(session, "synthesize_audio"):
            async for chunk in session.synthesize_audio(text):
                if chunk:
                    yield chunk
        else:
            async for event in session.synthesize(text):
                kind = getattr(event, "kind", None)
                if kind == "audio" and getattr(event, "data", None):
                    yield event.data
    except Exception as e:
        logger.error(
            f"[TTSRoute] 合成失败（provider={route.provider}，"
            f"{'插件' if route.is_plugin else '内置'}）: {e}"
        )
    finally:
        if session is not None:
            try:
                await session.close()
            except Exception as e:
                logger.debug(f"[TTSRoute] 关闭 TTS session 异常: {e}")


async def close_route(route: TTSRoute | None) -> None:
    """释放网关自身资源。插件网关没有 close()，忽略即可。"""
    gateway = getattr(route, "gateway", None)
    if gateway is None:
        return
    close = getattr(gateway, "close", None)
    if close is None:
        return
    try:
        await close()
    except Exception as e:
        logger.debug(f"[TTSRoute] 关闭 TTS 网关异常: {e}")


async def synthesize_once(route: TTSRoute, text: str, timeout: float = 15.0) -> bytes:
    """合成一整句，返回完整音频字节。失败/超时返回空 bytes。

    兼容两种 session API：
      - 内置网关：``synthesize_audio(text)`` 产出 bytes
      - 插件网关：``synthesize(text)`` 产出 TTSSynthEvent(kind="audio", data=bytes)
    """
    if route is None:
        return b""

    async def _collect() -> bytes:
        return b"".join([chunk async for chunk in stream_audio(route, text)])

    try:
        return await asyncio.wait_for(_collect(), timeout=timeout)
    except asyncio.TimeoutError:
        logger.error(
            f"[TTSRoute] 合成超时 {timeout}s（provider={route.provider}，"
            f"{'插件' if route.is_plugin else '内置'}）"
        )
        return b""
