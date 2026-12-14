"""把「开发者写的 Lua 脚本」暴露成 Agent 可挂载的工具。

背景
----
开发者中心写出来的脚本有两种形态（manifest.kind）：

  app    带界面的应用：桌面上点开进入，有 lvgl 绘制/按键交互
  script 无界面的能力脚本：只执行动作（设音量、读 IP、组合指令），
         没有可看可点的东西

但这两者在「Agent 的工具箱」里是同一种价值：一段可被 AI 自主调用的行为。
所以这里把**所有**开发者脚本都注册成工具（``lua_script_<app_id>``），
Agent 编辑时勾选哪个，就只给那个 Agent 用；应用类脚本会在描述里标注
「会占用屏幕」，避免 AI 突然把用户正在玩的游戏踢掉。

执行方式
--------
读脚本源码 → ``lua_execute`` 下发到**当前设备**跑 → 把 lua_result 文本交给
Agent 继续推理。不依赖设备事先装过这份脚本，改完脚本立刻生效。

工具是动态的
------------
脚本可以随时新建/改代码/删除，所以工具表也要跟着变：
``reload_script_tools()`` 全量重建（启动时调用一次，脚本变更后再调用）。
工具名带 ``lua_script_`` 前缀，与现有工具不会撞名。
"""
from __future__ import annotations

import json
from pathlib import Path

from src.infrastructure.logging import get_logger
from src.use_cases.tools_system import (
    ToolDefinition,
    get_all_tools,
    register_tool,
    unregister_tool,
)

logger = get_logger(__name__)

SCRIPT_TOOL_PREFIX = "lua_script_"

# 单次执行超时（秒）：脚本里可能有 device.wait / 网络请求，比工具默认宽裕
_EXEC_TIMEOUT = 15.0


def script_tool_name(app_id: str) -> str:
    """app_id → 工具名。"""
    return SCRIPT_TOOL_PREFIX + str(app_id or "").strip()


def is_script_tool(name: str) -> bool:
    return bool(name) and name.startswith(SCRIPT_TOOL_PREFIX)


def app_id_from_tool(name: str) -> str:
    return name[len(SCRIPT_TOOL_PREFIX):] if is_script_tool(name) else ""


# ══════════════════════════════════════════════════════════════
# 目录扫描
# ══════════════════════════════════════════════════════════════

def _scripts_dir() -> Path | None:
    """data/apps 目录（延迟 import，避免 use_cases → routes 的模块级依赖）。"""
    try:
        from src.infrastructure.routes.app_store import APP_STORE_DIR, ensure_apps_dir

        ensure_apps_dir()
        return APP_STORE_DIR
    except Exception as e:  # pragma: no cover
        logger.warning(f"[LuaScripts] 取应用目录失败: {e}")
        return None


def list_script_apps() -> list[dict]:
    """列出可挂给 Agent 的脚本（排除 featured 系统入口与 builtin 系统内置）。

    返回 [{id, name, desc, kind, entry_path, published}]，按名称排序。
    """
    root = _scripts_dir()
    if root is None:
        return []

    from src.infrastructure.routes.app_store import (
        _app_kind,
        _read_manifest,
        _read_meta,
    )

    items: list[dict] = []
    for app_dir in sorted(root.iterdir()):
        if not app_dir.is_dir() or app_dir.name.startswith("."):
            continue
        manifest = _read_manifest(app_dir)
        if manifest is None:
            continue
        meta = _read_meta(app_dir)
        # 系统入口/内置应用不是"开发者写的脚本"，不出现在选择器里
        if meta.get("featured") or meta.get("builtin"):
            continue
        entry = str(manifest.get("entry") or "").strip().replace("\\", "/")
        if not entry or entry.startswith("/"):
            continue
        entry_path = app_dir / entry
        if not entry_path.is_file():
            continue
        items.append({
            "id": app_dir.name,
            "name": str(manifest.get("title") or app_dir.name),
            "desc": str(manifest.get("desc") or ""),
            "kind": _app_kind(manifest),
            "entry_path": entry_path,
            "published": bool(meta.get("published", False)),
        })
    items.sort(key=lambda x: (x["kind"] != "app", x["name"]))
    return items


def get_script_meta(app_id: str) -> dict | None:
    """取单个脚本的元信息（用于工具注册与执行前校验）。"""
    app_id = str(app_id or "").strip()
    if not app_id or "/" in app_id or "\\" in app_id or app_id.startswith("."):
        return None
    root = _scripts_dir()
    if root is None:
        return None
    app_dir = root / app_id
    if not app_dir.is_dir():
        return None

    from src.infrastructure.routes.app_store import (
        _app_kind,
        _read_manifest,
        _read_meta,
    )

    manifest = _read_manifest(app_dir)
    if manifest is None:
        return None
    meta = _read_meta(app_dir)
    if meta.get("featured") or meta.get("builtin"):
        return None
    entry = str(manifest.get("entry") or "").strip().replace("\\", "/")
    if not entry or entry.startswith("/"):
        return None
    entry_path = app_dir / entry
    if not entry_path.is_file():
        return None
    return {
        "id": app_id,
        "name": str(manifest.get("title") or app_id),
        "desc": str(manifest.get("desc") or ""),
        "kind": _app_kind(manifest),
        "entry_path": entry_path,
        "published": bool(meta.get("published", False)),
    }


# ══════════════════════════════════════════════════════════════
# 工具定义
# ══════════════════════════════════════════════════════════════

def _tool_description(meta: dict) -> str:
    """给 LLM 看的工具描述。应用类要明确警告会抢屏。"""
    name = meta["name"]
    desc = meta["desc"] or name
    if meta["kind"] == "app":
        return (
            f"运行开发者脚本「{name}」：{desc}\n"
            "注意：这是一个带界面的应用，执行后会占用设备屏幕（用户正在用的界面会被打断）。"
            "只有在用户明确要求打开/运行它时才调用。"
        )
    return (
        f"运行开发者脚本「{name}」：{desc}\n"
        "这是一个无界面能力脚本，执行后立即返回结果文本；由脚本自己决定对设备做什么。"
    )


def _make_runner(app_id: str):
    """构造该脚本的执行函数（闭包捕获 app_id）。"""

    async def _run(tool_manager=None) -> str:
        from src.use_cases.sdk.device import lua_execute

        meta = get_script_meta(app_id)
        if meta is None:
            return f"脚本「{app_id}」不存在或已被删除（可让用户重新发布）"
        try:
            code = meta["entry_path"].read_text(encoding="utf-8")
        except Exception as e:
            return f"读取脚本源码失败：{e}"
        if not code.strip():
            return f"脚本「{meta['name']}」是空的，没有可执行内容"

        result, status, detail = await lua_execute(tool_manager, code, timeout=_EXEC_TIMEOUT)
        if status == "ok":
            text = str(result or "").strip()
            return text or f"脚本「{meta['name']}」已执行（没有输出）"
        if status == "offline":
            return "设备未连接，脚本没有执行"
        if status == "timeout":
            return f"脚本「{meta['name']}」已下发，但设备 {int(_EXEC_TIMEOUT)} 秒内没有返回结果"
        if status == "busy":
            return f"设备正忙（{detail}），脚本没有执行"
        return f"脚本执行失败：{detail}"

    return _run


def _register_one(meta: dict) -> None:
    tool_name = script_tool_name(meta["id"])
    td = ToolDefinition(
        name=tool_name,
        description=_tool_description(meta),
        func=_make_runner(meta["id"]),
        # 无参数：脚本本身是完整逻辑（要参数的话后续可加 __input）
        parameters={"type": "object", "properties": {}},
        # 一定不能缓存：脚本可能有副作用（改音量/写文件）
        cache=False,
        # 系统生成，插件不允许覆盖同名
        builtin=True,
    )
    register_tool(td)


def reload_script_tools() -> int:
    """重建全部脚本工具（启动时 / 脚本增删改后调用）。返回注册数量。"""
    # 1) 先注销所有已注册的脚本工具（脚本被删/改名/失配的情况一并清掉）
    for name in [n for n in get_all_tools() if is_script_tool(n)]:
        unregister_tool(name)

    # 2) 按当前目录重建
    count = 0
    for meta in list_script_apps():
        try:
            _register_one(meta)
            count += 1
        except Exception as e:  # 单个脚本出错不该影响其他脚本
            logger.warning(f"[LuaScripts] 注册脚本工具失败 {meta.get('id')}: {e}")

    logger.info(f"[LuaScripts] 脚本工具已重建: {count} 个")
    return count


def catalog_entries() -> list[dict]:
    """Agent 工具箱选择器用的条目（分组固定为「我的脚本」）。

    name 就是真实工具名，所以 Agent 勾选后 call_tool 能直接命中。
    """
    entries = []
    for meta in list_script_apps():
        desc = meta["desc"] or meta["name"]
        if meta["kind"] == "app":
            desc += "（应用·会占用屏幕）"
        if not meta["published"]:
            desc += "（未上架）"
        entries.append({
            "name": script_tool_name(meta["id"]),
            "group": "我的脚本",
            "desc": desc,
            "consolidated": True,  # 脚本工具不进一线语音菜单，只由 Agent 调用
            "script_id": meta["id"],
        })
    return entries


def catalog_tool_names() -> set[str]:
    return {e["name"] for e in catalog_entries()}


def catalog_desc(name: str) -> str:
    app_id = app_id_from_tool(name)
    meta = get_script_meta(app_id) if app_id else None
    if meta is None:
        return name
    desc = meta["desc"] or meta["name"]
    return f"{meta['name']}：{desc}" if desc != meta["name"] else meta["name"]