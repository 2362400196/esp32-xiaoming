-- 反应速度：变绿后尽快按 A
local lvgl = require("lvgl")
local keys = require("keys")
local sound = require("sound")
local delay = require("delay")
local system = require("system")

local W = lvgl.disp_hor_res()
local H = lvgl.disp_ver_res()

local root = lvgl.obj(lvgl.scr_act())
lvgl.obj_set_pos(root, 0, 0)
lvgl.obj_set_size(root, W, H)
lvgl.set_style_bg_color(root, lvgl.color_hex(0x101820))
lvgl.set_style_bg_opa(root, 255)
lvgl.set_style_radius(root, 0)

local msg = lvgl.label(root)
lvgl.obj_set_pos(msg, 12, 60)
lvgl.obj_set_size(msg, W - 24, 40)
lvgl.set_style_text_font(msg, "puhui")
lvgl.set_style_text_color(msg, lvgl.color_hex(0xFFFFFF))

local big = lvgl.label(root)
lvgl.obj_set_pos(big, 12, 104)
lvgl.obj_set_size(big, W - 24, 56)
lvgl.set_style_text_font(big, "puhui")
lvgl.set_style_text_color(big, lvgl.color_hex(0xFFD166))

-- 成绩点评（按反应毫秒数给不同文案）
local rank = lvgl.label(root)
lvgl.obj_set_pos(rank, 12, 162)
lvgl.obj_set_size(rank, W - 24, 44)
lvgl.set_style_text_font(rank, "puhui")
lvgl.set_style_text_color(rank, lvgl.color_hex(0xFFD166))

local tip = lvgl.label(root)
lvgl.obj_set_pos(tip, 8, H - 20)
lvgl.label_set_text(tip, "短按BOOT返回")
lvgl.set_style_text_font(tip, "puhui")
lvgl.set_style_text_color(tip, lvgl.color_hex(0x8899A6))

-- 玩法说明
local intro = lvgl.obj(lvgl.scr_act())
lvgl.obj_set_pos(intro, 8, 40)
lvgl.obj_set_size(intro, W - 16, 140)
lvgl.set_style_bg_color(intro, lvgl.color_hex(0x1B2A36))
lvgl.set_style_bg_opa(intro, 255)
lvgl.set_style_radius(intro, 4)
local it = lvgl.label(intro)
lvgl.obj_set_pos(it, 10, 8)
lvgl.obj_set_size(it, W - 40, 96)
lvgl.label_set_text(it, "反应速度\n屏幕变绿后尽快按 A\n按早了算抢跑\n短按 BOOT 返回菜单")
lvgl.set_style_text_font(it, "puhui")
lvgl.set_style_text_color(it, lvgl.color_hex(0xFFFFFF))
local ib = lvgl.label(intro)
lvgl.obj_set_pos(ib, 10, 110)
lvgl.label_set_text(ib, "按 A 开始")
lvgl.set_style_text_font(ib, "puhui")
lvgl.set_style_text_color(ib, lvgl.color_hex(0xFFD166))

while keys.game() do
    local k = keys.poll()
    if k == "L" then lvgl.obj_del(intro) lvgl.obj_del(root) return end
    if k == "a" then break end
    delay.delay_ms(40)
end
lvgl.obj_del(intro)

local best = nil
local round = 0
local back = false

-- 按反应时间给点评
local function rank_of(ms)
    if ms <= 250 then
        return "反应这么快？电竞天才！", 0xFFD166
    elseif ms <= 330 then
        return "还算正常，平庸的碳基生物", 0xFFFFFF
    elseif ms <= 400 then
        return "慢半拍，中年老登", 0xFFA94D
    end
    return "我奶奶都比你反应快", 0x8899A6
end

while keys.game() and not back do
    round = round + 1
    lvgl.set_style_bg_color(root, lvgl.color_hex(0x101820))
    lvgl.label_set_text(msg, "第 " .. round .. " 局")
    lvgl.label_set_text(big, "等到屏幕变绿，再按 A")
    lvgl.label_set_text(rank, "")
    lvgl.set_style_text_color(big, lvgl.color_hex(0x8899A6))

    -- 随机等待 1.2 ~ 3.5 秒（按下算抢跑）
    local wait_ms = 1200 + math.random(0, 2300)
    local start = system.millis()
    local jumped = false
    while keys.game() and system.millis() - start < wait_ms do
        local k = keys.poll()
        if k == "L" then
            back = true
            break
        elseif k == "a" then
            jumped = true
            sound.play("miss")
            break
        end
        delay.delay_ms(20)
    end

    if back then break end

    if jumped then
        lvgl.set_style_bg_color(root, lvgl.color_hex(0x3A1E1E))
        lvgl.label_set_text(msg, "抢跑了！")
        lvgl.label_set_text(big, "按 A 重来")
        lvgl.set_style_text_color(big, lvgl.color_hex(0xFF8080))
    else
        lvgl.set_style_bg_color(root, lvgl.color_hex(0x0E3A2A))
        lvgl.label_set_text(msg, "按 A ！")
        lvgl.label_set_text(big, "快按")
        lvgl.set_style_text_color(big, lvgl.color_hex(0x00E5A0))
        local t0 = system.millis()
        local ms = nil
        while keys.game() do
            local k = keys.poll()
            if k == "L" then
                back = true
                break
            elseif k == "a" then
                ms = system.millis() - t0
                sound.play("score")
                break
            end
            delay.delay_ms(5)
        end
        if back then break end
        if ms then
            if best == nil or ms < best then best = ms end
            lvgl.set_style_bg_color(root, lvgl.color_hex(0x101820))
            lvgl.label_set_text(msg, "用时")
            lvgl.label_set_text(big, ms .. " ms")
            lvgl.set_style_text_color(big, lvgl.color_hex(0x00E5A0))
            local txt, col = rank_of(ms)
            lvgl.label_set_text(rank, txt)
            lvgl.set_style_text_color(rank, lvgl.color_hex(col))
            lvgl.label_set_text(tip, "最佳 " .. best .. " ms   A下一局  短按BOOT返回")
        end
    end

    -- 等待 A 开始下一局
    while keys.game() do
        local k = keys.poll()
        if k == "L" then
            back = true
            break
        elseif k == "a" then
            break
        end
        delay.delay_ms(40)
    end
end

lvgl.obj_del(root)
