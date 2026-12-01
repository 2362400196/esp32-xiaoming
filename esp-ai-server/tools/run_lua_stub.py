"""在 stub 环境里真跑一遍游戏脚本，抓语法检查发现不了的运行时错误。

重点抓两类：
  1) 局部变量声明顺序问题 —— 函数里引用了后面才 local 的变量，
     实际访问到的是全局 nil，真机上表现为 "attempt to index a nil value"。
  2) 拼写错误 / 漏改的函数名。

做法：把 lvgl/keys/delay/sound/system/storage 换成空实现，
keys.game() 跑有限次就返回 false，让所有循环自然退出。
"""
import sys
import traceback
from pathlib import Path

import lupa

LUA_DIR = Path(__file__).resolve().parents[1] / "src" / "plugins" / "games" / "lua"

STUB = r"""
local _calls = 0
local _t = 0

local function noop() end
local function newobj() return {} end

local lvgl = {}
for _, n in ipairs({"obj", "obj_create", "label", "label_create", "btn", "btn_create",
                    "line", "line_create", "img", "img_create", "scr_act"}) do
    lvgl[n] = newobj
end
for _, n in ipairs({"obj_set_pos", "obj_set_size", "obj_set_width", "obj_set_height",
                    "obj_center", "obj_del", "label_set_text", "line_set_points",
                    "scr_load", "set_style_bg_color", "set_style_bg_opa",
                    "set_style_radius", "set_style_border_width", "set_style_border_color",
                    "set_style_text_color", "set_style_text_font", "set_style_text_align",
                    "set_style_pad_all", "set_style_line_width", "set_style_line_color",
                    "set_style_line_rounded", "set_style_shadow_width",
                    "set_style_shadow_color", "set_style_shadow_opa"}) do
    lvgl[n] = noop
end
lvgl.disp_hor_res = function() return 240 end
lvgl.disp_ver_res = function() return 240 end
lvgl.color_hex = function(v) return v or 0 end
lvgl.color_make = function() return 0 end
lvgl.theme_color = function() return nil end
lvgl.obj_is_valid = function() return true end
lvgl.LEFT, lvgl.CENTER, lvgl.RIGHT = 0, 2, 3

local keys = {}
-- 400 次之后返回 false：让所有 while keys.game() 自然退出
keys.game = function() _calls = _calls + 1 return _calls < 400 end
keys.poll = function() return nil end
keys.down = function() return false end
keys.down_b = function() return false end
keys.flush = noop
keys.set_in_game = noop
keys.suppressed = function() return false end

local delay = { delay_ms = noop }
local sound = { play = noop }
local system = { millis = function() _t = _t + 20 return _t end }
local storage = { listdir = function() return {} end, stat = function() return nil end }

package.preload["lvgl"] = function() return lvgl end
package.preload["keys"] = function() return keys end
package.preload["delay"] = function() return delay end
package.preload["sound"] = function() return sound end
package.preload["system"] = function() return system end
package.preload["storage"] = function() return storage end
package.path = ""
"""


def run_one(path: Path) -> str | None:
    rt = lupa.LuaRuntime(unpack_returned_tuples=True)
    try:
        rt.execute(STUB)

        # 关键：走真实的 require 文件解析链路，而不是把 gamekit 塞进 package.preload。
        # 曾经用 preload 伪装过 gamekit，结果掩盖了真机上的一个大坑：
        # 固件 lua_runtime 没有设置 package.path，require("gamekit") 找的是
        # ./gamekit.lua（CWD 是 "/"），真机上一进游戏就是一屏 "no file ..."。
        # 这里把 package.path 指到 LUA_DIR 再 loadfile，语义和固件修复后一致。
        lua_dir = str(LUA_DIR).replace("\\", "/")
        rt.execute(f'package.path = "{lua_dir}/?.lua;" .. package.path')

        loadfile = rt.eval("function(p) return assert(loadfile(p)) end")
        chunk = loadfile(str(path))
        chunk()
    except Exception as exc:  # noqa: BLE001
        msg = str(exc)
        # lupa 会把 Lua 的 traceback 塞在异常里，取第一行有效信息
        for line in msg.splitlines():
            line = line.strip()
            if line and ("attempt to" in line or "is a nil value" in line
                         or "bad argument" in line or "not found" in line
                         or "script:" in line):
                return line
        return msg.splitlines()[0] if msg else repr(exc)
    return None


if __name__ == "__main__":
    names = sys.argv[1:]
    if names:
        paths = [Path(n) for n in names]
    else:
        paths = sorted(p for p in LUA_DIR.glob("*.lua")
                       if p.stem not in {"menu", "store", "titles", "gamekit"})
    bad = 0
    for p in paths:
        err = run_one(p)
        if err:
            bad += 1
            print(f"[FAIL] {p.name}: {err}")
        else:
            print(f"[ok]   {p.name}")
    print(f"\n{len(paths)} 个脚本，{bad} 个运行时报错")
    sys.exit(1 if bad else 0)
