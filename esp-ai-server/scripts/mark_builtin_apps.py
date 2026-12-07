"""给系统内置应用打 builtin 标记（幂等）。

背景：games 插件合并进应用商店时迁移过来的应用（游戏/日历/电子书等）
属于系统内置内容，不是用户脚本——不应出现在开发者页「Lua 脚本」通道
（不可编辑/删除/在线运行），只应通过应用商店分发安装。

判定规则：manifest.author == "系统"（迁移脚本统一写入）→ store_meta.builtin = true。
用户经 /api/v1/lua/dev/scripts 新建的脚本 author 为 "developer"，不受影响。

用法：python scripts/mark_builtin_apps.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.infrastructure.routes.app_store import APP_STORE_DIR, _read_manifest, ensure_apps_dir


def main() -> None:
    ensure_apps_dir()
    marked = skipped = 0
    for app_dir in sorted(APP_STORE_DIR.iterdir()):
        if not app_dir.is_dir() or app_dir.name.startswith("."):
            continue
        manifest = _read_manifest(app_dir)
        if manifest is None:
            continue
        meta_path = app_dir / "store_meta.json"
        meta = {}
        if meta_path.is_file():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except Exception:
                meta = {}
        is_builtin = manifest.get("author") == "系统"
        if not is_builtin and "builtin" in meta:
            # 已有标记的尊重原值
            continue
        target = bool(is_builtin)
        if meta.get("builtin") == target:
            continue
        meta["builtin"] = target
        meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        if target:
            marked += 1
            print(f"  builtin=true  {app_dir.name}")
        else:
            skipped += 1
            print(f"  builtin=false {app_dir.name}")
    print(f"完成：标记内置 {marked} 个，清除/显式用户 {skipped} 个")


if __name__ == "__main__":
    main()
