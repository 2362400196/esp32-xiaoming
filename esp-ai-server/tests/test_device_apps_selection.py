"""install_games / install_ebooks 按需求筛应用：点名的装不到就明确失败。

现场事故（2026-12-13 14:29）：
  用户说"帮我做一个推箱子游戏"→ 模型派给 install_games → 商店里根本
  没有推箱子 → 工具不筛选、直接全量推送 20 个游戏 → 返回"已安装并校验
  通过 20 个应用" → 被判成功并播报。用户等了 67 秒，要的一个都没有。

锁住三条行为：
1. 点名且命中 → 只装命中的，不碰其他应用
2. 点名但商店没有 → 一个文件都不写，返回含"装不了"的拒绝文案（判失败）
3. 没点名 / 只说"游戏" → 全量（保持"安装游戏"的旧行为）
"""
from __future__ import annotations

import time
from unittest.mock import MagicMock

import pytest

from src.plugins.app_factory import device_apps as da


def _fake_apps() -> list[dict]:
    return [
        {"id": "gomoku", "manifest": {"title": "五子棋"}, "path": MagicMock()},
        {"id": "snake", "manifest": {"title": "转弯蛇"}, "path": MagicMock()},
        {"id": "flappy", "manifest": {"title": "像素小鸟"}, "path": MagicMock()},
    ]


class TestMatchApps:
    def test_by_title(self):
        assert [a["id"] for a in da._match_apps(_fake_apps(), "五子棋")] == ["gomoku"]

    def test_by_id(self):
        assert [a["id"] for a in da._match_apps(_fake_apps(), "装个 snake")] == ["snake"]

    def test_alias_greedy_snake(self):
        """"贪吃蛇"在商店里叫"转弯蛇"，靠别名兜住"""
        assert [a["id"] for a in da._match_apps(_fake_apps(), "装个贪吃蛇")] == ["snake"]

    def test_multiple_in_one_sentence(self):
        got = {a["id"] for a in da._match_apps(_fake_apps(), "贪吃蛇和五子棋")}
        assert got == {"gomoku", "snake"}

    def test_unknown_name_returns_empty(self):
        assert da._match_apps(_fake_apps(), "推箱子游戏（Sokoban），经典关卡式") == []

    @pytest.mark.parametrize("want", ["", "  ", "游戏", "全部游戏", "所有应用", "安装游戏"])
    def test_generic_means_all(self, want):
        assert len(da._match_apps(_fake_apps(), want)) == 3


class TestMissingReply:
    def test_lists_store_and_says_cannot_install(self):
        text = da._missing_want_reply("推箱子游戏（Sokoban），经典关卡式", _fake_apps())
        assert "装不了" in text
        assert "推箱子游戏" in text      # 只说前半段，不把整串需求念出来
        assert "五子棋" in text          # 带上店内清单，用户下一句能说对名字

    def test_counts_as_failure_for_agent_task(self):
        """拒绝文案必须命中 _FAIL_MARKS，否则会播报"任务完成了。装不了"。"""
        from src.use_cases.agent_tasks import _FAIL_MARKS
        text = da._missing_want_reply("推箱子", _fake_apps())
        assert any(m in text.lower() for m in _FAIL_MARKS)


class TestInstallGamesEndToEnd:
    @pytest.fixture()
    def pushed(self, monkeypatch):
        """把设备 I/O 换成内存桩，记录实际推送了哪些文件。"""
        apps = _fake_apps()
        for a in apps:
            a["path"].read_text.return_value = f"-- {a['id']}"
        monkeypatch.setattr(da, "_flat_apps", lambda: apps)
        monkeypatch.setattr(da, "_titles_lua", lambda: "return {}")

        # 商店目录里没有 _device/menu.lua 时不会推 menu；固定住这个前提
        class _NoMenuDir:
            def __truediv__(self, other):
                return self

            def is_file(self):
                return False

        monkeypatch.setattr(da, "APPS_DIR", _NoMenuDir())

        writes: list[str] = []

        async def fake_push_lua(tm, name, content):
            writes.append(name)
            return True

        monkeypatch.setattr(da, "_push_lua", fake_push_lua)

        async def fake_sd_sizes(tm, path=da.DEVICE_GAMES_DIR):
            # 返回空表：安装后的 sd_list 校验不在本测试的关注范围
            return {}

        monkeypatch.setattr(da, "_sd_sizes", fake_sd_sizes)

        async def no_wait(tm, max_wait):
            return

        monkeypatch.setattr(da, "_wait_device_idle", no_wait)
        return writes

    @pytest.mark.asyncio
    async def test_unknown_app_writes_nothing(self, pushed):
        """最关键的一条：点名不存在的应用，一个文件都不能写。"""
        out = await da.install_games(description="推箱子游戏（Sokoban）",
                                     tool_manager=MagicMock())
        assert "装不了" in out
        assert pushed == []

    @pytest.mark.asyncio
    async def test_named_app_pushes_only_that(self, pushed):
        out = await da.install_games(description="五子棋", tool_manager=MagicMock())
        assert "五子棋" in out
        assert "3 个应用" not in out          # 不能宣称装了全部
        assert pushed == ["gomoku", "titles"]  # titles 永远随装

    @pytest.mark.asyncio
    async def test_generic_request_pushes_all(self, pushed):
        out = await da.install_games(description="", tool_manager=MagicMock())
        assert "3 个应用" in out
        body = [n for n in pushed if n != "titles"]
        assert body == ["gomoku", "snake", "flappy"]


class TestWaitDeviceIdle:
    """批量推文件前让路：sd_write 和音频同一条 WS 通道"""

    @pytest.mark.asyncio
    async def test_returns_immediately_when_idle(self):
        tm = MagicMock()
        tm.fsm.is_busy.return_value = False
        t0 = time.monotonic()
        await da._wait_device_idle(tm, 5.0)
        assert time.monotonic() - t0 < 0.3

    @pytest.mark.asyncio
    async def test_gives_way_while_busy_then_continues(self):
        tm = MagicMock()
        tm.fsm.is_busy.side_effect = [True, True, False]
        t0 = time.monotonic()
        await da._wait_device_idle(tm, 5.0)
        dt = time.monotonic() - t0
        assert 0.3 <= dt < 1.5      # 让了两拍（0.2s × 2）后继续

    @pytest.mark.asyncio
    async def test_gives_up_after_max_wait(self):
        """用户一直在聊，任务也不能永远挂起"""
        tm = MagicMock()
        tm.fsm.is_busy.return_value = True
        t0 = time.monotonic()
        await da._wait_device_idle(tm, 0.5)
        assert 0.4 <= time.monotonic() - t0 < 2.0

    @pytest.mark.asyncio
    async def test_no_fsm_is_noop(self):
        tm = MagicMock(spec=[])   # 没有 fsm 属性
        t0 = time.monotonic()
        await da._wait_device_idle(tm, 5.0)
        assert time.monotonic() - t0 < 0.3
