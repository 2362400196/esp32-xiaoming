#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""复位设备后抓取启动日志 N 秒，支持指定波特率（ai-vox3 原生 USB 921600）"""
import sys
import time

import serial

port, seconds, out, baud = sys.argv[1], int(sys.argv[2]), sys.argv[3], int(sys.argv[4])
ser = serial.Serial(port, baud, timeout=0.05)
try:
    ser.set_buffer_size(rx_size=256 * 1024)
except Exception:
    pass
ser.reset_input_buffer()
ser.dtr = False
ser.rts = True
time.sleep(0.1)
ser.rts = False
end = time.time() + seconds
with open(out, "w", encoding="utf-8", errors="replace") as f:
    while time.time() < end:
        try:
            data = ser.read(65536)
        except Exception:
            break
        if data:
            f.write(data.decode("utf-8", errors="replace"))
    f.write("\n=== capture end ===\n")
try:
    ser.close()
except Exception:
    pass
print("done")
