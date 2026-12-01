-- 节奏点击：指针进入绿色区域时按 A
-- 画面：深色渐变面板 + 带刻度的刻度尺轨道 + 有高光的指针 + 生命圆点
local lvgl = require("lvgl")
local keys = require("keys")
local sound = require("sound")
local delay = require("delay")
local kit = require("gamekit")

local W = lvgl.disp_hor_res()
local H = lvgl.disp_ver_res()

local root = lvgl.obj(lvgl.scr_act())
lvgl.obj_set_pos(root, 0, 0)
lvgl.obj_set_size(root, W, H)
lvgl.set_style_bg_color(root, lvgl.color_hex(0x0D1622))
lvgl.set_style_bg_opa(root, 255)
lvgl.set_style_radius(root, 0)
lvgl.set_style_pad_all(root, 0)

kit.grad(root, 0, 0, W, H, 0x0B131C, 0x1E2E3E, 14)

local hud = kit.text(root, 10, 7, "得分 0", 0xFFFFFF, "puhui", nil, nil, 0x000000)
local tip = kit.text(root, 10, H - 20, "A 打分   下键长按返回", 0x7E90A3, "puhui")

-- 生命：三个小圆点，失误一个暗一个
local lives = {}
for i = 1, 3 do
    lives[i] = kit.box(root, W - 22 - (i - 1) * 16, 11, 9, 9, 0xFF6B6B, 5)
end

-- ── 轨道 ─────────────────────────────────────────────
local TRACK_X = 14
local TRACK_W = W - 28
local TRACK_Y = 126
local TRACK_H = 18
kit.box(root, TRACK_X, TRACK_Y, TRACK_W, TRACK_H, 0x22323F, 9)
kit.box(root, TRACK_X + 2, TRACK_Y + 2, TRACK_W - 4, 5, 0x2C3E4D, 3, 200)
-- 刻度：每 20px 一道，让"速度"看得见
for i = 1, math.floor(TRACK_W / 20) do
    kit.box(root, TRACK_X + i * 20, TRACK_Y + 3, 1, 4, 0x3A4E5F, 0, 150)
end

-- 目标区：亮绿 + 中心更亮 + 边光
local TARGET_W = 40
local target = kit.box(root, 60, TRACK_Y - 3, TARGET_W, TRACK_H + 6, 0x2FA873, 7)
local target_in = kit.box(root, 62, TRACK_Y - 1, TARGET_W - 4, TRACK_H + 2, 0x4BD79B, 6, 150)
local target_edge = kit.box(root, 60, TRACK_Y - 3, TARGET_W, 2, 0x8BF0C6, 1, 190)

-- 指针：竖条 + 顶部小三角（两块叠出尖角）+ 高光
local pointer = kit.box(root, 12, TRACK_Y - 10, 5, TRACK_H + 20, 0xFFD166, 2)
local pointer_hi = kit.box(root, 13, TRACK_Y - 9, 2, TRACK_H + 18, 0xFFF0B8, 1, 190)
local pointer_cap = kit.box(root, 10, TRACK_Y - 14, 9, 5, 0xFFD166, 2)
local pointer_glow = kit.box(root, 9, TRACK_Y - 4, 11, TRACK_H + 8, 0xFFD166, 5, 45)

-- ── 说明页 ───────────────────────────────────────────
local intro = kit.modal(root, W, H, W - 20, 140, 0x16232E, 12)
kit.text(intro.panel, 12, 12, "节奏点击", 0xFFFFFF, "puhui22", nil, nil, 0x000000)
kit.text(intro.panel, 12, 44, "指针左右移动\n进入绿色区域时按 A 得分\n连续失误 3 次结束", 0xB8C9D8, "puhui")
kit.text(intro.panel, 12, 108, "松开 A 开始", 0xFFD166, "puhui")

while keys.game() do
    local k = kit.poll()
    if k == "L" then lvgl.obj_del(root) return end
    if k == "a" then break end
    delay.delay_ms(40)
end
lvgl.obj_del(intro.root)

-- 等开始那一按松开：timing 里 A 就是"打分"，多读一次等于白判一次 miss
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

local score = 0
local miss = 0
local px = 12
local dir = 5
local tx = 60

local function refresh_lives()
    for i = 1, 3 do
        lvgl.set_style_bg_color(lives[i], lvgl.color_hex(i <= (3 - miss) and 0xFF6B6B or 0x3A2A2E))
    end
end

local function new_target()
    tx = 12 + math.random(0, math.max(1, TRACK_W - TARGET_W))
    lvgl.obj_set_pos(target, tx, TRACK_Y - 3)
    lvgl.obj_set_pos(target_in, tx + 2, TRACK_Y - 1)
    lvgl.obj_set_pos(target_edge, tx, TRACK_Y - 3)
end

local function reset()
    score, miss = 0, 0
    px, dir = 12, 5
    kit.text_set(hud, "得分 0")
    refresh_lives()
    new_target()
end

refresh_lives()
new_target()

local back = false

while keys.game() and not back do
    local k = kit.poll(45)
    if k == "L" then
        back = true
    elseif k == "a" then
        if px + 5 >= tx and px <= tx + TARGET_W then
            score = score + 1
            sound.play("score")
            dir = 5 + math.min(7, math.floor(score / 3))
            -- 命中反馈：目标区闪一下亮色
            lvgl.set_style_bg_color(target, lvgl.color_hex(0x9CF7CE))
            delay.delay_ms(45)
            lvgl.set_style_bg_color(target, lvgl.color_hex(0x2FA873))
        else
            miss = miss + 1
            sound.play("hit")
            refresh_lives()
            lvgl.set_style_bg_color(target, lvgl.color_hex(0xB44A52))
            delay.delay_ms(60)
            lvgl.set_style_bg_color(target, lvgl.color_hex(0x2FA873))
        end
        new_target()
        kit.text_set(hud, "得分 " .. score)
        if miss >= 3 then
            if not game_over("得分 " .. score) then
                back = true
            else
                kit.ready(900)
                reset()
            end
        end
    end

    px = px + dir
    if px <= 12 then px = 12; dir = math.abs(dir) end
    if px >= TRACK_X + TRACK_W - 5 then px = TRACK_X + TRACK_W - 5; dir = -math.abs(dir) end
    lvgl.obj_set_pos(pointer, px, TRACK_Y - 10)
    lvgl.obj_set_pos(pointer_hi, px + 1, TRACK_Y - 9)
    lvgl.obj_set_pos(pointer_cap, px - 2, TRACK_Y - 14)
    lvgl.obj_set_pos(pointer_glow, px - 3, TRACK_Y - 4)
    delay.delay_ms(30)
end

lvgl.obj_del(root)
