"""通用 OpenAI 兼容 LLM 服务插件。

通过 OpenAI 兼容协议 ``POST {base_url}/chat/completions`` 接入任意大模型服务：
OpenAI、DeepSeek、通义千问、Kimi、智谱、硅基流动、OpenRouter、Ollama、
One-API / New-API 等。

与系统内置的 ``llm_openai``（绑定 provider=openai，仅用于 DeepSeek）不同，
本插件以独立 provider ``openai_compatible`` 注册，可随插件商店安装、按设备
配置接口地址 / 模型 / Key，并额外支持：

- 真流式（SSE），逐 token 返回；兼容服务端忽略 stream 直接返回完整 JSON 的情况
- 工具调用（tools / tool_calls 分片累积，函数名出现即提前上报 tool_name）
- 思考模型 reasoning_content 累积回传（DeepSeek-R1/V3 思考模式等）
- usage 统计（含 prompt_cache_hit_tokens 归一化）
- 可选请求头 / 附加请求体（extra_headers / extra_body）
- 未配置 stream_options 兼容性重试（部分兼容服务端不认该字段）
- 本地服务可留空 API Key（免鉴权，不发送 Authorization 头）

工具契约（框架按 <插件名>_<动作> 查找）：
    llm_openai_compatible_start_chat(messages, config) -> {"chat_id", "error"}
    llm_openai_compatible_get_next(chat_id)             -> {"token", "done", "error", ...}
    llm_openai_compatible_end_chat(chat_id)             -> {}
"""

from __future__ import annotations

import json
import logging
import time
import uuid

from src.use_cases.tools_system import tool
from src.use_cases._plugin_helpers import (
    http_stream_open,
    http_stream_read,
    http_stream_close,
)

logger = logging.getLogger("plugin.llm_openai_compatible")

_DEFAULT_BASE_URL = "https://api.openai.com/v1"
_DEFAULT_TIMEOUT = 60.0

# 会话缓存：chat_id → 会话状态
_sessions: dict[str, dict] = {}


# ══════════════════════════════════════════════════════════════
# 配置与协议辅助
# ══════════════════════════════════════════════════════════════


def _normalize_chat_url(base_url: str) -> str:
    """把用户填的接口地址归一化成完整的 /chat/completions 地址。

    - 留空 → OpenAI 官方地址
    - 已以 /chat/completions 结尾 → 原样使用
    - 只填了域名（没有路径）→ 补 /v1/chat/completions
    - 填了路径（/v1、/compatible-mode/v1、/api/v3 等）→ 直接拼 /chat/completions
    """
    url = (base_url or "").strip().rstrip("/")
    if not url:
        url = _DEFAULT_BASE_URL
    if url.endswith("/chat/completions"):
        return url
    without_scheme = url.split("://", 1)[-1]
    if "/" not in without_scheme:
        return url + "/v1/chat/completions"
    return url + "/chat/completions"


def _opt_float(value) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _opt_int(value) -> int | None:
    if value is None or value == "":
        return None
    try:
        v = int(float(value))
        return v if v > 0 else None
    except (TypeError, ValueError):
        return None


def _parse_json_object(raw, label: str) -> tuple[dict | None, str | None]:
    """解析可选的 JSON 对象配置（extra_headers / extra_body）。

    允许 dict 原样返回；空值返回空 dict；字符串按 JSON 解析，非法时报错。
    """
    if raw is None or raw == "":
        return {}, None
    if isinstance(raw, dict):
        return raw, None
    if not isinstance(raw, str):
        return {}, None
    text = raw.strip()
    if not text:
        return {}, None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as e:
        return None, f"{label} 不是合法 JSON: {e}"
    if not isinstance(parsed, dict):
        return None, f"{label} 必须是 JSON 对象（形如 {{\"key\": \"value\"}}）"
    return parsed, None


def _normalize_usage(usage) -> dict | None:
    """统一 usage 字段：把 OpenAI 的 cached_tokens 映射成计费读取的 prompt_cache_hit_tokens。"""
    if not isinstance(usage, dict):
        return None
    out = dict(usage)
    if not out.get("prompt_cache_hit_tokens"):
        details = out.get("prompt_tokens_details")
        if isinstance(details, dict) and details.get("cached_tokens"):
            out["prompt_cache_hit_tokens"] = details.get("cached_tokens")
    return out


def _collect_tool_calls(session: dict) -> list:
    """把按 index 累积的分片整理成调用方要的 tool_calls 列表。"""
    out = []
    for i, v in sorted(session["raw_tool_calls"].items()):
        if not v.get("function_name"):
            continue
        out.append({
            "id": v.get("id") or f"call_{i}_{uuid.uuid4().hex[:6]}",
            "function_name": v["function_name"],
            "arguments": v.get("arguments") or "",
            "index": i,
        })
    return out


def _final_payload(session: dict) -> dict:
    """流正常结束时的最终返回。"""
    session["done"] = True
    return {
        "token": "",
        "done": True,
        "error": None,
        "tool_calls": _collect_tool_calls(session),
        "reasoning_content": session.get("reasoning", ""),
        "usage": session.get("usage"),
    }


def _extract_content(content) -> str:
    """content 可能是字符串，也可能是多模态分片列表，统一抽成文本。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for p in content:
            if isinstance(p, str):
                parts.append(p)
            elif isinstance(p, dict) and p.get("type") in ("text", "output_text"):
                parts.append(str(p.get("text") or ""))
        return "".join(parts)
    return ""


def _consume_delta(session: dict, delta: dict, tcs=None, default_indices: bool = False) -> str:
    """消费一个 delta / message 对象：累积思考、工具调用，返回正文文本。"""
    if not isinstance(delta, dict):
        return ""

    reasoning = delta.get("reasoning_content") or delta.get("reasoning") or ""
    if isinstance(reasoning, str) and reasoning:
        session["reasoning"] += reasoning
        if not session["reasoning_seen"]:
            session["reasoning_seen"] = True
            logger.info("[llm_openai_compatible] 检测到 reasoning_content（模型在思考）")

    if tcs is None:
        tcs = delta.get("tool_calls") or []
    for pos, tc in enumerate(tcs or []):
        if not isinstance(tc, dict):
            continue
        idx = tc.get("index", pos if default_indices else 0)
        cur = session["raw_tool_calls"].setdefault(
            idx, {"id": "", "function_name": "", "arguments": ""}
        )
        if tc.get("id"):
            cur["id"] = tc["id"]
        fn = tc.get("function") or {}
        if isinstance(fn, dict):
            if fn.get("name"):
                cur["function_name"] = fn["name"]
            args = fn.get("arguments")
            if isinstance(args, dict):
                args = json.dumps(args, ensure_ascii=False)
            if args:
                cur["arguments"] += str(args)

    return _extract_content(delta.get("content"))


def _consume_stream_obj(session: dict, obj: dict) -> tuple[str, str]:
    """处理一个 SSE chunk 对象。

    返回 (action, payload)：
      ("token", 文本)   → 立即把正文 token 返回给调用方
      ("error", 错误)   → 流内错误
      ("continue", "")  → 还没到返回时机，继续读下一行
    """
    if not isinstance(obj, dict):
        return ("continue", "")

    err_obj = obj.get("error")
    if err_obj:
        if isinstance(err_obj, dict):
            msg = err_obj.get("message") or json.dumps(err_obj, ensure_ascii=False)
        else:
            msg = str(err_obj)
        return ("error", msg)

    usage = obj.get("usage")
    if usage:
        session["usage"] = _normalize_usage(usage)

    choices = obj.get("choices") or []
    if not choices:
        return ("continue", "")
    choice = choices[0] or {}
    delta = choice.get("delta")
    if delta is None:
        # 少数兼容服务在流式响应里仍用 message 字段
        delta = choice.get("message") or {}
    content = _consume_delta(session, delta if isinstance(delta, dict) else {})

    finish_reason = choice.get("finish_reason")
    if finish_reason:
        session["finishing"] = True

    if content:
        if not session["first_token_logged"]:
            session["first_token_logged"] = True
            ttft = (time.time() - session["start_time"]) * 1000
            logger.info(
                f"[llm_openai_compatible] 首 token 延迟: {ttft:.0f} ms "
                f"(reasoning={'是' if session['reasoning_seen'] else '否'})"
            )
        if finish_reason:
            # 同一 chunk 既有正文又有结束标记：先吐正文，结束标记下一次补发
            session["finish_pending"] = True
        return ("token", content)
    return ("continue", "")


def _consume_plain_json(session: dict, obj: dict) -> tuple[str, str]:
    """处理非流式（服务端忽略 stream）的完整 JSON 响应。"""
    if not isinstance(obj, dict):
        return ("continue", "")
    err_obj = obj.get("error")
    if err_obj:
        if isinstance(err_obj, dict):
            msg = err_obj.get("message") or json.dumps(err_obj, ensure_ascii=False)
        else:
            msg = str(err_obj)
        return ("error", msg)
    usage = obj.get("usage")
    if usage:
        session["usage"] = _normalize_usage(usage)
    choices = obj.get("choices") or []
    if not choices:
        return ("continue", "")
    message = (choices[0] or {}).get("message") or {}
    content = _consume_delta(
        session, message, tcs=message.get("tool_calls") or [], default_indices=True
    )
    session["finishing"] = True
    if content:
        session["finish_pending"] = True
        return ("token", content)
    return ("continue", "")


# ══════════════════════════════════════════════════════════════
# 请求构建
# ══════════════════════════════════════════════════════════════


def _build_headers(cfg: dict) -> tuple[dict | None, str | None]:
    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
    }
    api_key = str(cfg.get("api_key") or "").strip()
    if api_key:
        # 部分只认 x-api-key 的网关可通过 extra_headers 追加，不覆盖 Bearer
        headers["Authorization"] = f"Bearer {api_key}"
    extra, err = _parse_json_object(cfg.get("extra_headers"), "附加请求头")
    if err:
        return None, err
    for k, v in (extra or {}).items():
        headers[str(k)] = str(v)
    return headers, None


def _build_payload(messages: list, cfg: dict, include_usage: bool = True) -> tuple[dict | None, str | None]:
    model = str(cfg.get("model") or "").strip()
    base_url = str(cfg.get("base_url") or "").strip()
    payload: dict = {
        "model": model,
        "messages": messages if isinstance(messages, list) else [],
        "stream": True,
    }
    if include_usage:
        # 计费：流式必须显式请求 usage，否则末尾 chunk 不返回 tokens 统计
        payload["stream_options"] = {"include_usage": True}

    temperature = _opt_float(cfg.get("temperature"))
    if temperature is not None:
        payload["temperature"] = temperature
    max_tokens = _opt_int(cfg.get("max_tokens"))
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens

    tools = cfg.get("tools")
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = cfg.get("tool_choice") or "auto"

    extra_body, err = _parse_json_object(cfg.get("extra_body"), "附加请求参数")
    if err:
        return None, err
    if extra_body:
        # 附加参数可以覆盖 temperature 等，但不允许改动核心字段
        protected = {"model", "messages", "stream"}
        for k, v in extra_body.items():
            if k not in protected:
                payload[k] = v

    if not base_url:
        # 留空按 OpenAI 官方地址处理，不算错误
        base_url = _DEFAULT_BASE_URL
    if not model:
        return None, "未配置模型名（请在设备设置里填写模型，如 gpt-4o-mini / deepseek-chat）"
    return payload, None


async def _open_stream(url: str, headers: dict, payload: dict, timeout: float):
    """发起 SSE 请求；若因 stream_options 不被支持而 400，则去掉该字段重试一次。"""
    stream_id, err = await http_stream_open(
        "POST", url, headers=headers, content=json.dumps(payload), timeout=timeout
    )
    if err and "stream_options" in payload:
        msg = str(err)
        if "stream_options" in msg or ("HTTP 400" in msg and "stream" in msg):
            logger.info("[llm_openai_compatible] stream_options 不被支持，去掉后重试")
            retry_payload = dict(payload)
            retry_payload.pop("stream_options", None)
            stream_id, err = await http_stream_open(
                "POST", url, headers=headers,
                content=json.dumps(retry_payload), timeout=timeout,
            )
    return stream_id, err


# ══════════════════════════════════════════════════════════════
# 插件工具（LLM 服务契约）
# ══════════════════════════════════════════════════════════════


@tool(cache=False)
async def llm_openai_compatible_start_chat(
    messages: list, config: dict | None = None, tool_manager=None
) -> dict:
    """开始 LLM 对话（OpenAI 兼容协议，真流式），返回 chat_id。

    Args:
        messages: 对话消息列表 [{"role": "user", "content": "..."}, ...]
        config: 配置，包含 api_key, base_url, model 以及可选 temperature / max_tokens / tools 等

    Returns:
        {"chat_id": str, "error": str|null}
    """
    cfg = config or {}
    payload, err = _build_payload(messages, cfg, include_usage=True)
    if err:
        return {"chat_id": "", "error": err}
    headers, err = _build_headers(cfg)
    if err:
        return {"chat_id": "", "error": err}

    url = _normalize_chat_url(str(cfg.get("base_url") or ""))
    timeout = _opt_float(cfg.get("request_timeout")) or _DEFAULT_TIMEOUT
    stream_id, err = await _open_stream(url, headers, payload, timeout)
    if err:
        return {"chat_id": "", "error": str(err)}

    chat_id = uuid.uuid4().hex[:8]
    _sessions[chat_id] = {
        "stream_id": stream_id,
        "done": False,
        "finishing": False,
        "finish_pending": False,
        "error": None,
        "start_time": time.time(),
        "first_token_logged": False,
        "reasoning_seen": False,
        "reasoning": "",
        "raw_tool_calls": {},
        "name_reported": False,
        "usage": None,
        "saw_data": False,
        "plain_buf": "",
    }
    logger.info(
        f"[llm_openai_compatible] 开始对话: chat_id={chat_id} model={payload.get('model')} "
        f"tools={len(payload.get('tools') or [])} url={url}"
    )
    return {"chat_id": chat_id, "error": None}


@tool(cache=False)
async def llm_openai_compatible_get_next(chat_id: str, tool_manager=None) -> dict:
    """获取下一个 token（从 SSE 流实时读取）。

    Args:
        chat_id: start_chat 返回的会话 ID

    Returns:
        {"token": str, "done": bool, "error": str|null,
         "tool_name": str,      # 仅工具调用参数流式生成期间出现，函数名一到就带上
         "tool_calls": list,    # 仅在结束（done=True）时一次性返回
         "reasoning_content": str,
         "usage": dict|None}
    """
    session = _sessions.get(chat_id)
    if not session:
        return {"token": "", "done": True, "error": "session not found"}
    if session["error"]:
        return {"token": "", "done": True, "error": session["error"]}
    if session["done"]:
        return {"token": "", "done": True, "error": None}

    # 上一轮调用已经把正文吐出去，但同一 chunk 里带着结束标记：这里补发结束
    if session.get("finish_pending"):
        session["finish_pending"] = False
        return _final_payload(session)

    while True:
        line, err = await http_stream_read(session["stream_id"], timeout=0.3)
        if err:
            msg = str(err)
            if "stream not found" in msg or "stream expired" in msg:
                # 服务端关闭连接（可能没发 [DONE]）：已收到过数据则按正常结束处理
                if session["finishing"] or session["saw_data"]:
                    return _final_payload(session)
                session["error"] = "模型服务提前关闭了连接（未返回任何内容）"
                session["done"] = True
                return {"token": "", "done": True, "error": session["error"]}
            session["error"] = msg
            session["done"] = True
            return {"token": "", "done": True, "error": msg}
        if line is None:
            # 读超时：模型仍在生成，返回空 token 保持轮询；若已收到 finish_reason 则收尾
            if session["finishing"]:
                return _final_payload(session)
            return {"token": "", "done": False, "error": None}

        line = line.strip()
        if not line or line.startswith(":"):
            continue

        if line.startswith("data:"):
            data = line[5:].strip()
            if data == "[DONE]":
                return _final_payload(session)
            try:
                obj = json.loads(data)
            except json.JSONDecodeError:
                continue
            session["saw_data"] = True
            action, value = _consume_stream_obj(session, obj)
            if action == "error":
                session["error"] = value
                session["done"] = True
                return {"token": "", "done": True, "error": value}
            if action == "token":
                return {"token": value, "done": False, "error": None}
            # 工具调用参数正在流式生成：函数名一到就提前上报一次
            if not session["finishing"] and not session["name_reported"]:
                pending_name = next(
                    (v["function_name"] for v in session["raw_tool_calls"].values()
                     if v["function_name"]),
                    "",
                )
                if pending_name:
                    session["name_reported"] = True
                    return {"token": "", "done": False, "error": None,
                            "tool_name": pending_name}
            continue

        # 非 SSE 行：某些兼容服务忽略 stream 直接返回完整 JSON（可能跨多行）
        if line.startswith(("event:", "id:", "retry:")):
            continue
        session["plain_buf"] += line + "\n"
        try:
            obj = json.loads(session["plain_buf"])
        except (json.JSONDecodeError, TypeError):
            continue
        session["plain_buf"] = ""
        session["saw_data"] = True
        action, value = _consume_plain_json(session, obj)
        if action == "error":
            session["error"] = value
            session["done"] = True
            return {"token": "", "done": True, "error": value}
        if action == "token":
            return {"token": value, "done": False, "error": None}
        if session["finishing"]:
            return _final_payload(session)


@tool(cache=False)
async def llm_openai_compatible_end_chat(chat_id: str, tool_manager=None) -> dict:
    """清理 LLM 会话并关闭流。"""
    session = _sessions.pop(chat_id, None)
    if session and session.get("stream_id"):
        try:
            await http_stream_close(session["stream_id"])
        except Exception:
            pass
    return {}
