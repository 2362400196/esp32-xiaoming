"""Agent 耗时任务派发与完成通知（阶段 2/3 核心）

设计原则（用户拍板的交互形态）：
- 普通问答的快速工具（查天气、放音乐）保持同步直调，行为不变；
- 耗时任务（现场写 Lua 应用、装游戏、做绘本）派发给对应 Agent 后台执行：
    派发时 → 设备屏显"{Agent} 执行中…"，LLM 回复"已交给 XX，完成后叫你"
    完成时 → 服务端主动合成 TTS 推给设备播报结果（设备空闲时），
             设备忙时降级为屏显，避免撞音频流
- 设备端零改动：复用 on_tool_status 屏显指令与 speak_direct 音频通路。

后台执行的关键点：工具通道默认超时 15s（防会话卡死），耗时任务必须
绕开它（call_tool(timeout=LONG_TASK_TIMEOUT)），且 use_cache=False——
安装类工具的副作用不该被缓存吞掉。
"""
from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from typing import Optional

from src.infrastructure.logging import get_logger
from src.infrastructure.task_manager import background_task
from src.use_cases.agent_registry import (
    get_agent,
    is_agent_dispatch_key,
    rewrite_tool_schemas_for_agent,  # noqa: F401 — 转发兼容（adapter/gateways 从这里 import）
)

logger = get_logger(__name__)

# SessionState 在 _wait_device_idle / _notify_done 都要用，放模块级避免局部导入重复
from src.domain.entities import SessionState  # noqa: E402

# 兜底映射：注册表缓存异常时按工具名猜 Agent 名称（正常路径走 agent_registry）
LONG_TASK_AGENTS = {
    "make_app": "Lua 应用 Agent",
    "install_games": "游戏 Agent",
    # 绘本要逐页调模型画插画，一本 6 页实测一分钟上下，必须走后台
    "make_picture_book": "绘本 Agent",
}

# 后台任务超时（秒）：远大于通道默认 15s，现场写应用实测 20s+
LONG_TASK_TIMEOUT = 600

# 成功时**不要**再播报"任务完成了"的工具。
# 理由：这些工具成功后设备自己立刻开始发声（绘本在逐页念故事），服务端再补
# 一句"你交给绘本 Agent 的任务完成了"会和第一页的朗读抢同一条播报通道。
# 现场（2026-12-14 22:42:57）：两条 TTS 相差 0.8 秒并发，tts_task_id 都是
# 0010，孩子听到的是"先讲故事、后插一句任务完成"。失败仍然要播报。
QUIET_ON_SUCCESS = {"make_picture_book"}

# 完成判定：工具返回文本里带这些字样视为失败（与 llm_gateways failed_tool_calls 口径一致）
# 后三条是 call_tool 的兑底文案（工具不存在/参数不符/抛异常），带宽了它们，任务
# 才算真的跑了，否则"工具执行异常"会被当成成功结果播给用户。
_FAIL_MARKS = ("失败", "超时", "不可用", "unavailable", "failed", "没过校验", "语法错误", "error",
               "执行异常", "未找到工具", "参数校验失败",
               # 商店里没有用户点名要的东西（install_games/install_ebooks 的拒绝文案）。
               # 不加进来就会出现"装不了"却被判成功、再播报"任务完成了"的矛盾。
               "装不了")
# 代码修复迭代的最大轮数
MAX_CODE_FIX_ROUNDS = 10

# 后台代码生成的输出预算（reasoning + content 共用）与超时。
# 实测（2026-12-13，推箱子，deepseek-v4-flash）：16384 预算时思考吃满 16384 token，
# 55.6 秒后 content 为空；而关掉思考后 9.1 秒就出 10508 字并通过校验。
# 所以默认请求关思考（generate_ex no_thinking），这里的预算主要给“不认 thinking
# 参数”的其他兼容服务兼底。
CODEGEN_MAX_TOKENS = 32768
CODEGEN_MAX_TOKENS_CAP = 65536
CODE_GEN_TIMEOUT = 240.0

# 任务完成播报前，最多等设备回到空闲多久（秒）。
# 现场事故（2026-12-13 14:47，五子棋任务）：派发后 7 秒就装完了，那时用户
# 还在听回复“装好会主动通知你”，FSM 处在 TTS 收尾 → 一次判定为“忙” → 只
# 屏显不播报。用户看到的只是前端面板“已完成”，耳朵里什么都没有。
# 所以改成：忙就等（等它把这轮话说完），等到空闲再播；超过上限才降级屏显。
NOTIFY_IDLE_WAIT = 60.0

# 设备刚收到 session_end 时，要先等它把拆解动作做完再用播报。
# 现场事故（2026-12-13 06:58，五子棋任务）：ASR 5s 无语音，服务端 06:58:45.485
# 发 session_end，06:58:45.657（0.17s 后）就开始推播报。设备正在 audio_mic_stop()
# → audio_spk_stop() → wakeup_resume() → 降频省电，喇叭被停掉，用户只听到
# “已安装并校验通过 1 个...” 的前几个字，后面的全没出来。
NOTIFY_SETTLE_AFTER_SESSION_END = 3.0

# 播报文案上限：install_games 全量安装时会返回一长串应用 id，真念出来是
# “balance、birds、calendar、catch…”，既吵又听不懂。屏显/日志仍保留全文。
SPEECH_TEXT_LIMIT = 100


@dataclass
class AgentTask:
    """一个派发出去的耗时任务"""

    task_id: str
    tool_name: str  # 派发入口名（内置=工具名，自定义=agent_<id>）
    real_tool: str = ""  # 后台真正执行的工具（make_app/picture_book 型；general 型为空）
    agent_name: str = ""
    agent_id: str = ""  # Agent 定义 id（general 型后台按 id 回查工具箱）
    engine: str = "make_app"  # make_app=固定管线 / general=LLM工具循环 / picture_book=绘本管线
    agent_prompt: str = ""  # Agent 专属人设（三种引擎都并入 system prompt）
    agent_tools: list = field(default_factory=list)  # general 型工具箱
    device_id: str = ""
    arguments: dict = field(default_factory=dict)
    status: str = "running"  # running / done / failed
    # 面向用户的"正在干什么"：后台长任务动辄几分钟，控制台只显示"执行中"
    # 等于黑箱（用户原话："不知道它在干什么"）。这里在每个执行节点写入
    # 一句人话阶段描述，随 /agents/tasks 一起下发，前端按秒显示已用时。
    phase: str = "排队中"
    phase_updated_at: float = field(default_factory=time.time)
    attempts: int = 0  # 代码生成/修复轮次（make_app 型）
    step: int = 0  # 工具循环步数（general 型）
    created_at: float = field(default_factory=time.time)
    finished_at: float = 0.0
    summary: str = ""
    # 成功时不播报：有些工具成功后设备自己就在发声（绘本在念故事），
    # 服务端再补一句"任务完成了"会和正文撞在一起
    quiet: bool = False
    # 播报重试标记（内部，不对外暴露）：确认不到播放完成时只重试一次
    _retried_notify: bool = field(default=False, repr=False)
    # 微信派发的任务：完成/失败时把结果回执到这个微信会话（设备离线也能收到）
    wechat_chat_id: str = ""


# 进程内任务注册表（MVP 内存态；设备重连后按 device_id 查询最近任务，
# 持久化与离线补发等阶段 3 后续再做）
_tasks: dict[str, AgentTask] = {}


def get_task(task_id: str) -> Optional[AgentTask]:
    return _tasks.get(task_id)


def list_tasks(device_id: str = "") -> list[AgentTask]:
    """列出任务（可按设备过滤），新的在前。"""
    items = [t for t in _tasks.values() if not device_id or t.device_id == device_id]
    return sorted(items, key=lambda t: t.created_at, reverse=True)


def _set_phase(task: "AgentTask", phase: str, *, attempts: int = -1, step: int = -1) -> None:
    """更新任务阶段（前端"它在干什么"的唯一数据来源）。

    attempts/step 传 -1 表示不变；只做内存赋值，无 IO，可在热路径随便调。
    """
    task.phase = phase
    task.phase_updated_at = time.time()
    if attempts >= 0:
        task.attempts = attempts
    if step >= 0:
        task.step = step


def _summarize(result) -> str:
    text = str(result).replace("\n", " ").strip()
    return text[:150]


async def dispatch_long_task(tool_manager, tool_name: str, arguments: dict) -> str:
    """把耗时工具转入后台执行，立即返回给 LLM 的派发确认文本。

    返回值作为 tool result 进入下一轮对话，引导 LLM 用自然的话术
    告知用户"已交给 XX，完成后叫你"，而不是傻等结果。
    """
    agent = get_agent(tool_name) or {}
    agent_name = agent.get("name") or LONG_TASK_AGENTS.get(tool_name, "Agent")
    # 工具箱兼容两种形态（to_dict 已解析成 list；DEFAULT_AGENTS 兜底 dict 是 JSON 字符串）
    a_tools = agent.get("tools") or []
    if isinstance(a_tools, str):
        try:
            import json as _json
            a_tools = _json.loads(a_tools)
        except Exception:
            a_tools = []
    a_engine = agent.get("engine") or (
        "general" if (tool_name.startswith("agent_") and not agent.get("tool_name")) else "make_app"
    )
    _task_args = dict(arguments or {})
    _wechat_chat_id = str(_task_args.pop("_wechat_chat_id", "") or "")
    task = AgentTask(
        task_id=uuid.uuid4().hex[:12],
        # tool_name 存派发入口名（内置=工具名，自定义=agent_<id>，仅日志/追踪用）
        tool_name=tool_name,
        # real_tool 才是后台真正要调的工具（make_app/picture_book 型；general 型走工具循环）
        real_tool=(agent.get("tool_name") or tool_name) if a_engine != "general" else "",
        agent_name=agent_name,
        agent_id=str(agent.get("id") or ""),
        engine=a_engine,
        agent_prompt=str(agent.get("prompt") or ""),
        agent_tools=[str(t) for t in (a_tools or [])],
        device_id=getattr(tool_manager, "device_id", "") or "",
        arguments=_task_args,
        wechat_chat_id=_wechat_chat_id,
    )
    _tasks[task.task_id] = task
    # 防膨胀：只留最近 50 条
    if len(_tasks) > 50:
        for old in sorted(_tasks.values(), key=lambda t: t.created_at)[:-50]:
            _tasks.pop(old.task_id, None)

    # 屏显派发状态（复用 on_tool_status，设备端零改动）
    channel = getattr(tool_manager, "channel", None)
    if channel is not None:
        try:
            await channel.send_json({
                "type": "instruct",
                "command_id": "on_tool_status",
                "data": f"{agent_name} 执行中…",
            })
        except Exception as e:
            logger.debug(f"[AgentTask] 派发状态推送失败: {e}")

    logger.info(f"[AgentTask] 任务 {task.task_id} 已派发给 {agent_name} "
                f"(device={task.device_id}, tool={tool_name})")
    background_task(_run_long_task(tool_manager, task), name=f"agent_task_{task.task_id}")

    return (
        f"任务已受理，已派发给{agent_name}在后台执行（预计几十秒到几分钟）。"
        f"请立即用自然的话术告知用户：已经交给{agent_name}了，做好了会主动通知你。"
        f"不要等待、不要轮询任务结果。"
    )


def _make_llm_gateway(tool_manager, max_tokens: int = 16384):
    """后台 Agent 专用 LLM 通道：设备自己的 LLM 凭据。

    有设备凭据时**优先直连** OpenAILLMGateway，不共用前台会话的插件沙箱
    会话。现场事故（2026-12-13 12:52）：用户说完话 session_end 后，后台还在
    用同一 chat_id 轮询 llm_openai 插件 → “LLM error: session not found” →
    插件进程 get_next 超时被强杀重启，一次代码生成白烧 5 分钟。
    只在没配 Key（或 provider 不是 OpenAI 兼容）时才回退插件网关；两者都没有
    直接报错，否则 README 里“配个 Key 就能跑”的默认部署用不了 Agent。

    不传 tool_manager——纯文本生成，避免后台再触发工具循环。
    调用方用完必须 ``await gw.aclose()``（直连网关持有 HTTP 客户端）。
    """
    from src.interfaces.plugin_gateways import create_plugin_llm_gateway

    uc = getattr(tool_manager, "user_config", None)
    provider = (getattr(uc, "llm_type", "") or "").strip() or None
    try:
        creds = uc.get_llm_config(provider) if uc else {}
    except Exception:
        creds = {}
    config = {
        "provider": provider or "",
        "api_key": creds.get("api_key") or "",
        "base_url": creds.get("base_url") or "",
        "model": creds.get("model") or "",
        "max_tokens": max_tokens,
        # 大预算生成可能跑过一分钟，SDK 默认 120s 会先断（关思考后通常 10s 内）
        "request_timeout": CODE_GEN_TIMEOUT,
    }

    # OpenAI 兼容 provider 白名单：这些直连语义确定；其余（自定义插件协议）
    # 仍然交给插件，避免直连把插件特有的鉴权/字段搞坏。
    _OPENAI_COMPAT = {"", "openai", "openai_compatible", "deepseek", "moonshot", "siliconflow", "zhipu",
                      "qwen", "dashscope", "openrouter", "azure_openai"}
    if config["api_key"] and (provider or "") in _OPENAI_COMPAT:
        from src.interfaces.llm_gateways import OpenAILLMGateway

        logger.info(f"[AgentTask] 后台 LLM 走直连（provider={provider or '默认'}，"
                    f"避开插件会话共享）")
        return OpenAILLMGateway(config=config, tool_manager=None)

    gw = create_plugin_llm_gateway(config=config, tool_manager=None)
    if gw is not None:
        logger.info(f"[AgentTask] 后台 LLM 走插件网关（provider={provider or '默认'}）")
        return gw

    raise RuntimeError(
        "没有可用的 LLM：既没安装 LLM 服务插件，这台设备也没配置 API Key，"
        "后台没法生成内容。请先在设备设置里填一个 LLM 的 Key。"
    )


async def _close_quietly(gw) -> None:
    """关闭后台网关（直连网关持 HTTP 客户端，不关会在进程退出时刷
    'Event loop is closed'）。任何异常都吞掉：后台任务的收尾不该影响结果。"""
    aclose = getattr(gw, "aclose", None)
    if aclose is None:
        return
    try:
        await aclose()
    except Exception as e:
        logger.debug(f"[AgentTask] 关闭后台网关异常: {e}")


def _filter_tool_args(tool_name: str, args: dict) -> dict:
    """按内置工具的真实签名裁剪参数。

    派发 schema 是"轻量版"（LLM 只报需求，字段名如 description），未必等于
    工具形参。Python 工具不收未知 kwargs，多传一个参数就是 TypeError，而
    call_tool 会把它兜成"工具执行异常"文本——任务看起来 done，实际什么都没干。
    声明了 ``**kwargs`` 的工具原样透传。
    """
    if not args:
        return {}
    try:
        import inspect

        from src.use_cases.tools_system import get_tool

        td = get_tool(tool_name)
        func = getattr(td, "func", None) if td is not None else None
        if func is None:
            return dict(args)
        params = inspect.signature(func).parameters
        if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
            return dict(args)
        allowed = {
            n for n, p in params.items()
            if p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        }
        dropped = sorted(k for k in args if k not in allowed)
        if dropped:
            logger.info(f"[AgentTask] 工具 {tool_name} 不接受参数 {dropped}，已忽略")
        return {k: v for k, v in args.items() if k in allowed}
    except Exception as e:
        logger.debug(f"[AgentTask] 参数裁剪跳过（{tool_name}）: {e}")
        return dict(args)


async def _generate_lua_code(tool_manager, args: dict, persona: str = "",
                            task: Optional[AgentTask] = None) -> str:
    """后台生成 Lua 应用源码：取写法指南 → 调设备配置的 LLM 生成。"""
    if task is not None:
        _set_phase(task, "正在准备写法指南")
    guide = ""
    try:
        guide = await tool_manager.call_tool("read_app_guide", {}, use_cache=False, timeout=30)
    except Exception as e:
        logger.warning(f"[AgentTask] 后台取写法指南失败（继续生成）: {e}")

    gw = _make_llm_gateway(tool_manager, max_tokens=CODEGEN_MAX_TOKENS)
    try:
        return await _generate_with_gateway(gw, args, guide, persona, task=task)
    finally:
        # 直连网关持有 HTTP 客户端，用完必须关（否则进程退出时刷 Event loop is closed）
        await _close_quietly(gw)


async def _generate_with_gateway(gw, args: dict, guide, persona: str = "",
                                 task: Optional[AgentTask] = None) -> str:
    """（内部）用给定网关生成 Lua 源码 + 校验迭代；不负责关闭网关。"""

    parts = [f"为 ESP32-S3 设备写一个 Lua 应用的完整源码。",
             f"应用名：{args.get('name', '')}",
             f"功能需求：{args.get('description', '')}"]
    if args.get("app_id"):
        parts.append(f"这是覆盖已有应用（app_id={args['app_id']}），保持原有入口不变。")
    if args.get("icon_char"):
        parts.append(f"图标字符：{args['icon_char']}")
    if guide:
        parts.append("以下是设备端应用写法指南（函数名/参数以此为准，严禁凭印象）：\n" + str(guide))
    parts.append("只输出完整可运行的 Lua 源码，不要解释，不要 markdown 代码围栏。")
    base_prompt = "\n\n".join(parts)

    from src.plugins.app_factory.lua_check import verify as lua_verify

    async def _ask(messages, max_tokens: int):
        """调一次模型，返回 (剥离围栏后的代码, 元信息)。

        优先走 generate_ex（能拿到 finish_reason / reasoning_tokens）；插件网关
        没有这个方法时退回 generate()，此时元信息为空，绝不会把预算耗尽当成
        “空回复”处理。
        """
        ex = getattr(gw, "generate_ex", None)
        meta = None
        if callable(ex):
            try:
                res = await asyncio.wait_for(
                    ex(messages, max_tokens=max_tokens, no_thinking=True),
                    timeout=CODE_GEN_TIMEOUT,
                )
                if isinstance(res, dict):
                    meta = res
            except TypeError:
                meta = None

        if meta is None:
            text = str(await asyncio.wait_for(
                gw.generate(messages), timeout=CODE_GEN_TIMEOUT)).strip()
            meta = {"content": text, "finish_reason": None, "reasoning_tokens": None}

        code = str(meta.get("content") or "").strip()
        # 剥掉 markdown 围栏。围栏可能出现在回复中间（前面混着"还在写，稍等一下"之类的
        # 口头语，实测抓星星/打地鼠两连踩），所以不能只处理 startswith 的情况：
        # 取第一个开栏行之后、下一个 ``` 之前的全部内容；没有闭栏就取到结尾。
        if "```" in code:
            open_end = code.find("\n", code.find("```"))
            if open_end == -1:
                code = ""
            else:
                close = code.find("```", open_end)
                code = code[open_end + 1:] if close == -1 else code[open_end + 1:close]
        return code.strip(), meta

    # 生成 → 校验 → 带错误信息迭代修复，直到通过；最多 MAX_CODE_FIX_ROUNDS 轮。
    # 人设必须走 system 消息（adapter/plugin 不读 config["system_prompt"]，
    # 插件默认"语音助手"人设会让模型只回几十字的对话文本——实测踩坑）
    codegen_system = (
        "你是 ESP32-S3 Lua 应用开发专家。收到需求后直接输出完整可运行的 Lua 源码，"
        "不要解释、不要闲聊、不要提问，只输出代码。"
    )
    if persona:
        codegen_system = f"{codegen_system}\n你的专属人设与专长要求：{persona}"
    messages = [{"role": "system", "content": codegen_system},
                {"role": "user", "content": base_prompt}]
    last_err = "生成内容为空"
    budget = CODEGEN_MAX_TOKENS
    attempt = 0
    while attempt < MAX_CODE_FIX_ROUNDS:
        attempt += 1
        if task is not None:
            if attempt == 1:
                _set_phase(task, "正在写代码（首次生成）", attempts=attempt)
            else:
                _set_phase(task, f"正在重写代码（第 {attempt} 轮）", attempts=attempt)

        _t0 = time.time()
        code, meta = await _ask(messages, budget)
        _took = time.time() - _t0
        logger.info(f"[AgentTask] 第 {attempt} 轮生成: {len(code)} 字符, {_took:.1f}s, "
                    f"finish={meta.get('finish_reason')}, "
                    f"reasoning_tokens={meta.get('reasoning_tokens')}, "
                    f"max_tokens={budget}")

        if not code:
            truncated = meta.get("finish_reason") == "length"
            if truncated and budget < CODEGEN_MAX_TOKENS_CAP:
                # 思考把预算吃光了：加预算原样重试，不消耗“修复轮”
                budget = min(budget * 2, CODEGEN_MAX_TOKENS_CAP)
                logger.warning(f"[AgentTask] 第 {attempt} 轮输出被截断（思考占用预算），"
                               f"预算提到 {budget} 重试")
                attempt -= 1
                continue
            last_err = "模型输出被截断" if truncated else "生成内容为空"
            # 空回复不能拿“上一版代码没过校验”去修——那会白烧一轮 50 秒以上
            messages = [
                {"role": "system", "content": codegen_system},
                {"role": "user", "content": base_prompt},
                {"role": "user", "content":
                 "上一次回复是空的。请直接输出完整可运行的 Lua 源码，"
                 "不要解释、不要围栏；如果实现过长，请优先保证语法完整、功能精简。"},
            ]
            continue

        last_err = lua_verify(code)  # None = 通过（语法+白名单+桩跑）
        if last_err is None:
            if attempt > 1:
                logger.info(f"[AgentTask] 第 {attempt} 轮修改后代码通过校验 ({len(code)} 字符)")
            return code
        logger.warning(f"[AgentTask] 第 {attempt}/{MAX_CODE_FIX_ROUNDS} 轮未通过校验: "
                       f"{last_err[:160]} (内容 {len(code)} 字符, 开头: {code[:60]!r})")
        if task is not None:
            _set_phase(task, f"第 {attempt} 轮校验未通过，正在修复", attempts=attempt)
        messages = [
            {"role": "system", "content": codegen_system},
            {"role": "user", "content": base_prompt},
            {"role": "assistant", "content": code or "（空回复）"},
            {"role": "user",
             "content": f"你上一版代码没通过校验，错误如下：\n{last_err}\n\n"
                        f"修复所有问题后，只输出改好的完整 Lua 源码，不要解释、不要围栏。"},
        ]
    raise RuntimeError(
        f"生成的代码自动修复了 {MAX_CODE_FIX_ROUNDS} 轮还是没能通过校验，这次没装上。"
        f"（最后一处错误：{str(last_err)[:80]}）"
    )


# ===== 通用 Agent：LLM 工具循环 =====

# 最大步数（一步 = 一轮 LLM 决策，可能对应一次工具调用）
MAX_AGENT_STEPS = 15


def _extract_json(text: str):
    """从模型回复里抠出 JSON 对象（容忍 markdown 围栏与前后废话），失败返回 None"""
    import json as _json

    if "```" in text:
        open_end = text.find("\n", text.find("```"))
        if open_end != -1:
            close = text.find("```", open_end)
            text = text[open_end + 1:] if close == -1 else text[open_end + 1:close]
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        obj = _json.loads(text[start:end + 1])
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


async def _run_general_agent(tool_manager, task: AgentTask) -> str:
    """通用 Agent 后台执行：规划 + 多步工具循环 + 进度播报。

    文本协议（不依赖供应商 function-calling，任何 LLM 都能跑）：
    - 规划阶段：模型回复 JSON {"plan": [{"step":1,"action":"...","tool":"..."}], "note":"..."}
    - 执行阶段：每轮只回一个 JSON ——
        {"tool":..,"args":..} 调工具 / {"done":..} 完成 / {"fail":..} 放弃
    工具经 tool_manager.call_tool 真实执行，结果回传进对话继续下一轮。
    关键步骤执行后主动向设备推送进度，让过程可感知。
    返回面向用户的总结文本；失败抛 RuntimeError。
    """
    from src.use_cases.agent_registry import catalog_desc_of, catalog_tool_names

    # 工具集改为运行时动态生成：从当前设备实际可用的全部工具取，
    # 不再依赖创建时的静态白名单。插件没装的工具不会出现，
    # 插件装完后自动可用，无需改 Agent 配置。
    schemas = tool_manager.get_all_tools_schema()
    available_names = {
        (s or {}).get("function", {}).get("name", "")
        for s in schemas if isinstance(s, dict)
    }
    available_names.discard("")

    # 如果有创建时勾选的工具，与运行时可用集取交集（创建时勾的
    # 可能因插件未装而不可用，运行时过滤掉）
    if task.agent_tools:
        allowed = catalog_tool_names()
        tool_names = sorted(
            t for t in (task.agent_tools or []) if t in allowed and t in available_names
        )
    else:
        # 通用 Agent（tools=[]）：用运行时全部可用工具，自主选择
        tool_names = sorted(available_names)

    if not tool_names:
        raise RuntimeError("该设备当前没有可用工具，无法执行任务")

    # 只保留 Agent 工具目录里注册过的 + 系统内置工具，避免把
    # 供应商管线（asr_*/tts_*）等内部工具暴露给 Agent
    catalog_names = catalog_tool_names()
    # 系统内置工具（hello/list_skills/read_skill_document）始终可用
    builtin_fallback = {"hello", "list_skills", "read_skill_document"}
    tool_names = [t for t in tool_names if t in catalog_names or t in builtin_fallback]

    tool_lines = "\n".join(f"- {n}: {catalog_desc_of(n)}" for n in tool_names)
    task_desc = str(
        task.arguments.get("description") or task.arguments.get("task") or ""
    ).strip() or "（用户没有给具体描述，请根据你的能力与工具判断该做什么）"

    system = (
        f"你是{task.agent_name}，一个运行在 ESP32 智能音箱后台的自主 Agent。\n"
        f"你的专属人设与专长：{task.agent_prompt or '（无，按常识行事）'}\n\n"
        f"你可以使用以下工具完成任务：\n{tool_lines}\n\n"
        f"工作方式分为两个阶段：\n"
        f"【第一阶段：规划】先回复一个 JSON 规划任务步骤：\n"
        f'{{"plan": [{{"step": 1, "action": "这一步做什么", "tool": "预计用的工具名，可空"}}, ...], "note": "给用户的一句话进度说明"}}\n'
        f"  规划列 1-5 步即可，不要过度拆分；如果任务很简单一步就能完成，plan 也只列一步。\n"
        f"  note 会直接展示给用户，请用自然的人话，20字以内。\n"
        f"【第二阶段：执行】规划完成后，每轮只回复一个 JSON 对象（不要多余文字、不要 markdown 围栏），三选一：\n"
        f'{{"tool": "工具名", "args": {{...}}}} —— 调用工具，结果会回传给你，你继续思考下一步\n'
        f'{{"done": "任务完成的简短总结，50字以内，面向用户的口吻"}}\n'
        f'{{"fail": "无法完成任务的原因，50字以内"}}\n'
        f"注意：工具结果只有你能看到，用户听不到；任务要么 done 要么 fail，不要停在中间。"
    )
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": f"任务：{task_desc}"},
    ]

    # 通用 Agent 每步只回一个 JSON：2048 预算对思考型模型同样会被 reasoning 吃光，
    # 表现为"回复无法解析"，因此同样关思考并给够预算。
    gw = _make_llm_gateway(tool_manager, max_tokens=4096)
    try:
        # 阶段一：规划
        plan_text, messages = await _run_general_planning(gw, task, messages, tool_names, task_desc)
        if plan_text:
            _set_phase(task, plan_text)
            # 向设备推送进度
            await _push_progress(tool_manager, task.agent_name, plan_text)
        # 阶段二：执行
        return await _run_general_loop(gw, tool_manager, task, messages, tool_names)
    finally:
        await _close_quietly(gw)


async def _run_general_planning(gw, task: AgentTask, messages: list,
                                tool_names: list, task_desc: str) -> tuple[str, list]:
    """规划阶段：让 LLM 先输出任务步骤规划，再进入执行。

    返回 (给用户看的规划说明, 更新后的消息列表)。规划说明会通过
    _set_phase 写入任务状态、通过 _push_progress 推送到设备。
    规划失败（模型没输出合法 JSON）不中断任务，降级为直接进入执行。
    """
    ex = getattr(gw, "generate_ex", None)
    if callable(ex):
        res = await asyncio.wait_for(
            ex(messages, max_tokens=4096, no_thinking=True), timeout=300)
        reply = str((res or {}).get("content") or "").strip()
    else:
        reply = str(await asyncio.wait_for(gw.generate(messages), timeout=300)).strip()

    obj = _extract_json(reply)
    plan_text = ""
    if obj is not None and "plan" in obj:
        steps = obj.get("plan") or []
        note = str(obj.get("note") or "").strip()
        if steps:
            step_lines = []
            for i, s in enumerate(steps[:5], 1):
                if isinstance(s, dict):
                    action = str(s.get("action") or s.get("desc") or "").strip()
                    if action:
                        step_lines.append(f"{i}. {action}")
            if step_lines:
                if note:
                    plan_text = note
                elif len(step_lines) <= 2:
                    plan_text = "计划：" + "；".join(step_lines)
                else:
                    plan_text = f"已规划 {len(step_lines)} 个步骤，开始执行"
    elif obj is not None and "tool" in obj:
        # 模型跳过规划直接想调工具：允许，不强制
        logger.info(f"[AgentTask] 任务 {task.task_id} 模型跳过规划直接进入执行")
        messages.append({"role": "assistant", "content": reply})
        return "", messages

    # 把规划结果并入对话，让 LLM 进入执行阶段
    messages.append({"role": "assistant", "content": reply or "（规划回复为空）"})
    messages.append({"role": "user", "content":
        "规划已确认，现在开始按步骤执行。每轮只回复一个 JSON 对象："
        '{"tool": "工具名", "args": {...}} 调工具，'
        '或 {"done": "完成总结"}，或 {"fail": "失败原因"}。不要其他文字。'})
    return plan_text, messages


async def _push_progress(tool_manager, agent_name: str, text: str) -> None:
    """向设备推送执行进度（通过 on_tool_status 屏显指令）。

    复用现有通道，设备端零改动。失败静默，不影响主流程。
    """
    channel = getattr(tool_manager, "channel", None)
    if channel is None:
        return
    try:
        await channel.send_json({
            "type": "instruct",
            "command_id": "on_tool_status",
            "data": f"{agent_name}：{text}",
        })
    except Exception as e:
        logger.debug(f"[AgentTask] 进度推送失败: {e}")


async def _run_general_loop(gw, tool_manager, task: AgentTask, messages: list, tool_names: list) -> str:
    """（内部）通用 Agent 的工具循环主体；不负责关闭网关。

    改进点：
    - 工具调用成功后，对关键步骤向设备推送进度
    - 工具调用失败时，给 LLM 结构化的降级指引（换工具/换参数/换策略）
    """
    parse_fails = 0
    for step in range(1, MAX_AGENT_STEPS + 1):
        ex = getattr(gw, "generate_ex", None)
        if callable(ex):
            res = await asyncio.wait_for(
                ex(messages, max_tokens=4096, no_thinking=True), timeout=300)
            reply = str((res or {}).get("content") or "").strip()
        else:
            reply = str(await asyncio.wait_for(gw.generate(messages), timeout=300)).strip()
        obj = _extract_json(reply)
        if obj is None:
            parse_fails += 1
            logger.warning(f"[AgentTask] 任务 {task.task_id} 第 {step} 步回复无法解析: {reply[:120]!r}")
            if parse_fails >= 3:
                raise RuntimeError("Agent 连续多轮回复格式错误，任务中止")
            messages.append({"role": "assistant", "content": reply or "（空回复）"})
            messages.append({"role": "user", "content":
                '回复必须是单个 JSON 对象：{"tool":...,"args":...} 或 {"done":...} 或 {"fail":...}，'
                "不要任何其他文字。"})
            continue
        parse_fails = 0
        if obj.get("done"):
            logger.info(f"[AgentTask] 任务 {task.task_id} 工具循环完成，共 {step} 步")
            return str(obj["done"]).strip()
        if obj.get("fail"):
            raise RuntimeError(str(obj["fail"]).strip()[:120] or "Agent 判断任务无法完成")
        tool = obj.get("tool")
        if not tool or tool not in tool_names:
            messages.append({"role": "assistant", "content": reply})
            messages.append({"role": "user", "content":
                f"「{tool}」不在你的工具箱里。可用工具：{'、'.join(tool_names)}。请重新回复 JSON。"})
            continue
        call_args = obj.get("args") if isinstance(obj.get("args"), dict) else {}
        _set_phase(task, f"第 {step} 步：调用 {tool}", step=step)
        # 向设备推送这一步进度
        step_progress = f"第 {step} 步：正在{tool}"
        await _push_progress(tool_manager, task.agent_name, step_progress)
        try:
            logger.info(f"[AgentTask] 任务 {task.task_id} 第 {step} 步调用 {tool} "
                        f"args={str(call_args)[:160]}")
            result = await asyncio.wait_for(
                tool_manager.call_tool(
                    tool, _filter_tool_args(tool, dict(call_args or {})),
                    use_cache=False, timeout=60,
                ),
                timeout=90,
            )
            result_text = str(result)
            # 工具调用成功：对关键步骤推送完成进度
            if result_text and not any(mark in result_text.lower() for mark in _FAIL_MARKS):
                done_progress = f"第 {step} 步完成"
                await _push_progress(tool_manager, task.agent_name, done_progress)
        except Exception as e:
            result_text = f"工具调用出错: {e}"
        logger.info(f"[AgentTask] 任务 {task.task_id} 第 {step} 步工具返回: {result_text[:120]}")
        messages.append({"role": "assistant", "content": reply})
        # 判断工具结果是否失败，失败时给 LLM 结构化降级指引
        is_fail = any(mark in result_text.lower() for mark in _FAIL_MARKS) or result_text.startswith("工具调用出错")
        if is_fail:
            messages.append({"role": "user", "content":
                f"工具 {tool} 调用失败，返回：\n{result_text[:3000]}\n\n"
                "请尝试以下降级策略之一后重新回复 JSON：\n"
                "1. 换一个工具完成同样的目标\n"
                "2. 调整参数后重试同一工具\n"
                "3. 如果确实无法完成，回复 {\"fail\": \"简短原因\"}\n"
                "不要直接放弃，先尝试换工具或换参数。"})
        else:
            messages.append({"role": "user", "content":
                f"工具 {tool} 返回结果：\n{result_text[:3000]}\n\n"
                "请继续：调下一个工具，或给出 done/fail。"})
    raise RuntimeError(f"Agent 执行超过 {MAX_AGENT_STEPS} 步仍未完成任务，已中止")


async def _run_long_task(tool_manager, task: AgentTask) -> None:
    try:
        _t0 = time.time()
        args = dict(task.arguments)
        real_tool = task.real_tool or task.tool_name
        if task.engine == "general":
            # 通用 Agent：LLM 工具循环，done 文本直接作为完成总结
            _set_phase(task, "正在理解任务")
            task.finished_at = time.time()
            task.status = "done"
            task.summary = _summarize(await _run_general_agent(tool_manager, task))
            logger.info(f"[AgentTask] 任务 {task.task_id} 通用循环结束 "
                        f"({time.time() - _t0:.1f}s, summary={task.summary[:60]})")
        elif task.engine == "picture_book":
            # 绘本引擎：独立管线，不经过应用安装，直接逐页画插画+TTS播放
            _set_phase(task, "正在编绘本故事")
            _push_progress(tool_manager, task.agent_name, "正在编绘本故事")
            result = await tool_manager.call_tool(
                real_tool or "make_picture_book",
                _filter_tool_args(real_tool or "make_picture_book", args),
                use_cache=False,
                timeout=LONG_TASK_TIMEOUT,
            )
            task.finished_at = time.time()
            text = _summarize(result)
            if any(mark in text.lower() for mark in _FAIL_MARKS):
                task.status = "failed"
            else:
                task.status = "done"
                # 绘本成功后设备自己逐页念故事，服务端不补播报
                task.quiet = True
            task.summary = text
            logger.info(f"[AgentTask] 任务 {task.task_id} 绘本管线结束 "
                        f"({time.time() - _t0:.1f}s, status={task.status})")
        else:
            # make_app 引擎：固定管线（生成 Lua → 校验修复 → 安装）
            # 轻量派发的 make_app 没有 code：后台 Agent 自己生成 Lua 源码
            if real_tool == "make_app" and not args.get("code"):
                args["code"] = await _generate_lua_code(
                    tool_manager, args, persona=task.agent_prompt, task=task)
                _set_phase(task, "代码写好了，正在装到设备")
                logger.info(f"[AgentTask] 任务 {task.task_id} 后台代码生成完成 "
                            f"({len(args['code'])} 字符, {time.time() - _t0:.1f}s)")
            else:
                _set_phase(task, f"正在执行 {real_tool}")
            result = await tool_manager.call_tool(
                real_tool,
                _filter_tool_args(real_tool, args),
                use_cache=False,
                timeout=LONG_TASK_TIMEOUT,
            )
            task.finished_at = time.time()
            text = _summarize(result)
            if any(mark in text.lower() for mark in _FAIL_MARKS):
                task.status = "failed"
                # 面向用户的播报语：别把给 LLM 看的内部指令（"改完再调用一次 make_app"）念给用户听
                if "没过校验" in text or "语法错误" in text:
                    text = "生成的代码没通过语法校验，这次没装上。可以换一个简单的应用再试一次。"
            else:
                task.status = "done"
                if real_tool in QUIET_ON_SUCCESS:
                    task.quiet = True
            task.summary = text
    except Exception as e:
        task.finished_at = time.time()
        task.status = "failed"
        task.summary = str(e)[:150]
    logger.info(f"[AgentTask] 任务 {task.task_id} 结束: status={task.status}, "
                f"summary={task.summary[:80]}")
    # 阶段已由 status/summary 表达，清空避免前端把完成态也当成"进行中"显示
    task.phase = ""
    await _notify_done(task)


async def _wait_device_idle(fsm, max_wait: float, poll: float = 0.25) -> bool:
    """等设备回到空闲态（等它把当前这轮话说完），返回是否等到了。

    设备在麦克风录音/播放音频时会直接丢弃 play_audio，所以必须等 IDLE 才播。
    fsm 为 None（老设备/测试桩）时视为空闲，保持旧行为。
    """
    if fsm is None:
        return True

    t0 = time.monotonic()
    while True:
        try:
            if fsm.get() == SessionState.IDLE:
                return True
        except Exception:
            return True
        if time.monotonic() - t0 >= max_wait:
            return False
        await asyncio.sleep(poll)


def _speech_text(text: str, limit: int = SPEECH_TEXT_LIMIT) -> str:
    """压一下念出来的长度：超长就截断，避免把应用 id 列表一念一大串。"""
    t = (text or "").strip()
    if len(t) <= limit:
        return t
    return t[:limit].rstrip("、，,;； ") + "……细节在图上看吧。"


async def _notify_wechat_done(task: "AgentTask", text: str) -> None:
    """微信派发的任务完成后，把结果回执到对应微信会话（与设备是否在线无关）。"""
    if not task.wechat_chat_id:
        return
    try:
        from src.infrastructure.web import get_app
        app = get_app()
        bot = getattr(app.state, "wechat_bot", None) if app else None
        if bot:
            await bot.send_text(task.wechat_chat_id, text)
            logger.info(f"[AgentTask] 微信回执已发送: {text[:50]}")
    except Exception as e:
        logger.warning(f"[AgentTask] 微信回执发送失败: {e}")


async def _notify_done(task: AgentTask) -> None:
    """任务完成通知：等设备空闲 → TTS 播报；等不到（或连不上）→ 降级屏显。

    直接走 app.state.speaker + device_registry（框架内部调用，
    不经 SDK 权限检查，避免后台协程里插件上下文残留导致误拒）。
    """
    try:
        from src.infrastructure.web import get_app, get_device_registry

        app = get_app()
        registry = get_device_registry()
        if not app or not registry:
            logger.warning(f"[AgentTask] 任务 {task.task_id} 完成但无法通知（app/registry 不可用）")
            return

        # 微信回执：先发（设备离线也能收到结果）
        if task.status == "done":
            _wx_text = (f"{task.agent_name}的任务完成了。{task.summary}".strip()
                        if task.summary else f"{task.agent_name}的任务完成了。")
        else:
            _wx_text = f"{task.agent_name}的任务没能完成：{task.summary}"
        await _notify_wechat_done(task, _wx_text)

        device = registry.resolve(task.device_id) if task.device_id else None
        if not device:
            logger.warning(f"[AgentTask] 任务 {task.task_id} 完成，但设备 {task.device_id} 不在线，"
                           f"结果已留存（list_tasks 可查）")
            return

        channel = device.get("channel")
        fsm = device.get("fsm")
        if channel is None or not getattr(channel, "connected", True):
            logger.warning(f"[AgentTask] 任务 {task.task_id} 完成，设备通道已断开，结果留存")
            return

        # 先清掉派发时的"执行中…"屏显（网关对派发任务跳过了清除指令，
        # 状态的生命周期由这里收尾）
        try:
            await channel.send_json({"type": "instruct", "command_id": "on_tool_status", "data": ""})
        except Exception as e:
            logger.debug(f"[AgentTask] 清除屏显状态失败: {e}")

        # 成功但不该出声的任务：绘本已经自己在设备上念起来了。屏显已经清掉，
        # 这里直接收尾，不 TTS、也不留"任务完成"的屏显（那会盖在插画上）。
        if task.status == "done" and task.quiet:
            logger.info(f"[AgentTask] 任务 {task.task_id} 完成，按约定不播报"
                        f"（{task.real_tool} 自己已在设备上发声）")
            return

        if task.status == "done":
            text = f"你交给{task.agent_name}的任务完成了。{task.summary}" if task.summary \
                else f"你交给{task.agent_name}的任务完成了。"
        else:
            text = f"你交给{task.agent_name}的任务没能完成：{task.summary}"
        text = _speech_text(text)

        # 晨先等设备把 session_end 的拆解动作做完（关麦/停喇叭/重启唤醒检测），
        # 否则音频只会播出前几个字就断
        session = device.get("session")
        _ended_at = getattr(session, "_last_session_end_at", 0.0)
        # 兼容 MagicMock/缺字段：只用真实的时间戳（bool 也是 int，排掉）
        _ended_at = float(_ended_at) if isinstance(_ended_at, (int, float)) \
            and not isinstance(_ended_at, bool) else 0.0
        if _ended_at:
            _settle = _ended_at + NOTIFY_SETTLE_AFTER_SESSION_END - time.time()
            if _settle > 0:
                logger.info(f"[AgentTask] 任务 {task.task_id} 距会话结束 "
                            f"{NOTIFY_SETTLE_AFTER_SESSION_END - _settle:.1f}s，"
                            f"先等 {_settle:.1f}s 再播报")
                await asyncio.sleep(_settle)

        # 忙就等它说完，别一次判定就放弃播报（详见 NOTIFY_IDLE_WAIT 的说明）
        if not await _wait_device_idle(fsm, NOTIFY_IDLE_WAIT):
            await channel.send_json({
                "type": "instruct",
                "command_id": "on_tool_status",
                "data": f"{task.agent_name} 任务完成",
            })
            logger.info(f"[AgentTask] 设备忙 {NOTIFY_IDLE_WAIT:.0f}s 仍未空闲，"
                        f"任务 {task.task_id} 结果降级为屏显")
            return

        speaker = getattr(app.state, "speaker", None)
        if not speaker:
            await channel.send_json({
                "type": "instruct",
                "command_id": "on_tool_status",
                "data": f"{task.agent_name} 任务完成",
            })
            return

        # 播报要确认真的送到耳朵里：设备确认不到播放完成（client_out_audio_over）
        # 就说明音频被丢了（刚拆完会话/被打断），隔一会儿重试一次。
        ok = await speaker.speak_direct(
            channel, session, fsm, text,
            user_config=device.get("user_config"),
            confirm_playback=True,
        )
        if not ok and not task._retried_notify:
            task._retried_notify = True
            # 重试前先看一眼：用户可能已经开口了，这时再抢音频会打断人家的话
            _cur_state = fsm.get() if fsm else None
            if _cur_state is not None and _cur_state not in (SessionState.IDLE, SessionState.TTS):
                logger.info(f"[AgentTask] 任务 {task.task_id} 播报未确认，"
                            f"但设备正在 {_cur_state.value}，不再重试")
            else:
                logger.info(f"[AgentTask] 任务 {task.task_id} 播报未确认，1.5s 后重试一次")
                await asyncio.sleep(1.5)
                ok = await speaker.speak_direct(
                    channel, session, fsm, text,
                    user_config=device.get("user_config"),
                    confirm_playback=True,
                )

        # 播报完成后直接让设备进入聆听（iat_start），用户不用再叫唤醒词：
        # 后台播报不走正常会话流程，播完后若只发 session_end，固件会完整收尾
        # （关麦、wakeup_resume、显示「等待唤醒...」），用户必须重新叫唤醒词
        # 才能继续提问。改用 iat_start：固件会停喇叭、开麦采集、显示「聆听中」
        # 并暂停 WakeNet，用户直接说话即可接上后续提问。
        # 仅当设备当前确实是空闲态时补发，避免打断用户刚发起的新对话。
        try:
            _st = fsm.get() if fsm else None
            if getattr(channel, "connected", False) and _st in (None, SessionState.IDLE, SessionState.TTS):
                await channel.send_json({"type": "session_status", "status": "iat_start"})
        except Exception as e:
            logger.debug(f"[AgentTask] 补发 iat_start 失败: {e}")

        if ok:
            logger.info(f"[AgentTask] 任务 {task.task_id} 完成播报成功: {text[:40]}")
        else:
            # 两次都没播出去，至少留屏显，别让结果石沉大海
            logger.warning(f"[AgentTask] 任务 {task.task_id} 播报两次均未确认，降级为屏显")
            try:
                await channel.send_json({
                    "type": "instruct",
                    "command_id": "on_tool_status",
                    "data": f"{task.agent_name} 任务完成",
                })
            except Exception as e:
                logger.debug(f"[AgentTask] 降级屏显失败: {e}")
    except Exception as e:
        logger.error(f"[AgentTask] 任务 {task.task_id} 完成通知异常: {e}", exc_info=True)
