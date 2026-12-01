-- 像素射击：A/B 左右移动，自动开火，一波比一波多、越打越快
local lvgl = require("lvgl")
local keys = require("keys")
local sound = require("sound")
local delay = require("delay")
local kit = require("gamekit")

local W = lvgl.disp_hor_res()
local H = lvgl.disp_ver_res()
local FLOOR = H - 22

local root = lvgl.obj(lvgl.scr_act())
lvgl.obj_set_pos(root, 0, 0)
lvgl.obj_set_size(root, W, H)
lvgl.set_style_bg_color(root, lvgl.color_hex(0x101A2B))
lvgl.set_style_bg_opa(root, 255)
lvgl.set_style_radius(root, 0)
lvgl.set_style_pad_all(root, 0)

-- 夜空：上方近黑、贴地一点紫，加两层星点
kit.grad(root, 0, 0, W, FLOOR, 0x070C16, 0x1B2340, 12)
kit.box(root, -40, 40, 200, 110, 0x2A3155, 60, 20)      -- 远处星云
kit.dots(root, 20, 4, W - 6, 8, FLOOR - 30, 0x8A93C4, 1, 140, 6611)
kit.dots(root, 6, 8, W - 10, 10, FLOOR - 60, 0xE8ECFF, 2, 190, 8822)

local function rect(p, x, y, w, h, color, radius)
    return kit.box(p, x, y, w, h, color, radius or 0)
end

local function text(p, x, y, s, color)
    return kit.text(p, x, y, s, color, "puhui")
end

-- 地面
rect(root, 0, FLOOR, W, H - FLOOR, 0x263238)
rect(root, 0, FLOOR, W, 2, 0x4DD0E1)

-- 炮台（车身 / 炮管 / 舱盖）
local tank_body = rect(root, 0, FLOOR - 14, 22, 10, 0x4DD0E1, 3)
local tank_hi = kit.box(root, 0, FLOOR - 13, 22, 3, 0x9BE9F2, 2, 160)
local tank_barrel = rect(root, 8, FLOOR - 25, 6, 9, 0x26C6DA, 2)
local tank_tip = kit.box(root, 0, 0, 8, 4, 0x1AC7DB, 2)
local tank_top = rect(root, 5, FLOOR - 17, 12, 4, 0x00838F, 2)
local tank_track = rect(root, 0, FLOOR - 4, 22, 4, 0x1F2A30, 2)
local wheels = {}
for i = 1, 4 do
    wheels[i] = kit.box(root, 0, 0, 4, 4, 0x3D4C54, 2)
end

-- 子弹
local bullets = {}
for i = 1, 8 do
    bullets[i] = { obj = rect(root, 0, -20, 4, 8, 0xFFEB3B), x = 0, y = -20, on = false }
end

-- 外星人：最多 5 行 × 4 列
local ROWS, COLS = 5, 4
local aliens = {}
for r = 0, ROWS - 1 do
    for c = 0, COLS - 1 do
        local x = 14 + c * 54
        local y = 46 + r * 30
        aliens[#aliens + 1] = {
            body = rect(root, x, y, 18, 12, 0xB39DDB, 6),
            eye1 = rect(root, x + 3, y + 3, 4, 4, 0xFFFFFF, 2),
            eye2 = rect(root, x + 11, y + 3, 4, 4, 0xFFFFFF, 2),
            pupil1 = rect(root, x + 4, y + 4, 2, 2, 0x311B92, 1),
            pupil2 = rect(root, x + 12, y + 4, 2, 2, 0x311B92, 1),
            horn1 = rect(root, x + 1, y - 3, 2, 4, 0x7E57C2, 1),
            horn2 = rect(root, x + 15, y - 3, 2, 4, 0x7E57C2, 1),
            ox = x, oy = y, row = r, alive = true,
        }
    end
end

local hud = text(root, 8, 6, "得分 0  第 1 波", 0xECEFF1)
local msg = text(root, 8, 26, "", 0xFFD54F)

-- 玩法说明
local intro = rect(root, 6, 46, W - 12, 122, 0xFFFFFF)
local it = text(intro, 10, 10, "像素射击\nA/B 键左右移动\n子弹自动发射\n每波敌人更多、速度更快", 0x1B3A4B)
lvgl.obj_set_size(it, W - 40, 76)
text(intro, 10, 94, "按 A 开始 / 短按 BOOT 返回", 0x1565C0)

while keys.game() do
    local k = keys.poll()
    if k == "L" then lvgl.obj_del(root) return end
    if k == "a" then break end
    delay.delay_ms(40)
end
lvgl.obj_del(intro)

-- 等开始那一按松开：A 是"左移"，按着进来坦克会一开局就往左飘
kit.ready(900)

local function hide_alien(a)
    a.alive = false
    lvgl.obj_set_pos(a.body, 0, -30)
    lvgl.obj_set_pos(a.eye1, 0, -30)
    lvgl.obj_set_pos(a.eye2, 0, -30)
    lvgl.obj_set_pos(a.pupil1, 0, -30)
    lvgl.obj_set_pos(a.pupil2, 0, -30)
    lvgl.obj_set_pos(a.horn1, 0, -30)
    lvgl.obj_set_pos(a.horn2, 0, -30)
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
    local score = 0
    local cx = 10
    local gx, gy = 0, 0
    local gdir = 1
    local wave = 1
    local fire_cd = 12
    local frames = 0

    local function start_wave(w)
        gx, gy = 0, 0
        gdir = 1
        local rows = math.min(ROWS, 1 + w)
        for i = 1, #aliens do
            local a = aliens[i]
            if a.row < rows then
                a.alive = true
            else
                hide_alien(a)
            end
        end
    end
    start_wave(wave)

    while keys.game() do
        local k = kit.poll(0)     -- 左右移动靠 down() 读电平
        if k == "L" then return false end

        frames = frames + 1

        -- A/B 左右移动
        if keys.down() then cx = cx - 3.0 end
        if keys.down_b() then cx = cx + 3.0 end
        if cx < 6 then cx = 6 end
        if cx > W - 28 then cx = W - 28 end
        local tx = math.floor(cx)
        lvgl.obj_set_pos(tank_body, tx, FLOOR - 14)
        lvgl.obj_set_pos(tank_hi, tx, FLOOR - 13)
        lvgl.obj_set_pos(tank_barrel, tx + 8, FLOOR - 25)
        lvgl.obj_set_pos(tank_tip, tx + 7, FLOOR - 26)
        lvgl.obj_set_pos(tank_top, tx + 5, FLOOR - 17)
        lvgl.obj_set_pos(tank_track, tx, FLOOR - 4)
        for wi = 1, 4 do
            lvgl.obj_set_pos(wheels[wi], tx + (wi - 1) * 5 + 1, FLOOR - 3)
        end

        -- 自动开火：波数越高越快，第 4 波起双发
        fire_cd = fire_cd - 1
        if fire_cd <= 0 then
            local want = (wave >= 4) and 2 or 1
            local n = 0
            for i = 1, #bullets do
                if not bullets[i].on and n < want then
                    local b = bullets[i]
                    b.on = true
                    b.x = math.floor(cx) + (n == 0 and 9 or 15)
                    b.y = FLOOR - 30
                    n = n + 1
                end
            end
            fire_cd = math.max(9, 30 - wave * 3)
        end

        -- 子弹
        for i = 1, #bullets do
            local b = bullets[i]
            if b.on then
                b.y = b.y - 8
                if b.y < -10 then
                    b.on = false
                    b.y = -20
                end
                lvgl.obj_set_pos(b.obj, b.x, b.y)
            else
                lvgl.obj_set_pos(b.obj, 0, -20)
            end
        end

        -- 敌人整体左右 + 下沉
        local gspeed = math.min(2.8, 0.7 + wave * 0.22)
        gx = gx + gdir * gspeed
        if gx > 14 then gx = 14; gdir = -1; gy = gy + 9 end
        if gx < -14 then gx = -14; gdir = 1; gy = gy + 9 end

        local alive_count = 0
        for i = 1, #aliens do
            local a = aliens[i]
            if a.alive then
                alive_count = alive_count + 1
                local ax = math.floor(a.ox + gx)
                local ay = math.floor(a.oy + gy)
                lvgl.obj_set_pos(a.body, ax, ay)
                lvgl.obj_set_pos(a.eye1, ax + 3, ay + 3)
                lvgl.obj_set_pos(a.eye2, ax + 11, ay + 3)
                lvgl.obj_set_pos(a.pupil1, ax + 4, ay + 4)
                lvgl.obj_set_pos(a.pupil2, ax + 12, ay + 4)
                lvgl.obj_set_pos(a.horn1, ax + 1, ay - 3)
                lvgl.obj_set_pos(a.horn2, ax + 15, ay - 3)

                for j = 1, #bullets do
                    local b = bullets[j]
                    if b.on and b.x + 4 > ax and b.x < ax + 18
                        and b.y < ay + 12 and b.y + 8 > ay then
                        b.on = false
                        b.y = -20
                        hide_alien(a)
                        score = score + 1
                        sound.play("score")
                    end
                end

                if ay + 12 > FLOOR - 30 then
                    return game_over("得分 " .. score .. "  第 " .. wave .. " 波")
                end
            end
        end

        -- 清完一波：下一波更多更快
        if alive_count == 0 then
            wave = wave + 1
            start_wave(wave)
            lvgl.label_set_text(msg, "第 " .. wave .. " 波！")
        end

        lvgl.label_set_text(hud, "得分 " .. score .. "  第 " .. wave .. " 波")
        delay.delay_ms(28)
    end
    return false
end

while keys.game() do
    if not run() then break end
    kit.ready(900)
end

lvgl.obj_del(root)
