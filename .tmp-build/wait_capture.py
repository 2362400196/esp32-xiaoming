# -*- coding: utf-8 -*-
"""等 COM10 出现后立即被动抓串口（不复位），用于复现空白屏。"""
import sys
import time

import serial
import serial.tools.list_ports

PORT = sys.argv[1] if len(sys.argv) > 1 else "COM10"
SECONDS = int(sys.argv[2]) if len(sys.argv) > 2 else 90
OUT = sys.argv[3] if len(sys.argv) > 3 else ".tmp-build/com10_blank.log"
WAIT_LIMIT = 420


def exists(p):
    return any(x.device == p for x in serial.tools.list_ports.comports())


wait_start = time.time()
while not exists(PORT):
    if time.time() - wait_start > WAIT_LIMIT:
        print(f"[FAIL] {PORT} 在 {WAIT_LIMIT}s 内未出现")
        sys.exit(2)
    time.sleep(2)

print(f"[OK] {PORT} 已出现，开始抓取 {SECONDS}s", flush=True)
ser = serial.Serial(PORT, 115200, timeout=0.05)
start = time.time()
with open(OUT, "wb") as f:
    while time.time() - start < SECONDS:
        data = ser.read(65536)
        if data:
            f.write(data)
            f.flush()
ser.close()
print(f"[DONE] 已写入 {OUT}", flush=True)
