#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""以 vox3 身份连接服务端并呼叫面包板，复现对讲呼叫路径（仅本地调试用）"""
import asyncio
import json
import sys
import time

import websockets

PEER = "28:84:85:5A:23:D4"
TARGET = "D8:3B:DA:6D:D9:3C"
URL = (f"ws://127.0.0.1:8088/connect_espai_node?device_id={PEER}"
       f"&version=1.0.0&bin_id=debugcli&prov_type=wifi&mac={PEER}")


async def main():
    async with websockets.connect(URL, open_timeout=10) as ws:
        print("connected")
        got = []

        async def reader():
            try:
                while True:
                    msg = await asyncio.wait_for(ws.recv(), timeout=25)
                    if isinstance(msg, bytes):
                        continue
                    got.append(msg)
                    print(f"[{time.strftime('%H:%M:%S')}] <- {msg[:200]}")
            except Exception as e:
                print("reader end:", e)

        task = asyncio.create_task(reader())
        await asyncio.sleep(1.5)
        print("-> intercom_call")
        await ws.send(json.dumps({"type": "intercom_call", "device_id": TARGET}))
        await asyncio.sleep(12)
        task.cancel()


asyncio.run(main())
