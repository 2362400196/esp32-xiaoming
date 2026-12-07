"""用户个性化设置 ORM 模型

每个用户一行，JSON 存自己的界面偏好（网页背景壁纸、强度等）。
和 site_settings（全站共享、只有管理员能改）刻意分开：
壁纸是「我自己看我的控制台」，不能互相影响。
"""
from __future__ import annotations

from sqlalchemy import String, Text
from sqlalchemy.orm import Mapped, mapped_column

from src.infrastructure.db.base import Base, TimestampMixin


class UserSettingModel(Base, TimestampMixin):
    """用户设置表：user_id 主键，settings_json 存该用户的个性化字段"""
    __tablename__ = "user_settings"

    user_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    settings_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
