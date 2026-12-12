# -*- coding: utf-8 -*-
"""读取 COM 口串口日志并输出到 stdout，USB 重新枚举后自动重连"""
import sys
import time
import serial

PORT = sys.argv[1] if len(sys.argv) > 1 else "COM6"
BAUD = int(sys.argv[2]) if len(sys.argv) > 2 else 115200

while True:
    try:
        ser = serial.Serial(PORT, BAUD, timeout=1)
        print(f"[serial_log] listening {PORT} @ {BAUD}", flush=True)
        while True:
            data = ser.read(4096)
            if data:
                sys.stdout.write(data.decode("utf-8", errors="replace"))
                sys.stdout.flush()
    except serial.SerialException as e:
        print(f"\n[serial_log] port error: {e}, retrying in 2s...", flush=True)
        time.sleep(2)
    except KeyboardInterrupt:
        break
