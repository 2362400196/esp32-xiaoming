"""一次性迁移：设备 TTS/LLM 配置由扁平结构改为按 provider 分块。

旧结构（会互相覆盖）::

    tts_config = {"api_key": "...", "voice_type": "...", "volc_openapi": {...}}
    llm_api_key / llm_base_url / llm_model 独立列

新结构（切换 provider 不串味）::

    tts_config = {"volcengine": {...}, "tencent": {...}}
    llm_config = {"openai": {"api_key": "...", "base_url": "...", "model": "..."}}

幂等：已是分块结构的设备会被跳过。运行前会自动备份数据库。

用法::

    .venv/Scripts/python scripts/migrate_provider_config_blocks.py [--dry-run]
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.use_cases.provider_config import (  # noqa: E402
    DEFAULT_PROVIDERS,
    is_blocked,
    normalize_provider_blocks,
)

DB_PATH = ROOT / "data" / "espai.db"


def _backup(db_path: Path) -> Path:
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    dst = db_path.with_name(f"{db_path.name}.bak-blocks-{ts}")
    src = sqlite3.connect(db_path)
    out = sqlite3.connect(dst)
    with out:
        src.backup(out)
    src.close()
    out.close()
    return dst


def _has_llm_config_column(conn: sqlite3.Connection) -> bool:
    return "llm_config" in {r[1] for r in conn.execute("PRAGMA table_info(devices)")}


def _ensure_column(conn: sqlite3.Connection) -> None:
    if not _has_llm_config_column(conn):
        conn.execute("ALTER TABLE devices ADD COLUMN llm_config JSON NOT NULL DEFAULT '{}'")
        print("  + devices.llm_config 列已添加")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只打印将要做的事，不写库")
    args = ap.parse_args()

    if not DB_PATH.exists():
        print(f"数据库不存在: {DB_PATH}")
        return 1

    if not args.dry_run:
        print(f"备份数据库 -> {_backup(DB_PATH).name}")

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    has_llm_col = _has_llm_config_column(conn)
    if not args.dry_run:
        _ensure_column(conn)
        has_llm_col = True

    llm_col = "llm_config" if has_llm_col else "'{}' AS llm_config"
    rows = list(conn.execute(
        "SELECT device_id, tts_type, tts_config, llm_type, llm_api_key, llm_base_url, "
        f"llm_model, {llm_col} FROM devices"
    ))
    changed = 0
    for r in rows:
        dev = r["device_id"]
        tts_type = r["tts_type"] or DEFAULT_PROVIDERS["tts"]
        tts_raw = r["tts_config"]
        try:
            import json
            tts_cfg = json.loads(tts_raw) if isinstance(tts_raw, str) else (tts_raw or {})
        except Exception:
            tts_cfg = {}
        tts_blocks = normalize_provider_blocks(tts_cfg, tts_type)

        llm_type = r["llm_type"] or DEFAULT_PROVIDERS["llm"]
        try:
            import json
            llm_cfg = json.loads(r["llm_config"]) if isinstance(r["llm_config"], str) else (r["llm_config"] or {})
        except Exception:
            llm_cfg = {}
        llm_blocks = normalize_provider_blocks(llm_cfg, llm_type)
        flat = {
            k: v
            for k, v in (
                ("api_key", r["llm_api_key"]),
                ("base_url", r["llm_base_url"]),
                ("model", r["llm_model"]),
            )
            if v
        }
        if flat:
            cur = dict(llm_blocks.get(llm_type) or {})
            for k, v in flat.items():
                cur.setdefault(k, v)
            llm_blocks[llm_type] = cur

        tts_need = bool(tts_cfg) and not is_blocked(tts_cfg)
        llm_need = bool(llm_blocks) and (not is_blocked(llm_cfg) or bool(flat))
        if not (tts_need or llm_need):
            print(f"  = {dev} 已是分块结构，跳过")
            continue

        print(f"  ~ {dev}")
        if tts_need:
            print(f"      tts_config -> providers={list(tts_blocks)}")
        if llm_need:
            print(f"      llm_config -> providers={list(llm_blocks)}")

        if not args.dry_run:
            import json
            conn.execute(
                "UPDATE devices SET tts_config = ?, llm_config = ? WHERE device_id = ?",
                (
                    json.dumps(tts_blocks, ensure_ascii=False),
                    json.dumps(llm_blocks, ensure_ascii=False),
                    dev,
                ),
            )
        changed += 1

    if not args.dry_run:
        conn.commit()
    conn.close()
    print(f"完成：{changed} 台设备{'（dry-run 未写库）' if args.dry_run else '已迁移'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
