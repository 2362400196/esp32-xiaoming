# -*- coding: utf-8 -*-
import sqlite3, datetime
DB = r"c:\Users\23624\Desktop\esp32-xiaoming\esp-ai-server\data\espai.db"
c = sqlite3.connect(DB); c.row_factory = sqlite3.Row
for r in c.execute("SELECT device_id, name, user_id, bind_code, last_seen_at, firmware_version, bin_id, is_online FROM devices WHERE mac_address LIKE '28:84:85%'"):
    print(dict(r))
