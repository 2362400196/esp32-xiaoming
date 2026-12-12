"""腾讯云 ASR 服务插件。

通过腾讯云「实时语音识别」WebSocket v2 接口实现流式语音识别。
与内置实现（src/interfaces/asr/tencent.py）的区别：连接、鉴权、会话状态
全部由插件自己管理，框架只按约定工具名调用，不感知任何协议细节。

接口要点：
  - 连接地址：wss://asr.cloud.tencent.com/asr/v2/{app_id}?<签名参数>
  - 鉴权放在 query 里：secretid / timestamp / expired / nonce / voice_id + signature
    signature = urlquote(base64(hmac_sha1(secret_key, "asr.cloud.tencent.com/asr/v2/{app_id}?<参数按字典序排序>")))
  - 音频直接以二进制帧发送（16bit PCM、16000Hz、单声道）
  - 结束识别：发送一个空二进制帧（b""），服务端吐最后一片结果后收尾
  - 结果是 JSON 文本帧：code=0 成功，result.voice_text_str 为累积文本，
    final=1 或 result.slice_type=2 表示这句说完

工具契约（框架按 <插件名>_<动作> 查找）：
  asr_tencent_start_session(config)            -> {"session_id", "error"}
  asr_tencent_send_audio(session_id, audio)    -> {"text", "is_final", "error"}
  asr_tencent_get_result(session_id)           -> {"text", "is_final", "error"}
  asr_tencent_end_session(session_id)          -> {"final_text", "error"}
  asr_tencent_prewarm(config)                  -> {"created", "error"}
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
import uuid

from src.use_cases.tools_system import tool
from src.use_cases._plugin_helpers import ws_connect, ws_send, ws_recv, ws_close

# 腾讯云实时语音识别（v2）固定域名，签名原文必须与请求路径完全一致
ASR_HOST = "asr.cloud.tencent.com"
ASR_PATH = "/asr/v2/{app_id}"

# 会话缓存：session_id → {ws_id, text, is_final, error, closed}
_sessions: dict[str, dict] = {}

# 单次 get_result 最多连续读取的帧数，避免一次轮询把事件循环占满
_MAX_DRAIN_FRAMES = 20


def _urlquote(value: str) -> str:
    """等价于 urllib.parse.quote(value)（safe='/'）。

    沙箱里 `import urllib.parse` 会被 import 钩子拦下（子模块不在白名单），
    这里按同一规则手写百分号编码：字母数字与 -_.~/ 原样保留，其余转 %XX。
    签名串里只会出现 base64 字符（A-Za-z0-9+/=），行为与标准库一致。
    """
    safe = "-_.~/"
    out = []
    for ch in value:
        if ch.isalnum() or ch in safe:
            out.append(ch)
        else:
            out.append(f"%{ord(ch):02X}")
    return "".join(out)


# ══════════════════════════════════════════════════════════════
# 鉴权与 URL 构造
# ══════════════════════════════════════════════════════════════


def _signature(params: dict, secret_key: str, app_id: str) -> str:
    """计算腾讯云签名：参数按字典序拼串 → HMAC-SHA1 → Base64 → URL 编码。"""
    param_str = "&".join(f"{k}={v}" for k, v in sorted(params.items()))
    origin = f"{ASR_HOST}{ASR_PATH.format(app_id=app_id)}?{param_str}"
    digest = hmac.new(
        secret_key.encode("utf-8"), origin.encode("utf-8"), hashlib.sha1
    ).digest()
    return _urlquote(base64.b64encode(digest).decode("utf-8"))


def _build_url(cfg: dict) -> str:
    """按配置拼出带签名的 WebSocket 地址（每次会话 new 一个 voice_id）。"""
    app_id = str(cfg.get("app_id") or "").strip()
    secret_id = str(cfg.get("secret_id") or "").strip()
    secret_key = str(cfg.get("secret_key") or "").strip()
    engine = str(
        cfg.get("engine_model_type") or cfg.get("engine_model") or "16k_zh"
    ).strip()

    now = int(time.time())
    params = {
        "secretid": secret_id,
        "timestamp": now,
        "expired": now + 3600,
        "nonce": int(1000000000 + (uuid.uuid4().int % 8000000000)),
        "engine_model_type": engine,
        "voice_id": str(uuid.uuid4()),
        # voice_format=1 表示 PCM；needvad 让服务端按静音切句
        "voice_format": int(cfg.get("voice_format") or 1),
        "needvad": int(cfg.get("needvad", 1)),
        "vad_silence_time": int(cfg.get("vad_silence_time") or 1000),
        "filter_empty_result": int(cfg.get("filter_empty_result", 0)),
    }
    # 可选热词表，签名必须覆盖最终 query 里的全部参数
    hotword_id = str(cfg.get("hotword_id") or "").strip()
    if hotword_id:
        params["hotword_id"] = hotword_id

    params["signature"] = _signature(params, secret_key, app_id)
    query = "&".join(f"{k}={v}" for k, v in params.items())
    return f"wss://{ASR_HOST}{ASR_PATH.format(app_id=app_id)}?{query}"


# ══════════════════════════════════════════════════════════════
# 响应解析
# ══════════════════════════════════════════════════════════════


def _decode_frame(data: bytes) -> dict | None:
    """把 WS 文本帧解析成 dict（shim 把文本帧也按 utf-8 编码成 bytes 返回）。"""
    if not data:
        return None
    try:
        text = data.decode("utf-8", "replace") if isinstance(data, bytes) else str(data)
        obj = json.loads(text)
    except (ValueError, UnicodeDecodeError):
        return None
    return obj if isinstance(obj, dict) else None


def _merge_text(prev: str, new: str) -> str:
    """合并识别文本。

    腾讯云同一句返回的通常是累积文本（新文本以旧文本开头），但也存在只回
    当前片的实现；此外同一句可能被"修正"（今天天气 → 今天天汽），既不是
    前缀也不是增量。这里三种情况分别处理：
      - 新文本以旧文本开头（累积）→ 用新文本
      - 旧文本以新文本开头（回退/重复）→ 保留旧文本
      - 公共前缀占比 ≥ 50%（同一句的修订）→ 用新文本
      - 其余（真正的增量片）→ 拼接
    """
    new = (new or "").strip()
    if not new:
        return prev or ""
    prev = prev or ""
    if not prev:
        return new
    if new.startswith(prev):
        return new
    if prev.startswith(new) or prev.endswith(new):
        return prev

    common = 0
    for a, b in zip(prev, new):
        if a != b:
            break
        common += 1
    if common and common * 2 >= min(len(prev), len(new)):
        return new
    return prev + new


def _apply_response(session: dict, obj: dict) -> None:
    """把一帧响应写回会话状态。"""
    code = obj.get("code", 0)
    if code not in (0, "0", None):
        session["error"] = f"腾讯云 ASR 错误 {code}: {obj.get('message') or ''}".strip()
        session["is_final"] = True
        return

    result = obj.get("result") or {}
    if isinstance(result, dict):
        text = result.get("voice_text_str") or ""
        slice_type = result.get("slice_type")
    else:
        text = str(result)
        slice_type = None

    if text:
        session["text"] = _merge_text(session.get("text", ""), text)

    if obj.get("final") in (1, "1", True) or obj.get("is_final") is True or slice_type == 2:
        session["is_final"] = True


async def _drain(session: dict, first_timeout: float, idle_timeout: float = 0.001) -> None:
    """连续读取可用帧，直到无数据 / 出结果 / 达到单次上限。"""
    timeouts = [first_timeout] + [idle_timeout] * (_MAX_DRAIN_FRAMES - 1)
    for i, timeout in enumerate(timeouts):
        if session.get("is_final") or session.get("closed"):
            return
        try:
            data = await ws_recv(session["ws_id"], timeout=timeout)
        except Exception as e:
            # 连接已断：交给上层按"最终结果"处理，避免无限轮询
            session["error"] = f"接收失败: {e}"
            session["is_final"] = True
            return
        if data is None:
            if i == 0:
                continue  # 首帧允许等满 first_timeout
            return
        obj = _decode_frame(data)
        if obj:
            _apply_response(session, obj)


# ══════════════════════════════════════════════════════════════
# 工具实现
# ══════════════════════════════════════════════════════════════


@tool(cache=False)
async def asr_tencent_prewarm(config: dict | None = None,
                              tool_manager=None) -> dict:
    """预热连接（腾讯云不支持）。

    腾讯云的连接池 key 包含完整 URL，而 URL 里带一次性 voice_id 与 timestamp，
    预热出来的连接无法被后续会话命中，因此这里明确不预热（返回 0），
    避免框架误以为已经建好连接。
    """
    return {"created": 0, "error": None}


@tool(cache=False)
async def asr_tencent_start_session(config: dict | None = None,
                                    tool_manager=None) -> dict:
    """开始识别会话，返回 session_id。

    Args:
        config: app_id / secret_id / secret_key / engine_model_type 等

    Returns:
        {"session_id": str, "error": str|null}
    """
    cfg = config or {}
    missing = [
        k for k in ("app_id", "secret_id", "secret_key")
        if not str(cfg.get(k) or "").strip()
    ]
    if missing:
        return {"session_id": "", "error": f"腾讯云 ASR 缺少配置: {', '.join(missing)}"}

    try:
        url = _build_url(cfg)
    except Exception as e:
        return {"session_id": "", "error": f"生成签名 URL 失败: {e}"}

    try:
        ws_id = await ws_connect(url, {})
    except Exception as e:
        return {"session_id": "", "error": f"WebSocket 连接失败: {e}"}

    sess_id = uuid.uuid4().hex[:8]
    _sessions[sess_id] = {
        "ws_id": ws_id,
        "text": "",
        "is_final": False,
        "error": None,
        "closed": False,
        "started_at": time.time(),
    }
    return {"session_id": sess_id, "error": None}


@tool(cache=False)
async def asr_tencent_send_audio(session_id: str, audio: str,
                                 tool_manager=None) -> dict:
    """发送音频分片（base64 编码的 16bit PCM / 16000Hz / 单声道）。

    Returns:
        {"text": str, "is_final": bool, "error": str|null}
    """
    session = _sessions.get(session_id)
    if not session:
        return {"text": "", "is_final": True, "error": "session not found"}

    if session.get("closed"):
        return {"text": session.get("text", ""), "is_final": True, "error": None}

    try:
        audio_bytes = base64.b64decode(audio)
    except Exception as e:
        return {"text": session.get("text", ""), "is_final": True,
                "error": f"音频解码失败: {e}"}

    try:
        await ws_send(session["ws_id"], audio_bytes)
    except Exception as e:
        return {"text": session.get("text", ""), "is_final": True,
                "error": f"发送音频失败: {e}"}

    return {
        "text": session.get("text", ""),
        "is_final": bool(session.get("is_final")),
        "error": session.get("error"),
    }


@tool(cache=False)
async def asr_tencent_get_result(session_id: str, tool_manager=None) -> dict:
    """轮询当前识别结果。

    Returns:
        {"text": str, "is_final": bool, "error": str|null}
    """
    session = _sessions.get(session_id)
    if not session:
        return {"text": "", "is_final": True, "error": "session not found"}

    if not session.get("is_final") and not session.get("closed"):
        await _drain(session, first_timeout=0.08)

    return {
        "text": session.get("text", ""),
        "is_final": bool(session.get("is_final")),
        "error": session.get("error"),
    }


@tool(cache=False)
async def asr_tencent_end_session(session_id: str,
                                  tool_manager=None) -> dict:
    """结束会话：发空帧收尾，读剩余结果，关闭连接。

    Returns:
        {"final_text": str, "error": str|null}
    """
    session = _sessions.pop(session_id, None)
    if not session:
        return {"final_text": "", "error": "session not found"}

    session["closed"] = True
    # 空二进制帧表示"用户说完了"，服务端会吐出最后一片并标记 final
    try:
        await ws_send(session["ws_id"], b"")
    except Exception:
        pass

    deadline = time.monotonic() + 1.5
    while not session.get("is_final") and time.monotonic() < deadline:
        try:
            data = await ws_recv(session["ws_id"], timeout=0.3)
        except Exception:
            break
        if data is None:
            continue
        obj = _decode_frame(data)
        if obj:
            _apply_response(session, obj)

    try:
        await ws_close(session["ws_id"])
    except Exception:
        pass

    return {"final_text": session.get("text", ""), "error": session.get("error")}
