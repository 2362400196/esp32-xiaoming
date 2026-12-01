"""小游戏插件：在设备上运行 SD 卡里的 Lua 单键游戏。

游戏来源有两处：
1. 内置：本插件 lua/ 目录下的 .lua（随服务端发布）
2. 用户上传：data/games/library/ 下的 .lua + index.json（所有人可见，插件页可上传/查看/下载）

进入游戏模式后设备屏幕显示游戏菜单：A 开始 / B 下一个 / 长按 BOOT 退出。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
from pathlib import Path

from src.use_cases._plugin_helpers import get_logger, request_device_result, send_device_command
from src.use_cases.tools_system import tool

logger = get_logger(__name__)

LUA_DIR = Path(__file__).resolve().parent / "lua"
EBOOK_DIR = Path(__file__).resolve().parent / "ebook"
DEVICE_DIR = "/sdcard/games"
EBOOK_DEVICE_DIR = "/sdcard/ebook"
BOOK_DEVICE_DIR = "/sdcard/books"


def _read_book_text(p: Path) -> str:
    """读取书籍文本：优先 UTF-8，老式中文 txt 回退 GB18030。"""
    raw = p.read_bytes()
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")

CHUNK_BYTES = 1800  # 设备单次 sd_write 上限 4096 字节，按 UTF-8 字节切分并留余量
BULK_CHUNK_BYTES = 4000  # 书籍等大文件：贴近上限，减少往返次数

# 上传限制
MAX_UPLOAD_BYTES = 16 * 1024
NAME_RE = re.compile(r"^[a-z0-9_]{1,24}$")
# Windows 保留名 + 设备菜单自身文件
RESERVED_NAMES = {"menu", "titles", "store"} | {f"com{i}" for i in range(1, 10)} | {
    f"lpt{i}" for i in range(1, 10)
} | {"con", "prn", "aux", "nul"}
ALLOWED_MODULES = {"lvgl", "keys", "delay", "system", "storage", "sound"}
BLOCKED_TOKENS = (
    "os.", "io.", "loadstring", "load(", "dofile(",
    "setfenv", "getfenv", "collectgarbage(",
)
BUILTIN_TITLES = {
    "flappy": "像素小鸟",
    "timing": "节奏点击",
    "reaction": "反应速度",
    "dino": "像素恐龙",
    "stack": "叠叠乐",
    "catch": "接礼物",
    "snake": "转弯蛇",
    "jump": "跳一跳",
    "fishing": "像素钓鱼",
    "hoop": "单键投篮",
    "shooter": "像素射击",
    "balance": "平衡球",
    "whack": "敲地鼠",
    "memory": "记忆闪烁",
    "plane": "飞机大战",
    "gomoku": "五子棋",
    "birds": "愤怒的小鸟",
    "xiangqi": "中国象棋",
}

# 串行化设备写入，避免 sd_write 的 future 槽位互相覆盖
_install_lock = asyncio.Lock()
_index_lock = asyncio.Lock()


# ============================================================
#  游戏库（服务端）
# ============================================================

def _library_dir() -> Path:
    """用户上传的游戏库目录：<项目根>/data/games/library"""
    try:
        from src.infrastructure.plugin_loader import _PROJECT_ROOT

        return Path(_PROJECT_ROOT) / "data" / "games" / "library"
    except Exception:
        return Path(__file__).resolve().parents[3] / "data" / "games" / "library"


def _index_path() -> Path:
    return _library_dir() / "index.json"


def _load_index() -> dict:
    try:
        data = json.loads(_index_path().read_text("utf-8"))
        if isinstance(data, dict) and isinstance(data.get("games"), dict):
            return data
    except Exception:
        pass
    return {"games": {}}


def _save_index(data: dict) -> None:
    """原子写 index.json（临时文件 + os.replace）"""
    d = _library_dir()
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / ".index.json.tmp"
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
    os.replace(tmp, _index_path())


# lua/ 目录里不是游戏的脚本：菜单、商店、中文名映射、游戏公共库
NON_GAME_SCRIPTS = {"menu", "store", "titles", "gamekit"}


def _builtin_names() -> set[str]:
    if not LUA_DIR.is_dir():
        return set()
    return {f.stem for f in LUA_DIR.glob("*.lua") if f.stem not in NON_GAME_SCRIPTS}


def _split_chunks(content: str, limit: int = CHUNK_BYTES) -> list[str]:
    """按 UTF-8 字节数切分，避免把中文字符截断成半个。"""
    chunks: list[str] = []
    buf: list[str] = []
    size = 0
    for ch in content:
        n = len(ch.encode("utf-8"))
        if size + n > limit and buf:
            chunks.append("".join(buf))
            buf, size = [], 0
        buf.append(ch)
        size += n
    if buf:
        chunks.append("".join(buf))
    return chunks or [""]


def _safe_name(game: str) -> str:
    name = (game or "").strip()
    if name.endswith(".lua"):
        name = name[:-4]
    name = name.replace("\\", "/").split("/")[-1]
    return name


def _validate_upload(name: str, title: str, description: str, content: str) -> str | None:
    """基础校验，返回错误文案；通过返回 None。"""
    if not NAME_RE.match(name or ""):
        return "游戏 id 只能用小写字母、数字、下划线，长度 1-24"
    if name in RESERVED_NAMES:
        return "该 id 是保留名，请换一个"
    if name in _builtin_names():
        return "和系统内置游戏重名，请换一个 id"
    if not (title or "").strip():
        return "请填写中文名"
    if len(title.strip()) > 20:
        return "中文名最多 20 个字"
    if len(description or "") > 100:
        return "描述最多 100 个字"
    raw = (content or "").encode("utf-8")
    if not raw:
        return "源码不能为空"
    if len(raw) > MAX_UPLOAD_BYTES:
        return f"源码不能超过 {MAX_UPLOAD_BYTES // 1024}KB"
    low = content.lower()
    for tok in BLOCKED_TOKENS:
        if tok in low:
            return f"源码包含不允许的调用：{tok}"
    for mod in re.findall(r'require\s*[\(\s]\s*["\']([^"\']+)["\']', content):
        if mod not in ALLOWED_MODULES:
            return f"不允许 require(\"{mod}\")，只能使用 lvgl/keys/delay/system/storage/sound"
    return None


def _all_games() -> list[dict]:
    """内置 + 上传，统一结构。"""
    items: list[dict] = []
    for f in sorted(LUA_DIR.glob("*.lua")):
        if f.stem in NON_GAME_SCRIPTS:
            continue
        name = f.stem
        items.append({
            "name": name,
            "title": BUILTIN_TITLES.get(name, name),
            "description": "系统内置",
            "author": "系统",
            "size": f.stat().st_size,
            "updated": int(f.stat().st_mtime),
            "builtin": True,
            "author_id": "",
        })
    lib = _load_index().get("games", {})
    for name, meta in lib.items():
        p = _library_dir() / f"{name}.lua"
        if not p.is_file():
            continue
        items.append({
            "name": name,
            "title": meta.get("title") or name,
            "description": meta.get("desc") or "",
            "author": meta.get("author") or "匿名",
            "size": p.stat().st_size,
            "updated": meta.get("updated") or 0,
            "builtin": False,
            "author_id": meta.get("author_id") or "",
        })
    items.sort(key=lambda x: (0 if x["builtin"] else 1, x["name"]))
    return items


def _find_game(name: str) -> dict | None:
    for g in _all_games():
        if g["name"] == name:
            return g
    return None


def _read_source(name: str) -> str | None:
    builtin = LUA_DIR / f"{name}.lua"
    if builtin.is_file():
        return builtin.read_text("utf-8")
    p = _library_dir() / f"{name}.lua"
    if p.is_file():
        return p.read_text("utf-8")
    return None


def _collect_titles() -> dict[str, str]:
    titles = dict(BUILTIN_TITLES)
    for name, meta in _load_index().get("games", {}).items():
        t = (meta or {}).get("title")
        if t:
            titles[name] = t
    return titles


def _titles_lua(titles: dict[str, str]) -> str:
    lines = ["-- 自动生成：游戏中文名，请勿手改", "return {"]
    for k, v in titles.items():
        safe = str(v).replace("\\", "\\\\").replace('"', '\\"')
        lines.append(f'  ["{k}"] = "{safe}",')
    lines.append("}")
    return "\n".join(lines) + "\n"


# ============================================================
#  设备侧写入
# ============================================================

def _resolve_tool_manager(device_id: str):
    """取设备真实会话的 tool_manager（带 channel，能真正下发指令）。"""
    try:
        from src.use_cases._plugin_helpers import get_device_registry

        registry = get_device_registry()
        entry = registry.resolve(device_id) if registry else None
        if isinstance(entry, dict):
            return entry.get("tool_manager")
    except Exception as e:
        logger.warning(f"[games] 解析设备 tool_manager 失败: {e}")
    return None


async def _push_lua(tool_manager, name: str, content: str) -> bool:
    """分块写入 /games/<name>.lua，必要时整文件重试（首块截断重写）。"""
    target = f"/games/{name}.lua"
    for _attempt in range(3):
        ok = True
        for idx, chunk in enumerate(_split_chunks(content)):
            payload = json.dumps(
                {"path": target, "content": chunk, "append": idx > 0},
                ensure_ascii=False,
            )
            result, status, _detail = await request_device_result(
                tool_manager, "sd_write", "_pending_device_state_future",
                timeout=10.0, data=payload,
            )
            if not (status == "ok" and result.startswith("sd_write=ok")):
                ok = False
                break
            await asyncio.sleep(0.1)
        if ok:
            return True
        await asyncio.sleep(0.4)
    return False


async def _push_file(tool_manager, target: str, content: str,
                     chunk_bytes: int = BULK_CHUNK_BYTES) -> bool:
    """分块写入任意路径（电子书脚本/书籍），失败整文件重试。"""
    for _attempt in range(3):
        ok = True
        for idx, chunk in enumerate(_split_chunks(content, chunk_bytes)):
            payload = json.dumps(
                {"path": target, "content": chunk, "append": idx > 0},
                ensure_ascii=False,
            )
            result, status, _detail = await request_device_result(
                tool_manager, "sd_write", "_pending_device_state_future",
                timeout=15.0, data=payload,
            )
            if not (status == "ok" and result.startswith("sd_write=ok")):
                ok = False
                break
        if ok:
            return True
        await asyncio.sleep(0.4)
    return False


async def _push_book(tool_manager, p: Path, target: str) -> bool:
    """书籍优先让设备 HTTP 直下（大文件秒级），失败再退回分块写入。"""
    from urllib.parse import quote

    url = f"/api/v1/plugins/games/content/books/{quote(p.name)}"
    payload = json.dumps({"url": url, "path": target}, ensure_ascii=False)
    result, status, detail = await request_device_result(
        tool_manager, "sd_download", "_pending_device_state_future",
        timeout=300.0, data=payload,
    )
    if status == "ok" and result and result.startswith("sd_download=ok"):
        return True
    logger.warning(f"[ebook] HTTP 直下失败（{status}/{detail}/{result}），退回分块写入")
    return await _push_file(tool_manager, target, _read_book_text(p))


async def _sd_sizes(tool_manager, path: str = "/games") -> dict[str, int]:
    """读取指定目录下文件的实际字节数，用于安装后校验。"""
    result, status, _ = await request_device_result(
        tool_manager, "sd_list", "_pending_device_state_future", timeout=8.0, data=path,
    )
    sizes: dict[str, int] = {}
    if status != "ok" or not result.startswith("sd_list=path="):
        return sizes
    for part in result.split(";"):
        if part.startswith("item="):
            fields = part[len("item="):].split("|")
            if len(fields) >= 3 and fields[1] == "file":
                try:
                    sizes[fields[0]] = int(fields[2] or 0)
                except ValueError:
                    pass
    return sizes


async def _ensure_owner(device_id: str, user) -> bool:
    if user is None:
        return False
    try:
        from src.infrastructure.routes._deps import check_device_owner

        return await check_device_owner(device_id, user)
    except Exception as e:
        logger.warning(f"[games] 设备归属校验失败: {e}")
        return False


# ============================================================
#  AI 工具（对话里使用）
# ============================================================

@tool()
async def enter_game_menu(tool_manager=None) -> str:
    """进入游戏模式并显示 SD 卡里的游戏菜单（等同长按设备 BOOT 键）。
    当用户说"进入游戏模式"、"打开游戏菜单"、"我要玩游戏"时调用。"""
    err = await send_device_command(tool_manager, "game_mode", "on")
    if err:
        return f"进入游戏模式指令已生成（{err}）"
    return "已进入游戏模式，屏幕显示游戏菜单：A 开始 / B 下一个 / 长按 BOOT 退出"


@tool()
async def exit_game_mode(tool_manager=None) -> str:
    """退出游戏模式，恢复 A/B 键调音量（等同长按设备 BOOT 键）。
    当用户说"退出游戏"、"不玩了"、"结束游戏"时调用。"""
    err = await send_device_command(tool_manager, "game_mode", "off")
    if err:
        return f"退出游戏模式指令已生成（{err}）"
    return "已退出游戏模式"


@tool()
async def open_ebook(tool_manager=None) -> str:
    """打开电子书书架（阅读器首页）。
    当用户说"打开电子书"、"我要看书"、"进阅读器"、"打开书架"时调用。
    若设备提示没有书，先调用 install_ebooks 安装阅读器和内置书籍。"""
    path = f"{EBOOK_DEVICE_DIR}/books.lua"
    err = await send_device_command(tool_manager, "game_mode", f"play:{path}")
    if err:
        return f"打开电子书指令已生成（{err}）"
    return "已打开电子书书架：A/B 选书，BOOT 打开/进入，长按 BOOT 退出"


@tool()
async def list_games(tool_manager=None) -> str:
    """列出设备 SD 卡 /sdcard/games 目录里可玩的游戏。
    当用户问"有什么游戏"、"能玩什么"时调用。"""
    result, status, detail = await request_device_result(
        tool_manager, "sd_list", "_pending_device_state_future", timeout=5.0, data="/games",
    )
    if status != "ok":
        return detail if status == "offline" else "读取游戏列表超时，请确认设备在线且插了 SD 卡"
    if result == "sd_list=unmounted":
        return "设备没有插 SD 卡，读不到游戏"

    games = []
    for part in result.split(";"):
        if part.startswith("item="):
            fields = part[len("item="):].split("|")
            if len(fields) >= 2 and fields[0].endswith(".lua") and fields[0] not in ("menu.lua", "titles.lua"):
                games.append(fields[0][:-4])
    if not games:
        return "SD 卡 /games 目录里还没有游戏，可以说\"安装游戏\"让我写进去"
    return "可以玩的游戏：" + "、".join(sorted(games))


@tool()
async def play_game(game: str, tool_manager=None) -> str:
    """直接开始玩某个游戏（会自动进入游戏模式）。
    game 为游戏名，如 "flappy"、"timing"、"reaction"；不确定名字时先调用 list_games。"""
    name = _safe_name(game)
    if not name:
        return "请告诉我游戏名称，可先调用 list_games 查看"
    path = f"{DEVICE_DIR}/{name}.lua"
    err = await send_device_command(tool_manager, "game_mode", f"play:{path}")
    if err:
        return f"启动游戏指令已生成（{err}）"
    return f"已开始游戏 {name}：A 键操作，长按 BOOT 退出"


@tool()
async def install_games(tool_manager=None) -> str:
    """把内置小游戏和已上传到游戏库的小游戏写入设备 SD 卡（会覆盖同名文件）。
    当用户说"安装游戏"、"把游戏放到 SD 卡"时调用。"""
    games = _all_games()
    if not games:
        return "服务端没有可安装的游戏"

    async with _install_lock:
        expect: dict[str, int] = {}
        failed: list[str] = []
        for g in games:
            content = _read_source(g["name"])
            if content is None:
                failed.append(g["name"])
                continue
            expect[g["name"] + ".lua"] = len(content.encode("utf-8"))
            if not await _push_lua(tool_manager, g["name"], content):
                failed.append(g["name"])

        # 中文名映射（菜单据此显示）
        titles = _collect_titles()
        expect["titles.lua"] = len(_titles_lua(titles).encode("utf-8"))
        if not await _push_lua(tool_manager, "titles", _titles_lua(titles)):
            failed.append("titles")

        # 菜单脚本本身（不在游戏列表里，但需要随安装一起更新）
        menu_src = LUA_DIR / "menu.lua"
        if menu_src.is_file():
            menu_text = menu_src.read_text("utf-8")
            expect["menu.lua"] = len(menu_text.encode("utf-8"))
            if not await _push_lua(tool_manager, "menu", menu_text):
                failed.append("menu")

        sizes = await _sd_sizes(tool_manager)

    mismatched = [n for n, sz in expect.items() if n in sizes and sizes[n] != sz]
    missing = [n for n in expect if n not in sizes]
    ok_count = len(games) - len([f for f in failed if f != "titles"])

    if failed or mismatched:
        names = "、".join(sorted(set(failed) | {n[:-4] for n in mismatched} | {n[:-4] for n in missing}))
        return f"安装未完成：成功 {ok_count}/{len(games)}，失败或大小不符：{names}。再说一次\"安装游戏\"可重试"
    if missing:
        logger.info(f"[games] 以下文件未出现在 sd_list 中（可能超出列表上限）：{missing}")
    return f"已安装并校验通过 {ok_count} 个游戏（含用户上传）：{'、'.join(g['name'] for g in games)}"


@tool()
async def install_ebooks(tool_manager=None) -> str:
    """把电子书阅读器脚本和内置书籍写入设备 SD 卡
    （脚本 → /sdcard/ebook，书籍 → /sdcard/books，会覆盖同名文件）。
    当用户说"安装电子书"、"把书放到 SD 卡"时调用。"""
    scripts = sorted(EBOOK_DIR.glob("*.lua"))
    books = sorted((EBOOK_DIR / "books").glob("*.txt"))
    if not scripts and not books:
        return "服务端没有可安装的电子书"

    async with _install_lock:
        expect: dict[str, int] = {}
        failed: list[str] = []
        for p in scripts:
            content = p.read_text("utf-8")
            target = f"{EBOOK_DEVICE_DIR}/{p.name}"
            expect[target] = len(content.encode("utf-8"))
            if not await _push_file(tool_manager, target, content,
                                    chunk_bytes=CHUNK_BYTES):
                failed.append(p.name)
        for p in books:
            content = _read_book_text(p)
            target = f"{BOOK_DEVICE_DIR}/{p.name}"
            expect[target] = len(content.encode("utf-8"))
            logger.info(f"[ebook] 写入 {p.name}（{expect[target]} 字节）")
            if not await _push_book(tool_manager, p, target):
                failed.append(p.name)

        sizes: dict[str, int] = {}
        for d in (EBOOK_DEVICE_DIR, BOOK_DEVICE_DIR):
            for name, sz in (await _sd_sizes(tool_manager, d)).items():
                sizes[f"{d}/{name}"] = sz

    bad = [t for t, sz in expect.items() if sizes.get(t) != sz]
    if failed or bad:
        names = "、".join(sorted({Path(t).name for t in bad} | set(failed)))
        return f"电子书安装未完成，失败或大小不符：{names}。再说一次\"安装电子书\"可重试"
    return (f"已安装电子书：阅读器脚本 {len(scripts)} 个，"
            f"书籍 {len(books)} 本（{'、'.join(p.stem for p in books)}）")


# ============================================================
#  插件前端 API（/api/v1/plugins/games/exec）
# ============================================================

async def list_library(user=None) -> dict:
    uid = getattr(user, "id", "")
    items = []
    for g in _all_games():
        items.append({
            "name": g["name"],
            "title": g["title"],
            "description": g["description"],
            "author": g["author"],
            "size": g["size"],
            "updated": g["updated"],
            "builtin": g["builtin"],
            "mine": bool(uid) and g["author_id"] == uid,
        })
    return {
        "ok": True,
        "games": items,
        "is_admin": getattr(user, "role", "") == "admin",
    }


async def get_source(name: str, user=None) -> dict:
    name = _safe_name(name)
    if not name:
        return {"ok": False, "message": "缺少游戏名"}
    if _find_game(name) is None:
        return {"ok": False, "message": "游戏不存在"}
    content = _read_source(name)
    if content is None:
        return {"ok": False, "message": "源码文件丢失"}
    return {"ok": True, "name": name, "content": content}


async def upload_game(name: str, title: str = "", description: str = "", content: str = "", user=None) -> dict:
    if user is None:
        return {"ok": False, "message": "请先登录"}
    name = _safe_name(name)
    err = _validate_upload(name, title, description, content)
    if err:
        return {"ok": False, "message": err}

    author = getattr(user, "nickname", "") or "匿名"
    uid = getattr(user, "id", "")
    async with _index_lock:
        data = _load_index()
        exist = (data.get("games") or {}).get(name)
        if exist and exist.get("author_id") != uid and getattr(user, "role", "") != "admin":
            return {"ok": False, "message": f"「{name}」已被 {exist.get('author') or '其他用户'} 上传，请换个 id"}

        d = _library_dir()
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{name}.lua").write_text(content, "utf-8")
        data.setdefault("games", {})[name] = {
            "title": title.strip(),
            "desc": (description or "").strip(),
            "author": author,
            "author_id": uid,
            "size": len(content.encode("utf-8")),
            "updated": int(time.time()),
        }
        _save_index(data)

    logger.info(f"[games] 用户 {author}({uid}) 上传游戏 {name}（{len(content.encode('utf-8'))} 字节）")
    return {"ok": True, "message": f"「{title.strip()}」已上传，所有人可见"}


async def update_game(name: str, content: str = "", title: str = "", description: str = "", user=None) -> dict:
    """保存对自己上传的游戏源码的修改（内置游戏不可改）。"""
    if user is None:
        return {"ok": False, "message": "请先登录"}
    name = _safe_name(name)
    if name in _builtin_names():
        return {"ok": False, "message": "系统内置游戏不能编辑，可以下载后改个名字重新上传"}
    if not NAME_RE.match(name):
        return {"ok": False, "message": "游戏不存在"}

    async with _index_lock:
        data = _load_index()
        meta = (data.get("games") or {}).get(name)
        if not meta:
            return {"ok": False, "message": "游戏不存在"}
        uid = getattr(user, "id", "")
        if meta.get("author_id") != uid and getattr(user, "role", "") != "admin":
            return {"ok": False, "message": "只能编辑自己上传的游戏"}

        new_title = (title or meta.get("title") or "").strip()
        new_desc = description if description else (meta.get("desc") or "")
        err = _validate_upload(name, new_title, new_desc, content)
        if err:
            return {"ok": False, "message": err}

        p = _library_dir() / f"{name}.lua"
        if not p.is_file():
            return {"ok": False, "message": "源码文件丢失"}
        p.write_text(content, "utf-8")
        meta.update({
            "title": new_title,
            "desc": new_desc,
            "size": len(content.encode("utf-8")),
            "updated": int(time.time()),
        })
        _save_index(data)

    return {"ok": True, "message": "已保存，重新安装到设备后生效"}


async def delete_game(name: str, user=None) -> dict:
    if user is None:
        return {"ok": False, "message": "请先登录"}
    name = _safe_name(name)
    if name in _builtin_names():
        return {"ok": False, "message": "系统内置游戏不能删除"}
    async with _index_lock:
        data = _load_index()
        meta = (data.get("games") or {}).get(name)
        if not meta:
            return {"ok": False, "message": "游戏不存在"}
        uid = getattr(user, "id", "")
        if meta.get("author_id") != uid and getattr(user, "role", "") != "admin":
            return {"ok": False, "message": "只能删除自己上传的游戏"}
        data["games"].pop(name, None)
        _save_index(data)
        p = _library_dir() / f"{name}.lua"
        if p.is_file():
            p.unlink()
    logger.info(f"[games] 删除游戏 {name}")
    return {"ok": True, "message": "已删除"}


async def install_to_device(device_id: str, names: list[str] | None = None, user=None) -> dict:
    """把选中的游戏安装到指定设备 SD 卡（会自动写入中文名映射）。"""
    if user is None:
        return {"ok": False, "message": "请先登录"}
    device_id = (device_id or "").strip()
    if not device_id:
        return {"ok": False, "message": "请选择设备"}
    if not await _ensure_owner(device_id, user):
        return {"ok": False, "message": "该设备不属于当前账号"}

    all_games = _all_games()
    by_name = {g["name"]: g for g in all_games}
    want = [n for n in (names or []) if n in by_name]
    if not want:
        want = [g["name"] for g in all_games]

    tm = _resolve_tool_manager(device_id)
    if tm is None:
        return {"ok": False, "message": "设备离线，请开机并联网后再安装"}

    async with _install_lock:
        expect: dict[str, int] = {}
        failed: list[str] = []
        for name in want:
            content = _read_source(name)
            if content is None:
                failed.append(name)
                continue
            expect[f"{name}.lua"] = len(content.encode("utf-8"))
            if not await _push_lua(tm, name, content):
                failed.append(name)

        titles_text = _titles_lua(_collect_titles())
        expect["titles.lua"] = len(titles_text.encode("utf-8"))
        if not await _push_lua(tm, "titles", titles_text):
            failed.append("titles")

        sizes = await _sd_sizes(tm)

    mismatched = [n for n, sz in expect.items() if n in sizes and sizes[n] != sz]
    ok_names = [n for n in want if n not in failed]
    if failed or mismatched:
        bad = "、".join(sorted(set(failed) | {n[:-4] for n in mismatched}))
        return {
            "ok": False,
            "message": f"安装未完成，失败：{bad}（可重试）",
            "installed": ok_names,
            "failed": failed,
        }
    return {
        "ok": True,
        "message": f"已安装 {len(ok_names)} 个游戏到设备",
        "installed": ok_names,
        "failed": [],
    }


async def list_device_games(device_id: str, user=None) -> dict:
    if user is None:
        return {"ok": False, "message": "请先登录"}
    if not await _ensure_owner(device_id, user):
        return {"ok": False, "message": "该设备不属于当前账号"}
    tm = _resolve_tool_manager(device_id)
    if tm is None:
        return {"ok": False, "message": "设备离线"}
    result, status, detail = await request_device_result(
        tm, "sd_list", "_pending_device_state_future", timeout=6.0, data="/games",
    )
    if status != "ok":
        return {"ok": False, "message": detail or "读取超时"}
    names = []
    for part in result.split(";"):
        if part.startswith("item="):
            fields = part[len("item="):].split("|")
            if len(fields) >= 2 and fields[0].endswith(".lua") and fields[0] not in ("menu.lua", "titles.lua"):
                names.append(fields[0][:-4])
    return {"ok": True, "games": sorted(names)}


# 供 /api/v1/plugins/games/exec 调用（方法名 → 可调用对象）
frontend_api = {
    "list_games": list_library,
    "get_source": get_source,
    "upload_game": upload_game,
    "update_game": update_game,
    "delete_game": delete_game,
    "install_to_device": install_to_device,
    "list_device_games": list_device_games,
}
