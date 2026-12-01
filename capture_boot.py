# -*- coding: utf-8 -*-
"""复位设备并抓开机日志（含游戏同步过程）到 tmp_boot_sync.log。

用法: python capture_boot.py COM8 180 [--no-reset]
硬件复位用 DTR/RTS：DTR=False 保证 GPIO0 高（正常启动），
RTS 拉低再放高给 EN 一个复位脉冲。
"""
import sys
import time

import serial

PORT = sys.argv[1] if len(sys.argv) > 1 else "COM8"
DURATION = int(sys.argv[2]) if len(sys.argv) > 2 else 180
DO_RESET = "--no-reset" not in sys.argv
OUT = "tmp_boot_sync.log"

KEEP = (
    "lua", "Lua", "game", "Game", "script", "module", "package",
    "同步", "下载", "game_mode", "GAMESTART", "GAMEERR", "GAMEEXIT",
    "E (", "W (", "abort", "panic", "Guru", "Backtrace", "assert",
    "keys", "输入抑制", "进入游戏", "LVGL", "heap", "wifi", "WiFi",
    "WebSocket", "bin_id", "版本", "SPIFFS", "sdcard",
)


def main() -> None:
    ser = serial.Serial(PORT, 115200, timeout=0.5)
    if DO_RESET:
        ser.setDTR(False)   # GPIO0 = 高 → 正常启动
        ser.setRTS(True)    # EN 拉低 → 复位
        time.sleep(0.15)
        ser.setRTS(False)   # EN 放高 → 开始启动
        print(f"已复位 {PORT}")
    end = time.time() + DURATION
    buf = b""
    dropped = 0
    with open(OUT, "w", encoding="utf-8", errors="replace") as f:
        f.write(f"===== capture start {time.strftime('%H:%M:%S')} reset={DO_RESET} =====\n")
        f.flush()
        while time.time() < end:
            data = ser.read(4096)
            if not data:
                continue
            buf += data
            *lines, buf = buf.split(b"\n")
            for ln in lines:
                text = ln.decode("utf-8", "replace").rstrip("\r")
                if any(k in text for k in KEEP):
                    f.write(f"[{time.strftime('%H:%M:%S')}] {text}\n")
                    f.flush()
                else:
                    dropped += 1
        f.write(f"===== capture end (dropped {dropped} idle lines) =====\n")
    ser.close()


if __name__ == "__main__":
    main()
