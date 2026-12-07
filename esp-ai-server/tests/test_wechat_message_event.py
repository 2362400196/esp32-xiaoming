"""「收到微信消息」事件发布点测试。

wechat_message 事件应在 Bot 收到消息时发布（而非设备回复时），
供 Lua 触发引擎等订阅方实现「来消息即触发自动化」。
"""

import pytest

from src.use_cases.sdk.events import (
    EVENT_WECHAT_MESSAGE,
    subscribe,
    unsubscribe,
)


class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_text(self, chat_id, text):
        self.sent.append((chat_id, text))


class FakeBindMgr:
    """无任何绑定的管理器。"""

    def get_by_wechat(self, chat_id):
        return None


@pytest.mark.asyncio
async def test_wechat_message_published_on_receive(monkeypatch):
    """未绑定聊天发来普通消息：事件仍然发布（收到即发布），并回复绑定引导。"""
    received = []

    def _on_event(chat_id="", text="", **_):
        received.append({"chat_id": chat_id, "text": text})

    sub_id = subscribe(EVENT_WECHAT_MESSAGE, _on_event, plugin_name="test")
    try:
        from src.plugins.wechat_bot import handler as wx_handler

        monkeypatch.setattr("src.infrastructure.web.get_app", lambda: None)
        monkeypatch.setattr("src.use_cases.wechat_binding.get_wechat_binding_manager",
                            lambda: FakeBindMgr())

        bot = FakeBot()
        await wx_handler.on_wechat_message(bot, "chat_abc", "sender_1", "m1", "你好", None)
    finally:
        unsubscribe(sub_id)

    assert received == [{"chat_id": "chat_abc", "text": "你好"}]
    # 未绑定 → 回复了绑定引导
    assert bot.sent and "尚未绑定" in bot.sent[0][1]
