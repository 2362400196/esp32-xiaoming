"""抓一段串口日志（复位后 8 秒），用于确认固件启动正常。"""
import sys
import time

import serial

port = sys.argv[1] if len(sys.argv) > 1 else "COM8"
secs = float(sys.argv[2]) if len(sys.argv) > 2 else 8.0

s = serial.Serial(port, 115200, timeout=0.2)
# DTR/RTS 组合触发 ESP32 复位（esptool 默认复位时序）
s.setDTR(False)
s.setRTS(True)
time.sleep(0.12)
s.setRTS(False)
time.sleep(0.08)

end = time.time() + secs
buf = bytearray()
while time.time() < end:
    chunk = s.read(4096)
    if chunk:
        buf.extend(chunk)
s.close()
sys.stdout.write(buf.decode("utf-8", "replace"))
