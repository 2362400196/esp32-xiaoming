# -*- coding: utf-8 -*-
"""将本地编译的 OTA 固件登记到 esp-ai-server 后台（复制文件 + 更新 firmware_meta.json）。

复刻管理后台 /api/v1/admin/firmwares/upload 的核心逻辑（无鉴权版本，仅本机使用）：
  - 固件文件复制到 esp-ai-server/src/firmware/
  - 扫描内嵌签名 esp-ai-fw:prov=...;board=... 提取槽位（板卡+配网类型）
  - bin_id 取 app 描述符 app_elf_sha256 前 16 字节
  - 同槽位旧固件自动取消启用，新固件设为启用
用法： python upload_fw.py <bin1> [<bin2> ...]
"""
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

SERVER = Path(r"c:\Users\23624\Desktop\esp32-xiaoming\esp-ai-server")
FW_DIR = SERVER / "src" / "firmware"
META = SERVER / "data" / "firmware_meta.json"

SIG_RE = re.compile(rb"esp-ai-fw:([\x20-\x7e]{10,200})")
APP_DESC_MAGIC = b"\x32\x54\xcd\xab"
APP_DESC_SHA_OFFSET = 144


def extract_sig(content: bytes) -> dict:
    m = SIG_RE.search(content[: 2 * 1024 * 1024])
    sig = {}
    if not m:
        return sig
    for part in m.group(1).decode("ascii", "ignore").split(";"):
        k, _, v = part.partition("=")
        k, v = k.strip(), v.strip()
        if k and v:
            sig[k] = v
    return sig


def extract_bin_id(content: bytes) -> str:
    idx = content.find(APP_DESC_MAGIC, 0, 256 * 1024)
    if idx >= 0:
        sha = content[idx + APP_DESC_SHA_OFFSET: idx + APP_DESC_SHA_OFFSET + 32]
        if len(sha) == 32 and any(sha):
            return sha[:16].hex()
    return ""


def slot_key(entry: dict, filename: str) -> str:
    sig = entry.get("fw_sig") or {}
    fw_type = entry.get("fw_type") or sig.get("prov") or (
        "wifi" if "-wifi-" in filename else "ble")
    board = (sig.get("board") or "").strip()
    return f"{board}|{fw_type}" if board else fw_type


def upload(bin_path: Path) -> None:
    content = bin_path.read_bytes()
    name = "".join(c for c in bin_path.name if c.isalnum() or c in "._-")
    sig = extract_sig(content)
    bin_id = extract_bin_id(content)
    version = sig.get("ver", "")
    fw_type = sig.get("prov") or ("wifi" if "-wifi-" in name else "ble")
    if not bin_id:
        raise SystemExit(f"[FAIL] {name}: 无法提取 bin_id")

    meta = json.loads(META.read_text(encoding="utf-8")) if META.exists() else {}
    new_entry = {"fw_type": fw_type, "fw_sig": sig}
    new_slot = slot_key(new_entry, name)
    deactivated = []
    for fn, m in meta.items():
        if m.get("active") and slot_key(m, fn) == new_slot:
            m["active"] = False
            deactivated.append(fn)
    meta[name] = {
        "bin_id": bin_id,
        "version": version,
        "fw_type": fw_type,
        "fw_sig": sig,
        "uploaded_by": "agent",
        "uploaded_at": time.time(),
        "active": True,
    }
    # 原子写入（与设备 API 相同策略），服务端按 mtime 自动重载缓存
    tmp = META.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, META)
    FW_DIR.mkdir(parents=True, exist_ok=True)
    shutil.copy2(bin_path, FW_DIR / name)

    print(f"[OK] {name}")
    print(f"     slot={new_slot} bin_id={bin_id} version={version}")
    print(f"     同槽位停用: {', '.join(deactivated) if deactivated else '(无)'}")


if __name__ == "__main__":
    for arg in sys.argv[1:]:
        upload(Path(arg))
