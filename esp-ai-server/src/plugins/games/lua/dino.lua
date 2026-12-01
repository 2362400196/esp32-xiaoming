-- 像素恐龙：A 键跳过仙人掌
-- 画面：淡蓝天空渐变 + 远丘剪影 + 沙地纹理；恐龙带脚下投影和跑动尘土
local lvgl = require("lvgl")
local keys = require("keys")
local sound = require("sound")
local delay = require("delay")
local kit = require("gamekit")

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
-- 仙人掌（9x12）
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
-- 云（12x5，3px 格子）
local CLOUD = {
    "...XXXXX....",
    "..XXXXXXX...",
    ".XXXXXXXXX..",
    "XXXXXXXXXXXX",
    ".XXXXXXXXXX.",
}

local root = lvgl.obj(lvgl.scr_act())
lvgl.obj_set_pos(root, 0, 0)
lvgl.obj_set_size(root, W, H)
lvgl.set_style_bg_color(root, lvgl.color_hex(0xEAF3FB))
lvgl.set_style_bg_opa(root, 255)
lvgl.set_style_radius(root, 0)
lvgl.set_style_pad_all(root, 0)

-- ── 天空：极淡的蓝白渐变 + 远丘 ──────────────────────
kit.grad(root, 0, 0, W, GROUND, 0xCFE6F7, 0xF7FBFE, 10)
kit.box(root, -40, GROUND - 40, W + 80, 46, 0xDFE9F0, 40)      -- 远丘（贴地）
kit.box(root, -70, GROUND - 24, W + 140, 30, 0xE9EFF4, 26)     -- 近一点的丘

-- ── 地面 ─────────────────────────────────────────────
kit.box(root, 0, GROUND, W, H - GROUND, 0xF0EAE0, 0)
kit.box(root, 0, GROUND, W, 2, 0x535353, 0)
local speckles = {}
for i = 1, 6 do
    speckles[i] = { obj = kit.box(root, i * 42, GROUND + 5 + (i % 2) * 4, 7, 2, 0xC7C0B4, 1),
                    x = i * 42 }
end

-- ── 云 ───────────────────────────────────────────────
local clouds = {}
for i = 1, 3 do
    local c, cw = kit.sprite(root, CLOUD, 0xE4EEF6, 3)
    clouds[i] = { obj = c, x = 30 + (i - 1) * 90, y = 16 + (i % 2) * 26, w = cw }
end

-- ── 角色与障碍 ───────────────────────────────────────
local frame_a, DW, DH = kit.sprite(root, DINO_A, 0x535353, CELL)
local frame_b = kit.sprite(root, DINO_B, 0x535353, CELL)
local frame_j = kit.sprite(root, DINO_JUMP, 0x535353, CELL)
local cactus1, CW, CH = kit.sprite(root, CACTUS, 0x3E7D3A, CELL)
local cactus2 = kit.sprite(root, CACTUS, 0x3E7D3A, CELL)

local dino_x = 22
local dino_base_y = GROUND - DH
-- 恐龙脚下投影（跳起来时缩小）
local dino_sh = kit.shadow(root, dino_x + DW / 2, GROUND - 3, DW + 6, 60)
-- 跑动尘土：三颗小点，随脚步交替出现
local dust = {}
for i = 1, 3 do
    dust[i] = kit.box(root, -100, GROUND - 3, 3, 3, 0xB9B1A3, 1, 150)
end

local hud = kit.text(root, 8, 6, "得分 0", 0x535353, "puhui", nil, nil, 0xFFFFFF)
local tip = kit.text(root, 8, H - 22, "A=跳  B=急降  下键长按返回", 0x8C99A6, "puhui")

-- 介绍页：把恐龙和仙人掌先挪走
lvgl.obj_set_pos(frame_a, -200, dino_base_y)
lvgl.obj_set_pos(frame_b, -200, dino_base_y)
lvgl.obj_set_pos(frame_j, -200, dino_base_y)
lvgl.obj_set_pos(cactus1, -200, GROUND - CH)
lvgl.obj_set_pos(cactus2, -200, GROUND - CH)
lvgl.obj_set_pos(dino_sh, -200, GROUND - 3)

local intro = kit.modal(root, W, H, W - 20, 142, 0xEDEFF1, 12)
kit.text(intro.panel, 12, 12, "像素恐龙", 0x2F3B45, "puhui22")
kit.text(intro.panel, 12, 44, "按 A 跳过仙人掌\n撞到就结束，速度越来越快\nB 键急降", 0x44525E, "puhui")
kit.text(intro.panel, 12, 106, "松开 A 开始", 0x1E88E5, "puhui")

while keys.game() do
    local k = kit.poll()
    if k == "L" then lvgl.obj_del(root) return end
    if k == "a" then break end
    delay.delay_ms(40)
end
lvgl.obj_del(intro.root)

-- 等开始那一按松开，避免游戏第一帧就起跳
kit.ready(900)

lvgl.obj_set_pos(frame_a, dino_x, dino_base_y)

-- 碰撞盒（收紧到实际像素）
local DINO_HIT_L = dino_x + 8
local DINO_HIT_R = dino_x + DW - 3
local DINO_CLEAR_DY = CH

local function game_over(info)
    sound.play("over")
    local m = kit.modal(root, W, H, W - 36, 126, 0x101A22, 10)
    kit.text(m.panel, 12, 12, "游戏结束", 0xFF8A8A, "puhui22", nil, nil, 0x000000)
    kit.text(m.panel, 12, 42, info, 0xFFFFFF, "puhui")
    kit.text(m.panel, 12, 70, "按 A 重新开始", 0xFFD166, "puhui")
    kit.text(m.panel, 12, 96, "下键长按返回菜单", 0x8899A6, "puhui")
    local ret = false
    while keys.game() do
        local k = kit.poll()
        if k == "L" then break end
        if k == "a" then ret = true break end
        delay.delay_ms(40)
    end
    lvgl.obj_del(m.root)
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
        local k = kit.poll(45)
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
            vy = vy + 1
            if vy > 10 then vy = 10 end
            dy = dy - vy
            if dy <= 0 then
                dy = 0
                vy = 0
            end

            c1x = c1x - speed
            c2x = c2x - speed

            -- 两株仙人掌至少间隔 110px，别凑成跳不过去的一堵墙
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

            speed = 4 + math.floor(score / 6)
            if speed > 9 then speed = 9 end

            if dy < DINO_CLEAR_DY then
                if c1x + CW - 2 > DINO_HIT_L and c1x + 3 < DINO_HIT_R then dead = true end
                if c2x + CW - 2 > DINO_HIT_L and c2x + 3 < DINO_HIT_R then dead = true end
            end
        end

        -- 恐龙三帧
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

        -- 投影随高度收缩
        local sw = math.max(8, math.floor((DW + 6) * (1 - dy / 120)))
        lvgl.obj_set_pos(dino_sh, dino_x + math.floor((DW - sw) / 2), GROUND - 3)
        lvgl.obj_set_size(dino_sh, sw, 5)

        -- 跑动尘土：落地时才有，交替闪现
        for i = 1, 3 do
            if dy == 0 and not dead and (tick + i * 2) % 9 < 3 then
                lvgl.obj_set_pos(dust[i], dino_x - 2 - i * 3, GROUND - 2 - i)
                lvgl.set_style_bg_opa(dust[i], 150 - i * 30)
            else
                lvgl.obj_set_pos(dust[i], -100, GROUND)
            end
        end

        lvgl.obj_set_pos(cactus1, math.floor(c1x), GROUND - CH)
        lvgl.obj_set_pos(cactus2, math.floor(c2x), GROUND - CH)

        for i = 1, #clouds do
            local c = clouds[i]
            c.x = c.x - 0.4
            if c.x < -c.w then c.x = W + math.random(0, 40) end
            lvgl.obj_set_pos(c.obj, math.floor(c.x), c.y)
        end
        for i = 1, #speckles do
            local s = speckles[i]
            s.x = s.x - speed
            if s.x < -10 then s.x = W + math.random(0, 40) end
            lvgl.obj_set_pos(s.obj, math.floor(s.x), GROUND + 5 + (i % 2) * 4)
        end

        kit.text_set(hud, "得分 " .. score)
        delay.delay_ms(20)
    end
    return false
end

while keys.game() do
    if not run() then break end
    kit.ready(900)
    lvgl.obj_set_pos(frame_a, dino_x, dino_base_y)
end

lvgl.obj_del(root)
