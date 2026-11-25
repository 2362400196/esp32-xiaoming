-- 像素钓鱼：按住 A 放线，钩子沉到鱼的位置时松开
local lvgl = require("lvgl")
local keys = require("keys")
local sound = require("sound")
local delay = require("delay")

local W = lvgl.disp_hor_res()
local H = lvgl.disp_ver_res()
local WATER = 72
local BOTTOM = H - 24

local root = lvgl.obj(lvgl.scr_act())
lvgl.obj_set_pos(root, 0, 0)
lvgl.obj_set_size(root, W, H)
lvgl.set_style_bg_color(root, lvgl.color_hex(0xBFE9F5))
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

-- 天空 / 水面 / 河岸
rect(root, 0, 0, W, WATER, 0xBFE9F5)
rect(root, 0, WATER, W, BOTTOM - WATER, 0x2E86C1)
rect(root, 0, BOTTOM, W, H - BOTTOM, 0xC2A46B)
-- 太阳 / 云
rect(root, W - 48, 10, 22, 22, 0xFFD54F)
rect(root, 20, 16, 28, 6, 0xFFFFFF)
rect(root, 30, 10, 16, 6, 0xFFFFFF)
-- 小船 / 渔夫
rect(root, 14, WATER - 14, 50, 8, 0x8D5524)
rect(root, 26, WATER - 26, 12, 12, 0x6EC6FF)
rect(root, 27, WATER - 34, 10, 8, 0xFFD3A5)
rect(root, 25, WATER - 36, 14, 4, 0x37474F)
-- 钓竿 / 鱼线 / 钩
rect(root, 64, WATER - 34, 3, 30, 0x5D4037)
local line = rect(root, 65, WATER - 4, 1, 4, 0xECEFF1)
local hook = rect(root, 62, WATER - 2, 6, 6, 0xFF7043)
-- 鱼
local fish_body = rect(root, 0, 0, 16, 8, 0xF06292)
local fish_tail = rect(root, 0, 0, 6, 8, 0xEC407A)
local fish_eye = rect(root, 0, 0, 3, 3, 0x212121)

local hud = text(root, 8, 6, "得分 0  剩余 3", 0x0D3B4F)
local msg = text(root, 8, 26, "", 0xD32F2F)

-- 玩法说明
local intro = rect(root, 6, 44, W - 12, 122, 0xF4FBFF)
local it = text(intro, 10, 10, "像素钓鱼\n按住 A 放线，到鱼的位置松手\nB 快速收线\n钓到 +1，跑鱼 -1 命", 0x1B3A4B)
lvgl.obj_set_size(it, W - 40, 76)
text(intro, 10, 94, "按 A 开始 / 短按 BOOT 返回", 0x1565C0)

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

local max_depth = BOTTOM - WATER - 14

local function run()
    local score, lives = 0, 3
    local depth = 0
    local holding_prev = false
    local fish_y = math.random(90, BOTTOM - 12)
    local fish_x = W + 20
    local fish_speed = 1.0
    local flash = 0

    local function place_fish()
        fish_y = math.random(90, BOTTOM - 12)
        fish_x = W + 20
    end
    place_fish()

    while keys.game() do
        local k = keys.poll()
        if k == "L" then return false end

        local holding = keys.down()
        if holding_prev and not holding then
            -- 松手：判定
            local hook_y = WATER + depth
            if math.abs(hook_y - (fish_y + 4)) <= 12 then
                score = score + 1
                sound.play("score")
                fish_speed = fish_speed + 0.15
                lvgl.label_set_text(msg, "钓到了！")
                place_fish()
            else
                lives = lives - 1
                sound.play("hit")
                lvgl.label_set_text(msg, "跑了…")
            end
            depth = 0
            flash = 20
            if lives <= 0 then
                return game_over("钓到 " .. score .. " 条")
            end
        elseif holding then
            depth = depth + 4
            if depth > max_depth then depth = max_depth end
        elseif keys.down_b() then
            -- 按住 B 快速收线
            depth = depth - 12
            if depth < 0 then depth = 0 end
        else
            depth = depth - 6
            if depth < 0 then depth = 0 end
        end
        holding_prev = holding

        if flash > 0 then
            flash = flash - 1
            if flash == 0 then lvgl.label_set_text(msg, "") end
        end

        -- 鱼游动
        fish_x = fish_x - fish_speed
        if fish_x < -24 then fish_x = W + 20 end
        local fx = math.floor(fish_x)
        lvgl.obj_set_pos(fish_body, fx, fish_y)
        lvgl.obj_set_pos(fish_tail, fx + 14, fish_y)
        lvgl.obj_set_pos(fish_eye, fx + 10, fish_y + 2)

        -- 钩子
        lvgl.obj_set_size(line, 1, depth + 4)
        lvgl.obj_set_pos(line, 65, WATER - 4)
        lvgl.obj_set_pos(hook, 62, WATER + depth)

        lvgl.label_set_text(hud, "得分 " .. score .. "  剩余 " .. lives)
        delay.delay_ms(30)
    end
    return false
end

while keys.game() do
    if not run() then break end
end

lvgl.obj_del(root)
