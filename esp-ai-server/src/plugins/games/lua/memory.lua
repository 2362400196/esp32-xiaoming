-- 记忆闪烁：看灯闪几下，再按 A 按出同样的次数
-- 画面：深蓝渐变 + 灯泡（光晕/灯体/灯丝/底座）+ 次数进度点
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
lvgl.set_style_bg_color(root, lvgl.color_hex(0x171C2B))
lvgl.set_style_bg_opa(root, 255)
lvgl.set_style_radius(root, 0)
lvgl.set_style_pad_all(root, 0)

kit.grad(root, 0, 0, W, H, 0x141829, 0x2A3350, 14)

-- ── 灯泡 ─────────────────────────────────────────────
local CX = math.floor(W / 2)
local GLOW_D = 104
local BULB_D = 46

local glow = kit.box(root, CX - GLOW_D / 2, 40, GLOW_D, GLOW_D, 0xFFF59D, GLOW_D / 2, 0)
local glow2 = kit.box(root, CX - 34, 56, 68, 68, 0xFFEFA8, 34, 0)
local neck = kit.box(root, CX - 11, 96, 22, 12, 0xC7B27A, 4)     -- 灯颈
local bulb = kit.box(root, CX - BULB_D / 2, 58, BULB_D, BULB_D, 0xFFD54F, BULB_D / 2)
local bulb_hi = kit.box(root, CX - 14, 64, 20, 12, 0xFFFFFF, 8, 90)
-- 灯丝：两段短线，点亮时更明显
local filament1 = kit.box(root, CX - 8, 76, 16, 2, 0xFF9F43, 1, 0)
local filament2 = kit.box(root, CX - 5, 84, 10, 2, 0xFF9F43, 1, 0)
-- 底座：螺纹两圈
local base1 = kit.box(root, CX - 12, 108, 24, 9, 0x9AA7B2, 3)
local base2 = kit.box(root, CX - 10, 117, 20, 7, 0x7D8A95, 3)

local hud = kit.text(root, 8, 8, "得分 0   剩余 3", 0xE6ECF2, "puhui", nil, nil, 0x000000)
local tip = kit.text(root, 8, H - 26, "按 A 输入次数", 0x9FB2C4, "puhui")
local seq = kit.text(root, 0, 146, "", 0xFFF59D, "puhui22", lvgl.CENTER, W, 0x000000)

-- 输入进度点：最多 6 个，按一次亮一个
local pips = {}
for i = 1, 6 do
    pips[i] = kit.box(root, 0, 0, 6, 6, 0x3C4A63, 3)
end

local function pips_hide()
    for i = 1, 6 do
        lvgl.obj_set_pos(pips[i], -50, -50)
    end
end

-- 把 6 个点居中排在 y=178
local function pips_show(count)
    local step = 12
    local total = count * step
    local x0 = math.floor((W - total) / 2)
    for i = 1, 6 do
        if i <= count then
            lvgl.obj_set_pos(pips[i], x0 + (i - 1) * step, 178)
            lvgl.set_style_bg_color(pips[i], lvgl.color_hex(0x8B9AB8))
        else
            lvgl.obj_set_pos(pips[i], -50, -50)
        end
    end
end
pips_hide()

-- ── 说明页 ───────────────────────────────────────────
local intro = kit.modal(root, W, H, W - 20, 132, 0xFFFFFF, 12)
kit.text(intro.panel, 12, 10, "记忆闪烁", 0x1B3A4B, "puhui22")
kit.text(intro.panel, 12, 42, "看灯闪几下（1~6）\n灯灭后按 A 按出同样的次数\nB 可提前提交", 0x44525E, "puhui")
kit.text(intro.panel, 12, 100, "松开 A 开始", 0x1565C0, "puhui")

while keys.game() do
    local k = kit.poll()
    if k == "L" then lvgl.obj_del(root) return end
    if k == "a" then break end
    delay.delay_ms(40)
end
lvgl.obj_del(intro.root)

-- 等开始那一按松开：输入阶段第一帧要是读到残留的 'a'，次数就多算一次
kit.ready(900)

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

local function lamp_on()
    lvgl.set_style_bg_opa(glow, 60)
    lvgl.set_style_bg_opa(glow2, 100)
    lvgl.set_style_bg_color(bulb, lvgl.color_hex(0xFFF3C4))
    lvgl.set_style_bg_opa(filament1, 200)
    lvgl.set_style_bg_opa(filament2, 200)
end

local function lamp_off()
    lvgl.set_style_bg_opa(glow, 0)
    lvgl.set_style_bg_opa(glow2, 0)
    lvgl.set_style_bg_color(bulb, lvgl.color_hex(0xFFD54F))
    lvgl.set_style_bg_opa(filament1, 0)
    lvgl.set_style_bg_opa(filament2, 0)
end
lamp_off()

local function run()
    local score, lives = 0, 3
    local n = 2

    while keys.game() do
        -- 闪灯阶段
        local target = n
        kit.text_set(tip, "看清楚…")
        kit.text_set(seq, "")
        pips_hide()
        for i = 1, target do
            lamp_on()
            if not wait(320) then return false end
            lamp_off()
            if not wait(200) then return false end
        end

        -- 输入阶段：先把事件队列清干净，再开始计数
        kit.flush()
        kit.text_set(tip, "按 A 输入次数（按够自动判定）")
        pips_show(target)
        local presses = 0
        local idle = 0
        local done = false
        while not done do
            local k = kit.poll(90)
            if k == "L" then return false end
            if k == "a" then
                presses = presses + 1
                idle = 0
                pips_show(math.max(target, presses))
                for i = 1, math.min(presses, 6) do
                    lvgl.set_style_bg_color(pips[i], lvgl.color_hex(0xFFD54F))
                end
                kit.text_set(seq, "已按 " .. presses .. " 次")
                if presses >= target then done = true end
            elseif k == "b" then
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
            kit.text_set(seq, "正确！")
            pips_hide()
            lamp_on()
        else
            lives = lives - 1
            sound.play("hit")
            n = math.max(1, target - 1)
            kit.text_set(seq, "错了，是 " .. target .. " 次")
            lvgl.set_style_bg_color(bulb, lvgl.color_hex(0xEF7E6A))
        end
        kit.text_set(hud, "得分 " .. score .. "   剩余 " .. lives)
        if not wait(600) then return false end
        lamp_off()
        pips_hide()
        lvgl.set_style_bg_color(bulb, lvgl.color_hex(0xFFD54F))
    end
    return false
end

while keys.game() do
    if not run() then break end
    kit.ready(900)
end

lvgl.obj_del(root)
