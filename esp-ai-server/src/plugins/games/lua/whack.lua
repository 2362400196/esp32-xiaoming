-- 敲地鼠：地鼠探头时按 A 敲它，敲空扣一条命
local lvgl = require("lvgl")
local keys = require("keys")
local sound = require("sound")
local delay = require("delay")

local W = lvgl.disp_hor_res()
local H = lvgl.disp_ver_res()
local GROUND = H - 34
local GX = W / 2 - 11

local root = lvgl.obj(lvgl.scr_act())
lvgl.obj_set_pos(root, 0, 0)
lvgl.obj_set_size(root, W, H)
lvgl.set_style_bg_color(root, lvgl.color_hex(0xD7F0FE))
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

-- 草地
rect(root, 0, GROUND, W, H - GROUND, 0x9CCC65)
rect(root, 0, GROUND, W, 3, 0x7CB342)
-- 土堆
rect(root, W / 2 - 42, GROUND - 6, 84, 10, 0xA1887F)
-- 地鼠（先建，后面被土堆遮住下半部分）
local body = rect(root, 0, 0, 22, 20, 0x8D6E63)
local belly = rect(root, 0, 0, 14, 10, 0xD7CCC8)
local ear1 = rect(root, 0, 0, 6, 6, 0x6D4C41)
local ear2 = rect(root, 0, 0, 6, 6, 0x6D4C41)
local eye1 = rect(root, 0, 0, 3, 3, 0x212121)
local eye2 = rect(root, 0, 0, 3, 3, 0x212121)
local nose = rect(root, 0, 0, 4, 3, 0xEF9A9A)
-- 洞口前景（把地鼠下半身挡住）
rect(root, W / 2 - 20, GROUND - 4, 40, 8, 0x3E2723)

-- 锤子
local hammer = rect(root, 0, 0, 16, 10, 0xB0BEC5)

local hud = text(root, 8, 6, "得分 0  剩余 3", 0x0D47A1)
local msg = text(root, 8, 28, "", 0xC62828)

-- 玩法说明
local intro = rect(root, 6, 46, W - 12, 118, 0xFFFFFF)
local it = text(intro, 10, 10, "敲地鼠\n地鼠探头时按 A 敲它\n敲空扣一条命\n探头时间越来越短", 0x1B3A4B)
lvgl.obj_set_size(it, W - 40, 74)
text(intro, 10, 92, "按 A 开始 / 短按 BOOT 返回", 0x1565C0)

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

local function draw_gopher(y)
    lvgl.obj_set_pos(body, GX, y)
    lvgl.obj_set_pos(belly, GX + 4, y + 9)
    lvgl.obj_set_pos(ear1, GX - 2, y + 1)
    lvgl.obj_set_pos(ear2, GX + 18, y + 1)
    lvgl.obj_set_pos(eye1, GX + 5, y + 5)
    lvgl.obj_set_pos(eye2, GX + 14, y + 5)
    lvgl.obj_set_pos(nose, GX + 9, y + 11)
end

local function run()
    local score, lives = 0, 3
    local up = false
    local timer = 60
    local window = 26
    local frames = 0
    local hammer_t = 0
    local y = GROUND + 18
    draw_gopher(y)
    lvgl.obj_set_pos(hammer, 0, -30)

    while keys.game() do
        local k = keys.poll()
        if k == "L" then return false end

        if hammer_t > 0 then
            hammer_t = hammer_t - 1
            if hammer_t == 0 then lvgl.obj_set_pos(hammer, 0, -30) end
        end

        if k == "a" then
            if up then
                score = score + 1
                sound.play("score")
                up = false
                timer = 40
                window = math.max(12, window - 1)
                lvgl.label_set_text(msg, "打中了！")
                lvgl.obj_set_pos(hammer, GX + 2, GROUND - 42)
                hammer_t = 5
                y = GROUND + 18
                draw_gopher(y)
            else
                lives = lives - 1
                sound.play("hit")
                lvgl.label_set_text(msg, "敲空了")
                if lives <= 0 then
                    return game_over("得分 " .. score)
                end
            end
        end

        timer = timer - 1
        frames = frames + 1
        if timer <= 0 then
            if up then
                up = false
                timer = math.random(40, 90)
                y = GROUND + 18
            else
                up = true
                -- 玩得越久，探头时间越短
                timer = math.max(10, window - math.floor(frames / 300))
                y = GROUND - 16
            end
            draw_gopher(y)
        end

        lvgl.label_set_text(hud, "得分 " .. score .. "  剩余 " .. lives)
        delay.delay_ms(28)
    end
    return false
end

while keys.game() do
    if not run() then break end
end

lvgl.obj_del(root)
