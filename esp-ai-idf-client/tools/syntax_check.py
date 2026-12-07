"""对改动的固件源文件做语法检查（不产出目标文件）。

两个坑：
1. IDF 的编译命令里有 -DXXX=\\"...\\" 转义宏，任何自己写的拆词逻辑都会拆坏
   （shlex / PowerShell Tokenize 实测都会丢转义引号）。
2. 命令整体超过 Windows 命令行 8191 字符上限，直接 shell=True 会报"命令行太长"。

所以原样保留命令字符串，只删掉 -o 输出文件，把剩余参数写进 GCC 的
response file（@file），命令行本身就很短了。
"""
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGETS = ["launcher.c", "eeui_port.cpp", "display_commands.c", "websocket.c"]
DROP_OUTPUT = re.compile(r'\s+-o\s+("[^"]+"|\S+)')


def main() -> int:
    db = json.loads((ROOT / "build" / "compile_commands.json").read_text(encoding="utf-8"))
    # 命令行参数优先：`python tools/syntax_check.py websocket.c sd_commands.c`
    targets = sys.argv[1:] or TARGETS
    rc_all = 0
    for t in targets:
        entry = next((e for e in db if (e["file"].replace("\\", "/")).endswith(t)), None)
        if not entry:
            print(f"SKIP {t}: no compile entry")
            continue
        cmd = DROP_OUTPUT.sub("", entry["command"]).strip()
        # 第一个空格前是编译器路径（路径本身不含空格）
        compiler, _, rest = cmd.partition(" ")
        # GCC 解析 @file 时会把 \ 当转义符吃掉（C:\Users → C:Users），
        # 所以路径要换成正斜杠；但宏里的 \" 必须原样保留，否则
        # -DMBEDTLS_CONFIG_FILE=\"mbedtls/esp_config.h\" 会被拆坏，
        # 报一堆 "unknown type name 'mbedtls_x509_crt'" 的假错。
        # 做法：先把 \" 换成占位符，替换完再还原。
        rest = rest.replace('\\"', '\x00')
        rest = rest.replace("\\", "/")
        rest = rest.replace('\x00', '\\"')
        rsp = Path(tempfile.gettempdir()) / f"syn_{t.replace('.', '_')}.rsp"
        rsp.write_text(rest + " -fsyntax-only\n", encoding="utf-8")
        proc = subprocess.run(f'"{compiler}" @"{rsp}"', cwd=str(ROOT),
                              capture_output=True, text=True, errors="replace",
                              shell=True)
        print(f"=== {t} exit={proc.returncode} ===")
        if proc.returncode != 0:
            rc_all = proc.returncode
            lines = [ln for ln in (proc.stderr or "").splitlines()
                     if "error" in ln or "warning" in ln]
            for ln in lines[:30]:
                print("  " + ln)
    return rc_all


if __name__ == "__main__":
    sys.exit(main())
