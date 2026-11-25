-- 飞机大战：A/B 左右移动，自动射击，时间越久火力越强、敌机越密
local lvgl = require("lvgl")
local keys = require("keys")
local sound = require("sound")
local delay = require("delay")

local W = lvgl.disp_hor_res()
local H = lvgl.disp_ver_res()
local PY = H - 40

local root = lvgl.obj(lvgl.scr_act())
lvgl.obj_set_pos(root, 0, 0)
lvgl.obj_set_size(root, W, H)
lvgl.set_style_bg_color(root, lvgl.color_hex(0x0B1B2B))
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

-- 星空
for i = 1, 9 do
    rect(root, (i * 41) % (W - 4), (i * 53) % (H - 60), 2, 2, 0x546E7A)
end

-- 我方战机（机身 / 机翼 / 机头 / 座舱 / 尾翼）
local pbody = rect(root, 0, 0, 18, 10, 0x42A5F5)
local pwing = rect(root, 0, 0, 30, 4, 0x1E88E5)
local pnose = rect(root, 0, 0, 6, 6, 0x90CAF9)
local pcock = rect(root, 0, 0, 6, 5, 0xB3E5FC)
local ptail = rect(root, 0, 0, 10, 4, 0x1565C0)

-- 子弹（自动发射，必要时多发）
local bullets = {}
for i = 1, 12 do
    bullets[i] = { obj = rect(root, 0, -20, 4, 9, 0xFFF176), x = 0, y = -20, on = false }
end

-- 敌机
local enemies = {}
for i = 1, 6 do
    enemies[i] = {
        body = rect(root, 0, -40, 14, 8, 0xEF5350),
        wing = rect(root, 0, -40, 22, 4, 0xC62828),
        cock = rect(root, 0, -40, 5, 4, 0xFFCDD2),
        x = -40, y = -40, on = false,
    }
end

local hud = text(root, 8, 6, "得分 0  剩余 3  火力 1", 0xECEFF1)
local msg = text(root, 8, 26, "", 0xFFD54F)

-- 玩法说明
local intro = rect(root, 6, 46, W - 12, 124, 0xFFFFFF)
local it = text(intro, 10, 10, "飞机大战\nA/B 键左右移动\n子弹自动发射\n越玩火力越强、敌机越密", 0x1B3A4B)
lvgl.obj_set_size(it, W - 40, 78)
text(intro, 10, 96, "按 A 开始 / 短按 BOOT 返回", 0x1565C0)

while keys.game() do
    local k = keys.poll()
    if k == "L" then lvgl.obj_del(root) return end
    if k == "a" then break end
    delay.delay_ms(40)
end
lvgl.obj_del(intro)

local function hide_enemy(e)
    e.on = false
    e.y = -40
    lvgl.obj_set_pos(e.body, 0, -40)
    lvgl.obj_set_pos(e.wing, 0, -40)
    lvgl.obj_set_pos(e.cock, 0, -40)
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
    local score, lives = 0, 3
    local px = W / 2 - 15
    local fire_cd = 10
    local spawn_cd = 40
    local frames = 0

    while keys.game() do
        local k = keys.poll()
        if k == "L" then return false end

        frames = frames + 1
        -- 每 10 秒提升一级，最多 6 级
        local lv = math.min(6, math.floor(frames / 330) + 1)

        -- A/B 左右移动
        if keys.down() then px = px - 3.2 end
        if keys.down_b() then px = px + 3.2 end
        if px < 6 then px = 6 end
        if px > W - 36 then px = W - 36 end
        local pxi = math.floor(px)
        lvgl.obj_set_pos(pbody, pxi, PY)
        lvgl.obj_set_pos(pwing, pxi - 6, PY + 4)
        lvgl.obj_set_pos(pnose, pxi + 12, PY + 2)
        lvgl.obj_set_pos(pcock, pxi + 6, PY + 2)
        lvgl.obj_set_pos(ptail, pxi + 4, PY + 10)

        -- 自动射击：等级越高射得越快、弹数越多
        fire_cd = fire_cd - 1
        if fire_cd <= 0 then
            local shots = 1 + math.floor((lv - 1) / 2)
            local n = 0
            for i = 1, #bullets do
                if not bullets[i].on and n < shots then
                    local b = bullets[i]
                    b.on = true
                    b.y = PY - 10
                    if shots == 1 then
                        b.x = pxi + 13
                    elseif shots == 2 then
                        b.x = pxi + (n == 0 and 6 or 20)
                    else
                        b.x = pxi + (n == 0 and 2 or (n == 1 and 13 or 24))
                    end
                    n = n + 1
                end
            end
            fire_cd = math.max(11, 30 - lv * 3)
        end

        -- 子弹上移
        for i = 1, #bullets do
            local b = bullets[i]
            if b.on then
                b.y = b.y - 9
                if b.y < -12 then
                    b.on = false
                    b.y = -20
                end
                lvgl.obj_set_pos(b.obj, b.x, b.y)
            else
                lvgl.obj_set_pos(b.obj, 0, -20)
            end
        end

        -- 敌机生成：等级越高越密
        spawn_cd = spawn_cd - 1
        if spawn_cd <= 0 then
            local born = 0
            local want = (lv >= 4) and 2 or 1
            for i = 1, #enemies do
                if not enemies[i].on and born < want then
                    local e = enemies[i]
                    e.on = true
                    e.x = math.random(12, W - 40)
                    e.y = -16
                    born = born + 1
                end
                if born >= want then break end
            end
            spawn_cd = math.max(16, 54 - lv * 6)
        end

        -- 敌机下落
        local espeed = 2.0 + lv * 0.35
        for i = 1, #enemies do
            local e = enemies[i]
            if e.on then
                e.y = e.y + espeed
                local ex = math.floor(e.x)
                local ey = math.floor(e.y)
                lvgl.obj_set_pos(e.body, ex + 4, ey)
                lvgl.obj_set_pos(e.wing, ex, ey + 5)
                lvgl.obj_set_pos(e.cock, ex + 8, ey + 2)

                for j = 1, #bullets do
                    local b = bullets[j]
                    if b.on and b.x + 4 > ex and b.x < ex + 22
                        and b.y < ey + 9 and b.y + 9 > ey then
                        b.on = false
                        b.y = -20
                        hide_enemy(e)
                        score = score + 1
                        sound.play("score")
                    end
                end

                if e.on and ey + 9 > PY and ey < PY + 14
                    and ex + 20 > pxi and ex < pxi + 28 then
                    hide_enemy(e)
                    lives = lives - 1
                    sound.play("hit")
                    lvgl.label_set_text(msg, "被撞了！")
                end

                if e.on and e.y > H then
                    hide_enemy(e)
                end
            end
        end

        local fire_lv = 1 + math.floor((lv - 1) / 2)
        lvgl.label_set_text(hud, "得分 " .. score .. "  剩余 " .. lives .. "  火力 " .. fire_lv)

        if lives <= 0 then
            return game_over("得分 " .. score)
        end

        delay.delay_ms(26)
    end
    return false
end

while keys.game() do
    if not run() then break end
end

lvgl.obj_del(root)
