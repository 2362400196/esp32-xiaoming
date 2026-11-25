# -*- coding: utf-8 -*-
"""抓取指定串口日志到文件，不主动复位。用法: capture_port.py COM10 120 out.log"""
import serial
import sys
import time
import io

port = sys.argv[1]
secs = int(sys.argv[2])
out = sys.argv[3]

ser = serial.Serial(port, 115200, timeout=0.2)
try:
    ser.dtr = False
    ser.rts = False
except Exception:
    pass

end = time.time() + secs
buf = b""
with io.open(out, "w", encoding="utf-8", buffering=1) as f:
    f.write("==== capture %s start %s ====\n" % (port, time.strftime("%H:%M:%S")))
    while time.time() < end:
        data = ser.read(8192)
        if not data:
            continue
        buf += data
        *lines, buf = buf.split(b"\n")
        for ln in lines:
            f.write(ln.decode("utf-8", "replace").rstrip("\r") + "\n")
    f.write("==== capture %s end %s ====\n" % (port, time.strftime("%H:%M:%S")))
ser.close()
