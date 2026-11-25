-- 接礼物：A 键切换 3 个接球位，接住掉落的礼物盒
local lvgl = require("lvgl")
local keys = require("keys")
local sound = require("sound")
local delay = require("delay")
local system = require("system")

local W = lvgl.disp_hor_res()
local H = lvgl.disp_ver_res()
local CELL = 2
local GROUND = H - 16

-- 小人（举着篮子的接礼者）
local GUY = {
    "...XXXX...",
    "..XXXXXX..",
    "..X.XX.X..",
    "...XXXX...",
    "..XXXXXX..",
    ".XXXXXXXX.",
    "X.XXXXXX.X",
    "..XXXXXX..",
    "..XXXXXX..",
    "..XX..XX..",
    ".XXX..XXX.",
}

local root = lvgl.obj(lvgl.scr_act())
lvgl.obj_set_pos(root, 0, 0)
lvgl.obj_set_size(root, W, H)
lvgl.set_style_bg_color(root, lvgl.color_hex(0x182634))
lvgl.set_style_bg_opa(root, 255)
lvgl.set_style_radius(root, 0)

local function rect(parent, x, y, w, h, color, radius)
    local o = lvgl.obj(parent)
    lvgl.obj_set_pos(o, x, y)
    lvgl.obj_set_size(o, w, h)
    lvgl.set_style_bg_color(o, lvgl.color_hex(color))
    lvgl.set_style_bg_opa(o, 255)
    lvgl.set_style_radius(o, radius or 0)
    return o
end

local function sprite(parent, rows, color, cell)
    cell = cell or CELL
    local cols = string.len(rows[1])
    local w = math.floor(cols * cell)
    local h = math.floor(#rows * cell)
    local c = lvgl.obj(parent)
    lvgl.obj_set_pos(c, 0, 0)
    lvgl.obj_set_size(c, w, h)
    lvgl.set_style_bg_opa(c, 0)
    lvgl.set_style_radius(c, 0)
    for r = 1, #rows do
        local line = rows[r]
        local i = 1
        while i <= cols do
            local s = string.find(line, "X", i, true)
            if not s then break end
            local e = s
            while e + 1 <= cols and string.sub(line, e + 1, e + 1) == "X" do
                e = e + 1
            end
            local x0 = math.floor((s - 1) * cell)
            local x1 = math.floor(e * cell)
            local y0 = math.floor((r - 1) * cell)
            local y1 = math.floor(r * cell)
            local px = lvgl.obj(c)
            lvgl.obj_set_pos(px, x0, y0)
            lvgl.obj_set_size(px, x1 - x0, y1 - y0)
            lvgl.set_style_bg_color(px, lvgl.color_hex(color))
            lvgl.set_style_bg_opa(px, 255)
            lvgl.set_style_radius(px, 0)
            i = e + 1
        end
    end
    return c, w, h
end

-- 云朵（圆角色块，简单但看得出来）
local function cloud(x, y, w, h)
    rect(root, x, y, w, h, 0x2C3E50, math.floor(h / 2))
    rect(root, x + 8, y - 6, math.floor(w * 0.5), h, 0x2C3E50, math.floor(h / 2))
end
cloud(20, 44, 46, 16)
cloud(150, 70, 54, 18)

-- 地面
rect(root, 0, GROUND, W, H - GROUND, 0x20303C)
for i = 1, 6 do
    rect(root, i * 38 - 12, GROUND - 4, 3, 4, 0x2F7D5A)
end

local hud = lvgl.label(root)
lvgl.obj_set_pos(hud, 10, 8)
lvgl.set_style_text_font(hud, "puhui")
lvgl.set_style_text_color(hud, lvgl.color_hex(0xFFD166))
lvgl.label_set_text(hud, "得分 0   生命 3")

local tip = lvgl.label(root)
lvgl.obj_set_pos(tip, 8, H - 22)
lvgl.set_style_text_font(tip, "puhui")
lvgl.set_style_text_color(tip, lvgl.color_hex(0x8899A6))
lvgl.label_set_text(tip, "A=切换  B=减速  短按BOOT返回")

-- 三个接球位
local LANES = {42, 120, 198}
local BASKET_W = 40
local BASKET_H = 24
local BASKET_Y = GROUND - BASKET_H - 4

-- 篮子（1 个，整体移动）
local basket = lvgl.obj(root)
lvgl.obj_set_size(basket, BASKET_W, BASKET_H)
lvgl.set_style_bg_opa(basket, 0)
rect(basket, 0, 6, BASKET_W, BASKET_H - 6, 0xD39A3D, 3)
rect(basket, 3, 9, BASKET_W - 6, BASKET_H - 12, 0x8A5C1E, 2)
rect(basket, 4, 0, 4, 10, 0xD39A3D, 2)
rect(basket, BASKET_W - 8, 0, 4, 10, 0xD39A3D, 2)
lvgl.obj_set_pos(basket, 0, BASKET_Y)

-- 接礼者（跟在篮子后面，篮子会挡住下半身）
local guy, GW, GH = sprite(root, GUY, 0xF2C9A0)
lvgl.obj_set_pos(guy, -100, BASKET_Y)

-- 礼物盒（容器 + 盒身 + 丝带 + 蝴蝶结）
local function make_gift()
    local c = lvgl.obj(root)
    lvgl.obj_set_size(c, 22, 22)
    lvgl.set_style_bg_opa(c, 0)
    rect(c, 0, 0, 22, 22, 0xC0392B, 3)
    rect(c, 9, 0, 4, 22, 0xF1C40F)
    rect(c, 0, 9, 22, 4, 0xF1C40F)
    rect(c, 6, 4, 4, 5, 0xF7DC6F, 2)
    rect(c, 12, 4, 4, 5, 0xF7DC6F, 2)
    lvgl.obj_set_pos(c, -100, -100)
    return c
end

local gifts = {}
for i = 1, 3 do
    gifts[i] = {obj = make_gift(), x = 0, y = 0, active = false}
end

-- 玩法说明
local intro = rect(root, 6, 40, W - 12, 136, 0x22384A, 4)
local it = lvgl.label(intro)
lvgl.obj_set_pos(it, 10, 8)
lvgl.obj_set_size(it, W - 40, 96)
lvgl.label_set_text(it, "接礼物\n礼物从天上掉下来\n按 A 左右切换接球位\n按住 B 慢动作，漏接 3 个结束")
lvgl.set_style_text_font(it, "puhui")
lvgl.set_style_text_color(it, lvgl.color_hex(0xFFFFFF))
local ib = lvgl.label(intro)
lvgl.obj_set_pos(ib, 10, 110)
lvgl.label_set_text(ib, "按 A 开始")
lvgl.set_style_text_font(ib, "puhui")
lvgl.set_style_text_color(ib, lvgl.color_hex(0xFFD166))

while keys.game() do
    local k = keys.poll()
    if k == "L" then
        lvgl.obj_del(root)
        return
    end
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
    local lane = 2
    local score = 0
    local lives = 3
    local dead = false
    local next_spawn = 700
    local spawn_gap = 900
    local frames = 0
    local speed = 2
    local tick = 0

    lvgl.obj_set_pos(basket, LANES[lane] - math.floor(BASKET_W / 2), BASKET_Y)
    lvgl.obj_set_pos(guy, LANES[lane] - math.floor(GW / 2), BASKET_Y - 10)
    for i = 1, #gifts do
        gifts[i].active = false
        gifts[i].checked = false
        lvgl.obj_set_pos(gifts[i].obj, -100, -100)
    end
    lvgl.label_set_text(hud, "得分 0   生命 3")

    while keys.game() do
        local k = keys.poll()
        if k == "L" then return false end

        if dead then
            return game_over("接到 " .. score .. " 个")
        else
            if k == "a" then
                lane = lane % 3 + 1
                lvgl.obj_set_pos(basket, LANES[lane] - math.floor(BASKET_W / 2), BASKET_Y)
                lvgl.obj_set_pos(guy, LANES[lane] - math.floor(GW / 2), BASKET_Y - 10)
            end

            -- 生成礼物（时间越久间隔越短）
            frames = frames + 1
            next_spawn = next_spawn - 20
            if next_spawn <= 0 then
                for i = 1, #gifts do
                    if not gifts[i].active then
                        gifts[i].active = true
                        gifts[i].checked = false
                        gifts[i].y = -30
                        local l = math.random(1, 3)
                        gifts[i].x = LANES[l] - 11
                        lvgl.obj_set_pos(gifts[i].obj, gifts[i].x, -30)
                        break
                    end
                end
                next_spawn = spawn_gap
            end

            -- 礼物下落与判定：礼物底部到达篮筐高度时判定一次
            for i = 1, #gifts do
                local g = gifts[i]
                if g.active then
                    -- 按住 B 进入慢动作，方便接球
                    g.y = g.y + (keys.down_b() and 1 or speed)
                    lvgl.obj_set_pos(g.obj, g.x, math.floor(g.y))
                    local gc = g.x + 11
                    if not g.checked and g.y + 22 >= BASKET_Y then
                        g.checked = true
                        g.active = false
                        lvgl.obj_set_pos(g.obj, -100, -100)
                        if gc > LANES[lane] - 22 and gc < LANES[lane] + 22 then
                            score = score + 1
                            sound.play("score")
                            speed = 2 + math.floor(score / 5) + math.floor(frames / 900)
                            if speed > 6 then speed = 6 end
                            spawn_gap = 900 - score * 20 - math.floor(frames / 4)
                            if spawn_gap < 440 then spawn_gap = 440 end
                        else
                            lives = lives - 1
                            sound.play("hit")
                            if lives <= 0 then dead = true end
                        end
                        lvgl.label_set_text(hud, "得分 " .. score .. "   生命 " .. lives)
                    end
                end
            end
        end

        -- 接礼者小幅摆动
        tick = tick + 1
        local bob = 0
        if tick % 20 < 10 then bob = 1 end
        lvgl.obj_set_pos(guy, LANES[lane] - math.floor(GW / 2), BASKET_Y - 10 + bob)

        delay.delay_ms(20)
    end
    return false
end

while keys.game() do
    if not run() then break end
    lvgl.label_set_text(tip, "A=切换  B=减速  短按BOOT返回")
end

lvgl.obj_del(root)
