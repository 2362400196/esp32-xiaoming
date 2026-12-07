"""应用工厂：用户说要做什么，AI 现场写一个 Lua 应用装到设备桌面。

链路：模型把 Lua 写进 make_app 的 code 参数 → 服务端校验（语法/模块白名单/
桩跑 90 帧）→ 写 main.lua 与 icon.bin 到 /apps/<slug>/ → 更新
/apps/registry.json → 桌面上多一格，点开就跑。

路径一律是"存储根相对"的：固件按有卡用 /sdcard、没卡用内置 SPIFFS 解析，
服务端不关心应用最终落在哪块存储上。

校验失败会把带行号的错误原样返回，模型自己改完再调一次，不需要人介入。
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import sys
from pathlib import Path

from src.use_cases._plugin_helpers import (
    get_logger, request_device_result, resolve_device_key, send_device_command,
)
from src.use_cases.tools_system import tool


def _sibling(name: str):
    """按文件路径加载同目录模块。

    不能用 `from . import x`：插件加载器有两条路径，其中一条用
    spec_from_file_location 把 plugin.py 当独立模块执行，相对导入会失败。
    """
    mod_name = f"app_factory_{name}"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    path = Path(__file__).resolve().parent / f"{name}.py"
    spec = importlib.util.spec_from_file_location(mod_name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


icon_gen = _sibling("icon_gen")
lua_check = _sibling("lua_check")
# 设备应用工具（游戏模式/电子书/安装应用）：原 games 插件的语音入口，
# 随本插件一起注册（导入即完成 @tool 登记）
device_apps = _sibling("device_apps")

logger = get_logger(__name__)

# 根相对路径：固件按"有卡用 /sdcard、没卡用 /spiffs"解析。
# 这里绝不能写死 /sdcard —— 很多板子没有卡槽，写死等于装不上去。
DEVICE_APPS_DIR = "/apps"
MAX_APPS = 9                      # 与固件 LAUNCHER_MAX_APPS 一致
SD_WRITE_MAX = 3000               # 单个 sd_write 报文里 content 的**转义后**字节预算
NAME_MAX = 6


# ============================================================
#  路径
# ============================================================

def _project_root() -> Path:
    try:
        from src.infrastructure.plugin_loader import _PROJECT_ROOT
        return Path(_PROJECT_ROOT)
    except Exception:
        return Path(__file__).resolve().parents[3]


def _data_dir() -> Path:
    d = _project_root() / "data" / "apps"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _icons_dir() -> Path:
    """给设备 HTTP 直下的图标目录（对应 /api/v1/plugins/app_factory/content/）。"""
    d = Path(__file__).resolve().parent / "icons"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _registry_path(device_id: str) -> Path:
    d = _data_dir() / "registry"
    d.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^\w.-]", "_", device_id or "unknown")[:60]
    return d / f"{safe}.json"


def _slug(name: str) -> str:
    """应用目录名：由名字哈希得到，重装同一个应用会覆盖原目录，不会越装越多。"""
    return "app_" + hashlib.md5(name.encode("utf-8")).hexdigest()[:8]


def _norm_app_name(text: str) -> str:
    """名字归一化：去掉空白/标点、英文转小写，只留可比较的字。"""
    return re.sub(r"[\s\W_]+", "", (text or "")).lower()


def _edit_distance(a: str, b: str) -> int:
    """Levenshtein 距离（名字都很短，直接 DP，不用引依赖）。"""
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1,
                           prev[j - 1] + (0 if ca == cb else 1)))
        prev = cur
    return prev[-1]


def _find_edit_target(apps: list, name: str):
    """找"用户其实想改的那一个已有应用"，返回 (target, 多个候选)。

    为什么需要：模型每次重写都会顺手改个名字（"大鱼吃小鱼" → "大鱼吃鱼"），
    按名字哈希建目录就会变成一个新应用——桌面上一格一格往上堆重复的，
    用户看到的正是"让它改，它又装了一个新的"。
    兜底按名字相似度判定：同名 / 互相包含 / 编辑距离 ≤1 都算同一个应用，
    原地覆盖。命中多个时宁可返回候选让模型用 app_id 明确指定，也不要改错。
    """
    target = _norm_app_name(name)
    if not target:
        return None, []
    exact = [a for a in apps if _norm_app_name(a.get("name")) == target]
    if exact:
        return exact[0], []
    cands = []
    for a in apps:
        an = _norm_app_name(a.get("name"))
        if not an:
            continue
        # 包含关系只在长度接近时才算（"记账"⊂"记账本" 是改名，
        # 但 "计算器"⊂"科学计算器" 更像用户想要另一个应用，不该合并）
        if (target == an
                or _edit_distance(target, an) <= 1
                or (abs(len(target) - len(an)) <= 1
                    and (target in an or an in target))):
            cands.append(a)
    if len(cands) == 1:
        return cands[0], []
    return None, cands


def _first_char(text: str) -> str:
    return (text or "?").strip()[:1] or "?"


# ============================================================
#  注册表（服务端镜像，设备端 /apps/registry.json 由它生成）
# ============================================================

def _load_registry(device_id: str) -> dict:
    p = _registry_path(device_id)
    if not p.is_file():
        return {"version": 1, "apps": []}
    try:
        data = json.loads(p.read_text("utf-8"))
        if not isinstance(data.get("apps"), list):
            data["apps"] = []
        return data
    except Exception:
        logger.warning("[app_factory] 注册表损坏，重建：%s", p)
        return {"version": 1, "apps": []}


def _save_registry(device_id: str, data: dict) -> None:
    _registry_path(device_id).write_text(
        json.dumps(data, ensure_ascii=False, indent=2), "utf-8")


def _upsert(data: dict, entry: dict) -> None:
    """按 id 覆盖；已存在时**保持原来的位置**，桌面上那一格不会跳到最后。"""
    apps = data["apps"]
    for i, a in enumerate(apps):
        if a.get("id") == entry["id"]:
            apps[i] = entry
            return
    apps.append(entry)


# ============================================================
#  设备写入
# ============================================================

def _escaped_len(ch: str) -> int:
    """单个字符在 JSON 字符串里占几个字节。

    Lua 脚本里换行和引号极多，`\\n` / `\\"` 转义后都变成 2 字节，
    按原始长度算块大小会严重低估，实测 3800 字节的块转义后能到 5KB+。
    """
    if ch in '"\\\n\r\t':
        return 2
    o = ord(ch)
    if o < 0x20:
        return 6            # \u00XX
    if o < 0x80:
        return 1
    return len(ch.encode("utf-8"))


def _split_bytes(text: str, limit: int) -> list[str]:
    """按 **JSON 转义后的字节数** 切块，不切断 UTF-8 字符（注册表里有中文名）。

    固件的 WebSocket 接收缓冲只有 4KB，超过就会被拆片；老固件对文本分片
    不做重组（直接丢），所以单条指令必须自己保证装得下。
    """
    out, buf, size = [], [], 0
    for ch in text:
        b = _escaped_len(ch)
        if size + b > limit and buf:
            out.append("".join(buf))
            buf, size = [], 0
        buf.append(ch)
        size += b
    if buf:
        out.append("".join(buf))
    return out or [""]


async def _write_text(tool_manager, path: str, content: str) -> bool:
    """分块写文本文件，整文件失败重试一次。"""
    chunks = _split_bytes(content, SD_WRITE_MAX)
    for _attempt in range(2):
        ok = True
        for i, chunk in enumerate(chunks):
            payload = json.dumps(
                {"path": path, "content": chunk, "append": i > 0},
                ensure_ascii=False,
            )
            result, status, _ = await request_device_result(
                tool_manager, "sd_write", "_pending_device_state_future",
                timeout=15.0, data=payload,
            )
            if not (status == "ok" and str(result).startswith("sd_write=ok")):
                logger.warning("[app_factory] 写 %s 第 %d 块失败：%s/%s", path, i, status, result)
                ok = False
                break
        if ok:
            return True
    return False


async def _download_file(tool_manager, url: str, path: str) -> bool:
    """让设备自己 HTTP 拉文件（二进制走这条路，sd_write 只能写文本）。"""
    payload = json.dumps({"url": url, "path": path}, ensure_ascii=False)
    result, status, detail = await request_device_result(
        tool_manager, "sd_download", "_pending_device_state_future",
        timeout=60.0, data=payload,
    )
    if status == "ok" and str(result).startswith("sd_download=ok"):
        return True
    logger.warning("[app_factory] 下载 %s 失败：%s/%s/%s", path, status, detail, result)
    return False


async def _refresh_launcher(tool_manager) -> None:
    """让设备桌面立刻重读注册表并重建格子。

    不能只靠"下次打开菜单时再读"：AI 说完"已经卸载了"，桌面还停在旧画面上，
    用户得自己按一下键图标才消失，看着像没生效。固件没有这条指令（老版本）
    时静默失败，主流程照常走。
    """
    try:
        err = await send_device_command(tool_manager, "refresh_launcher", "")
        if err:
            logger.debug("[app_factory] 刷新桌面失败: %s", err)
        else:
            logger.info("[app_factory] 已通知设备刷新桌面")
    except Exception as e:
        logger.debug("[app_factory] 刷新桌面异常: %s", e)


async def _ensure_dir(tool_manager, device_dir: str) -> None:
    """逐层创建目录。

    固件 sd_write 只对父目录做一次 mkdir（不递归），所以写
    /apps/<slug>/main.lua 时若父目录不存在会直接失败（FATFS 只建一级；
    SPIFFS 没有目录对象，写 .keep 同样无害）。
    这里从最外层开始，每层写一个空的 .keep 把目录带出来。
    """
    parts = [p for p in (device_dir or "").strip("/").split("/") if p]
    cur = ""
    for p in parts:
        cur += "/" + p
        await _write_text(tool_manager, cur + "/.keep", "")


async def _list_dir(tool_manager, path: str) -> dict[str, int]:
    result, status, _ = await request_device_result(
        tool_manager, "sd_list", "_pending_device_state_future",
        timeout=8.0, data=path,
    )
    if status != "ok" or not isinstance(result, str) or result.startswith("sd_list=un"):
        return {}
    # 固件格式：item=<名字>|<file|dir>|<字节数>;  例如 item=main.lua|file|1024;
    sizes = {}
    for part in result.split(";"):
        if part.startswith("item="):
            fields = part[len("item="):].split("|")
            if len(fields) >= 3 and fields[2].isdigit():
                sizes[fields[0]] = int(fields[2])
    return sizes


# ============================================================
#  工具
# ============================================================

@tool(cache=True)
async def read_app_guide(topic: str = "") -> str:
    """写设备端 Lua 应用之前先读这份说明：可用模块、按键写法、常见坑，
    末尾有一个能直接跑的完整示例。

    第一次给用户做应用时必须先调用它——凭印象写 lvgl/storage 的函数名
    十有八九是错的（真实名字是 write_file 不是 write，是 listdir 不是 list）。
    """
    p = Path(__file__).resolve().parent / "guide.md"
    if not p.is_file():
        return "说明文件缺失，直接按 make_app 的约束写：单文件、主循环 delay.delay_ms、只用内置模块"
    return p.read_text("utf-8")


@tool(cache=False)
async def make_app(name: str, code: str, description: str = "",
                   icon_char: str = "", app_id: str = "", tool_manager=None) -> str:
    """用户想要一个现在还没有的东西时，用这个工具现场写出来并装到桌面。

    用户说"帮我写个游戏""做个记账本""能不能加个计时器""想要个计算器"
    这类需求一律用本工具实现，不要回答"我只能安装现成的"或"做不到"。
    做完立刻就能用，不用重启设备。

    name: 桌面显示名，2~4 个汉字（超过 4 个字桌面会截断）
    code: 完整、可独立运行的 Lua 源码，写错会被退回重写
    description: 一句话说明这个应用是干什么的
    icon_char: 图标上的那一个字，留空取 name 的首字
    app_id: 要覆盖的已有应用 id（改应用时传，先调 list_my_apps 拿 id）

    改已有应用（用户说"改一下/不满意/重做/换个样子/加个功能"）：
    - 先调 list_my_apps 看现有应用，把它的 id 传进 app_id → 原地覆盖，
      桌面上还是原来那一格，不会多出新图标
    - 不传 app_id 时按 name 相似度自动匹配（多一个字/少一个字/互相包含都算同一个）
    - 绝对不要为了"改"换个名字当新应用装：桌面会堆一排重复的，
      用户会以为你装错了、没听他的

    写 code 的硬性要求（违反会被校验直接退回）：
    - 第一次写之前先调 read_app_guide()，里面是真实可用的函数名、参数和完整示例
    - 单文件、自包含：只能 require 固件内置的 23 个模块（lvgl/keys/delay/system/
      storage/json/sound/net/http/gpio/led/ledc/adc/i2c/uart/pcnt/rmt/mcpwm/
      button/touch/environmental_sensor/sci/thread），不能 require 自己写的 .lua
    - 主循环里必须调用 delay.delay_ms(30~50)，否则设备看门狗会重启
    - 交互只靠三个键：keys.poll() 返回 "a"/"b"，keys.down() 长按检测
    - 屏幕 240x240（或 240x320），界面用 lvgl 模块自己画，不要假设有现成 UI
    - 用户没说接线就不要猜 GPIO：gpio/led/i2c/uart 这些引脚都是他实际焊的，
      编一个号可能烧外设。做纯界面 + 按键的应用不需要任何硬件模块
    """
    device_id = resolve_device_key(None, tool_manager)
    if not device_id:
        return "拿不到设备 ID，先确认设备已连接"

    name = (name or "").strip()
    if not name:
        return "给应用起个名字（2~4 个汉字），装好后显示在桌面上"
    if len(name) > NAME_MAX:
        name = name[:NAME_MAX]
    if not (code or "").strip():
        return "code 是空的，请把完整的 Lua 源码放进来"

    # 计时用：安装完成时打一条耗时日志，方便判断要不要继续优化往返次数
    import time as _time
    _t0 = _time.monotonic()

    # 0. 先判断这是"新建"还是"改已有的"——必须在生成 slug 之前定下来，
    #    否则模型换个名字就会建出新目录，桌面上多一格（"改一次多一个"）。
    data = _load_registry(device_id)
    apps = data.get("apps") or []
    target = None
    _aid = (app_id or "").strip()
    if _aid:
        target = next((a for a in apps if a.get("id") == _aid), None)
        if target is None:
            return (f"没有 id 为「{_aid}」的应用。先调 list_my_apps 看现有 id；"
                    f"或者不传 app_id，我按名字自动匹配。")
    else:
        target, _cands = _find_edit_target(apps, name)
        if target is None and len(_cands) > 1:
            return ("有多个应用都像「%s」：%s。要改哪一个？把它的 app_id 传进来"
                    "（先调 list_my_apps 看 id）。"
                    % (name, "、".join(
                        f"{a.get('name', '')}({a.get('id', '')})" for a in _cands)))
    updating = target is not None

    # 1. 校验：语法 → 模块白名单 → 桩跑 90 帧
    err = lua_check.verify(code)
    if err:
        return (f"【代码没过校验，改完再调用一次 make_app】\n{err}\n"
                f"（不用解释，直接给改好的完整 code）")

    # 改已有应用时沿用原 id（也就是原目录），原地覆盖，桌面格子不增加
    slug = ((target or {}).get("id") or "").strip() if updating else ""
    if not slug:
        slug = _slug(name)
    icon_ch = (icon_char or "").strip()[:1] or _first_char(name)
    script_device = f"{DEVICE_APPS_DIR}/{slug}/main.lua"
    icon_device = f"{DEVICE_APPS_DIR}/{slug}/icon.bin"

    # 2. 服务端留档 + 生成图标
    code_dir = _data_dir() / "code"
    code_dir.mkdir(parents=True, exist_ok=True)
    (code_dir / f"{slug}.lua").write_text(code, "utf-8")
    icon_gen.save_icon(_icons_dir() / f"{slug}.bin", icon_ch, slug)

    # 3. 下发脚本（先补目录链，固件只建一级父目录）
    await _ensure_dir(tool_manager, f"/apps/{slug}")
    if not await _write_text(tool_manager, f"/apps/{slug}/main.lua", code):
        return "脚本写入设备失败（设备存储不可用或已满），稍后再试一次"

    # 4. 下发图标（二进制走 HTTP 直下）
    icon_ok = await _download_file(
        tool_manager, f"/api/v1/plugins/app_factory/content/{slug}.bin", icon_device)
    if not icon_ok:
        logger.warning("[app_factory] 图标没下发成功，桌面会退回首字占位")

    # 5. 更新注册表（updating 时是覆盖同一个 id，不会新增格子）
    #    改应用时图标没传上去，保留原来那张，别把好图标降级成首字占位。
    _old_icon = ((target or {}).get("icon") or "") if updating else ""
    _upsert(data, {
        "id": slug,
        "name": name,
        "icon": icon_device if icon_ok else _old_icon,
        "script": script_device,
        "desc": (description or "").strip()[:60],
    })
    if len(data["apps"]) > MAX_APPS:
        data["apps"] = data["apps"][-MAX_APPS:]
    _save_registry(device_id, data)

    registry_text = json.dumps(data, ensure_ascii=True)
    if not await _write_text(tool_manager, "/apps/registry.json", registry_text):
        return "脚本已写入，但桌面注册表更新失败，请再调用一次 make_app 重试"

    # 桌面正在前台时立刻出现新格子，不用等用户再开一次菜单
    await _refresh_launcher(tool_manager)

    # 6. 回读校验
    sizes = await _list_dir(tool_manager, f"/apps/{slug}")
    expect = len(code.encode("utf-8"))
    if sizes.get("main.lua") != expect:
        got = sizes.get("main.lua")
        return (f"写入校验没过：main.lua 应该是 {expect} 字节，设备上是 {got}。"
                f"可能是设备存储写入不稳定，请再调用一次 make_app")

    # 位置只说"内置入口后面第一格"：内置入口数量随 CONFIG_FEATURE_* 变化，
    # 硬算第几格在关了游戏/电子书的板型上会报错位。
    logger.info("[app_factory] 「%s」%s完成，耗时 %.1fs",
                name, "更新" if updating else "安装", _time.monotonic() - _t0)
    icon_note = "" if icon_ok else "（图标没传上去，桌面上先用首字顶着）"
    if updating:
        return (f"改好了：「{name}」是原地更新的，桌面上还是原来那一格"
                f"（没有多出新图标），点开就能看效果{icon_note}。")
    return (f"装好了：「{name}」已经在桌面上（内置入口后面那格），点开就能用{icon_note}。"
            f"要改的话直接说改哪儿，我重写一版覆盖掉。")


@tool(cache=False)
async def list_my_apps(tool_manager=None) -> str:
    """列出已经装在设备桌面上的应用（AI 现做的那些，不含内置入口）。"""
    device_id = resolve_device_key(None, tool_manager)
    if not device_id:
        return "拿不到设备 ID"
    data = _load_registry(device_id)
    apps = data.get("apps") or []
    if not apps:
        return "桌面上还没有 AI 做的应用。想要什么直接说，我给你做一个。"

    sizes = await _list_dir(tool_manager, "/apps")
    lines = []
    for a in apps:
        sid = a.get("id", "")
        alive = sid in sizes
        mark = "" if alive else "（文件丢失，需要重装）"
        desc = a.get("desc") or ""
        # id 一定要带出来：用户说"改一下那个游戏"时，模型要把 id 传给 make_app
        # 才能原地覆盖；否则换个名字又会装出一个新的。
        lines.append(f"· {a.get('name', sid)}（id={sid}）{mark}"
                     + (f"：{desc}" if desc else ""))
    return "桌面上现在有这些应用：\n" + "\n".join(lines)


@tool(cache=False)
async def remove_app(name: str = "", app_id: str = "", tool_manager=None) -> str:
    """把桌面上 AI 做的应用卸载掉：桌面格子消失，设备上的脚本和图标也一并删掉。

    用户说"把那个记账本删了""卸载接金币""桌面上那个游戏不要了"时用这个工具。
    只要用户表达了"不要了/删掉/卸载/去掉"，就直接调用，不要反问他确认。

    name: 桌面显示的名字（2~4 个汉字，如"接金币"）。允许模糊：说"接金币"能匹配到
          "极速接币"这类只差一两个字的，但同一关键词命中多个时会返回候选让用户选。
    app_id: 精确的 id（如 app_a2c2c25f），一般不用传。
    """
    device_id = resolve_device_key(None, tool_manager)
    if not device_id:
        return "拿不到设备 ID"

    data = _load_registry(device_id)
    apps = data.get("apps") or []
    if not apps:
        return "桌面上还没有 AI 做的应用，没什么可卸的。"

    _names = "、".join(a.get("name", "") for a in apps)
    _name = (name or "").strip()
    _aid = (app_id or "").strip()

    # 匹配顺序：id 精确 → 名字精确 → 名字包含（唯一才算命中）
    target = None
    if _aid:
        target = next((a for a in apps if a.get("id") == _aid), None)
    if target is None and _name:
        target = next((a for a in apps if (a.get("name") or "") == _name), None)
    if target is None and _name:
        cands = [a for a in apps if _name in (a.get("name") or "")]
        if len(cands) > 1:
            return ("有多个应用都跟「%s」有关：%s。要卸哪一个？说全名就行。"
                    % (_name, "、".join(a.get("name", "") for a in cands)))
        if len(cands) == 1:
            target = cands[0]

    if target is None:
        return f"桌面上没有叫「{_name}」的应用。现在有：{_names}"

    slug = target.get("id") or ""
    disp = target.get("name") or slug

    # 先摘注册表：桌面立刻不再显示这一格。
    # 顺序不能反——先删文件再写注册表，一旦注册表写失败，桌面会留一个
    # 点开报"应用文件丢失"的死格子。
    data["apps"] = [a for a in apps if a.get("id") != slug]
    _save_registry(device_id, data)
    if not await _write_text(tool_manager, "/apps/registry.json",
                             json.dumps(data, ensure_ascii=True)):
        # 本地已摘、设备没同步：把本地回滚，避免两边不一致
        _save_registry(device_id, {"version": data.get("version", 1), "apps": apps})
        return "桌面更新失败（设备没响应），应用还在，稍后再试一次"

    # 桌面正在前台时立刻把那格去掉：否则 AI 说完"已经卸载了"，
    # 屏幕上还留着旧图标，用户以为没生效，得自己按键刷一下。
    await _refresh_launcher(tool_manager)

    # 再删设备上的目录（脚本 + 图标 + .keep）
    files_gone = True
    if slug:
        result, status, _ = await request_device_result(
            tool_manager, "sd_delete", "_pending_device_state_future",
            timeout=6.0, data=f"/apps/{slug}",
        )
        _r = str(result or "")
        # not found 说明目录本来就不在了，卸载目标已经达成，不算失败
        files_gone = status == "ok" and (
            _r.startswith("sd_delete=ok") or "not found" in _r)
        if not files_gone:
            logger.warning("[app_factory] 删除 /apps/%s 失败：%s/%s", slug, status, result)

    if len(apps) == 1:
        tail = "桌面现在没有 AI 做的应用了。"
    else:
        rest = "、".join(a.get("name", "") for a in data["apps"])
        tail = f"桌面上还剩：{rest}。"
    if files_gone:
        return f"「{disp}」已经卸载了，脚本和图标一起删掉了。{tail}"
    return (f"「{disp}」已从桌面移除。{tail}"
            "（设备固件还不支持删文件，存储里留了一份脚本，不影响使用）")


# ============================================================
#  插件前端 API
# ============================================================

async def list_installed(user=None, device_id: str = "") -> dict:
    """给插件页展示：这台设备装了哪些 AI 应用。"""
    if not device_id:
        return {"ok": False, "message": "缺少 device_id"}
    data = _load_registry(device_id)
    return {"ok": True, "apps": data.get("apps") or []}


frontend_api = {
    "list_installed": list_installed,
}
