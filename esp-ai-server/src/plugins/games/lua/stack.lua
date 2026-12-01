-- 叠叠乐：木箱左右移动，按 A 落下，越叠越高
local lvgl = require("lvgl")
local keys = require("keys")
local sound = require("sound")
local delay = require("delay")
local kit = require("gamekit")

local W = lvgl.disp_hor_res()
local H = lvgl.disp_ver_res()
local GROUND = H - 18
local CELL = 2
local LH = 16

-- 小人（两种腿部姿势）
local GUY_A = {
    "...XXXX...",
    "..XXXXXX..",
    "..X.XX.X..",
    "...XXXX...",
    "..XXXXXX..",
    ".XXXXXXXX.",
    "X.XXXXXX.X",
    "..XXXXXX..",
    "..XX..XX..",
    "..XX..XX..",
    ".XXX..XXX.",
}
local GUY_B = {
    "...XXXX...",
    "..XXXXXX..",
    "..X.XX.X..",
    "...XXXX...",
    "..XXXXXX..",
    ".XXXXXXXX.",
    "X.XXXXXX.X",
    "..XXXXXX..",
    "..XX..XX..",
    "...XXXX...",
    "..XXX.XXX.",
}

local SKY = 0x121A24
local WOOD = 0xB5793C
local WOOD_HI = 0xCE924F
local WOOD_DK = 0x855425

local root = lvgl.obj(lvgl.scr_act())
lvgl.obj_set_pos(root, 0, 0)
lvgl.obj_set_size(root, W, H)
lvgl.set_style_bg_color(root, lvgl.color_hex(SKY))
lvgl.set_style_bg_opa(root, 255)
lvgl.set_style_radius(root, 0)
lvgl.set_style_pad_all(root, 0)

-- 夜空：上深下浅，近地面更亮一点，木箱轮廓才浮得出来
kit.grad(root, 0, 0, W, H, 0x0C131C, 0x24313F, 14)

local function rect(parent, x, y, w, h, color, radius)
    return kit.box(parent, x, y, w, h, color, radius or 0)
end

-- 点阵精灵：同一行的连续像素合并成一个矩形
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

-- 木箱：外框 + 亮面 + 两条木板缝
local function crate(parent, x, y, w, h)
    local objs = {}
    objs[1] = rect(parent, x, y, w, h, WOOD, 3)                        -- 箱体
    objs[2] = rect(parent, x + 2, y + 2, w - 4, h - 5, WOOD_HI, 2)     -- 亮面
    objs[3] = rect(parent, x + math.floor(w / 3), y + 3, 1, h - 6, WOOD_DK)
    objs[4] = rect(parent, x + math.floor(w * 2 / 3), y + 3, 1, h - 6, WOOD_DK)
    objs[5] = rect(parent, x + 2, y + 1, w - 4, 2, 0xE3B273, 1)        -- 顶部受光
    return objs
end

local function move_crate(objs, x, y, w, h)
    lvgl.obj_set_pos(objs[1], x, y)
    lvgl.obj_set_size(objs[1], w, h)
    lvgl.obj_set_pos(objs[2], x + 2, y + 2)
    lvgl.obj_set_size(objs[2], w - 4, h - 5)
    lvgl.obj_set_pos(objs[3], x + math.floor(w / 3), y + 3)
    lvgl.obj_set_size(objs[3], 1, h - 6)
    lvgl.obj_set_pos(objs[4], x + math.floor(w * 2 / 3), y + 3)
    lvgl.obj_set_size(objs[4], 1, h - 6)
    if objs[5] then
        lvgl.obj_set_pos(objs[5], x + 2, y + 1)
        lvgl.obj_set_size(objs[5], w - 4, 2)
    end
end

-- 星空 + 地面
kit.dots(root, 16, 4, W - 6, 8, 96, 0xB9C9DA, 1, 120, 3311)
kit.dots(root, 5, 6, W - 8, 10, 70, 0xE8F1FA, 2, 170, 5522)
rect(root, 0, GROUND, W, 2, 0x2A3644)
rect(root, 0, GROUND + 2, W, H - GROUND - 2, 0x18222C)

local hud = lvgl.label(root)
lvgl.obj_set_pos(hud, 10, 8)
lvgl.set_style_text_font(hud, "puhui")
lvgl.set_style_text_color(hud, lvgl.color_hex(0xFFD166))
lvgl.label_set_text(hud, "层数 0")

local tip = lvgl.label(root)
lvgl.obj_set_pos(tip, 8, H - 22)
lvgl.set_style_text_font(tip, "puhui")
lvgl.set_style_text_color(tip, lvgl.color_hex(0x8899A6))
lvgl.label_set_text(tip, "A=落下  B=加速  短按BOOT返回")

-- 玩法说明
local intro = rect(root, 6, 40, W - 12, 136, 0x1D2A38, 4)
local it = lvgl.label(intro)
lvgl.obj_set_pos(it, 10, 8)
lvgl.obj_set_size(it, W - 40, 96)
lvgl.label_set_text(it, "叠叠乐\n木箱左右移动，按 A 落下\n按住 B 加速移动\n偏太多就结束")
lvgl.set_style_text_font(it, "puhui")
lvgl.set_style_text_color(it, lvgl.color_hex(0xFFFFFF))
local ib = lvgl.label(intro)
lvgl.obj_set_pos(ib, 10, 110)
lvgl.label_set_text(ib, "按 A 开始")
lvgl.set_style_text_font(ib, "puhui")
lvgl.set_style_text_color(ib, lvgl.color_hex(0x00E5A0))

-- 石头堆底部（装饰）
rect(root, 0, GROUND - 6, W, 6, 0x2A3644)

local guy_a, GW, GH = sprite(root, GUY_A, 0x9AD1FF)
local guy_b = sprite(root, GUY_B, 0x9AD1FF)
lvgl.obj_set_pos(guy_a, -100, 0)
lvgl.obj_set_pos(guy_b, -100, 0)

local boxes = {}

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

-- 等开始那一按松开：stack 里 A 是"落箱"，多读一次就等于第一层乱放
kit.ready(900)

local best = 0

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
    -- 清掉上一局
    for i = 1, #boxes do
        for j = 1, #boxes[i].objs do
            lvgl.obj_del(boxes[i].objs[j])
        end
    end
    boxes = {}

    local base_w = 90
    local base_x = math.floor((W - base_w) / 2)
    local tower_top = GROUND - 6
    boxes[1] = {objs = crate(root, base_x, tower_top - LH, base_w, LH), x = base_x, y = tower_top - LH, w = base_w}
    tower_top = tower_top - LH

    local mx = 10
    local mw = base_w
    local dir = 1
    local speed = 2
    local score = 0
    local tick = 0
    local dead = false
    local moving = crate(root, mx, tower_top - LH - 8, mw, LH)
    lvgl.label_set_text(hud, "层数 0")

    while keys.game() do
        local k = kit.poll(50)
        if k == "L" then return false end

        if dead then
            for j = 1, #moving do lvgl.obj_del(moving[j]) end
            return game_over("叠了 " .. score .. " 层")
        else
            -- 木箱往返移动（按住 B 加速）
            local sp = keys.down_b() and 2 or 1
            mx = math.floor(mx + dir * speed * sp)
            if mx < 8 then mx = 8; dir = 1 end
            if mx + mw > W - 8 then mx = W - 8 - mw; dir = -1 end

            if k == "a" then
                local top = boxes[#boxes]
                local l = math.max(top.x, math.floor(mx))
                local r = math.min(top.x + top.w, math.floor(mx) + mw)
                local ov = r - l
                if ov < 4 then
                    dead = true
                    lvgl.label_set_text(hud, "层数 " .. score .. "  没对齐！")
                    if score > best then best = score end
                else
                    boxes[#boxes + 1] = {objs = crate(root, l, tower_top - LH, ov, LH), x = l, y = tower_top - LH, w = ov}
                    tower_top = tower_top - LH
                    mw = ov
                    mx = l
                    score = score + 1
                    sound.play("score")
                    if score > best then best = score end
                    speed = 2 + math.floor(score / 4) + math.floor(tick / 1200)
                    if speed > 8 then speed = 8 end
                    lvgl.label_set_text(hud, "层数 " .. score)
                    -- 超过 9 层：整体下移并删掉最底层
                    if #boxes > 9 then
                        local old = table.remove(boxes, 1)
                        for j = 1, #old.objs do lvgl.obj_del(old.objs[j]) end
                        for i = 1, #boxes do
                            boxes[i].y = boxes[i].y + LH
                            move_crate(boxes[i].objs, boxes[i].x, boxes[i].y, boxes[i].w, LH)
                        end
                        tower_top = tower_top + LH
                    end
                end
            end
        end

        -- 移动中的木箱 + 上面的小人
        local my = tower_top - LH - 8
        move_crate(moving, math.floor(mx), my, mw, LH)
        tick = tick + 1
        local gy = my - GH
        if tick % 10 < 5 then
            lvgl.obj_set_pos(guy_a, math.floor(mx + mw / 2 - GW / 2), gy)
            lvgl.obj_set_pos(guy_b, -100, gy)
        else
            lvgl.obj_set_pos(guy_a, -100, gy)
            lvgl.obj_set_pos(guy_b, math.floor(mx + mw / 2 - GW / 2), gy)
        end

        delay.delay_ms(20)
    end
    return false
end

while keys.game() do
    if not run() then break end
    kit.ready(900)
end

lvgl.obj_del(root)
