#!/usr/bin/env python
"""校验一个设备端 Lua 应用能不能跑：语法 → 模块白名单 → 桩环境试跑。

用法:
    python tools/verify_lua_app.py <文件.lua> [--frames 90] [--timeout 15]

退出码: 0 通过 / 1 不通过（错误打在 stderr）

实际逻辑在 esp-ai-server/src/plugins/app_factory/lua_check.py，
这里只是命令行入口——同一个校验器既给 AI 装应用时用，也给手工开发时用，
避免"服务端过了、本地不过"两套标准。
"""
from __future__ import annotations

import argparse
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHECKER = ROOT / "esp-ai-server" / "src" / "plugins" / "app_factory" / "lua_check.py"


def load_checker():
    spec = importlib.util.spec_from_file_location("lua_check", CHECKER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main() -> int:
    ap = argparse.ArgumentParser(description="校验设备端 Lua 应用")
    ap.add_argument("path", help=".lua 文件路径")
    ap.add_argument("--frames", type=int, default=90, help="试跑帧数（默认 90）")
    ap.add_argument("--timeout", type=float, default=15.0, help="试跑超时秒数")
    args = ap.parse_args()

    p = Path(args.path)
    if not p.is_file():
        print(f"文件不存在: {p}", file=sys.stderr)
        return 1

    checker = load_checker()
    code = p.read_text(encoding="utf-8")
    err = checker.verify(code, frames=args.frames, timeout=args.timeout)
    if err:
        print(f"不通过: {err}", file=sys.stderr)
        return 1
    print(f"通过: {p.name}（语法/模块/试跑 {args.frames} 帧）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
