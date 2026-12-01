-- 平衡球：小球在木板上滚动，按 A 向左推、B 向右推
-- 画面：晴天渐变 + 层叠山丘 + 有厚度的木板与托架；球是带高光和投影的圆
local lvgl = require("lvgl")
local keys = require("keys")
local sound = require("sound")
local delay = require("delay")
local kit = require("gamekit")

local W = lvgl.disp_hor_res()
local H = lvgl.disp_ver_res()
local BOARD_Y = H - 64
local LEFT = 20
local RIGHT = W - 34
local BALL_D = 14

local root = lvgl.obj(lvgl.scr_act())
lvgl.obj_set_pos(root, 0, 0)
lvgl.obj_set_size(root, W, H)
lvgl.set_style_bg_color(root, lvgl.color_hex(0xE8F5E9))
lvgl.set_style_bg_opa(root, 255)
lvgl.set_style_radius(root, 0)
lvgl.set_style_pad_all(root, 0)

local function rect(p, x, y, w, h, color, radius)
    return kit.box(p, x, y, w, h, color, radius or 0)
end
local function text(p, x, y, s, color)
    return kit.text(p, x, y, s, color, "puhui")
end

-- ── 天空与远山 ───────────────────────────────────────
kit.grad(root, 0, 0, W, BOARD_Y + 10, 0xBFE6F7, 0xEAF8F1, 12)
kit.box(root, -40, BOARD_Y - 46, W + 80, 62, 0xA9D7B0, 40)     -- 远山
kit.box(root, -70, BOARD_Y - 26, W + 140, 46, 0x8FC79A, 34)    -- 近山
rect(root, 0, H - 40, W, 40, 0x7BB98A)                          -- 草地

-- 云
kit.box(root, 34, 40, 42, 12, 0xFFFFFF, 6, 200)
kit.box(root, 44, 34, 24, 12, 0xFFFFFF, 6, 200)
kit.box(root, 150, 66, 48, 13, 0xFFFFFF, 6, 170)

-- ── 木板：主体 + 上表面亮边 + 两端警示 + 托架 ────────
local BOARD_W = RIGHT - LEFT
rect(root, LEFT, BOARD_Y, BOARD_W, 7, 0x8D6E63, 3)
rect(root, LEFT + 2, BOARD_Y + 1, BOARD_W - 4, 2, 0xB08A7C, 1)   -- 上表面受光
rect(root, LEFT, BOARD_Y, 7, 7, 0xE53935, 2)                     -- 左端警示
rect(root, RIGHT - 7, BOARD_Y, 7, 7, 0xE53935, 2)                -- 右端警示
-- 托架：立柱 + 斜撑
rect(root, W / 2 - 3, BOARD_Y + 7, 6, H - BOARD_Y - 14, 0x6D4C41, 1)
rect(root, W / 2 - 22, BOARD_Y + 14, 20, 4, 0x6D4C41, 2)
rect(root, W / 2 + 2, BOARD_Y + 14, 20, 4, 0x6D4C41, 2)

-- ── 球：本体 + 左上高光 + 一对眼睛 + 板面投影 ────────
local ball = kit.box(root, W / 2 - BALL_D / 2, BOARD_Y - BALL_D, BALL_D, BALL_D, 0x1E88E5, BALL_D / 2)
local ball_hi = kit.box(root, W / 2 - 4, BOARD_Y - BALL_D + 3, 5, 4, 0x9DD3FF, 2, 180)
local eye1 = kit.box(root, W / 2 - 4, BOARD_Y - 10, 3, 3, 0xFFFFFF, 2)
local eye2 = kit.box(root, W / 2 + 1, BOARD_Y - 10, 3, 3, 0xFFFFFF, 2)
local ball_sh = kit.shadow(root, W / 2, BOARD_Y - 2, BALL_D + 2, 70)

local hud = text(root, 8, 6, "坚持 0.0 秒", 0x1B5E20)
local msg = text(root, 8, 26, "", 0xC62828)

-- ── 说明页 ───────────────────────────────────────────
local intro = kit.modal(root, W, H, W - 20, 128, 0xFFFFFF, 12)
kit.text(intro.panel, 12, 10, "平衡球", 0x1B3A4B, "puhui22")
kit.text(intro.panel, 12, 40, "小球会越滚越快\nA 向左推，B 向右推\n掉下木板就结束", 0x44525E, "puhui")
kit.text(intro.panel, 12, 96, "松开 A 开始", 0x2E7D32, "puhui")

while keys.game() do
    local k = kit.poll()
    if k == "L" then lvgl.obj_del(root) return end
    if k == "a" then break end
    delay.delay_ms(40)
end
lvgl.obj_del(intro.root)

-- 等开始那一按松开：balance 里 A 就是"向左推"，按着不放球会一开局就往左偏
kit.ready(900)

local function game_over(info)
    sound.play("over")
    local m = kit.modal(root, W, H, W - 36, 126, 0x101A22, 10)
    kit.text(m.panel, 12, 12, "掉下去了", 0xFF8A8A, "puhui22", nil, nil, 0x000000)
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
    local x = (LEFT + RIGHT) / 2
    local v = 0
    local drift = 0.06
    local dir = 1
    local flip = 90
    local ticks = 0

    kit.text_set(hud, "坚持 0.0 秒")
    kit.text_set(msg, "")

    while keys.game() do
        local k = kit.poll(0)     -- 这里是持续按住的玩法，靠 down() 读电平，不要冷却
        if k == "L" then return false end

        flip = flip - 1
        if flip <= 0 then
            dir = -dir
            flip = math.random(60, 130)
            drift = drift + 0.008
            if drift > 0.26 then drift = 0.26 end
        end

        v = v + dir * drift
        if v > 4.2 then v = 4.2 end
        if v < -4.2 then v = -4.2 end
        if kit.down() then
            v = v - 0.5
        end
        if kit.down_b() then
            v = v + 0.5
        end

        x = x + v
        ticks = ticks + 1

        if x <= LEFT + 2 or x >= RIGHT - BALL_D then
            return game_over("坚持 " .. string.format("%.1f", ticks / 30) .. " 秒")
        end

        local bx = math.floor(x)
        lvgl.obj_set_pos(ball, bx, BOARD_Y - BALL_D)
        lvgl.obj_set_pos(ball_hi, bx + 3, BOARD_Y - BALL_D + 3)
        lvgl.obj_set_pos(eye1, bx + 3, BOARD_Y - 10)
        lvgl.obj_set_pos(eye2, bx + 8, BOARD_Y - 10)
        lvgl.obj_set_pos(ball_sh, bx - 1, BOARD_Y - 3)

        if ticks % 6 == 0 then
            kit.text_set(hud, "坚持 " .. string.format("%.1f", ticks / 30) .. " 秒")
        end
        delay.delay_ms(30)
    end
    return false
end

while keys.game() do
    if not run() then break end
    kit.ready(900)
end

lvgl.obj_del(root)
