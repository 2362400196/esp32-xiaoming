"""Agent 管理 API（管理后台 · 导航页）

管理派发 Agent 的增删改查与启停。**所有登录用户可操作（全服共享配置）**：
agents 表是全服共享的（无 user_id），条目直接影响**所有设备**的派发路由，
且 prompt 字段会并入后台 system prompt——任何登录用户可写就等于开了一个
跨用户的 prompt 注入面。

写入后立即刷新进程内注册表缓存，设备端下一轮会话就能拿到新的派发
工具，无需重启服务。

- GET    /api/v1/agents            - 列表（含停用）
- GET    /api/v1/agents/catalog    - 通用 Agent 可勾选的工具箱目录（精选白名单）
- GET    /api/v1/agents/tasks      - 最近后台任务（可按 device_id 过滤）
- POST   /api/v1/agents            - 新建（make_app/general/picture_book 三种引擎）
- PUT    /api/v1/agents/{id}       - 更新（名称/描述/人设/引擎/工具箱/图标/启停/排序）
- DELETE /api/v1/agents/{id}       - 删除
- POST   /api/v1/agents/reset      - 恢复内置 Agent（补种缺失的内置项）
"""
from __future__ import annotations

import json as _json

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select

from src.infrastructure.db.models.agent import (
    AGENT_TYPE_GENERAL,
    AGENT_TYPE_MAKE_APP,
    AGENT_TYPE_PICTURE_BOOK,
    AgentModel,
)
from src.infrastructure.db.models.user import UserModel
from src.infrastructure.db.session import get_session_ctx
from src.infrastructure.logging import get_logger
from src.infrastructure.security_jwt import get_current_user
from src.use_cases.agent_registry import (
    AGENT_TOOL_CATALOG,
    catalog_tool_names,
    DEFAULT_AGENTS,
    dispatch_key as agent_dispatch_key,
    get_tool_catalog,
    load_agent_registry,
    new_agent_id,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/api/v1/agents", tags=["agents"])

# 生成应用型可绑定的后台执行工具（固定管线专用；install_* 内置直调不对外）
ALLOWED_TOOLS = {"make_app"}

# 工具 → 可选插件的映射（收编工具需要对应插件安装到设备才能被 Agent 调用）
TOOL_TO_PLUGIN = {
    "http_request": "http_request",
    "execute_lua": "lua_script",
    "stop_lua": "lua_script",
    "list_sd_files": "sd_card",
    "read_sd_file": "sd_card",
    "write_sd_file": "sd_card",
    "family_board_list_devices": "family_board",
    "family_board_send": "family_board",
    "family_board_read": "family_board",
}


def agent_required_plugins(tools: list[str]) -> list[str]:
    """根据 Agent 勾选的工具列表，返回需要安装的可选插件列表（去重保序）。"""
    plugins: list[str] = []
    seen: set[str] = set()
    for t in tools:
        plugin = TOOL_TO_PLUGIN.get(t)
        if plugin and plugin not in seen:
            seen.add(plugin)
            plugins.append(plugin)
    return plugins


class AgentSaveRequest(BaseModel):
    """新建/更新 Agent。带 id = 更新，不带 = 新建。"""
    id: str = ""
    name: str = Field(..., min_length=1, max_length=64, description="Agent 名称，如'解谜游戏 Agent'")
    description: str = Field(default="", max_length=2000,
                             description="能力描述：什么需求该派给它（设备端 LLM 看得见）")
    prompt: str = Field(default="", max_length=8000,
                        description="专属人设：并入后台 system prompt（三种引擎都生效）")
    icon_char: str = Field(default="", max_length=8, description="桌面图标单字（可选）")
    engine: str = Field(default=AGENT_TYPE_MAKE_APP,
                        description="make_app=生成应用固定管线 / general=通用工具循环 / picture_book=绘本管线")
    tools: list[str] = Field(default=[], description="general 型的工具箱（工具名列表）")
    enabled: bool = True
    sort: int = Field(default=100, ge=0, le=9999)

    def validate_engine(self) -> None:
        if self.engine not in (AGENT_TYPE_MAKE_APP, AGENT_TYPE_GENERAL, AGENT_TYPE_PICTURE_BOOK):
            raise HTTPException(400, f"未知 Agent 引擎: {self.engine}")
        if self.engine == AGENT_TYPE_GENERAL:
            if not self.tools:
                raise HTTPException(400, "通用 Agent 至少要勾选一个工具")
            # 白名单 = 静态工具 + 开发者脚本（lua_script_*）
            allowed = catalog_tool_names()
            unknown = [t for t in self.tools if t not in allowed]
            if unknown:
                raise HTTPException(400, f"工具不在白名单里: {', '.join(unknown[:5])}")
        # 去重保序
        seen: set[str] = set()
        self.tools = [t for t in self.tools if not (t in seen or seen.add(t))]


async def _refresh() -> None:
    """写操作后立即刷新进程缓存（失败只记日志，不影响接口返回）。

    之前是 ``loop.create_task(load_agent_registry())``：不持引用、不记异常，
    加载失败时接口仍返回"保存成功"，设备端却拿不到新的派发工具。
    这里直接 await：单次 SELECT 的开销可忽略，换来"返回成功即已生效"。
    """
    try:
        await load_agent_registry()
    except Exception as e:
        logger.warning(f"[Agents] 写操作后刷新注册表失败（下次重启/写入时重试）: {e}")


@router.get("")
async def list_agents(_: UserModel = Depends(get_current_user)):
    async with get_session_ctx() as session:
        rows = (await session.execute(select(AgentModel))).scalars().all()
    items = sorted([r.to_dict() for r in rows], key=lambda d: (d.get("sort") or 100, d.get("name") or ""))
    for it in items:
        it["dispatch_key"] = agent_dispatch_key(it)
    return {"code": 0, "message": "ok", "data": items}


@router.get("/catalog")
async def tool_catalog(_: UserModel = Depends(get_current_user)):
    """通用 Agent 工具箱目录（按插件分组，前端渲染勾选器）"""
    return {"code": 0, "message": "ok", "data": {"tools": get_tool_catalog()}}


@router.get("/{agent_id}/required-plugins")
async def agent_required_plugins_api(agent_id: str, _: UserModel = Depends(get_current_user)):
    """返回 Agent 依赖的可选插件列表，以及这些插件在各设备上的安装状态。

    前端在启用 Agent 时调用此接口，若依赖插件未在目标设备安装，
    则弹出设备选择器让用户选设备安装。
    """
    async with get_session_ctx() as session:
        agent = await session.get(AgentModel, agent_id)
        if not agent:
            raise HTTPException(404, "Agent 不存在")
        tools = agent.tools or "[]"
        try:
            tool_list = _json.loads(tools) if tools else []
        except (ValueError, TypeError):
            tool_list = []
        plugins = agent_required_plugins(tool_list)

        # 查询所有设备的 enabled_plugins，检查插件安装状态
        from src.infrastructure.db.models.device import DeviceModel
        devices = (await session.execute(select(DeviceModel))).scalars().all()
        device_status: list[dict] = []
        for d in devices:
            enabled = set(d.enabled_plugins or [])
            missing = [p for p in plugins if p not in enabled]
            device_status.append({
                "device_id": d.device_id,
                "device_name": d.name,
                "online": getattr(d, "online", False),
                "missing_plugins": missing,
            })

    return {
        "code": 0,
        "message": "ok",
        "data": {
            "agent_id": agent_id,
            "agent_name": agent.name,
            "plugins": plugins,
            "devices": device_status,
        },
    }


@router.get("/tasks")
async def list_agent_tasks(
    device_id: str = "",
    limit: int = 20,
    _: UserModel = Depends(get_current_user),
):
    """最近的后台 Agent 任务（新任务在前，可按 device_id 过滤）。

    任务只存进程内存（重启即丢，阶段 3 再做持久化），这个接口是控制台
    "它到底做成没有"的唯一入口：设备离线/忙时 _notify_done 只留日志，
    之前用户侧无处可查。
    """
    from src.use_cases.agent_tasks import list_tasks

    items = list_tasks(device_id or "")[: max(1, min(int(limit or 20), 50))]
    return {
        "code": 0,
        "message": "ok",
        "data": [
            {
                "task_id": t.task_id,
                "device_id": t.device_id,
                "tool_name": t.tool_name,
                "real_tool": t.real_tool,
                "agent_name": t.agent_name,
                "agent_id": t.agent_id,
                "engine": t.engine,
                "status": t.status,
                # 阶段进度：前端据此显示"它在干什么"，不用再只有一个黑箱的"执行中"
                "phase": t.phase,
                "phase_updated_at": t.phase_updated_at,
                "attempts": t.attempts,
                "step": t.step,
                "summary": t.summary,
                "created_at": t.created_at,
                "finished_at": t.finished_at,
            }
            for t in items
        ],
    }


@router.post("")
async def create_agent(req: AgentSaveRequest, _: UserModel = Depends(get_current_user)):
    if not req.description.strip():
        raise HTTPException(400, "能力描述不能为空（设备端 LLM 靠它决定派给谁）")
    req.validate_engine()
    is_general = req.engine == AGENT_TYPE_GENERAL
    is_picture_book = req.engine == AGENT_TYPE_PICTURE_BOOK
    async with get_session_ctx() as session:
        agent = AgentModel(
            id=new_agent_id(),
            name=req.name.strip(),
            description=req.description.strip(),
            tool_name="make_picture_book" if is_picture_book else ("general" if is_general else "make_app"),
            engine=req.engine,
            tools=_json.dumps(req.tools, ensure_ascii=False),
            prompt=req.prompt.strip(),
            icon_char=req.icon_char.strip(),
            enabled=req.enabled,
            builtin=False,
            sort=req.sort,
        )
        session.add(agent)
        data = agent.to_dict()
    data["dispatch_key"] = agent_dispatch_key(data)
    await _refresh()
    logger.info(f"[Agents] 新建 Agent: {agent.name} ({agent.id}, engine={req.engine}, "
                f"tools={len(req.tools) if is_general else 0})")
    return {"code": 0, "message": "ok", "data": data}


@router.put("/{agent_id}")
async def update_agent(
    agent_id: str,
    req: AgentSaveRequest,
    _: UserModel = Depends(get_current_user),
    device_ids: list[str] = Query(None, description="启用 Agent 时，自动安装依赖插件到这些设备（可多选）"),
):
    async with get_session_ctx() as session:
        agent = await session.get(AgentModel, agent_id)
        if not agent:
            raise HTTPException(404, "Agent 不存在")
        if agent.builtin:
            # 内置 Agent 引擎/绑定工具不动（dispatch_key 稳定性依赖它），其余字段可改
            agent.name = req.name.strip() or agent.name
            agent.description = req.description.strip()
            agent.prompt = req.prompt.strip()
            agent.icon_char = req.icon_char.strip()
            agent.enabled = req.enabled
            agent.sort = req.sort
        else:
            req.validate_engine()
            is_general = req.engine == AGENT_TYPE_GENERAL
            is_picture_book = req.engine == AGENT_TYPE_PICTURE_BOOK
            agent.name = req.name.strip() or agent.name
            agent.description = req.description.strip()
            agent.prompt = req.prompt.strip()
            agent.icon_char = req.icon_char.strip()
            agent.enabled = req.enabled
            agent.sort = req.sort
            agent.engine = req.engine
            agent.tool_name = "make_picture_book" if is_picture_book else ("general" if is_general else "make_app")
            agent.tools = _json.dumps(req.tools, ensure_ascii=False)
        data = agent.to_dict()

    # 启用 Agent 时，自动在所选设备安装依赖插件
    plugin_install_result = None
    if req.enabled and device_ids and device_ids:
        try:
            tool_list = _json.loads(agent.tools or "[]") if agent.tools else []
            plugins = agent_required_plugins(tool_list)
            if plugins:
                from src.infrastructure.routes.plugins import _update_device_plugins_batch
                plugin_install_result = await _update_device_plugins_batch(
                    _user=_, plugin_name=plugins[0], install=True, device_ids=device_ids
                )
                # 多个插件：逐个安装
                for plugin_name in plugins[1:]:
                    await _update_device_plugins_batch(
                        _user=_, plugin_name=plugin_name, install=True, device_ids=device_ids
                    )
                logger.info(f"[Agents] Agent {agent.name} 启用，已在 {len(device_ids)} 台设备安装依赖插件: {plugins}")
        except Exception as e:
            logger.warning(f"[Agents] Agent {agent.name} 依赖插件安装失败（不影响启用）: {e}")

    data["dispatch_key"] = agent_dispatch_key(data)
    await _refresh()
    logger.info(f"[Agents] 更新 Agent: {agent.name} ({agent_id}) enabled={req.enabled}")
    return {"code": 0, "message": "ok", "data": data, "plugin_install": plugin_install_result}


@router.delete("/{agent_id}")
async def delete_agent(agent_id: str, _: UserModel = Depends(get_current_user)):
    async with get_session_ctx() as session:
        agent = await session.get(AgentModel, agent_id)
        if not agent:
            raise HTTPException(404, "Agent 不存在")
        await session.delete(agent)
        name, builtin = agent.name, agent.builtin
    await _refresh()
    logger.info(f"[Agents] 删除 Agent: {name} ({agent_id}, builtin={builtin})")
    return {"code": 0, "message": "ok", "data": {"id": agent_id}}


@router.post("/reset")
async def reset_builtin_agents(_: UserModel = Depends(get_current_user)):
    """恢复内置 Agent：补种缺失的内置项（已存在的跳过，不覆盖用户改动）"""
    from src.infrastructure.db.models.agent import AgentModel as _A
    added = []
    async with get_session_ctx() as session:
        existing_ids = set((await session.execute(select(_A.id))).scalars().all())
        for d in DEFAULT_AGENTS:
            if d["id"] in existing_ids:
                continue
            session.add(_A(**d))
            added.append(d["name"])
    await _refresh()
    logger.info(f"[Agents] 重置内置 Agent，补种: {added or '无缺失'}")
    return {"code": 0, "message": "ok", "data": {"added": added}}
