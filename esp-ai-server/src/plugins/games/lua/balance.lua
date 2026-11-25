-- 平衡球：小球在木板上滚动，按 A 反向发力把它拉回来
local lvgl = require("lvgl")
local keys = require("keys")
local sound = require("sound")
local delay = require("delay")

local W = lvgl.disp_hor_res()
local H = lvgl.disp_ver_res()
local BOARD_Y = H - 64
local LEFT = 20
local RIGHT = W - 34

local root = lvgl.obj(lvgl.scr_act())
lvgl.obj_set_pos(root, 0, 0)
lvgl.obj_set_size(root, W, H)
lvgl.set_style_bg_color(root, lvgl.color_hex(0xE8F5E9))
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

-- 远处山丘背景
rect(root, 0, H - 40, W, 40, 0xA5D6A7)
-- 木板 + 两端警示
rect(root, LEFT, BOARD_Y, RIGHT - LEFT, 6, 0x8D6E63)
rect(root, LEFT, BOARD_Y, 6, 6, 0xE53935)
rect(root, RIGHT - 6, BOARD_Y, 6, 6, 0xE53935)
-- 支柱
rect(root, W / 2 - 3, BOARD_Y + 6, 6, H - BOARD_Y - 10, 0x6D4C41)

-- 球（本体 + 眼睛）
local ball = rect(root, W / 2 - 6, BOARD_Y - 14, 12, 12, 0x1E88E5)
local eye1 = rect(root, W / 2 - 4, BOARD_Y - 11, 3, 3, 0xFFFFFF)
local eye2 = rect(root, W / 2 + 1, BOARD_Y - 11, 3, 3, 0xFFFFFF)
-- 风向指示（表示当前球的趋势）
local trend = rect(root, W / 2 - 2, BOARD_Y - 30, 4, 8, 0xEF6C00)

local hud = text(root, 8, 6, "坚持 0.0 秒", 0x1B5E20)
local msg = text(root, 8, 28, "", 0xC62828)

-- 玩法说明
local intro = rect(root, 6, 46, W - 12, 116, 0xFFFFFF)
local it = text(intro, 10, 10, "平衡球\n小球会越滚越快\nA 向左推，B 向右推\n掉下木板就结束", 0x1B3A4B)
lvgl.obj_set_size(it, W - 40, 72)
text(intro, 10, 88, "按 A 开始 / 短按 BOOT 返回", 0x2E7D32)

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
    local x = (LEFT + RIGHT) / 2
    local v = 0
    local drift = 0.06
    local dir = 1
    local flip = 90
    local ticks = 0

    while keys.game() do
        local k = keys.poll()
        if k == "L" then return false end

        -- 随机换向，越玩越大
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
        if keys.down() then
            v = v - 0.5
        end
        if keys.down_b() then
            v = v + 0.5
        end

        x = x + v
        ticks = ticks + 1

        if x <= LEFT + 2 or x >= RIGHT - 14 then
            return game_over("坚持 " .. string.format("%.1f", ticks / 30) .. " 秒")
        end

        local bx = math.floor(x)
        lvgl.obj_set_pos(ball, bx, BOARD_Y - 14)
        lvgl.obj_set_pos(eye1, bx + 2, BOARD_Y - 11)
        lvgl.obj_set_pos(eye2, bx + 7, BOARD_Y - 11)
        lvgl.obj_set_pos(trend, bx + 4, BOARD_Y - 30)

        if ticks % 6 == 0 then
            lvgl.label_set_text(hud, "坚持 " .. string.format("%.1f", ticks / 30) .. " 秒")
        end
        delay.delay_ms(30)
    end
    return false
end

while keys.game() do
    if not run() then break end
end

lvgl.obj_del(root)
