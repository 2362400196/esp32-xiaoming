# -*- coding: utf-8 -*-
"""查询设备在线信息（bin_id / 版本 / 在线状态 / 好友数）"""
import json
import os
import sqlite3

import httpx
import jwt

SERVER = r"c:\Users\23624\Desktop\esp32-xiaoming\esp-ai-server"
DB = os.path.join(SERVER, "data", "espai.db")
BASE = "http://127.0.0.1:8088"
SECRET = "dsfrefgregtrhythj"

conn = sqlite3.connect(DB)
conn.row_factory = sqlite3.Row
admin = conn.execute(
    "SELECT id, role, token_version FROM users WHERE role='admin' AND is_active=1 LIMIT 1"
).fetchone()
token = jwt.encode(
    {"sub": admin["id"], "type": "access", "token_version": int(admin["token_version"] or 0), "exp": 4102444800},
    SECRET, algorithm="HS256",
)
r = httpx.get(f"{BASE}/api/v1/admin/devices", headers={"Authorization": f"Bearer {token}"}, timeout=20)
print("HTTP", r.status_code)
print(r.text[:1500])
