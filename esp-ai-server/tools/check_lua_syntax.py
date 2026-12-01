"""Lua 语法检查：把 games/lua 下所有脚本用 lupa 编译一遍，报错定位到行。

不执行代码，只做语法（parse）检查。游戏脚本依赖固件的 lvgl/keys 等模块，
执行会失败，所以只 compile 不 call。
"""
import sys
from pathlib import Path

import lupa

LUA_DIR = Path(__file__).resolve().parents[1] / "src" / "plugins" / "games" / "lua"


def check(paths):
    rt = lupa.LuaRuntime()
    load = rt.eval("function(src, name) return load(src, name) end")
    bad = 0
    for p in paths:
        src = p.read_text(encoding="utf-8")
        fn, err = load(src, p.name), None
        if fn is None:
            # 取错误串：lupa 把 load 的第二个返回值丢掉了，重新算一次
            try:
                rt.eval(f"assert(load({_lua_str(src)}, {_lua_str(p.name)}))")
            except Exception as e:  # noqa: BLE001
                err = str(e)
        if err:
            bad += 1
            print(f"[FAIL] {p.name}")
            print("       " + err.replace("\n", "\n       "))
        else:
            print(f"[ok]   {p.name}")
    return bad


def _lua_str(s: str) -> str:
    # 用长括号包住，避免转义地狱
    return "[==[" + s + "]==]"


if __name__ == "__main__":
    if len(sys.argv) > 1:
        paths = [Path(a) for a in sys.argv[1:]]
    else:
        paths = sorted(LUA_DIR.glob("*.lua"))
    n = check(paths)
    print(f"\n{len(paths)} 个文件，{n} 个语法错误")
    sys.exit(1 if n else 0)
