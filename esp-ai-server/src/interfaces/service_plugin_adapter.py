"""服务插件适配器：Session/Pipeline 与 ASR/LLM/TTS 插件之间的桥梁。

插件开发者只需在 plugin.py 中按约定实现工具函数，无需关心框架内部。
SDK 层（ws_connect / http_request 等）由框架提供，插件通过 SDK 调用 Provider API。

工具约定：
  LLM 插件:
    llm_start_chat(messages, config) -> {"chat_id": str, "error": str|null}
    llm_get_next(chat_id) -> {"token": str, "done": bool, "error": str|null}
    llm_end_chat(chat_id) -> {}

  TTS 插件:
    tts_start_synthesis(text, config) -> {"syn_id": str, "error": str|null}
    tts_get_audio(syn_id) -> {"audio_base64": str, "subtitle": list|null, "done": bool, "error": str|null}
    tts_end_synthesis(syn_id) -> {}

  ASR 插件:
    asr_start_session(config) -> {"session_id": str, "error": str|null}
    asr_send_audio(session_id, audio_base64) -> {"text": str, "is_final": bool, "error": str|null}
    asr_send_audio_end(session_id) -> {}
    asr_get_result(session_id) -> {"text": str, "is_final": bool, "error": str|null}
    asr_end_session(session_id) -> {"final_text": str, "error": str|null}
"""

from __future__ import annotations

import asyncio
import inspect
import json
import time
from typing import Any, AsyncIterator

from src.use_cases.pipeline import LLM_ERROR_PREFIX, llm_stream_error_token

from src.infrastructure.logging import get_logger
from src.infrastructure.plugin_loader import (
    get_service_plugin,
    get_service_providers,
    has_service_plugin,
)
from src.interfaces.tts_gateways import TTSSynthEvent
from src.use_cases.tools_system import StopPipeline
from src.use_cases.agent_tasks import (
    is_agent_dispatch_key,
    dispatch_long_task,
    rewrite_tool_schemas_for_agent,
)
from src.infrastructure.config import get_settings

logger = get_logger(__name__)

# 工具调用最大轮数（执行工具后回传 LLM 继续生成）
MAX_TOOL_ROUNDS = 10

# TTS 插件合成超时（2026-10-26 "打断后卡住" 事故的直接防线）：
# 打断会取消旧 pipeline，把它正在用的 TTS WS 连接归还连接池；若火山此时已静默
# 关闭了那条连接，新的合成会拿到"不发数据也不报错"的死连接——插件 get_audio 每次
# 只返回 done=False，轮询 while True 永不结束，pipeline 不产出也不收尾，设备就
# 一直停在"播放中"等音频，服务端等 client_out_audio_over，两边互等到超时。
# 这里给每条合成加硬上限：宁可直接放弃这一句（上层会跳过并收尾），也不能挂死会话。
TTS_START_TIMEOUT_S = 8.0     # start_synthesis（建连 + 发送请求）上限
TTS_CALL_TIMEOUT_S = 4.0      # 单次 get_audio RPC 上限
TTS_IDLE_TIMEOUT_S = 6.0      # 连续这么久拿不到任何音频/字幕事件 → 判定死连接
TTS_TOTAL_TIMEOUT_S = 45.0    # 单句合成硬上限（防慢速滴流把一轮对话拖死）


# ═══════════════════════════════════════════════════════════════
# 工具调用统一入口（沙箱 + 内置插件通用）
# ═══════════════════════════════════════════════════════════════


async def _call_plugin_tool(
    plugin_name: str,
    tool_suffix: str,
    args: dict,
    tool_manager=None,
) -> Any:
    """调用插件工具函数，同时支持沙箱（第三方）和内置两种插件模式。

    - 沙箱插件：通过 supervisor RPC 调用
    - 内置插件：从工具注册表获取函数，进程内直接调用
    """
    # 0. 将设备级插件配置（plugin_configs[插件名]）合并进 config，
    #    使第三方服务插件能通过 config.get("app_key") 直接读取自己的参数。
    #    仅当 args 含 config（服务插件工具）时合并，非空值覆盖框架默认值。
    if tool_manager is not None and hasattr(tool_manager, "plugin_configs"):
        _plugin_cfg = (getattr(tool_manager, "plugin_configs", None) or {}).get(plugin_name)
        if _plugin_cfg and isinstance(args, dict) and "config" in args:
            _cfg = args.get("config")
            merged = dict(_cfg) if isinstance(_cfg, dict) else {}
            for _k, _v in _plugin_cfg.items():
                if _v not in (None, ""):
                    merged[_k] = _v
            args = dict(args)
            args["config"] = merged

    # 1. 先尝试沙箱（第三方安装的插件 → 子进程）
    from src.infrastructure.plugin_host.supervisor import get_plugin_supervisor
    supervisor = get_plugin_supervisor()
    sp = supervisor.get_plugin(plugin_name)
    if sp is not None:
        # 沙箱模式：通过 supervisor 的 RPC 调用
        ctx = supervisor._build_call_context(sp, tool_manager, None, None, None)
        return await sp.call_tool(
            f"{plugin_name}_{tool_suffix}",
            args,
            ctx,
        )

    # 2. 回退到内置插件（进程内直接调用 @tool 函数）
    from src.use_cases.tools_system import get_tool
    tool_def = get_tool(f"{plugin_name}_{tool_suffix}")
    if tool_def is None:
        return None

    func = tool_def.func
    if inspect.iscoroutinefunction(func):
        return await func(**args, tool_manager=tool_manager)
    return func(**args, tool_manager=tool_manager)


# ═══════════════════════════════════════════════════════════════
# 公共查询
# ═══════════════════════════════════════════════════════════════


def has_llm_plugin(provider: str | None = None, enabled_plugins=None) -> bool:
    """是否有可用的 LLM 服务插件（按 provider 精确匹配 + 可选插件需已安装）。"""
    return has_service_provider("llm", provider, enabled_plugins)


def has_tts_plugin(provider: str | None = None, enabled_plugins=None) -> bool:
    """是否有可用的 TTS 服务插件（按 provider 精确匹配 + 可选插件需已安装）。"""
    return has_service_provider("tts", provider, enabled_plugins)


def has_asr_plugin(provider: str | None = None, enabled_plugins=None) -> bool:
    """是否有 ASR 服务插件已安装可用。

    指定 provider 时只认"该 provider 对应的插件"是否注册——否则装了火山
    ASR 插件就会把所有 provider（含腾讯）都接走，配置里的选择形同虚设。

    enabled_plugins 传入设备的插件白名单时，可选的第三方服务插件还必须
    "已安装"（在白名单内）才算可用：内置可选插件在服务端启动时全部加载并
    注册 provider，若不校验白名单，用户只把 asr_provider 改成 tencent 却
    没安装插件，就会拿空凭据去调插件，而不是回退内置网关。
    """
    return has_service_provider("asr", provider, enabled_plugins)


def has_service_provider(service_type: str, provider: str | None = None, enabled_plugins=None) -> bool:
    """某服务类型（asr/llm/tts）下是否有指定 provider 的插件可用。

    provider 为空时退化为"该类型有任意插件"。
    enabled_plugins 为 None 表示不校验安装状态（保持旧的"只要注册了就能用"），
    传入集合/列表时则要求可选插件（非系统插件）必须已安装。
    """
    if not provider:
        return has_service_plugin(service_type)

    plugin_name = get_service_plugin(service_type, provider)
    if plugin_name is None:
        return False
    if enabled_plugins is None:
        return True

    from src.infrastructure.plugin_loader import is_optional_plugin, is_system_plugin

    # 系统核心插件随服务器提供，永远可用；可选插件必须在该设备白名单内
    if is_optional_plugin(plugin_name) and not is_system_plugin(plugin_name):
        allowed = set(enabled_plugins or ())
        return plugin_name in allowed
    return True


def get_llm_providers() -> list[str]:
    """获取所有已注册的 LLM Provider 名称。"""
    return get_service_providers("llm")


def get_tts_providers() -> list[str]:
    """获取所有已注册的 TTS Provider 名称。"""
    return get_service_providers("tts")


def get_asr_providers() -> list[str]:
    """获取所有已注册的 ASR Provider 名称。"""
    return get_service_providers("asr")


# ═══════════════════════════════════════════════════════════════
# LLM 适配器
# ═══════════════════════════════════════════════════════════════


def _extract_user_text(messages: list) -> str:
    """从 messages 中提取最近一条用户消息文本（用于工具检索）。"""
    for msg in reversed(messages):
        if isinstance(msg, dict) and msg.get("role") == "user":
            return msg.get("content", "") or ""
    return ""


def _get_relevant_tools_param(tool_manager, user_text: str = ""):
    """根据用户查询获取相关工具的 schema（工具检索降维）。"""
    if not tool_manager:
        return None
    if hasattr(tool_manager, "get_relevant_tools_schema"):
        schemas = tool_manager.get_relevant_tools_schema(user_text)
    else:
        schemas = tool_manager.get_all_tools_schema()
    return schemas if schemas else None


# 耗时很长、执行期间完全没有语音输出的工具 → 过渡语。
# 这类工具（现场写 Lua 应用、装游戏/电子书）要跑多次设备往返，或者参数本身
# 就要流式生成十几二十秒，用户听不到任何声音就会以为设备死机。
# 不能改用 speaker.speak_direct 硬推音频：设备端在麦克风录音时会把 play_audio
# 直接丢弃，且 tts_task_id 与 pipeline 撞号会被当成同一段 TTS 的分片。
# 正确做法是 yield 一句文本，走正常 TTS 队列（与最终回复同一条通道）。
_SLOW_TOOL_HINTS = {
    "make_app": "好，稍等一下，我马上给你做。",
    "make_picture_book": "好，我这就给你编一本绘本，稍等一下。",
    "install_games": "好，我这就给你装，稍等一下。",
    "install_ebooks": "好，我这就把书传上去，稍等一下。",
}

# 静默补播话术：要区分"模型在思考"和"工具/参数在跑"。
# 原来两处一律说"还在写，稍等一下"——用户只是问个普通问题（模型想得久）
# 也会被告知"还在写"，听着像个只会写代码的机器，很出戏。
_NUDGE_THINK = "让我想一想。"
_NUDGE_WORK = "还在弄，稍等一下。"

# "写应用/做游戏"这类请求的意图识别。
# 为什么需要它：模型在生成一整段函数调用（含 4KB Lua）之前会长时间不出任何
# token——实测首 token 21.5 秒，这段时间连 tool_name 都拿不到，等它到了再播
# 过渡语，用户已经听了 20 秒静音（"它半天才回我一句稍等"就是这么来的）。
# 所以在真正发请求之前先用关键词做一次廉价判断，命中就立刻开口。
_BUILD_VERBS = ("写", "做", "开发", "实现", "弄", "搞", "整")
_BUILD_OBJECTS = ("游戏", "应用", "小程序", "app", "App", "APP", "脚本", "工具", "软件",
                  "记账", "计算器", "时钟", "番茄钟", "天气", "画板", "贪吃蛇", "俄罗斯")
# 带这些词的更可能是"问怎么做"而不是"让我做"。
# 2026-12-13 补：原来的表只排"怎么/如何/什么/为什么/能不能/可以吗/是不是"，
# 漏掉了最常见的句末语气词"吗/呢"，导致"你会做游戏吗""你写过天气应用吗"这类
# 纯问句被当成"现场做个应用"，先播一句硬编码的"我马上给你做"再回答无关问题。
# ASR 输出没有标点、"吗"是实词，所以靠"吗"能盖住绝大多数口语问句。
_QUESTION_WORDS = ("怎么", "如何", "什么", "为什么", "能不能", "可不可", "会不会",
                   "是不是", "要不要", "可以吗", "吗", "呢", "啥", "哪", "？", "?")

# 对"刚装好的应用"提修改意见时的说法。这类话往往一个 _BUILD_VERBS 都不含
# （实测："你这个鱼都是用圆圈代替的一点都不像，给我画一个差不多像的鱼"），
# 于是模型又要闷头写十几秒，用户干等——和第一次"写个游戏"的毛病一模一样。
_EDIT_HINTS = ("改", "修改", "重做", "重新", "换一版", "换个", "优化", "调整",
               "不满意", "不像", "不好看", "太丑", "加上", "加个", "加一个",
               "添加", "去掉", "再来一版", "画一个", "画个", "再画", "画得",
               "画成", "像一点")
# "改天再聊""改主意"不是在改应用，别被单个"改"字带偏
_EDIT_NEGATIVE = ("改天", "改主意", "改口")
# 会话里出现过这些词，才认为"有可改的应用"在上下文里
_APP_CONTEXT_WORDS = ("装好了", "桌面上", "应用", "小游戏", "脚本", "做了一版",
                      "重写", "改好", "点开")

# ══ AI 判断层（可靠兜底，关键词层只是提速优化） ══
# 模型第 1 轮就主动调用这些工具 = AI 自己认定了"做/改/删/查应用"的意图。
# 这比任何关键词表都准：像"那个赛车游戏敌方的车是凭空出来的"这种一个动词
# 都不含的说法，_BUILD_VERBS/_EDIT_HINTS 全漏，但模型照样先调
# read_app_guide + list_my_apps——tool_calls 就是它的判断结果，白拿。
_APP_INTENT_TOOLS = {
    "make_app", "read_app_guide", "list_my_apps", "remove_app",
    "install_games", "install_ebooks",
}


def _history_mentions_app(messages) -> bool:
    """最近几轮对话里提到过应用/桌面，才把"改一下"当成修改应用的意图。

    必须跳过 system：系统提示词里全是"应用/工具/技能"这类词，算进来的话
    这个门槛等于没有，用户随口一句"改天再聊"都会被当成要改应用。
    """
    if not isinstance(messages, list):
        return False
    for m in messages[-8:]:
        if not isinstance(m, dict) or m.get("role") == "system":
            continue
        c = str(m.get("content") or "")
        if any(w in c for w in _APP_CONTEXT_WORDS):
            return True
    return False


def _looks_like_app_edit(text: str, messages) -> bool:
    """用户是不是在对已装好的应用提修改意见（改哪儿/不满意/重画）。

    疑问词只排"怎么/如何/为什么"这类真提问：改应用的请求常带"能不能"
    （"能不能把鱼画得像一点"），那个不能当疑问句排掉。
    """
    t = (text or "").strip()
    if not t or len(t) > 60:
        return False
    if any(q in t for q in ("怎么", "如何", "为什么", "什么", "？", "?")):
        return False
    if any(n in t for n in _EDIT_NEGATIVE):
        return False
    if not any(h in t for h in _EDIT_HINTS):
        return False
    return _history_mentions_app(messages)


def _looks_like_build_request(text: str) -> bool:
    """粗略判断用户是不是在要求"现场做个应用/游戏"。

    只用来决定要不要提前说一句"我马上给你做"，判错也就是多说一句客套话，
    代价很低；漏判则要用户干等 20 秒，代价高得多。
    """
    t = (text or "").strip()
    if not t or len(t) > 60:
        return False
    if any(q in t for q in _QUESTION_WORDS):
        return False
    return any(v in t for v in _BUILD_VERBS) and any(o in t for o in _BUILD_OBJECTS)


async def call_llm_chat(
    messages: list[dict],
    config: dict | None = None,
    tool_manager=None,
    provider: str | None = None,
    usage_sink: dict | None = None,
    progress_hook=None,
    nudges: bool = True,
) -> AsyncIterator[str]:
    """通过 LLM 服务插件流式调用对话，逐 token 产出（含工具调用链）。

    Args:
        messages: 对话消息列表
        config: 插件配置（如 api_key, model, base_url 等）
        tool_manager: 工具管理器
        provider: 指定 Provider 名称，为 None 时用第一个注册的
        usage_sink: 计费用可变字典；流结束后写入本轮累计的
            input_tokens / output_tokens / cache_hit_tokens
        progress_hook: 进度心跳回调。每次拿到插件返回（哪怕空 token）都调一次，
            让 pipeline 知道"还在推进"，避免长工具调用被 30s 硬超时误杀
        nudges: 是否插入面向用户的口头安抚文本（"我马上给你做" / "让我想一想" /
            "还在弄"）。后台代码生成等非对话场景必须传 False——那些话术会和
            真实产出拼在一起（现场事故："让我想一想。local lvgl = ..." 被当 Lua
            源码送进校验，白烧两轮、多等 3 分钟）。

    Yields:
        逐 token 文本
    """
    plugin_name = get_service_plugin("llm", provider)
    if not plugin_name:
        yield f"{LLM_ERROR_PREFIX}: LLM not configured (no LLM service plugin installed)"
        return

    # Agent 模式（设备级开关，setup.py 注入 config["agent_mode"]）：
    # "1"/true → 开启；None/缺省 → 回退服务端全局默认。开启后跳过文本预筛，
    # 全量注册工具直接交给 LLM 自主决策，并启用耗时任务派发。
    _agent_raw = (config or {}).get("agent_mode")
    if _agent_raw is None:
        try:
            _agent_raw = getattr(get_settings().llm, "agent_mode", False)
        except Exception:
            _agent_raw = False
    if isinstance(_agent_raw, bool):
        _agent_mode = _agent_raw
    else:
        _agent_mode = str(_agent_raw).strip().lower() in ("1", "true", "on")

    # 工具检索：根据用户查询预筛选相关工具，传给插件加入请求
    user_text = _extract_user_text(messages)
    if _agent_mode:
        # Agent 模式：跳过预筛全量直给，并把重型工具换成轻量参数
        # （make_app 等不再要求 LLM 在参数里写完代码，派发秒回）
        tools_param = rewrite_tool_schemas_for_agent(
            tool_manager.get_all_tools_schema() if tool_manager else None)
    else:
        tools_param = _get_relevant_tools_param(tool_manager, user_text)
    if tools_param:
        config = dict(config or {})
        config["tools"] = tools_param

    round_num = 0
    failed_tool_calls: set = set()
    # 整轮只安抚一次：多轮工具调用 / 校验失败重试时反复说"我这就做"很吵
    _hint_spoken = False
    # 上一次真正"出声"的时间（过渡语或正文 token 都算）。补播靠它判断静默多久，
    # 不能靠 _last_hint_ts：插件只提前报一次 tool_name，之后 20 秒参数流里
    # 一个信号都没有，挂在 tool_name 分支上的补播永远不会触发。
    # 初始化为"现在"而不是 0：如果初始化为 0，本轮一句都没说过时
    # （例如"继续"没命中任何过渡语），get_next 的补播条件 `_last_speak_ts > 0`
    # 永远为假——模型思考 30 秒一个字不出，用户听到的就是纯死寂
    # （2026-12-05 05:13「继续」轮实测：30s 零输出零补播被超时砍掉）。
    _last_speak_ts = time.monotonic()
    # 补一句"还在写"的机会：每次静默 12 秒消耗一次，整轮最多 3 次。
    # 不能只给 1 次——多轮工具调用会有好几段长静默（模型思考 + 写文件 + 再思考）。
    _nudge_left = 3
    # 是否处于"工具参数正在流式生成"状态（插件报过 tool_name 即置位）
    _in_tool_gen = False

    def _tick() -> None:
        if progress_hook is None:
            return
        try:
            progress_hook()
        except Exception:
            pass

    def _make_hint(tool_name: str) -> str:
        """取出过渡语并标记已说过；没命中、不插话或已说过返回空串。"""
        nonlocal _hint_spoken, _last_speak_ts
        if not nudges or _hint_spoken:
            return ""
        # Agent 模式下派发键（make_app/install_*）是秒回的：服务端立即回一个
        # "已派发"的 tool result，模型随即用自然话术告知用户。再播一句
        # "我马上给你做"就和派发确认撞车了（用户实际反馈：两句叠在一起）。
        if _agent_mode and is_agent_dispatch_key(tool_name):
            return ""
        hint = _SLOW_TOOL_HINTS.get(tool_name or "")
        if not hint:
            return ""
        _hint_spoken = True
        _last_speak_ts = time.monotonic()
        return hint
    # 计费：跨所有工具轮次累计 tokens（usage_sink 由 PluginLLMGateway 传入）
    total_input_tokens = 0
    total_output_tokens = 0
    total_cache_hit_tokens = 0

    # 抢在模型首 token 之前开口：写应用/做游戏这类请求，模型要先"想"出整段
    # Lua 才会吐出第一个字节（实测 21 秒），期间 tool_name 都没有。命中意图就
    # 先播过渡语，用户 1 秒内就能听到"我马上给你做"。
    # 改应用同理：用户说"改一下/不像/重做"时模型也是先重写整段 Lua，
    # 一样会静默十几秒，所以用一套更宽的修改意图判断。
    #
    # 但 Agent 模式下这两层都要关：那时 make_app 是轻量参数的后台派发，
    # 服务端秒回"已派发"，模型紧接着就说"已经交给 XX 了"——从用户说完到听见
    # 确认不超过 2 秒，根本不需要提前安抚。硬播只会让用户每次派任务都先听到
    # 一句一模一样的"我马上给你做"（这就是它听起来像硬编码的原因）。
    if nudges and not _agent_mode and _looks_like_build_request(user_text):
        _early = _SLOW_TOOL_HINTS.get("make_app", "")
        if _early:
            _hint_spoken = True
            _last_speak_ts = time.monotonic()
            logger.info("[PluginLLM] 意图为「现场做应用」，模型出字前先播报过渡语")
            yield _early
    elif nudges and not _agent_mode and _looks_like_app_edit(user_text, messages):
        _hint_spoken = True
        _last_speak_ts = time.monotonic()
        logger.info("[PluginLLM] 意图为「修改已有应用」，模型出字前先播报过渡语")
        yield "好，稍等一下，我马上弄。"

    while round_num < MAX_TOOL_ROUNDS:
        round_num += 1

        # 本轮累积文本。必须在本轮任何 yield/+= 之前初始化：start_chat 等待循环
        # 静默超 12 秒时会往 full_text 补一句（下面的 _NUDGE_THINK），而原来
        # 那行 `full_text = ""` 写在 start_chat 之后（拿到 chat_id 才执行）——
        # 于是思考模型首 token 超 12 秒时直接 NameError，整轮报错收场。
        full_text = ""

        # 1. 开始对话（支持沙箱和内置两种模式）
        #
        # 思考模式模型（deepseek-v4 等）出首字节前要先"想"完整轮回复，实测
        # TTFT 25~31s。这段等待里 get_next 还没开始轮询，没有任何心跳，
        # pipeline 的 30s 死线一到就整轮砍掉——用户听到"好，稍等一下"后再无
        # 下文（2026-12-05 03:10/03:28 两次修改请求实测就是这么死的）。
        # 所以这里不能直接 await：每 2s 醒来喂一次心跳，静默超 12s 补一句。
        _start_task = asyncio.ensure_future(_call_plugin_tool(
            plugin_name, "start_chat",
            {"messages": messages, "config": config or {}},
            tool_manager,
        ))
        _sc_t0 = time.monotonic()
        _sc_wakes = 0
        logger.info(f"[PluginLLM] 第 {round_num} 轮 start_chat 开始（等待循环进入）")
        # 2026-12-05 15:47 生产实测：asyncio.wait({task}, timeout=2.0) 在真实
        # 服务进程里 30s 一次都没醒（Keepalive 每 10s 正常打点，事件循环无恙），
        # 而同进程 tts.py 的 wait_for+shield 模式每秒都在醒。改用同一模式。
        while not _start_task.done():
            try:
                await asyncio.wait_for(asyncio.shield(_start_task), timeout=2.0)
            except asyncio.TimeoutError:
                pass
            _sc_wakes += 1
            _tick()
            # 插桩：等待循环每 10s 报一次到。2026-12-05 13:37/13:38 两轮生产
            # 事故中这段循环 30s 内零补播零心跳，与单测/复现行为矛盾，
            # 必须靠这条日志分辨"循环没跑"还是"跑了但信号没送到"。
            if (not _start_task.done() and _sc_wakes % 5 == 0):
                logger.info(
                    f"[PluginLLM] start_chat 等待中: 已醒 {_sc_wakes} 次"
                    f"/{time.monotonic() - _sc_t0:.0f}s, nudge_left={_nudge_left}"
                )
            if (nudges
                    and not _start_task.done()
                    and _nudge_left > 0
                    and (time.monotonic() - _last_speak_ts) > 12.0):
                _nudge_left -= 1
                _last_speak_ts = time.monotonic()
                _nudge = _NUDGE_THINK
                full_text += _nudge
                yield _nudge
                logger.info("[PluginLLM] start_chat 等待超 12 秒，补播一次等待提示")
        result = _start_task.result()
        if result is None:
            yield f"{LLM_ERROR_PREFIX}: LLM not configured (plugin not loaded)"
            return
        try:
            parsed = json.loads(result) if isinstance(result, str) else result
        except (json.JSONDecodeError, TypeError):
            parsed = {}
        if isinstance(parsed, dict) and parsed.get("error"):
            err_text = str(parsed["error"])
            # DeepSeek 思考模式校验：回传带 tool_calls 的 assistant 消息必须带
            # reasoning_content。旧会话历史里没有时，补空字符串重试一次
            # （实测空字符串可通过校验），而不是直接把整轮判死。
            if "reasoning_content" in err_text.lower():
                _patched = False
                for _m in messages:
                    if _m.get("role") == "assistant" and _m.get("tool_calls") \
                            and not _m.get("reasoning_content"):
                        _m["reasoning_content"] = ""
                        _patched = True
                if _patched:
                    logger.warning("[PluginLLM] 供应商要求回传 reasoning_content，已补空字符串重试")
                    _retry = await _call_plugin_tool(
                        plugin_name, "start_chat",
                        {"messages": messages, "config": config or {}},
                        tool_manager,
                    )
                    _retry_parsed = None
                    try:
                        _retry_parsed = json.loads(_retry) if isinstance(_retry, str) else _retry
                    except (json.JSONDecodeError, TypeError):
                        pass
                    if isinstance(_retry_parsed, dict) and _retry_parsed.get("chat_id"):
                        parsed = _retry_parsed
                        err_text = ""
                        logger.info("[PluginLLM] 补 reasoning_content 后重试成功")
            if err_text:
                yield llm_stream_error_token(err_text)
                return
        # 如果 result 是字符串但非 JSON（如沙箱崩溃错误），记录真实错误
        if isinstance(result, str) and not isinstance(parsed, dict):
            logger.error(f"[PluginLLM] LLM 插件返回非 JSON 错误: {result[:200]}")
            yield llm_stream_error_token(result[:200])
            return
        chat_id = parsed.get("chat_id") if isinstance(parsed, dict) else None
        if not chat_id:
            logger.error(f"[PluginLLM] LLM 插件返回空 chat_id，原始结果: {str(result)[:200]}")
            yield f"{LLM_ERROR_PREFIX}: no chat_id returned"
            return

        raw_tool_calls: dict[int, dict] = {}
        # 本轮模型输出的思考内容（thinking 模式），随 tool_calls 一起回传
        _last_reasoning = ""
        # 2. 轮询获取结果
        try:
            while True:
                chunk = await _call_plugin_tool(
                    plugin_name, "get_next",
                    {"chat_id": chat_id},
                    tool_manager,
                )
                # 心跳：插件每 300ms 就会返回一次（无新内容时 token 为空），
                # 这正是"还在生成"的信号。工具调用参数流式生成期间一个 token
                # 都没有，不在这里报进度的话 pipeline 会以为卡死。
                _tick()
                try:
                    chunk_parsed = json.loads(chunk) if isinstance(chunk, str) else chunk
                except (json.JSONDecodeError, TypeError):
                    chunk_parsed = {}
                if isinstance(chunk_parsed, dict):
                    if chunk_parsed.get("error"):
                        yield llm_stream_error_token(chunk_parsed["error"])
                        break
                    # 工具调用参数正在流式生成：插件在第一个分片就把函数名报上来了，
                    # 这里立刻开口。等 finish_reason 才说等于让用户先听 20 秒静音
                    # ——"它一直卡着不说话"就是这么来的。
                    _early_tool = chunk_parsed.get("tool_name")
                    if _early_tool:
                        _in_tool_gen = True
                        if not full_text.strip():
                            _h = _make_hint(_early_tool)
                            if _h:
                                full_text += _h
                                yield _h
                                logger.info(
                                    f"[PluginLLM] 检测到 {_early_tool} 正在生成参数，已提前播报过渡语")

                    # 静默超过 12 秒补一句，免得用户以为死机。
                    # 不要求之前说过话：模型在"想"整段 Lua 时一个字节都不出，
                    # 这段时间连 tool_name 都没有（实测 21 秒），照样是死寂。
                    # 一直在吐字的正常长回复不会触发。
                    if (nudges
                            and _nudge_left > 0
                            and (time.monotonic() - _last_speak_ts) > 12.0):
                        _nudge_left -= 1
                        _last_speak_ts = time.monotonic()
                        _nudge = _NUDGE_WORK if _in_tool_gen else _NUDGE_THINK
                        full_text += _nudge
                        yield _nudge
                        logger.info("[PluginLLM] 静默超过 12 秒，补播一次等待提示")

                    token = chunk_parsed.get("token", "")
                    if token:
                        full_text += token
                        _last_speak_ts = time.monotonic()
                        yield token
                    # 收集工具调用（插件按 index 分片累积后一次性返回）。
                    # 注意：插件在 finish_reason 时一次性返回 tool_calls + done=True，
                    # 必须先收集 tool_calls 再判断 done，否则工具调用会被丢弃。
                    for tc in chunk_parsed.get("tool_calls") or []:
                        idx = tc.get("index", len(raw_tool_calls))
                        raw_tool_calls[idx] = tc
                    # 思考模式模型（deepseek-v4 等）会把这轮的思考过程放在
                    # reasoning_content 里；回传 tool_calls 时必须原样带回，
                    # 否则下一轮 start_chat 会被供应商以 400 拒绝
                    # （"The reasoning_content in the thinking mode must be passed back"）。
                    _rc = chunk_parsed.get("reasoning_content")
                    if _rc:
                        _last_reasoning = str(_rc)
                    if chunk_parsed.get("done"):
                        # 计费：累加本轮 usage（插件在流结束时返回 usage）
                        _usage = chunk_parsed.get("usage") or {}
                        total_input_tokens += int(_usage.get("prompt_tokens", 0) or 0)
                        total_output_tokens += int(_usage.get("completion_tokens", 0) or 0)
                        total_cache_hit_tokens += int(_usage.get("prompt_cache_hit_tokens", 0) or 0)
                        break
                else:
                    break
        finally:
            # 3. 清理
            try:
                await _call_plugin_tool(
                    plugin_name, "end_chat",
                    {"chat_id": chat_id},
                    tool_manager,
                )
            except Exception:
                pass

        if not raw_tool_calls:
            break

        # 过渡语兜底（两层，都在工具执行/下一轮请求前开口）：
        # ① 慢工具直呼其名 → 各自的专用过渡语（换非 OpenAI 插件没提前报
        #    tool_name 时也覆盖）。
        # ② AI 判断：模型本轮主动调了应用工厂的任何工具（读指南/查列表/改/删
        #    /装）。tool_calls 本身就是 AI 对用户意图的判断，比关键词表准——
        #    "敌方的车是凭空出来的"这种说法关键词全漏，但模型照样先调
        #    read_app_guide。等 make_app 参数分片才开口等于让用户先干等
        #    模型想 38 秒（2026-12-05 08:00 实测），所以在这里就 yield。
        #    Agent 模式除外：§② 说的那些工具里 make_app/install_* 都是秒回的
        #    派发入口，模型紧接着就会说"已经交给 XX 了"，再补一句"我马上弄"就是重复。
        if nudges and not _hint_spoken and not full_text.strip():
            _hint_done = False
            for _tc in raw_tool_calls.values():
                _h = _make_hint(_tc.get("function_name", ""))
                if _h:
                    full_text += _h
                    yield _h
                    logger.info(f"[PluginLLM] 工具执行前补播过渡语: {_h}")
                    _hint_done = True
                    break
            if not _hint_done and not _agent_mode and any(
                    tc.get("function_name") in _APP_INTENT_TOOLS
                    for tc in raw_tool_calls.values()):
                _hint_spoken = True
                _last_speak_ts = time.monotonic()
                _ai_hint = "好，稍等一下，我马上弄。"
                full_text += _ai_hint
                yield _ai_hint
                logger.info(
                    "[PluginLLM] AI 意图判断命中（模型主动调了应用工厂工具），"
                    f"补播过渡语，工具: {[tc.get('function_name') for tc in raw_tool_calls.values()]}")

        # 工具调用前发送即时反馈（设备端显示"正在处理中"）
        if tool_manager and getattr(tool_manager, "channel", None):
            try:
                _tool_names = [tc["function_name"] for tc in raw_tool_calls.values()]
                await tool_manager.channel.send_json({
                    "type": "instruct",
                    "command_id": "on_tool_status",
                    "data": f"正在执行: {', '.join(_tool_names)}...",
                })
                logger.info(f"[PluginLLM] 已发送工具调用反馈: {', '.join(_tool_names)}")
            except Exception as _fb_err:
                logger.debug(f"[PluginLLM] 发送工具调用反馈失败: {_fb_err}")

        # 4. 构造 assistant 消息（含 tool_calls）追加到 messages
        assistant_msg = {
            "role": "assistant",
            "content": full_text or None,
            "tool_calls": [
                {
                    "id": tc["id"],
                    "type": "function",
                    "function": {
                        "name": tc["function_name"],
                        "arguments": tc["arguments"],
                    },
                }
                for tc in raw_tool_calls.values()
            ],
        }
        # DeepSeek 思考模式硬性要求：tool_calls 轮必须回传 reasoning_content
        # （空字符串也行）。没有这一条，下一轮 start_chat 直接 400，
        # 整个"多轮工具调用"流程就断了。
        if _last_reasoning:
            assistant_msg["reasoning_content"] = _last_reasoning
        messages.append(assistant_msg)

        # 5. 执行工具，结果追加为 tool 消息
        _round_dispatched = False  # 本轮是否派发了后台任务（派发轮保留"执行中…"屏显）
        for tc_data in raw_tool_calls.values():
            try:
                func_args = json.loads(tc_data["arguments"]) if tc_data["arguments"] else {}
            except json.JSONDecodeError:
                func_args = {}

            # 工具执行期间没有任何插件返回，心跳要手动续上
            _tick()
            logger.info(f"[PluginLLM] Calling tool: {tc_data['function_name']}({func_args})")

            tool_key = (tc_data["function_name"], json.dumps(func_args, sort_keys=True, ensure_ascii=False))
            if tool_key in failed_tool_calls:
                tool_result = ("This operation was already attempted but the service is unavailable, "
                               "please inform the user that this operation cannot be completed and do not try calling this tool again")
            elif _agent_mode and tool_manager and is_agent_dispatch_key(tc_data["function_name"]):
                # 耗时任务派发：立即返回派发确认文本作为 tool result，
                # 实际执行转后台（agent_tasks），完成后主动通知设备
                _tick()
                tool_result = await dispatch_long_task(tool_manager, tc_data["function_name"], func_args)
                _round_dispatched = True
                _tick()
            elif tool_manager:
                # 工具执行期间（现场写应用要多次设备往返，可能 20~30 秒）没有任何
                # 插件返回，心跳会断档，pipeline 的硬超时会把整轮对话砍掉。
                # 这里起一个 1 秒一次的续命任务，工具返回后立刻取消。
                ticker = None
                if progress_hook is not None:
                    async def _keepalive():
                        try:
                            while True:
                                await asyncio.sleep(1.0)
                                _tick()
                        except asyncio.CancelledError:
                            pass

                    ticker = asyncio.create_task(_keepalive())
                try:
                    tool_result = await tool_manager.call_tool(tc_data["function_name"], func_args)
                except StopPipeline:
                    logger.info("[PluginLLM] StopPipeline raised during tool call")
                    yield "__STOP_PIPELINE__"
                    return
                except Exception as e:
                    logger.error(f"[PluginLLM] Tool execution exception: {e}")
                    tool_result = f"Tool execution exception: {e}"
                finally:
                    if ticker is not None:
                        ticker.cancel()
            else:
                tool_result = f"Tool manager not initialized, cannot call {tc_data['function_name']}"

            if ("unavailable" in str(tool_result) or "failed" in str(tool_result)
                    or "暂不可用" in str(tool_result) or "失败" in str(tool_result)):
                failed_tool_calls.add(tool_key)

            _tick()
            logger.info(f"[PluginLLM] Tool {tc_data['function_name']} returned: {str(tool_result)[:200]}")
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc_data["id"],
                    "content": str(tool_result),
                }
            )

        # 所有工具执行完毕，清除客户端工具状态显示
        # （本轮派发了后台任务时保留"执行中…"，等完成通知收尾再清）
        if not _round_dispatched and tool_manager and getattr(tool_manager, "channel", None):
            try:
                await tool_manager.channel.send_json({
                    "type": "instruct",
                    "command_id": "on_tool_status",
                    "data": "",
                })
                logger.info("[PluginLLM] 工具执行完毕，已发送清除指令")
            except Exception as _clr_err:
                logger.debug(f"[PluginLLM] 发送清除指令失败: {_clr_err}")

    # 计费：暴露本轮累计 tokens，供 PluginLLMGateway 读取
    if usage_sink is not None:
        usage_sink["input_tokens"] = total_input_tokens
        usage_sink["output_tokens"] = total_output_tokens
        usage_sink["cache_hit_tokens"] = total_cache_hit_tokens


# ═══════════════════════════════════════════════════════════════
# TTS 适配器
# ═══════════════════════════════════════════════════════════════


async def call_tts_synthesize(
    text: str,
    config: dict | None = None,
    tool_manager=None,
    provider: str | None = None,
) -> AsyncIterator[TTSSynthEvent]:
    """通过 TTS 服务插件合成语音，逐事件产出。

    Args:
        text: 待合成文本
        config: 插件配置
        tool_manager: 工具管理器
        provider: 指定 Provider 名称

    Yields:
        TTSSynthEvent：kind="audio" 时 data 为音频字节；
                      kind="subtitle" 时 data 为 {words: [{word, start_ms, end_ms}]}
    """
    plugin_name = get_service_plugin("tts", provider)
    if not plugin_name:
        return

    import base64

    # 1. 开始合成（支持沙箱和内置两种模式）
    try:
        result = await asyncio.wait_for(
            _call_plugin_tool(
                plugin_name, "start_synthesis",
                {"text": text, "config": config or {}},
                tool_manager,
            ),
            timeout=TTS_START_TIMEOUT_S,
        )
    except asyncio.TimeoutError:
        logger.error(
            f"[TTS Plugin] start_synthesis 超时 {TTS_START_TIMEOUT_S}s，放弃本句: {text[:30]}"
        )
        return
    if result is None:
        return
    try:
        parsed = json.loads(result) if isinstance(result, str) else result
    except (json.JSONDecodeError, TypeError):
        parsed = {}
    if isinstance(parsed, dict) and parsed.get("error"):
        logger.error(f"[TTS Plugin] 合成失败: {parsed['error']}")
        return
    syn_id = parsed.get("syn_id") if isinstance(parsed, dict) else None
    if not syn_id:
        return

    # 2. 轮询获取音频/字幕事件（带硬上限，见文件头 TTS_* 超时常量）
    try:
        _deadline = time.monotonic() + TTS_TOTAL_TIMEOUT_S
        _last_event = time.monotonic()
        while True:
            _now = time.monotonic()
            if _now >= _deadline:
                logger.error(
                    f"[TTS Plugin] 合成超过 {TTS_TOTAL_TIMEOUT_S}s 硬上限，放弃本句: {text[:30]}"
                )
                break
            if _now - _last_event > TTS_IDLE_TIMEOUT_S:
                logger.error(
                    f"[TTS Plugin] {TTS_IDLE_TIMEOUT_S}s 无任何合成事件"
                    f"（连接疑似被服务端静默关闭），放弃本句: {text[:30]}"
                )
                break
            try:
                chunk = await asyncio.wait_for(
                    _call_plugin_tool(
                        plugin_name, "get_audio",
                        {"syn_id": syn_id},
                        tool_manager,
                    ),
                    timeout=TTS_CALL_TIMEOUT_S,
                )
            except asyncio.TimeoutError:
                logger.error(
                    f"[TTS Plugin] get_audio 超时 {TTS_CALL_TIMEOUT_S}s，放弃本句: {text[:30]}"
                )
                break
            try:
                chunk_parsed = json.loads(chunk) if isinstance(chunk, str) else chunk
            except (json.JSONDecodeError, TypeError):
                chunk_parsed = {}
            if isinstance(chunk_parsed, dict):
                if chunk_parsed.get("error") or chunk_parsed.get("done"):
                    break
                subtitle = chunk_parsed.get("subtitle")
                if subtitle:
                    _last_event = time.monotonic()
                    yield TTSSynthEvent("subtitle", {"words": subtitle})
                    continue
                audio_b64 = chunk_parsed.get("audio_base64", "")
                if audio_b64:
                    _last_event = time.monotonic()
                    yield TTSSynthEvent("audio", base64.b64decode(audio_b64))
                else:
                    # 空包（插件侧 recv 超时返回）——不计入"有进展"
                    continue
            else:
                break
    finally:
        # 3. 清理
        try:
            await _call_plugin_tool(
                plugin_name, "end_synthesis",
                {"syn_id": syn_id},
                tool_manager,
            )
        except Exception:
            pass


# ═══════════════════════════════════════════════════════════════
# ASR 适配器
# ═══════════════════════════════════════════════════════════════


class ASRPluginSession:
    """ASR 插件会话句柄，管理 ASR 生命周期。"""

    def __init__(self, plugin_name: str, session_id: str):
        self.plugin_name = plugin_name
        self.session_id = session_id
        self._closed = False

    async def send_audio(self, audio_data: bytes, tool_manager=None) -> dict:
        """发送音频数据到 ASR 插件。"""
        if self._closed:
            return {"text": "", "is_final": True}
        import base64
        result = await _call_plugin_tool(
            self.plugin_name, "send_audio",
            {"session_id": self.session_id, "audio": base64.b64encode(audio_data).decode("ascii")},
            tool_manager,
        )
        if result is None:
            return {"text": "", "is_final": True, "error": "plugin not loaded"}
        try:
            parsed = json.loads(result) if isinstance(result, str) else result
        except (json.JSONDecodeError, TypeError):
            parsed = {}
        return parsed if isinstance(parsed, dict) else {}

    async def get_result(self, tool_manager=None) -> dict:
        """获取 ASR 识别结果。"""
        if self._closed:
            return {"text": "", "is_final": True}
        result = await _call_plugin_tool(
            self.plugin_name, "get_result",
            {"session_id": self.session_id},
            tool_manager,
        )
        if result is None:
            return {"text": "", "is_final": True, "error": "plugin not loaded"}
        try:
            parsed = json.loads(result) if isinstance(result, str) else result
        except (json.JSONDecodeError, TypeError):
            parsed = {}
        return parsed if isinstance(parsed, dict) else {}

    async def close(self, tool_manager=None) -> str:
        """关闭 ASR 会话，返回最终文本。"""
        if self._closed:
            return ""
        self._closed = True
        result = await _call_plugin_tool(
            self.plugin_name, "end_session",
            {"session_id": self.session_id},
            tool_manager,
        )
        if result is None:
            return ""
        try:
            parsed = json.loads(result) if isinstance(result, str) else result
        except (json.JSONDecodeError, TypeError):
            parsed = {}
        if isinstance(parsed, dict):
            return parsed.get("final_text", "")
        return ""


async def create_asr_session(
    config: dict | None = None,
    tool_manager=None,
    provider: str | None = None,
) -> ASRPluginSession | None:
    """创建 ASR 识别会话。返回 ASRPluginSession 句柄。"""
    plugin_name = get_service_plugin("asr", provider)
    if not plugin_name:
        return None

    result = await _call_plugin_tool(
        plugin_name, "start_session",
        {"config": config or {}},
        tool_manager,
    )
    if result is None:
        return None
    try:
        parsed = json.loads(result) if isinstance(result, str) else result
    except (json.JSONDecodeError, TypeError):
        parsed = {}
    if isinstance(parsed, dict) and parsed.get("error"):
        logger.error(f"[ASR Plugin] 创建会话失败: {parsed['error']}")
        return None
    session_id = parsed.get("session_id") if isinstance(parsed, dict) else None
    if not session_id:
        return None
    return ASRPluginSession(plugin_name, session_id)


async def prewarm_asr(
    config: dict | None = None,
    tool_manager=None,
    provider: str | None = None,
) -> int:
    """预热 ASR 连接池（设备连接时调用），返回成功创建连接数。"""
    plugin_name = get_service_plugin("asr", provider)
    if not plugin_name:
        return 0
    result = await _call_plugin_tool(
        plugin_name, "prewarm",
        {"config": config or {}},
        tool_manager,
    )
    if result is None:
        return 0
    try:
        parsed = json.loads(result) if isinstance(result, str) else result
    except (json.JSONDecodeError, TypeError):
        parsed = {}
    if isinstance(parsed, dict):
        return int(parsed.get("created", 0))
    return 0