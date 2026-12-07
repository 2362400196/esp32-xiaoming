"""生成 6763 字（GB2312）的 16px LVGL 字体。

用法（在 main/fonts 目录）：
    python gen_font_common.py

相比原来的全量 CJK（0x4E00-0x9FFF，约 20902 字，链接体积约 2.4MB），
本脚本只收录 GB2312 汉字（6763 个）以及 ASCII / 常用标点 / 符号，
生成的 font_puhui_16_4.c 仍保持同名 lv_font_t，业务代码无需修改。

需要 lv_font_conv（npm i -g lv_font_conv）与 AlibabaPuHuiTi-3-55-Regular.ttf。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
FONT = HERE / "AlibabaPuHuiTi-3-55-Regular.ttf"
OUTPUT = HERE / "font_puhui_16_4.c"
SYMBOLS_FILE = HERE / "font_symbols_6763.txt"


def build_symbols() -> str:
    chars: set[str] = set()

    # GB2312 汉字区：一级 3755 + 二级 3008 = 6763
    for high in range(0xB0, 0xF8):
        for low in range(0xA1, 0xFF):
            try:
                ch = bytes((high, low)).decode("gb2312")
            except UnicodeDecodeError:
                continue
            if "\u4e00" <= ch <= "\u9fff":
                chars.add(ch)

    # ASCII 可打印字符
    chars.update(chr(c) for c in range(0x20, 0x7F))

    # 常用标点、全角符号、箭头/数学/制表符等（与旧字体的辅助区块保持一致）
    for start, end in (
        (0x00A0, 0x00FF),
        (0x2000, 0x206F),
        (0x2100, 0x214F),
        (0x2190, 0x21FF),
        (0x2200, 0x22FF),
        (0x2460, 0x24FF),
        (0x2500, 0x25FF),
        (0x2600, 0x26FF),
        (0x3000, 0x303F),
        (0xFF00, 0xFFEF),
    ):
        chars.update(chr(c) for c in range(start, end + 1))

    return "".join(sorted(chars))


def main() -> int:
    if not FONT.exists():
        print(f"字体文件不存在: {FONT}", file=sys.stderr)
        return 1

    symbols = build_symbols()
    print(f"symbols={len(symbols)}（其中汉字约 6763）")
    SYMBOLS_FILE.write_text(symbols, encoding="utf-8")

    node = shutil.which("node") or "node"
    # Node 全局包目录通常与 node.exe 同级
    global_modules = Path(node).resolve().parent / "node_modules"
    if not global_modules.exists():
        npm = shutil.which("npm.cmd") or shutil.which("npm")
        if npm:
            global_modules = Path(
                subprocess.run(
                    [npm, "root", "-g"], capture_output=True, text=True, check=True
                ).stdout.strip()
            )
    env = os.environ.copy()
    env["NODE_PATH"] = str(global_modules)

    cmd = [node, str(HERE / "build_font.js"), str(SYMBOLS_FILE), str(OUTPUT)]
    print("执行:", " ".join(cmd))
    subprocess.run(cmd, check=True, cwd=HERE, env=env)
    print(f"生成完成: {OUTPUT} ({OUTPUT.stat().st_size / 1024 / 1024:.2f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
