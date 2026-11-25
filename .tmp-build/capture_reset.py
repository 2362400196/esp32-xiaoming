# -*- coding: utf-8 -*-
"""复位并抓取串口日志。用法: capture_reset.py COM10 40 out.log"""
import serial
import sys
import time
import io

port = sys.argv[1]
secs = int(sys.argv[2])
out = sys.argv[3]

ser = serial.Serial(port, 115200, timeout=0.2)
# 经典自动复位：DTR 保持高(不按住 IO0)，RTS 拉低 EN 复位后释放
ser.dtr = False
ser.rts = True
time.sleep(0.2)
ser.rts = False
time.sleep(0.1)

end = time.time() + secs
buf = b""
with io.open(out, "w", encoding="utf-8", buffering=1) as f:
    f.write("==== capture-with-reset %s start %s ====\n" % (port, time.strftime("%H:%M:%S")))
    while time.time() < end:
        data = ser.read(8192)
        if not data:
            continue
        buf += data
        *lines, buf = buf.split(b"\n")
        for ln in lines:
            f.write(ln.decode("utf-8", "replace").rstrip("\r") + "\n")
    f.write("==== capture-with-reset %s end %s ====\n" % (port, time.strftime("%H:%M:%S")))
ser.close()
