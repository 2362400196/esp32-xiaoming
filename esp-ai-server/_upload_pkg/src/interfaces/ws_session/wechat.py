"""WS 会话微信回复：把本轮 LLM 回复发回微信用户。

注意：「收到微信消息」事件（EVENT_WECHAT_MESSAGE）的发布点在
wechat_bot 插件的 on_wechat_message（收到即发布）；这里只负责回发，
不再重复发布，避免同一条消息收到+回复双重触发订阅方。
"""
from __future__ import annotations

from src.infrastructure.logging import get_logger

logger = get_logger(__name__)


class WechatMixin:
    """微信回复相关方法。"""

    async def _send_wechat_reply_if_needed(self, reply_text: str) -> None:
        """LLM 回复完成后，如果有待发送的 WeChat 消息，回复给微信用户"""
        try:
            from src.infrastructure.web import get_device_registry, get_app
            registry = get_device_registry()
            if not registry:
                return
            entry = registry.resolve(self.device_key)
            if not entry or not isinstance(entry, dict):
                return
            wechat_chat_id = entry.get('wechat_chat_id', '')
            reply_pending = entry.get('wechat_reply_pending', False)
            if not wechat_chat_id or not reply_pending:
                return
            entry['wechat_reply_pending'] = False
            bot = getattr(get_app().state, 'wechat_bot', None)
            if bot and hasattr(bot, 'send_text') and reply_text:
                await bot.send_text(wechat_chat_id, reply_text)
                logger.info(f"[WeChat] LLM 回复已发送到微信 {wechat_chat_id[:20]}: {reply_text[:60]}")
        except Exception as e:
            logger.error(f"[WeChat] 发送 LLM 回复到微信失败: {e}", exc_info=True)

