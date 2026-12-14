"""Agent 定义 ORM 模型（管理后台可增删改查的派发 Agent）

每个启用的 Agent 在设备端 LLM 的工具列表里对应一个派发入口：
- 内置 Agent：dispatch_key 直接用其绑定工具名（make_app/install_games/install_ebooks），保持既有交互不变
- 自定义 Agent：dispatch_key 为 ``agent_<id>``，后台按 agent_type 决定执行方式：
    * make_app 型 → 固定管线（生成 Lua → 校验修复 → 安装）
    * general 型 → LLM 工具循环（人设 + 工具箱，模型自主决定调哪个工具、调几次）
"""
from __future__ import annotations

from sqlalchemy import Boolean, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from src.infrastructure.db.base import Base, TimestampMixin

# Agent 类型
AGENT_TYPE_MAKE_APP = "make_app"   # 生成应用：固定管线（代码生成 → 校验修复 → 安装）
AGENT_TYPE_GENERAL = "general"     # 通用：LLM 工具循环，模型自主调度工具箱


class AgentModel(Base, TimestampMixin):
    """Agent 定义表"""

    __tablename__ = "agents"

    # 主键：12 位 hex（与 AgentTask.task_id 同风格）
    id: Mapped[str] = mapped_column(String(12), primary_key=True)

    # Agent 名称（出现在派发屏显与完成播报里，如"游戏 Agent"）
    name: Mapped[str] = mapped_column(String(64), nullable=False, default="")

    # 能力描述：给设备端 LLM 看（"什么需求该派给我"），也作为派发工具的 description
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")

    # 绑定的后台执行工具（make_app = 生成 Lua 应用；install_games/install_ebooks = 内置直调）
    # general 型不绑单工具，改用 tools 工具箱
    tool_name: Mapped[str] = mapped_column(String(64), nullable=False, default="make_app")

    # Agent 类型：make_app（生成应用固定管线）/ general（通用工具循环）
    agent_type: Mapped[str] = mapped_column(String(16), nullable=False, default=AGENT_TYPE_MAKE_APP)

    # 工具箱：general 型 Agent 可调用的工具名列表（JSON 数组字符串，如 '["get_weather","set_alarm"]'）
    tools: Mapped[str] = mapped_column(Text, nullable=False, default="[]")

    # 专属人设：make_app 型 Agent 生成代码时追加到 system prompt（如"你是解谜游戏设计专家…"）
    prompt: Mapped[str] = mapped_column(Text, nullable=False, default="")

    # 桌面图标单字（可选，仅 make_app 型生效）
    icon_char: Mapped[str] = mapped_column(String(8), nullable=False, default="")

    # 启用状态：停用后不暴露派发入口，也不参与派发路由
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    # 内置种子标记（前端可据此展示"内置"徽标；允许删除，删了可用重置接口恢复）
    builtin: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    # 排序权重（小在前）
    sort: Mapped[int] = mapped_column(Integer, nullable=False, default=100)

    def to_dict(self) -> dict:
        import json as _json

        try:
            tools = _json.loads(self.tools or "[]")
            if not isinstance(tools, list):
                tools = []
        except Exception:
            tools = []
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "tool_name": self.tool_name,
            "agent_type": self.agent_type or AGENT_TYPE_MAKE_APP,
            "tools": [str(t) for t in tools],
            "prompt": self.prompt,
            "icon_char": self.icon_char,
            "enabled": bool(self.enabled),
            "builtin": bool(self.builtin),
            "sort": int(self.sort or 0),
            "created_at": self.created_at,
        }


__all__ = ["AgentModel"]
