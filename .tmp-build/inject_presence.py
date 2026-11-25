# -*- coding: utf-8 -*-
"""以 vox3 身份连接后台，仅用于验证「设备上下线 → 服务端给好友推送 intercom_friends」链路"""
import asyncio
import json
import time

import websockets

PEER = "28:84:85:5A:23:D4"
URL = (f"ws://127.0.0.1:8088/connect_espai_node?device_id={PEER}"
       f"&version=1.0.0&bin_id=presence-test&prov_type=wifi&mac={PEER}")


async def main():
    async with websockets.connect(URL, open_timeout=10) as ws:
        print("connected")
        try:
            while True:
                msg = await asyncio.wait_for(ws.recv(), timeout=10)
                if isinstance(msg, bytes):
                    continue
                try:
                    t = json.loads(msg).get("type")
                except Exception:
                    t = msg[:60]
                print(f"[{time.strftime('%H:%M:%S')}] <- {t}")
        except asyncio.TimeoutError:
            pass
        await asyncio.sleep(2)


asyncio.run(main())
