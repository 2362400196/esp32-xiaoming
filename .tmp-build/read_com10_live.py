# -*- coding: utf-8 -*-
"""COM10 只读抓取 10 秒日志，不复位（尽量保持当前状态）。"""
import serial
import time

ser = serial.Serial("COM10", 115200, timeout=0.2)
ser.dtr = False
ser.rts = False
end = time.time() + 10
buf = b""
out = []
while time.time() < end:
    data = ser.read(4096)
    if not data:
        continue
    buf += data
    *lines, buf = buf.split(b"\n")
    for ln in lines:
        out.append(ln.decode("utf-8", "replace").rstrip("\r"))
ser.close()
for line in out[-120:]:
    print(line)
