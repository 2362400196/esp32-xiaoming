-- 游戏菜单：A=上一个 / B=下一个 / 短按 BOOT=开始 / 长按 BOOT=退出游戏模式
-- 版式与固件统一：12px 边距 / 216px 内容宽 / 44px 头部 / 46px 行 + 6px 行距 / 页脚 214。
-- 颜色取系统主题（旧固件没有 theme_color 时回退深色）。
local lvgl = require("lvgl")
local keys = require("keys")
local delay = require("delay")
local storage = require("storage")

local W = lvgl.disp_hor_res()
local H = lvgl.disp_ver_res()

local MARGIN = 12
local CONTENT_W = W - MARGIN * 2
local LIST_TOP = 52
local ROW_H = 46
local ROW_STEP = 52
local LIST_ROWS = 3

-- 主题色（缺省回退深色薄荷青）
local function tc(name, def)
    local ok, v = pcall(lvgl.theme_color, name)
    if ok and type(v) == "number" then return v end
    return def
end
local C_BG     = tc("bg",          0x0C1418)
local C_CARD   = tc("card",        0x141E23)
local C_SEL    = tc("card_sel",    0x11302E)
local C_BORDER = tc("border",      0x25343A)
local C_TEXT   = tc("text",        0xDCE7E9)
local C_STRONG = tc("text_strong", 0xFFFFFF)
local C_DIM    = tc("dim",         0x8A9EA3)
local C_ACCENT = tc("accent",      0x4FD1C5)
local C_DANGER = tc("danger",      0xFF6B6B)

-- 游戏目录：优先 SD 卡；卡里没有游戏时回退内置存储（无 SD 卡的设备
-- 由固件开机后从服务器把游戏同步到 /spiffs/games）
local GAME_DIR = "/sdcard/games"
do
    local ok, items = pcall(storage.listdir, GAME_DIR)
    local has_game = ok and items and #items > 0
    if not has_game then
        local ok2, items2 = pcall(storage.listdir, "/spiffs/games")
        if ok2 and items2 and #items2 > 0 then
            GAME_DIR = "/spiffs/games"
        end
    end
end

local function list_games()
    local names = {}
    local ok, items = pcall(storage.listdir, GAME_DIR)
    if ok and items then
        for _, f in ipairs(items) do
            local n = f.name or ""
            if f.type == "file" and n ~= "menu.lua" and n ~= "titles.lua"
                and string.sub(n, -4) == ".lua" then
                names[#names + 1] = string.sub(n, 1, -5)
            end
        end
    end
    table.sort(names)
    return names
end

local games = list_games()
local sel = 1

-- 文件名 -> 中文游戏名
local TITLES = {
    flappy = "像素小鸟",
    timing = "节奏点击",
    reaction = "反应速度",
    dino = "像素恐龙",
    stack = "叠叠乐",
    catch = "接礼物",
    snake = "转弯蛇",
    jump = "跳一跳",
    fishing = "像素钓鱼",
    hoop = "单键投篮",
    shooter = "像素射击",
    balance = "平衡球",
    whack = "敲地鼠",
    memory = "记忆闪烁",
    plane = "飞机大战",
    gomoku = "五子棋",
    birds = "愤怒的小鸟",
    xiangqi = "中国象棋",
}

-- 服务端安装时写入的中文名映射（用户上传的游戏 + 内置），缺省则忽略
local ok_t, extra = pcall(dofile, GAME_DIR .. "/titles.lua")
if ok_t and type(extra) == "table" then
    for k, v in pairs(extra) do
        TITLES[k] = v
    end
end

local function title_of(name)
    return TITLES[name] or name
end

-- 标题最多 12 个字，超出省略（16px 字体 192px 可用宽）
local function utf8_trunc(s, maxc)
    local i, n, cnt = 1, #s, 0
    while i <= n and cnt < maxc do
        local b = string.byte(s, i)
        local cl = (b < 0x80) and 1 or ((b < 0xE0) and 2 or ((b < 0xF0) and 3 or 4))
        i = i + cl
        cnt = cnt + 1
    end
    if cnt >= maxc and i <= n then return string.sub(s, 1, i - 1) .. "…" end
    return s
end

local function set_sel_style(row, on)
    lvgl.set_style_bg_color(row, lvgl.color_hex(on and C_SEL or C_CARD))
    lvgl.set_style_border_color(row, lvgl.color_hex(on and C_ACCENT or C_BORDER))
    lvgl.set_style_border_width(row, on and 2 or 1)
end

local function build()
    local root = lvgl.obj(lvgl.scr_act())
    lvgl.obj_set_pos(root, 0, 0)
    lvgl.obj_set_size(root, W, H)
    lvgl.set_style_bg_color(root, lvgl.color_hex(C_BG))
    lvgl.set_style_bg_opa(root, 255)
    lvgl.set_style_radius(root, 0)
    -- 同时把屏幕底色刷成同一底色，避免启动瞬间透出主界面
    lvgl.set_style_bg_color(lvgl.scr_act(), lvgl.color_hex(C_BG))
    lvgl.set_style_bg_opa(lvgl.scr_act(), 255)

    -- 头部：22px 标题 + 右侧 16px 数量；1px 分隔线
    local title = lvgl.label(root)
    lvgl.obj_set_pos(title, MARGIN, 7)
    lvgl.obj_set_size(title, 120, 28)
    lvgl.label_set_text(title, "游戏")
    lvgl.set_style_text_font(title, "puhui22")
    lvgl.set_style_text_color(title, lvgl.color_hex(C_STRONG))

    local count = lvgl.label(root)
    lvgl.obj_set_pos(count, W - MARGIN - 78, 12)
    lvgl.obj_set_size(count, 78, 20)
    lvgl.label_set_text(count, (#games > 0) and (#games .. " 款") or "空")
    lvgl.set_style_text_font(count, "puhui")
    lvgl.set_style_text_color(count, lvgl.color_hex(C_DIM))
    lvgl.set_style_text_align(count, 2)

    local div = lvgl.obj(root)
    lvgl.obj_set_pos(div, MARGIN, 43)
    lvgl.obj_set_size(div, CONTENT_W, 1)
    lvgl.set_style_bg_color(div, lvgl.color_hex(C_BORDER))
    lvgl.set_style_bg_opa(div, 255)
    lvgl.set_style_radius(div, 0)

    -- 页脚
    local foot = lvgl.label(root)
    lvgl.obj_set_pos(foot, MARGIN, 214)
    lvgl.obj_set_size(foot, CONTENT_W, 20)
    lvgl.label_set_text(foot, "A/B 选择 · BOOT 开始 · 长按返回")
    lvgl.set_style_text_font(foot, "puhui")
    lvgl.set_style_text_color(foot, lvgl.color_hex(C_DIM))

    local rows, items, bars = {}, {}, {}
    if #games == 0 then
        local e = lvgl.label(root)
        lvgl.obj_set_pos(e, MARGIN, 104)
        lvgl.obj_set_size(e, CONTENT_W, 60)
        lvgl.label_set_text(e, "暂无游戏\n请确认 SD 卡或等待同步")
        lvgl.set_style_text_font(e, "puhui")
        lvgl.set_style_text_color(e, lvgl.color_hex(C_DIM))
        lvgl.set_style_text_align(e, 2)
    else
        for i = 1, LIST_ROWS do
            local r = lvgl.obj(root)
            lvgl.obj_set_pos(r, MARGIN, LIST_TOP + (i - 1) * ROW_STEP)
            lvgl.obj_set_size(r, CONTENT_W, ROW_H)
            lvgl.set_style_bg_opa(r, 255)
            lvgl.set_style_radius(r, 12)
            lvgl.set_style_border_width(r, 1)
            rows[i] = r

            -- 左侧焦点条：选中时点亮，和固件列表同一语言
            local bar = lvgl.obj(r)
            lvgl.obj_set_pos(bar, 0, 13)
            lvgl.obj_set_size(bar, 3, 20)
            lvgl.set_style_bg_color(bar, lvgl.color_hex(C_ACCENT))
            lvgl.set_style_bg_opa(bar, 0)
            lvgl.set_style_radius(bar, 2)
            bars[i] = bar

            local l = lvgl.label(r)
            lvgl.obj_set_pos(l, 14, 13)
            lvgl.obj_set_size(l, CONTENT_W - 28, 20)
            lvgl.set_style_text_font(l, "puhui")
            items[i] = l
        end
    end
    return root, rows, items, bars
end

local root, rows, items, bars

local function refresh()
    local offset = 0
    if sel > LIST_ROWS then offset = sel - LIST_ROWS end
    for i = 1, #items do
        local idx = i + offset
        local name = games[idx]
        local l = items[i]
        if name then
            local on = (idx == sel)
            set_sel_style(rows[i], on)
            lvgl.set_style_bg_opa(bars[i], on and 255 or 0)
            lvgl.label_set_text(l, utf8_trunc(title_of(name), 12))
            lvgl.set_style_text_color(l, lvgl.color_hex(on and C_STRONG or C_TEXT))
        else
            lvgl.label_set_text(l, "")
            lvgl.set_style_bg_opa(bars[i], 0)
            set_sel_style(rows[i], false)
        end
    end
end

root, rows, items, bars = build()
refresh()

-- 进入菜单瞬间吃掉残留按键（同一次 BOOT 不应直接开始游戏）
delay.delay_ms(150)
while keys.poll() do end

while keys.game() do
    if not root then
        root, rows, items, bars = build()
    end
    refresh()
    local k = keys.poll()
    if k == "a" and #games > 0 then
        -- A：下一个
        sel = sel % #games + 1
    elseif k == "b" and #games > 0 then
        -- B：上一个
        sel = (sel - 2) % #games + 1
    elseif k == "s" and #games > 0 then
        -- 短按 BOOT：开始选中的游戏
        local path = GAME_DIR .. "/" .. games[sel] .. ".lua"
        lvgl.obj_del(root)
        root, rows, items, bars = nil, nil, nil, nil
        print("GAMESTART " .. path)
        keys.set_in_game(true)
        local ok, err = pcall(dofile, path)
        keys.set_in_game(false)
        if not ok then
            -- 输出到串口，便于排查具体是哪个文件、哪一行出错
            print("GAMEERR " .. path .. " -> " .. tostring(err))
            local panel = lvgl.obj(lvgl.scr_act())
            lvgl.obj_set_pos(panel, 0, 0)
            lvgl.obj_set_size(panel, W, H)
            lvgl.set_style_bg_color(panel, lvgl.color_hex(C_BG))
            lvgl.set_style_bg_opa(panel, 255)
            lvgl.set_style_radius(panel, 0)

            local t = lvgl.label(panel)
            lvgl.obj_set_pos(t, MARGIN, 7)
            lvgl.obj_set_size(t, CONTENT_W, 28)
            lvgl.label_set_text(t, "游戏出错")
            lvgl.set_style_text_font(t, "puhui22")
            lvgl.set_style_text_color(t, lvgl.color_hex(C_DANGER))

            local e = lvgl.label(panel)
            lvgl.obj_set_pos(e, MARGIN, 52)
            lvgl.obj_set_size(e, CONTENT_W, 140)
            lvgl.label_set_text(e, tostring(err))
            lvgl.set_style_text_font(e, "puhui")
            lvgl.set_style_text_color(e, lvgl.color_hex(C_TEXT))

            local h = lvgl.label(panel)
            lvgl.obj_set_pos(h, MARGIN, 214)
            lvgl.obj_set_size(h, CONTENT_W, 20)
            lvgl.label_set_text(h, "按任意键返回菜单")
            lvgl.set_style_text_font(h, "puhui")
            lvgl.set_style_text_color(h, lvgl.color_hex(C_DIM))

            while keys.game() do
                if keys.poll() then break end
                delay.delay_ms(50)
            end
            lvgl.obj_del(panel)
        end
    end
    delay.delay_ms(40)
end

if root then lvgl.obj_del(root) end
