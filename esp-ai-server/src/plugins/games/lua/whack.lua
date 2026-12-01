-- 敲地鼠：地鼠探头时按 A 敲它，敲空扣一条命
-- 画面：白日天空渐变 + 远丘 + 草地分层；洞口是椭圆深坑，地鼠有耳朵/门牙/胡须
local lvgl = require("lvgl")
local keys = require("keys")
local sound = require("sound")
local delay = require("delay")
local kit = require("gamekit")

local W = lvgl.disp_hor_res()
local H = lvgl.disp_ver_res()
local GROUND = H - 34
local GX = math.floor(W / 2 - 11)

local root = lvgl.obj(lvgl.scr_act())
lvgl.obj_set_pos(root, 0, 0)
lvgl.obj_set_size(root, W, H)
lvgl.set_style_bg_color(root, lvgl.color_hex(0xCFEAFB))
lvgl.set_style_bg_opa(root, 255)
lvgl.set_style_radius(root, 0)
lvgl.set_style_pad_all(root, 0)

-- ── 天空 + 远丘 ──────────────────────────────────────
kit.grad(root, 0, 0, W, GROUND, 0x9FD3F2, 0xE8F7FF, 10)
kit.box(root, -40, GROUND - 46, W + 80, 52, 0xBFDCC4, 44)
kit.box(root, -70, GROUND - 26, W + 140, 34, 0xA9CE9E, 28)

-- ── 草地 ─────────────────────────────────────────────
kit.box(root, 0, GROUND, W, H - GROUND, 0x8CC152, 0)
kit.box(root, 0, GROUND, W, 4, 0x6FA83A, 0)
-- 草叶：一排小竖条，越靠下越深，做出近深感
for i = 0, 11 do
    local x = i * 22 + (i % 2) * 6
    kit.box(root, x, GROUND - 5, 2, 6, 0x6FA83A, 1)
    kit.box(root, x + 5, GROUND - 3, 2, 4, 0x7EBB48, 1)
end

-- ── 洞口：外圈土堆 + 深坑 + 内侧暗边 ─────────────────
kit.box(root, W / 2 - 34, GROUND - 12, 68, 16, 0x9E7B5F, 8)     -- 土堆
kit.box(root, W / 2 - 26, GROUND - 8, 52, 11, 0x3B2418, 6)      -- 洞
kit.box(root, W / 2 - 24, GROUND - 7, 48, 4, 0x241209, 3)       -- 洞底更暗

-- ── 地鼠（先建，会被洞口前景压住下半部分） ───────────
local body = kit.box(root, 0, 0, 22, 20, 0x8D6E63, 9)
local belly = kit.box(root, 0, 0, 14, 11, 0xD7CCC8, 6)
local ear1 = kit.box(root, 0, 0, 7, 7, 0x6D4C41, 4)
local ear2 = kit.box(root, 0, 0, 7, 7, 0x6D4C41, 4)
local ear1i = kit.box(root, 0, 0, 3, 3, 0xB28E82, 2)
local ear2i = kit.box(root, 0, 0, 3, 3, 0xB28E82, 2)
local eye1 = kit.box(root, 0, 0, 3, 4, 0x212121, 2)
local eye2 = kit.box(root, 0, 0, 3, 4, 0x212121, 2)
local nose = kit.box(root, 0, 0, 5, 4, 0xE57373, 2)
local tooth1 = kit.box(root, 0, 0, 3, 4, 0xFFFFFF, 1)
local tooth2 = kit.box(root, 0, 0, 3, 4, 0xFFFFFF, 1)
-- 胡须
local w1 = kit.box(root, 0, 0, 5, 1, 0x5D4037, 0, 160)
local w2 = kit.box(root, 0, 0, 5, 1, 0x5D4037, 0, 160)

-- 洞口前景挡片（盖住地鼠下半身，做出"从洞里钻出"的效果）
kit.box(root, W / 2 - 26, GROUND - 2, 52, 8, 0x4A2C1A, 4)
kit.box(root, W / 2 - 26, GROUND - 2, 52, 2, 0x2E1A0E, 1, 200)

-- ── 锤子：金属头 + 木柄 + 高光 ───────────────────────
local hammer_head = kit.box(root, 0, 0, 18, 11, 0xB0BEC5, 3)
local hammer_hi = kit.box(root, 0, 0, 18, 3, 0xDCE6EB, 2, 190)
local hammer_grip = kit.box(root, 0, 0, 5, 16, 0x8D6E63, 2)
local hammer_sh = kit.shadow(root, 0, 0, 20, 40)

local function hammer_hide()
    lvgl.obj_set_pos(hammer_head, 0, -60)
    lvgl.obj_set_pos(hammer_hi, 0, -60)
    lvgl.obj_set_pos(hammer_grip, 0, -60)
    lvgl.obj_set_pos(hammer_sh, 0, -60)
end
local function hammer_at(hx, hy)
    lvgl.obj_set_pos(hammer_head, hx, hy)
    lvgl.obj_set_pos(hammer_hi, hx, hy)
    lvgl.obj_set_pos(hammer_grip, hx + 6, hy + 9)
    lvgl.obj_set_pos(hammer_sh, hx + 9, hy + 22)
end

local hud = kit.text(root, 8, 6, "得分 0   剩余 3", 0x0D47A1, "puhui", nil, nil, 0xFFFFFF)
local msg = kit.text(root, 8, 26, "", 0xC62828, "puhui", nil, nil, 0xFFFFFF)

-- ── 说明页 ───────────────────────────────────────────
local intro = kit.modal(root, W, H, W - 20, 132, 0xFFFFFF, 12)
kit.text(intro.panel, 12, 12, "敲地鼠", 0x1B3A4B, "puhui22")
kit.text(intro.panel, 12, 44, "地鼠探头时按 A 敲它\n敲空扣一条命\n探头时间越来越短", 0x44525E, "puhui")
kit.text(intro.panel, 12, 100, "松开 A 开始", 0x1565C0, "puhui")

while keys.game() do
    local k = kit.poll()
    if k == "L" then lvgl.obj_del(root) return end
    if k == "a" then break end
    delay.delay_ms(40)
end
lvgl.obj_del(intro.root)

-- 关键：等开始那一按松开。不等的话，松手抖动补出来的那个 'a'
-- 会在游戏第一帧被读到 —— 地鼠还没探头，直接判"敲空了"，一条命没了。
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

local function draw_gopher(y)
    if y > GROUND + 6 then
        -- 完全缩回洞里：整组移出可视区
        lvgl.obj_set_pos(body, -100, y)
        lvgl.obj_set_pos(belly, -100, y)
        lvgl.obj_set_pos(ear1, -100, y)
        lvgl.obj_set_pos(ear2, -100, y)
        lvgl.obj_set_pos(ear1i, -100, y)
        lvgl.obj_set_pos(ear2i, -100, y)
        lvgl.obj_set_pos(eye1, -100, y)
        lvgl.obj_set_pos(eye2, -100, y)
        lvgl.obj_set_pos(nose, -100, y)
        lvgl.obj_set_pos(tooth1, -100, y)
        lvgl.obj_set_pos(tooth2, -100, y)
        lvgl.obj_set_pos(w1, -100, y)
        lvgl.obj_set_pos(w2, -100, y)
        return
    end
    lvgl.obj_set_pos(body, GX, y)
    lvgl.obj_set_pos(belly, GX + 4, y + 9)
    lvgl.obj_set_pos(ear1, GX - 3, y - 1)
    lvgl.obj_set_pos(ear2, GX + 18, y - 1)
    lvgl.obj_set_pos(ear1i, GX - 1, y + 1)
    lvgl.obj_set_pos(ear2i, GX + 20, y + 1)
    lvgl.obj_set_pos(eye1, GX + 5, y + 5)
    lvgl.obj_set_pos(eye2, GX + 14, y + 5)
    lvgl.obj_set_pos(nose, GX + 8, y + 11)
    lvgl.obj_set_pos(tooth1, GX + 8, y + 15)
    lvgl.obj_set_pos(tooth2, GX + 12, y + 15)
    lvgl.obj_set_pos(w1, GX - 4, y + 13)
    lvgl.obj_set_pos(w2, GX + 21, y + 13)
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
    hammer_hide()
    kit.text_set(hud, "得分 0   剩余 3")
    kit.text_set(msg, "")

    while keys.game() do
        local k = kit.poll(55)
        if k == "L" then return false end

        if hammer_t > 0 then
            hammer_t = hammer_t - 1
            if hammer_t == 0 then hammer_hide() end
        end

        if k == "a" then
            if up then
                score = score + 1
                sound.play("score")
                up = false
                timer = 40
                window = math.max(12, window - 1)
                kit.text_set(msg, "打中了！")
                hammer_at(GX + 2, GROUND - 44)
                hammer_t = 5
                y = GROUND + 18
                draw_gopher(y)
            else
                lives = lives - 1
                sound.play("hit")
                kit.text_set(msg, "敲空了")
                hammer_at(GX + 2, GROUND - 6)
                hammer_t = 5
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
                timer = math.max(10, window - math.floor(frames / 300))
                y = GROUND - 16
            end
            draw_gopher(y)
        end

        kit.text_set(hud, "得分 " .. score .. "   剩余 " .. lives)
        delay.delay_ms(28)
    end
    return false
end

while keys.game() do
    if not run() then break end
    kit.ready(900)
end

lvgl.obj_del(root)
