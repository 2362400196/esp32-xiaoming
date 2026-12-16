"""插件日志共享存储：为内置插件和已安装插件提供统一的日志读写。

功能：
    - 内存环形缓冲（每插件最多 MAX_ENTRIES 条）
    - 可选文件持久化（data/plugins/state/<id>/plugin.log）
    - 供 API 层查询（routes/plugins.py 的 /logs 接口）
    - 供 SDK 的 plugin_log() 函数写入

内置插件通过 _plugin_helpers.plugin_log() 写入；
已安装插件通过 SDK RPC → adjudicator → plugin_log_store 写入。

游标（cursor）机制：
    每条日志带一个全局单调递增的 seq。查询时可传 since_seq，只返回
    seq > since_seq 的条目，并把当前游标（全局 seq）一起返回。
    前端在打开面板时先取一次游标作为基线，之后只拉基线之后的新日志，
    于是「窗口关掉再打开 = 日志归零」，历史日志不会一次次刷出来。
"""

from __future__ import annotations

import os
import re
import threading
from collections import deque
from datetime import datetime

MAX_ENTRIES = 500
# 文件日志滚动上限：超过就只保留最后这么多行，避免 plugin.log 无限增长
MAX_FILE_LINES = 2000

_lock = threading.Lock()
_logs: dict[str, deque[dict]] = {}
_state_dir: str = ""
_seq = 0  # 全局单调游标


def set_state_dir(path: str) -> None:
    global _state_dir
    _state_dir = path


def _get_deque(plugin_id: str) -> deque[dict]:
    if plugin_id not in _logs:
        _logs[plugin_id] = deque(maxlen=MAX_ENTRIES)
    return _logs[plugin_id]


def add_log(plugin_id: str, level: str, message: str) -> None:
    """添加一条插件日志。线程安全。"""
    global _seq
    with _lock:
        _seq += 1
        entry = {
            "seq": _seq,
            "time": datetime.now().isoformat(timespec="seconds"),
            "level": level,
            "message": message,
        }
        _get_deque(plugin_id).append(entry)
    _write_to_file(plugin_id, entry)


def cursor() -> int:
    """当前全局游标。之后写入的日志 seq 一定大于它。"""
    with _lock:
        return _seq


def get_logs(
    plugin_id: str,
    limit: int = 100,
    level: str | None = None,
    since_seq: int | None = None,
) -> list[dict]:
    """读取插件日志（最新在前）。线程安全。

    since_seq: 只返回 seq > since_seq 的条目（用于「只看本次窗口」）。
    """
    entries, _ = get_logs_with_cursor(plugin_id, limit=limit, level=level, since_seq=since_seq)
    return entries


def get_logs_with_cursor(
    plugin_id: str,
    limit: int = 100,
    level: str | None = None,
    since_seq: int | None = None,
) -> tuple[list[dict], int]:
    """读取日志并同时返回当前游标（原子读取，避免切窗时漏掉一条）。

    返回 (entries, cursor)；entries 最新在前。
    """
    with _lock:
        cur = _seq
        entries = list(_logs.get(plugin_id, []))
    if since_seq is not None:
        entries = [e for e in entries if (e.get("seq") or 0) > since_seq]
    if level:
        entries = [e for e in entries if e["level"] == level]
    entries.reverse()
    if limit > 0:
        entries = entries[:limit]
    return entries, cur


def clear_logs(plugin_id: str) -> int:
    """清空插件日志（内存 + 文件），返回被清除的条数。"""
    with _lock:
        dq = _logs.get(plugin_id)
        count = len(dq) if dq is not None else 0
        if dq is not None:
            dq.clear()
    _truncate_file(plugin_id)
    return count


def _write_to_file(plugin_id: str, entry: dict) -> None:
    """追加写入文件日志（best-effort，失败静默），超过上限自动滚动。"""
    if not _state_dir:
        return
    try:
        log_dir = os.path.join(_state_dir, plugin_id)
        os.makedirs(log_dir, exist_ok=True)
        log_path = os.path.join(log_dir, "plugin.log")
        line = f"[{entry['time']}] [{entry['level'].upper()}] {entry['message']}\n"
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(line)
        # 文件过大时只保留最后 MAX_FILE_LINES 行
        try:
            if os.path.getsize(log_path) > 512 * 1024:
                with open(log_path, "r", encoding="utf-8") as f:
                    tail = f.readlines()[-MAX_FILE_LINES:]
                with open(log_path, "w", encoding="utf-8") as f:
                    f.writelines(tail)
        except Exception:
            pass
    except Exception:
        pass


def _truncate_file(plugin_id: str) -> None:
    """删除该插件的文件日志（best-effort）。"""
    if not _state_dir:
        return
    try:
        log_path = os.path.join(_state_dir, plugin_id, "plugin.log")
        if os.path.isfile(log_path):
            os.remove(log_path)
    except Exception:
        pass


def load_all_from_file(plugin_id: str) -> int:
    """从文件加载历史日志到内存缓冲（启动时调用）。

    读取 data/plugins/state/<plugin_id>/plugin.log，解析行格式
    [ISO时间] [LEVEL] message，仅加载最近 MAX_ENTRIES 条。
    返回加载的条数。

    历史条目的 seq 一律记 0：它们是「上次运行」的日志，只用于
    「查看全部」模式；前端按游标拉「本次窗口」日志时会被过滤掉。
    """
    if not _state_dir:
        return 0
    log_path = os.path.join(_state_dir, plugin_id, "plugin.log")
    if not os.path.isfile(log_path):
        return 0
    pattern = re.compile(r"^\[(.+?)\]\s*\[(\w+)\]\s*(.*)$")
    loaded = 0
    try:
        with open(log_path, "r", encoding="utf-8") as f:
            lines = f.readlines()
        # 只取最近 MAX_ENTRIES 行（文件可能很大）
        for line in lines[-MAX_ENTRIES:]:
            m = pattern.match(line.rstrip("\n"))
            if not m:
                continue
            entry = {"seq": 0, "time": m.group(1), "level": m.group(2).lower(), "message": m.group(3)}
            with _lock:
                _get_deque(plugin_id).append(entry)
            loaded += 1
    except Exception:
        pass
    return loaded
