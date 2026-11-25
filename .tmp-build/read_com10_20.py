# -*- coding: utf-8 -*-
"""COM10 复位后抓 20 秒完整启动日志并保存。"""
import serial
import time
import io

ser = serial.Serial("COM10", 115200, timeout=0.2)
ser.dtr = False
ser.rts = True
time.sleep(0.15)
ser.rts = False
time.sleep(0.1)

end = time.time() + 20
buf = b""
lines = []
while time.time() < end:
    data = ser.read(8192)
    if not data:
        continue
    buf += data
    *done, buf = buf.split(b"\n")
    for ln in done:
        lines.append(ln.decode("utf-8", "replace").rstrip("\r"))
ser.close()
with io.open(r"C:\Users\23624\Desktop\esp32-xiaoming\.tmp-build\boot20.log", "w", encoding="utf-8") as f:
    f.write("\n".join(lines))
print("captured", len(lines))
