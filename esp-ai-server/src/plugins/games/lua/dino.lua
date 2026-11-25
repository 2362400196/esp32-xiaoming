-- 像素恐龙：A 键跳过仙人掌（点阵像素 + 跑步腿部动画 + 云朵/地面细节）
local lvgl = require("lvgl")
local keys = require("keys")
local sound = require("sound")
local delay = require("delay")

local W = lvgl.disp_hor_res()
local H = lvgl.disp_ver_res()
local GROUND = H - 28
local CELL = 2

-- 恐龙跑步帧 A（左腿在前）16x16
local DINO_A = {
    "..........XXXXX.",
    ".........XXXXXXX",
    ".........XX.XXXX",
    ".........XXXXXXX",
    ".........XXXXXX.",
    ".........XXXX...",
    "XX.......XXXXXX.",
    "XXX.....XXXXXXX.",
    "XXXX...XXXXXXXX.",
    "XXXXXXXXXXXXXXXX",
    ".XXXXXXXXXXXXXXX",
    "..XXXXXXXXXXXX..",
    "...XXXXXXXXXX...",
    "....XXX..XXX....",
    "....XX....XX....",
    "...XXX....XXX...",
}

-- 跑步帧 B（右腿在前）
local DINO_B = {
    "..........XXXXX.",
    ".........XXXXXXX",
    ".........XX.XXXX",
    ".........XXXXXXX",
    ".........XXXXXX.",
    ".........XXXX...",
    "XX.......XXXXXX.",
    "XXX.....XXXXXXX.",
    "XXXX...XXXXXXXX.",
    "XXXXXXXXXXXXXXXX",
    ".XXXXXXXXXXXXXXX",
    "..XXXXXXXXXXXX..",
    "...XXXXXXXXXX...",
    "....XXX..XXX....",
    "...XX......XX...",
    "..XXX.....XXX...",
}

-- 跳跃帧（双腿收起）
local DINO_JUMP = {
    "..........XXXXX.",
    ".........XXXXXXX",
    ".........XX.XXXX",
    ".........XXXXXXX",
    ".........XXXXXX.",
    ".........XXXX...",
    "XX.......XXXXXX.",
    "XXX.....XXXXXXX.",
    "XXXX...XXXXXXXX.",
    "XXXXXXXXXXXXXXXX",
    ".XXXXXXXXXXXXXXX",
    "..XXXXXXXXXXXX..",
    "...XXXXXXXXXX...",
    "....XXX..XXX....",
    "...XXX....XXX...",
    "................",
}

-- 仙人掌点阵（10x12 → 20x24 像素）
local CACTUS = {
    "...XX....",
    "...XX....",
    "X..XX....",
    "X..XX..X.",
    "X..XX..X.",
    "XXXXX..X.",
    ".XXXXXXX.",
    "...XX....",
    "...XX....",
    "...XX....",
    "...XX....",
    "...XX....",
}

-- 云朵点阵（12x5，用 3px 格子放大 → 36x15）
local CLOUD = {
    "...XXXXX....",
    "..XXXXXXX...",
    ".XXXXXXXXX..",
    "XXXXXXXXXXXX",
    ".XXXXXXXXXX.",
}
local CLOUD_CELL = 3

local root = lvgl.obj(lvgl.scr_act())
lvgl.obj_set_pos(root, 0, 0)
lvgl.obj_set_size(root, W, H)
lvgl.set_style_bg_color(root, lvgl.color_hex(0xF7F7F7))
lvgl.set_style_bg_opa(root, 255)
lvgl.set_style_radius(root, 0)

local function rect(parent, x, y, w, h, color)
    local o = lvgl.obj(parent)
    lvgl.obj_set_pos(o, x, y)
    lvgl.obj_set_size(o, w, h)
    lvgl.set_style_bg_color(o, lvgl.color_hex(color))
    lvgl.set_style_bg_opa(o, 255)
    lvgl.set_style_radius(o, 0)
    return o
end

-- 点阵精灵：每行连续像素合并成一条矩形，减少对象数、提升帧率
-- cell 支持非整数（如 1.5），但传给 LVGL 的坐标/尺寸必须是整数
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

-- 地面：主线 + 滚动的小石子
rect(root, 0, GROUND, W, 2, 0x535353)
local speckles = {}
for i = 1, 5 do
    local s = rect(root, i * 48, GROUND + 4 + (i % 2) * 3, 6, 2, 0xC0C4C7)
    speckles[i] = {obj = s, x = i * 48}
end

-- 云朵（放大到 36x15，更容易看清）
local clouds = {}
for i = 1, 3 do
    local c, cw = sprite(root, CLOUD, 0xD5DADF, CLOUD_CELL)
    clouds[i] = {obj = c, x = 30 + (i - 1) * 90, y = 18 + (i % 2) * 26, w = cw}
end

local frame_a, DW, DH = sprite(root, DINO_A, 0x535353)
local frame_b = sprite(root, DINO_B, 0x535353)
local frame_j = sprite(root, DINO_JUMP, 0x535353)
local cactus1, CW, CH = sprite(root, CACTUS, 0x3E7D3A)
local cactus2 = sprite(root, CACTUS, 0x3E7D3A)

local hud = lvgl.label(root)
lvgl.obj_set_pos(hud, 8, 6)
lvgl.set_style_text_font(hud, "puhui")
lvgl.set_style_text_color(hud, lvgl.color_hex(0x535353))
lvgl.label_set_text(hud, "得分 0")

local tip = lvgl.label(root)
lvgl.obj_set_pos(tip, 8, H - 22)
lvgl.label_set_text(tip, "A=跳  B=急降  短按BOOT返回")
lvgl.set_style_text_font(tip, "puhui")
lvgl.set_style_text_color(tip, lvgl.color_hex(0x8899A6))

-- 玩法说明（不显示恐龙）
local intro = rect(root, 6, 40, W - 12, 136, 0xEDEFF1)
local it = lvgl.label(intro)
lvgl.obj_set_pos(it, 10, 8)
lvgl.obj_set_size(it, W - 40, 96)
lvgl.label_set_text(it, "像素恐龙\n按 A 跳过仙人掌\n撞到就结束，速度越来越快\nB 键急降，短按 BOOT 返回菜单")
lvgl.set_style_text_font(it, "puhui")
lvgl.set_style_text_color(it, lvgl.color_hex(0x333333))
local ib = lvgl.label(intro)
lvgl.obj_set_pos(ib, 10, 110)
lvgl.label_set_text(ib, "按 A 开始")
lvgl.set_style_text_font(ib, "puhui")
lvgl.set_style_text_color(ib, lvgl.color_hex(0x1E88E5))

local dino_x = 22
local dino_base_y = GROUND - DH
-- 介绍页隐藏恐龙和仙人掌，按 A 开始后才出现
lvgl.obj_set_pos(frame_a, -200, dino_base_y)
lvgl.obj_set_pos(frame_b, -200, dino_base_y)
lvgl.obj_set_pos(frame_j, -200, dino_base_y)
lvgl.obj_set_pos(cactus1, -200, GROUND - CH)
lvgl.obj_set_pos(cactus2, -200, GROUND - CH)

while keys.game() do
    local k = keys.poll()
    if k == "L" then lvgl.obj_del(root) return end
    if k == "a" then break end
    delay.delay_ms(40)
end
lvgl.obj_del(intro)

-- 开始游戏：恐龙出场
lvgl.obj_set_pos(frame_a, dino_x, dino_base_y)

-- 碰撞盒（收紧到实际像素，避免"看着没碰到却判死"）
-- 仙人掌高 24px，dy >= 24 才算真正跳过
local DINO_HIT_L = dino_x + 8
local DINO_HIT_R = dino_x + DW - 3
local DINO_CLEAR_DY = CH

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

local function run()
    local dy = 0
    local vy = 0
    local c1x = W + 80
    local c2x = W + 200
    local score = 0
    local speed = 4
    local dead = false
    local p1, p2 = false, false
    local tick = 0

    while keys.game() do
        local k = keys.poll()
        if k == "L" then return false end

        if dead then
            return game_over("得分 " .. score)
        elseif k == "a" and dy == 0 then
            vy = -11
            sound.play("jump")
        elseif k == "b" and dy > 0 then
            vy = 10
        end

        if not dead then
            -- 整数物理：LVGL 的 obj_set_pos 只接受整数坐标
            vy = vy + 1
            if vy > 10 then vy = 10 end
            dy = dy - vy
            if dy <= 0 then
                dy = 0
                vy = 0
            end

            c1x = c1x - speed
            c2x = c2x - speed

            -- 重生成：保持两株仙人掌之间至少 110px，避免"一堵墙"跳不过去
            if c1x < -CW - 5 then
                c1x = W + math.random(60, 110)
                if c1x - c2x < 110 and c2x > 0 then c1x = c2x + 110 end
                p1 = false
            end
            if c2x < -CW - 5 then
                c2x = W + math.random(60, 110)
                if c2x - c1x < 110 and c1x > 0 then c2x = c1x + 110 end
                p2 = false
            end

            if not p1 and c1x + CW < DINO_HIT_L then p1 = true; score = score + 1; sound.play("score") end
            if not p2 and c2x + CW < DINO_HIT_L then p2 = true; score = score + 1; sound.play("score") end

            -- 初始 4px/帧，每 6 分 +1，最快 9
            speed = 4 + math.floor(score / 6)
            if speed > 9 then speed = 9 end

            if dy < DINO_CLEAR_DY then
                if c1x + CW - 2 > DINO_HIT_L and c1x + 3 < DINO_HIT_R then dead = true end
                if c2x + CW - 2 > DINO_HIT_L and c2x + 3 < DINO_HIT_R then dead = true end
            end
        end

        -- 恐龙三帧：跑 A/B 交替，跳跃时用收腿帧
        local y = dino_base_y - dy
        tick = tick + 1
        if dy > 0 then
            lvgl.obj_set_pos(frame_a, -200, y)
            lvgl.obj_set_pos(frame_b, -200, y)
            lvgl.obj_set_pos(frame_j, dino_x, y)
        elseif tick % 8 < 4 then
            lvgl.obj_set_pos(frame_a, dino_x, y)
            lvgl.obj_set_pos(frame_b, -200, y)
            lvgl.obj_set_pos(frame_j, -200, y)
        else
            lvgl.obj_set_pos(frame_a, -200, y)
            lvgl.obj_set_pos(frame_b, dino_x, y)
            lvgl.obj_set_pos(frame_j, -200, y)
        end

        lvgl.obj_set_pos(cactus1, c1x, GROUND - CH)
        lvgl.obj_set_pos(cactus2, c2x, GROUND - CH)

        -- 云朵缓慢左移
        for i = 1, #clouds do
            local c = clouds[i]
            c.x = c.x - 0.4
            if c.x < -c.w then c.x = W + math.random(0, 40) end
            lvgl.obj_set_pos(c.obj, math.floor(c.x), c.y)
        end
        -- 地面碎石随速度滚动
        for i = 1, #speckles do
            local s = speckles[i]
            s.x = s.x - speed
            if s.x < -8 then s.x = W + math.random(0, 40) end
            lvgl.obj_set_pos(s.obj, math.floor(s.x), GROUND + 4 + (i % 2) * 3)
        end

        lvgl.label_set_text(hud, "得分 " .. score)
        delay.delay_ms(20)
    end
    return false
end

while keys.game() do
    if not run() then break end
end

lvgl.obj_del(root)
