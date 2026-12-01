-- 像素钓鱼：按住 A 放线，钩子沉到鱼的位置时松开
-- 画面：天空渐变 + 带波光的水面 + 沙岸；太阳有光晕，鱼有背鳍和尾鳍
local lvgl = require("lvgl")
local keys = require("keys")
local sound = require("sound")
local delay = require("delay")
local kit = require("gamekit")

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
lvgl.set_style_pad_all(root, 0)

local function rect(p, x, y, w, h, color, radius)
    return kit.box(p, x, y, w, h, color, radius or 0)
end
local function text(p, x, y, s, color)
    return kit.text(p, x, y, s, color, "puhui")
end

-- ── 天空 / 水面 / 沙岸 ───────────────────────────────
kit.grad(root, 0, 0, W, WATER, 0x9FD8EE, 0xD8F1F9, 8)
-- 水面：自上而下由浅到深
kit.grad(root, 0, WATER, W, BOTTOM - WATER, 0x4FA3CE, 0x1E5F8A, 10)
rect(root, 0, WATER, W, 2, 0x8FD4EC, 0)
-- 波光：几条短横线，越深越淡
for i = 1, 7 do
    local y = WATER + 14 + i * 16
    rect(root, 16 + (i % 3) * 40, y, 34, 1, 0xBFE6F5, 0, 90)
    rect(root, 120 + (i % 2) * 30, y + 8, 22, 1, 0xBFE6F5, 0, 70)
end
-- 沙岸
rect(root, 0, BOTTOM, W, H - BOTTOM, 0xD9BE84, 0)
rect(root, 0, BOTTOM, W, 2, 0xB99B5E, 0)

-- ── 太阳 + 云 ────────────────────────────────────────
rect(root, W - 54, 8, 34, 34, 0xFFE082, 17, 70)          -- 光晕
rect(root, W - 47, 14, 22, 22, 0xFFD54F, 11)             -- 本体
rect(root, W - 42, 17, 10, 7, 0xFFF3C4, 4, 170)          -- 高光
kit.box(root, 22, 18, 30, 8, 0xFFFFFF, 4, 210)
kit.box(root, 32, 12, 18, 8, 0xFFFFFF, 4, 210)
kit.box(root, 120, 30, 26, 7, 0xFFFFFF, 3, 170)

-- ── 小船 + 渔夫 ──────────────────────────────────────
rect(root, 12, WATER - 13, 54, 7, 0x8D5524, 3)           -- 船身
rect(root, 14, WATER - 12, 50, 2, 0xB5793C, 1)           -- 船沿受光
rect(root, 20, WATER - 20, 38, 7, 0x7A4A20, 3)           -- 船内舱
rect(root, 26, WATER - 32, 13, 13, 0x6EC6FF, 4)          -- 身体
rect(root, 27, WATER - 40, 11, 9, 0xFFD3A5, 4)           -- 头
rect(root, 25, WATER - 42, 15, 4, 0x37474F, 2)           -- 帽檐
rect(root, 54, WATER - 38, 2, 26, 0x5D4037, 1)           -- 竿
-- 浮标
local bobber = rect(root, 60, WATER - 12, 5, 6, 0xE53935, 2)

-- 钓线与钩
local line = rect(root, 65, WATER - 4, 1, 4, 0xE8F2F7, 0)
local hook = rect(root, 63, WATER - 2, 5, 6, 0xB0BEC5, 2)

-- ── 鱼：身体 + 尾鳍 + 背鳍 + 眼 + 高光 ──────────────
local fish_body = rect(root, 0, 0, 16, 9, 0xF06292, 4)
local fish_tail = rect(root, 0, 0, 5, 9, 0xD81B60, 2)
local fish_fin = rect(root, 0, 0, 6, 3, 0xC2185B, 1)
local fish_eye = rect(root, 0, 0, 3, 3, 0xFFFFFF, 2)
local fish_pupil = kit.box(root, 0, 0, 2, 2, 0x212121, 1, 255)
local fish_hi = kit.box(root, 0, 0, 5, 3, 0xFFA3C4, 2, 150)

local hud = text(root, 8, 6, "得分 0  剩余 3", 0x0D3B4F)
local msg = text(root, 8, 26, "", 0xD32F2F)

-- ── 说明页 ───────────────────────────────────────────
local intro = kit.modal(root, W, H, W - 20, 126, 0xF4FBFF, 12)
kit.text(intro.panel, 12, 10, "像素钓鱼", 0x1B3A4B, "puhui22")
kit.text(intro.panel, 12, 40, "按住 A 放线，到鱼的位置松手\nB 快速收线\n钓到 +1，跑鱼 -1 命", 0x44525E, "puhui")
kit.text(intro.panel, 12, 96, "松开 A 开始", 0x1565C0, "puhui")

while keys.game() do
    local k = kit.poll()
    if k == "L" then lvgl.obj_del(root) return end
    if k == "a" then break end
    delay.delay_ms(40)
end
lvgl.obj_del(intro.root)

-- 等开始那一按松开：fishing 是"按住放线、松手判定"，
-- 开始那一按没松开的话，进游戏立刻放线，松手直接判一次"跑了"，白掉一条命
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

local max_depth = BOTTOM - WATER - 14

local function draw_fish(fx, fy)
    lvgl.obj_set_pos(fish_body, fx, fy)
    lvgl.obj_set_pos(fish_tail, fx - 3, fy)
    lvgl.obj_set_pos(fish_fin, fx + 4, fy - 2)
    lvgl.obj_set_pos(fish_eye, fx + 10, fy + 2)
    lvgl.obj_set_pos(fish_pupil, fx + 11, fy + 3)
    lvgl.obj_set_pos(fish_hi, fx + 3, fy + 1)
end

local function run()
    local score, lives = 0, 3
    local depth = 0
    local holding_prev = false
    local fish_y = math.random(90, BOTTOM - 12)
    local fish_x = W + 20
    local fish_speed = 1.0
    local flash = 0

    kit.text_set(hud, "得分 0  剩余 3")
    kit.text_set(msg, "")

    local function place_fish()
        fish_y = math.random(90, BOTTOM - 12)
        fish_x = W + 20
    end
    place_fish()

    while keys.game() do
        local k = kit.poll(0)     -- 放线靠 down() 读电平
        if k == "L" then return false end

        local holding = kit.down()
        if holding_prev and not holding then
            -- 松手：判定钩子与鱼的纵向距离
            local hook_y = WATER + depth
            if math.abs(hook_y - (fish_y + 4)) <= 12 then
                score = score + 1
                sound.play("score")
                fish_speed = fish_speed + 0.15
                kit.text_set(msg, "钓到了！")
                place_fish()
            else
                lives = lives - 1
                sound.play("hit")
                kit.text_set(msg, "跑了…")
            end
            depth = 0
            flash = 20
            if lives <= 0 then
                return game_over("钓到 " .. score .. " 条")
            end
        elseif holding then
            depth = depth + 4
            if depth > max_depth then depth = max_depth end
        elseif kit.down_b() then
            depth = depth - 12
            if depth < 0 then depth = 0 end
        else
            depth = depth - 6
            if depth < 0 then depth = 0 end
        end
        holding_prev = holding

        if flash > 0 then
            flash = flash - 1
            if flash == 0 then kit.text_set(msg, "") end
        end

        -- 鱼游动
        fish_x = fish_x - fish_speed
        if fish_x < -24 then fish_x = W + 20 end
        draw_fish(math.floor(fish_x), fish_y)

        -- 钓线 / 浮标 / 钩
        lvgl.obj_set_size(line, 1, depth + 4)
        lvgl.obj_set_pos(line, 65, WATER - 4)
        lvgl.obj_set_pos(bobber, 60, WATER - 12 + math.min(depth, 3))
        lvgl.obj_set_pos(hook, 63, WATER + depth)

        kit.text_set(hud, "得分 " .. score .. "  剩余 " .. lives)
        delay.delay_ms(30)
    end
    return false
end

while keys.game() do
    if not run() then break end
    kit.ready(900)
end

lvgl.obj_del(root)
