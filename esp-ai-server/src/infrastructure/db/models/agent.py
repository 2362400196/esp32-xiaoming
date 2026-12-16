"""Agent 定义 ORM 模型（管理后台可增删改查的派发 Agent）

每个启用的 Agent 在设备端 LLM 的工具列表里对应一个派发入口：
- 内置 Agent：dispatch_key 直接用其绑定工具名（make_app/install_games/install_ebooks），保持既有交互不变
- 自定义 Agent：dispatch_key 为 ``agent_<id>``，后台按 engine 决定执行方式：
    * make_app      型 → 固定管线（生成 Lua → 校验修复 → 安装）
    * general       型 → LLM 工具循环（人设 + 工具箱，模型自主决定调哪个工具、调几次）
    * picture_book  型 → 独立绘本管线（边播放边 TTS，不经过应用安装）

执行引擎与配置分离：
- ``engine`` 决定"怎么做"（代码层，由官方维护的执行引擎实现）
- 其余字段决定"叫什么/干什么/用哪些工具"（数据层，用户可编辑）
"""
from __future__ import annotations

from sqlalchemy import Boolean, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from src.infrastructure.db.base import Base, TimestampMixin

# Agent 执行引擎类型
AGENT_TYPE_MAKE_APP = "make_app"          # 生成 Lua 应用（绘本/游戏/LUA应用等固定管线）
AGENT_TYPE_GENERAL = "general"            # 通用 Agent：LLM 自主规划 + 多步工具调用
AGENT_TYPE_PICTURE_BOOK = "picture_book"  # 绘本引擎：独立绘本管线（边播放边 TTS）


class AgentModel(Base, TimestampMixin):
    """Agent 定义表"""

    __tablename__ = "agents"

    # 主键：12 位 hex（与 AgentTask.task_id 同风格）
    id: Mapped[str] = mapped_column(String(12), primary_key=True)

    # Agent 名称（出现在派发屏显与完成播报里，如"游戏 Agent"）
    name: Mapped[str] = mapped_column(String(64), nullable=False, default="")

    # 能力描述：给设备端 LLM 看（"什么需求该派给我"），也作为派发工具的 description
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")

    # 执行引擎：make_app / general / picture_book
    # 决定后台用哪套执行管线，是代码层与配置层的分界点
    engine: Mapped[str] = mapped_column(
        String(16), nullable=False, default=AGENT_TYPE_MAKE_APP
    )

    # make_app 型保留固定绑定的工具名（如 lua_app / make_game / make_picture_book）
    # general / picture_book 型可为空，运行时动态决定
    tool_name: Mapped[str] = mapped_column(String(64), nullable=False, default="")

    # 工具箱：general 型 Agent 可调用的工具名列表（JSON 数组字符串，如 '["get_weather","set_alarm"]'）
    tools: Mapped[str] = mapped_column(Text, nullable=False, default="[]")

    # 专属人设：make_app / picture_book 型 Agent 生成内容时追加到 system prompt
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
            "engine": self.engine or AGENT_TYPE_MAKE_APP,
            "tool_name": self.tool_name,
            "tools": [str(t) for t in tools],
            "prompt": self.prompt,
            "icon_char": self.icon_char,
            "enabled": bool(self.enabled),
            "builtin": bool(self.builtin),
            "sort": int(self.sort or 0),
            "created_at": self.created_at,
        }


__all__ = ["AgentModel"]
