-- 转弯贪吃蛇：蛇自动前进，按 A 右转 90°，吃苹果变长
local lvgl = require("lvgl")
local keys = require("keys")
local sound = require("sound")
local delay = require("delay")

local W = lvgl.disp_hor_res()
local H = lvgl.disp_ver_res()

local N = 12          -- 12 x 12 格
local CS = 14         -- 每格像素
local OX = 36
local OY = 42

local root = lvgl.obj(lvgl.scr_act())
lvgl.obj_set_pos(root, 0, 0)
lvgl.obj_set_size(root, W, H)
lvgl.set_style_bg_color(root, lvgl.color_hex(0x101A14))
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

-- 围栏（带一点草边）
local WALL = 0x2F7D5A
local WALL_DK = 0x225A41
rect(root, OX - 6, OY - 6, N * CS + 12, 6, WALL)
rect(root, OX - 6, OY + N * CS, N * CS + 12, 6, WALL)
rect(root, OX - 6, OY - 6, 6, N * CS + 12, WALL)
rect(root, OX + N * CS, OY - 6, 6, N * CS + 12, WALL)
for i = 1, 8 do
    rect(root, OX + i * 22, OY - 8, 3, 3, WALL_DK)
    rect(root, OX + i * 22, OY + N * CS + 5, 3, 3, WALL_DK)
end

local hud = lvgl.label(root)
lvgl.obj_set_pos(hud, 10, 6)
lvgl.set_style_text_font(hud, "puhui")
lvgl.set_style_text_color(hud, lvgl.color_hex(0x9BE15D))
lvgl.label_set_text(hud, "苹果 0   长度 3")

local tip = lvgl.label(root)
lvgl.obj_set_pos(tip, 8, H - 16)
lvgl.set_style_text_font(tip, "puhui")
lvgl.set_style_text_color(tip, lvgl.color_hex(0x8899A6))
lvgl.label_set_text(tip, "A=右转  B=左转  短按BOOT返回")

-- 蛇身（预建 30 节，用完隐藏）
local SNAKE_MAX = 30
local segs = {}
for i = 1, SNAKE_MAX do
    segs[i] = rect(root, -50, -50, CS - 2, CS - 2, 0x4CAF50, 4)
end
-- 蛇头 + 眼睛
local head = rect(root, -50, -50, CS - 2, CS - 2, 0x7ED957, 5)
local eye1 = rect(root, -50, -50, 3, 3, 0xFFFFFF, 1)
local eye2 = rect(root, -50, -50, 3, 3, 0xFFFFFF, 1)

-- 苹果
local apple = rect(root, -50, -50, CS - 4, CS - 4, 0xE74C3C, 6)
local leaf = rect(root, -50, -50, 6, 3, 0x2ECC71, 1)
local stem = rect(root, -50, -50, 2, 4, 0x8B5A2B)

-- 玩法说明
local intro = rect(root, 6, 48, W - 12, 136, 0x1B2B22, 4)
local it = lvgl.label(intro)
lvgl.obj_set_pos(it, 10, 8)
lvgl.obj_set_size(it, W - 40, 96)
lvgl.label_set_text(it, "转弯贪吃蛇\n蛇会一直往前走\nA 右转 90°，B 左转 90°\n吃苹果变长，撞墙结束")
lvgl.set_style_text_font(it, "puhui")
lvgl.set_style_text_color(it, lvgl.color_hex(0xFFFFFF))
local ib = lvgl.label(intro)
lvgl.obj_set_pos(ib, 10, 110)
lvgl.label_set_text(ib, "按 A 开始")
lvgl.set_style_text_font(ib, "puhui")
lvgl.set_style_text_color(ib, lvgl.color_hex(0x9BE15D))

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

local function cell_pos(cx, cy)
    return OX + cx * CS + 1, OY + cy * CS + 1
end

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
    local body = {}
    local len = 3
    local dx, dy = 1, 0
    local score = 0
    local dead = false
    local step_ms = 260
    local elapsed_ms = 0
    local acc = 0
    local fx = 8
    local fy = 6

    for i = 1, len do
        body[i] = {5 - (i - 1), 6}
    end

    local function place_food()
        while true do
            fx = math.random(0, N - 1)
            fy = math.random(0, N - 1)
            local hit = false
            for i = 1, len do
                if body[i][1] == fx and body[i][2] == fy then hit = true break end
            end
            if not hit then break end
        end
        lvgl.obj_set_pos(apple, OX + fx * CS + 3, OY + fy * CS + 3)
        lvgl.obj_set_pos(leaf, OX + fx * CS + 9, OY + fy * CS)
        lvgl.obj_set_pos(stem, OX + fx * CS + 5, OY + fy * CS + 1)
    end
    place_food()

    local function draw()
        for i = 1, SNAKE_MAX do
            if i <= len then
                local px, py = cell_pos(body[i][1], body[i][2])
                lvgl.obj_set_pos(segs[i], px, py)
                if i == 1 then
                    lvgl.obj_set_pos(segs[i], -50, -50)
                end
            else
                lvgl.obj_set_pos(segs[i], -50, -50)
            end
        end
        local hx, hy = cell_pos(body[1][1], body[1][2])
        lvgl.obj_set_pos(head, hx, hy)
        if dx == 1 then
            lvgl.obj_set_pos(eye1, hx + 8, hy + 3)
            lvgl.obj_set_pos(eye2, hx + 8, hy + 8)
        elseif dx == -1 then
            lvgl.obj_set_pos(eye1, hx + 2, hy + 3)
            lvgl.obj_set_pos(eye2, hx + 2, hy + 8)
        elseif dy == 1 then
            lvgl.obj_set_pos(eye1, hx + 3, hy + 8)
            lvgl.obj_set_pos(eye2, hx + 8, hy + 8)
        else
            lvgl.obj_set_pos(eye1, hx + 3, hy + 2)
            lvgl.obj_set_pos(eye2, hx + 8, hy + 2)
        end
    end

    draw()

    while keys.game() do
        local k = keys.poll()
        if k == "L" then return false end

        if dead then
            return game_over("吃了 " .. score .. " 个")
        else
            if k == "a" then
                -- 右转 90°
                dx, dy = -dy, dx
            elseif k == "b" then
                -- 左转 90°
                dx, dy = dy, -dx
            end

            -- 时间越久、吃得越多，蛇走得越快（最低 110ms/格）
            elapsed_ms = elapsed_ms + 20
            step_ms = math.max(110, 260 - math.floor(elapsed_ms / 6000) * 18 - score * 6)
            acc = acc + 20
            if acc >= step_ms then
                acc = 0
                local nx = body[1][1] + dx
                local ny = body[1][2] + dy

                local hit = false
                if nx < 0 or nx >= N or ny < 0 or ny >= N then
                    hit = true
                else
                    for i = 1, len do
                        if body[i][1] == nx and body[i][2] == ny then hit = true break end
                    end
                end

                if hit then
                    dead = true
                    lvgl.label_set_text(hud, "吃了 " .. score .. " 个  撞了！")
                else
                    local grew = (nx == fx and ny == fy)
                    table.insert(body, 1, {nx, ny})
                    if grew then
                        len = len + 1
                        score = score + 1
                        sound.play("score")
                        if len > SNAKE_MAX then len = SNAKE_MAX; table.remove(body, #body) end
                        step_ms = 260 - score * 10
                        if step_ms < 120 then step_ms = 120 end
                        lvgl.label_set_text(hud, "苹果 " .. score .. "   长度 " .. len)
                        place_food()
                    else
                        table.remove(body, #body)
                    end
                    draw()
                end
            end
        end

        delay.delay_ms(20)
    end
    return false
end

while keys.game() do
    if not run() then break end
    lvgl.label_set_text(tip, "A=右转  B=左转  短按BOOT返回")
end

lvgl.obj_del(root)
