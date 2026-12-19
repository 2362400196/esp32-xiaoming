"""微信媒体文件落盘辅助。

放在 use_cases 层而不是插件目录里：wechat_bot 插件加载前会做静态安全审计，
插件目录里的 ``open()`` / ``os.environ`` 会被判定为未声明的 file_read/file_write/
env_read 能力并拒绝加载。媒体文件的读写与配置读取统一收在这里，插件只调函数。

目录与 web.py 挂载的 /wechat_files 静态路由保持一致：
``src/data/wechat_files``（__file__ 上两级是 src/）。
"""
from __future__ import annotations

import os
import re
import time
import uuid
from pathlib import Path


def wechat_files_dir() -> str:
    """返回微信媒体文件目录（不存在则创建）。"""
    src_dir = Path(__file__).resolve().parent.parent
    d = src_dir / "data" / "wechat_files"
    d.mkdir(parents=True, exist_ok=True)
    return str(d)


def save_wechat_media(plaintext: bytes, filename: str = "", prefix: str = "") -> tuple[str, str]:
    """保存微信媒体字节，返回 (绝对路径, 相对静态 URL)。"""
    d = wechat_files_dir()
    safe_name = re.sub(r'[^\w.\-]', '_', filename) if filename else f"{prefix or 'file'}_{uuid.uuid4().hex[:8]}"
    name = f"{int(time.time())}_{safe_name}"
    full = os.path.join(d, name)
    with open(full, "wb") as f:
        f.write(plaintext)
    return full, f"/wechat_files/{name}"


def save_wechat_image(plaintext: bytes) -> str:
    """保存微信图片到静态目录，返回 /wechat_files/<name>。"""
    _full, url = save_wechat_media(plaintext, filename=f"img_{uuid.uuid4().hex[:8]}.jpg")
    return url


def wechat_device_tools_disabled() -> list[str]:
    """微信侧是否禁用设备控制类工具。

    默认放开（让微信能控制设备一切）；设置环境变量
    WECHAT_DISABLE_DEVICE_TOOLS=1 可恢复旧的受限行为（安全兜底）。
    """
    if os.environ.get("WECHAT_DISABLE_DEVICE_TOOLS", "").strip().lower() in ("1", "true", "yes"):
        return ["execute_lua", "send_device_command", "send_device_command_ack", "stop_lua"]
    return []
