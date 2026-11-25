# -*- coding: utf-8 -*-
"""用服务端 DB 里的绑定码，把 ai-vox3 绑定到 admin 用户（验证绑定完成后的行为）。"""
import json
import sqlite3
import time

import httpx
import jwt

DB = r"c:\Users\23624\Desktop\esp32-xiaoming\esp-ai-server\data\espai.db"
BASE = "http://127.0.0.1:8088"
SECRET = "dsfrefgregtrhythj"

conn = sqlite3.connect(DB)
conn.row_factory = sqlite3.Row
rows = conn.execute(
    "SELECT device_id, mac_address, name, bind_code, bind_code_expires, user_id "
    "FROM devices WHERE mac_address LIKE '28:84:85%' OR device_id LIKE '28:84:85%'"
).fetchall()
for r in rows:
    print(dict(r))

cand = [r for r in rows if r["bind_code"] and r["user_id"] is None]
if not cand:
    raise SystemExit("没有可用的绑定码（设备可能还没连上，或已绑定）")
d = cand[0]
print("使用绑定码:", d["bind_code"], "过期剩余秒:", int((d["bind_code_expires"] or 0) - time.time()))

admin = conn.execute(
    "SELECT id, role, token_version FROM users WHERE role='admin' AND is_active=1 LIMIT 1"
).fetchone()
token = jwt.encode(
    {"sub": admin["id"], "type": "access", "token_version": int(admin["token_version"] or 0), "exp": 4102444800},
    SECRET, algorithm="HS256",
)
r = httpx.post(
    f"{BASE}/api/v1/bind",
    json={"bind_code": d["bind_code"], "name": d["name"] or "AI-VOX3"},
    headers={"Authorization": f"Bearer {token}"},
    timeout=20,
)
print("HTTP", r.status_code, r.text[:400])
