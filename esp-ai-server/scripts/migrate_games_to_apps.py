"""一次性迁移：games 插件内容 → data/apps 统一应用商店。

把 src/plugins/games 里的 18 个游戏 + 日历 + 电子书阅读器，以及
data/games/library 用户上传的游戏，全部转成 data/apps/<id>/ 应用包：

    data/apps/<id>/
        manifest.json    {id,title,version,category,desc,author,icon,entry}
        store_meta.json  {published,featured,created_at,updated_at}
        <id>.lua         设备端脚本（平铺同步到 /sdcard/games/<id>.lua）
        cover_<id>.bin   设备端封面（112x112 RGB565A8，可选）
        icon.png         Web 商店图标（由 cover bin 反转，可选）
        ...其他资源文件

系统脚本（menu/store/apps/gamekit.lua）不迁：它们不是应用，挪到
data/apps/_device/ 由设备端商店端点统一下发（见 routes/device_store.py）。
titles.lua（中文名映射）不再落盘，端点按 manifest 动态生成。

幂等：已存在的 app 目录跳过（除非 --force）。用户上传游戏始终重新导入
（源文件仍保留在 data/games/library 作为备份，确认无问题后可手动删）。

用法:
    python scripts/migrate_games_to_apps.py [--force]
"""
from __future__ import annotations

import json
import shutil
import struct
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GAMES_DIR = ROOT / "src" / "plugins" / "games"
LUA_DIR = GAMES_DIR / "lua"
STORE_JSON = GAMES_DIR / "store.json"
EBOOK_DIR = GAMES_DIR / "ebook"
LIBRARY_DIR = ROOT / "data" / "games" / "library"
APPS_DIR = ROOT / "data" / "apps"
DEVICE_DIR = APPS_DIR / "_device"

# 系统脚本：跟随设备端商店基础设施下发，不属于任何应用
SYSTEM_SCRIPTS = ["menu.lua", "store.lua", "apps.lua", "gamekit.lua"]
NON_GAME = {"menu", "store", "titles", "gamekit", "apps"}


def read_json(p: Path, default=None):
    try:
        return json.loads(p.read_text("utf-8"))
    except Exception:
        return default


def write_json(p: Path, data: dict) -> None:
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def bin_to_png(bin_path: Path, png_path: Path, side: int = 112) -> bool:
    """RGB565A8 裸图 → PNG（Web 商店图标用）。失败返回 False。"""
    try:
        from PIL import Image
    except ImportError:
        print("  [跳过图标] 未安装 Pillow：pip install pillow")
        return False
    size = bin_path.stat().st_size
    if size != side * side * 3:  # 2 字节 RGB565 + 1 字节 A8
        print(f"  [跳过图标] {bin_path.name} 大小 {size} 与 {side}x{side} RGB565A8 不符")
        return False
    raw = bin_path.read_bytes()
    rgb565 = raw[: side * side * 2]
    alpha = raw[side * side * 2:]
    img = Image.new("RGBA", (side, side))
    px = img.load()
    for i in range(side * side):
        c0, c1 = rgb565[i * 2], rgb565[i * 2 + 1]
        r = (c0 >> 3) & 0x1F
        g = ((c0 & 0x07) << 3) | ((c1 >> 5) & 0x07)
        b = c1 & 0x1F
        px[i % side, i // side] = ((r << 3) | (r >> 2), (g << 2) | (g >> 4), (b << 3) | (b >> 2), alpha[i])
    img.save(png_path)
    return True


def make_app(app_id: str, title: str, category: str, desc: str, author: str,
             lua_src: Path, cover: Path | None, featured: bool = False,
             force: bool = False, extra_files: list[tuple[Path, str]] | None = None) -> None:
    app_dir = APPS_DIR / app_id
    if app_dir.is_dir() and not force:
        print(f"  [跳过] {app_id}（已存在，--force 可覆盖）")
        return
    app_dir.mkdir(parents=True, exist_ok=True)

    now = int(time.time())
    manifest = {
        "id": app_id,
        "title": title,
        "version": "1.0.0",
        "category": category,
        "desc": desc,
        "author": author,
        "entry": lua_src.name,
    }
    write_json(app_dir / "manifest.json", manifest)
    write_json(app_dir / "store_meta.json", {
        "published": True,
        "featured": featured,
        "created_at": now,
        "updated_at": now,
    })

    shutil.copy2(lua_src, app_dir / lua_src.name)
    if cover is not None and cover.is_file():
        shutil.copy2(cover, app_dir / cover.name)
        bin_to_png(cover, app_dir / "icon.png",
                   side=112 if category == "game" else 112)
        manifest["icon"] = "icon.png"
        write_json(app_dir / "manifest.json", manifest)
    for src, rel in (extra_files or []):
        dst = app_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_file():
            shutil.copy2(src, dst)
        elif src.is_dir():
            shutil.copytree(src, dst, dirs_exist_ok=True)
    print(f"  [完成] {app_id}（{title}，{category}）")


def main() -> None:
    force = "--force" in sys.argv
    APPS_DIR.mkdir(parents=True, exist_ok=True)

    meta = read_json(STORE_JSON, {}) or {}
    pre = set(meta.get("preinstalled") or [])
    catalog: dict[str, tuple[str, dict]] = {}
    for category, key in (("game", "games"), ("tool", "apps")):
        for gid, m in (meta.get(key) or {}).items():
            catalog[gid] = (category, m or {})

    print("== 1/4 内置游戏与软件 ==")
    for p in sorted(LUA_DIR.glob("*.lua")):
        gid = p.stem
        if gid in NON_GAME:
            continue
        category, m = catalog.get(gid, ("game", {}))
        make_app(
            app_id=gid,
            title=m.get("title") or gid,
            category=category,
            desc=m.get("desc") or "",
            author="系统",
            lua_src=p,
            cover=LUA_DIR / f"cover_{gid}.bin",
            featured=gid in pre,
            force=force,
        )

    print("== 2/4 用户上传游戏（data/games/library） ==")
    index = read_json(LIBRARY_DIR / "index.json", {}) or {}
    for gid, m in (index.get("games") or {}).items():
        src = LIBRARY_DIR / f"{gid}.lua"
        if not src.is_file():
            continue
        make_app(
            app_id=gid,
            title=m.get("title") or gid,
            category="game",
            desc=m.get("desc") or "",
            author=m.get("author") or "匿名",
            lua_src=src,
            cover=None,
            featured=False,
            force=True,   # 用户上传始终重新导入
        )

    print("== 3/4 电子书（阅读器 + 书籍） ==")
    if EBOOK_DIR.is_dir():
        make_app(
            app_id="ebook",
            title="电子书",
            category="reader",
            desc="单键阅读器：A/B 翻页，书架选书",
            author="系统",
            lua_src=EBOOK_DIR / "books.lua",
            cover=None,
            featured=False,
            force=force,
            extra_files=[
                (EBOOK_DIR / "reader.lua", "reader.lua"),
                (EBOOK_DIR / "books", "books"),
            ],
        )
        # 多文件应用：不走 /games 平铺视图（语音工具装到 /sdcard/ebook）
        mp = APPS_DIR / "ebook" / "manifest.json"
        m = read_json(mp, {})
        if m:
            m["device_flat"] = False
            write_json(mp, m)

    print("== 4/4 系统脚本 → data/apps/_device ==")
    DEVICE_DIR.mkdir(parents=True, exist_ok=True)
    for name in SYSTEM_SCRIPTS:
        src = LUA_DIR / name
        if src.is_file():
            shutil.copy2(src, DEVICE_DIR / name)
            print(f"  [完成] {name}")
    print("\n迁移完成。应用列表：")
    for d in sorted(APPS_DIR.iterdir()):
        if d.is_dir() and not d.name.startswith((".", "_")):
            m = read_json(d / "manifest.json", {}) or {}
            print(f"  {d.name:12s} {m.get('title','')} [{m.get('category','')}]")


if __name__ == "__main__":
    main()
