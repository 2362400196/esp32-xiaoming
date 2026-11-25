-- 像素小鸟：A 键上升，穿过柱子（点阵像素鸟 + 翅膀动画）
local lvgl = require("lvgl")
local keys = require("keys")
local sound = require("sound")
local delay = require("delay")

local W = lvgl.disp_hor_res()
local H = lvgl.disp_ver_res()
local GROUND = H - 26
local CELL = 2

-- 小鸟身体（12 x 10 点阵）
local BIRD = {
    "....XXXXXX..",
    "..XXXXXXXXX.",
    ".XXXXXXXXXXX",
    ".XXXXXXXXXXX",
    "XXXXXXXXXXXX",
    "XXXXXXXXXXXX",
    ".XXXXXXXXXXX",
    "..XXXXXXXXX.",
    "...XXXXXXX..",
    "....XXXXX...",
}

-- 翅膀三帧（5 x 3 点阵）
local WING_UP = {
    "XXXXX",
    ".XXXX",
    "..XXX",
}
local WING_MID = {
    ".XXX.",
    "XXXXX",
    ".XXX.",
}
local WING_DOWN = {
    "..XXX",
    ".XXXX",
    "XXXXX",
}

-- 立柱（管道）颜色
local PIPE = 0x2FA36B
local PIPE_HI = 0x54C98F
local PIPE_DK = 0x1F7A4E

local root = lvgl.obj(lvgl.scr_act())
lvgl.obj_set_pos(root, 0, 0)
lvgl.obj_set_size(root, W, H)
lvgl.set_style_bg_color(root, lvgl.color_hex(0x7EC8E3))
lvgl.set_style_bg_opa(root, 255)
lvgl.set_style_radius(root, 0)

local function rect(parent, x, y, w, h, color, radius)
    local o = lvgl.obj(parent)
    lvgl.obj_set_pos(o, x, y)
    lvgl.obj_set_size(o, w, h)
    lvgl.set_style_bg_color(o, lvgl.color_hex(color))
    lvgl.set_style_bg_opa(o, 255)
    lvgl.set_style_radius(o, radius or 0)
    return o
end

local function sprite(parent, rows, color, cell)
    cell = cell or CELL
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

-- 云朵（圆角色块）
local function cloud(x, y, w, h)
    local a = rect(root, x, y, w, h, 0xFFFFFF, math.floor(h / 2))
    local b = rect(root, x + 10, y - 6, math.floor(w * 0.55), h, 0xFFFFFF, math.floor(h / 2))
    return { a = a, b = b, x = x, y = y, w = w }
end
local clouds = { cloud(40, 42, 46, 14), cloud(150, 70, 54, 16) }

-- 地面
rect(root, 0, GROUND, W, H - GROUND, 0xD7B57A)
rect(root, 0, GROUND, W, 4, 0x6FBF73)
local tufts = {}
for i = 1, 5 do
    tufts[i] = { obj = rect(root, i * 50, GROUND + 8, 6, 3, 0xC29A5B), x = i * 50 }
end

-- 小鸟：身体 + 眼睛 + 喙 + 三帧翅膀
local body, BW, BH = sprite(root, BIRD, 0xFFD166)
local eye = rect(root, 0, 0, 7, 7, 0xFFFFFF, 3)
local pupil = rect(root, 0, 0, 3, 3, 0x24303A, 1)
local beak1 = rect(root, 0, 0, 7, 4, 0xF39C12, 1)
local beak2 = rect(root, 0, 0, 5, 3, 0xD68910, 1)
local wing_a, WW, WH = sprite(root, WING_UP, 0xFFE08A)
local wing_b = sprite(root, WING_MID, 0xFFE08A)
local wing_c = sprite(root, WING_DOWN, 0xFFE08A)

-- 管道：柱身 + 高光 + 柱口
local pipeTop = rect(root, 0, 0, 22, 60, PIPE)
local pipeTopHi = rect(root, 0, 0, 4, 60, PIPE_HI)
local capTop = rect(root, 0, 0, 28, 12, PIPE)
local capTopHi = rect(root, 0, 0, 4, 12, PIPE_HI)
local capTopDk = rect(root, 0, 0, 28, 2, PIPE_DK)
local pipeBot = rect(root, 0, 0, 22, 60, PIPE)
local pipeBotHi = rect(root, 0, 0, 4, 60, PIPE_HI)
local capBot = rect(root, 0, 0, 28, 12, PIPE)
local capBotHi = rect(root, 0, 0, 4, 12, PIPE_HI)
local capBotDk = rect(root, 0, 0, 28, 2, PIPE_DK)

local hud = lvgl.label(root)
lvgl.obj_set_pos(hud, 8, 6)
lvgl.set_style_text_font(hud, "puhui")
lvgl.set_style_text_color(hud, lvgl.color_hex(0x1B3A4B))
lvgl.label_set_text(hud, "得分 0")

local tip = lvgl.label(root)
lvgl.obj_set_pos(tip, 8, H - 20)
lvgl.set_style_text_font(tip, "puhui")
lvgl.set_style_text_color(tip, lvgl.color_hex(0x5A4630))
lvgl.label_set_text(tip, "A=飞  B=俯冲  短按BOOT返回")

-- 玩法说明
local intro = rect(root, 8, 44, W - 16, 132, 0xFFF6E0, 6)
local it = lvgl.label(intro)
lvgl.obj_set_pos(it, 10, 8)
lvgl.obj_set_size(it, W - 40, 92)
lvgl.label_set_text(it, "像素小鸟\nA 键向上飞，穿过柱子\nB 键俯冲，短按 BOOT 返回菜单\n撞到地面或柱子就结束")
lvgl.set_style_text_font(it, "puhui")
lvgl.set_style_text_color(it, lvgl.color_hex(0x3A3226))
local ib = lvgl.label(intro)
lvgl.obj_set_pos(ib, 10, 106)
lvgl.label_set_text(ib, "按 A 开始")
lvgl.set_style_text_font(ib, "puhui")
lvgl.set_style_text_color(ib, lvgl.color_hex(0xE67E22))

while keys.game() do
    local k = keys.poll()
    if k == "L" then lvgl.obj_del(root) return end
    if k == "a" then break end
    delay.delay_ms(40)
end
lvgl.obj_del(intro)

-- 游戏结束弹框：A 重新开始 / 短按 BOOT 返回菜单
local function game_over(info)
    sound.play("over")
    local p = lvgl.obj(root)
    lvgl.obj_set_pos(p, 18, 58)
    lvgl.obj_set_size(p, W - 36, 126)
    lvgl.set_style_bg_color(p, lvgl.color_hex(0x101A22))
    lvgl.set_style_bg_opa(p, 255)
    lvgl.set_style_radius(p, 8)
    local function t(x, y, s, c)
        local l = lvgl.label(p)
        lvgl.obj_set_pos(l, x, y)
        lvgl.label_set_text(l, s)
        lvgl.set_style_text_font(l, "puhui")
        lvgl.set_style_text_color(l, lvgl.color_hex(c))
    end
    t(12, 10, "游戏结束", 0xFF6B6B)
    t(12, 38, info, 0xFFFFFF)
    t(12, 70, "按 A 重新开始", 0xFFD166)
    t(12, 96, "短按 BOOT 返回菜单", 0x8899A6)
    local ret = false
    while keys.game() do
        local k = keys.poll()
        if k == "L" then break end
        if k == "a" then ret = true break end
        delay.delay_ms(40)
    end
    lvgl.obj_del(p)
    return ret
end

-- 小鸟绘制：身体 + 眼睛 + 喙 + 一帧翅膀
local function draw_bird(bx, by, frame)
    lvgl.obj_set_pos(body, bx, by)
    lvgl.obj_set_pos(eye, bx + 14, by + 4)
    lvgl.obj_set_pos(pupil, bx + 17, by + 6)
    lvgl.obj_set_pos(beak1, bx + 22, by + 8)
    lvgl.obj_set_pos(beak2, bx + 22, by + 12)

    local wy = by + 8
    if frame == 2 then wy = by + 10 end
    if frame == 3 then wy = by + 10 end
    if frame == 1 then
        lvgl.obj_set_pos(wing_a, bx + 6, wy)
        lvgl.obj_set_pos(wing_b, -100, -100)
        lvgl.obj_set_pos(wing_c, -100, -100)
    elseif frame == 2 then
        lvgl.obj_set_pos(wing_a, -100, -100)
        lvgl.obj_set_pos(wing_b, bx + 6, wy)
        lvgl.obj_set_pos(wing_c, -100, -100)
    else
        lvgl.obj_set_pos(wing_a, -100, -100)
        lvgl.obj_set_pos(wing_b, -100, -100)
        lvgl.obj_set_pos(wing_c, bx + 6, wy)
    end
end

local function draw_pipes(px, gap_y, gap_h)
    -- 上管
    lvgl.obj_set_pos(pipeTop, px, 0)
    lvgl.obj_set_size(pipeTop, 22, math.max(0, gap_y - 12))
    lvgl.obj_set_pos(pipeTopHi, px + 3, 0)
    lvgl.obj_set_size(pipeTopHi, 4, math.max(0, gap_y - 12))
    lvgl.obj_set_pos(capTop, px - 3, math.max(0, gap_y - 12))
    lvgl.obj_set_pos(capTopHi, px, math.max(0, gap_y - 12))
    lvgl.obj_set_pos(capTopDk, px - 3, math.max(0, gap_y - 12) + 10)
    -- 下管
    local bot_y = gap_y + gap_h
    lvgl.obj_set_pos(capBot, px - 3, bot_y)
    lvgl.obj_set_pos(capBotHi, px, bot_y)
    lvgl.obj_set_pos(capBotDk, px - 3, bot_y)
    lvgl.obj_set_pos(pipeBot, px, bot_y + 12)
    lvgl.obj_set_size(pipeBot, 22, math.max(0, GROUND - bot_y - 12))
    lvgl.obj_set_pos(pipeBotHi, px + 3, bot_y + 12)
    lvgl.obj_set_size(pipeBotHi, 4, math.max(0, GROUND - bot_y - 12))
end

local function run()
    local by = math.floor(H / 2)
    local vy = 0
    local px = W
    local gap_y = 60
    local gap_h = 72
    local score = 0
    local passed = false
    local dead = false
    local tick = 0

    lvgl.label_set_text(hud, "得分 0")
    lvgl.label_set_text(tip, "A=飞  B=俯冲  短按BOOT返回")

    while keys.game() do
        local k = keys.poll()
        if k == "L" then return false end
        if dead then
            return game_over("得分 " .. score)
        elseif k == "a" then
            vy = -5
        elseif k == "b" then
            vy = 6
        end

        if not dead then
            vy = vy + 1
            if vy > 6 then vy = 6 end
            by = by + vy

            -- 速度随时间/得分逐渐加快
            px = px - (5 + math.min(4, math.floor(score / 3) + math.floor(tick / 900)))
            if px < -28 then
                px = W
                gap_h = math.max(58, 72 - math.floor(score / 4) * 3)
                gap_y = 30 + math.random(0, math.max(0, GROUND - gap_h - 60))
                passed = false
            end

            -- 碰撞盒收紧到鸟身（视觉 24x20，判定 16x14）
            if by < 0 or by + 18 > GROUND then dead = true end
            if px < 40 + 20 and px + 22 > 40 + 4 then
                if by + 3 < gap_y or by + 17 > gap_y + gap_h then dead = true end
            end
            if not passed and px + 22 < 40 then
                passed = true
                score = score + 1
                sound.play("score")
            end
        end

        tick = tick + 1
        local frame = 1
        local m = tick % 9
        if m >= 3 and m < 6 then frame = 2 end
        if m >= 6 then frame = 3 end
        draw_bird(40, by, frame)
        draw_pipes(math.floor(px), gap_y, gap_h)

        -- 云朵缓慢左移
        for i = 1, #clouds do
            local c = clouds[i]
            c.x = c.x - 0.4
            if c.x < -c.w - 20 then c.x = W + math.random(0, 40) end
            lvgl.obj_set_pos(c.a, math.floor(c.x), c.y)
            lvgl.obj_set_pos(c.b, math.floor(c.x) + 10, c.y - 6)
        end
        -- 地面草屑随速度滚动
        for i = 1, #tufts do
            local t = tufts[i]
            t.x = t.x - 5
            if t.x < -10 then t.x = W + math.random(0, 30) end
            lvgl.obj_set_pos(t.obj, math.floor(t.x), GROUND + 8 + (i % 2) * 6)
        end

        lvgl.label_set_text(hud, "得分 " .. score)
        delay.delay_ms(40)
    end
    return false
end

while keys.game() do
    if not run() then break end
end

lvgl.obj_del(root)
