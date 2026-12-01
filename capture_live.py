# -*- coding: utf-8 -*-
"""后台抓 COM8 串口到 tmp_live.log，跑指定秒数后自动退出。"""
import sys
import time

import serial

PORT = sys.argv[1] if len(sys.argv) > 1 else "COM8"
DURATION = int(sys.argv[2]) if len(sys.argv) > 2 else 600
OUT = "tmp_live.log"
# 只保留与游戏/报错相关的行，其余（音频诊断刷屏）丢弃，便于事后 grep
KEEP = (
    "lua", "Lua", "game", "Game", "script", "module", "package",
    "E (", "W (", "abort", "panic", "Guru", "Backtrace", "assert",
    "keys", "输入抑制", "进入游戏", "LVGL", "lv_", "heap",
)


def keep(line: str) -> bool:
    return any(k in line for k in KEEP)


def main() -> None:
    ser = serial.Serial(PORT, 115200, timeout=1)
    end = time.time() + DURATION
    buf = b""
    dropped = 0
    with open(OUT, "w", encoding="utf-8", errors="replace") as f:
        f.write(f"===== capture start {time.strftime('%H:%M:%S')} =====\n")
        f.flush()
        while time.time() < end:
            data = ser.read(4096)
            if not data:
                continue
            buf += data
            *lines, buf = buf.split(b"\n")
            for ln in lines:
                text = ln.decode("utf-8", "replace").rstrip("\r")
                if keep(text):
                    f.write(f"[{time.strftime('%H:%M:%S')}] {text}\n")
                    f.flush()
                else:
                    dropped += 1
        f.write(f"===== capture end (dropped {dropped} idle lines) =====\n")
    ser.close()


if __name__ == "__main__":
    main()
