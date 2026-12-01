-- 游戏菜单：左右切换卡片（A=右/下一个，B=左/上一个，短按 BOOT=开始，长按 BOOT=退出）
-- 选中卡片固定居中，其余卡片向两侧排开；颜色取系统主题（旧固件没有 theme_color 时回退深色）。
local lvgl = require("lvgl")
local keys = require("keys")
local delay = require("delay")
local storage = require("storage")

local W = lvgl.disp_hor_res()
local H = lvgl.disp_ver_res()

local MARGIN = 12
local CONTENT_W = W - MARGIN * 2

-- 卡片：112x112 封面，间距 12，选中卡片固定居中，左右各留 64 给邻卡。
-- 名字一律画在封面【下面】，图上一个字都不放：任何主题、任何封面都不会
-- 出现"字压在图上看不清"的问题，也和商店页保持同一套版式。
local CARD_W = 112
local CARD_H = 112
local CARD_STEP = CARD_W + 12
-- 「图 + 间隙 + 标题」作为一个整体（BLOCK_H）按整屏垂直居中。
-- 早先只让卡片在 43~H 这段里居中，视觉上偏低 21px（现场反馈"太靠下"）。
-- 240 屏：卡片 51~163 / 标题 168~188；320 屏：卡片 91~203 / 标题 208~228
local CAP_H = 20
local CAP_GAP = 5
local BLOCK_H = CARD_H + CAP_GAP + CAP_H
local LIST_TOP = 43
local CARD_Y = math.floor((H - BLOCK_H) / 2)
if CARD_Y < LIST_TOP + 4 then CARD_Y = LIST_TOP + 4 end
local CAP_Y = CARD_Y + CARD_H + CAP_GAP
local CARD_X = (W - CARD_W) / 2
local CARD_RADIUS = 15
-- 封面文件字节数：w*h*2(RGB565) + w*h(A8)，大小不符视为坏图（老尺寸封面）
local ICON_BYTES = CARD_W * CARD_H * 3
-- 旧固件没有 lvgl.img 绑定时该值为 false，卡片回退纯文字
local HAVE_IMG = type(lvgl.img) == "function"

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

-- 让 require 在两个游戏目录里都能找到公共模块（gamekit.lua 等）。
-- 固件只把「当前运行脚本所在目录」塞进 package.path，而菜单是用 dofile
-- 拉起游戏的；一旦游戏和菜单分处 SD / 内置存储，目录就会错位，
-- require 报 "module 'gamekit' not found" 加一长串 no file。
pcall(function()
    package.path = "/sdcard/games/?.lua;/spiffs/games/?.lua;" .. package.path
end)

-- 把 Lua 的多行错误压成一句人话再上屏。
-- require 失败时 tostring(err) 会把所有搜索路径逐行列出来（十几行），
-- 直接塞进 240x240 的标签里就是用户说的"一串报错"，根本看不出是什么事。
local function explain_error(err)
    local first = tostring(err):match("^[^\n]*") or tostring(err)
    local mod = first:match("module '([^']+)' not found")
    if mod then
        return "缺少脚本组件：" .. mod ..
               "\n设备会后台自动补下载，\n请回主界面稍后重试。"
    end
    -- 去掉 "/sdcard/games/xxx.lua:12: " 这类前缀，只留原因
    first = first:gsub("^.*/games/", ""):gsub("^%s+", "")
    if #first > 100 then first = first:sub(1, 100) .. "…" end
    return first
end

local function list_games()
    local names = {}
    local ok, items = pcall(storage.listdir, GAME_DIR)
    if ok and items then
        for _, f in ipairs(items) do
            local n = f.name or ""
            if f.type == "file" and n ~= "menu.lua" and n ~= "titles.lua"
                and n ~= "store.lua" and n ~= "gamekit.lua"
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

-- 卡片宽 104px，16px 字体最多放 6 个汉字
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

-- 封面存在且字节数正确才用；尺寸对不上（老版本封面）就当没有，避免读成花屏
local function icon_path(name)
    local p = GAME_DIR .. "/cover_" .. name .. ".bin"
    local ok, st = pcall(storage.stat, p)
    if ok and type(st) == "table" and st.size == ICON_BYTES then
        return p
    end
    return nil
end

-- 卡片对象表：cards 卡片本体 / items 标题 / rings 选中描边 / has_img 是否有封面
local root, cards, items, rings, has_img = nil, {}, {}, {}, {}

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

    cards, items, rings, has_img = {}, {}, {}, {}
    if #games == 0 then
        local e = lvgl.label(root)
        lvgl.obj_set_pos(e, MARGIN, 104)
        lvgl.obj_set_size(e, CONTENT_W, 60)
        lvgl.label_set_text(e, "暂无游戏\n请确认 SD 卡或等待同步")
        lvgl.set_style_text_font(e, "puhui")
        lvgl.set_style_text_color(e, lvgl.color_hex(C_DIM))
        lvgl.set_style_text_align(e, 2)
    else
        for i = 1, #games do
            local c = lvgl.obj(root)
            lvgl.obj_set_pos(c, CARD_X + (i - sel) * CARD_STEP, CARD_Y)
            lvgl.obj_set_size(c, CARD_W, CARD_H)
            lvgl.set_style_radius(c, CARD_RADIUS)
            lvgl.set_style_border_width(c, 0)
            cards[i] = c

            -- 封面加载失败（文件没同步到/尺寸不对）时走纯文字卡
            local ip = HAVE_IMG and icon_path(games[i]) or nil
            local img = nil
            if ip then
                pcall(function()
                    img = lvgl.img(c, ip, CARD_W, CARD_H)
                end)
                if img then
                    -- 铺满整格：图上不再留任何内边距或底框
                    lvgl.obj_set_pos(img, 0, 0)
                end
            end
            has_img[i] = (img ~= nil)
            -- 有封面就彻底不要卡片底色，避免圆角处漏出一圈「内衬」
            lvgl.set_style_bg_opa(c, img and 0 or 255)

            -- 没有封面时卡片里放一个首字占位，别留一个纯色空块
            if not img then
                local ph = lvgl.label(c)
                lvgl.obj_set_pos(ph, 0, 36)
                lvgl.obj_set_size(ph, CARD_W, 40)
                lvgl.set_style_text_font(ph, "puhui22")
                lvgl.set_style_text_align(ph, 2)
                lvgl.set_style_text_color(ph, lvgl.color_hex(C_DIM))
                lvgl.set_style_bg_opa(ph, 0)
                lvgl.label_set_text(ph, utf8_trunc(title_of(games[i]), 1))
            end

            -- 标题画在卡片【外面的下方】（不再压在图上），随卡片一起左右平移。
            -- 父对象是 root 而不是卡片：卡片会被封面图铺满并裁圆角，
            -- 放卡内会被裁掉/被图盖住。
            local l = lvgl.label(root)
            lvgl.obj_set_pos(l, CARD_X + (i - sel) * CARD_STEP, CAP_Y)
            lvgl.obj_set_size(l, CARD_W, CAP_H)
            lvgl.set_style_text_font(l, "puhui")
            lvgl.set_style_text_align(l, 2)
            lvgl.set_style_bg_opa(l, 0)
            items[i] = l

            -- 选中描边单独一层、画在图片上面（图片铺满后卡片的边框会被盖住）
            local ring = lvgl.obj(c)
            lvgl.obj_set_pos(ring, 0, 0)
            lvgl.obj_set_size(ring, CARD_W, CARD_H)
            lvgl.set_style_bg_opa(ring, 0)
            lvgl.set_style_radius(ring, CARD_RADIUS)
            lvgl.set_style_border_width(ring, 0)
            rings[i] = ring
        end
    end
    return root, cards, items
end

-- 只更新"可能出现在屏幕上"的卡片（选中卡 + 左右各 2 张缓冲）。
-- 原来每帧对全部 19 张卡片 set_pos + 改 4 个样式 + set_text，即使那张卡在
-- 屏幕外也照样走一遍属性解析和 invalidate，Lua 解释器下一次要几十毫秒，
-- 表现就是左右切换明显卡顿。屏外的一律挪到屏幕左侧外，且只挪一次。
local shown, last_txt = {}, {}

local function refresh()
    for i = 1, #items do
        local d = i - sel
        local c = cards[i]
        if d >= -2 and d <= 2 then
            shown[i] = true
            local l = items[i]
            local on = (d == 0)
            -- 选中卡片固定居中，整排卡片随选中项左右平移
            lvgl.obj_set_pos(c, CARD_X + d * CARD_STEP, CARD_Y)
            -- 有封面的卡片不画底框（图自己带圆角），只给选中项描边
            lvgl.set_style_bg_color(c, lvgl.color_hex(on and C_SEL or C_CARD))
            lvgl.set_style_bg_opa(c, has_img[i] and 0 or 255)
            local r = rings[i]
            if r then
                lvgl.set_style_border_color(r, lvgl.color_hex(on and C_ACCENT or C_BORDER))
                lvgl.set_style_border_width(r, on and 2 or (has_img[i] and 0 or 1))
            end
            -- 文本没变就不要 set_text：每次 set_text 都会重新排版并让整个 label 失效
            local txt = utf8_trunc(title_of(games[i]), 5)
            if last_txt[i] ~= txt then
                lvgl.label_set_text(l, txt)
                last_txt[i] = txt
            end
            -- 标题在图下方，用的是普通页面底色：直接跟主题文字色即可。
            -- 选中项用 accent 强调，和选中描边呼应。
            lvgl.obj_set_pos(l, CARD_X + d * CARD_STEP, CAP_Y)
            lvgl.set_style_text_color(l, lvgl.color_hex(on and C_ACCENT or C_TEXT))
        elseif shown[i] ~= false then
            -- 移出屏幕左侧并记住，之后不再重复移动（标题一起挪，否则会留在原地）
            shown[i] = false
            lvgl.obj_set_pos(c, -CARD_W * 3, CARD_Y)
            if items[i] then lvgl.obj_set_pos(items[i], -CARD_W * 3, CAP_Y) end
        end
    end
end

root, cards, items = build()
refresh()
-- 诊断：确认 Lua 侧拿到的屏幕尺寸和卡片落点。板型配置高度与实际屏不一致时，
-- 卡片会算到屏幕外面贴着底边（串口里看这一行就能判断）
print(string.format("MENU_LAYOUT W=%d H=%d CARD_Y=%d CARD_H=%d games=%d",
    W, H, CARD_Y, CARD_H, #games))

-- 进入菜单瞬间吃掉残留按键（同一次 BOOT 不应直接开始游戏）
delay.delay_ms(150)
while keys.poll() do end

-- 已画出的选中项：只有它变了才重绘，静止时完全不碰 LVGL
local drawn_sel = sel
while keys.game() do
    if not root then
        root, cards, items = build()
        sel = 1            -- 从游戏回到菜单时默认选第一个
        shown, last_txt = {}, {}
        drawn_sel = -1     -- 强制重画一次
    end
    local k = keys.poll()
    if k == "a" and #games > 0 then
        -- A：右 / 下一个
        sel = sel % #games + 1
    elseif k == "b" and #games > 0 then
        -- B：左 / 上一个
        sel = (sel - 2) % #games + 1
    elseif k == "s" and #games > 0 then
        -- 短按 BOOT：开始选中的游戏
        local path = GAME_DIR .. "/" .. games[sel] .. ".lua"
        lvgl.obj_del(root)
        root, cards, items = nil, nil, nil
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
            lvgl.label_set_text(e, explain_error(err))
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
    if root and drawn_sel ~= sel then
        refresh()
        drawn_sel = sel
    end
    delay.delay_ms(40)
end

if root then lvgl.obj_del(root) end

-- build: 20261127-0945-names-below-icon
