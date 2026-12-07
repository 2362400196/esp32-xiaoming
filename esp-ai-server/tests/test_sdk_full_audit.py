"""SDK 全量审计测试（test_sdk_full_audit.py）

系统性覆盖 SDK 各能力的契约与边界：
- 权限校验：每个能力入口在未声明权限时必须抛 PermissionError
- 返回契约：三元组 (result, status, detail) / "ok" / bool 等
- 边界与异常：参数钳制、路径穿越、资源清理、并发覆盖
- 固件协作：execute_lua 只回传 print 输出（return 值丢弃），生成代码必须用 print
"""
import asyncio
import json

import httpx
import pytest

from src.infrastructure.plugin_security import (
    reset_plugin_context,
    set_plugin_context,
)
from src.use_cases.sdk import billing, device, http, infrastructure, io, music, services, storage, ws


class FakeUserConfig:
    """模拟 tool_manager.user_config：key 为设备绑定标识"""

    def __init__(self, key="bound_audit_x", device_id="mac-01"):
        self.key = key
        self.device_id = device_id


@pytest.fixture
def plugin_perm():
    """声明全权限的插件上下文（模拟内置插件）"""
    perms = ["network", "device", "kv", "billing", "llm", "tts",
             "db", "ltm", "file_read", "file_write"]
    token = set_plugin_context("audit_plugin", perms)
    yield
    reset_plugin_context(token)


@pytest.fixture
def no_perm():
    """声明空权限的插件上下文"""
    token = set_plugin_context("audit_no_perm", [])
    yield
    reset_plugin_context(token)


# ════════════════════════════════════════════════════════════
# 假对象
# ════════════════════════════════════════════════════════════

class FakeChannel:
    def __init__(self):
        self.sent = []

    async def send_json(self, msg):
        self.sent.append(msg)


class FakeTM:
    """最小 tool_manager 替身：channel + future 槽位"""

    def __init__(self, with_channel=True, device_id="mac-01"):
        self.channel = FakeChannel() if with_channel else None
        self.device_id = device_id
        self._pending_lua_future = None
        self._pending_command_ack_future = None
        self._pending_device_state_future = None
        self.user_config = FakeUserConfig(device_id=device_id)


async def _wait_sent(tm, limit=2.0):
    """等指令发出（防测试死循环）"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + limit
    while not tm.channel.sent:
        if loop.time() > deadline:
            raise AssertionError("指令未发出")
        await asyncio.sleep(0.01)


# ════════════════════════════════════════════════════════════
# 权限：每个能力入口都要拦截未声明权限的调用
# ════════════════════════════════════════════════════════════

class TestPermissionGates:
    @pytest.mark.asyncio
    async def test_http_request_requires_network(self, no_perm):
        with pytest.raises(PermissionError):
            await http.http_request("GET", "http://example.com")

    @pytest.mark.asyncio
    async def test_ws_connect_requires_network(self, no_perm):
        with pytest.raises(PermissionError):
            await ws.ws_connect("ws://example.com")

    @pytest.mark.asyncio
    async def test_gpio_write_requires_device(self, no_perm):
        with pytest.raises(PermissionError):
            await io.gpio_write(2, 1)

    @pytest.mark.asyncio
    async def test_kv_set_requires_kv(self, no_perm):
        with pytest.raises(PermissionError):
            storage.kv_set("k", "v")

    def test_billing_add_llm_requires_billing(self, no_perm):
        with pytest.raises(PermissionError):
            billing.add_llm(10, 5)

    def test_plugin_data_read_requires_file_read(self, no_perm):
        with pytest.raises(PermissionError):
            storage.plugin_data_read("x.txt")

    @pytest.mark.asyncio
    async def test_lua_execute_requires_device(self, no_perm):
        with pytest.raises(PermissionError):
            await device.lua_execute(FakeTM(), "print(1)")

    @pytest.mark.asyncio
    async def test_speak_to_device_requires_device(self, no_perm):
        with pytest.raises(PermissionError):
            await infrastructure.speak_to_device("bound_x", "hi")


# ════════════════════════════════════════════════════════════
# device：指令下发与三元组契约
# ════════════════════════════════════════════════════════════

class TestDeviceContract:
    @pytest.mark.asyncio
    async def test_lua_execute_offline(self, plugin_perm):
        result, status, detail = await device.lua_execute(FakeTM(with_channel=False), "print(1)")
        assert result is None and status == "offline"

    @pytest.mark.asyncio
    async def test_lua_execute_ok_receives_print_output(self, plugin_perm):
        """设备把 print 输出作为 lua_result 回传，lua_execute 应原样透出"""
        tm = FakeTM()

        async def run():
            return await device.lua_execute(tm, "print(42)", timeout=2)

        task = asyncio.create_task(run())
        await _wait_sent(tm)
        tm._pending_lua_future.set_result("42")
        result, status, detail = await task
        assert status == "ok" and result == "42"

    @pytest.mark.asyncio
    async def test_lua_execute_timeout(self, plugin_perm):
        tm = FakeTM()
        result, status, detail = await device.lua_execute(tm, "print(1)", timeout=0.05)
        assert status == "timeout" and result is None
        assert tm._pending_lua_future is None  # finally 清理

    @pytest.mark.asyncio
    async def test_stale_future_override_returns_error(self, plugin_perm):
        """旧 future 被新指令覆盖：旧等待方必须得到 status=error，而非 ok+错误文本"""
        tm = FakeTM()
        first = asyncio.create_task(device.lua_execute(tm, "print(1)", timeout=2))
        await _wait_sent(tm)
        # 发第二条指令（覆盖槽位）
        second = asyncio.create_task(device.lua_execute(tm, "print(2)", timeout=2))
        await asyncio.sleep(0.05)
        # 给第二条正常结果
        current = tm._pending_lua_future
        current.set_result("2")
        _, s1, d1 = await first
        _, s2, _ = await second
        assert s2 == "ok"
        assert s1 == "error" and "丢弃" in d1

    @pytest.mark.asyncio
    async def test_device_command_ack_ok(self, plugin_perm):
        tm = FakeTM()
        task = asyncio.create_task(device.device_command_ack(tm, "set_volume", "30"))
        await _wait_sent(tm)
        tm._pending_command_ack_future.set_result("ack")
        result, status, _ = await task
        assert status == "ok" and result == "ack"

    def test_device_is_online_no_registry(self, plugin_perm, monkeypatch):
        from src.infrastructure import device_api
        monkeypatch.setattr(device_api, "get_device_registry", lambda: None)
        assert device.device_is_online("bound_x") is False

    @pytest.mark.asyncio
    async def test_device_get_info_shapes_fields(self, plugin_perm, monkeypatch):
        from src.infrastructure import device_api

        class Reg:
            def get(self, key):
                return {"mac": "AA:BB", "firmware_version": "1.0.0",
                        "register_time": 123, "ota_updating": True, "ota_progress": 50.0}

        monkeypatch.setattr(device_api, "get_device_registry", lambda: Reg())
        info = await device.device_get_info("bound_x")
        assert info["mac"] == "AA:BB" and info["ota_progress"] == 50.0


# ════════════════════════════════════════════════════════════
# io：写操作载荷 + 读操作生成代码必须用 print（固件丢弃 return 值）
# ════════════════════════════════════════════════════════════

class TestIoContract:
    @pytest.mark.asyncio
    async def test_gpio_write_payload(self, plugin_perm, monkeypatch):
        from src.infrastructure import device_api

        class Reg:
            def resolve(self, key):
                return {"channel": FakeChannel()}

        monkeypatch.setattr(device_api, "get_device_registry", lambda: Reg())
        ret = await io.gpio_write(2, 1, device_key="bound_x")
        assert ret == "ok"

    @pytest.mark.asyncio
    async def test_gpio_mode_invalid(self, plugin_perm, monkeypatch):
        from src.infrastructure import device_api

        class Reg:
            def resolve(self, key):
                return {"channel": FakeChannel()}

        monkeypatch.setattr(device_api, "get_device_registry", lambda: Reg())
        ret = await io.gpio_mode(2, "bogus_mode", device_key="bound_x")
        assert "不支持的模式" in ret

    @pytest.mark.asyncio
    async def test_gpio_read_generated_lua_uses_print(self, plugin_perm):
        """回归：gpio_read 生成的 Lua 必须用 print 传值（固件丢弃 return）"""
        tm = FakeTM()
        task = asyncio.create_task(io.gpio_read(4, tool_manager=tm))
        await _wait_sent(tm)
        code = tm.channel.sent[-1]["data"]
        assert "print" in code and "return tostring" not in code
        assert "pcall" in code  # 模块缺失兜底
        tm._pending_lua_future.set_result("1\n")
        val = await task
        assert val == 1

    @pytest.mark.asyncio
    async def test_adc_read_generated_lua_uses_correct_api(self, plugin_perm):
        """回归：固件 ADC API 是 adc.new(pin) + 句柄:read()，不存在 adc.read(pin)"""
        tm = FakeTM()
        task = asyncio.create_task(io.adc_read(6, tool_manager=tm))
        await _wait_sent(tm)
        code = tm.channel.sent[-1]["data"]
        assert "adc.new" in code and "adc.read" not in code
        assert "print" in code
        tm._pending_lua_future.set_result("1234")
        val = await task
        assert val == 1234

    @pytest.mark.asyncio
    async def test_adc_read_invalid_pin(self, plugin_perm):
        tm = FakeTM()
        assert await io.adc_read(11, tool_manager=tm) == -1
        assert await io.adc_read(0, tool_manager=tm) == -1

    @pytest.mark.asyncio
    async def test_pwm_servo_clamp(self, plugin_perm, monkeypatch):
        from src.infrastructure import device_api

        chan = FakeChannel()

        class Reg:
            def resolve(self, key):
                return {"channel": chan}

        monkeypatch.setattr(device_api, "get_device_registry", lambda: Reg())
        assert await io.pwm_write(2, 9999, device_key="bound_x") == "ok"
        assert await io.servo_write(2, 300, device_key="bound_x") == "ok"
        # duty 被钳制到 1023、角度钳制到 180
        payloads = [s for s in chan.sent if s.get("fn_name") == "analogWrite"]
        assert payloads[-1]["num_val"] == 1023


# ════════════════════════════════════════════════════════════
# storage：路径穿越 + 插件数据读写 + KV 设备隔离
# ════════════════════════════════════════════════════════════

class TestStorageSecurity:
    def test_path_traversal_sibling_prefix_blocked(self, tmp_path, monkeypatch, plugin_perm):
        """回归：base="plug" 时 "../plug_evil/x" 归一化后仍以 "plug" 开头，不得放行"""
        monkeypatch.setattr(storage, "_get_project_root", lambda: str(tmp_path))
        evil = tmp_path / "data" / "plugins" / "data" / "audit_plugin_evil"
        evil.mkdir(parents=True)
        (evil / "stolen.txt").write_text("secret", encoding="utf-8")
        with pytest.raises(PermissionError):
            storage.plugin_data_read("../audit_plugin_evil/stolen.txt")

    def test_path_traversal_parent_blocked(self, tmp_path, monkeypatch, plugin_perm):
        monkeypatch.setattr(storage, "_get_project_root", lambda: str(tmp_path))
        with pytest.raises(PermissionError):
            storage.plugin_data_read("../../etc/passwd")

    def test_plugin_data_roundtrip(self, tmp_path, monkeypatch, plugin_perm):
        monkeypatch.setattr(storage, "_get_project_root", lambda: str(tmp_path))
        storage.plugin_data_write("cfg/a.json", json.dumps({"a": 1}))
        assert json.loads(storage.plugin_data_read("cfg/a.json")) == {"a": 1}
        items = storage.plugin_data_list("cfg")
        assert items and items[0]["name"] == "a.json"
        assert storage.plugin_data_delete("cfg/a.json") is True
        assert storage.plugin_data_read("cfg/a.json") is None

    def test_kv_device_isolation(self, tmp_path, monkeypatch, plugin_perm):
        monkeypatch.setattr(storage, "_get_project_root", lambda: str(tmp_path))
        tm_a, tm_b = FakeTM(device_id="mac-a"), FakeTM(device_id="mac-b")
        storage.kv_set("token", "A", tool_manager=tm_a)
        storage.kv_set("token", "B", tool_manager=tm_b)
        assert storage.kv_get("token", tool_manager=tm_a) == "A"
        assert storage.kv_get("token", tool_manager=tm_b) == "B"
        assert storage.kv_delete("token", tool_manager=tm_a) is True
        assert storage.kv_get("token", tool_manager=tm_a) is None


# ════════════════════════════════════════════════════════════
# http：请求契约 + 流式生命周期
# ════════════════════════════════════════════════════════════

def _mock_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


class TestHttpContract:
    def _patch_client(self, monkeypatch, handler):
        client = _mock_client(handler)

        async def fake_client():
            return client

        monkeypatch.setattr(http, "_get_shared_client", fake_client)

    @pytest.mark.asyncio
    async def test_http_request_ok(self, plugin_perm, monkeypatch):
        self._patch_client(monkeypatch, lambda req: httpx.Response(200, text="hi"))
        resp, err = await http.http_request("GET", "http://example.com")
        assert err is None and resp.text == "hi"

    @pytest.mark.asyncio
    async def test_http_request_http_error_returned_not_raised(self, plugin_perm, monkeypatch):
        self._patch_client(monkeypatch, lambda req: httpx.Response(500, text="boom"))
        resp, err = await http.http_request("GET", "http://example.com")
        assert resp is None and err is not None

    @pytest.mark.asyncio
    async def test_http_get_json_bad_json(self, plugin_perm, monkeypatch):
        self._patch_client(monkeypatch, lambda req: httpx.Response(200, text="not-json"))
        data, err = await http.http_get_json("http://example.com")
        assert data is None and err is not None

    @pytest.mark.asyncio
    async def test_stream_lifecycle_and_cleanup(self, plugin_perm, monkeypatch):
        """回归：流读到 done/error 后 entry 必须立即清理，不再滞留到 TTL"""

        def handler(request):
            return httpx.Response(200, text="data: a\n\ndata: b\n\n")

        self._patch_client(monkeypatch, handler)
        sid, err = await http.http_stream_open("GET", "http://example.com/sse")
        assert err is None and sid
        lines = []
        while True:
            line, e = await http.http_stream_read(sid)
            if e or (line is None and e is None and sid not in http._http_streams):
                break
            if line is not None:
                lines.append(line)
        assert "data: a" in lines and "data: b" in lines
        # 读完后 entry 应已被清理
        assert sid not in http._http_streams

    @pytest.mark.asyncio
    async def test_stream_unknown_id(self, plugin_perm):
        line, err = await http.http_stream_read("nonexistent")
        assert line is None and err is not None
        await http.http_stream_close("nonexistent")  # 不抛异常


# ════════════════════════════════════════════════════════════
# ws：会话生命周期
# ════════════════════════════════════════════════════════════

class FakeWS:
    def __init__(self):
        self.sent = []
        self.closed = False

    async def send(self, data):
        self.sent.append(data)

    async def recv(self):
        await asyncio.sleep(10)  # 供超时测试
        return ""

    async def close(self):
        self.closed = True


class TestWsContract:
    @pytest.mark.asyncio
    async def test_connect_send_recv_close(self, plugin_perm, monkeypatch):
        fake = FakeWS()

        async def fake_connect(url, **kw):
            return fake

        monkeypatch.setattr(ws.websockets, "connect", fake_connect)
        sid = await ws.ws_connect("ws://example.com")
        await ws.ws_send(sid, b"hello")
        assert fake.sent == [b"hello"]
        # recv 超时返回 None
        assert await ws.ws_recv(sid, timeout=0.02) is None
        await ws.ws_close(sid)
        assert fake.closed and sid not in ws._sessions

    @pytest.mark.asyncio
    async def test_unknown_session_raises(self, plugin_perm):
        with pytest.raises(RuntimeError):
            await ws.ws_send("nope", b"x")
        with pytest.raises(RuntimeError):
            await ws.ws_recv("nope")

    @pytest.mark.asyncio
    async def test_recv_text_encoded_as_bytes(self, plugin_perm, monkeypatch):
        fake = FakeWS()

        async def fake_connect(url, **kw):
            return fake

        async def recv_text():
            return "text-msg"

        fake.recv = recv_text
        monkeypatch.setattr(ws.websockets, "connect", fake_connect)
        sid = await ws.ws_connect("ws://example.com")
        data = await ws.ws_recv(sid)
        assert data == b"text-msg"


# ════════════════════════════════════════════════════════════
# billing / services / music
# ════════════════════════════════════════════════════════════

class TestBilling:
    def test_add_llm_passthrough(self, plugin_perm):
        calls = []

        class B:
            def add_llm(self, **kw):
                calls.append(kw)

        tm = FakeTM()
        tm.billing = B()
        billing.add_llm(100, 50, 10, tool_manager=tm)
        assert calls == [{"output_tokens": 50, "input_tokens": 100, "cache_hit_tokens": 10}]

    def test_no_billing_silent(self, plugin_perm):
        billing.add_llm(1, 1, tool_manager=FakeTM())  # 无 billing 属性：静默
        billing.add_llm(1, 1, tool_manager=None)

    def test_add_tts_and_asr(self, plugin_perm):
        calls = []

        class B:
            def add_tts(self, n):
                calls.append(("tts", n))

            def add_asr(self, n):
                calls.append(("asr", n))

        tm = FakeTM()
        tm.billing = B()
        billing.add_tts(120, tool_manager=tm)
        billing.add_asr(1.5, tool_manager=tm)
        assert calls == [("tts", 120), ("asr", 1.5)]


class TestServices:
    @pytest.mark.asyncio
    async def test_llm_generate_builds_messages(self, plugin_perm, monkeypatch):
        captured = {}

        async def fake_llm_chat(messages, system_prompt=None, tool_manager=None):
            captured["messages"] = messages
            return "reply"

        monkeypatch.setattr(services, "llm_chat", fake_llm_chat)
        out = await services.llm_generate("hi", system_prompt="sys")
        assert out == "reply"
        assert captured["messages"][0] == {"role": "system", "content": "sys"}
        assert captured["messages"][1] == {"role": "user", "content": "hi"}

    def test_plugin_log(self, plugin_perm, monkeypatch):
        from src.infrastructure import plugin_log_store
        got = {}
        monkeypatch.setattr(plugin_log_store, "add_log",
                            lambda pid, level, msg: got.update(pid=pid, level=level, msg=msg))
        services.plugin_log("hello", level="warn")
        assert got == {"pid": "audit_plugin", "level": "warn", "msg": "hello"}


class TestMusicLyrics:
    @pytest.mark.asyncio
    async def test_fetch_lyrics_parses_lrc(self, plugin_perm, monkeypatch):
        lrc = "[00:01.50]第一行\n[00:03]第二行\n[00:10.25]第三行\n垃圾行"

        class Resp:
            text = lrc

        async def fake_request(method, url, **kw):
            return Resp(), None

        monkeypatch.setattr(music, "http_request", fake_request)
        lines = await music._fetch_lyrics_sdk("http://x/a.lrc")
        assert [l["time"] for l in lines] == [1500, 3000, 10250]
        assert lines[0]["text"] == "第一行"

    @pytest.mark.asyncio
    async def test_play_music_url_no_device(self, plugin_perm, monkeypatch):
        from src.infrastructure import device_api
        monkeypatch.setattr(device_api, "get_device_registry", lambda: None)
        ret = await music.play_music_url("http://x/a.mp3")
        assert ret == "设备注册表不可用"
