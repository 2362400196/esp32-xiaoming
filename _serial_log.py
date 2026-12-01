"""抓串口日志（pyserial 阻塞读，比 PowerShell ReadExisting 稳）

用法: python _serial_log.py COM8 20 out.log [reset]
"""
import sys
import time

import serial

port = sys.argv[1] if len(sys.argv) > 1 else "COM8"
dur = float(sys.argv[2]) if len(sys.argv) > 2 else 20.0
out = sys.argv[3] if len(sys.argv) > 3 else "boot.log"
do_reset = len(sys.argv) > 4 and sys.argv[4] == "reset"

s = serial.Serial()
s.port = port
s.baudrate = 115200
s.timeout = 0.05
s.dtr = False
s.rts = False
s.open()
time.sleep(0.1)

if do_reset:
    # esptool ClassicReset 时序：DTR=IO0, RTS=EN
    s.dtr = False
    s.rts = True        # EN 拉低，进复位
    time.sleep(0.12)
    s.dtr = True        # IO0 拉低
    s.rts = False       # EN 放高，出复位
    time.sleep(0.05)
    s.dtr = False

buf = bytearray()
end = time.time() + dur
while time.time() < end:
    try:
        d = s.read(8192)
        if d:
            buf += d
    except Exception:
        pass
s.close()

with open(out, "wb") as f:
    f.write(buf)
print("bytes", len(buf))
