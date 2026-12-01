# -*- coding: utf-8 -*-
"""把本地编译产物登记为服务端「启用中固件」，消除设备反复提示升级。

用法：
    python sync_firmware.py <bin路径> <board> <文件名> [notes]

例：
    python sync_firmware.py esp-ai-idf-client/build_vox3/esp-ai-idf-client.bin \
        ai_vox3 esp32s3-vox3-sky6-wifi-03fd473.bin "天气分辨率适配"

做的事：
    1. 校验 bin 里的 app 描述符，算出 bin_id（与 admin 上传逻辑一致）
    2. 复制到 esp-ai-server/src/firmware/<文件名>
    3. firmware_meta.json：同 board 的其它条目 active=False，本条 active=True
    4. 打印新的 bin_id，便于核对
服务端 meta 有 mtime 缓存，改完立即生效，不用重启。
"""
import json
import os
import shutil
import sys
import time

ROOT = r"C:\Users\23624\Desktop\esp32-xiaoming"
FW_DIR = os.path.join(ROOT, "esp-ai-server", "src", "firmware")
META = os.path.join(ROOT, "esp-ai-server", "data", "firmware_meta.json")

APP_DESC_MAGIC = b"\x32\x54\xcd\xab"
APP_DESC_SHA_OFF = 144


def bin_id_of(path):
    data = open(path, "rb").read()
    idx = data.find(APP_DESC_MAGIC, 0, 256 * 1024)
    if idx < 0:
        raise SystemExit("找不到 app 描述符，不是合法的 ESP-IDF 固件: " + path)
    sha = data[idx + APP_DESC_SHA_OFF: idx + APP_DESC_SHA_OFF + 32]
    if len(sha) != 32:
        raise SystemExit("app 描述符不完整")
    return sha[:16].hex(), sha.hex(), len(data)


def main():
    if len(sys.argv) < 4:
        print(__doc__)
        raise SystemExit(1)
    src, board, fname = sys.argv[1], sys.argv[2], sys.argv[3]
    notes = sys.argv[4] if len(sys.argv) > 4 else ""

    bid, elf_sha, size = bin_id_of(src)
    dst = os.path.join(FW_DIR, fname)
    os.makedirs(FW_DIR, exist_ok=True)
    shutil.copyfile(src, dst)

    meta = json.load(open(META, encoding="utf-8")) if os.path.exists(META) else {}
    # 同板卡的旧条目全部关掉，避免出现两个 active
    for k, v in meta.items():
        if isinstance(v, dict) and (v.get("fw_sig") or {}).get("board") == board:
            v["active"] = False

    old = meta.get(fname) or {}
    sig = dict(old.get("fw_sig") or {"prov": "wifi", "board": board,
                                     "display": "st7789_240", "ver": "03fd473-dirty"})
    sig["board"] = board
    meta[fname] = {
        "bin_id": bid,
        "version": old.get("version", "03fd473-dirty"),
        "notes": notes or old.get("notes", ""),
        "fw_type": old.get("fw_type", "wifi"),
        "fw_sig": sig,
        "uploaded_by": "agent",
        "uploaded_at": round(time.time(), 4),
        "active": True,
    }

    tmp = META + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    os.replace(tmp, META)

    print("固件: %s (%d 字节)" % (fname, size))
    print("bin_id: %s" % bid)
    print("elf_sha: %s" % elf_sha)
    print("board: %s  active=True（同板卡其它条目已关闭）" % board)


if __name__ == "__main__":
    main()
