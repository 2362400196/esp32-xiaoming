-- 像素小鸟：A 键上升，穿过柱子
-- 画面：天空渐变 + 远近两层云 + 草地/土坡；管道带高光和暗边，柱口有厚度
local lvgl = require("lvgl")
local keys = require("keys")
local sound = require("sound")
local delay = require("delay")
local kit = require("gamekit")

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
-- 翅膀三帧（5 x 3）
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

local PIPE = 0x2FA36B
local PIPE_HI = 0x6BD9A2
local PIPE_DK = 0x1B6B44

local root = lvgl.obj(lvgl.scr_act())
lvgl.obj_set_pos(root, 0, 0)
lvgl.obj_set_size(root, W, H)
lvgl.set_style_bg_color(root, lvgl.color_hex(0x8FD3EA))
lvgl.set_style_bg_opa(root, 255)
lvgl.set_style_radius(root, 0)
lvgl.set_style_pad_all(root, 0)

-- ── 天空 ─────────────────────────────────────────────
kit.grad(root, 0, 0, W, GROUND, 0x63B8DE, 0xC9EBF7, 12)

-- ── 云：远近两层，远层更淡更小 ───────────────────────
local function cloud(x, y, w, h, color, opa)
    local a = kit.box(root, x, y, w, h, color, math.floor(h / 2), opa)
    local b = kit.box(root, x + math.floor(w * 0.22), y - math.floor(h * 0.45),
                      math.floor(w * 0.55), h, color, math.floor(h / 2), opa)
    return { a = a, b = b, x = x, y = y, w = w }
end
local clouds = {
    cloud(34, 46, 48, 13, 0xF2FAFF, 150),
    cloud(152, 74, 56, 15, 0xFFFFFF, 190),
    cloud(96, 24, 38, 10, 0xF2FAFF, 110),
}

-- ── 地面：草皮 + 土 + 草叶 ───────────────────────────
kit.box(root, 0, GROUND, W, H - GROUND, 0xE3C88E, 0)
kit.box(root, 0, GROUND, W, 5, 0x6FBF73, 0)
kit.box(root, 0, GROUND, W, 2, 0x54A45C, 0)
local tufts = {}
for i = 1, 6 do
    tufts[i] = { obj = kit.box(root, i * 42, GROUND + 7, 2, 5, 0x6FBF73, 1), x = i * 42 }
end

-- ── 小鸟：身体 + 眼 + 喙 + 三帧翅膀 ─────────────────
local body, BW, BH = kit.sprite(root, BIRD, 0xFFD166, CELL)
local belly = kit.box(root, 0, 0, 12, 5, 0xFFE9A8, 3, 200)     -- 腹部亮部
local eye = kit.box(root, 0, 0, 7, 7, 0xFFFFFF, 3)
local pupil = kit.box(root, 0, 0, 3, 3, 0x24303A, 2)
local beak1 = kit.box(root, 0, 0, 8, 4, 0xF39C12, 2)
local beak2 = kit.box(root, 0, 0, 6, 3, 0xD68910, 1)
local wing_a, WW, WH = kit.sprite(root, WING_UP, 0xFFE08A, CELL)
local wing_b = kit.sprite(root, WING_MID, 0xFFE08A, CELL)
local wing_c = kit.sprite(root, WING_DOWN, 0xFFE08A, CELL)

-- ── 管道：柱身 + 高光 + 暗边 + 柱口有厚度 ────────────
local pipeTop = kit.box(root, 0, 0, 22, 60, PIPE, 2)
local pipeTopHi = kit.box(root, 0, 0, 5, 60, PIPE_HI, 2, 200)
local pipeTopDk = kit.box(root, 0, 0, 3, 60, PIPE_DK, 1, 170)
local capTop = kit.box(root, 0, 0, 28, 13, PIPE, 3)
local capTopHi = kit.box(root, 0, 0, 5, 13, PIPE_HI, 2, 210)
local capTopDk = kit.box(root, 0, 0, 28, 3, PIPE_DK, 1, 190)
local pipeBot = kit.box(root, 0, 0, 22, 60, PIPE, 2)
local pipeBotHi = kit.box(root, 0, 0, 5, 60, PIPE_HI, 2, 200)
local pipeBotDk = kit.box(root, 0, 0, 3, 60, PIPE_DK, 1, 170)
local capBot = kit.box(root, 0, 0, 28, 13, PIPE, 3)
local capBotHi = kit.box(root, 0, 0, 5, 13, PIPE_HI, 2, 210)
local capBotDk = kit.box(root, 0, 0, 28, 3, PIPE_DK, 1, 190)

local hud = kit.text(root, 8, 6, "得分 0", 0x14384A, "puhui", nil, nil, 0xFFFFFF)
local tip = kit.text(root, 8, H - 20, "A=飞  B=俯冲  下键长按返回", 0x6B5133, "puhui")

-- ── 说明页 ───────────────────────────────────────────
local intro = kit.modal(root, W, H, W - 20, 138, 0xFFF8E7, 12)
kit.text(intro.panel, 12, 12, "像素小鸟", 0x3A3226, "puhui22")
kit.text(intro.panel, 12, 44, "A 键向上飞，穿过柱子\nB 键俯冲\n撞到地面或柱子就结束", 0x5B4C36, "puhui")
kit.text(intro.panel, 12, 104, "松开 A 开始", 0xE67E22, "puhui")

while keys.game() do
    local k = kit.poll()
    if k == "L" then lvgl.obj_del(root) return end
    if k == "a" then break end
    delay.delay_ms(40)
end
lvgl.obj_del(intro.root)
kit.ready(900)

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

local function draw_bird(bx, by, frame)
    lvgl.obj_set_pos(body, bx, by)
    lvgl.obj_set_pos(belly, bx + 2, by + 11)
    lvgl.obj_set_pos(eye, bx + 14, by + 4)
    lvgl.obj_set_pos(pupil, bx + 17, by + 6)
    lvgl.obj_set_pos(beak1, bx + 22, by + 8)
    lvgl.obj_set_pos(beak2, bx + 22, by + 12)

    local wy = by + 8
    if frame >= 2 then wy = by + 10 end
    lvgl.obj_set_pos(wing_a, -100, -100)
    lvgl.obj_set_pos(wing_b, -100, -100)
    lvgl.obj_set_pos(wing_c, -100, -100)
    if frame == 1 then
        lvgl.obj_set_pos(wing_a, bx + 6, wy)
    elseif frame == 2 then
        lvgl.obj_set_pos(wing_b, bx + 6, wy)
    else
        lvgl.obj_set_pos(wing_c, bx + 6, wy)
    end
end

local function draw_pipes(px, gap_y, gap_h)
    local top_h = math.max(0, gap_y - 13)
    lvgl.obj_set_pos(pipeTop, px, 0)
    lvgl.obj_set_size(pipeTop, 22, top_h)
    lvgl.obj_set_pos(pipeTopHi, px + 3, 0)
    lvgl.obj_set_size(pipeTopHi, 5, top_h)
    lvgl.obj_set_pos(pipeTopDk, px + 19, 0)
    lvgl.obj_set_size(pipeTopDk, 3, top_h)
    lvgl.obj_set_pos(capTop, px - 3, top_h)
    lvgl.obj_set_pos(capTopHi, px, top_h)
    lvgl.obj_set_pos(capTopDk, px - 3, top_h + 10)

    local bot_y = gap_y + gap_h
    lvgl.obj_set_pos(capBot, px - 3, bot_y)
    lvgl.obj_set_pos(capBotHi, px, bot_y)
    lvgl.obj_set_pos(capBotDk, px - 3, bot_y)
    local bot_h = math.max(0, GROUND - bot_y - 13)
    lvgl.obj_set_pos(pipeBot, px, bot_y + 13)
    lvgl.obj_set_size(pipeBot, 22, bot_h)
    lvgl.obj_set_pos(pipeBotHi, px + 3, bot_y + 13)
    lvgl.obj_set_size(pipeBotHi, 5, bot_h)
    lvgl.obj_set_pos(pipeBotDk, px + 19, bot_y + 13)
    lvgl.obj_set_size(pipeBotDk, 3, bot_h)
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

    kit.text_set(hud, "得分 0")

    while keys.game() do
        local k = kit.poll(50)
        if k == "L" then return false end
        if dead then
            return game_over("得分 " .. score)
        elseif k == "a" then
            vy = -5
            sound.play("jump")
        elseif k == "b" then
            vy = 6
        end

        if not dead then
            vy = vy + 1
            if vy > 6 then vy = 6 end
            by = by + vy

            px = px - (5 + math.min(4, math.floor(score / 4) + math.floor(tick / 1200)))
            if px < -28 then
                px = W
                gap_h = math.max(58, 72 - math.floor(score / 4) * 3)
                gap_y = 30 + math.random(0, math.max(0, GROUND - gap_h - 60))
                passed = false
            end

            -- 判定盒收紧到鸟身（视觉 24x20，判定 16x14）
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

        for i = 1, #clouds do
            local c = clouds[i]
            c.x = c.x - 0.35
            if c.x < -c.w - 20 then c.x = W + math.random(0, 40) end
            lvgl.obj_set_pos(c.a, math.floor(c.x), c.y)
            lvgl.obj_set_pos(c.b, math.floor(c.x) + math.floor(c.w * 0.22), c.y - 6)
        end
        for i = 1, #tufts do
            local t = tufts[i]
            t.x = t.x - 5
            if t.x < -6 then t.x = W + math.random(0, 30) end
            lvgl.obj_set_pos(t.obj, math.floor(t.x), GROUND + 7 + (i % 2) * 6)
        end

        kit.text_set(hud, "得分 " .. score)
        delay.delay_ms(40)
    end
    return false
end

while keys.game() do
    if not run() then break end
    kit.ready(900)
end

lvgl.obj_del(root)
