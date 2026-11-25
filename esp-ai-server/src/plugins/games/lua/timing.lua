-- 节奏点击：指针进入绿色区域时按 A
local lvgl = require("lvgl")
local keys = require("keys")
local sound = require("sound")
local delay = require("delay")

local W = lvgl.disp_hor_res()
local H = lvgl.disp_ver_res()

local root = lvgl.obj(lvgl.scr_act())
lvgl.obj_set_pos(root, 0, 0)
lvgl.obj_set_size(root, W, H)
lvgl.set_style_bg_color(root, lvgl.color_hex(0x101820))
lvgl.set_style_bg_opa(root, 255)
lvgl.set_style_radius(root, 0)

local function box(parent, x, y, w, h, color)
    local o = lvgl.obj(parent)
    lvgl.obj_set_pos(o, x, y)
    lvgl.obj_set_size(o, w, h)
    lvgl.set_style_bg_color(o, lvgl.color_hex(color))
    lvgl.set_style_bg_opa(o, 255)
    lvgl.set_style_radius(o, 2)
    return o
end

local hud = lvgl.label(root)
lvgl.obj_set_pos(hud, 8, 6)
lvgl.set_style_text_font(hud, "puhui")
lvgl.set_style_text_color(hud, lvgl.color_hex(0xFFFFFF))

local tip = lvgl.label(root)
lvgl.obj_set_pos(tip, 8, H - 20)
lvgl.label_set_text(tip, "A打分  短按BOOT返回")
lvgl.set_style_text_font(tip, "puhui")
lvgl.set_style_text_color(tip, lvgl.color_hex(0x8899A6))

local track = box(root, 12, 130, W - 24, 14, 0x24323D)
local target = box(root, 60, 128, 40, 18, 0x33C48D)
local pointer = box(root, 12, 124, 6, 26, 0xFFD166)

-- 玩法说明
local intro = box(root, 8, 40, W - 16, 140, 0x1B2A36)
local it = lvgl.label(intro)
lvgl.obj_set_pos(it, 10, 8)
lvgl.obj_set_size(it, W - 40, 96)
lvgl.label_set_text(it, "节奏点击\n指针左右移动\n进入绿色区域时按 A 得分\n连续失误 3 次结束\n短按 BOOT 返回菜单")
lvgl.set_style_text_font(it, "puhui")
lvgl.set_style_text_color(it, lvgl.color_hex(0xFFFFFF))
local ib = lvgl.label(intro)
lvgl.obj_set_pos(ib, 10, 110)
lvgl.label_set_text(ib, "按 A 开始")
lvgl.set_style_text_font(ib, "puhui")
lvgl.set_style_text_color(ib, lvgl.color_hex(0xFFD166))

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

local score = 0
local miss = 0
local px = 12
local dir = 5
local tx = 60

local function new_target()
    tx = 12 + math.random(0, math.max(1, (W - 24) - 40))
    lvgl.obj_set_pos(target, tx, 128)
end

new_target()

local back = false

while keys.game() and not back do
    local k = keys.poll()
    if k == "L" then
        back = true
    elseif k == "a" then
        if px + 6 >= tx and px <= tx + 40 then
            score = score + 1
            sound.play("score")
            -- 得分越高指针越快
            dir = 5 + math.min(7, math.floor(score / 3))
        else
            miss = miss + 1
        end
        new_target()
        lvgl.label_set_text(hud, "得分 " .. score .. "   失误 " .. miss)
        if miss >= 3 then
            if not game_over("得分 " .. score) then
                back = true
            else
                score, miss = 0, 0
                dir = 5
                lvgl.label_set_text(hud, "得分 0   失误 0")
                lvgl.label_set_text(tip, "A打分  短按BOOT返回")
                new_target()
            end
        end
    end

    px = px + dir
    if px <= 12 then px = 12; dir = 5 end
    if px >= W - 24 - 6 then px = W - 24 - 6; dir = -5 end
    lvgl.obj_set_pos(pointer, px, 124)
    delay.delay_ms(30)
end

lvgl.obj_del(root)
