"""过渡语意图识别：改应用的请求也要在模型出字前先开口。

现场问题：第一次"写个游戏"已经能秒回"稍等一下"，但第二次让 AI 改鱼的样子时
（"你这个鱼都是用圆圈代替的…给我画一个差不多像的鱼"）又变成闷头写 16 秒。
原因是原来的判断只认"写/做/开发 + 游戏/应用"这种组合，改应用的句子一个都不含。
"""
from __future__ import annotations

from src.interfaces.service_plugin_adapter import (
    _looks_like_app_edit,
    _looks_like_build_request,
)

HIST = [
    {"role": "user", "content": "你帮我写一个大鱼吃小鱼的游戏"},
    {"role": "assistant", "content": "装好了：「大鱼吃小鱼」已经在桌面上（内置入口后面那格），点开就能用。"},
]
NO_HIST = [{"role": "user", "content": "今天天气怎么样"}]


def test_edit_request_detected():
    for text in (
        "你这个鱼都是用圆圈代替的一点都不像你给我画一个差不多像的鱼",
        "把鱼画得像一点",
        "能不能把鱼画得像一点",
        "这个游戏太难了改简单点",
        "加个暂停功能",
        "重新做一个",
    ):
        assert _looks_like_app_edit(text, HIST), text


def test_non_edit_requests_ignored():
    for text in (
        "改天再聊",
        "把大鱼吃小鱼卸载了",
        "怎么做一个游戏",
        "今天天气怎么样",
    ):
        assert not _looks_like_app_edit(text, HIST), text


def test_edit_needs_app_context():
    """没有"装好了/应用/桌面"的上下文时，单说"改一下"不该触发。"""
    assert not _looks_like_app_edit("改一下", NO_HIST)


def test_build_request_still_works():
    assert _looks_like_build_request("你帮我写一个大鱼吃小鱼的游戏")
    assert not _looks_like_build_request("怎么做一个游戏")
