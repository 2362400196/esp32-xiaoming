"""Agent 耗时任务派发与完成通知测试（阶段 2/3）"""
import asyncio

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from src.use_cases.agent_tasks import (
    AgentTask,
    LONG_TASK_AGENTS,
    dispatch_long_task,
    get_task,
    list_tasks,
    _run_long_task,
    _notify_done,
)


def _make_tool_manager(channel=None, fsm=None, device_id="bound_dev1"):
    tm = MagicMock()
    tm.channel = channel
    tm.fsm = fsm
    tm.device_id = device_id
    tm.call_tool = AsyncMock(return_value="安装完成")
    return tm


@pytest.fixture(autouse=True)
def _clean_registry():
    """每条测试前后清空任务注册表，避免互相污染"""
    from src.use_cases import agent_tasks
    agent_tasks._tasks.clear()
    yield
    agent_tasks._tasks.clear()


class TestDispatch:
    @pytest.mark.asyncio
    async def test_dispatch_returns_confirmation_and_starts_background(self):
        """派发立即返回确认文本，工具在后台执行"""
        tm = _make_tool_manager()
        result = await dispatch_long_task(tm, "make_app", {"name": "大鱼吃小鱼", "code": "..."})
        assert "Lua 应用 Agent" in result
        assert "不要等待" in result or "不要轮询" in result
        # 后台任务还没跑完时注册表里已有记录
        tasks = list_tasks()
        assert len(tasks) == 1
        assert tasks[0].tool_name == "make_app"
        assert tasks[0].status == "running"
        # 等后台执行完成
        await asyncio.sleep(0.05)
        assert tasks[0].status == "done"

    @pytest.mark.asyncio
    async def test_dispatch_sends_device_status(self):
        """派发时向设备推送屏显状态"""
        ch = MagicMock()
        ch.send_json = AsyncMock()
        tm = _make_tool_manager(channel=ch)
        await dispatch_long_task(tm, "install_games", {})
        ch.send_json.assert_awaited()
        payload = ch.send_json.await_args.args[0]
        assert payload["command_id"] == "on_tool_status"
        assert "游戏 Agent" in payload["data"]

    @pytest.mark.asyncio
    async def test_dispatch_unknown_tool_uses_generic_agent_name(self):
        tm = _make_tool_manager()
        result = await dispatch_long_task(tm, "custom_tool", {})
        assert "Agent" in result

    @pytest.mark.asyncio
    async def test_dispatch_keeps_registry_bounded(self):
        """注册表最多保留 50 条"""
        tm = _make_tool_manager()
        for _ in range(55):
            await dispatch_long_task(tm, "make_app", {})
            await asyncio.sleep(0.01)
        from src.use_cases import agent_tasks
        assert len(agent_tasks._tasks) <= 50


class TestRunAndNotify:
    @pytest.mark.asyncio
    async def test_run_success_marks_done(self):
        """轻量派发的 make_app（无 code）→ 后台生成 → 调用工具 → done"""
        tm = _make_tool_manager()
        task = AgentTask(task_id="t1", tool_name="make_app", agent_name="Lua 应用 Agent",
                         device_id="bound_dev1",
                         arguments={"name": "测试应用", "description": "显示一个数字"})
        with patch("src.use_cases.agent_tasks._generate_lua_code",
                   new=AsyncMock(return_value="print('hi')")):
            await _run_long_task(tm, task)
        assert task.status == "done"
        assert "安装完成" in task.summary
        # 后台生成的结果要真的传给工具（不能把空 code 塞进去）
        assert tm.call_tool.await_args.args[1]["code"] == "print('hi')"

    @pytest.mark.asyncio
    async def test_run_failure_marks_failed(self):
        tm = _make_tool_manager()
        tm.call_tool = AsyncMock(return_value="工具 make_app 调用超时")
        task = AgentTask(task_id="t2", tool_name="make_app", agent_name="Lua 应用 Agent",
                         device_id="bound_dev1", arguments={})
        with patch("src.use_cases.agent_tasks._generate_lua_code",
                   new=AsyncMock(return_value="print('hi')")):
            await _run_long_task(tm, task)
        assert task.status == "failed"

    @pytest.mark.asyncio
    async def test_run_exception_marks_failed(self):
        tm = _make_tool_manager()
        tm.call_tool = AsyncMock(side_effect=RuntimeError("boom"))
        task = AgentTask(task_id="t3", tool_name="make_app", agent_name="Lua 应用 Agent",
                         device_id="bound_dev1", arguments={})
        with patch("src.use_cases.agent_tasks._generate_lua_code",
                   new=AsyncMock(return_value="print('hi')")):
            await _run_long_task(tm, task)
        assert task.status == "failed"
        assert "boom" in task.summary

    @pytest.mark.asyncio
    async def test_run_tool_error_text_marks_failed(self):
        """call_tool 兜底文案（"工具执行异常"/"未找到工具"）不能当成功播给用户"""
        tm = _make_tool_manager()
        tm.call_tool = AsyncMock(return_value="工具执行异常: unexpected keyword argument")
        task = AgentTask(task_id="t4b", tool_name="make_app", agent_name="Lua 应用 Agent",
                         device_id="bound_dev1", arguments={})
        with patch("src.use_cases.agent_tasks._generate_lua_code",
                   new=AsyncMock(return_value="print('hi')")):
            await _run_long_task(tm, task)
        assert task.status == "failed"

    @pytest.mark.asyncio
    async def test_notify_done_speaks_when_idle(self):
        """设备空闲 → 清屏显 + speak_direct 播报"""
        from src.domain.entities import SessionState
        ch = MagicMock()
        ch.connected = True
        ch.send_json = AsyncMock()
        fsm = MagicMock()
        fsm.get.return_value = SessionState.IDLE
        device = {"channel": ch, "fsm": fsm, "session": None, "user_config": None}
        speaker = MagicMock()
        speaker.speak_direct = AsyncMock(return_value=True)

        task = AgentTask(task_id="t4", tool_name="make_app", agent_name="Lua 应用 Agent",
                         device_id="bound_dev1", arguments={})
        task.status = "done"
        task.summary = "应用已安装"

        with patch("src.infrastructure.web.get_app", return_value=MagicMock(state=MagicMock(speaker=speaker))), \
             patch("src.infrastructure.web.get_device_registry", return_value=MagicMock(resolve=lambda k: device)):
            await _notify_done(task)

        # 先清屏显
        payloads = [c.args[0] for c in ch.send_json.await_args_list]
        assert payloads[0]["command_id"] == "on_tool_status" and payloads[0]["data"] == ""
        # 再播报
        speaker.speak_direct.assert_awaited_once()
        spoken = speaker.speak_direct.await_args.args[3]
        assert "Lua 应用 Agent" in spoken and "应用已安装" in spoken

    @pytest.mark.asyncio
    async def test_notify_busy_falls_back_to_display(self):
        """设备一直忙（等不到空闲）→ 不抢音频流，降级屏显"""
        from src.domain.entities import SessionState
        ch = MagicMock()
        ch.connected = True
        ch.send_json = AsyncMock()
        fsm = MagicMock()
        fsm.get.return_value = SessionState.TTS  # 一直不回到 IDLE
        device = {"channel": ch, "fsm": fsm, "session": None, "user_config": None}
        speaker = MagicMock()
        speaker.speak_direct = AsyncMock(return_value=True)

        task = AgentTask(task_id="t5", tool_name="install_games", agent_name="游戏 Agent",
                         device_id="bound_dev1", arguments={})
        task.status = "done"
        task.summary = "游戏已装好"

        with patch("src.use_cases.agent_tasks.NOTIFY_IDLE_WAIT", 0.05), \
             patch("src.infrastructure.web.get_app", return_value=MagicMock(state=MagicMock(speaker=speaker))), \
             patch("src.infrastructure.web.get_device_registry", return_value=MagicMock(resolve=lambda k: device)):
            await _notify_done(task)

        speaker.speak_direct.assert_not_awaited()
        payloads = [c.args[0] for c in ch.send_json.await_args_list]
        assert any(p["command_id"] == "on_tool_status" and "任务完成" in p["data"] for p in payloads)

    @pytest.mark.asyncio
    async def test_notify_waits_for_idle_then_speaks(self):
        """快速任务的真实场景：完成时设备还在说“做好通知你”，等它说完再播

        现场事故（2026-12-13 14:47）：五子棋任务 7 秒就装完，FSM 处在 TTS，
        旧逻辑一次判定为忙 → 只屏显。用户耳朵里什么都没听到。
        """
        from src.domain.entities import SessionState
        ch = MagicMock()
        ch.connected = True
        ch.send_json = AsyncMock()
        # 前几次是 TTS，之后回到 IDLE（设备把回复播完了）
        seq = [SessionState.TTS, SessionState.TTS, SessionState.IDLE]
        fsm = MagicMock()
        fsm.get.side_effect = lambda: seq.pop(0) if len(seq) > 1 else seq[0]
        device = {"channel": ch, "fsm": fsm, "session": None, "user_config": None}
        speaker = MagicMock()
        speaker.speak_direct = AsyncMock(return_value=True)

        task = AgentTask(task_id="t5b", tool_name="install_games", agent_name="游戏 Agent",
                         device_id="bound_dev1", arguments={})
        task.status = "done"
        task.summary = "已安装并校验通过 1 个应用：五子棋"

        with patch("src.use_cases.agent_tasks.NOTIFY_IDLE_WAIT", 2.0), \
             patch("src.infrastructure.web.get_app", return_value=MagicMock(state=MagicMock(speaker=speaker))), \
             patch("src.infrastructure.web.get_device_registry", return_value=MagicMock(resolve=lambda k: device)):
            await _notify_done(task)

        speaker.speak_direct.assert_awaited_once()
        assert "五子棋" in speaker.speak_direct.await_args.args[3]

    def test_speech_text_truncates_long_summary(self):
        """全量安装的 20 个 id 不能一字不差念出来"""
        from src.use_cases.agent_tasks import SPEECH_TEXT_LIMIT, _speech_text
        long = "你交给游戏 Agent的任务完成了。已安装并校验通过 20 个应用：" + "、".join(
            f"app{i}" for i in range(30))
        out = _speech_text(long)
        assert len(out) <= SPEECH_TEXT_LIMIT + 10
        assert out.endswith("……细节在图上看吧。")
        assert _speech_text("短句") == "短句"

    @pytest.mark.asyncio
    async def test_notify_device_offline_keeps_result(self):
        """设备离线 → 不崩，结果留存注册表"""
        from src.use_cases import agent_tasks
        task = AgentTask(task_id="t6", tool_name="make_app", agent_name="Lua 应用 Agent",
                         device_id="bound_dev1", arguments={})
        task.status = "done"
        task.summary = "x"
        agent_tasks._tasks[task.task_id] = task
        with patch("src.infrastructure.web.get_app", return_value=MagicMock(state=MagicMock(speaker=None))), \
             patch("src.infrastructure.web.get_device_registry", return_value=MagicMock(resolve=lambda k: None)):
            await _notify_done(task)  # 不应抛异常
        assert get_task("t6") is task


class TestGatewayDispatchHook:
    """网关派发钩子集成测试在 test_llm_gateways.py::TestAgentDispatch（patched_llm 夹具在该文件）"""


class TestAgentModeSwitch:
    """设备级 Agent 开关：DB → DeviceConfig → 会话网关"""

    def test_device_config_carries_agent_mode(self):
        """设备配置实体携带 agent_mode 字段（DB 加载链路）"""
        from src.use_cases.device_config import DeviceConfig, load_devices
        cfg = DeviceConfig(device_id="d1", agent_mode="1")
        assert cfg.agent_mode == "1"
        cfg2 = DeviceConfig(device_id="d2")
        assert cfg2.agent_mode is None  # 未设置 → 网关回退服务端默认

    def test_device_api_field_map_includes_agent_mode(self):
        """设备配置保存路由支持 agent_mode 平面字段落库"""
        from src.infrastructure.device_api import _CONFIG_FIELD_MAP
        assert _CONFIG_FIELD_MAP.get("agent_mode") == ["agent_mode"]

    def test_gateway_device_override_on(self):
        """设备开关 '1' → 网关 Agent 模式开启（优先于服务端默认关）"""
        from src.interfaces.llm_gateways import OpenAILLMGateway
        gw = OpenAILLMGateway(config={"api_key": "k", "agent_mode": "1"})
        assert gw.agent_mode is True
        assert gw._effective_agent_mode() is True

    def test_gateway_device_override_off(self):
        """设备开关 '0' → 网关 Agent 模式关闭（优先于服务端默认）"""
        from src.interfaces.llm_gateways import OpenAILLMGateway
        gw = OpenAILLMGateway(config={"api_key": "k", "agent_mode": "0"})
        assert gw.agent_mode is False

    def test_gateway_fallback_to_server_default(self):
        """设备未设置（None/缺省）→ 回退服务端 config 默认（关）"""
        from src.interfaces.llm_gateways import OpenAILLMGateway
        gw = OpenAILLMGateway(config={"api_key": "k", "agent_mode": None})
        assert gw.agent_mode is False
        gw2 = OpenAILLMGateway(config={"api_key": "k"})
        assert gw2.agent_mode is False

    def test_gateway_device_override_beats_prefilter(self):
        """设备开关开启时跳过工具文本预筛"""
        from src.interfaces.llm_gateways import OpenAILLMGateway
        tm = MagicMock()
        tm.get_relevant_tools_schema = MagicMock(return_value=[{"relevant": 1}])
        tm.get_all_tools_schema.return_value = [{"all": 1}]
        gw = OpenAILLMGateway(config={"api_key": "k", "agent_mode": "1"}, tool_manager=tm)
        assert gw._get_relevant_tools_param("x") == [{"all": 1}]
        tm.get_relevant_tools_schema.assert_not_called()


class TestDispatchKeyStaticFallback:
    """注册表缓存未就绪时，内置派发键仍必须是派发入口。

    缓存为空（启动早期/DB 异常）时若返回 False，make_app 会静默退化成
    同步直调，重新撞上 15s 工具通道超时。
    """

    @pytest.fixture(autouse=True)
    def _clear_cache(self):
        from src.use_cases import agent_registry
        old = dict(agent_registry._agent_cache)
        agent_registry._agent_cache.clear()
        yield
        agent_registry._agent_cache.clear()
        agent_registry._agent_cache.update(old)

    def test_builtin_keys_dispatch_when_cache_empty(self):
        from src.use_cases.agent_registry import is_agent_dispatch_key
        assert is_agent_dispatch_key("make_app") is True
        assert is_agent_dispatch_key("install_games") is True
        assert is_agent_dispatch_key("install_ebooks") is True
        assert is_agent_dispatch_key("get_current_time") is False
        assert is_agent_dispatch_key("") is False

    def test_disabled_in_db_wins_over_static_fallback(self):
        """缓存非空时以 DB 启停状态为准（用户停用了就不派发）"""
        from src.use_cases import agent_registry as reg
        reg._agent_cache.update({"make_app": {"tool_name": "make_app", "enabled": True}})
        assert reg.is_agent_dispatch_key("make_app") is True
        assert reg.is_agent_dispatch_key("install_games") is False

    def test_light_schema_fallback_when_cache_empty(self):
        """缓存为空时 make_app 仍被替换成轻量派发 schema（不让 LLM 现写代码）"""
        from src.use_cases.agent_registry import rewrite_tool_schemas_for_agent
        heavy = {"type": "function", "function": {
            "name": "make_app",
            "parameters": {"type": "object", "properties": {"code": {"type": "string"}}},
        }}
        out = rewrite_tool_schemas_for_agent([heavy])
        assert len(out) == 1
        props = out[0]["function"]["parameters"]["properties"]
        assert "code" not in props
        assert "description" in props


class TestMakeLLMGatewayFallback:
    """后台 Agent 的 LLM 通道：有设备凭据就直连（避开插件会话共享），没 Key 才用插件"""

    def _tm(self, provider="deepseek", api_key="sk-test", base_url="https://api.deepseek.com/v1"):
        tm = MagicMock()
        tm.user_config = MagicMock()
        tm.user_config.llm_type = provider
        tm.user_config.get_llm_config = MagicMock(return_value={
            "api_key": api_key, "base_url": base_url, "model": "deepseek-chat",
        })
        return tm

    def test_falls_back_to_direct_gateway(self, monkeypatch):
        from src.use_cases import agent_tasks
        from src.interfaces import llm_gateways as lg

        monkeypatch.setattr(lg, "AsyncOpenAI", MagicMock())
        with patch("src.interfaces.plugin_gateways.create_plugin_llm_gateway", return_value=None):
            gw = agent_tasks._make_llm_gateway(self._tm())
        assert gw is not None
        assert type(gw).__name__ == "OpenAILLMGateway"
        assert gw.api_key == "sk-test"
        assert gw.model == "deepseek-chat"

    def test_no_plugin_no_key_raises(self):
        from src.use_cases import agent_tasks
        with patch("src.interfaces.plugin_gateways.create_plugin_llm_gateway", return_value=None), \
                pytest.raises(RuntimeError) as ei:
            agent_tasks._make_llm_gateway(self._tm(api_key=""))
        assert "API Key" in str(ei.value)

    def test_direct_preferred_over_plugin(self, monkeypatch):
        """有设备 Key → 直连。现场事故（2026-12-13 12:52）：后台复用插件
        会话，前台 session_end 后拿不到 chat → 'session not found'，
        插件进程被超时强杀，一次代码生成白烧 5 分钟。"""
        from src.use_cases import agent_tasks
        from src.interfaces import llm_gateways as lg

        monkeypatch.setattr(lg, "AsyncOpenAI", MagicMock())
        sentinel = MagicMock(name="plugin_gw")
        with patch("src.interfaces.plugin_gateways.create_plugin_llm_gateway", return_value=sentinel):
            gw = agent_tasks._make_llm_gateway(self._tm())
        assert gw is not sentinel
        assert type(gw).__name__ == "OpenAILLMGateway"

    def test_plugin_used_when_no_key(self):
        """没配 Key（如只装了服务插件）时回退插件网关"""
        from src.use_cases import agent_tasks
        sentinel = MagicMock(name="plugin_gw")
        with patch("src.interfaces.plugin_gateways.create_plugin_llm_gateway", return_value=sentinel):
            assert agent_tasks._make_llm_gateway(self._tm(api_key="")) is sentinel

    def test_non_openai_compat_provider_uses_plugin(self):
        """自定义插件协议（非 OpenAI 兼容）不直连，避免鉴权/字段不匹配"""
        from src.use_cases import agent_tasks
        sentinel = MagicMock(name="plugin_gw")
        with patch("src.interfaces.plugin_gateways.create_plugin_llm_gateway", return_value=sentinel):
            gw = agent_tasks._make_llm_gateway(self._tm(provider="some_vendor_sdk"))
        assert gw is sentinel


class TestFilterToolArgs:
    """轻量 schema 的字段名 ≠ 工具形参，多传一个就是 TypeError"""

    def test_drops_unknown_kwarg_for_builtin_tool(self):
        from src.use_cases.agent_tasks import _filter_tool_args
        from src.use_cases.tools_system import get_tool
        if get_tool("install_games") is None:
            pytest.skip("install_games 未注册")
        # description 现在是 install_games 的正式形参（按需求筛应用），不能裁；
        # 不存在的形参照旧丢掉，避免 TypeError
        out = _filter_tool_args("install_games", {"description": "装俄罗斯方块", "bogus": 1})
        assert out == {"description": "装俄罗斯方块"}

    def test_keeps_declared_kwargs(self):
        from src.use_cases.agent_tasks import _filter_tool_args
        from src.use_cases.tools_system import get_tool
        td = get_tool("make_app")
        if td is None:
            pytest.skip("make_app 未注册")
        args = {"name": "a", "description": "b", "code": "c", "bogus": "d"}
        out = _filter_tool_args("make_app", args)
        assert out == {"name": "a", "description": "b", "code": "c"}

    def test_unknown_tool_passes_through(self):
        from src.use_cases.agent_tasks import _filter_tool_args
        assert _filter_tool_args("not_a_tool", {"x": 1}) == {"x": 1}


class TestAgentRoutesAccess:
    """/api/v1/agents 是全服共享配置，必须管理员可写"""

    def test_all_routes_require_admin(self):
        from src.infrastructure.routes.agents import router
        from src.infrastructure.security_jwt import require_admin

        for route in router.routes:
            deps = [d.call for d in getattr(route, "dependencies", [])]
            for param in getattr(route.dependant, "dependencies", []):
                if param.call is not None:
                    deps.append(param.call)
            assert require_admin in deps, f"{route.path} ({route.methods}) 未挂 require_admin"

    def test_tasks_endpoint_registered(self):
        from src.infrastructure.routes.agents import router
        paths = {(r.path, tuple(sorted(getattr(r, "methods", set()) or []))) for r in router.routes}
        assert ("/api/v1/agents/tasks", ("GET",)) in paths

    def test_list_tasks_filters_by_device(self):
        from src.use_cases import agent_tasks
        agent_tasks._tasks.clear()
        agent_tasks._tasks["a"] = agent_tasks.AgentTask("a", "make_app", device_id="dev1")
        agent_tasks._tasks["b"] = agent_tasks.AgentTask("b", "make_app", device_id="dev2")
        agent_tasks._tasks["c"] = agent_tasks.AgentTask("c", "make_app", device_id="dev1")
        try:
            assert {t.task_id for t in agent_tasks.list_tasks("dev1")} == {"a", "c"}
            assert len(agent_tasks.list_tasks()) == 3
        finally:
            agent_tasks._tasks.clear()


class TestTaskPhase:
    """任务阶段：前端"它在干什么"的数据源（不能只有一个黑箱的"执行中"）"""

    @pytest.mark.asyncio
    async def test_dispatch_sets_initial_phase(self):
        tm = _make_tool_manager()
        await dispatch_long_task(tm, "make_app", {"name": "x", "description": "y"})
        from src.use_cases import agent_tasks
        task = next(iter(agent_tasks._tasks.values()))
        assert task.phase
        assert task.status == "running"

    @pytest.mark.asyncio
    async def test_generate_updates_phase_per_round(self):
        """生成过程中：写代码 → 校验失败 → 重新写，阶段要跟着走"""
        from src.use_cases import agent_tasks
        task = AgentTask(task_id="p1", tool_name="make_app", agent_name="Lua 应用 Agent")
        seen = []

        def fake_verify(code):
            seen.append(task.phase)  # 每轮校验时抓一次当前阶段
            return "语法错误"

        gw = MagicMock()
        gw.generate = AsyncMock(return_value="bad code")
        with patch("src.plugins.app_factory.lua_check.verify", fake_verify), \
                patch.object(agent_tasks, "MAX_CODE_FIX_ROUNDS", 2):
            with pytest.raises(RuntimeError):
                await agent_tasks._generate_with_gateway(
                    gw, {"name": "a", "description": "b"}, "", task=task)
        assert len(seen) == 2
        assert "首次生成" in seen[0]
        assert "第 2 轮" in seen[1]

    @pytest.mark.asyncio
    async def test_done_clears_phase(self):
        """完成后 phase 置空，前端改用 summary 展示，不再显示假进度"""
        tm = _make_tool_manager()
        task = AgentTask(task_id="p2", tool_name="install_games", agent_name="游戏 Agent",
                         device_id="bound_dev1")
        with patch("src.use_cases.agent_tasks._notify_done", AsyncMock()):
            await _run_long_task(tm, task)
        assert task.status in ("done", "failed")
        assert task.phase == ""


class TestGenerateNoNudges:
    """后台非对话生成不能混入"让我想一想"这类语音安抚话术"""

    @pytest.mark.asyncio
    async def test_plugin_generate_passes_nudges_false(self):
        from src.interfaces.plugin_gateways import PluginLLMGateway
        import src.interfaces.plugin_gateways as pg

        seen = {}

        async def fake_chat(messages, config, tool_manager=None, provider=None, **kw):
            seen.update(kw)
            yield "local lvgl = 1"

        gw = PluginLLMGateway(config={"api_key": "k"})
        with patch.object(pg, "call_llm_chat", fake_chat):
            out = await gw.generate([{"role": "user", "content": "写个应用"}])
        assert out == "local lvgl = 1"
        assert seen.get("nudges") is False


class TestAgentCommitRule:
    """Agent 模式 prompt 要明确"说到就要做到"，防止空口承诺不派发"""

    def test_rule_present_and_conditional(self):
        from src.use_cases.pipeline import core
        from pathlib import Path

        src = open(core.__file__, encoding="utf-8").read()
        assert "_agent_commit_rule" in src
        assert "已经在做了" in src
        # 必须挂在 _reply_style 之后、且受 Agent 模式判断保护
        runner_src = Path(core.__file__).with_name("runner.py").read_text(encoding="utf-8")
        assert "_is_agent_mode(llm)" in runner_src
        assert "_agent_commit_rule" in runner_src

    def test_is_agent_mode(self):
        from src.use_cases.pipeline.runner import _is_agent_mode
        from src.interfaces.llm_gateways import OpenAILLMGateway

        assert _is_agent_mode(OpenAILLMGateway(config={"api_key": "k", "agent_mode": "1"})) is True
        assert _is_agent_mode(OpenAILLMGateway(config={"api_key": "k", "agent_mode": "0"})) is False

        class Plug:
            config = {"agent_mode": "true"}

        assert _is_agent_mode(Plug()) is True
        assert _is_agent_mode(object()) is False  # 异常/未知对象 → 关闭


class TestNotifyPlaybackConfirmed:
    """播报要“真的播完”：session_end 静默期 + 播放确认 + 失败重试

    现场事故（2026-12-13 06:58，五子棋任务）：
      session_end 发出 0.17s 后就推播报，设备正在关麦/停喇叭/重启唤醒检测，
      只播出前几个字就断了，而且不回 client_out_audio_over——服务端还记
      “完成播报成功”，用户耳里只有半句。
    """

    def _device(self, ch, fsm, session):
        return {"channel": ch, "fsm": fsm, "session": session, "user_config": None}

    def _ch(self):
        ch = MagicMock()
        ch.connected = True
        ch.send_json = AsyncMock()
        return ch

    @pytest.mark.asyncio
    async def test_waits_settle_gap_after_session_end(self):
        """刚发过 session_end → 先等静默期，别在设备拆解时塞音频"""
        import time as _t
        from src.domain.entities import SessionState
        from src.use_cases import agent_tasks

        session = MagicMock()
        session._last_session_end_at = _t.time() - 0.1  # 0.1s 前刚结束会话
        slept = []

        async def fake_sleep(sec):
            slept.append(sec)

        speaker = MagicMock()
        speaker.speak_direct = AsyncMock(return_value=True)
        app = MagicMock()
        app.state.speaker = speaker
        task = AgentTask(task_id="s1", tool_name="install_games", agent_name="游戏 Agent",
                         device_id="bound_dev1")
        task.status, task.summary = "done", "已安装并校验通过 1 个应用：五子棋"

        with patch("src.infrastructure.web.get_app", return_value=app), \
                patch("src.infrastructure.web.get_device_registry",
                      return_value=MagicMock(
                          resolve=MagicMock(return_value=self._device(
                              self._ch(), MagicMock(**{"get.return_value": SessionState.IDLE}),
                              session)))), \
                patch.object(agent_tasks.asyncio, "sleep", fake_sleep):
            await agent_tasks._notify_done(task)

        # 至少要睡一段（静默期），而不是立刻开播
        assert slept and max(slept) > 2.0

    @pytest.mark.asyncio
    async def test_retry_once_when_playback_unconfirmed(self):
        """播放确认不到 → 重试一次；仍然不行 → 降级屏显"""
        from src.domain.entities import SessionState
        from src.use_cases import agent_tasks

        ch = self._ch()
        session = MagicMock()
        session._last_session_end_at = 0.0
        speaker = MagicMock()
        # 两次都没确认
        speaker.speak_direct = AsyncMock(return_value=False)
        app = MagicMock()
        app.state.speaker = speaker

        task = AgentTask(task_id="s2", tool_name="install_games", agent_name="游戏 Agent",
                         device_id="bound_dev1")
        task.status, task.summary = "done", "已安装并校验通过 1 个应用：五子棋"

        async def fake_sleep(sec):
            return None

        with patch("src.infrastructure.web.get_app", return_value=app), \
                patch("src.infrastructure.web.get_device_registry",
                      return_value=MagicMock(
                          resolve=MagicMock(return_value=self._device(
                              ch, MagicMock(**{"get.return_value": SessionState.IDLE}),
                              session)))), \
                patch.object(agent_tasks.asyncio, "sleep", fake_sleep):
            await agent_tasks._notify_done(task)

        assert speaker.speak_direct.await_count == 2
        # 最后留了屏显
        payloads = [c.args[0] for c in ch.send_json.await_args_list]
        assert any(p.get("command_id") == "on_tool_status"
                   and "任务完成" in str(p.get("data")) for p in payloads)

    @pytest.mark.asyncio
    async def test_no_retry_when_confirmed(self):
        """确认成功就只播一次"""
        from src.domain.entities import SessionState
        from src.use_cases import agent_tasks

        ch = self._ch()
        session = MagicMock()
        session._last_session_end_at = 0.0
        speaker = MagicMock()
        speaker.speak_direct = AsyncMock(return_value=True)
        app = MagicMock()
        app.state.speaker = speaker

        task = AgentTask(task_id="s3", tool_name="install_games", agent_name="游戏 Agent",
                         device_id="bound_dev1")
        task.status, task.summary = "done", "已安装并校验通过 1 个应用：五子棋"

        async def fake_sleep(sec):
            return None

        with patch("src.infrastructure.web.get_app", return_value=app), \
                patch("src.infrastructure.web.get_device_registry",
                      return_value=MagicMock(
                          resolve=MagicMock(return_value=self._device(
                              ch, MagicMock(**{"get.return_value": SessionState.IDLE}),
                              session)))), \
                patch.object(agent_tasks.asyncio, "sleep", fake_sleep):
            await agent_tasks._notify_done(task)

        assert speaker.speak_direct.await_count == 1
        assert speaker.speak_direct.await_args.kwargs.get("confirm_playback") is True


class TestSessionEndTimestamp:
    """session_end 要留时间戳，供后台播报判断静默期"""

    @pytest.mark.asyncio
    async def test_send_session_end_records_time(self):
        from src.use_cases.session import Session
        s = Session.__new__(Session)
        s.session_id = "t1"
        s.channel = MagicMock()
        s.channel.send_json = AsyncMock()
        s.channel.send_text = AsyncMock()
        s.cancel_event = MagicMock()
        s.runtime = MagicMock()
        s._pending_out_audio_over = True
        s._last_session_end_at = 0.0
        s.drain_asr = AsyncMock()
        s.fsm = MagicMock()
        s.fsm.set = AsyncMock()

        before = __import__("time").time()
        await Session.send_session_end(s)
        assert s._last_session_end_at >= before


class TestCodegenBudget:
    """思考型模型的 reasoning 与 content 共用 max_tokens。

    现场事故（2026-12-13 15:20，推箱子）：4 轮全是"生成内容为空"，每轮 54 秒，
    共 220 秒啥也没得到。根因：max_tokens=16384 被 reasoning 吃满
    （finish_reason=length, content 0 字），而代码把这当成"代码没过校验"去修，
    修的是不存在的代码。
    """

    def _gw(self, results):
        """results: [(content, finish_reason), ...] 依次返回"""
        gw = MagicMock()
        calls = []

        async def fake_ex(messages, **kwargs):
            calls.append(kwargs)
            content, fr = results[min(len(calls) - 1, len(results) - 1)]
            return {"content": content, "finish_reason": fr, "reasoning_tokens": 1234}

        gw.generate_ex = fake_ex
        gw.calls = calls
        return gw

    @pytest.mark.asyncio
    async def test_truncated_escalates_budget_not_fix_round(self):
        """截断 → 加预算原样重试，不算"修复轮"，也不喂"上一版代码"的错误提示"""
        from src.use_cases import agent_tasks
        good = "local lvgl = require('lvgl')\n-- ok"
        gw = self._gw([("", "length"), (good, "stop")])
        with patch("src.plugins.app_factory.lua_check.verify", lambda c: None):
            out = await agent_tasks._generate_with_gateway(gw, {"name": "a", "description": "b"}, "")
        assert out == good
        assert len(gw.calls) == 2
        assert gw.calls[1]["max_tokens"] > gw.calls[0]["max_tokens"]
        # 第二轮仍是原始 messages（没有掺入"上一版代码没过校验"）
        assert gw.calls[1]["no_thinking"] is True

    @pytest.mark.asyncio
    async def test_empty_reply_uses_empty_hint_not_fix_hint(self):
        """空回复（非截断）→ 提示"上次是空的"，不能拿不存在的代码去修"""
        from src.use_cases import agent_tasks
        gw = self._gw([("", "stop"), ("", "stop")])
        with patch.object(agent_tasks, "MAX_CODE_FIX_ROUNDS", 2), \
                patch("src.plugins.app_factory.lua_check.verify", lambda c: None):
            with pytest.raises(RuntimeError):
                await agent_tasks._generate_with_gateway(gw, {"name": "a", "description": "b"}, "")
        assert len(gw.calls) == 2

    @pytest.mark.asyncio
    async def test_codegen_requests_no_thinking(self):
        """代码生成必须请求关思考（否则 88 秒 vs 9 秒的差距）"""
        from src.use_cases import agent_tasks
        good = "local a = 1"
        gw = self._gw([(good, "stop")])
        with patch("src.plugins.app_factory.lua_check.verify", lambda c: None):
            await agent_tasks._generate_with_gateway(gw, {"name": "a", "description": "b"}, "")
        assert gw.calls[0]["no_thinking"] is True
        assert gw.calls[0]["max_tokens"] >= 32768

    @pytest.mark.asyncio
    async def test_plugin_gateway_without_generate_ex_still_works(self):
        """插件网关只有 generate()，没有 finish_reason 也不能崩"""
        from src.use_cases import agent_tasks
        gw = MagicMock()
        del gw.generate_ex  # 模拟旧网关：没有 generate_ex
        gw.generate = AsyncMock(return_value="local x = 1")
        with patch("src.plugins.app_factory.lua_check.verify", lambda c: None):
            out = await agent_tasks._generate_with_gateway(gw, {"name": "a", "description": "b"}, "")
        assert out == "local x = 1"
