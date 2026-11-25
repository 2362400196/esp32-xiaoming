# -*- coding: utf-8 -*-
"""一次性核查脚本：设备 OTA 开关 + 固件管理槽位启用状态。"""
import json
import os
import sqlite3

SERVER = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "esp-ai-server")
DB = os.path.join(SERVER, "data", "espai.db")

conn = sqlite3.connect(DB)
conn.row_factory = sqlite3.Row

print("=== devices.ota_enabled ===")
for r in conn.execute("SELECT device_id, mac_address, ota_enabled FROM devices").fetchall():
    print(dict(r))

print("=== 固件管理表 ===")
tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
fw_tables = [t for t in tables if "firmware" in t.lower() or "bin" in t.lower()]
print("相关表:", fw_tables)
for t in fw_tables:
    cols = [c[1] for c in conn.execute(f"PRAGMA table_info({t})").fetchall()]
    print(f"--- {t} 列: {cols}")
    for r in conn.execute(f"SELECT * FROM {t}").fetchall():
        d = dict(r)
        # 只打印关键字段，避免刷屏
        keep = {k: d.get(k) for k in d.keys() if any(s in k for s in ("file", "board", "prov", "fw_type", "active", "enabled", "bin_id", "version", "size"))}
        print(json.dumps(keep, ensure_ascii=False, default=str))
conn.close()
