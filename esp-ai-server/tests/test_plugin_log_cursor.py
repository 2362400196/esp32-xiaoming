"""插件日志「本次窗口」游标（seq / since_seq）测试。

背景：编辑器右侧运行日志曾经把历史所有运行的日志都刷出来。
现在每条日志带全局单调 seq，前端首次拉取只取游标做基线、丢弃历史，
之后只增量拉基线之后的新日志 —— 页面重开即归零。
"""

import pytest

from src.infrastructure import plugin_log_store as store


@pytest.fixture(autouse=True)
def clean_store(tmp_path):
    """每个用例用独立的 state_dir + 清空内存缓冲。"""
    with store._lock:
        store._logs.clear()
        store._seq = 0
    store.set_state_dir(str(tmp_path / "state"))
    yield
    with store._lock:
        store._logs.clear()
        store._seq = 0
    store.set_state_dir("")


def test_seq_is_monotonic():
    store.add_log("p1", "info", "a")
    store.add_log("p1", "info", "b")
    store.add_log("p2", "info", "c")

    p1 = store.get_logs("p1", limit=10)
    assert [e["message"] for e in p1] == ["b", "a"]          # 最新在前
    assert p1[0]["seq"] > p1[1]["seq"]
    assert store.get_logs("p2", limit=10)[0]["message"] == "c"


def test_session_baseline_hides_history():
    store.add_log("p1", "error", "很久以前的错误")
    base = store.cursor()                                     # 打开窗口 → 记基线
    assert store.get_logs("p1", limit=10, since_seq=base) == []

    store.add_log("p1", "info", "本次窗口的新日志")
    entries = store.get_logs("p1", limit=10, since_seq=base)
    assert [e["message"] for e in entries] == ["本次窗口的新日志"]

    # 不带 since_seq 时仍可看到全部历史（「全部历史」模式）
    assert len(store.get_logs("p1", limit=10)) == 2


def test_get_logs_with_cursor_is_atomic():
    store.add_log("p1", "info", "a")
    entries, cur = store.get_logs_with_cursor("p1", limit=10, since_seq=0)
    assert len(entries) == 1
    assert cur >= entries[0]["seq"]        # 游标不会落后于已返回的条目

    # 之后写入的日志 seq 一定大于刚拿到的游标 —— 切窗时不会漏条
    store.add_log("p1", "info", "b")
    later = store.get_logs("p1", limit=10, since_seq=cur)
    assert [e["message"] for e in later] == ["b"]


def test_level_filter_with_since_seq():
    store.add_log("p1", "info", "i1")
    base = store.cursor()
    store.add_log("p1", "error", "e1")
    store.add_log("p1", "info", "i2")

    assert [e["message"] for e in store.get_logs("p1", limit=10, since_seq=base)] == ["i2", "e1"]
    assert [e["message"] for e in store.get_logs("p1", limit=10, level="error", since_seq=base)] == ["e1"]


def test_limit_keeps_newest_after_baseline():
    base = store.cursor()
    for i in range(10):
        store.add_log("p1", "info", f"m{i}")
    capped = store.get_logs("p1", limit=3, since_seq=base)
    assert [e["message"] for e in capped] == ["m9", "m8", "m7"]


def test_history_from_file_has_zero_seq(tmp_path):
    log_dir = tmp_path / "state" / "p1"
    log_dir.mkdir(parents=True)
    (log_dir / "plugin.log").write_text(
        "[2026-12-09T10:00:00] [INFO] 重启前的日志\n", encoding="utf-8"
    )
    assert store.load_all_from_file("p1") == 1

    # 历史条目 seq=0 → 任何会话基线都能把它们过滤掉
    assert store.get_logs("p1", limit=10, since_seq=0) == []
    # 「全部历史」模式仍能看到
    assert store.get_logs("p1", limit=10)[0]["message"] == "重启前的日志"


def test_clear_logs_removes_memory_and_file():
    store.add_log("p1", "info", "a")
    log_path = store._state_dir + "/p1/plugin.log"
    assert __import__("os").path.isfile(log_path)

    assert store.clear_logs("p1") == 1
    assert store.get_logs("p1", limit=10) == []
    assert not __import__("os").path.isfile(log_path)   # 否则重启后历史会「复活」

    # 清空后游标继续单调，新日志照样游标之后
    base = store.cursor()
    store.add_log("p1", "info", "b")
    assert [e["message"] for e in store.get_logs("p1", limit=10, since_seq=base)] == ["b"]


async def test_route_returns_cursor_and_respects_since_seq():
    """GET /api/v1/plugins/{name}/logs 必须返回 seq，并按 since_seq 增量过滤。"""
    from src.infrastructure.routes.plugins import get_plugin_logs

    store.add_log("p1", "info", "old")
    r1 = await get_plugin_logs("p1", limit=100, level=None, since_seq=None, _admin=None)
    assert r1["code"] == 0
    assert r1["seq"] == store.cursor()
    base = r1["seq"]

    store.add_log("p1", "info", "new")
    r2 = await get_plugin_logs("p1", limit=100, level=None, since_seq=base, _admin=None)
    assert [e["message"] for e in r2["data"]] == ["new"]

