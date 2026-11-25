#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""以 vox3 身份给面包板发一条魔数文本，触发调试聊天页"""
import asyncio
import json
import time

import websockets

PEER = "28:84:85:5A:23:D4"
TARGET = "D8:3B:DA:6D:D9:3C"
URL = (f"ws://127.0.0.1:8088/connect_espai_node?device_id={PEER}"
       f"&version=1.0.0&bin_id=debugcli&prov_type=wifi&mac={PEER}")


async def main():
    async with websockets.connect(URL, open_timeout=10) as ws:
        print("connected")

        async def reader():
            try:
                while True:
                    msg = await asyncio.wait_for(ws.recv(), timeout=30)
                    if isinstance(msg, bytes):
                        continue
                    print(f"[{time.strftime('%H:%M:%S')}] <- {msg[:160]}")
            except Exception as e:
                print("reader end:", e)

        task = asyncio.create_task(reader())
        await asyncio.sleep(1.0)
        print("-> intercom_text DEBUG_OPEN_CHAT")
        await ws.send(json.dumps({
            "type": "intercom_text",
            "data": {"to": TARGET, "text": "DEBUG_OPEN_CHAT"},
        }))
        await asyncio.sleep(20)
        task.cancel()


asyncio.run(main())
