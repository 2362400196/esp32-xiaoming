-- 记忆闪烁：看灯闪几下，再按 A 按出同样的次数
local lvgl = require("lvgl")
local keys = require("keys")
local sound = require("sound")
local delay = require("delay")

local W = lvgl.disp_hor_res()
local H = lvgl.disp_ver_res()

local root = lvgl.obj(lvgl.scr_act())
lvgl.obj_set_pos(root, 0, 0)
lvgl.obj_set_size(root, W, H)
lvgl.set_style_bg_color(root, lvgl.color_hex(0x1A1F2E))
lvgl.set_style_bg_opa(root, 255)
lvgl.set_style_radius(root, 0)

local function rect(p, x, y, w, h, color)
    local o = lvgl.obj(p)
    lvgl.obj_set_pos(o, x, y)
    lvgl.obj_set_size(o, w, h)
    lvgl.set_style_bg_color(o, lvgl.color_hex(color))
    lvgl.set_style_bg_opa(o, 255)
    lvgl.set_style_radius(o, 0)
    return o
end

local function text(p, x, y, s, color)
    local l = lvgl.label(p)
    lvgl.obj_set_pos(l, x, y)
    lvgl.label_set_text(l, s)
    lvgl.set_style_text_font(l, "puhui")
    lvgl.set_style_text_color(l, lvgl.color_hex(color))
    return l
end

-- 灯泡：灯罩 / 灯芯 / 底座
local glow = rect(root, W / 2 - 34, 52, 68, 68, 0xFFF59D)
lvgl.set_style_bg_opa(glow, 0)
local bulb = rect(root, W / 2 - 18, 68, 36, 36, 0xFFD54F)
local base = rect(root, W / 2 - 10, 104, 20, 12, 0x90A4AE)

local hud = text(root, 8, 8, "得分 0  剩余 3", 0xECEFF1)
local tip = text(root, 8, H - 30, "按 A 输入次数", 0xB0BEC5)
local seq = text(root, W / 2 - 30, 150, "", 0xFFF59D)

-- 玩法说明
local intro = rect(root, 6, 40, W - 12, 130, 0xFFFFFF)
local it = text(intro, 10, 10, "记忆闪烁\n看灯闪几下（1~6）\n灯灭后按 A 按出同样的次数\nB 可提前提交", 0x1B3A4B)
lvgl.obj_set_size(it, W - 40, 80)
text(intro, 10, 100, "按 A 开始 / 短按 BOOT 返回", 0x1565C0)

while keys.game() do
    local k = keys.poll()
    if k == "L" then lvgl.obj_del(root) return end
    if k == "a" then break end
    delay.delay_ms(40)
end
lvgl.obj_del(intro)

-- 可中断的等待，返回 false 表示玩家退出
local function wait(ms)
    local left = ms
    while left > 0 do
        local k = keys.poll()
        if k == "L" then return false end
        delay.delay_ms(30)
        left = left - 30
    end
    return true
end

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
    local score, lives = 0, 3
    local n = 2

    while keys.game() do
        -- 闪灯阶段
        local target = n
        lvgl.label_set_text(tip, "看清楚…")
        lvgl.label_set_text(seq, "")
        for i = 1, target do
            lvgl.set_style_bg_opa(glow, 160)
            lvgl.set_style_bg_color(bulb, lvgl.color_hex(0xFFFFFF))
            if not wait(320) then return false end
            lvgl.set_style_bg_opa(glow, 0)
            lvgl.set_style_bg_color(bulb, lvgl.color_hex(0xFFD54F))
            if not wait(200) then return false end
        end

        -- 输入阶段
        lvgl.label_set_text(tip, "按 A 输入次数（按够自动判定）")
        local presses = 0
        local idle = 0
        local done = false
        while not done do
            local k = keys.poll()
            if k == "L" then return false end
            if k == "a" then
                presses = presses + 1
                idle = 0
                lvgl.label_set_text(seq, "已按 " .. presses .. " 次")
                if presses >= target then done = true end
            elseif k == "b" then
                -- B 提前提交
                done = true
            else
                idle = idle + 1
            end
            if not done and idle > 60 then done = true end
            delay.delay_ms(30)
        end

        if presses == target then
            score = score + 1
            sound.play("score")
            n = math.min(6, target + 1)
            lvgl.label_set_text(seq, "正确！")
        else
            lives = lives - 1
            sound.play("hit")
            n = math.max(1, target - 1)
            lvgl.label_set_text(seq, "错了，是 " .. target .. " 次")
            if lives <= 0 then
                return game_over("得分 " .. score)
            end
        end
        lvgl.label_set_text(hud, "得分 " .. score .. "  剩余 " .. lives)
        if not wait(600) then return false end
    end
    return false
end

while keys.game() do
    if not run() then break end
end

lvgl.obj_del(root)
