"""SDK 数据持久化 - 文件读写、键值存储"""

import json
import os
import shutil
import threading
from typing import Any

from src.infrastructure.plugin_security import require_permission
from src.infrastructure.logging import get_logger

logger = get_logger(__name__)

# KV 存储进程内互斥锁：kv_set/kv_delete 是“整读-改-整写”，
# 并发调用会互相覆盖丢失对方的写入，这里串行化保护。
_kv_lock = threading.Lock()


def _get_plugin_id() -> str:
    """获取当前插件 ID。"""
    from src.infrastructure.plugin_security import current_plugin
    ctx = current_plugin()
    return ctx.plugin if ctx else "unknown"


def _get_project_root() -> str:
    """获取项目根目录。"""
    return os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))


def _get_plugin_data_dir() -> str:
    """获取当前插件的数据目录（自动创建）。"""
    plugin_id = _get_plugin_id()
    base = os.path.join(_get_project_root(), "data", "plugins", "data", plugin_id)
    os.makedirs(base, exist_ok=True)
    return base


def _safe_resolve_path(base: str, relative_path: str) -> str:
    """安全解析路径，防止路径穿越攻击。

    注意必须用 base + os.sep 做前缀比较：直接 startswith(base) 会被
    同级目录前缀绕过（如 base="plug"、目标="../plug_evil/x" 归一化后
    仍以 "plug" 开头，却已越过 base 边界）。
    """
    base_abs = os.path.abspath(base)
    full_abs = os.path.abspath(os.path.join(base_abs, relative_path))
    if full_abs != base_abs and not full_abs.startswith(base_abs + os.sep):
        raise PermissionError(f"路径越界: {relative_path}")
    return full_abs


def plugin_data_read(path: str, tool_manager=None) -> str | None:
    """读取插件数据文件。

    Args:
        path: 相对路径（如 "config.json" 或 "subdir/data.txt"）
        tool_manager: 自动传入

    Returns:
        文件内容字符串，文件不存在时返回 None
    """
    require_permission("file_read", "读取插件数据文件")
    full = _safe_resolve_path(_get_plugin_data_dir(), path)
    if not os.path.isfile(full):
        return None
    with open(full, "r", encoding="utf-8") as f:
        return f.read()


def plugin_data_write(path: str, content: str, tool_manager=None) -> None:
    """写入插件数据文件。

    Args:
        path: 相对路径（如 "config.json"）
        content: 文件内容
        tool_manager: 自动传入
    """
    require_permission("file_write", "写入插件数据文件")
    base = _get_plugin_data_dir()
    full = _safe_resolve_path(base, path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w", encoding="utf-8") as f:
        f.write(content)


def plugin_data_list(path: str = "", tool_manager=None) -> list:
    """列出插件数据目录下的文件和子目录。

    Args:
        path: 相对目录路径，为空时列出根目录
        tool_manager: 自动传入

    Returns:
        列表，每项包含 name/is_dir/size/mtime
    """
    require_permission("file_read", "列出插件数据目录")
    base = _get_plugin_data_dir()
    full = _safe_resolve_path(base, path)
    if not os.path.isdir(full):
        return []
    result = []
    for entry in os.scandir(full):
        size = entry.stat().st_size if entry.is_file() else 0
        result.append({
            "name": entry.name,
            "is_dir": entry.is_dir(),
            "size": size,
            "mtime": entry.stat().st_mtime,
        })
    return result


def plugin_data_delete(path: str, tool_manager=None) -> bool:
    """删除插件数据文件或空目录。

    Args:
        path: 相对路径
        tool_manager: 自动传入

    Returns:
        True 表示删除成功，False 表示路径不存在
    """
    require_permission("file_write", "删除插件数据文件")
    base = _get_plugin_data_dir()
    full = _safe_resolve_path(base, path)
    if os.path.isfile(full):
        os.remove(full)
        return True
    if os.path.isdir(full):
        shutil.rmtree(full)
        return True
    return False


# ── 键值存储（KV Store）──


def _sanitize_device_id(device_id: str) -> str:
    """清理设备 ID 中的非法文件名字符（Windows 不支持冒号等）。"""
    import re
    return re.sub(r'[\\/:*?"<>|]', '-', device_id)


def _get_kv_store_path(device_id: str = "") -> str:
    """获取当前插件的 KV 存储文件路径。

    当 device_id 不为空时，按设备隔离存储：data/plugins/kv/{device_id}/{plugin_id}.json
    当 device_id 为空时，使用全局存储：data/plugins/kv/{plugin_id}.json（兼容单设备场景）
    """
    plugin_id = _get_plugin_id()
    root = _get_project_root()
    if device_id:
        # 设备级隔离：每个设备有自己的 kv 文件
        safe_id = _sanitize_device_id(device_id)
        kv_dir = os.path.join(root, "data", "plugins", "kv", safe_id)
    else:
        # 全局共享（兼容旧用法）：多设备会共享此文件，
        # 建议设备连接时携带 mac 以启用设备级隔离
        _log_global_kv_warning()
        kv_dir = os.path.join(root, "data", "plugins", "kv")
    os.makedirs(kv_dir, exist_ok=True)
    return os.path.join(kv_dir, f"{plugin_id}.json")


_global_kv_warn_at = 0.0


def _log_global_kv_warning() -> None:
    """device_id 为空时给出警告（限频：每 60 秒最多一次，避免刷日志）。"""
    import time
    global _global_kv_warn_at
    now = time.time()
    if now - _global_kv_warn_at < 60:
        return
    _global_kv_warn_at = now
    logger.warning(
        "[SDK-KV] KV 存储未携带 device_id，多设备将共享全局文件 %s（建议设备连接时携带 mac 启用设备级隔离）",
        "data/plugins/kv",
    )


def _load_kv_store(device_id: str = "") -> dict:
    """加载 KV 存储。

    device_id 非空时只读取设备级文件（不存在直接返回空）；
    device_id 为空时读取全局文件（多设备会共享此文件，仅兼容旧用法）。
    """
    # 设备级路径
    path = _get_kv_store_path(device_id)
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            return {}

    if device_id:
        # 安全修复：不再回退到全局文件或扫描其他设备目录复制数据——
        # 跨设备复制会把前用户的插件数据（token/账号配置）泄露给新设备，
        # 历史"device_id 变更迁移"需求已废弃
        return {}

    # 全局文件分支（device_id 为空）：多设备会共享此文件，
    # 建议设备连接时携带 mac 以启用设备级隔离
    global_path = _get_kv_store_path(device_id="")
    if os.path.isfile(global_path):
        try:
            with open(global_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            return {}
    return {}


def _save_kv_store(store: dict, device_id: str = "") -> None:
    """保存 KV 存储（临时文件 + 原子替换，避免写一半崩溃留下损坏的 JSON）。"""
    path = _get_kv_store_path(device_id)
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(store, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)


def _resolve_device_id(tool_manager=None) -> str:
    """从 tool_manager 中提取 device_id（如果有）。"""
    if tool_manager and hasattr(tool_manager, "device_id"):
        return tool_manager.device_id or ""
    return ""


def kv_get(key: str, default: Any = None, tool_manager=None) -> Any:
    """读取键值存储。

    当 tool_manager 携带 device_id 时，按设备隔离存储，多用户互不干扰。

    Args:
        key: 键名
        default: 键不存在时返回的默认值
        tool_manager: 自动传入

    Returns:
        存储的值，键不存在时返回 default
    """
    require_permission("kv", "读取键值存储")
    device_id = _resolve_device_id(tool_manager)
    store = _load_kv_store(device_id)
    return store.get(key, default)


def kv_set(key: str, value: Any, tool_manager=None) -> None:
    """写入键值存储。

    当 tool_manager 携带 device_id 时，按设备隔离存储，多用户互不干扰。

    Args:
        key: 键名
        value: 值（必须是 JSON 可序列化的类型）
        tool_manager: 自动传入
    """
    require_permission("kv", "写入键值存储")
    device_id = _resolve_device_id(tool_manager)
    with _kv_lock:
        store = _load_kv_store(device_id)
        store[key] = value
        _save_kv_store(store, device_id)


def kv_delete(key: str, tool_manager=None) -> bool:
    """删除键值存储中的条目。

    当 tool_manager 携带 device_id 时，按设备隔离存储。

    Args:
        key: 键名，为空时自动推断
        tool_manager: 自动传入

    Returns:
        True 表示删除成功，False 表示键不存在
    """
    require_permission("kv", "删除键值存储")
    device_id = _resolve_device_id(tool_manager)
    with _kv_lock:
        store = _load_kv_store(device_id)
        if key in store:
            del store[key]
            _save_kv_store(store, device_id)
            return True
        return False


def kv_list(prefix: str = "", tool_manager=None) -> list:
    """列出键值存储中的所有条目（可按前缀过滤）。

    当 tool_manager 携带 device_id 时，按设备隔离存储。

    Args:
        prefix: 可选，只返回键以此前缀开头的条目
        tool_manager: 自动传入

    Returns:
        列表，每项包含 {"key": "...", "value": ...}
    """
    require_permission("kv", "列出键值存储")
    device_id = _resolve_device_id(tool_manager)
    store = _load_kv_store(device_id)
    if prefix:
        return [{"key": k, "value": v} for k, v in store.items() if k.startswith(prefix)]
    return [{"key": k, "value": v} for k, v in store.items()]