# -*- coding: utf-8 -*-
"""只读抓取 COM10 启动日志（复位一次以看到启动横幅），不写入设备。"""
import serial
import sys
import time

PORT = "COM10"
BAUD = 115200

ser = serial.Serial(PORT, BAUD, timeout=0.3)
# 标准自动复位：DTR 控制 IO0（保持高），RTS 控制 EN
ser.dtr = False
ser.rts = True
time.sleep(0.15)
ser.rts = False
time.sleep(0.1)

end = time.time() + 14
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

keys = ("ESP-AI", "firmware", "固件", "board", "Board", "板", "version", "版本",
        "launcher", "menu", "game", "游戏", "intercom", "对讲", "display", "sdcard", "SD")
print("===== raw lines =====")
for line in out:
    print(line)
print("===== matched =====")
for line in out:
    if any(k in line for k in keys):
        print(line)
