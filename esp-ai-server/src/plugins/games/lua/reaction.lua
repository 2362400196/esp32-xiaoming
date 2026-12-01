-- 反应速度：变绿后尽快按 A
-- 画面：深色渐变 + 中央圆形指示灯（外环/灯体/高光三层）
--       待机青灰、变绿高亮、抢跑转红，状态一眼可辨
local lvgl = require("lvgl")
local keys = require("keys")
local sound = require("sound")
local delay = require("delay")
local system = require("system")
local kit = require("gamekit")

local W = lvgl.disp_hor_res()
local H = lvgl.disp_ver_res()

local root = lvgl.obj(lvgl.scr_act())
lvgl.obj_set_pos(root, 0, 0)
lvgl.obj_set_size(root, W, H)
lvgl.set_style_bg_color(root, lvgl.color_hex(0x0C1420))
lvgl.set_style_bg_opa(root, 255)
lvgl.set_style_radius(root, 0)
lvgl.set_style_pad_all(root, 0)

kit.grad(root, 0, 0, W, H, 0x0A121C, 0x1C2B3A, 14)

-- ── 中央指示灯 ───────────────────────────────────────
local LAMP_D = 96
local LAMP_X = math.floor((W - LAMP_D) / 2)
local LAMP_Y = 62

local ring = kit.box(root, LAMP_X - 8, LAMP_Y - 8, LAMP_D + 16, LAMP_D + 16, 0x223444, 58, 200)
local lamp = kit.box(root, LAMP_X, LAMP_Y, LAMP_D, LAMP_D, 0x2A3A48, 48)
local lamp_hi = kit.box(root, LAMP_X + 12, LAMP_Y + 10, 46, 24, 0xFFFFFF, 12, 26)

local msg = kit.text(root, 0, 18, "准备", 0x9FB2C4, "puhui", lvgl.CENTER, W, 0x000000)
local call = kit.text(root, 0, LAMP_Y + LAMP_D - 4, "", 0xFFFFFF, "puhui22", lvgl.CENTER, W, 0x000000)
local detail = kit.text(root, 0, LAMP_Y + LAMP_D + 34, "", 0x9FB2C4, "puhui", lvgl.CENTER, W, 0x000000)
local tip = kit.text(root, 8, H - 20, "下键长按返回", 0x6B7C8C, "puhui")

-- ── 说明页 ───────────────────────────────────────────
local intro = kit.modal(root, W, H, W - 20, 140, 0x16232E, 14)
kit.text(intro.panel, 12, 12, "反应速度", 0xFFFFFF, "puhui22", nil, nil, 0x000000)
kit.text(intro.panel, 12, 44, "屏幕变绿后尽快按 A\n按早了算抢跑", 0xB8C9D8, "puhui")
kit.text(intro.panel, 12, 104, "松开 A 开始", 0xFFD166, "puhui")

while keys.game() do
    local k = kit.poll()
    if k == "L" then lvgl.obj_del(root) return end
    if k == "a" then break end
    delay.delay_ms(40)
end
lvgl.obj_del(intro.root)

-- 等开始那一按松开：reaction 里"提前按 A"就是抢跑，开始那一按没松开会被判犯规
kit.ready(900)

local best = nil
local round = 0
local back = false

local function rank_of(ms)
    if ms <= 250 then
        return "电竞天才", 0xFFD166
    elseif ms <= 330 then
        return "正常水平", 0xFFFFFF
    elseif ms <= 400 then
        return "慢半拍", 0xFFA94D
    end
    return "需要多练练", 0x8899A6
end

-- 灯的颜色状态
local function lamp_state(color, ring_color)
    lvgl.set_style_bg_color(lamp, lvgl.color_hex(color))
    lvgl.set_style_bg_color(ring, lvgl.color_hex(ring_color))
end

while keys.game() and not back do
    round = round + 1
    lamp_state(0x2A3A48, 0x223444)
    kit.text_set(msg, "第 " .. round .. " 局")
    lvgl.set_style_text_color(call.main, lvgl.color_hex(0x8899A6))
    if call.sh then lvgl.set_style_text_color(call.sh, lvgl.color_hex(0x000000)) end
    kit.text_set(call, "等到变绿")
    kit.text_set(detail, "")

    -- 随机等待 1.2 ~ 3.5 秒，期间按 A 算抢跑
    local wait_ms = 1200 + math.random(0, 2300)
    local start = system.millis()
    local jumped = false
    while keys.game() and system.millis() - start < wait_ms do
        local k = kit.poll(0)      -- 冷却交给"抑制窗口"，这里要最灵敏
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
        lamp_state(0xB4372F, 0x5C1E1A)
        kit.text_set(msg, "抢跑了")
        lvgl.set_style_text_color(call.main, lvgl.color_hex(0xFF8080))
        kit.text_set(call, "按 A 重来")
        kit.text_set(detail, "屏幕还没变绿就别按")
    else
        lamp_state(0x1FD98A, 0x145C42)
        kit.text_set(msg, "就是现在")
        lvgl.set_style_text_color(call.main, lvgl.color_hex(0x0B2A1E))
        kit.text_set(call, "快按 A")

        local t0 = system.millis()
        local ms = nil
        while keys.game() do
            local k = kit.poll(0)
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
            lamp_state(0x2A3A48, 0x223444)
            kit.text_set(msg, "用时")
            lvgl.set_style_text_color(call.main, lvgl.color_hex(0x1FD98A))
            kit.text_set(call, ms .. " ms")
            local txt, col = rank_of(ms)
            lvgl.set_style_text_color(detail.main, lvgl.color_hex(col))
            kit.text_set(detail, txt .. "   最佳 " .. best .. "ms")
        else
            lamp_state(0x2A3A48, 0x223444)
            kit.text_set(msg, "没按到")
            kit.text_set(call, "按 A 再来")
        end
    end

    -- 等 A 进入下一局
    while keys.game() do
        local k = kit.poll()
        if k == "L" then
            back = true
            break
        elseif k == "a" then
            break
        end
        delay.delay_ms(40)
    end
    -- 松手之后再进下一局：否则这一按还按着，
    -- 下一局的"等待变绿"会把它判成抢跑
    kit.wait_release(800)
    kit.flush()
end

lvgl.obj_del(root)
