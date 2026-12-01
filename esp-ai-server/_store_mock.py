"""商店 store.lua 的离线行为验证（lupa + Lua mock）。

场景 1：商店页只列未装；「已装」页聚合；长按 B 卸载 → 回到该条目的商店页
场景 2：预装条目在「已装」页长按 B 不应被卸载
场景 3：商店页短按 BOOT 下载安装 → 条目从商店页消失、「已装」页 +1
"""

import json
import pathlib
import sys

import lupa

ROOT = pathlib.Path(__file__).resolve().parent
LUA = ROOT / "src/plugins/games/lua/store.lua"

MOCK = r"""
local MOCK = { prints = {}, removed = {}, written = {}, saved = {}, fs = {}, queue = {} }
_G.MOCK = MOCK

local function log(...)
  local t = {}
  for i = 1, select("#", ...) do t[i] = tostring(select(i, ...)) end
  table.insert(MOCK.prints, table.concat(t, " "))
end
_G.print = log

-- ---------- json ----------
local function json_decode(s)
  local pos = 1
  local parse_value
  local function skip()
    while pos <= #s do
      local c = s:sub(pos, pos)
      if c == " " or c == "\n" or c == "\r" or c == "\t" then pos = pos + 1 else break end
    end
  end
  local function parse_string()
    pos = pos + 1
    local buf = {}
    while true do
      local c = s:sub(pos, pos)
      if c == '"' then pos = pos + 1 break end
      if c == "\\" then
        local n = s:sub(pos + 1, pos + 1)
        pos = pos + 2
        if n == "n" then buf[#buf + 1] = "\n"
        elseif n == "t" then buf[#buf + 1] = "\t"
        elseif n == "u" then
          local code = tonumber(s:sub(pos, pos + 3), 16)
          pos = pos + 4
          if code < 0x80 then buf[#buf + 1] = string.char(code)
          elseif code < 0x800 then
            buf[#buf + 1] = string.char(0xC0 + math.floor(code / 64), 0x80 + code % 64)
          else
            buf[#buf + 1] = string.char(0xE0 + math.floor(code / 4096),
              0x80 + math.floor(code / 64) % 64, 0x80 + code % 64)
          end
        else buf[#buf + 1] = n end
      else
        buf[#buf + 1] = c
        pos = pos + 1
      end
    end
    return table.concat(buf)
  end
  local function parse_array()
    pos = pos + 1
    local a = {}
    skip()
    if s:sub(pos, pos) == "]" then pos = pos + 1 return a end
    while true do
      skip()
      a[#a + 1] = parse_value()
      skip()
      local c = s:sub(pos, pos)
      pos = pos + 1
      if c == "]" then break end
    end
    return a
  end
  local function parse_object()
    pos = pos + 1
    local o = {}
    skip()
    if s:sub(pos, pos) == "}" then pos = pos + 1 return o end
    while true do
      skip()
      local k = parse_string()
      skip()
      pos = pos + 1
      skip()
      o[k] = parse_value()
      skip()
      local c = s:sub(pos, pos)
      pos = pos + 1
      if c == "}" then break end
    end
    return o
  end
  function parse_value()
    skip()
    local c = s:sub(pos, pos)
    if c == '"' then return parse_string() end
    if c == "{" then return parse_object() end
    if c == "[" then return parse_array() end
    if s:sub(pos, pos + 3) == "true" then pos = pos + 4 return true end
    if s:sub(pos, pos + 4) == "false" then pos = pos + 5 return false end
    if s:sub(pos, pos + 3) == "null" then pos = pos + 4 return nil end
    local num = s:match("^-?%d+%.?%d*[eE]?[-+]?%d*", pos)
    pos = pos + #num
    return tonumber(num)
  end
  return parse_value()
end

local function json_encode(v)
  local t = type(v)
  if t == "table" then
    if #v > 0 then
      local parts = {}
      for i = 1, #v do parts[i] = json_encode(v[i]) end
      return "[" .. table.concat(parts, ",") .. "]"
    end
    local keys = {}
    for k in pairs(v) do keys[#keys + 1] = tostring(k) end
    table.sort(keys)
    local parts = {}
    for _, k in ipairs(keys) do parts[#parts + 1] = '"' .. k .. '":' .. json_encode(v[k]) end
    return "{" .. table.concat(parts, ",") .. "}"
  elseif t == "string" then return '"' .. v .. '"'
  elseif t == "number" or t == "boolean" then return tostring(v) end
  return "null"
end

package.preload["json"] = function() return { decode = json_decode, encode = json_encode } end
MOCK.json_decode = json_decode

-- ---------- lvgl ----------
package.preload["lvgl"] = function()
  local M = {}
  M.disp_hor_res = function() return MOCK.W end
  M.disp_ver_res = function() return MOCK.H end
  M.scr_act = function() return { _scr = true } end
  M.obj = function(parent) return { _p = parent } end
  M.label = function(parent) return { _label = true, _p = parent } end
  M.label_set_text = function(o, t) o.text = t; MOCK.last_text = t end
  M.color_hex = function(v) return v end
  M.img = function(parent, path) return { _img = path } end
  M.obj_del = function(o) o._dead = true end
  M.theme_color = function() return nil end
  setmetatable(M, { __index = function() return function() return nil end end })
  return M
end

-- ---------- keys ----------
package.preload["keys"] = function()
  local M = {}
  local polls, hold = 0, 0
  M.poll = function()
    polls = polls + 1
    if polls == 1 then return nil end          -- 吃掉残留按键那一次
    local step = table.remove(MOCK.queue, 1)
    if not step then return nil end
    hold = step.hold or 0
    return step.k
  end
  M.game = function() return #MOCK.queue > 0 end
  M.down = function() if hold > 0 then hold = hold - 1 return true end return false end
  M.down_b = function() return M.down() end
  M.set_in_game = function(v) MOCK.in_game = v end
  return M
end

-- ---------- delay ----------
package.preload["delay"] = function() return { delay_ms = function() end } end

-- ---------- storage ----------
package.preload["storage"] = function()
  local M = {}
  M.listdir = function(p)
    local out = {}
    for path in pairs(MOCK.fs) do
      local dir, name = path:match("^(.*)/([^/]+)$")
      if dir == p then out[#out + 1] = { name = name, type = "file" } end
    end
    return out
  end
  M.read_file = function(p) local f = MOCK.fs[p]; if f then return f.content end return nil end
  M.write_file = function(p, c)
    MOCK.fs[p] = { content = c, size = #c }
    MOCK.written[#MOCK.written + 1] = p
    return true
  end
  M.remove = function(p)
    if MOCK.fs[p] then MOCK.fs[p] = nil; MOCK.removed[#MOCK.removed + 1] = p; return true end
    return false
  end
  M.stat = function(p) local f = MOCK.fs[p]; if f then return { size = f.size or 0 } end return nil end
  return M
end

-- ---------- net ----------
package.preload["net"] = function()
  local M = {}
  M.base = function() return "http://mock" end
  M.get = function(url) if url:find("store.json") then return MOCK.store_json end return nil end
  M.save = function(url, path)
    MOCK.saved[#MOCK.saved + 1] = path
    MOCK.fs[path] = { content = "bin", size = 1024 }
    return true
  end
  return M
end
"""


def build_payload() -> dict:
    """设备拿到的是 /content/lua/store.json 动态生成的清单，走真实服务端逻辑。"""
    from src.infrastructure.routes.plugin_frontend import _games_store

    return _games_store((ROOT / "src/plugins/games/lua").resolve())


def run(installed_ids, keys_seq):
    """跑一次 store.lua，返回 (ok, err, prints, removed, written, fs, payload)。"""
    payload = build_payload()
    rt = lupa.LuaRuntime(unpack_returned_tuples=True)
    rt.execute(MOCK)
    gt = rt.globals()
    gt.MOCK.W, gt.MOCK.H = 240, 240
    rt.execute("MOCK.store_json = [==[" + json.dumps(payload, ensure_ascii=False) + "]==]")

    seed = ["local function put(p, content, size)",
            "  MOCK.fs[p] = { content = content or '', size = size or #(content or '') }",
            "end"]
    for gid in installed_ids:
        seed.append(f"put('/sdcard/games/{gid}.lua', '-- {gid}', 1200)")
        seed.append(f"put('/sdcard/games/cover_{gid}.bin', 'cover', 112*112*3)")
    payload_installed = json.dumps({"installed": list(installed_ids), "pre": []}, ensure_ascii=False)
    seed.append("put('/sdcard/games/installed.json', [==[" + payload_installed + "]==])")
    rt.execute("\n".join(seed))

    # lupa 自带的 Lua 5.5 拒绝 `x = [{...}]` 这种以 [ 开头的构造器，逐个下标赋值
    lines = ["do", "  local q = {}"]
    for i, (k, hold) in enumerate(keys_seq, 1):
        lines.append(f'  q[{i}] = {{k="{k}", hold={hold}}}')
    lines += ["  MOCK.queue = q", "end"]
    rt.execute("\n".join(lines))

    path = str(LUA).replace("\\", "/")
    ok, err = rt.eval(
        "function(p) local f, e = loadfile(p); if not f then return false, e end; "
        "local ok, er = pcall(f); return ok, er end")(path)

    prints = [str(x) for x in gt.MOCK.prints.values()]
    removed = [str(x) for x in gt.MOCK.removed.values()]
    written = [str(x) for x in gt.MOCK.written.values()]
    fs = {str(k): v for k, v in gt.MOCK.fs.items()}
    return ok, err, prints, removed, written, fs, payload


def scenario_uninstall():
    """已装 dino（非预装）→ 切到已装页 → 长按 B 卸载 → 回到游戏页且 dino 重新上架。"""
    print("\n--- 场景 1：卸载未预装的已装条目 ---")
    ok, err, prints, removed, written, fs, payload = run(
        ["dino"], [("a", 50), ("a", 50), ("b", 50)])
    total = sum(1 for i in payload["items"] if i["category"] == "game")
    views = [l for l in prints if l.startswith("STORE_VIEW")]
    for l in prints:
        print("   ", l)

    fails = []
    if not ok:
        fails.append(f"脚本报错: {err}")
    if views[:1] != [f"STORE_VIEW cat=game n={total - 1}"]:
        fails.append(f"首屏应是游戏页且排除已装 dino（n={total - 1}），实际 {views[:1]}")
    if "STORE_VIEW cat=installed n=1" not in views:
        fails.append(f"「已装」页应只有 dino，实际 {views}")
    if "STORE_UNINSTALL dino" not in prints:
        fails.append("没有触发 dino 卸载")
    if views[-1:] != [f"STORE_VIEW cat=game n={total}"]:
        fails.append(f"卸载后应回到游戏页且 dino 重新上架（n={total}），实际 {views[-1:]}")
    if "/sdcard/games/dino.lua" in fs or "/sdcard/games/cover_dino.bin" in fs:
        fails.append("脚本/封面没删干净")
    body = json.loads(str(fs["/sdcard/games/installed.json"]["content"]))
    if "dino" in (body.get("installed") or []):
        fails.append(f"installed.json 仍含 dino: {body}")
    return fails


def scenario_preinstall_guard():
    """预装条目（flappy）在已装页长按 B 不应被卸载。"""
    print("\n--- 场景 2：预装条目不可卸载 ---")
    ok, err, prints, removed, written, fs, payload = run(
        ["flappy"], [("a", 50), ("a", 50), ("b", 50)])
    for l in prints:
        print("   ", l)

    fails = []
    if not ok:
        fails.append(f"脚本报错: {err}")
    if "STORE_UNINSTALL flappy" in prints:
        fails.append("预装 flappy 被卸载了")
    if "/sdcard/games/flappy.lua" not in fs:
        fails.append("预装 flappy 的文件被删了")
    if "STORE_VIEW cat=installed n=1" not in prints:
        fails.append(f"「已装」页应有 flappy，实际 {[l for l in prints if 'STORE_VIEW' in l]}")
    return fails


def scenario_install():
    """游戏页短按 BOOT 下载首个条目 → 该条目从游戏页消失、已装页 +1。"""
    print("\n--- 场景 3：商店页安装后移入已装页 ---")
    ok, err, prints, removed, written, fs, payload = run(
        ["dino"], [("s", 0), ("a", 50), ("a", 50)])
    total = sum(1 for i in payload["items"] if i["category"] == "game")
    views = [l for l in prints if l.startswith("STORE_VIEW")]
    for l in prints:
        print("   ", l)

    fails = []
    if not ok:
        fails.append(f"脚本报错: {err}")
    # 商店页装了 1 个：17 → 16；已装页：1 → 2
    # 第一条是进店首屏（n=17），第二条才是装完之后重建的商店页
    if views[1:2] != [f"STORE_VIEW cat=game n={total - 2}"]:
        fails.append(f"装完游戏页应为 n={total - 2}，实际 {views[1:2]}")
    if "STORE_VIEW cat=installed n=2" not in views:
        fails.append(f"「已装」页应为 2 项，实际 {views}")
    if len(written) == 0:
        fails.append("没有写 installed.json")
    return fails


def main() -> int:
    all_fails = []
    for fn in (scenario_uninstall, scenario_preinstall_guard, scenario_install):
        fails = fn()
        if fails:
            all_fails += [f"{fn.__name__}: {f}" for f in fails]
            print("   结果: FAIL")
        else:
            print("   结果: PASS")

    print("\n=== 总结 ===")
    if all_fails:
        for f in all_fails:
            print("  FAIL:", f)
        return 1
    print("  PASS: 三个场景全部符合预期")
    return 0


if __name__ == "__main__":
    sys.exit(main())
