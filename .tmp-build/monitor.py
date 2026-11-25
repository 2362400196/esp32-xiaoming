#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""被动抓取串口日志 N 秒（不复位设备），用于观察卡死/断言现场"""
import sys
import time

import serial

port, seconds, out = sys.argv[1], int(sys.argv[2]), sys.argv[3]
ser = serial.Serial(port, 115200, timeout=0.05)
try:
    ser.set_buffer_size(rx_size=256 * 1024)
except Exception:
    pass
ser.reset_input_buffer()
end = time.time() + seconds
with open(out, "w", encoding="utf-8", errors="replace") as f:
    while time.time() < end:
        data = ser.read(65536)
        if data:
            f.write(data.decode("utf-8", errors="replace"))
    f.write("\n=== capture end ===\n")
ser.close()
print("done")
