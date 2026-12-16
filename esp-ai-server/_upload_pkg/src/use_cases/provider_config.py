"""按 provider 分块的服务配置工具（ASR / LLM / TTS 通用）。

背景：同一类服务可以同时存在多个 provider 的实现（火山 / 腾讯 / OpenAI...）。
如果配置只存扁平结构（``tts_config.api_key``），切换到另一个 provider 时
新填的凭据会覆盖旧 provider 的凭据，切回去就得重新填。

因此配置统一存成分块结构::

    {"volcengine": {"api_key": "...", ...}, "tencent": {"app_id": "...", ...}}

历史数据是扁平结构，这里提供幂等归一化：扁平整体归到默认 provider 名下。
"""
from __future__ import annotations

from typing import Any

# 各服务的默认 provider（.env 未配置、设备未指定时使用）
DEFAULT_PROVIDERS = {
    "asr": "volcengine",
    "llm": "openai",
    "tts": "volcengine",
}


def is_blocked(raw: Any) -> bool:
    """判断配置是否已经是 ``{provider: {...}}`` 分块结构。

    扁平结构里也会出现 dict 值（如 ``tts_config.volc_openapi``），
    因此要求「非空且所有值都是 dict」才认定为分块，避免误判。
    """
    if not isinstance(raw, dict) or not raw:
        return False
    return all(isinstance(v, dict) for v in raw.values())


def normalize_provider_blocks(raw: Any, default_provider: str) -> dict[str, dict]:
    """把任意形态的配置归一化为 ``{provider: {...}}`` 分块结构。

    - 已是分块结构：原样深拷贝一层
    - 扁平结构：整块归到 ``default_provider`` 名下（旧数据兼容）
    - 空 / 非 dict：返回空 dict
    """
    if not isinstance(raw, dict) or not raw:
        return {}
    if is_blocked(raw):
        return {str(k): dict(v) for k, v in raw.items()}
    if not default_provider:
        return {}
    return {default_provider: dict(raw)}


def select_provider_block(
    blocks: dict[str, dict] | None,
    provider: str | None,
    default_provider: str = "",
) -> dict:
    """从分块配置里取出指定 provider 的配置块。

    优先级：精确匹配 → 默认 provider → 第一个块 → 空 dict。
    传入的若是未分块的扁平结构（旧数据），直接原样返回。
    """
    if not blocks:
        return {}
    if not is_blocked(blocks):
        return dict(blocks)
    if provider and provider in blocks:
        return dict(blocks[provider])
    if default_provider and default_provider in blocks:
        return dict(blocks[default_provider])
    return dict(next(iter(blocks.values())))


def resolve_device_service_blocks(raw: dict) -> tuple[dict, dict, dict]:
    """从设备原始配置 dict 解析出服务配置的 provider 分块。

    返回 ``(tts_blocks, tts_current, llm_blocks)``：
    - ``tts_blocks``：``{provider: {...}}`` 全量
    - ``tts_current``：设备当前 TTS provider 的扁平配置块（供旧消费端直接用）
    - ``llm_blocks``：``{provider: {api_key, base_url, model}}``，旧列 ``llm.*`` 补齐缺失凭据
    """
    raw = raw or {}
    tts_provider = raw.get("tts_type") or DEFAULT_PROVIDERS["tts"]
    tts_blocks = normalize_provider_blocks(raw.get("tts_config"), tts_provider)

    llm_provider = raw.get("llm_type") or DEFAULT_PROVIDERS["llm"]
    llm_blocks = normalize_provider_blocks(raw.get("llm_config"), llm_provider)
    llm_flat = raw.get("llm") or {}
    flat = {
        k: v
        for k, v in (
            ("api_key", llm_flat.get("api_key")),
            ("base_url", llm_flat.get("base_url")),
            ("model", llm_flat.get("model")),
        )
        if v
    }
    if flat:
        cur = dict(llm_blocks.get(llm_provider) or {})
        for k, v in flat.items():
            cur.setdefault(k, v)
        llm_blocks[llm_provider] = cur

    return (
        tts_blocks,
        select_provider_block(tts_blocks, tts_provider, tts_provider),
        llm_blocks,
    )
