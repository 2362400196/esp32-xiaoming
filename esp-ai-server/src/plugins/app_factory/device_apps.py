"""设备应用工具：游戏模式 / 电子书 / 应用安装（原 games 插件的语音入口）。

games 插件退役后，这些对话工具并入应用工厂（应用的核心插件）。
应用内容统一存放在 data/apps/<id>/（见 routes/device_store.py）：

    - 游戏/日历：entry=<id>.lua，安装到设备 /games/<id>.lua（平铺，
      菜单与商店脚本按文件名加载），中文名映射 titles.lua 由 manifest 动态生成
    - 电子书：data/apps/ebook/（books.lua + reader.lua + books/*.txt），
      脚本装到 /sdcard/ebook，书籍装到 /sdcard/books
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path

from src.use_cases._plugin_helpers import (
    get_logger, request_device_result, send_device_command,
)
from src.use_cases.tools_system import tool

logger = get_logger(__name__)

APPS_DIR = Path(__file__).resolve().parents[3] / "data" / "apps"
META_FILE = "store_meta.json"

# 全量安装时总结里最多列几个应用名（念出来太长没人听得懂）
_SUMMARY_NAME_LIMIT = 4

CHUNK_BYTES = 1800        # 设备单次 sd_write 上限 4096 字节，按 UTF-8 字节切分留余量
BULK_CHUNK_BYTES = 4000   # 书籍等大文件：贴近上限，减少往返次数

DEVICE_GAMES_DIR = "/games"
EBOOK_DEVICE_DIR = "/sdcard/ebook"
BOOK_DEVICE_DIR = "/sdcard/books"
BOOK_URL_BASE = "/api/v1/apps/device/books"

NAME_RE = re.compile(r"^[a-z0-9_]{1,24}$")

# 串行化设备写入，避免 sd_write 的 future 槽位互相覆盖
_install_lock = asyncio.Lock()

# 泛称：用户只是说"装游戏/装应用"（没点名具体哪个）时全量安装，保持旧行为。
# 注意别把"帮我做个推箱子游戏"当泛称：它有明确对象，必须走精确匹配。
_GENERIC_WANTS = {
    "", "游戏", "应用", "游戏们", "应用们", "全部", "所有",
    "全部游戏", "所有游戏", "全部应用", "所有应用",
    "商店里的游戏", "商店里的应用", "所有游戏和应用", "全部游戏和应用",
    "安装游戏", "安装应用", "安装所有游戏", "安装全部游戏",
}


# 别名：商店标题叫法跟用户口语差得远的，补一个入口（只补真正会叫错的）。
# 不加改标题：标题是设备菜单上显示的，不能为了匹配改用户界面。
_TITLE_ALIASES = {
    "snake": ("贪吃蛇",),
}


def _match_apps(apps: list[dict], want: str) -> list[dict]:
    """按用户需求挑应用：id 或中文标题命中即算。

    空需求 / 纯泛称 → 全量（"安装游戏"的旧行为）。
    点了名但一个都没命中 → 返回空列表，由调用方给明确失败。
    绝不默默退回全量：实测事故（2026-12-13 14:29）用户要"推箱子"，商店
    里根本没有，工具把 20 个游戏全推了一遍，还播报"已安装 20 个应用"。
    """
    text = (want or "").strip()
    if text.lower() in _GENERIC_WANTS:
        return list(apps)
    low = text.lower()
    picked: list[dict] = []
    for app in apps:
        aid = str(app.get("id") or "").lower()
        title = str(app.get("manifest", {}).get("title") or "")
        aliases = _TITLE_ALIASES.get(aid, ())
        if ((aid and aid in low) or (title and title in text)
                or any(al in text for al in aliases)):
            picked.append(app)
    return picked


def _want_brief(want: str, limit: int = 16) -> str:
    """把用户的一长串需求压成一句话的前半段，用于"店里没有「XX」"文案。"""
    first = re.split(r"[，,。；;（(]", (want or "").strip())[0].strip()
    return (first or (want or "").strip())[:limit]


def _missing_want_reply(want: str, items: list[dict]) -> str:
    """商店没有用户点名要的东西时的拒绝文案（会被当失败播报给用户）。

    带上店内清单，用户下一句就能说对名字；最后一句给出真出路。
    必须含 _FAIL_MARKS 里的词（"装不了"），否则后台会把失败判成成功。
    """
    names = [str(i.get("manifest", {}).get("title") or i.get("id") or "") for i in items]
    sample = "、".join(n for n in names[:6] if n)
    more = f" 等 {len(names)} 个" if len(names) > 6 else ""
    return (f"商店里没有「{_want_brief(want)}」这个应用，装不了。"
            f"店里现有：{sample}{more}。想要新的可以让我现场做一个。")


def _published_apps() -> list[dict]:
    """已上架应用：[{id, manifest, dir, featured}]。"""
    out = []
    if not APPS_DIR.is_dir():
        return out
    for d in sorted(APPS_DIR.iterdir()):
        if not d.is_dir() or d.name.startswith((".", "_")):
            continue
        try:
            manifest = json.loads((d / "manifest.json").read_text("utf-8"))
        except Exception:
            continue
        if not isinstance(manifest, dict):
            continue
        try:
            meta = json.loads((d / META_FILE).read_text("utf-8")) or {}
        except Exception:
            meta = {}
        if not meta.get("published", False):
            continue
        out.append({"id": d.name, "manifest": manifest, "dir": d,
                    "featured": bool(meta.get("featured", False))})
    return out


def _flat_apps() -> list[dict]:
    """可平铺安装到 /games 的应用（游戏 + 日历等单脚本应用）。

    设备端是平铺视图：无论包内 entry 叫什么（<id>.lua / main.lua），
    统一写到 /games/<id>.lua。device_flat=False 的多文件应用
    （如电子书）排除，由 install_ebooks 单独处理。
    """
    out = []
    for app in _published_apps():
        if app["manifest"].get("device_flat") is False:
            continue
        entry = str(app["manifest"].get("entry") or f"{app['id']}.lua")
        p = app["dir"] / entry
        if p.is_file():
            out.append({**app, "path": p})
    return out


def _safe_name(name: str) -> str:
    name = (name or "").strip().lower()
    if not NAME_RE.match(name):
        return ""
    for app in _flat_apps():
        if app["id"] == name:
            return name
    return ""


def _titles_lua() -> str:
    lines = ["-- 自动生成：应用中文名，请勿手改", "return {"]
    for app in _published_apps():
        title = str(app["manifest"].get("title") or app["id"])
        safe = title.replace("\\", "\\\\").replace('"', '\\"')
        lines.append(f'  ["{app["id"]}"] = "{safe}",')
    lines.append("}")
    return "\n".join(lines) + "\n"


def _read_book_text(p: Path) -> str:
    """读取书籍文本：优先 UTF-8，老式中文 txt 回退 GB18030。"""
    raw = p.read_bytes()
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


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
    return chunks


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
        logger.warning(f"[device_apps] 解析设备 tool_manager 失败: {e}")
    return None


async def _wait_device_idle(tool_manager, max_wait: float) -> None:
    """设备在说话/聆听时让一下路，再推文件。

    sd_write 和音频走同一条 WS 通道（实测事故 2026-12-13 14:29）：后台边
    播报边推 20 个应用，设备一边放音一边回 ack，结果是播报卡顿、用户再
    唤醒时 ASR 采不到声音（日志里一条“5s 无有效语音”）。
    最多等 max_wait 秒，超时就继续——任务不能因为用户一直在聊就永远挂起。
    """
    fsm = getattr(tool_manager, "fsm", None)
    if fsm is None:
        return
    t0 = time.monotonic()
    waited = False
    while time.monotonic() - t0 < max_wait:
        try:
            if not fsm.is_busy():
                if waited:
                    logger.info(
                        f"[device_apps] 设备已空闲，继续推送（让路 {time.monotonic() - t0:.1f}s）"
                    )
                return
        except Exception:
            return
        waited = True
        await asyncio.sleep(0.2)
    logger.info(f"[device_apps] 设备忙碌超过 {max_wait:.0f}s，继续推送（不无限等待）")


async def _push_lua(tool_manager, name: str, content: str) -> bool:
    """分块写入 /games/<name>.lua，必要时整文件重试（首块截断重写）。"""
    target = f"{DEVICE_GAMES_DIR}/{name}.lua"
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
    url = f"{BOOK_URL_BASE}/{p.name}"
    payload = json.dumps({"url": url, "path": target}, ensure_ascii=False)
    result, status, detail = await request_device_result(
        tool_manager, "sd_download", "_pending_device_state_future",
        timeout=300.0, data=payload,
    )
    if status == "ok" and result and result.startswith("sd_download=ok"):
        return True
    logger.warning(f"[ebook] HTTP 直下失败（{status}/{detail}/{result}），退回分块写入")
    return await _push_file(tool_manager, target, _read_book_text(p))


async def _sd_sizes(tool_manager, path: str = DEVICE_GAMES_DIR) -> dict[str, int]:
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
    """列出设备 SD 卡 /games 目录里可玩的游戏和应用。
    当用户问"有什么游戏"、"能玩什么"时调用。"""
    result, status, detail = await request_device_result(
        tool_manager, "sd_list", "_pending_device_state_future", timeout=5.0,
        data=DEVICE_GAMES_DIR,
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
    path = f"{DEVICE_GAMES_DIR}/{name}.lua"
    err = await send_device_command(tool_manager, "game_mode", f"play:{path}")
    if err:
        return f"启动游戏指令已生成（{err}）"
    return f"已开始游戏 {name}：A 键操作，长按 BOOT 退出"


@tool()
async def install_games(description: str = "", tool_manager=None) -> str:
    """把应用商店里的游戏和应用写入设备 SD 卡（会覆盖同名文件）。

    description：用户点名要的应用/游戏名（如"五子棋"、"snake"）；留空表示全部安装。
    商店里没有用户要的就直接拒绝，不会用全量安装来充数。
    当用户说"安装游戏"、"把游戏放到 SD 卡"时调用。"""
    apps = _flat_apps()
    if not apps:
        return "应用商店里还没有可安装的应用"

    targets = _match_apps(apps, description)
    if not targets:
        # 点了名但店里没有：明确失败，绝不默默全量覆盖
        return _missing_want_reply(description, apps)
    if len(targets) < len(apps):
        logger.info(f"[device_apps] 按需求只装 {len(targets)}/{len(apps)} 个应用："
                    f"{[a['id'] for a in targets]}")

    async with _install_lock:
        # 设备正在播报/聆听时 sd_write 会和音频抢通道，先让一下路
        await _wait_device_idle(tool_manager, 10.0)
        expect: dict[str, int] = {}
        failed: list[str] = []
        for idx, app in enumerate(targets, 1):
            try:
                content = app["path"].read_text("utf-8")
            except Exception:
                failed.append(app["id"])
                continue
            expect[app["id"] + ".lua"] = len(content.encode("utf-8"))
            if not await _push_lua(tool_manager, app["id"], content):
                failed.append(app["id"])
            # 每装 3 个让一次路：一次装很多时不要把通道占满几十秒
            if idx % 3 == 0 and idx < len(targets):
                await _wait_device_idle(tool_manager, 5.0)

        # 中文名映射（菜单据此显示）
        titles_text = _titles_lua()
        expect["titles.lua"] = len(titles_text.encode("utf-8"))
        if not await _push_lua(tool_manager, "titles", titles_text):
            failed.append("titles")

        # 菜单脚本本身（不属于任何应用，但需要随安装一起更新）
        menu_src = APPS_DIR / "_device" / "menu.lua"
        if menu_src.is_file():
            menu_text = menu_src.read_text("utf-8")
            expect["menu.lua"] = len(menu_text.encode("utf-8"))
            if not await _push_lua(tool_manager, "menu", menu_text):
                failed.append("menu")

        sizes = await _sd_sizes(tool_manager)

    mismatched = [n for n, sz in expect.items() if n in sizes and sizes[n] != sz]
    missing = [n for n in expect if n not in sizes]
    ok_count = len(targets) - len([f for f in failed if f != "titles"])

    if failed or mismatched:
        names = "、".join(sorted(set(failed) | {n[:-4] for n in mismatched} | {n[:-4] for n in missing}))
        return f"安装未完成：成功 {ok_count}/{len(targets)}，失败或大小不符：{names}。再说一次\"安装游戏\"可重试"
    if missing:
        logger.info(f"[device_apps] 以下文件未出现在 sd_list 中（可能超出列表上限）：{missing}")
    if len(targets) < len(apps):
        # 部分安装：说清楚只装了什么，避免用户以为整套都更新了
        names = "、".join(
            f"{a['manifest'].get('title') or a['id']}" for a in targets
        )
        return f"已安装并校验通过 {ok_count} 个应用：{names}"
    return f"已安装并校验通过 {ok_count} 个应用：{'、'.join(a['id'] for a in targets)}"


@tool()
async def install_ebooks(description: str = "", tool_manager=None) -> str:
    """把电子书阅读器脚本和内置书籍写入设备 SD 卡
    （脚本 → /sdcard/ebook，书籍 → /sdcard/books，会覆盖同名文件）。

    description：用户点名的书名（如"三体"）；留空表示全部书籍。
    阅读器脚本总是会装（不然书打不开），只按书名筛书籍。
    当用户说"安装电子书"、"把书放到 SD 卡"时调用。"""
    ebook_dir = APPS_DIR / "ebook"
    scripts = sorted(ebook_dir.glob("*.lua")) if ebook_dir.is_dir() else []
    books = sorted((ebook_dir / "books").glob("*.txt")) if (ebook_dir / "books").is_dir() else []
    if not scripts and not books:
        return "应用商店里没有可安装的电子书"

    # 按书名筛选（留空/泛称 → 全部）。匹配不到就明确拒绝，不拿全部书充数。
    want = (description or "").strip()
    if want.lower() not in _GENERIC_WANTS:
        picked = [p for p in books if p.stem and p.stem in want]
        if not picked:
            items = [{"id": p.stem, "manifest": {"title": p.stem}} for p in books]
            return _missing_want_reply(want, items)
        books = picked

    async with _install_lock:
        # 与 install_games 同理：播报/聆听期间 sd_write 会和音频抢通道
        await _wait_device_idle(tool_manager, 10.0)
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
