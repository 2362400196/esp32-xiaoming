"""Lua 触发规则 ORM 模型

服务端事件/定时器 → 自动在设备上执行 Lua 脚本（lua_execute）的规则表。
由 init_db 的 create_all 幂等建表，无需手写迁移。
"""
from __future__ import annotations

from sqlalchemy import Boolean, Float, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from src.infrastructure.db.base import Base, TimestampMixin


class LuaTriggerModel(Base, TimestampMixin):
    """Lua 触发规则表"""

    __tablename__ = "lua_triggers"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)

    # 目标设备（device_key 或 MAC；wechat_message 事件可为空串 = 从消息绑定关系解析）
    device_id: Mapped[str] = mapped_column(String(128), default="", index=True, nullable=False)

    # 触发事件：wechat_message / device_online / session_start /
    #           timer_interval / timer_daily
    event: Mapped[str] = mapped_column(String(32), index=True, nullable=False)

    # 事件过滤（wechat_message：消息文本包含该子串才触发；空 = 不过滤）
    match_text: Mapped[str] = mapped_column(String(256), default="", nullable=False)

    # Lua 脚本（触发时下发 execute_lua；可访问 __event 变量获取事件载荷）
    code: Mapped[str] = mapped_column(Text, default="", nullable=False)

    # timer_interval：间隔秒数（0 = 不用于 interval 触发）
    interval_seconds: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    # timer_daily：每日触发时刻 "HH:MM"（空 = 不用于 daily 触发）
    daily_time: Mapped[str] = mapped_column(String(5), default="", nullable=False)

    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    # lua_execute 等待设备响应的超时秒数
    timeout: Mapped[float] = mapped_column(Float, default=8.0, nullable=False)

    # 事件触发的防抖秒数（同一规则两次触发最小间隔；0 = 不防抖）
    cooldown_seconds: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    # 上次触发时间戳 / 触发日期（YYYY-MM-DD，用于 daily 当日去重）
    last_fired_at: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    last_fired_day: Mapped[str] = mapped_column(String(10), default="", nullable=False)

    # 备注
    note: Mapped[str] = mapped_column(String(256), default="", nullable=False)
