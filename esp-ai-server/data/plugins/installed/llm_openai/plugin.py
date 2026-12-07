"""OpenAI 兼容 LLM 服务插件（真流式）。

通过 SDK 的 http_stream_open/read/close 以 SSE 方式逐 token 拉取 LLM 输出，
实现真流式（而非全量缓冲后逐字符模拟）。

工具约定：
  1. llm_openai_start_chat: 打开流式请求，返回 chat_id
  2. llm_openai_get_next: 从 SSE 流读取下一个 token
  3. llm_openai_end_chat: 关闭流并清理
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

logger = logging.getLogger("plugin.llm_openai")

# 会话缓存：chat_id → {"stream_id": str, "done": bool, "error": str|None, ...}
_sessions: dict[str, dict] = {}


def _collect_tool_calls(session: dict) -> list:
    """把按 index 累积的分片整理成调用方要的 tool_calls 列表。"""
    return [
        {
            "id": v["id"],
            "function_name": v["function_name"],
            "arguments": v["arguments"],
            "index": i,
        }
        for i, v in sorted(session["raw_tool_calls"].items())
        if v["function_name"]
    ]


@tool(cache=False)
async def llm_openai_start_chat(messages: list, config: dict | None = None,
                                tool_manager=None) -> dict:
    """开始 LLM 对话（真流式），返回 chat_id。

    Args:
        messages: 对话消息列表 [{"role": "user", "content": "..."}, ...]
        config: 配置，包含 api_key, base_url, model

    Returns:
        {"chat_id": str, "error": str|null}
    """
    cfg = config or {}
    api_key = cfg.get("api_key", "")
    base_url = cfg.get("base_url", "https://api.deepseek.com/v1")
    model = cfg.get("model", "deepseek-v4-flash")

    if not api_key:
        return {"chat_id": "", "error": "api_key 未配置"}

    payload = {
        "model": model,
        "messages": messages,
        "stream": True,
        # 计费：流式必须显式请求 usage，否则末尾 chunk 不返回 tokens 统计
        "stream_options": {"include_usage": True},
    }
    # 工具调用：config["tools"] 由框架适配层传入（已按用户查询预筛选）
    tools = cfg.get("tools")
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"

    stream_id, err = await http_stream_open(
        "POST",
        f"{base_url}/chat/completions",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        },
        content=json.dumps(payload),
        # 思考模式模型 TTFT 实测可达 25~31s+（思考完才出首字节），
        # 30s 会在"等响应头"阶段误判超时。放宽到 60s，期间调用方
        # （service_plugin_adapter）靠 2s 心跳维持 pipeline 不被砍。
        timeout=60.0,
    )

    if err:
        return {"chat_id": "", "error": str(err)}

    chat_id = uuid.uuid4().hex[:8]
    _sessions[chat_id] = {
        "stream_id": stream_id,
        "done": False,
        "error": None,
        "start_time": time.time(),
        "first_token_logged": False,
        "reasoning_seen": False,
        "reasoning": "",  # 思考模式：本轮流式累积的 reasoning_content，随 tool_calls 回传
        "raw_tool_calls": {},  # index → {"id","function_name","arguments"}
        "name_reported": False,  # 过渡语提示只提前报一次，报完继续把参数读完
        "finish_pending": False,  # 正文与 finish_reason 同 chunk 时，结束标记待补发
    }
    return {"chat_id": chat_id, "error": None}


@tool(cache=False)
async def llm_openai_get_next(chat_id: str, tool_manager=None) -> dict:
    """获取下一个 token（从 SSE 流实时读取）。

    Args:
        chat_id: start_chat 返回的会话 ID

    Returns:
        {"token": str, "done": bool, "error": str|null,
         "tool_name": str,   # 仅在工具调用参数流式生成期间出现，函数名一到就带上
         "tool_calls": list}  # 仅在 finish_reason 时一次性返回
    """
    session = _sessions.get(chat_id)
    if not session:
        return {"token": "", "done": True, "error": "session not found"}
    if session["error"]:
        return {"token": "", "done": True, "error": session["error"]}
    if session["done"]:
        return {"token": "", "done": True, "error": None}

    # 上一次调用已经把正文吐出去了，但同一 chunk 里还带着 finish_reason，
    # 结束标记不能丢，这里补发一次。
    if session.get("finish_pending"):
        session["done"] = True
        return {"token": "", "tool_calls": _collect_tool_calls(session),
                "reasoning_content": session.get("reasoning", ""),
                "done": True, "error": None, "usage": session.get("usage")}

    # 持续读取 SSE 行，直到拿到一段内容或流结束
    while True:
        line, err = await http_stream_read(session["stream_id"], timeout=0.3)
        if err:
            session["error"] = str(err)
            session["done"] = True
            return {"token": "", "done": True, "error": str(err)}
        if line is None:
            # 超时无新数据：LLM 仍在生成，返回空 token 保持轮询
            return {"token": "", "done": False, "error": None}

        line = line.strip()
        if not line or line.startswith(":"):
            continue
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            session["done"] = True
            return {"token": "", "done": True, "error": None, "usage": session.get("usage")}

        try:
            obj = json.loads(data)
        except json.JSONDecodeError:
            continue

        # 计费：usage 通常出现在空 choices 的末尾 chunk，需先于 choices 判空捕获
        usage = obj.get("usage")
        if usage:
            session["usage"] = usage

        choices = obj.get("choices") or []
        if not choices:
            continue
        delta = choices[0].get("delta") or {}
        # 诊断：检测推理模型（reasoning_content 先于 content 输出）
        reasoning = delta.get("reasoning_content") or ""
        if reasoning:
            # 累积本轮流式思考内容：DeepSeek 思考模式要求回传 tool_calls 时
            # 原样带回 reasoning_content，缺了直接 400 拒绝整轮工具调用。
            session["reasoning"] += reasoning
            if not session["reasoning_seen"]:
                session["reasoning_seen"] = True
                logger.info("[llm_openai] 检测到 reasoning_content（模型在思考），首字延迟将包含推理耗时")
        # 工具调用：按 index 分片累积
        for tc in delta.get("tool_calls") or []:
            idx = tc.get("index", 0)
            if idx not in session["raw_tool_calls"]:
                session["raw_tool_calls"][idx] = {"id": "", "function_name": "", "arguments": ""}
            if tc.get("id"):
                session["raw_tool_calls"][idx]["id"] = tc["id"]
            fn = tc.get("function") or {}
            if fn.get("name"):
                session["raw_tool_calls"][idx]["function_name"] = fn["name"]
            if fn.get("arguments"):
                session["raw_tool_calls"][idx]["arguments"] += fn["arguments"]
        content = delta.get("content") or ""
        if content:
            if not session["first_token_logged"]:
                session["first_token_logged"] = True
                ttft = (time.time() - session["start_time"]) * 1000
                logger.info(
                    f"[llm_openai] 首 token 延迟: {ttft:.0f} ms "
                    f"(reasoning={'是' if session['reasoning_seen'] else '否'})"
                )
            if choices[0].get("finish_reason"):
                # 同一 chunk 里既有正文又有结束标记：先把正文吐出去，
                # 结束标记留到下一次调用补发，避免工具调用被吞。
                session["finish_pending"] = True
            return {"token": content, "done": False, "error": None}

        # 流结束（含 tool_calls 收尾）必须**先于**过渡语判断。
        # 反了的话：函数名一出现就每次 get_next 都提前 return tool_name，
        # finish_reason 分支永远走不到，调用方永远拿不到 tool_calls，
        # 表现就是"模型只输出几十个 token，什么都没干"。
        if choices[0].get("finish_reason"):
            session["done"] = True
            return {"token": "", "tool_calls": _collect_tool_calls(session),
                    "reasoning_content": session.get("reasoning", ""),
                    "done": True, "error": None, "usage": session.get("usage")}

        # 工具调用参数正在流式生成：函数名在**第一个分片**就到了，先报给调用方。
        # 现场写一个游戏，整段 Lua 作为 arguments 要流 20s 以上，期间 content 一直是空的；
        # 如果只在 finish_reason 才报，调用方（service_plugin_adapter）完全不知道
        # 模型正在 make_app，用户就会先听 20 秒静音再听到"装好了"——这就是
        # "卡住了 / 它不说话"的真正来源。只报一次，之后继续读，不能挡住 finish_reason。
        _pending_name = next(
            (v["function_name"] for v in session["raw_tool_calls"].values()
             if v["function_name"]),
            "",
        )
        if _pending_name and not session["name_reported"]:
            session["name_reported"] = True
            return {"token": "", "done": False, "error": None, "tool_name": _pending_name}

        # 既没有正文也没结束：参数还在流，继续读下一行（读不到会由 timeout 分支返回）
        continue


@tool(cache=False)
async def llm_openai_end_chat(chat_id: str, tool_manager=None) -> dict:
    """清理 LLM 会话并关闭流。"""
    session = _sessions.pop(chat_id, None)
    if session and session.get("stream_id"):
        try:
            await http_stream_close(session["stream_id"])
        except Exception:
            pass
    return {}
