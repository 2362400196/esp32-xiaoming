"""设备端 Lua 应用的离线校验：语法 → 模块白名单 → 桩环境试跑。

为什么需要它：AI 生成的 Lua 动辄几百行，直接推到设备上跑，出错的表现是
黑屏 + 一句 ESP_LOGE，用户什么也看不到。校验放在服务端，错误能带着行号
回灌给模型，让它自己改完再装。

三层检查：
  1. check_syntax   用真实的 Lua 5.4 编译（lupa），语法错直接带行号返回
  2. check_modules  require 只允许固件里注册过的模块（应用必须自包含）
  3. smoke_run      在子进程里用桩模块跑 N 帧，抓运行期错误

第 3 步必须开子进程：lupa 2.8 没有 lua_sethook 的绑定，脚本里一个
`while true do end` 会把服务端主线程锁死，没法用指令数打断，只能靠
子进程超时后 kill。
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

# 固件 main/commands/lua_commands.c 里 lua_runtime_register_module 注册的全部模块
ALLOWED_MODULES = {
    "delay", "system", "json", "gpio", "led", "lvgl", "canvas",
    "environmental_sensor", "adc", "ledc", "storage", "i2c", "button",
    "keys", "sound", "uart", "pcnt", "rmt", "http", "net", "sci",
    "thread", "touch", "mcpwm", "ai", "music", "device",
}

# 允许 require 自己的 .lua 文件（固件 lua_runtime.c 的 lua_searcher_device_file）。
# 限制：解析后必须落在 /sdcard 或 /spiffs 内，越界会被设备直接拒绝。
ALLOW_DEVICE_MODULES = True

# 这些模块在桩环境里"任何函数名都接受"：硬件时序类模块各板型差异大，
# 严格列表反而会误杀。lvgl/keys 保持严格——它们是应用最容易写错的地方。
PERMISSIVE_MODULES = {
    "gpio", "led", "adc", "ledc", "i2c", "uart", "pcnt", "rmt", "http",
    "sci", "thread", "touch", "mcpwm", "sound", "button", "environmental_sensor",
}

LVGL_FUNCS = [
    "scr_act", "scr_load", "disp_hor_res", "disp_ver_res",
    "obj_create", "obj", "obj_del", "obj_set_pos", "obj_set_size",
    "obj_set_width", "obj_set_height", "obj_center",
    "set_style_bg_color", "set_style_radius", "set_style_border_width",
    "set_style_border_color", "set_style_text_color", "set_style_text_font",
    "set_style_bg_opa", "set_style_pad_all", "set_style_line_width",
    "set_style_line_color", "set_style_line_rounded", "set_style_text_align",
    "label_create", "label", "label_set_text",
    "btn_create", "btn", "line_create", "line", "line_set_points",
    "color_make", "color_hex", "theme_color", "img_create", "img",
]

KEYS_FUNCS = ["poll", "flush", "suppressed", "game", "down", "down_b", "set_in_game"]

# 缺 lupa 只警告一次，避免每个应用都刷一遍日志
_WARNED_NO_LUPA = False

# 这些模块的 new() 返回设备对象，桩环境造不出可用对象：跳过帧试跑，
# 只保留语法 + 白名单校验。gpio/led/sound 只返回数字/空值，照常试跑。
DEVICE_MODULES = {
    "adc", "ledc", "i2c", "uart", "pcnt", "rmt", "mcpwm",
    "touch", "environmental_sensor", "sci",
}


def check_syntax(code: str) -> str | None:
    """编译检查。返回错误描述（含行号）或 None。

    没装 lupa 时**记一条 warning 后跳过**，不阻断安装：宁可放过一次语法错，
    也不要因为缺个可选依赖就让"写应用"整个功能不可用。但必须留下日志——
    曾经因为静默跳过，语法检查形同不存在也没人发现（venv 里其实装了）。
    """
    try:
        from lupa import LuaRuntime
    except ImportError:
        global _WARNED_NO_LUPA
        if not _WARNED_NO_LUPA:
            _WARNED_NO_LUPA = True
            import logging
            logging.getLogger(__name__).warning(
                "[lua_check] 未安装 lupa，Lua 语法校验已跳过（pip install lupa 可恢复）")
        return None
    L = LuaRuntime(unpack_returned_tuples=True)
    try:
        L.compile(code)
        return None
    except Exception as e:                # lupa.LuaSyntaxError
        return f"Lua 语法错误：{e}"


def required_modules(code: str) -> set[str]:
    """脚本里 require 的全部模块名。"""
    return set(re.findall(r"""require\s*\(?\s*['"]([A-Za-z_][\w.]*)['"]""", code))


def check_modules(code: str, known_files: set[str] | None = None) -> str | None:
    """require 白名单检查。返回错误描述或 None。

    known_files: 这个应用会一起装到设备上的 .lua 文件名（不含扩展名）。
    传了就把它们当成合法模块名——require("util") 能命中设备上的 util.lua。
    不传则只允许内置模块（单文件应用）。
    """
    names = required_modules(code)
    # require 用的是点号（lib.gfx），设备上的文件路径是斜杠（lib/gfx），两种都算
    extra = {n.replace("/", ".") for n in (known_files or set())}
    bad = sorted(n for n in names
                 if n not in ALLOWED_MODULES
                 and not (ALLOW_DEVICE_MODULES and n in extra))
    if bad:
        msg = ("用到了设备上没有的模块：" + "、".join(bad)
               + "。内置模块有：" + "、".join(sorted(ALLOWED_MODULES)) + "。")
        if extra:
            msg += "本应用自带的脚本文件：" + "、".join(sorted(extra)) + "。"
        elif ALLOW_DEVICE_MODULES:
            msg += ("也可以 require 应用目录下的 .lua 文件，但要用 files 参数"
                    "把那些文件一起提交（见 make_app 说明）。")
        return msg
    return None


def smoke_run(code: str, frames: int = 90, timeout: float = 15.0) -> str | None:
    """在子进程里跑 N 帧，返回运行期错误或 None。

    帧数由 delay.delay_ms 的调用次数计——设备上的应用主循环必须靠它让出 CPU，
    所以"跑够 N 帧"等价于"主循环转了 N 圈都没炸"。
    """
    payload = json.dumps({"code": code, "frames": frames})
    try:
        p = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--worker"],
            input=payload, capture_output=True, text=True, timeout=timeout,
            encoding="utf-8", errors="replace",
        )
    except subprocess.TimeoutExpired:
        return (f"试跑超时（{timeout:.0f} 秒没结束）：主循环里必须调用 "
                f"delay.delay_ms(...)，否则设备上会卡死看门狗")
    if p.returncode != 0 and not p.stdout.strip():
        return f"试跑进程异常退出：{(p.stderr or '').strip()[:300]}"
    try:
        result = json.loads(p.stdout.strip().splitlines()[-1])
    except Exception:
        return f"试跑输出无法解析：{(p.stdout or p.stderr or '')[:300]}"
    if result.get("ok"):
        return None
    return result.get("error") or "试跑失败（未知原因）"


def verify(code: str, frames: int = 90, timeout: float = 15.0,
           known_files: set[str] | None = None) -> str | None:
    """完整校验，返回第一处错误或 None。

    用到 DEVICE_MODULES 里任何一个模块时只做语法 + 白名单检查，跳过试跑：
    这些模块返回的是"设备对象"（i2c bus/device、uart、adc、pwm…），桩环境
    里没有真实硬件，new() 只能返回空值，脚本里紧跟着的 dev:read() 就变成
    "对 nil 索引"——正确代码会被误判成错误，模型再改也是白改。
    canvas 同理（桩里造不出位图对象）。

    known_files: 本应用自带的 .lua 模块名（不含 .lua），见 check_modules。
    """
    err = check_syntax(code)
    if err:
        return err
    err = check_modules(code, known_files)
    if err:
        return err
    if required_modules(code) & (DEVICE_MODULES | {"canvas"}):
        return None
    return smoke_run(code, frames=frames, timeout=timeout)


# ============================================================
#  子进程 worker：桩环境试跑
# ============================================================

def _worker_main() -> None:
    req = json.loads(sys.stdin.read())
    code = req["code"]
    max_frames = int(req.get("frames", 90))

    from lupa import LuaError, LuaRuntime

    L = LuaRuntime(unpack_returned_tuples=True)
    g = L.globals()

    class _Quit(Exception):
        """跑够帧数，正常收工。"""

    state = {"frames": 0}
    prints: list[str] = []

    def _budget():
        state["frames"] += 1
        if state["frames"] > max_frames:
            raise _Quit()

    def _lua_error(msg):
        raise LuaError(msg)

    # 严格模块的 __index 必须在 Lua 侧实现：lupa 把 Python 函数当 __index 时
    # 不会走 VM 的元方法分派，而是变成对 Python 函数的属性访问
    # （实测报 "'function' object has no attribute 'xxx'"），必须绕开。
    _strict_factory = L.execute("""
        return function(owner, values)
            local t = {}
            for k, v in pairs(values) do t[k] = v end
            return setmetatable(t, { __index = function(_, k)
                error(owner .. " 模块没有 `" .. tostring(k) ..
                      "` 这个函数/字段（检查拼写，或该 API 在固件里不存在）", 2)
            end })
        end
    """)

    _permissive_factory = L.execute("""
        return function()
            return setmetatable({}, { __index = function() return function() end end })
        end
    """)

    def _strict_table(owner, funcs, consts=None, values=None):
        """只有列出的键存在；访问未知键直接报错（抓拼写错误）。"""
        vals = L.table()
        for k, v in (consts or {}).items():
            vals[k] = v
        for name in funcs:
            vals[name] = (values or {}).get(name, lambda *a, **kw: None)
        return _strict_factory(owner, vals)

    def _permissive_table(owner):
        """任何键都返回一个空函数（硬件类模块，各板型差异大）。"""
        return _permissive_factory()

    delay_tbl = _strict_table("delay", ["delay_ms", "delay_us"],
                              values={"delay_ms": lambda *a: _budget(),
                                      "delay_us": lambda *a: _budget()})

    # 按键回放：只跑"没按键"的话，A/B 分支里的代码一行都执行不到，
    # 校验就成了摆设。这里按固定脚本注入三次操作，覆盖短按、另一个键、长按。
    schedule = [("a", 5), ("b", 0), ("a", 50)]
    key_state = {"polls": 0, "holding": None, "until": 0}

    def _poll():
        i = key_state["polls"]
        key_state["polls"] = i + 1
        if i < len(schedule):
            key, hold = schedule[i]
            key_state["holding"] = key
            key_state["until"] = state["frames"] + hold
            return key
        key_state["holding"] = None
        return None

    def _down(key):
        return key_state["holding"] == key and state["frames"] < key_state["until"]

    keys_tbl = _strict_table("keys", KEYS_FUNCS, values={
        "poll": lambda *a: _poll(),
        "game": lambda *a: True,        # 游戏模式一直在，循环不会立刻退出
        "down": lambda *a: _down("a"),
        "down_b": lambda *a: _down("b"),
        "suppressed": lambda *a: False,
        "flush": lambda *a: None,
        "set_in_game": lambda *a: None,
    })

    lvgl_tbl = _strict_table("lvgl", LVGL_FUNCS,
                             consts={"LEFT": 0, "CENTER": 1, "RIGHT": 2},
                             values={
                                 "disp_hor_res": lambda *a: 240,
                                 "disp_ver_res": lambda *a: 240,
                                 "color_hex": lambda *a: 0,
                                 "color_make": lambda *a: 0,
                                 "theme_color": lambda *a: 0,
                                 "scr_act": lambda *a: L.table(),
                                 "obj": lambda *a: L.table(),
                                 "obj_create": lambda *a: L.table(),
                                 "label": lambda *a: L.table(),
                                 "label_create": lambda *a: L.table(),
                                 "btn": lambda *a: L.table(),
                                 "btn_create": lambda *a: L.table(),
                                 "line": lambda *a: L.table(),
                                 "line_create": lambda *a: L.table(),
                                 "img": lambda *a: None,
                                 "img_create": lambda *a: L.table(),
                             })

    # 函数名以固件 lua_module_storage.c 的 lua_setfield 为准：
    # get_root_dir / join_path / exists / stat / mkdir / write_file / read_file /
    # read_chunk / listdir / remove / rename / get_free_space
    storage_tbl = _strict_table("storage", ["get_root_dir", "join_path", "exists",
                                            "stat", "mkdir", "write_file",
                                            "read_file", "read_chunk", "listdir",
                                            "remove", "rename", "get_free_space"],
                                values={"stat": lambda *a: None,
                                        "exists": lambda *a: False,
                                        "read_file": lambda *a: "",
                                        "read_chunk": lambda *a: "",
                                        "listdir": lambda *a: L.table(),
                                        "get_root_dir": lambda *a: "/spiffs",
                                        "join_path": lambda a, b: str(a) + "/" + str(b),
                                        "get_free_space": lambda *a: 1024 * 1024})

    # net 只有 base / online / get / save（没有 post）
    net_tbl = _strict_table("net", ["get", "save", "base", "online"],
                            values={"get": lambda *a: "",
                                    "save": lambda *a: True,
                                    "base": lambda *a: "http://127.0.0.1",
                                    "online": lambda *a: True})

    import json as _json
    json_tbl = L.table()
    json_tbl["encode"] = lambda v: _json.dumps(_to_plain(v), ensure_ascii=False)
    json_tbl["decode"] = lambda s: _from_plain(L, _json.loads(s))
    json_tbl["pretty"] = json_tbl["encode"]

    system_tbl = _strict_table("system", ["millis", "micros", "free_heap",
                                          "free_psram", "chip_info", "restart",
                                          "read_nvs", "write_nvs"],
                               values={"millis": lambda *a: state["frames"] * 16,
                                       "micros": lambda *a: state["frames"] * 16000,
                                       "free_heap": lambda *a: 200000,
                                       "free_psram": lambda *a: 4000000,
                                       "read_nvs": lambda *a: None,
                                       "write_nvs": lambda *a: True})

    mods = {"delay": delay_tbl, "keys": keys_tbl, "lvgl": lvgl_tbl,
            "storage": storage_tbl, "net": net_tbl, "json": json_tbl,
            "system": system_tbl}
    for name in PERMISSIVE_MODULES:
        mods[name] = _permissive_table(name)

    loaded = g.package.loaded
    for name, tbl in mods.items():
        loaded[name] = tbl

    def _print(*args):
        prints.append("\t".join(str(a) for a in args))

    g.print = _print

    stage = "load"
    try:
        chunk = L.compile(code)
        stage = "run"
        chunk()
        result = {"ok": True, "frames": state["frames"], "prints": prints[:20],
                  "note": "脚本自己正常退出了"}
    except _Quit:
        result = {"ok": True, "frames": state["frames"], "prints": prints[:20],
                  "note": f"跑满 {max_frames} 帧无错误"}
    except LuaError as e:
        result = {"ok": False, "stage": stage, "frames": state["frames"],
                  "error": _format_lua_error(str(e), code)}
    except Exception as e:                # 桩函数抛的 Python 异常
        result = {"ok": False, "stage": stage, "frames": state["frames"],
                  "error": f"{type(e).__name__}: {e}"}

    sys.stdout.write(json.dumps(result, ensure_ascii=False))


def _format_lua_error(msg: str, code: str) -> str:
    """把 Lua 报错整理成人话：带上出错那一行源码。"""
    m = re.search(r"\[string[^\]]*\]?:(\d+):\s*(.*)", msg)
    if not m:
        return f"运行错误：{msg.strip()}"
    line_no, detail = int(m.group(1)), m.group(2).strip()
    lines = code.splitlines()
    snippet = lines[line_no - 1].strip() if 0 < line_no <= len(lines) else ""
    where = f"第 {line_no} 行" + (f"：{snippet}" if snippet else "")
    return f"运行错误（{where}）→ {detail}"


def _to_plain(v):
    """lua table → python 结构，供 json.encode 用。"""
    try:
        if hasattr(v, "items"):
            return {str(k): _to_plain(x) for k, x in v.items()}
    except Exception:
        pass
    if isinstance(v, (list, tuple)):
        return [_to_plain(x) for x in v]
    return v


def _from_plain(L, v):
    if isinstance(v, dict):
        t = L.table()
        for k, x in v.items():
            t[k] = _from_plain(L, x)
        return t
    if isinstance(v, list):
        t = L.table()
        for i, x in enumerate(v, 1):
            t[i] = _from_plain(L, x)
        return t
    return v


if __name__ == "__main__":
    if "--worker" in sys.argv:
        _worker_main()
    else:
        # 命令行自测：python lua_check.py path/to/app.lua
        src = Path(sys.argv[1]).read_text(encoding="utf-8")
        print(verify(src) or "PASS")
