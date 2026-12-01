-- 跳一跳：按住 A 蓄力，松开跳到下一个平台
-- 版式：夜空渐变 + 远山剪影 + 星点；平台有草皮/土壤分层和草叶；角色带脚下投影
local lvgl = require("lvgl")
local keys = require("keys")
local sound = require("sound")
local delay = require("delay")
local system = require("system")
local kit = require("gamekit")

local W = lvgl.disp_hor_res()
local H = lvgl.disp_ver_res()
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
lvgl.set_style_bg_color(root, lvgl.color_hex(0x0E1B2E))
lvgl.set_style_bg_opa(root, 255)
lvgl.set_style_radius(root, 0)
lvgl.set_style_pad_all(root, 0)

-- ── 背景：竖向渐变的夜空 ──────────────────────────────
kit.grad(root, 0, 0, W, GROUND, 0x0A1524, 0x33506E, 14)

-- 星星：只在天空上半部，靠 seed 固定，不会每帧乱跳
local stars = kit.dots(root, 26, 4, W - 6, 8, 110, 0xDFE9F5, 1, 190, 8891)

-- 远山：两层剪影，用大圆角块叠出起伏，比三角形更软
do
    local back = kit.box(root, -30, GROUND - 74, W + 60, 90, 0x22344B, 90)
    local front = kit.box(root, -60, GROUND - 52, W + 120, 80, 0x1A2A3C, 80)
    -- 山顶一点点月光描边
    kit.box(root, 18, GROUND - 66, 52, 3, 0x3D5875, 2, 120)
    kit.box(root, 150, GROUND - 48, 60, 3, 0x3D5875, 2, 90)
    local _ = { back, front }
end

-- 月亮
kit.box(root, W - 62, 30, 26, 26, 0xF4EFD5, 13, 235)
kit.box(root, W - 68, 26, 20, 20, 0x0A1524, 10, 255)   -- 咬出月牙
kit.box(root, W - 58, 34, 6, 6, 0xFFFDF0, 3, 120)      -- 一点点辉光

-- ── HUD ───────────────────────────────────────────────
local hud = kit.text(root, 10, 7, "步数 0", 0xFFD166, "puhui", nil, nil, 0x000000)

-- ── 平台：草皮 / 土壤分层 + 草叶 + 边缘阴影 ─────────
-- 每个平台 7 个对象。跑远了的平台必须回收，否则对象无限增长会拖慢帧率。
local function make_platform(x, w)
    local o = {}
    o.grass = kit.box(root, x, GROUND, w, 9, 0x4FA85A, 3)
    o.grass_hi = kit.box(root, x + 2, GROUND + 1, math.max(2, w - 4), 3, 0x86D98C, 2, 140)
    o.soil = kit.box(root, x, GROUND + 9, w, H - GROUND - 9, 0x6A4A30, 0)
    o.soil_dk = kit.box(root, x, GROUND + 9, w, 3, 0x4A3320, 0)      -- 草土交界的暗缝
    o.stone1 = kit.box(root, x + 7, GROUND + 18, 5, 4, 0x543A25, 1, 210)
    o.stone2 = kit.box(root, x + math.max(9, w - 15), GROUND + 26, 6, 4, 0x543A25, 1, 210)
    -- 草叶：三根小竖条，平台宽时多一根
    o.leaf = kit.box(root, x + math.floor(w * 0.28), GROUND - 4, 2, 5, 0x63C06C, 1)
    return o
end

local plat_pairs = {}   -- 与 plats 同下标，回收时一起删

local function free_platform(o)
    lvgl.obj_del(o.grass)
    lvgl.obj_del(o.grass_hi)
    lvgl.obj_del(o.soil)
    lvgl.obj_del(o.soil_dk)
    lvgl.obj_del(o.stone1)
    lvgl.obj_del(o.stone2)
    lvgl.obj_del(o.leaf)
end

-- 蓄力条（默认藏起来）
local bar_bg = kit.box(root, 40, H - 34, 160, 9, 0x22384F, 4, 220)
local bar_fill = kit.box(root, 42, H - 32, 0, 5, 0x35E0A1, 3)
local bar_tip = kit.box(root, 40, H - 46, 160, 1, 0x33506E, 0, 0)
lvgl.obj_set_pos(bar_bg, -400, 0)
lvgl.obj_set_pos(bar_fill, -400, 0)

-- 角色：站立 / 跳跃两帧 + 脚下投影
local guy_a, GW, GH = kit.sprite(root, GUY_STAND, 0xF2C9A0)
local guy_b = kit.sprite(root, GUY_JUMP, 0xF2C9A0)
local guy_sh = kit.shadow(root, 0, 0, GW + 10, 70)
lvgl.obj_set_pos(guy_a, -100, 0)
lvgl.obj_set_pos(guy_b, -100, 0)
lvgl.obj_set_pos(guy_sh, -100, 0)

-- ── 玩法说明 ─────────────────────────────────────────
local intro = kit.modal(root, W, H, W - 24, 140, 0x14243A, 12)
local it = kit.text(intro.panel, 12, 12, "跳一跳", 0xFFFFFF, "puhui22", nil, nil, 0x000000)
local id = kit.text(intro.panel, 12, 42, "按住 A 蓄力，松开起跳\n蓄力越久跳得越远\n掉下去就结束", 0xC6D8EA, "puhui")
local ib = kit.text(intro.panel, 12, 106, "松开 A 开始", 0x35E0A1, "puhui", nil, nil, 0x000000)

while keys.game() do
    local k = kit.poll()
    if k == "L" then
        lvgl.obj_del(root)
        return
    end
    if k == "a" then break end
    delay.delay_ms(40)
end
lvgl.obj_del(intro.root)

-- 关键：等玩家把开始那一按松开，否则进游戏立刻进入蓄力
kit.ready(900)

-- ── 结束弹层 ─────────────────────────────────────────
local function game_over(info)
    sound.play("over")
    local m = kit.modal(root, W, H, W - 36, 126, 0x101A22, 10)
    kit.text(m.panel, 12, 12, "掉下去了", 0xFF8A8A, "puhui22", nil, nil, 0x000000)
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

local function run()
    -- 清掉上一局的平台
    for i = 1, #plat_pairs do free_platform(plat_pairs[i]) end
    plat_pairs = {}
    local plats = {}

    local score = 0
    local px = 80
    local py = 0
    local cam = 0
    local dead = false
    local jumping = false
    local jt = 0
    local jt_total = 24
    local jx0, jx1 = 0, 0
    local charging = false
    local charge_start = 0

    local function add_platform(x, w)
        plats[#plats + 1] = { x = x, w = w }
        plat_pairs[#plat_pairs + 1] = make_platform(x, w)
    end

    add_platform(40, 90)
    local last = plats[#plats]
    add_platform(last.x + last.w + 70, 60)
    last = plats[#plats]
    add_platform(last.x + last.w + 80, 70)
    last = plats[#plats]
    add_platform(last.x + last.w + 75, 55)

    local function layout()
        for i = 1, #plats do
            local p, o = plats[i], plat_pairs[i]
            local sx = math.floor(p.x - cam)
            local w = p.w
            -- 整块屏外的直接挪走，别在屏幕边缘反复重排
            if sx + w < -20 or sx > W + 20 then
                lvgl.obj_set_pos(o.grass, -400, GROUND)
                lvgl.obj_set_pos(o.grass_hi, -400, GROUND)
                lvgl.obj_set_pos(o.soil, -400, GROUND)
                lvgl.obj_set_pos(o.soil_dk, -400, GROUND)
                lvgl.obj_set_pos(o.stone1, -400, GROUND)
                lvgl.obj_set_pos(o.stone2, -400, GROUND)
                lvgl.obj_set_pos(o.leaf, -400, GROUND)
            else
                lvgl.obj_set_pos(o.grass, sx, GROUND)
                lvgl.obj_set_size(o.grass, w, 9)
                lvgl.obj_set_pos(o.grass_hi, sx + 2, GROUND + 1)
                lvgl.obj_set_size(o.grass_hi, math.max(2, w - 4), 3)
                lvgl.obj_set_pos(o.soil, sx, GROUND + 9)
                lvgl.obj_set_size(o.soil, w, H - GROUND - 9)
                lvgl.obj_set_pos(o.soil_dk, sx, GROUND + 9)
                lvgl.obj_set_size(o.soil_dk, w, 3)
                lvgl.obj_set_pos(o.stone1, sx + 7, GROUND + 18)
                lvgl.obj_set_pos(o.stone2, sx + math.max(9, w - 15), GROUND + 26)
                lvgl.obj_set_pos(o.leaf, sx + math.floor(w * 0.28), GROUND - 4)
            end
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
        -- 投影：跳得越高越小越淡（这里只改宽度，够用）
        local shrink = math.max(6, math.floor((GW + 10) * (1 - py / 160)))
        lvgl.obj_set_pos(guy_sh, math.floor(sx + GW / 2 - shrink / 2), GROUND - 3)
        lvgl.obj_set_size(guy_sh, shrink, 5)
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
        -- 回收：镜头左后方 80px 以外的平台删掉（对象不回收会越跑越卡）
        while #plats > 2 and plats[1].x + plats[1].w < cam - 80 do
            free_platform(plat_pairs[1])
            table.remove(plat_pairs, 1)
            table.remove(plats, 1)
        end
    end

    layout()
    draw_guy()

    while keys.game() do
        local k = kit.poll(50)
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
                    kit.text_set(hud, "步数 " .. score)
                    ensure_ahead()
                else
                    dead = true
                end
            end
        else
            local down = kit.down()
            if down and not charging then
                charging = true
                charge_start = system.millis()
                lvgl.obj_set_pos(bar_bg, 40, H - 34)
                lvgl.obj_set_pos(bar_fill, 42, H - 32)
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
                sound.play("jump")
                lvgl.obj_set_pos(bar_bg, -400, 0)
                lvgl.obj_set_pos(bar_fill, -400, 0)
            end

            if charging then
                local held = system.millis() - charge_start
                local power = held / 1000
                if power > 1 then power = 1 end
                lvgl.obj_set_size(bar_fill, math.floor(158 * power), 5)
                -- 蓄满时换成暖色，提示"可以松手了"
                if power >= 1 then
                    lvgl.set_style_bg_color(bar_fill, lvgl.color_hex(0xFFD166))
                else
                    lvgl.set_style_bg_color(bar_fill, lvgl.color_hex(0x35E0A1))
                end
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
    kit.ready(900)     -- 重开一局：同样等松手，避免"按 A 重开"直接进入蓄力
end

lvgl.obj_del(root)
