# -*- coding: utf-8 -*-
"""抓串口（天气应用专用关键字），默认 240 秒。

之前的 capture_live.py 里的关键字是给游戏用的，天气的
「进入天气页 / 天气外观 / 时相演示」全被当成噪声丢掉了，
这次单独一份，便于核对天光模型算出来的坐标和颜色。
"""
import sys
import time

import serial

PORT = sys.argv[1] if len(sys.argv) > 1 else "COM8"
DURATION = int(sys.argv[2]) if len(sys.argv) > 2 else 240
OUT = "tmp_weather.log"

KEEP = (
    "weather", "天气", "天光", "时相", "外观", "取天气",
    "keys", "输入抑制",
    "E (", "W (", "abort", "panic", "Guru", "Backtrace", "assert",
    "heap", "LVGL", "wifi: WiFi连接成功", "进入天气", "太阳", "月亮", "天空",
)


def main() -> None:
    ser = serial.Serial(PORT, 115200, timeout=0.5)
    # ESP32-S3 的 DTR/RTS 会接到复位电路：open() 时被拉低可能把设备重启，
    # 之前抓取刚开始设备就 reboot 就是这个原因。开完立刻释放。
    try:
        ser.dtr = False
        ser.rts = False
    except Exception:
        pass
    end = time.time() + DURATION
    buf = b""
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
                if any(k in text for k in KEEP):
                    f.write(f"[{time.strftime('%H:%M:%S')}] {text}\n")
                    f.flush()
        f.write("===== capture end =====\n")
    ser.close()


if __name__ == "__main__":
    main()
