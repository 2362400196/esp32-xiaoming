"""Agent 注册表：管理后台可增删改查的派发 Agent 定义

替代 agent_tasks.py 里硬编码的 LONG_TASK_AGENTS。数据在 agents 表，
进程内缓存供同步访问（工具 schema 重写、派发路由都在热路径上）：

- ``load_agent_registry()``  异步加载：全量读 agents 表进缓存；表为空时
  自动播种内置 Agent（Lua 应用/游戏/绘本/通用）。任何失败都保留旧缓存，
  缓存为空时回退内置默认——绝不因 DB 问题把现有派发链路打断。
- ``get_agent(key)``         同步取单个（dispatch_key → 定义）
- ``is_agent_dispatch_key()`` 同步判断某工具名是否是 Agent 派发入口
- ``rewrite_tool_schemas_for_agent`` 移到本模块（agent_tasks 转发兼容），
  按缓存动态生成轻量派发 schema：
    * 内置 make_app 型：替换原 make_app schema（历史行为不变）
    * 内置 picture_book 型：替换原 make_picture_book schema
    * 自定义 Agent（dispatch_key=agent_<id>）：追加独立派发工具，
      LLM 可按能力描述自主选择派给哪个 Agent
- admin 路由增删改后调用 ``load_agent_registry()`` 立即生效，无需重启。

执行引擎与配置分离：
- ``engine`` 决定"怎么做"（代码层，由官方维护的执行引擎实现）
- 其余字段决定"叫什么/干什么/用哪些工具"（数据层，用户可编辑）
"""
from __future__ import annotations

import json
import uuid

from src.infrastructure.logging import get_logger

logger = get_logger(__name__)

# 内置种子 Agent（表为空时自动播种；dispatch_key 用工具名本身，保持既有交互）
DEFAULT_AGENTS = [
    {
        "id": "builtin_lua",
        "name": "Lua 应用 Agent",
        "description": (
            "用户想要一个现在还没有的桌面小应用/工具时（写个游戏/做个记账本/加个计时器/"
            "想要个计算器等），派发给 Lua 应用 Agent 后台制作并装到桌面，装好后会主动通知用户。"
            "你只需要描述清楚需求，不需要写代码。改已有应用时先调 list_my_apps "
            "拿 id 再传 app_id，新应用不要传。"
            "注意：用户说「做绘本/绘本故事/故事书/图画书/讲个故事」时不要用本 Agent"
            "（哪怕他说的是「做一个绘本」）——绘本不是装到桌面的应用图标，"
            "那是绘本 Agent 的活，会在屏幕上逐页画插画并朗读。"
        ),
        "engine": "make_app",
        "tool_name": "make_app",
        "tools": "[]",
        "prompt": "",
        "icon_char": "",
        "enabled": True,
        "builtin": True,
        "sort": 10,
    },
    {
        "id": "builtin_game",
        "name": "游戏 Agent",
        "description": "用户想装游戏时派发给游戏 Agent，从游戏库挑选并安装到桌面。",
        "engine": "make_app",
        "tool_name": "install_games",
        "tools": "[]",
        "prompt": "",
        "icon_char": "",
        "enabled": True,
        "builtin": True,
        "sort": 20,
    },
    {
        "id": "builtin_picture_book",
        "name": "绘本 Agent",
        # 绘本是"现场新编一个故事并逐页画插画"，边显示边用 TTS 念出来，
        # 不是从书库下载现成书、也不是装到桌面的应用图标。
        "description": (
            "用户想听**新编的**绘本故事、或让做一个绘本/故事书时派发给绘本 Agent"
            "（哪怕用户说「做一个绘本」「做一本绘本」「做个故事书」也是它，不是 Lua 应用 Agent）："
            "会现场编故事、逐页画插画、配朗读，边显示画面边用 TTS 念出来，"
            "做成一本书在设备屏幕上一页页播放（不是安装桌面应用图标）。"
            "适合「讲个故事」「给孩子讲绘本」「做一个…绘本」「绘本故事」「识字绘本」"
            "「图画书」「想听小熊的故事」「睡前故事」「随便编一个」这类要求新内容的话。"
            "用户点名要听某本已知的书（如某个名著、某本现成读物）时，交给通用 Agent 处理。"
        ),
        "engine": "picture_book",
        "tool_name": "make_picture_book",
        "tools": "[]",
        "prompt": "",
        "icon_char": "",
        "enabled": True,
        "builtin": True,
        "sort": 35,
    },
    {
        "id": "builtin_general",
        "name": "通用 Agent",
        # 处理需要多步组合的复杂任务：自主规划步骤、运行时动态获取设备
        # 全部可用工具、逐步串联执行并汇报进度。tools=[] 表示不预设工具
        # 白名单，每次执行从当前设备实际可用工具里取，插件没装的工具不
        # 出现，装完后自动可用。与专用 Agent（固定优化管线）互补：
        # 专用 Agent 处理高频固定任务，通用 Agent 处理需要灵活编排的任务。
        "description": (
            "处理需要多步组合的复杂任务。收到需要调用多个工具、按步骤串联完成的任务时派发给本 Agent，"
            "它会自主规划步骤、选择合适工具、逐步执行并汇报进度。"
            "适合查天气后发消息、设闹钟并读日记、组合多个操作等需要灵活编排的场景。"
            "简单的单步查询（查时间/查音量）不需要派发，直接回答即可。"
        ),
        "engine": "general",
        "tool_name": "",
        "tools": "[]",
        "prompt": "",
        "icon_char": "",
        "enabled": True,
        "builtin": True,
        "sort": 40,
    },
]

# ===== 通用 Agent 工具箱目录（精选白名单） =====
# 只开放无危险、无音频流冲突、不依赖会话上下文的工具；供应商管线
# （asr_*/tts_*/llm_openai_*）与派发绑定工具（make_app/install_*）不对外。
AGENT_TOOL_CATALOG = {
    # 设备控制
    "get_current_time": {"group": "设备控制", "desc": "查当前时间"},
    "get_current_date": {"group": "设备控制", "desc": "查当前日期"},
    "get_battery": {"group": "设备控制", "desc": "查设备电量"},
    "get_ip": {"group": "设备控制", "desc": "查设备 IP 地址"},
    "get_volume": {"group": "设备控制", "desc": "查当前音量"},
    "set_volume": {"group": "设备控制", "desc": "设置音量（0~100）"},
    "volume_up": {"group": "设备控制", "desc": "音量调大一格"},
    "volume_down": {"group": "设备控制", "desc": "音量调小一格"},
    "get_brightness": {"group": "设备控制", "desc": "查当前屏幕亮度"},
    "set_brightness": {"group": "设备控制", "desc": "设置屏幕亮度（0~100）"},
    "screen_on": {"group": "设备控制", "desc": "点亮屏幕"},
    "screen_off": {"group": "设备控制", "desc": "熄灭屏幕"},
    "clear_screen": {"group": "设备控制", "desc": "清空设备屏幕内容"},
    "standby": {"group": "设备控制", "desc": "让设备进入待机"},
    "set_screen_rotation": {"group": "设备控制", "desc": "设置屏幕旋转方向"},
    "set_emotion": {"group": "设备控制", "desc": "切换设备表情（快乐/伤心/愤怒…）"},
    "show_card": {"group": "设备控制", "desc": "在屏幕显示卡片（标题/副文/大号数字）"},
    "refresh_launcher": {"group": "设备控制", "desc": "刷新设备桌面图标"},
    "status_led_on": {"group": "设备控制", "desc": "打开状态指示灯"},
    "status_led_off": {"group": "设备控制", "desc": "关闭状态指示灯"},
    "device_command": {"group": "设备控制", "desc": "通用指令桥：调用任意安全的设备指令"},
    "list_device_commands": {"group": "设备控制", "desc": "列出可调用的设备指令清单"},
    "read_device_config": {"group": "设备控制", "desc": "读取设备配置项"},
    "write_device_config": {"group": "设备控制", "desc": "写入设备配置项"},
    # 记忆与日记
    "memory_store": {"group": "记忆与日记", "desc": "把一条信息存入长期记忆"},
    "memory_recall": {"group": "记忆与日记", "desc": "按关键词回忆相关记忆"},
    "memory_list": {"group": "记忆与日记", "desc": "列出已存的记忆"},
    "memory_update": {"group": "记忆与日记", "desc": "更新某条记忆内容"},
    "memory_forget": {"group": "记忆与日记", "desc": "删除某条记忆"},
    "write_diary": {"group": "记忆与日记", "desc": "写一篇日记"},
    "read_diary": {"group": "记忆与日记", "desc": "读日记（按日期）"},
    "search_diary": {"group": "记忆与日记", "desc": "全文搜索日记"},
    # 闹钟提醒
    "set_alarm": {"group": "闹钟提醒", "desc": "设置闹钟"},
    "set_reminder": {"group": "闹钟提醒", "desc": "设置一次性提醒"},
    "list_alarms": {"group": "闹钟提醒", "desc": "列出所有闹钟/提醒"},
    "cancel_alarm": {"group": "闹钟提醒", "desc": "取消某个闹钟/提醒"},
    "set_sleep_timer": {"group": "闹钟提醒", "desc": "设置睡眠定时器"},
    # 音乐媒体
    "play_music": {"group": "音乐媒体", "desc": "播放音乐/歌单"},
    "media_search_music": {"group": "音乐媒体", "desc": "搜索音乐资源"},
    "media_play_url": {"group": "音乐媒体", "desc": "按 URL 播放音频"},
    "media_get_now_playing": {"group": "音乐媒体", "desc": "查当前播放内容"},
    # 信息查询
    "get_weather": {"group": "信息查询", "desc": "查天气"},
    "get_quote": {"group": "信息查询", "desc": "获取 B 站热榜金句/热榜"},
    # 数据与文件
    "http_request": {"group": "数据与文件", "desc": "发 HTTP 请求抓取外部数据"},
    "execute_lua": {"group": "数据与文件", "desc": "在设备上执行一段 Lua 脚本（即时返回结果）"},
    "stop_lua": {"group": "数据与文件", "desc": "停止正在运行的 Lua 脚本"},
    "list_sd_files": {"group": "数据与文件", "desc": "列出 SD 卡文件"},
    "read_sd_file": {"group": "数据与文件", "desc": "读取 SD 卡文件内容"},
    "write_sd_file": {"group": "数据与文件", "desc": "写入 SD 卡文件"},
    # 应用与技能
    "list_my_apps": {"group": "应用与技能", "desc": "列出设备桌面上已装的应用"},
    "list_available_skills": {"group": "应用与技能", "desc": "列出设备已学习的技能"},
    "get_skill_detail": {"group": "应用与技能", "desc": "查看某个技能的详情"},
    "list_skills": {"group": "应用与技能", "desc": "列出内置技能目录"},
    "read_skill_document": {"group": "应用与技能", "desc": "读取技能文档"},
    # 绘本（现场生成，不是下载现成的书）
    "make_picture_book": {"group": "应用与技能",
                          "desc": "现场编一个绘本故事、逐页画插画并在设备上播放"},
    "stop_picture_book": {"group": "设备控制", "desc": "停止正在播放的绘本"},
    # 家庭留言板
    "family_board_list_devices": {"group": "家庭留言板", "desc": "列出留言板可用设备"},
    "family_board_send": {"group": "家庭留言板", "desc": "给家人设备发留言"},
    "family_board_read": {"group": "家庭留言板", "desc": "读取收到的留言"},
}


def get_tool_catalog() -> list[dict]:
    """给前端工具箱选择器用的目录列表（consolidated=收编工具标记）。

    除静态白名单外，还合并「开发者写的 Lua 脚本」：每个脚本注册成
    ``lua_script_<id>`` 工具，归到「我的脚本」分组；勾选后 Agent 就能
    直接调用它。脚本增删改后会由 lua_dev 路由触发重建，这里每次重新扫描。
    """
    entries = [
        {"name": name, "group": meta["group"], "desc": meta["desc"],
         "consolidated": name in CONSOLIDATED_TOOLS}
        for name, meta in AGENT_TOOL_CATALOG.items()
    ]
    try:
        from src.use_cases.lua_scripts import catalog_entries

        entries.extend(catalog_entries())
    except Exception as e:  # 脚本目录读不到不该把整张目录打挂
        logger.warning(f"[AgentRegistry] 合并 Lua 脚本工具失败: {e}")
    return entries


def catalog_tool_names() -> set[str]:
    """当前所有可被 Agent 勾选的工具名（静态白名单 + 动态脚本工具）。"""
    names = set(AGENT_TOOL_CATALOG)
    try:
        from src.use_cases.lua_scripts import catalog_tool_names as _script_names

        names |= _script_names()
    except Exception as e:  # pragma: no cover
        logger.warning(f"[AgentRegistry] 取 Lua 脚本工具名失败: {e}")
    return names


def catalog_desc_of(name: str) -> str:
    """工具的一句话说明（脚本工具从 app 目录动态取）。"""
    meta = AGENT_TOOL_CATALOG.get(name)
    if meta:
        return str(meta.get("desc") or name)
    try:
        from src.use_cases.lua_scripts import catalog_desc

        return catalog_desc(name)
    except Exception:  # pragma: no cover
        return name


# ===== 收编名单：这些工具从一线 LLM 菜单撤下，改由通用 Agent 后台调用 =====
# 判据：低频、多步、参数复杂、易与快路径混淆。高频一句话工具（天气/闹钟/
# 音乐/音量/时间/记忆日记）一律保留直调快路径，不收编。
# 注意 list_my_apps 故意不收编：make_app 轻量派发参数里提示 LLM"改已有应用
# 先调 list_my_apps 拿 id"，它是修改应用的快路径依赖。
# 收编是"活的"：仅当有启用的通用 Agent 勾选了该工具才实际撤下（见
# _consolidated_tools()），Agent 全部停用后工具自动回到一线菜单保底。
CONSOLIDATED_TOOLS = {
    # 数据与文件（http/Lua 执行/SD 卡 = 多步、参数复杂、误用风险高）
    "http_request", "execute_lua", "stop_lua",
    "list_sd_files", "read_sd_file", "write_sd_file",
    # 设备通用指令桥（低频、参数复杂，且与语义化工具功能重叠，
    # 留在一线菜单会抢走 set_volume 这类快路径的选择）
    "device_command", "list_device_commands",
    # 桌面刷新只该在装/卸应用后发生，app_factory 自己会调，不需要 LLM 自己想起
    "refresh_launcher",
    # 应用与技能（低频查询类，技能问答交给 Agent 组合调用更准）
    "list_available_skills", "get_skill_detail",
    "list_skills", "read_skill_document",
    # 家庭留言板（需要先列设备再发送，天然多步）
    "family_board_list_devices", "family_board_send", "family_board_read",
}


def _consolidated_tools() -> set[str]:
    """当前实际收编的工具 = 收编名单 ∩ 启用的通用 Agent 工具箱并集。

    一线菜单撤下某工具的前提是"有 Agent 能接活"——否则宁可留在一线
    保底，能力不悬空。
    """
    covered: set[str] = set()
    for agent in _agent_cache.values():
        if (agent.get("engine") or "make_app") != "general":
            continue
        try:
            tools = json.loads(agent.get("tools") or "[]")
        except Exception:
            continue
        covered.update(t for t in tools if isinstance(t, str))
    return covered & CONSOLIDATED_TOOLS

# 进程内缓存：dispatch_key → Agent 定义 dict（enabled=True 的才有）
_agent_cache: dict[str, dict] = {}
# 全量行（含停用的，管理端兜底展示用；一般走 API 查 DB，这里只做热路径兜底）
_agent_cache_all: dict[str, dict] = {}


def dispatch_key(row: dict) -> str:
    """派发入口名：内置 Agent 直接用工具名（兼容既有交互），自定义用 agent_<id>"""
    if row.get("builtin"):
        return row.get("tool_name") or f"agent_{row['id']}"
    return f"agent_{row['id']}"


# 兼容别名
_dispatch_key = dispatch_key


def new_agent_id() -> str:
    return uuid.uuid4().hex[:12]


async def load_agent_registry() -> None:
    """从 DB 全量加载 Agent 到进程缓存。任何异常都保留旧缓存。"""
    global _agent_cache, _agent_cache_all
    try:
        from sqlalchemy import select

        from src.infrastructure.db.models.agent import AgentModel
        from src.infrastructure.db.session import get_session_ctx

        async with get_session_ctx() as session:
            rows = (await session.execute(select(AgentModel))).scalars().all()

        if not rows:
            # 首次启动播种内置 Agent（get_session_ctx 退出时自动 commit）
            for d in DEFAULT_AGENTS:
                async with get_session_ctx() as session:
                    session.add(AgentModel(**d))
            # 重新读一次
            async with get_session_ctx() as session:
                rows = (await session.execute(select(AgentModel))).scalars().all()
        else:
            # 升级路径：老库已经有 Agent 了，上面那条播种分支不会再走，
            # 于是**新版本加的内置 Agent 永远不会出现**（第二次踩这个坑了：
            # 绘本 Agent 写进 DEFAULT_AGENTS 后在现有部署里查不到）。
            # 按 id 只补"库里完全没有"的，不碰用户改过的行 —— 用户把内置
            # Agent 停用（enabled=False）时那行还在库里，不会被复活。
            have = {r.id for r in rows}
            missing = [d for d in DEFAULT_AGENTS if d["id"] not in have]
            if missing:
                for d in missing:
                    async with get_session_ctx() as session:
                        session.add(AgentModel(**d))
                async with get_session_ctx() as session:
                    rows = (await session.execute(select(AgentModel))).scalars().all()
                logger.info(f"[AgentRegistry] 补装新内置 Agent: "
                            f"{[d['id'] for d in missing]}")

        all_map = {r.id: r.to_dict() for r in rows}
        enabled_map = {_dispatch_key(d): d for d in all_map.values() if d.get("enabled")}
        _agent_cache_all = all_map
        _agent_cache = enabled_map
        logger.info(f"[AgentRegistry] 已加载 {len(enabled_map)} 个启用 Agent "
                    f"({len(all_map)} 个定义): {list(enabled_map.keys())}")
        if enabled_map:
            cons = _consolidated_tools()
            if cons:
                logger.info(f"[AgentRegistry] 已收编 {len(cons)} 个工具到通用 Agent "
                            f"（一线菜单撤下，Agent 全停用自动回退）: {sorted(cons)}")
    except Exception as e:
        # DB 异常：缓存为空时回退内置默认，否则保留旧缓存
        if not _agent_cache:
            _agent_cache = {d["tool_name"]: dict(d) for d in DEFAULT_AGENTS if d["enabled"]}
            logger.warning(f"[AgentRegistry] 加载失败，回退内置默认 Agent: {e}")
        else:
            logger.warning(f"[AgentRegistry] 加载失败，保留旧缓存: {e}")


def get_agent(key: str) -> dict | None:
    """按 dispatch_key 取启用中的 Agent 定义"""
    return _agent_cache.get(key or "")


def list_cached_agents() -> dict[str, dict]:
    return dict(_agent_cache)


def is_agent_dispatch_key(name: str) -> bool:
    """是否为 Agent 派发入口（缓存未就绪时用内置默认兜底）。

    缓存靠启动时 ``load_agent_registry()`` 从 DB 填充，启动早期/DB 异常时
    可能是空的。此时若直接返回 False，派发会静默退化成同步直调——make_app
    这种 20s+ 的操作重新塞进 15s 的工具通道，pipeline 直接把整轮砍掉。
    内置 Agent 的 dispatch_key 是静态已知的（= 工具名），可以用默认定义兜底；
    缓存非空时仍以 DB 里的启停状态为准（用户显式停用就不派发）。
    """
    key = name or ""
    if key in _agent_cache:
        return True
    if _agent_cache:
        return False
    return any(d["tool_name"] == key and d.get("enabled") for d in DEFAULT_AGENTS)


def build_light_schema(agent: dict) -> dict:
    """为一个 Agent 生成轻量派发工具 schema（LLM 只报需求，重活后台做）"""
    key = _dispatch_key(agent)
    engine = agent.get("engine") or "make_app"
    desc = (agent.get("description") or "").strip() or f"派发给{agent.get('name') or 'Agent'}后台执行。"
    props = {}
    if engine == "make_app" and agent.get("tool_name") == "make_app":
        props = {
            "name": {"type": "string", "description": "桌面显示名，2~4 个汉字"},
            "description": {
                "type": "string",
                "description": "详细需求：做什么、怎么玩/怎么用、有哪些功能点",
            },
            "icon_char": {"type": "string", "description": "图标上的那一个字，留空取 name 首字"},
            "app_id": {"type": "string", "description": "改已有应用时传其 id，新应用不要传"},
        }
        required = ["name", "description"]
    elif engine == "picture_book":
        # 绘本引擎的真实工具参数是 topic/pages/age，不能用通用的「description」
        # 字段——否则 _filter_tool_args 会把 description 丢掉，绘本只能按默认
        # 主题"一个温暖的小故事"生成，用户的指定主题/页数/年龄全丢。
        props = {
            "topic": {
                "type": "string",
                "description": "故事主题或主角（如「小熊」「十字」「学认字」）；用户没明确说可留空",
            },
            "pages": {"type": "integer", "description": "页数，默认 6，范围 3~10"},
            "age": {"type": "integer", "description": "目标年龄，默认 4（用户说三岁就传 3）"},
        }
        required = []
    elif engine == "make_app":
        # 非生成型 make_app 工具（install_games/install_ebooks）：参数就是用户点名的名字。
        # 必须写清楚是"点名的名字"而不是"一整段需求"——后台现在按它精确
        # 匹配商店条目，传一大段描述虽然也能命中，但极易多装或装错。
        if agent.get("tool_name") == "install_ebooks":
            param_desc = (
                "用户点名的书名，如\"三体\"。只说\"装电子书\"时留空表示全部。"
                "商店里没有的书不要传（会直接报装不了）。"
            )
        else:
            param_desc = (
                "用户点名的应用或游戏名，如\"五子棋\"、\"snake\"。"
                "只说\"装游戏\"时留空表示全部安装。"
                "用户要的东西商店里没有时不要传名字（会直接报装不了）。"
            )
        props = {
            "description": {"type": "string", "description": param_desc},
        }
        required = []
    else:
        # general 型：不预设参数，LLM 只报需求，Agent 后台自主规划执行
        props = {
            "task": {
                "type": "string",
                "description": "用户的完整需求描述，越具体越好，不需要写代码或指定工具",
            },
        }
        required = ["task"]
    return {
        "type": "function",
        "function": {
            "name": key,
            "description": desc,
            "parameters": {
                "type": "object",
                "properties": props,
                "required": required,
            },
        },
    }


def rewrite_tool_schemas_for_agent(schemas):
    """Agent 模式下重写一线工具菜单：收编 + 轻量化 + 注入派发工具。

    - 收编工具（有启用的通用 Agent 接活）→ 直接撤下一线菜单，
      LLM 按各 Agent 的能力描述把需求派出去，Agent 后台自己调
    - 注册表里有对应内置 Agent 的工具（make_app/make_picture_book）→ 替换为轻量 schema
    - 自定义 Agent → 追加独立派发工具（agent_<id>），LLM 按能力描述自主路由
    - 注册表为空（DB 异常/启动早期）→ 用内置默认 Agent 重建，至少保证
      make_app 仍是轻量派发 schema，不退回"让 LLM 现写代码"的重型菜单
    """
    if not schemas:
        return schemas
    registry = list_cached_agents()
    # 兜底模式：DB 里的启停/自定义 Agent 此刻未知，只能用内置默认做"替换"。
    # 这种模式下不追加（瞎追加会给出设备上根本不存在的派发工具）。
    fallback = not registry
    if fallback:
        registry = {d["tool_name"]: dict(d) for d in DEFAULT_AGENTS if d.get("enabled")}
    consolidated = _consolidated_tools()
    out = []
    for s in schemas:
        try:
            name = (s or {}).get("function", {}).get("name") if isinstance(s, dict) else None
        except Exception:
            name = None
        # 收编工具：一线撤下（Agent 全停用时集合为空，自动回退直调）
        if name in consolidated:
            continue
        # 内置 Agent 的派发入口直接替换原工具 schema
        agent = registry.get(name or "")
        if agent and agent.get("builtin"):
            out.append(build_light_schema(agent))
        else:
            out.append(s)
    # 追加自定义 Agent 的独立派发工具（去重：dispatch_key 不与现有工具重名）
    existing = set()
    for s in out:
        try:
            existing.add((s or {}).get("function", {}).get("name") or "")
        except Exception:
            pass
    for key, agent in registry.items():
        if fallback or key in existing:
            continue
        out.append(build_light_schema(agent))
    return out


__all__ = [
    "DEFAULT_AGENTS",
    "AGENT_TOOL_CATALOG",
    "CONSOLIDATED_TOOLS",
    "get_tool_catalog",
    "catalog_tool_names",
    "catalog_desc_of",
    "dispatch_key",
    "new_agent_id",
    "load_agent_registry",
    "get_agent",
    "list_cached_agents",
    "is_agent_dispatch_key",
    "build_light_schema",
    "rewrite_tool_schemas_for_agent",
]
