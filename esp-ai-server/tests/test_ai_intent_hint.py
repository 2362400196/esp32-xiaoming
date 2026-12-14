"""过渡语 AI 判断层测试。

背景（2026-12-05 08:00 生产实测）：
  过渡语原本只靠关键词表预判（_looks_like_build_request/_looks_like_app_edit），
  用户说"那个赛车游戏那个敌方的车辆是凭空出来的"——一个动词都不含，
  关键词全漏 → 过渡语没响 → 模型第 2 轮思考 38 秒，用户干等。

  但模型第 1 轮就主动调了 read_app_guide + list_my_apps——tool_calls 本身
  就是 AI 对意图的判断。适配层现在拿这个信号兜底：本轮工具调用里出现
  应用工厂的任何工具且还没说过过渡语，就立刻 yield 一句，不再依赖关键词。

覆盖：
- 关键词全漏的说法，模型调应用工厂工具 → 补播过渡语
- 模型调的是无关工具（天气等）→ 不补播
- 关键词层已说过过渡语 → AI 层不重复说
"""
import json

import src.interfaces.service_plugin_adapter as spa


class FakeTM:
    plugin_configs = {}

    def get_all_tools_schema(self):
        return [{
            "type": "function",
            "function": {"name": "x", "parameters": {"type": "object", "properties": {}}},
        }]

    async def call_tool(self, name, args):
        return "ok"


def _install_mocks(monkeypatch, start_payloads, get_next_seq):
    start_payloads = iter(start_payloads)
    get_next_seq = iter(get_next_seq)

    async def fake_call(plugin_name, tool_suffix, args, tool_manager=None):
        if tool_suffix == "start_chat":
            return json.dumps(next(start_payloads))
        if tool_suffix == "get_next":
            return next(get_next_seq)
        return json.dumps({})

    monkeypatch.setattr(spa, "_call_plugin_tool", fake_call)
    monkeypatch.setattr(spa, "get_service_plugin", lambda *a, **k: "llm_openai")


async def _collect(messages, config=None):
    out = []
    async for tok in spa.call_llm_chat(messages, config or {"api_key": "k"}, FakeTM()):
        out.append(tok)
    return out


def _tc_chunk(*names):
    return json.dumps({
        "token": "", "done": True, "error": None,
        "tool_calls": [
            {"id": f"call_{i}", "function_name": n, "arguments": "{}", "index": i}
            for i, n in enumerate(names)
        ],
        "usage": {},
    })


def _final_chunk(text):
    return json.dumps({"token": text, "done": True, "error": None,
                       "tool_calls": [], "usage": {}})


HINT = "好，稍等一下，我马上弄。"


class TestAIIntentHint:
    async def test_keyword_miss_but_ai_tools_hit(self, monkeypatch):
        """关键词全漏的说法 + 模型调了 read_app_guide/list_my_apps → 必须补播。"""
        # 生产漏判原句：不含任何 _BUILD_VERBS/_EDIT_HINTS 动词
        user_text = "那个赛车游戏那个敌方的车辆是凭空出来的"
        _install_mocks(
            monkeypatch,
            [{"chat_id": "c1"}, {"chat_id": "c2"}],
            [_tc_chunk("read_app_guide", "list_my_apps"), _final_chunk("改好了")],
        )
        out = await _collect([
            {"role": "user", "content": user_text},
        ])
        assert out.count(HINT) == 1
        # 过渡语应在最终回复之前
        assert out.index(HINT) < out.index("改好了")

    async def test_unrelated_tools_no_hint(self, monkeypatch):
        """模型调的是与应用工厂无关的工具 → 不补播客套话。"""
        _install_mocks(
            monkeypatch,
            [{"chat_id": "c1"}, {"chat_id": "c2"}],
            [_tc_chunk("get_weather"), _final_chunk("今天晴")],
        )
        out = await _collect([
            {"role": "user", "content": "今天天气怎么样"},
        ])
        assert HINT not in out
        assert "今天晴" in out

    async def test_keyword_path_spoken_no_duplicate(self, monkeypatch):
        """关键词层已命中并说过过渡语 → AI 层不能再来一句。"""
        _install_mocks(
            monkeypatch,
            [{"chat_id": "c1"}, {"chat_id": "c2"}],
            [_tc_chunk("read_app_guide"), _final_chunk("做完了")],
        )
        out = await _collect([
            {"role": "user", "content": "帮我写个贪吃蛇游戏"},
        ])
        # 关键词层的话术是"我马上给你做"，AI 层是"我马上弄"，加起来最多 1 句
        hints = [t for t in out if t in (HINT, "好，稍等一下，我马上给你做。")]
        assert len(hints) == 1


class TestAgentModeNoHint:
    """Agent 模式下派发是秒回的，过渡语会与派发确认话术重复 → 整类不播。

    用户实际反馈（2026-12-13）：每次派任务都先听到一句一模一样的
    "好的，我马上给你做"，紧接着又是"已经交给 XX 了"，听着像硬编码。
    """

    async def test_agent_mode_skips_keyword_hint(self, monkeypatch):
        """Agent 模式：关键词命中（"帮我写个贪吃蛇游戏"）也不再提前开口"""
        _install_mocks(
            monkeypatch,
            [{"chat_id": "c1"}, {"chat_id": "c2"}],
            [_tc_chunk("list_my_apps"), _final_chunk("已经交给 Lua 应用 Agent 了")],
        )
        out = await _collect([{"role": "user", "content": "帮我写个贪吃蛇游戏"}],
                             config={"api_key": "k", "agent_mode": "1"})
        assert "好，稍等一下，我马上给你做。" not in out
        assert "好，稍等一下，我马上弄。" not in out

    async def test_agent_mode_skips_ai_intent_hint(self, monkeypatch):
        """Agent 模式：模型调了应用工厂工具也只说正事"""
        _install_mocks(
            monkeypatch,
            [{"chat_id": "c1"}, {"chat_id": "c2"}],
            [_tc_chunk("read_app_guide", "list_my_apps"), _final_chunk("改好了")],
        )
        out = await _collect(
            [{"role": "user", "content": "那个赛车游戏敌方的车是凭空出来的"}],
            config={"api_key": "k", "agent_mode": "1"})
        assert HINT not in out
        assert "改好了" in out

    async def test_non_agent_mode_still_speaks(self, monkeypatch):
        """非 Agent 模式（同步直调会阻塞 20s）仍需提前安抚——别把守卫写过头"""
        _install_mocks(
            monkeypatch,
            [{"chat_id": "c1"}, {"chat_id": "c2"}],
            [_tc_chunk("make_app"), _final_chunk("做好了")],
        )
        out = await _collect([{"role": "user", "content": "帮我写个贪吃蛇游戏"}],
                             config={"api_key": "k", "agent_mode": "0"})
        assert "好，稍等一下，我马上给你做。" in out


class TestBuildRequestQuestionGuard:
    """问句不能被当成"现场做个应用"（否则先播硬编码再答无关问题）"""

    def test_question_sentences_not_build_request(self):
        from src.interfaces.service_plugin_adapter import _looks_like_build_request
        for q in ("你会做游戏吗", "你做过游戏吗", "你写过天气应用吗",
                  "这个游戏怎么玩", "你知道怎么做番茄钟吗", "能做个自我介绍吗",
                  "写代码难吗", "帮我推荐个好玩的游戏"):
            assert not _looks_like_build_request(q), q

    def test_real_requests_still_pass(self):
        from src.interfaces.service_plugin_adapter import _looks_like_build_request
        for t in ("你帮我写一个大鱼吃小鱼的游戏", "做个计算器", "给我整一个贪吃蛇",
                  "写个天气应用"):
            assert _looks_like_build_request(t), t


class TestNudgeWording:
    """静默补播要区分「模型在思考」和「工具在跑」"""

    def test_plain_question_gets_thinking_hint(self, monkeypatch):
        import asyncio

        import src.interfaces.service_plugin_adapter as spa

        # 让"静默时间"瞬间超过 12 秒
        real_monotonic = spa.time.monotonic
        state = {"t": 0.0}

        def fake_monotonic():
            state["t"] += 13.0
            return state["t"]

        monkeypatch.setattr(spa.time, "monotonic", fake_monotonic)
        try:
            seq = iter([json.dumps({"token": "今天晴", "done": True, "error": None,
                                    "tool_calls": [], "usage": {}})])
            start = iter([{"chat_id": "c1"}])

            async def fake_call(plugin_name, tool_suffix, args, tool_manager=None):
                if tool_suffix == "start_chat":
                    return json.dumps(next(start))
                if tool_suffix == "get_next":
                    return next(seq)
                return json.dumps({})

            monkeypatch.setattr(spa, "_call_plugin_tool", fake_call)
            monkeypatch.setattr(spa, "get_service_plugin", lambda *a, **k: "llm_openai")

            async def run():
                out = []
                async for tok in spa.call_llm_chat(
                        [{"role": "user", "content": "今天天气怎么样"}],
                        {"api_key": "k"}, FakeTM()):
                    out.append(tok)
                return out

            out = asyncio.run(run())
        finally:
            monkeypatch.setattr(spa.time, "monotonic", real_monotonic)

        assert "让我想一想。" in out
        assert "还在写，稍等一下。" not in out
