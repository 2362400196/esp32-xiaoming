# -*- coding: utf-8 -*-
"""一次性补丁：修 app_factory 的两处接口契约错误。"""
import io
import sys

P = r"C:\Users\23624\Desktop\esp32-xiaoming\esp-ai-server\src\plugins\app_factory\plugin.py"

s = io.open(P, encoding="utf-8").read()

# ---- 1. sd_list 解析：size 在第 3 段（item=名字|file|字节数） ----
old1 = '''    sizes = {}
    for part in result.split(";"):
        if part.startswith("item="):
            fields = part[len("item="):].split("|")
            if len(fields) >= 2 and fields[1].isdigit():
                sizes[fields[0]] = int(fields[1])
    return sizes'''
new1 = '''    # 固件格式：item=<名字>|<file|dir>|<字节数>;  例如 item=main.lua|file|1024;
    sizes = {}
    for part in result.split(";"):
        if part.startswith("item="):
            fields = part[len("item="):].split("|")
            if len(fields) >= 3 and fields[2].isdigit():
                sizes[fields[0]] = int(fields[2])
    return sizes'''

# ---- 2. 逐层建目录：固件 mkdir 只建一级父目录 ----
old2 = '''async def _list_dir(tool_manager, path: str) -> dict[str, int]:'''
new2 = '''async def _ensure_dir(tool_manager, device_dir: str) -> None:
    """逐层创建目录。

    固件 sd_write 只对父目录做一次 mkdir（不递归），所以写
    /apps/<slug>/main.lua 时若 /sdcard/apps 不存在会直接失败。
    这里从最外层开始，每层写一个空的 .keep 把目录带出来。
    """
    parts = [p for p in (device_dir or "").strip("/").split("/") if p]
    cur = ""
    for p in parts:
        cur += "/" + p
        await _write_text(tool_manager, cur + "/.keep", "")


async def _list_dir(tool_manager, path: str) -> dict[str, int]:'''

# ---- 3. 写脚本前先建目录 ----
old3 = '''    # 3. 下发脚本
    if not await _write_text(tool_manager, f"/apps/{slug}/main.lua", code):'''
new3 = '''    # 3. 下发脚本（先补目录链，固件只建一级父目录）
    await _ensure_dir(tool_manager, f"/apps/{slug}")
    if not await _write_text(tool_manager, f"/apps/{slug}/main.lua", code):'''

for i, (o, n) in enumerate([(old1, new1), (old2, new2), (old3, new3)], 1):
    if o not in s:
        print("PATCH %d: 锚点未找到，已中止" % i)
        sys.exit(1)
    s = s.replace(o, n, 1)

io.open(P, "w", encoding="utf-8", newline="\n").write(s)
print("OK: 3 处补丁全部应用")
