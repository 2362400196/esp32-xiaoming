-- 单键投篮：按住 A 蓄力，松开投篮，篮筐会上下移动
-- 画面：体育馆渐变墙 + 木地板；球员是点阵小人，球是带高光和纹路的圆，
--       篮板有边框、篮圈有厚度、网是五根收窄的线
local lvgl = require("lvgl")
local keys = require("keys")
local sound = require("sound")
local delay = require("delay")
local kit = require("gamekit")

local W = lvgl.disp_hor_res()
local H = lvgl.disp_ver_res()
local FLOOR = H - 24
local BALL_X = 34
local BALL_D = 13

-- 投篮小人（8x13）：头 + 身体 + 一只手举球
local PLAYER = {
    "..XXXX..",
    "..XXXX..",
    "...XX...",
    ".XXXXXX.",
    "XXXXXXX.",
    "XXXXXXX.",
    ".XXXXX..",
    ".XX.XX..",
    ".XX.XX..",
    "..X.X...",
    ".XX.XX..",
    "XX...XX.",
    "XX...XX.",
}

local root = lvgl.obj(lvgl.scr_act())
lvgl.obj_set_pos(root, 0, 0)
lvgl.obj_set_size(root, W, H)
lvgl.set_style_bg_color(root, lvgl.color_hex(0xEAF4FB))
lvgl.set_style_bg_opa(root, 255)
lvgl.set_style_radius(root, 0)
lvgl.set_style_pad_all(root, 0)

local function rect(p, x, y, w, h, color, radius)
    return kit.box(p, x, y, w, h, color, radius or 0)
end
local function text(p, x, y, s, color)
    return kit.text(p, x, y, s, color, "puhui")
end

-- ── 体育馆背景 ───────────────────────────────────────
kit.grad(root, 0, 0, W, FLOOR, 0xD8E9F6, 0xF4FAFE, 12)
-- 观众席：两层色带（很淡，只是让墙面不空）
rect(root, 0, 40, W, 26, 0xC7DCEA, 0)
rect(root, 0, 40, W, 2, 0xB4CCDD, 0)
for i = 0, 11 do
    rect(root, 6 + i * 20, 46, 8, 6, 0xB9D0E0, 2)
    rect(root, 10 + i * 20, 56, 8, 6, 0xB9D0E0, 2)
end

-- 地板：木色 + 分块拼缝 + 踢脚线
rect(root, 0, FLOOR, W, H - FLOOR, 0xC8A165, 0)
rect(root, 0, FLOOR, W, 3, 0x8D6E63, 0)
for i = 1, 7 do
    rect(root, i * 34, FLOOR + 4, 1, H - FLOOR - 4, 0xB89051, 0)
end
-- 罚球线
rect(root, 20, FLOOR + 9, W - 40, 2, 0xE8D3B0, 1, 160)

-- ── 球员 ─────────────────────────────────────────────
local player, PW, PH = kit.sprite(root, PLAYER, 0x1E88E5, 2)
lvgl.obj_set_pos(player, 8, FLOOR - PH)
local player_sh = kit.shadow(root, 8 + PW / 2, FLOOR - 3, PW + 8, 70)

-- ── 篮球：圆 + 高光 + 十字纹路 ───────────────────────
local ball = kit.box(root, BALL_X, FLOOR - BALL_D, BALL_D, BALL_D, 0xF57C00, BALL_D / 2 + 1)
local ball_shine = kit.box(root, BALL_X + 3, FLOOR - BALL_D + 2, 4, 3, 0xFFCC80, 2, 200)
local ball_line1 = kit.box(root, BALL_X, FLOOR - BALL_D + 6, BALL_D, 1, 0xC25E00, 0, 150)
local ball_line2 = kit.box(root, BALL_X + 6, FLOOR - BALL_D, 1, BALL_D, 0xC25E00, 0, 150)

-- ── 篮架：篮板 + 方框 + 篮圈 + 网 ────────────────────
local board = kit.box(root, W - 20, 70, 7, 54, 0xF2F6F8, 2)
local board_edge = kit.box(root, W - 20, 70, 2, 54, 0xC3D2DB, 1)
local board_box = kit.box(root, W - 17, 96, 4, 20, 0xE53935, 1, 150)
local rim = kit.box(root, W - 54, 110, 36, 5, 0xE5302A, 2)
local rim_hi = kit.box(root, W - 54, 110, 36, 2, 0xFF6B5E, 1, 190)
-- 网：五根竖线，越往下越靠中间（收口）
local nets = {}
for i = 0, 4 do
    nets[i + 1] = kit.box(root, W - 50 + i * 8, 115, 2, 11, 0xB6C4CC, 1, 200)
end

-- 力度条：底槽 + 一根填充条（按力度换色：绿→黄→红）
rect(root, 8, H - 100, 9, 76, 0xCBD5DB, 4)
local bar_fill = kit.box(root, 9, H - 100, 7, 0, 0x43A047, 3)

local hud = text(root, 62, 6, "得分 0  剩余 3", 0x1B3A4B)
local msg = text(root, 62, 26, "", 0xD32F2F)

-- ── 说明页 ───────────────────────────────────────────
local intro = kit.modal(root, W, H, W - 20, 132, 0xFFFFFF, 12)
kit.text(intro.panel, 12, 10, "单键投篮", 0x1B3A4B, "puhui22")
kit.text(intro.panel, 12, 40, "按住 A 蓄力，松开投篮\n按住 B 冻结篮筐\n投丢 3 次结束", 0x44525E, "puhui")
kit.text(intro.panel, 12, 100, "松开 A 开始", 0x1565C0, "puhui")

while keys.game() do
    local k = kit.poll()
    if k == "L" then lvgl.obj_del(root) return end
    if k == "a" then break end
    delay.delay_ms(40)
end
lvgl.obj_del(intro.root)

-- 等开始那一按松开：hoop 靠"按住蓄力 + 松手投"，开始那一按没松开的话，
-- 进入游戏立刻就算蓄力，玩家一松手就是一个软绵绵的投篮，必投丢一条命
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

local function draw_power(power)
    local h = math.floor(power * 0.72)
    local col = 0x43A047
    if power > 82 then
        col = 0xE53935
    elseif power > 52 then
        col = 0xFDD835
    end
    lvgl.set_style_bg_color(bar_fill, lvgl.color_hex(col))
    lvgl.obj_set_pos(bar_fill, 9, H - 100 + (76 - h))
    lvgl.obj_set_size(bar_fill, 7, h)
end

local function run()
    local score, lives = 0, 3
    local bx, by = BALL_X, FLOOR - BALL_D
    local vx, vy = 0, 0
    local flying = false
    local power = 0
    local hold_prev = false
    local rim_y = 110
    local phase = 0
    local cool = 0

    kit.text_set(hud, "得分 0  剩余 3")
    kit.text_set(msg, "")
    draw_power(0)
    lvgl.obj_set_pos(ball, BALL_X, FLOOR - BALL_D)

    local function reset_ball()
        bx, by = BALL_X, FLOOR - BALL_D
        vx, vy = 0, 0
        power = 0
        flying = false
        phase = 0
        hold_prev = false
        kit.text_set(msg, "")
        draw_power(0)
    end

    while keys.game() do
        local k = kit.poll(0)     -- 蓄力靠 down() 读电平，不能加冷却
        if k == "L" then return false end

        -- 篮筐上下移动（按住 B 可冻结；得分越高移动越快）
        if not kit.down_b() then
            phase = phase + 0.02 + math.min(0.03, score * 0.004)
        end
        rim_y = 108 + math.floor(24 * math.sin(phase))
        lvgl.obj_set_pos(rim, W - 54, rim_y)
        lvgl.obj_set_pos(rim_hi, W - 54, rim_y)
        for i = 1, 5 do
            lvgl.obj_set_pos(nets[i], W - 50 + (i - 1) * 8, rim_y + 5)
        end
        lvgl.obj_set_pos(board, W - 20, rim_y - 40)
        lvgl.obj_set_pos(board_edge, W - 20, rim_y - 40)
        lvgl.obj_set_pos(board_box, W - 17, rim_y - 14)

        if cool > 0 then
            cool = cool - 1
            if cool == 0 then reset_ball() end
        elseif not flying then
            local holding = kit.down()
            if holding then
                power = power + 4
                if power > 100 then power = 100 end
                draw_power(power)
            end
            if hold_prev and not holding then
                local p = power / 100
                vx = 3.2 + p * 5.0
                vy = -6.0 - p * 6.0
                flying = true
                power = 0
                draw_power(0)
            end
            hold_prev = holding
        else
            bx = bx + vx
            by = by + vy
            vy = vy + 0.45

            -- 进筐判定：从上往下穿过篮圈
            local cx = bx + BALL_D / 2
            if vy > 0 and by + BALL_D >= rim_y and by + BALL_D - vy < rim_y
                and cx > W - 54 and cx < W - 18 then
                score = score + 1
                sound.play("score")
                kit.text_set(msg, "漂亮！")
                flying = false
                cool = 16
            elseif by > H + 20 or bx > W + 20 then
                lives = lives - 1
                sound.play("hit")
                kit.text_set(msg, "没进…")
                flying = false
                cool = 16
            end
        end

        lvgl.obj_set_pos(ball, math.floor(bx), math.floor(by))
        lvgl.obj_set_pos(ball_shine, math.floor(bx) + 3, math.floor(by) + 2)
        lvgl.obj_set_pos(ball_line1, math.floor(bx), math.floor(by) + 6)
        lvgl.obj_set_pos(ball_line2, math.floor(bx) + 6, math.floor(by))
        kit.text_set(hud, "得分 " .. score .. "  剩余 " .. lives)

        if lives <= 0 then
            return game_over("投进 " .. score .. " 球")
        end

        delay.delay_ms(24)
    end
    return false
end

while keys.game() do
    if not run() then break end
    kit.ready(900)
end

lvgl.obj_del(root)
