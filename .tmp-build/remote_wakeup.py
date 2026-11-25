# -*- coding: utf-8 -*-
"""通过服务端 API 远程唤醒在线设备（用设备所属用户的 token）"""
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
dev = conn.execute(
    "SELECT device_id, user_id FROM devices WHERE is_online=1 AND user_id IS NOT NULL LIMIT 1"
).fetchone()
if not dev:
    raise SystemExit("no online device")

user = conn.execute(
    "SELECT id, token_version FROM users WHERE id=? LIMIT 1", (dev["user_id"],)
).fetchone()
token = jwt.encode(
    {"sub": user["id"], "type": "access", "token_version": int(user["token_version"] or 0), "exp": 4102444800},
    SECRET, algorithm="HS256",
)
r = httpx.post(f"{BASE}/api/v1/wakeup", json={"device_id": dev["device_id"]},
               headers={"Authorization": f"Bearer {token}"}, timeout=20)
print("device:", dev["device_id"], "HTTP", r.status_code, r.text[:300])
