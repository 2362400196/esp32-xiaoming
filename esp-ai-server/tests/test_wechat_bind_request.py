"""设备端「微信绑定」设置项的服务端处理测试。

覆盖 handle_device_wechat_bind_request 四种场景：
1. 微信集成插件未启用 → 下发 ok=false 提示
2. 插件启用但 bot 未登录 → 设备引导扫码登录：下发 ilink 确认 URL，
   设备本地生成二维码（不再依赖服务端机器人预先登录）
3. bot 已登录 → 生成配对码下发 ok=true {code, text}
4. 设备引导登录但拉码失败 → ok=false + 原因
"""

import json
from unittest.mock import MagicMock, patch

import pytest

from src.use_cases.wechat_binding import handle_device_wechat_bind_request


class FakeQueue:
    def __init__(self):
        self.items = []

    def put_nowait(self, item):
        self.items.append(item)


class FakeChannel:
    def __init__(self):
        self.send_queue = FakeQueue()

    @property
    def sent(self):
        return self.send_queue.items


class FakeRegistry:
    def __init__(self, channel):
        self._channel = channel

    def resolve(self, key):
        return {"channel": self._channel, "mac": key}


class FakeToolManager:
    def __init__(self, enabled_plugins=None):
        self._enabled_plugins = enabled_plugins


class FakeState:
    def __init__(self, configured):
        self.configured = configured


class FakeQRState:
    def __init__(self, url="", msg=""):
        self.qr_data_url = url
        self.qrcode = "abc123"
        self.message = msg


class FakeBot:
    def __init__(self, configured, qr=None):
        self.state = FakeState(configured)
        self._qr = qr
        self.qr_start_calls = []

    async def qr_login_start(self, account_id="", force=False,
                             bind_device_key=""):
        self.qr_start_calls.append(
            {"account_id": account_id, "force": force,
             "bind_device_key": bind_device_key})
        if self._qr is None:
            raise RuntimeError("网络错误")
        return self._qr


def _last_instruct(channel) -> dict:
    assert channel.sent, "未发送任何指令"
    return channel.sent[-1]["data"]


@pytest.mark.asyncio
async def test_plugin_disabled_sends_failure_hint():
    """插件未启用（白名单不含 wechat_bot）→ ok=false + 提示语"""
    ch = FakeChannel()
    with patch("src.infrastructure.web.get_device_registry",
               return_value=FakeRegistry(ch)):
        await handle_device_wechat_bind_request(
            "dev-1", FakeToolManager(enabled_plugins={"weather"}))

    msg = _last_instruct(ch)
    assert msg["command_id"] == "show_wx_bind_qr"
    payload = json.loads(msg["data"])
    assert payload["ok"] is False
    assert payload["code"] == ""
    assert "未开启" in payload["msg"]


@pytest.mark.asyncio
async def test_bot_not_logged_in_starts_device_guided_login():
    """插件启用但 bot 未登录 → 设备引导扫码登录：下发 ilink 确认 URL"""
    ch = FakeChannel()
    url = "https://liteapp.weixin.qq.com/q/7GiQu1?qrcode=400f64ee&bot_type=3"
    bot = FakeBot(configured=False, qr=FakeQRState(url=url))
    with patch("src.infrastructure.web.get_device_registry",
               return_value=FakeRegistry(ch)), \
         patch("src.use_cases.sdk.infrastructure.get_wechat_bot",
               return_value=bot):
        await handle_device_wechat_bind_request(
            "dev-1", FakeToolManager(enabled_plugins=None))

    # qr_login_start 必须带上发起设备
    assert bot.qr_start_calls[0]["bind_device_key"] == "dev-1"
    msg = _last_instruct(ch)
    payload = json.loads(msg["data"])
    assert payload["ok"] is True
    assert payload["mode"] == "qr_login"
    assert payload["text"] == url
    assert payload["code"] == ""


@pytest.mark.asyncio
async def test_device_guided_login_fetch_failure():
    """设备引导登录但拉码失败 → ok=false + 失败原因"""
    ch = FakeChannel()
    bot = FakeBot(configured=False, qr=FakeQRState(msg="拉取二维码失败: 网络"))
    with patch("src.infrastructure.web.get_device_registry",
               return_value=FakeRegistry(ch)), \
         patch("src.use_cases.sdk.infrastructure.get_wechat_bot",
               return_value=bot):
        await handle_device_wechat_bind_request(
            "dev-1", FakeToolManager(enabled_plugins=None))

    payload = json.loads(_last_instruct(ch)["data"])
    assert payload["ok"] is False
    assert "拉取二维码失败" in payload["msg"]


@pytest.mark.asyncio
async def test_success_generates_pairing_code():
    """插件启用 + bot 已登录 → ok=true，6 位配对码，text=绑定 <code>"""
    ch = FakeChannel()
    with patch("src.infrastructure.web.get_device_registry",
               return_value=FakeRegistry(ch)), \
         patch("src.use_cases.sdk.infrastructure.get_wechat_bot",
               return_value=FakeBot(configured=True)):
        await handle_device_wechat_bind_request(
            "dev-1", FakeToolManager(enabled_plugins=None))

    msg = _last_instruct(ch)
    payload = json.loads(msg["data"])
    assert payload["ok"] is True
    assert payload["mode"] == "pairing"
    assert len(payload["code"]) == 6 and payload["code"].isdigit()
    assert payload["text"] == f"绑定 {payload['code']}"
    assert payload["msg"] == ""
