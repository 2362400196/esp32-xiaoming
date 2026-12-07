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


async def _collect(messages):
    out = []
    async for tok in spa.call_llm_chat(messages, {"api_key": "k"}, FakeTM()):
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
