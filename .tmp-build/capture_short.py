#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""抓取串口日志 N 秒后退出（不复位设备）"""
import sys
import time
from pathlib import Path

import serial

port, seconds, out = sys.argv[1], int(sys.argv[2]), sys.argv[3]
ser = serial.Serial(port, 115200, timeout=1)
ser.dtr = False
ser.rts = False
end = time.time() + seconds
with open(out, "w", encoding="utf-8", errors="replace") as f:
    while time.time() < end:
        data = ser.read(4096)
        if data:
            f.write(data.decode("utf-8", errors="replace"))
            f.flush()
ser.close()
print("done")
