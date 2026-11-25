-- 单键投篮：按住 A 蓄力，松开投篮，篮筐会上下移动
local lvgl = require("lvgl")
local keys = require("keys")
local sound = require("sound")
local delay = require("delay")

local W = lvgl.disp_hor_res()
local H = lvgl.disp_ver_res()
local FLOOR = H - 24
local BALL_X = 34

local root = lvgl.obj(lvgl.scr_act())
lvgl.obj_set_pos(root, 0, 0)
lvgl.obj_set_size(root, W, H)
lvgl.set_style_bg_color(root, lvgl.color_hex(0xEAF4FB))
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

-- 地板 / 中线
rect(root, 0, FLOOR, W, H - FLOOR, 0xC8A165)
rect(root, 0, FLOOR, W, 3, 0x8D6E63)

-- 投篮的人
rect(root, 10, FLOOR - 22, 8, 20, 0x1E88E5)
rect(root, 11, FLOOR - 32, 6, 8, 0xFFD3A5)
rect(root, 9, FLOOR - 34, 10, 4, 0x37474F)
rect(root, 18, FLOOR - 26, 8, 4, 0x1E88E5)

-- 篮球
local ball = rect(root, BALL_X, FLOOR - 16, 12, 12, 0xF57C00)
local ball_shine = rect(root, BALL_X + 2, FLOOR - 14, 3, 3, 0xFFCC80)

-- 篮架（篮板 / 篮圈 / 网）
local board = rect(root, W - 22, 70, 6, 58, 0xECEFF1)
local rim = rect(root, W - 52, 110, 32, 4, 0xE53935)
local net1 = rect(root, W - 48, 114, 2, 10, 0xB0BEC5)
local net2 = rect(root, W - 36, 114, 2, 10, 0xB0BEC5)

-- 力度条
rect(root, 8, H - 96, 8, 72, 0xCFD8DC)
local power_bar = rect(root, 8, H - 96, 8, 0, 0x43A047)

local hud = text(root, 62, 6, "得分 0  剩余 3", 0x1B3A4B)
local msg = text(root, 62, 28, "", 0xD32F2F)

-- 玩法说明
local intro = rect(root, 6, 44, W - 12, 126, 0xFFFFFF)
local it = text(intro, 10, 10, "单键投篮\n按住 A 蓄力，松开投篮\n按住 B 冻结篮筐\n投丢 3 次结束", 0x1B3A4B)
lvgl.obj_set_size(it, W - 40, 78)
text(intro, 10, 98, "按 A 开始 / 短按 BOOT 返回", 0x1565C0)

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

local function run()
    local score, lives = 0, 3
    local bx, by = BALL_X, FLOOR - 16
    local vx, vy = 0, 0
    local flying = false
    local power = 0
    local hold_prev = false
    local rim_y = 110
    local phase = 0
    local cool = 0

    local function reset_ball()
        bx, by = BALL_X, FLOOR - 16
        vx, vy = 0, 0
        power = 0
        flying = false
        phase = 0
        lvgl.label_set_text(msg, "")
        lvgl.obj_set_size(power_bar, 8, 0)
    end

    while keys.game() do
        local k = keys.poll()
        if k == "L" then return false end

        -- 篮筐上下移动（按住 B 可冻结；得分越高移动越快）
        if not keys.down_b() then
            phase = phase + 0.02 + math.min(0.03, score * 0.004)
        end
        rim_y = 108 + math.floor(24 * math.sin(phase))
        lvgl.obj_set_pos(rim, W - 52, rim_y)
        lvgl.obj_set_pos(net1, W - 48, rim_y + 4)
        lvgl.obj_set_pos(net2, W - 36, rim_y + 4)
        lvgl.obj_set_pos(board, W - 22, rim_y - 40)

        if cool > 0 then
            cool = cool - 1
            if cool == 0 then reset_ball() end
        elseif not flying then
            local holding = keys.down()
            if holding then
                power = power + 4
                if power > 100 then power = 100 end
                lvgl.obj_set_size(power_bar, 8, math.floor(power * 0.72))
                lvgl.obj_set_pos(power_bar, 8, H - 96 + (72 - math.floor(power * 0.72)))
            end
            if hold_prev and not holding then
                -- 松手投篮
                local p = power / 100
                vx = 3.2 + p * 5.0
                vy = -6.0 - p * 6.0
                flying = true
                power = 0
                lvgl.obj_set_size(power_bar, 8, 0)
            end
            hold_prev = holding
        else
            bx = bx + vx
            by = by + vy
            vy = vy + 0.45

            -- 进筐判定：从上往下穿过篮圈
            local cx = bx + 6
            if vy > 0 and by + 12 >= rim_y and by + 12 - vy < rim_y
                and cx > W - 52 and cx < W - 18 then
                score = score + 1
                sound.play("score")
                lvgl.label_set_text(msg, "漂亮！")
                flying = false
                cool = 16
            elseif by > H + 20 or bx > W + 20 then
                lives = lives - 1
                sound.play("hit")
                lvgl.label_set_text(msg, "没进…")
                flying = false
                cool = 16
            end
        end

        lvgl.obj_set_pos(ball, math.floor(bx), math.floor(by))
        lvgl.obj_set_pos(ball_shine, math.floor(bx) + 2, math.floor(by) + 2)
        lvgl.label_set_text(hud, "得分 " .. score .. "  剩余 " .. lives)

        if lives <= 0 then
            return game_over("投进 " .. score .. " 球")
        end

        delay.delay_ms(24)
    end
    return false
end

while keys.game() do
    if not run() then break end
end

lvgl.obj_del(root)
