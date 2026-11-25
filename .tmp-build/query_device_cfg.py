# -*- coding: utf-8 -*-
"""只读查询：设备省电/屏保配置（诊断用）"""
import sqlite3

DB = r"c:\Users\23624\Desktop\esp32-xiaoming\esp-ai-server\data\espai.db"
conn = sqlite3.connect(DB)
conn.row_factory = sqlite3.Row
cols = [r["name"] for r in conn.execute("PRAGMA table_info(devices)")]
want = [c for c in cols if c in (
    "mac", "device_id", "name", "board", "power_save_enabled",
    "power_save_dim_sec", "power_save_off_sec", "screensaver_enabled",
    "screensaver_timeout", "brightness", "volume", "last_seen", "online",
)]
print("可用列:", want)
for row in conn.execute("SELECT * FROM devices"):
    print({k: row[k] for k in want})
