-- 跳一跳：按住 A 蓄力，松开跳到下一个平台
local lvgl = require("lvgl")
local keys = require("keys")
local sound = require("sound")
local delay = require("delay")
local system = require("system")

local W = lvgl.disp_hor_res()
local H = lvgl.disp_ver_res()
local CELL = 2
local GROUND = H - 46

local GUY_STAND = {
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
    "..XX..XX..",
}
local GUY_JUMP = {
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
    ".XX....XX.",
}

local root = lvgl.obj(lvgl.scr_act())
lvgl.obj_set_pos(root, 0, 0)
lvgl.obj_set_size(root, W, H)
lvgl.set_style_bg_color(root, lvgl.color_hex(0x1B2A3A))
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

-- 远景云
rect(root, 24, 40, 44, 14, 0x2A3D50, 7)
rect(root, 40, 34, 26, 14, 0x2A3D50, 7)
rect(root, 150, 66, 52, 16, 0x2A3D50, 8)

-- 平台（草地 + 土块 + 石子）
local function make_platform(x, w)
    local objs = {}
    objs[1] = rect(root, x, GROUND, w, 10, 0x4CAF50, 2)
    objs[2] = rect(root, x, GROUND + 10, w, H - GROUND - 10, 0x7A5230)
    objs[3] = rect(root, x + 8, GROUND + 16, 5, 4, 0x5E3E24)
    objs[4] = rect(root, x + w - 14, GROUND + 20, 6, 4, 0x5E3E24)
    return objs
end

local hud = lvgl.label(root)
lvgl.obj_set_pos(hud, 10, 6)
lvgl.set_style_text_font(hud, "puhui")
lvgl.set_style_text_color(hud, lvgl.color_hex(0xFFD166))
lvgl.label_set_text(hud, "步数 0")

local tip = lvgl.label(root)
lvgl.obj_set_pos(tip, 8, H - 18)
lvgl.set_style_text_font(tip, "puhui")
lvgl.set_style_text_color(tip, lvgl.color_hex(0x8899A6))
lvgl.label_set_text(tip, "按住 A 蓄力，松开起跳")

-- 蓄力条
local bar_bg = rect(root, 40, H - 34, 160, 8, 0x33455A, 4)
local bar = rect(root, 41, H - 33, 0, 6, 0x00E5A0, 3)
lvgl.obj_set_pos(bar_bg, -300, 0)
lvgl.obj_set_pos(bar, -300, 0)

local guy_a, GW, GH = sprite(root, GUY_STAND, 0xF2C9A0)
local guy_b = sprite(root, GUY_JUMP, 0xF2C9A0)
lvgl.obj_set_pos(guy_a, -100, 0)
lvgl.obj_set_pos(guy_b, -100, 0)

-- 玩法说明
local intro = rect(root, 6, 46, W - 12, 138, 0x22384A, 4)
local it = lvgl.label(intro)
lvgl.obj_set_pos(it, 10, 8)
lvgl.obj_set_size(it, W - 40, 96)
lvgl.label_set_text(it, "跳一跳\n按住 A 蓄力，松开起跳\n蓄力越久跳得越远\n掉下去就结束")
lvgl.set_style_text_font(it, "puhui")
lvgl.set_style_text_color(it, lvgl.color_hex(0xFFFFFF))
local ib = lvgl.label(intro)
lvgl.obj_set_pos(ib, 10, 112)
lvgl.label_set_text(ib, "按 A 开始")
lvgl.set_style_text_font(ib, "puhui")
lvgl.set_style_text_color(ib, lvgl.color_hex(0x00E5A0))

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

local plats = {}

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
    -- 清掉上一局的平台，避免重开时残留对象
    for i = 1, #plats do
        for j = 1, #plats[i].objs do lvgl.obj_del(plats[i].objs[j]) end
    end
    plats = {}
    local score = 0
    local px = 80
    local py = 0          -- 相对地面的高度（0 = 站在地上）
    local cam = 0
    local dead = false
    local jumping = false
    local jt = 0
    local jt_total = 24
    local jx0, jx1 = 0, 0
    local charging = false
    local charge_start = 0
    local have_down = (keys.down ~= nil)

    local function add_platform(x, w)
        plats[#plats + 1] = {x = x, w = w, objs = make_platform(x, w)}
    end

    -- 初始平台
    add_platform(40, 90)
    local last = plats[#plats]
    add_platform(last.x + last.w + 70, 60)
    last = plats[#plats]
    add_platform(last.x + last.w + 80, 70)
    last = plats[#plats]
    add_platform(last.x + last.w + 75, 55)

    local function layout()
        for i = 1, #plats do
            local p = plats[i]
            local sx = math.floor(p.x - cam)
            lvgl.obj_set_pos(p.objs[1], sx, GROUND)
            lvgl.obj_set_size(p.objs[1], p.w, 10)
            lvgl.obj_set_pos(p.objs[2], sx, GROUND + 10)
            lvgl.obj_set_size(p.objs[2], p.w, H - GROUND - 10)
            lvgl.obj_set_pos(p.objs[3], sx + 8, GROUND + 16)
            lvgl.obj_set_pos(p.objs[4], sx + p.w - 14, GROUND + 20)
        end
    end

    local function draw_guy()
        local sx = math.floor(px - cam - GW / 2)
        local sy = GROUND - GH - py
        if jumping then
            lvgl.obj_set_pos(guy_a, -100, sy)
            lvgl.obj_set_pos(guy_b, sx, sy)
        else
            lvgl.obj_set_pos(guy_a, sx, sy)
            lvgl.obj_set_pos(guy_b, -100, sy)
        end
    end

    local function ensure_ahead()
        while #plats > 0 do
            local lastp = plats[#plats]
            if lastp.x < cam + W + 200 then
                local gap = 55 + math.random(0, 35) + math.min(score * 3, 55)
                local w = 50 + math.random(0, 20)
                add_platform(lastp.x + lastp.w + gap, w)
            else
                break
            end
        end
    end

    layout()
    draw_guy()

    while keys.game() do
        local k = keys.poll()
        if k == "L" then return false end

        if dead then
            return game_over("走了 " .. score .. " 步")
        elseif jumping then
            jt = jt + 1
            local t = jt / jt_total
            px = math.floor(jx0 + (jx1 - jx0) * t)
            py = math.floor(math.sin(t * 3.14159) * 74)
            if jt >= jt_total then
                jumping = false
                py = 0
                local landed = false
                for i = 1, #plats do
                    local p = plats[i]
                    if px >= p.x and px <= p.x + p.w then landed = true end
                end
                if landed then
                    score = score + 1
                    sound.play("score")
                    lvgl.label_set_text(hud, "步数 " .. score)
                    ensure_ahead()
                else
                    dead = true
                    lvgl.label_set_text(hud, "掉了！走了 " .. score .. " 步")
                end
            end
        else
            local down = have_down and keys.down() or (k == "a")
            if down and not charging then
                charging = true
                charge_start = system.millis()
                lvgl.obj_set_pos(bar_bg, 40, H - 34)
                lvgl.obj_set_pos(bar, 41, H - 33)
            elseif charging and not down then
                local held = system.millis() - charge_start
                local power = held / 1000
                if power > 1 then power = 1 end
                local dist = math.floor(40 + power * 110)
                jx0 = px
                jx1 = px + dist
                jt = 0
                jumping = true
                charging = false
                lvgl.obj_set_pos(bar_bg, -300, 0)
                lvgl.obj_set_pos(bar, -300, 0)
            end

            if charging then
                local held = system.millis() - charge_start
                local power = held / 1000
                if power > 1 then power = 1 end
                lvgl.obj_set_size(bar, math.floor(158 * power), 6)
            end
        end

        -- 镜头跟随
        local cam_target = px - 70
        if cam_target < 0 then cam_target = 0 end
        cam = cam + (cam_target - cam) * 0.2
        layout()
        draw_guy()

        delay.delay_ms(20)
    end
    return false
end

while keys.game() do
    if not run() then break end
    lvgl.label_set_text(tip, "按住 A 蓄力，松开起跳")
end

lvgl.obj_del(root)
