"""火山引擎 TTS 服务插件。

支持两个协议版本：

**语音合成大模型 2.0 / 1.0（默认）**
使用 WebSocket 连接火山引擎 TTS 服务（V3 双向流式协议），实现流式语音合成。

V3 协议帧格式：
  - 4 字节头部（version/header_size/type/flag/serialization/compression）
  - 4 字节 event（WithEvent 标志）
  - 4 字节 session_id 长度 + session_id 数据
  - 4 字节 connect_id 长度 + connect_id 数据（仅 ConnectionStarted 等事件）
  - 4 字节 sequence（PositiveSeq 标志）
  - 4 字节 payload 大小 + payload 数据

**语音合成大模型 3.0（seed-tts-3.0 / doubao-seed-tts-3.0 / 3.0 音色）**
走独立的 HTTP 单向流式接口，一次性提交完整文本，服务端按 JSONL 返回：
  POST https://voice.cn-beijing.volces.com/api/v3/text-to-speech/{voice_id}/streaming
  {"event":"ready"} / {"event":"audio","audio":"<base64>"}
  / {"event":"alignment","words":[{word,startTime,endTime}]} / {"event":"final",...}
语音只取决于音色：3.0 音色命名形如 multi_female_tuanzi_v3_uranus_bigtts。

实现参考：
  1. tts_start_synthesis: 建立连接（2.0 用 WS，3.0 用 HTTP 流），返回 syn_id
  2. tts_get_audio: 取下一段音频（3.0 的 base64 直接透传）
  3. tts_end_synthesis: 结束合成并释放资源
"""

from __future__ import annotations

import base64
import io
import json
import math
import os
import struct
import time
import uuid

from src.use_cases.tools_system import tool
from src.use_cases._plugin_helpers import (
    ws_connect,
    ws_send,
    ws_recv,
    ws_close,
    json_dumps,
    http_stream_open,
    http_stream_read,
    http_stream_close,
)

import logging
logger = logging.getLogger("plugin.tts_volcengine")

# 火山引擎 TTS V3 协议地址（语音合成大模型 2.0 / 1.0）
TTS_URL = "wss://openspeech.bytedance.com/api/v3/tts/unidirectional/stream"

# 语音合成大模型 3.0（Seed TTS 3.0）HTTP 单向流式接口
TTS3_MODEL_ID = "doubao-seed-tts-3.0"
TTS3_RESOURCE_ID = "seed-tts-3.0"
TTS3_BASE_URL = (os.getenv("TTS3_BASE_URL") or "").strip() or "https://voice.cn-beijing.volces.com"
_TTS3_RESOURCE_PREFIXES = ("seed-tts-3", "doubao-seed-tts-3", "seed-icl-3")

# 3.0 方言 -> language_code
TTS3_DIALECT_LANGUAGE_CODES = {
    "beijing": "zh-CN-x-beijing",
    "changsha": "zh-CN-x-changsha",
    "dongbei": "zh-CN-x-dongbei",
    "henan": "zh-CN-x-henan",
    "hubei": "zh-CN-x-hubei",
    "kejia": "zh-CN-x-kejia",
    "minnan": "zh-CN-x-minnan",
    "nanchang": "zh-CN-x-nanchang",
    "nanjing": "zh-CN-x-nanjing",
    "shaanxi": "zh-CN-x-shaanxi",
    "shandong": "zh-CN-x-shandong",
    "shanghai": "zh-CN-x-shanghai",
    "sichuan": "zh-CN-x-sichuan",
    "taiwan": "zh-CN-x-taiwan",
    "tangshan": "zh-CN-x-tangshan",
    "tianjin": "zh-CN-x-tianjin",
    "yue": "yue",
}

# 会话缓存：syn_id → 会话状态
_sessions: dict[str, dict] = {}

# ── 协议常量 ────────────────────────────────────────────────

MSG_TYPE_FULL_CLIENT_REQUEST = 0b1
MSG_TYPE_AUDIO_ONLY_CLIENT = 0b10
MSG_TYPE_FULL_SERVER_RESPONSE = 0b1001
MSG_TYPE_AUDIO_ONLY_SERVER = 0b1011
MSG_TYPE_FRONT_END_SERVER = 0b1100
MSG_TYPE_ERROR = 0b1111

FLAG_NO_SEQ = 0
FLAG_POSITIVE_SEQ = 0b1
FLAG_WITH_EVENT = 0b100

EVENT_FINISH_CONNECTION = 2
EVENT_CONNECTION_FINISHED = 52
EVENT_START_SESSION = 100
EVENT_FINISH_SESSION = 102
EVENT_SESSION_FINISHED = 152
EVENT_SESSION_FAILED = 153
EVENT_TTS_SENTENCE_START = 350
EVENT_TTS_SENTENCE_END = 351
EVENT_TTS_RESPONSE = 352
EVENT_TTS_ENDED = 359
EVENT_TTS_SUBTITLE = 364


def _build_message(type_: int, flags: int = 0, payload: bytes = b"",
                   event: int | None = None, session_id: str = "",
                   sequence: int = 0) -> bytes:
    """构造 TTS V3 协议帧，与旧版 Message.marshal() 行为一致。"""
    buf = io.BytesIO()

    # 4 字节头部
    version = 0x1 << 4
    header_size = 0x1 << 0
    byte0 = (version | header_size).to_bytes(1, "big")
    byte1 = ((type_ << 4) | flags).to_bytes(1, "big")
    serialization = 0x1 << 4  # JSON
    compression = 0x0 << 0
    byte2 = (serialization | compression).to_bytes(1, "big")
    byte3 = (0).to_bytes(1, "big")
    buf.write(byte0 + byte1 + byte2 + byte3)

    # WithEvent → 4 字节 event + session_id（某些事件省略 session_id）
    if flags & FLAG_WITH_EVENT:
        buf.write(struct.pack(">i", event or 0))
        # FinishConnection / StartConnection / ConnectionStarted / ConnectionFailed 跳过 session_id
        skip_events = {2, 1, 50, 51}
        if event not in skip_events:
            sid_bytes = session_id.encode("utf-8")
            buf.write(struct.pack(">I", len(sid_bytes)))
            if sid_bytes:
                buf.write(sid_bytes)

    # PositiveSeq → 4 字节 sequence
    if flags & FLAG_POSITIVE_SEQ:
        buf.write(struct.pack(">i", sequence))

    # payload
    buf.write(struct.pack(">I", len(payload)))
    if payload:
        buf.write(payload)

    return buf.getvalue()


def _parse_message(data: bytes) -> dict:
    """解析 TTS V3 协议帧，返回结构化字典。"""
    msg = {
        "type": None,
        "flags": 0,
        "event": None,
        "session_id": "",
        "connect_id": "",
        "sequence": 0,
        "payload": b"",
        "error_code": 0,
    }
    if len(data) < 3:
        msg["type"] = MSG_TYPE_ERROR
        return msg

    buf = io.BytesIO(data)
    byte0 = buf.read(1)[0]
    byte1 = buf.read(1)[0]
    byte2 = buf.read(1)[0]
    msg["type"] = byte1 >> 4
    msg["flags"] = byte1 & 0b00001111

    header_size = byte0 & 0b00001111
    read_size = 3
    if padding := (header_size * 4) - read_size:
        buf.read(padding)

    flags = msg["flags"]
    if flags & FLAG_WITH_EVENT:
        ev_bytes = buf.read(4)
        if len(ev_bytes) == 4:
            msg["event"] = struct.unpack(">i", ev_bytes)[0]
        event = msg["event"]
        # 跳过 session_id 的事件：StartConnection(1), FinishConnection(2),
        # ConnectionStarted(50), ConnectionFailed(51)
        if event not in (1, 2, 50, 51):
            sid_len_bytes = buf.read(4)
            if len(sid_len_bytes) == 4:
                sid_len = struct.unpack(">I", sid_len_bytes)[0]
                if sid_len > 0:
                    msg["session_id"] = buf.read(sid_len).decode("utf-8", errors="replace")
        # connect_id 仅 ConnectionStarted(50)/ConnectionFailed(51)/ConnectionFinished(52)
        if event in (50, 51, 52):
            cid_len_bytes = buf.read(4)
            if len(cid_len_bytes) == 4:
                cid_len = struct.unpack(">I", cid_len_bytes)[0]
                if cid_len > 0:
                    msg["connect_id"] = buf.read(cid_len).decode("utf-8", errors="replace")

    if msg["type"] == MSG_TYPE_ERROR:
        ec_bytes = buf.read(4)
        if len(ec_bytes) == 4:
            msg["error_code"] = struct.unpack(">I", ec_bytes)[0]
    elif flags & (FLAG_POSITIVE_SEQ):
        seq_bytes = buf.read(4)
        if len(seq_bytes) == 4:
            msg["sequence"] = struct.unpack(">i", seq_bytes)[0]

    # payload
    plen_bytes = buf.read(4)
    if len(plen_bytes) == 4:
        plen = struct.unpack(">I", plen_bytes)[0]
        if plen > 0:
            msg["payload"] = buf.read(plen)

    return msg


def _build_request_payload(config: dict, text: str) -> bytes:
    """构造 TTS 合成请求 JSON payload。"""
    request = {
        "user": {"uid": str(uuid.uuid4())},
        "req_params": {
            "speaker": config.get("voice_type", "BV001_streaming"),
            "audio_params": {
                "format": "mp3",
                "sample_rate": int(config.get("sample_rate", "24000")),
                "speed_ratio": float(config.get("speed_ratio", "1.0")),
                "volume_ratio": float(config.get("volume_ratio", "1.0")),
                "pitch_ratio": float(config.get("pitch_ratio", "1.0")),
                "enable_subtitle": True,
            },
            "text": text,
        },
    }
    return json.dumps(request, ensure_ascii=False).encode("utf-8")


def _parse_subtitle_payload(payload: bytes, session: dict) -> list | None:
    """解析 TTSSubtitle 事件（EventType=364）的 payload。

    words 时间戳单位为秒，且是整句累计的绝对时间（实测每个子句批次
    的首字 startTime 都大于上一批次末字 endTime，为子句间自然停顿），
    因此直接换算为毫秒即可，无需累加子句偏移。
    """
    try:
        data = json.loads(payload.decode("utf-8", "ignore"))
    except Exception:
        return None
    words = data.get("words") or []
    if not words:
        return None
    out = []
    for w in words:
        try:
            start_ms = int(float(w.get("startTime", 0)) * 1000)
            end_ms = int(float(w.get("endTime", 0)) * 1000)
        except (TypeError, ValueError):
            continue
        out.append({
            "word": w.get("word", ""),
            "start_ms": start_ms,
            "end_ms": end_ms,
        })
    return out


# ── 语音合成大模型 3.0（HTTP JSONL 单向流式） ───────────────────

def _is_tts3(cfg: dict) -> bool:
    """判断本次合成是否走 3.0 接口。

    resource_id 显式指定 3.x，或音色本身是 3.0 音色（``_v3_``）都算 3.0；
    3.0 音色无法在 2.0 接口上合成，所以音色优先于残留的旧 resource_id。
    """
    rid = str(cfg.get("resource_id") or "").strip().lower()
    if rid.startswith(_TTS3_RESOURCE_PREFIXES):
        return True
    return "_v3_" in str(cfg.get("voice_type") or "").lower()


def _urlquote(value: str) -> str:
    """等价于 ``urllib.parse.quote(value, safe='')``。

    沙箱子进程的 import 钩子只放行白名单顶层模块，``import urllib.parse`` 会
    直接抛 "import halted"，因此这里手写百分号编码：ASCII 字母数字与
    ``-_.~`` 原样保留，其余按 UTF-8 字节转 ``%XX``（音色 ID 只含 ASCII，
    行为与标准库完全一致）。
    """
    safe_chars = "-_.~"
    out = []
    for ch in value:
        if ch.isascii() and (ch.isalnum() or ch in safe_chars):
            out.append(ch)
        else:
            out.extend(f"%{b:02X}" for b in ch.encode("utf-8"))
    return "".join(out)


def _tts3_url(cfg: dict, voice_id: str) -> str:
    base = str(cfg.get("base_url") or TTS3_BASE_URL).rstrip("/")
    return f"{base}/api/v3/text-to-speech/{_urlquote(voice_id)}/streaming"


def _tts3_language_code(cfg: dict) -> str:
    code = str(cfg.get("language_code") or "").strip()
    if code:
        return code
    dialect = str(cfg.get("explicit_dialect") or "").strip().lower()
    return TTS3_DIALECT_LANGUAGE_CODES.get(dialect, "")


def _ratio_to_semitones(ratio: float) -> int:
    """2.0 的音调倍率（0.5~2.0）折算成 3.0 的整数半音（-12~12）。"""
    try:
        if ratio <= 0:
            return 0
        semitones = int(round(12 * math.log2(ratio)))
    except (TypeError, ValueError):
        return 0
    return max(-12, min(12, semitones))


def _build_tts3_payload(cfg: dict, text: str) -> dict:
    """构造 3.0 合成请求体。"""
    fmt = str(cfg.get("audio_format") or "mp3").lower()
    if fmt not in ("mp3", "pcm", "ogg_opus"):
        fmt = "mp3"
    try:
        sample_rate = int(cfg.get("sample_rate") or 24000)
    except (TypeError, ValueError):
        sample_rate = 24000
    if fmt == "ogg_opus":
        sample_rate = 48000

    output_format = {"format": fmt, "sample_rate": sample_rate}
    if fmt in ("mp3", "ogg_opus"):
        output_format["bit_rate"] = int(cfg.get("bit_rate") or 64000)

    payload = {
        "text": text,
        "model_id": cfg.get("model_id") or TTS3_MODEL_ID,
        "output_format": output_format,
    }

    voice_settings = {}
    try:
        speed = float(cfg.get("speed_ratio") or 1.0)
    except (TypeError, ValueError):
        speed = 1.0
    if abs(speed - 1.0) > 1e-3:
        voice_settings["speed"] = round(speed, 2)
    try:
        volume = float(cfg.get("volume_ratio") or 1.0)
    except (TypeError, ValueError):
        volume = 1.0
    if abs(volume - 1.0) > 1e-3:
        voice_settings["volume"] = round(volume, 2)
    try:
        pitch_ratio = float(cfg.get("pitch_ratio") or 1.0)
    except (TypeError, ValueError):
        pitch_ratio = 1.0
    if abs(pitch_ratio - 1.0) > 1e-3:
        voice_settings["pitch"] = _ratio_to_semitones(pitch_ratio)
    if voice_settings:
        payload["voice_settings"] = voice_settings

    language_code = _tts3_language_code(cfg)
    if language_code:
        payload["language_code"] = language_code
    if cfg.get("enable_subtitle", True):
        payload["enable_subtitle"] = True
    return payload


def _parse_tts3_words(obj: dict) -> list:
    """解析 3.0 alignment 事件（时间单位秒）为统一字级时间戳。"""
    out = []
    for w in obj.get("words") or []:
        try:
            start_ms = int(float(w.get("startTime", 0)) * 1000)
            end_ms = int(float(w.get("endTime", 0)) * 1000)
        except (TypeError, ValueError):
            continue
        out.append({"word": w.get("word", ""), "start_ms": start_ms, "end_ms": end_ms})
    return out


def _tts3_error(obj: dict) -> str:
    err = obj.get("error")
    if isinstance(err, dict):
        code = err.get("code") or err.get("error_code") or ""
        message = err.get("message") or err.get("msg") or ""
        return f"{code} {message}".strip() or json.dumps(err, ensure_ascii=False)[:200]
    if err:
        return str(err)[:200]
    return json.dumps(obj, ensure_ascii=False)[:200]


async def _start_tts3(text: str, cfg: dict) -> dict:
    """3.0：发起一次 HTTP 流式合成请求，把流句柄存进会话。"""
    api_key = cfg.get("api_key", "")
    voice_id = cfg.get("voice_type", "")
    if not voice_id:
        return {"syn_id": "", "error": "3.0 合成必须配置音色（voice_type）"}

    headers = {
        "X-Api-Key": api_key,
        "Content-Type": "application/json",
        "X-Request-Id": str(uuid.uuid4()),
    }
    payload = _build_tts3_payload(cfg, text)
    stream_id, err = await http_stream_open(
        "POST",
        _tts3_url(cfg, voice_id),
        headers=headers,
        content=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        timeout=30.0,
    )
    if err:
        return {"syn_id": "", "error": f"3.0 流式请求失败: {err}"}

    syn_id = uuid.uuid4().hex[:8]
    _sessions[syn_id] = {"kind": "tts3", "stream_id": stream_id, "done": False}
    logger.info(f"[TTS3] 开始合成 syn_id={syn_id} voice={voice_id} 文本长度={len(text)}")
    return {"syn_id": syn_id, "error": None}


async def _get_audio_tts3(session: dict) -> dict:
    """3.0：读取一行 JSONL 事件并映射成统一返回结构。"""
    if session.get("done"):
        return {"audio_base64": "", "done": True, "error": None}

    line, err = await http_stream_read(session["stream_id"], timeout=0.5)
    if err:
        session["done"] = True
        message = str(err)
        # 流已读完/过期：属正常收尾，不当作错误
        if "stream not found" in message or "stream expired" in message:
            return {"audio_base64": "", "done": True, "error": None}
        return {"audio_base64": "", "done": True, "error": f"接收失败: {message}"}
    if line is None:
        return {"audio_base64": "", "done": False, "error": None}

    line = line.strip()
    if not line:
        return {"audio_base64": "", "done": False, "error": None}
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        logger.debug(f"[TTS3] 跳过非法 JSONL 行: {line[:120]}")
        return {"audio_base64": "", "done": False, "error": None}

    event = obj.get("event")
    if event == "audio":
        # 3.0 的音频本身就是 base64，直接透传，避免二次编解码
        return {"audio_base64": obj.get("audio") or "", "done": False, "error": None}
    if event == "alignment":
        words = _parse_tts3_words(obj)
        if words:
            return {"audio_base64": "", "subtitle": words, "done": False, "error": None}
        return {"audio_base64": "", "done": False, "error": None}
    if event == "final":
        reason = obj.get("reason") or ""
        if reason == "TTS_STREAM_FINAL_REASON_FLUSHED":
            # 批次结束，同一连接后续还有音频
            return {"audio_base64": "", "done": False, "error": None}
        session["done"] = True
        try:
            await http_stream_close(session["stream_id"])
        except Exception:
            pass
        return {"audio_base64": "", "done": True, "error": None}
    if event == "error":
        session["done"] = True
        try:
            await http_stream_close(session["stream_id"])
        except Exception:
            pass
        return {"audio_base64": "", "done": True, "error": f"合成失败: {_tts3_error(obj)}"}
    # ready 及其它事件：无音频产出，继续读
    return {"audio_base64": "", "done": False, "error": None}


@tool(cache=False)
async def tts_volcengine_start_synthesis(text: str, config: dict | None = None,
                                         tool_manager=None) -> dict:
    """开始 TTS 语音合成，返回 syn_id。

    Args:
        text: 待合成文本
        config: 配置，包含 api_key, resource_id, voice_type 等

    Returns:
        {"syn_id": str, "error": str|null}
    """
    cfg = config or {}
    api_key = cfg.get("api_key", "")
    resource_id = cfg.get("resource_id", "")

    if not api_key:
        return {"syn_id": "", "error": "api_key 未配置"}

    # 语音合成大模型 3.0：走 HTTP JSONL 单向流式接口
    if _is_tts3(cfg):
        return await _start_tts3(text, cfg)

    headers = {
        "X-Api-Key": api_key,
        "X-Api-Resource-Id": resource_id or "volc.tts.222222222",
        "X-Api-Connect-Id": str(uuid.uuid4()),
    }

    # 从框架连接池取连接（reuse 模式：优先复用，close 时归还）
    try:
        ws_id = await ws_connect(TTS_URL, headers, pool="reuse",
                                 pool_headers=["X-Api-Key", "X-Api-Resource-Id"])
    except Exception as e:
        return {"syn_id": "", "error": f"WebSocket 连接失败: {e}"}

    # 发送合成请求帧（FullClientRequest）
    payload = _build_request_payload(cfg, text)
    request_frame = _build_message(
        type_=MSG_TYPE_FULL_CLIENT_REQUEST,
        flags=FLAG_NO_SEQ,
        payload=payload,
    )
    try:
        await ws_send(ws_id, request_frame)
    except Exception as e:
        # 连接可能已被服务端关闭，重建后重试
        try:
            await ws_close(ws_id)
        except Exception:
            pass
        try:
            ws_id = await ws_connect(TTS_URL, headers, pool="reuse",
                                     pool_headers=["X-Api-Key", "X-Api-Resource-Id"])
        except Exception as e2:
            return {"syn_id": "", "error": f"WebSocket 连接失败: {e2}"}
        try:
            await ws_send(ws_id, request_frame)
        except Exception as e3:
            return {"syn_id": "", "error": f"发送请求失败: {e3}"}

    syn_id = uuid.uuid4().hex[:8]
    _sessions[syn_id] = {"ws_id": ws_id, "done": False, "buffer": []}
    return {"syn_id": syn_id, "error": None}


@tool(cache=False)
async def tts_volcengine_get_audio(syn_id: str, tool_manager=None) -> dict:
    """获取下一段音频数据。

    Args:
        syn_id: start_synthesis 返回的合成 ID

    Returns:
        {"audio_base64": str, "done": bool, "error": str|null}
    """
    session = _sessions.get(syn_id)
    if not session:
        return {"audio_base64": "", "done": True, "error": "session not found"}

    if session.get("kind") == "tts3":
        # 会话保留到 end_synthesis 统一收尾（调用方一定会调 end_synthesis）
        return await _get_audio_tts3(session)

    # 优先从缓冲区取
    if session["buffer"]:
        return {"audio_base64": session["buffer"].pop(0), "done": False, "error": None}

    if session["done"]:
        return {"audio_base64": "", "done": True, "error": None}

    # 从 WebSocket 接收数据
    try:
        data = await ws_recv(session["ws_id"], timeout=0.5)
    except Exception as e:
        return {"audio_base64": "", "done": True, "error": f"接收失败: {e}"}

    if data is None:
        return {"audio_base64": "", "done": False, "error": None}

    # 解析 V3 协议帧
    logger.info(f"[TTS get_audio] 收到 {len(data)} bytes, 前16字节: {data[:16].hex()}")
    msg = _parse_message(data)
    logger.info(f"[TTS get_audio] 解析结果: type={msg['type']}, event={msg['event']}, "
                f"payload_len={len(msg.get('payload', b''))}")
    msg_type = msg.get("type")
    msg_event = msg.get("event")
    payload = msg.get("payload", b"")

    if msg_type == MSG_TYPE_ERROR:
        ec = msg.get("error_code", 0)
        session["done"] = True
        return {"audio_base64": "", "done": True, "error": f"服务端错误: code={ec}"}

    if msg_type == MSG_TYPE_AUDIO_ONLY_SERVER:
        # 音频数据
        if payload:
            audio_b64 = base64.b64encode(payload).decode("ascii")
            return {"audio_base64": audio_b64, "done": False, "error": None}
        return {"audio_base64": "", "done": False, "error": None}

    if msg_type == MSG_TYPE_FULL_SERVER_RESPONSE:
        if msg_event == EVENT_TTS_SUBTITLE:
            # 字级时间戳：返回字幕数据，由适配层转发给流水线
            subtitle = _parse_subtitle_payload(payload, session)
            if subtitle:
                return {"audio_base64": "", "subtitle": subtitle, "done": False, "error": None}
            return {"audio_base64": "", "done": False, "error": None}
        if msg_event == EVENT_TTS_SENTENCE_END:
            # 句子结束，payload 可能包含额外音频数据
            if payload:
                audio_b64 = base64.b64encode(payload).decode("ascii")
                return {"audio_base64": audio_b64, "done": False, "error": None}
            return {"audio_base64": "", "done": False, "error": None}
        if msg_event == EVENT_FINISH_SESSION:
            session["done"] = True
            return {"audio_base64": "", "done": True, "error": None}
        if msg_event == EVENT_SESSION_FINISHED:
            # SessionFinished：火山服务端在音频全部下发后发送，标识合成完成
            session["done"] = True
            return {"audio_base64": "", "done": True, "error": None}
        if msg_event == EVENT_SESSION_FAILED:
            session["done"] = True
            payload_str = payload.decode("utf-8", errors="replace")
            return {"audio_base64": "", "done": True, "error": f"合成失败: {payload_str}"}
        if msg_event == EVENT_TTS_RESPONSE:
            # 响应帧，可能包含 MIME 类型信息
            return {"audio_base64": "", "done": False, "error": None}
        if msg_event == EVENT_TTS_ENDED:
            # 合成结束帧：所有音频已发送完毕，标记完成，避免调用方无限轮询
            session["done"] = True
            return {"audio_base64": "", "done": True, "error": None}
        if msg_event == EVENT_CONNECTION_FINISHED:
            # 服务端关闭连接，标记完成；连接归还池时由框架健康检查丢弃
            session["done"] = True
            return {"audio_base64": "", "done": True, "error": None}

    if msg_type == MSG_TYPE_FRONT_END_SERVER:
        # 前端结果帧
        return {"audio_base64": "", "done": False, "error": None}

    return {"audio_base64": "", "done": False, "error": None}


@tool(cache=False)
async def tts_volcengine_end_synthesis(syn_id: str, tool_manager=None) -> dict:
    """清理 TTS 合成会话。

    正常收完（收到 SessionFinished 等结束事件）才把连接归还池里复用；
    中途被打断（用户 barge-in 取消旧 pipeline）或超时放弃创建的会话，
    连接上还有未读完的音频帧/对端可能已静默关闭，复用它会拿到
    "收不到数据也不报错"的死连接，所以这类连接直接丢弃、真正关闭。
    """
    session = _sessions.pop(syn_id, None)
    if session:
        if session.get("kind") == "tts3":
            # 3.0：关闭 HTTP 流（上下文管理器未结束时响应会被中断读取）
            try:
                await http_stream_close(session["stream_id"])
            except Exception:
                pass
            return {}
        try:
            await ws_close(session["ws_id"], discard=not session.get("done", False))
        except Exception:
            pass
    return {}