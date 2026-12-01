-- 愤怒的小鸟（弹弓版）
-- A：调整发射角度  按住 B：蓄力，松开发射  短按 BOOT：返回菜单
-- 3 只小鸟，打掉全部绿猪即通关

local lvgl = require("lvgl")
local keys = require("keys")
local delay = require("delay")
local sound = require("sound")
local kit = require("gamekit")

local W = lvgl.disp_hor_res()
local H = lvgl.disp_ver_res()
local GROUND = 212
local SX, SY = 40, 184     -- 弹弓发射点
local G = 320              -- 重力加速度 px/s^2
local DT = 0.018

-- ---------- 基础绘制 ----------
local root = lvgl.obj(lvgl.scr_act())
lvgl.obj_set_pos(root, 0, 0)
lvgl.obj_set_size(root, W, H)
lvgl.set_style_bg_color(root, lvgl.color_hex(0x8FD3F4))
lvgl.set_style_bg_opa(root, 255)
lvgl.set_style_radius(root, 0)
lvgl.set_style_border_width(root, 0)

local function box(x, y, w, h, color, radius, bw, bc)
    local o = lvgl.obj(root)
    lvgl.obj_set_pos(o, x, y)
    lvgl.obj_set_size(o, w, h)
    lvgl.set_style_bg_color(o, lvgl.color_hex(color))
    lvgl.set_style_bg_opa(o, 255)
    lvgl.set_style_radius(o, radius or 0)
    lvgl.set_style_border_width(o, bw or 0)
    if bc then lvgl.set_style_border_color(o, lvgl.color_hex(bc)) end
    return o
end

-- 天空：上蓝下浅，近地平线带一点暖白
kit.grad(root, 0, 0, W, GROUND, 0x6FC3EC, 0xE8F6FD, 14)

-- 云 / 草地
box(20, 34, 34, 10, 0xFFFFFF, 5)
box(34, 26, 22, 10, 0xFFFFFF, 5)
box(150, 52, 30, 9, 0xFFFFFF, 4)
box(0, GROUND, W, H - GROUND, 0x6AB04C, 0)
box(0, GROUND, W, 4, 0x4E8A38, 0)
for i = 0, 11 do
    box(i * 21 + (i % 2) * 5, GROUND - 5, 2, 6, 0x58A03E, 1)
    box(i * 21 + 6, GROUND - 3, 2, 4, 0x76BC56, 1)
end

-- 弹弓
box(30, 170, 5, 34, 0x8B5A2B, 2)
box(41, 170, 5, 34, 0x8B5A2B, 2)
box(31, 178, 14, 4, 0x6E441C, 2)

local hud = lvgl.label(root)
lvgl.obj_set_pos(hud, 8, 4)
lvgl.set_style_text_font(hud, "puhui")
lvgl.set_style_text_color(hud, lvgl.color_hex(0x1B3A4B))

local anglbl = lvgl.label(root)
lvgl.obj_set_pos(anglbl, 150, 4)
lvgl.set_style_text_font(anglbl, "puhui")
lvgl.set_style_text_color(anglbl, lvgl.color_hex(0x1B3A4B))

-- 力度条
box(8, 224, 82, 8, 0xE8E8E8, 3, 1, 0x7C8A96)
local barfill = box(9, 225, 0, 6, 0xE74C3C, 2)
local hint = lvgl.label(root)
lvgl.obj_set_pos(hint, 96, 220)
lvgl.label_set_text(hint, "A角度 长按B发射")
lvgl.set_style_text_font(hint, "puhui")
lvgl.set_style_text_color(hint, lvgl.color_hex(0x2E5A6B))

-- 小鸟（红身 + 白眼球 + 黄嘴）
local bird = lvgl.obj(root)
lvgl.obj_set_size(bird, 14, 14)
lvgl.set_style_bg_color(bird, lvgl.color_hex(0xE74C3C))
lvgl.set_style_bg_opa(bird, 255)
lvgl.set_style_radius(bird, 7)
lvgl.set_style_border_width(bird, 1)
lvgl.set_style_border_color(bird, lvgl.color_hex(0xA93226))
local bird_eye = box(0, 0, 4, 4, 0xFFFFFF, 2)
local bird_pupil = box(0, 0, 2, 2, 0x101820, 1)
local bird_beak = box(0, 0, 5, 4, 0xF1C40F, 1)

-- 瞄准虚线
local aim = {}
for i = 1, 5 do
    aim[i] = box(0, 0, 3, 3, 0xFFFFFF, 1)
end

-- ---------- 关卡 ----------
local blocks, pigs = {}, {}
local birds_left, score, over = 3, 0, false

local function clear_level()
    for _, b in ipairs(blocks) do lvgl.obj_del(b.obj) end
    for _, p in ipairs(pigs) do
        for _, o in ipairs(p.objs) do lvgl.obj_del(o) end
    end
    blocks, pigs = {}, {}
end

local function add_block(x, y, w, h)
    blocks[#blocks + 1] = {
        x = x, y = y, w = w, h = h, alive = true,
        obj = box(x, y, w, h, 0xB5651D, 2, 1, 0x7E4A14),
    }
end

local function add_pig(cx, cy)
    local objs = {}
    objs[1] = box(cx - 8, cy - 8, 16, 16, 0x7BC043, 8, 1, 0x4E8A38)
    objs[2] = box(cx - 5, cy - 5, 3, 3, 0xFFFFFF, 1)
    objs[3] = box(cx + 2, cy - 5, 3, 3, 0xFFFFFF, 1)
    objs[4] = box(cx - 3, cy + 1, 6, 4, 0x5DA32E, 2)
    pigs[#pigs + 1] = { x = cx, y = cy, alive = true, objs = objs }
end

local function build_level()
    -- 平台 + 两根立柱 + 屋顶
    add_block(150, 196, 70, 10)
    add_block(166, 176, 10, 20)
    add_block(196, 176, 10, 20)
    add_block(160, 166, 56, 10)

    add_pig(158, 188)
    add_pig(183, 188)
    add_pig(183, 158)

    birds_left, score, over = 3, 0, false
    lvgl.obj_set_pos(bird, SX - 7, SY - 7)
    lvgl.obj_set_pos(bird_eye, SX - 4, SY - 4)
    lvgl.obj_set_pos(bird_pupil, SX - 3, SY - 3)
    lvgl.obj_set_pos(bird_beak, SX + 5, SY - 1)
end

local function update_hud()
    local alive = 0
    for _, p in ipairs(pigs) do if p.alive then alive = alive + 1 end end
    lvgl.label_set_text(hud, "得分 " .. score .. "   猪 " .. alive .. "   鸟 " .. birds_left)
end

-- ---------- 结束 / 重开 ----------
local panel = nil
-- 射完一只鸟后，如果 B 还按着，不能立刻给下一只蓄力（否则一松手就是满力发射）。
-- 必须声明在 reset() 之前：Lua 的 upvalue 只认已经声明过的局部变量，
-- 写在后面会变成全局变量，reset 里那次赋值就丢了。
local need_release_b = false

local function game_over(info)
    sound.play("over")
    over = true
    panel = lvgl.obj(root)
    lvgl.obj_set_pos(panel, 35, 66)
    lvgl.obj_set_size(panel, 170, 108)
    lvgl.set_style_bg_color(panel, lvgl.color_hex(0x1B2430))
    lvgl.set_style_bg_opa(panel, 255)
    lvgl.set_style_radius(panel, 10)
    lvgl.set_style_border_width(panel, 2)
    lvgl.set_style_border_color(panel, lvgl.color_hex(0xFFD166))

    local t1 = lvgl.label(panel)
    lvgl.obj_set_pos(t1, 12, 8)
    lvgl.label_set_text(t1, "游戏结束")
    lvgl.set_style_text_font(t1, "puhui")
    lvgl.set_style_text_color(t1, lvgl.color_hex(0xFF6B6B))

    local t2 = lvgl.label(panel)
    lvgl.obj_set_pos(t2, 12, 32)
    lvgl.label_set_text(t2, info)
    lvgl.set_style_text_font(t2, "puhui")
    lvgl.set_style_text_color(t2, lvgl.color_hex(0xFFD166))

    local t3 = lvgl.label(panel)
    lvgl.obj_set_pos(t3, 12, 58)
    lvgl.label_set_text(t3, "按 A 重新开始")
    lvgl.set_style_text_font(t3, "puhui")
    lvgl.set_style_text_color(t3, lvgl.color_hex(0xC8D2DA))

    local t4 = lvgl.label(panel)
    lvgl.obj_set_pos(t4, 12, 84)
    lvgl.label_set_text(t4, "短按BOOT返回菜单")
    lvgl.set_style_text_font(t4, "puhui")
    lvgl.set_style_text_color(t4, lvgl.color_hex(0x7C8A96))
end

local function reset()
    if panel then lvgl.obj_del(panel) panel = nil end
    clear_level()
    build_level()
    update_hud()
    kit.ready(700)
    need_release_b = false
end

-- ---------- 瞄准 ----------
local angle, power, charging = 45, 0, false

local function update_aim()
    local rad = math.rad(angle)
    local len = 18 + power * 30
    for i = 1, 5 do
        local d = len * i / 5
        lvgl.obj_set_pos(aim[i], math.floor(SX + math.cos(rad) * d) - 1,
                         math.floor(SY - math.sin(rad) * d) - 1)
    end
    lvgl.label_set_text(anglbl, "角度 " .. angle .. "°")
    lvgl.obj_set_size(barfill, math.floor(80 * power), 6)
end

-- ---------- 飞行 ----------
local function flight(vx, vy)
    local x, y = SX, SY
    local r = 7
    while keys.game() do
        local k = keys.poll()
        if k == "L" then return "quit" end

        x = x + vx * DT
        y = y + vy * DT
        vy = vy + G * DT
        if y + r >= GROUND then y = GROUND - r end
        if x > W + 24 or x < -24 then return "out" end
        lvgl.obj_set_pos(bird, math.floor(x - r), math.floor(y - r))
        lvgl.obj_set_pos(bird_eye, math.floor(x - 4), math.floor(y - 4))
        lvgl.obj_set_pos(bird_pupil, math.floor(x - 3), math.floor(y - 3))
        lvgl.obj_set_pos(bird_beak, math.floor(x + 5), math.floor(y - 1))

        -- 撞绿猪
        for _, p in ipairs(pigs) do
            if p.alive then
                local dx, dy = x - p.x, y - p.y
                if dx * dx + dy * dy <= (r + 8) * (r + 8) then
                    p.alive = false
                    for _, o in ipairs(p.objs) do lvgl.obj_del(o) end
                    score = score + 100
                    sound.play("score")
                    update_hud()
                    return "hit"
                end
            end
        end

        -- 撞木箱
        for _, b in ipairs(blocks) do
            if b.alive then
                local px = math.max(b.x, math.min(x, b.x + b.w))
                local py = math.max(b.y, math.min(y, b.y + b.h))
                local dx, dy = x - px, y - py
                if dx * dx + dy * dy <= r * r then
                    b.alive = false
                    lvgl.obj_del(b.obj)
                    score = score + 10
                    sound.play("hit")
                    update_hud()
                    return "hit"
                end
            end
        end

        if y + r >= GROUND then return "land" end
        delay.delay_ms(16)
    end
    return "quit"
end

-- ---------- 主循环 ----------
build_level()
update_hud()
update_aim()

while keys.game() do
    if over then
        local k = keys.poll()
        if k == "L" then break end
        if k then reset() end
        delay.delay_ms(40)
    else
        local k = kit.poll(70)
        if k == "L" then break end

        if k == "a" and not charging then
            angle = angle + 10
            if angle > 70 then angle = 10 end
            sound.play("key")
            update_aim()
        end

        if need_release_b then
            if not keys.down_b() then need_release_b = false end
        elseif kit.down_b() then
            charging = true
            power = math.min(1, power + 0.025)
            update_aim()
        elseif charging then
            charging = false
            local p = math.max(0.28, power)
            local rad = math.rad(angle)
            local v = 250 * p
            power = 0
            need_release_b = true
            update_aim()
            sound.play("jump")
            local res = flight(math.cos(rad) * v, -math.sin(rad) * v)
            if res == "quit" then break end

            birds_left = birds_left - 1
            update_hud()

            local alive = 0
            for _, pig in ipairs(pigs) do if pig.alive then alive = alive + 1 end end

            if alive == 0 then
                game_over("全部消灭！得分 " .. score)
            elseif birds_left <= 0 then
                game_over("鸟用完了…")
            else
                lvgl.obj_set_pos(bird, SX - 7, SY - 7)
                lvgl.obj_set_pos(bird_eye, SX - 4, SY - 4)
                lvgl.obj_set_pos(bird_pupil, SX - 3, SY - 3)
                lvgl.obj_set_pos(bird_beak, SX + 5, SY - 1)
            end
        end

        delay.delay_ms(20)
    end
end

lvgl.obj_del(root)
