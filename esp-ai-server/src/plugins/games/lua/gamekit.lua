--[[
gamekit.lua —— 所有小游戏共用的「输入防抖」+「绘图工具」

为什么需要它
------------
1) 输入防抖
   游戏多是一键式（A 开始 / A 跳 / A 攻击），而"开始"和"操作"常常是同一个键。
   玩家按 A 开始后手指还按着，浅层循环里就直接读到这次按压 ——
   jump.lua 会立刻进入蓄力、松手就跳，一步没走就掉坑；
   抖动机还会在松手瞬间再补一个 press，游戏第一帧凭空多一个按键
   （dino 立刻起跳、whack 直接判错）。
   固件侧已经加了抑制窗口：keys.set_in_game(true) 之后，直到所有键松开
   才重新放行事件、down() 恒为 false。这里再做一层 Lua 兜底，
   保证旧固件（没有抑制窗口）也不会出问题。

2) 绘图
   固件暴露的 LVGL 能力只有矩形/圆角/边框/透明度/线段/标签/图片，
   没有渐变、阴影、变换。所以"美化"只能靠组合：
     - grad()   多条横色带拼出竖向渐变（天空/水面）
     - shadow() 半透明圆角块垫在角色下面当投影
     - frame()  主体 + 1px 亮边 + 底部暗边，摆脱"纯色方块"感
     - dots()   一把小圆点（星星/草屑/沙砾）
     - text()   带描边文字，压在任意背景上都清楚

用法
----
    local kit = require("gamekit")
    ...
    kit.ready()                 -- 进游戏 / 重开一局：清事件 + 等松手
    ...
    local sky = kit.grad(root, 0, 0, W, 180, 0x2E6FB7, 0x9FD4F0, 12)
]]

local lvgl = require("lvgl")
local keys = require("keys")
local delay = require("delay")

local kit = {}

-- ==================== 输入 ====================

-- 清空固件侧的待处理事件；老固件没有 flush 时退化成轮询清空
function kit.flush()
    if keys.flush then
        keys.flush()
    else
        while keys.poll() do end
    end
end

local function a_down()
    if not keys.down then return false end
    local ok, v = pcall(keys.down)
    return ok and v or false
end

local function b_down()
    if not keys.down_b then return false end
    local ok, v = pcall(keys.down_b)
    return ok and v or false
end

--[[ 等所有键松开。
     固件抑制窗口会在松手后自动放行；这里只是保证 Lua 这一层
     不会在"还按着"的时候就开始消费事件。
     timeout_ms 到点也返回，避免一直卡住（比如按键坏了）。 ]]
function kit.wait_release(timeout_ms)
    timeout_ms = timeout_ms or 800
    local steps = math.floor(timeout_ms / 10)
    for _ = 1, steps do
        if not keys.game() then return true end
        if not a_down() and not b_down() then
            -- 多等 30ms 让松手抖动过去，再确认一次
            delay.delay_ms(30)
            if not a_down() and not b_down() then return true end
        end
        delay.delay_ms(10)
    end
    return false
end

--[[ 一局开始前调用。重新开抑制窗口 + 清事件 + 等松手。
     注意：固件里 keys.set_in_game(true) 每次调用都会重置抑制窗口，
     所以重开一局时也直接调这个函数。 ]]
function kit.ready(timeout_ms)
    if keys.set_in_game then keys.set_in_game(true) end
    kit.flush()
    kit.wait_release(timeout_ms or 800)
    kit.flush()
end

-- 当前 A/B 是否按住（固件抑制窗口内恒为 false）。
-- 老固件没有 down 绑定，退化成 false（蓄力类玩法只有新固件可用）。
function kit.down()
    return a_down()
end

function kit.down_b()
    return b_down()
end

--[[ 轮询一次按键，带"同一按键最小间隔"保护。
     间隔内的重复事件直接丢掉，避免连按/抖动被当成两次操作。
     返回 nil 表示这一帧没有有效输入。 ]]
local last_ev, last_ms = nil, 0
function kit.poll(gap_ms)
    gap_ms = gap_ms or 60
    local k = keys.poll()
    if not k then return nil end
    local now = 0
    local sys = package.loaded["system"]
    if sys and sys.millis then now = sys.millis() end
    if k == last_ev and now > 0 and (now - last_ms) < gap_ms then
        return nil            -- 太密，视为同一次按下的尾巴
    end
    last_ev, last_ms = k, now
    return k
end

-- ==================== 颜色 ====================

local function ch(c, shift)
    return math.floor(c / shift) % 256
end

-- 颜色线性插值：t=0 得 c1，t=1 得 c2
function kit.mix(c1, c2, t)
    if t < 0 then t = 0 elseif t > 1 then t = 1 end
    local r = math.floor(ch(c1, 65536) + (ch(c2, 65536) - ch(c1, 65536)) * t + 0.5)
    local g = math.floor(ch(c1, 256) + (ch(c2, 256) - ch(c1, 256)) * t + 0.5)
    local b = math.floor((c1 % 256) + ((c2 % 256) - (c1 % 256)) * t + 0.5)
    return r * 65536 + g * 256 + b
end

-- 压暗（k<1）/ 提亮（k>1）
function kit.shade(c, k)
    local function f(v)
        v = math.floor(v * k + 0.5)
        if v < 0 then return 0 elseif v > 255 then return 255 end
        return v
    end
    return f(ch(c, 65536)) * 65536 + f(ch(c, 256)) * 256 + f(c % 256)
end

-- ==================== 图元 ====================

--[[ 基础块。返回对象。
     opa 省略时 255（不透明）。 ]]
function kit.box(parent, x, y, w, h, color, radius, opa)
    local o = lvgl.obj(parent)
    lvgl.obj_set_pos(o, x, y)
    lvgl.obj_set_size(o, w, h)
    lvgl.set_style_bg_color(o, lvgl.color_hex(color))
    lvgl.set_style_bg_opa(o, opa or 255)
    lvgl.set_style_radius(o, radius or 0)
    return o
end

-- 竖向渐变：把 h 拆成 steps 条色带，自 c1 过渡到 c2。
-- 返回对象数组，改尺寸时整组一起改（一般背景不需要动）。
function kit.grad(parent, x, y, w, h, c1, c2, steps)
    steps = steps or 10
    local seg = math.floor(h / steps)
    local objs = {}
    for i = 0, steps - 1 do
        local yy = y + i * seg
        local hh = (i == steps - 1) and (h - i * seg) or seg
        if hh <= 0 then break end
        objs[#objs + 1] = kit.box(parent, x, yy, w, hh, kit.mix(c1, c2, i / (steps - 1)), 0)
    end
    return objs
end

--[[ 有体积感的块：主体 + 顶部亮边 + 底部暗边。
     比纯色方块多 2 个对象，但立刻不像"贴图占位"。
     border 为真时再画一圈描边（角色用）。 ]]
function kit.frame(parent, x, y, w, h, color, radius, border)
    local base = kit.box(parent, x, y, w, h, color, radius)
    local hi = kit.box(parent, x + 1, y + 1, w - 2, math.max(1, math.floor(h * 0.22)),
                       kit.shade(color, 1.22), math.max(0, (radius or 0) - 1), 150)
    local lo = kit.box(parent, x + 1, y + h - math.max(2, math.floor(h * 0.18)),
                       w - 2, math.max(2, math.floor(h * 0.18)),
                       kit.shade(color, 0.76), 0, 120)
    local objs = { base = base, hi = hi, lo = lo }
    if border then
        lvgl.set_style_border_width(base, 1)
        lvgl.set_style_border_color(base, lvgl.color_hex(kit.shade(color, 0.55)))
    end
    return objs
end

-- 把 frame 整组挪到 (x, y)。宽度变化时一并重算内部亮/暗边。
function kit.frame_move(f, x, y, w, h)
    lvgl.obj_set_pos(f.base, x, y)
    lvgl.obj_set_size(f.base, w, h)
    lvgl.obj_set_pos(f.hi, x + 1, y + 1)
    lvgl.obj_set_size(f.hi, w - 2, math.max(1, math.floor(h * 0.22)))
    lvgl.obj_set_pos(f.lo, x + 1, y + h - math.max(2, math.floor(h * 0.18)))
    lvgl.obj_set_size(f.lo, w - 2, math.max(2, math.floor(h * 0.18)))
end

-- 投影：角色脚下的半透明椭圆（用大圆角块近似）
function kit.shadow(parent, cx, y, w, alpha)
    return kit.box(parent, cx - math.floor(w / 2), y, w, math.max(4, math.floor(w / 4)),
                   0x000000, math.max(2, math.floor(w / 4)), alpha or 46)
end

-- 一簇小点：用于星星、草屑、沙砾。返回对象数组，可整组平移。
function kit.dots(parent, n, x0, x1, y0, y1, color, r, opa, seed)
    local objs = {}
    if seed then math.randomseed(seed) end
    for i = 1, n do
        local x = x0 + math.random(0, math.max(0, x1 - x0))
        local y = y0 + math.random(0, math.max(0, y1 - y0))
        local rr = r or 1
        objs[i] = kit.box(parent, x, y, rr * 2, rr * 2, color, rr, opa or 255)
    end
    return objs
end

--[[ 带描边文字。
     shadow=1 时先铺一层 1px 偏移的深色字，再压主字，
     任何背景上都能读清。返回 {main, sh}。 ]]
function kit.text(parent, x, y, s, color, size, align, w, shadow_color)
    local sh = nil
    if shadow_color then
        sh = lvgl.label(parent)
        lvgl.obj_set_pos(sh, x + 1, y + 1)
        if w then lvgl.obj_set_size(sh, w, 0) end
        lvgl.label_set_text(sh, s)
        lvgl.set_style_text_font(sh, size or "puhui")
        lvgl.set_style_text_color(sh, lvgl.color_hex(shadow_color))
        if align then lvgl.set_style_text_align(sh, align) end
    end
    local l = lvgl.label(parent)
    lvgl.obj_set_pos(l, x, y)
    if w then lvgl.obj_set_size(l, w, 0) end
    lvgl.label_set_text(l, s)
    lvgl.set_style_text_font(l, size or "puhui")
    lvgl.set_style_text_color(l, lvgl.color_hex(color))
    if align then lvgl.set_style_text_align(l, align) end
    return { main = l, sh = sh }
end

-- 改文字（主字和描边字一起改）
function kit.text_set(t, s)
    if t and t.main then lvgl.label_set_text(t.main, s) end
    if t and t.sh then lvgl.label_set_text(t.sh, s) end
end

-- 点阵精灵：每行连续像素合并成一条矩形，对象数少、帧率高。
-- cell 可为小数（如 1.5），但下发给 LVGL 的坐标/尺寸取整。
function kit.sprite(parent, rows, color, cell)
    cell = cell or 2
    local cols = string.len(rows[1])
    local w = math.floor(cols * cell)
    local h = math.floor(#rows * cell)
    local c = lvgl.obj(parent)
    lvgl.obj_set_pos(c, 0, 0)
    lvgl.obj_set_size(c, w, h)
    lvgl.set_style_bg_opa(c, 0)
    lvgl.set_style_radius(c, 0)
    for r = 1, #rows do
        local line = rows[r]
        local i = 1
        while i <= cols do
            local s = string.find(line, "X", i, true)
            if not s then break end
            local e = s
            while e + 1 <= cols and string.sub(line, e + 1, e + 1) == "X" do
                e = e + 1
            end
            local x0 = math.floor((s - 1) * cell)
            local x1 = math.floor(e * cell)
            local y0 = math.floor((r - 1) * cell)
            local y1 = math.floor(r * cell)
            local px = lvgl.obj(c)
            lvgl.obj_set_pos(px, x0, y0)
            lvgl.obj_set_size(px, x1 - x0, y1 - y0)
            lvgl.set_style_bg_color(px, lvgl.color_hex(color))
            lvgl.set_style_bg_opa(px, 255)
            lvgl.set_style_radius(px, 0)
            i = e + 1
        end
    end
    return c, w, h
end

-- ==================== 通用弹层 ====================

--[[ 居中的半透明遮罩 + 面板，用于开始/结束提示。
     返回 {root, panel, w, h}，调用方自己往 panel 里放字。 ]]
function kit.modal(parent, W, H, panel_w, panel_h, bg, radius)
    local mask = kit.box(parent, 0, 0, W, H, 0x000000, 0, 110)
    local pw = panel_w or (W - 40)
    local ph = panel_h or 132
    local px = math.floor((W - pw) / 2)
    local py = math.floor((H - ph) / 2)
    local panel = kit.box(mask, px, py, pw, ph, bg or 0x101A22, radius or 12, 245)
    lvgl.set_style_border_width(panel, 1)
    lvgl.set_style_border_color(panel, lvgl.color_hex(kit.shade(bg or 0x101A22, 2.0)))
    return { root = mask, panel = panel, x = px, y = py, w = pw, h = ph }
end

return kit
