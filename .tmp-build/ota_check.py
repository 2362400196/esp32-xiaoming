# -*- coding: utf-8 -*-
"""只读核对：对指定设备调用后台 /api/v1/admin/devices/{id}/ota-check，
打印 OTA 目标 bin_id / 版本 / 文件字节数，并与本地 dist 产物比对。

用法： python ota_check.py <device_mac>
"""
import json
import os
import sqlite3
import sys

import httpx
import jwt

SERVER = r"c:\Users\23624\Desktop\esp32-xiaoming\esp-ai-server"
DB = os.path.join(SERVER, "data", "espai.db")
BASE = "http://127.0.0.1:8088"
SECRET = "dsfrefgregtrhythj"

mac = sys.argv[1] if len(sys.argv) > 1 else "28:84:85:5A:23:D4"

conn = sqlite3.connect(DB)
conn.row_factory = sqlite3.Row
dev = conn.execute(
    "SELECT device_id, mac_address, name FROM devices WHERE device_id=? OR mac_address=?",
    (mac, mac),
).fetchone()
if not dev:
    raise SystemExit(f"[FAIL] DB 中找不到设备 {mac}")

admin = conn.execute(
    "SELECT id, email, role, token_version, is_active FROM users WHERE role='admin' AND is_active=1 LIMIT 1"
).fetchone()
if not admin:
    raise SystemExit("[FAIL] 没有可用 admin 用户")

token = jwt.encode(
    {
        "sub": admin["id"],
        "type": "access",
        "token_version": int(admin["token_version"] or 0),
        "exp": 4102444800,
    },
    SECRET,
    algorithm="HS256",
)

url = f"{BASE}/api/v1/admin/devices/{dev['device_id']}/ota-check"
r = httpx.get(url, headers={"Authorization": f"Bearer {token}"}, timeout=20)
print("HTTP", r.status_code)
print(json.dumps(r.json(), ensure_ascii=False, indent=2))

# 本地产物字节数比对
data = r.json().get("data") or {}
bin_name = (data.get("target_bin_url") or "").rsplit("/", 1)[-1] if isinstance(data, dict) else ""
if bin_name:
    local = os.path.join(r"c:\Users\23624\Desktop\esp32-xiaoming\esp-ai-idf-client\dist", bin_name)
    print("本地产物:", local, os.path.getsize(local) if os.path.isfile(local) else "不存在")
