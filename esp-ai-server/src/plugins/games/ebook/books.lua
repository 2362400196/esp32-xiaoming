-- 电子书书架：列出 /sdcard/books 下的 .txt
-- A=上一个 / B=下一个 / 短按 BOOT=打开 / 长按 BOOT=退出
-- 版式与固件统一：12px 边距 / 216px 内容宽 / 44px 头部 / 46px 行 + 6px 行距 / 页脚 214。
-- 颜色取系统主题（旧固件没有 theme_color 时回退深色）。
local lvgl = require("lvgl")
local keys = require("keys")
local delay = require("delay")
local storage = require("storage")

local W = lvgl.disp_hor_res()
local H = lvgl.disp_ver_res()

local BOOK_DIR = "/sdcard/books"
local READER = "/sdcard/ebook/reader.lua"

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

local function list_books()
    local names = {}
    local ok, items = pcall(storage.listdir, BOOK_DIR)
    if ok and items then
        for _, f in ipairs(items) do
            local n = f.name or ""
            if f.type == "file" and string.lower(string.sub(n, -4)) == ".txt" then
                names[#names + 1] = n
            end
        end
    end
    table.sort(names)
    return names
end

local books = list_books()
local sel = 1
local root, rows, items, bars = nil, nil, nil, nil

-- 最多 12 个字，超出省略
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
    local r = lvgl.obj(lvgl.scr_act())
    lvgl.obj_set_pos(r, 0, 0)
    lvgl.obj_set_size(r, W, H)
    lvgl.set_style_bg_color(r, lvgl.color_hex(C_BG))
    lvgl.set_style_bg_opa(r, 255)
    lvgl.set_style_radius(r, 0)
    lvgl.set_style_bg_color(lvgl.scr_act(), lvgl.color_hex(C_BG))
    lvgl.set_style_bg_opa(lvgl.scr_act(), 255)

    -- 头部：22px 标题 + 右侧数量；1px 分隔线
    local title = lvgl.label(r)
    lvgl.obj_set_pos(title, MARGIN, 7)
    lvgl.obj_set_size(title, 120, 28)
    lvgl.label_set_text(title, "书架")
    lvgl.set_style_text_font(title, "puhui22")
    lvgl.set_style_text_color(title, lvgl.color_hex(C_STRONG))

    local count = lvgl.label(r)
    lvgl.obj_set_pos(count, W - MARGIN - 78, 12)
    lvgl.obj_set_size(count, 78, 20)
    lvgl.label_set_text(count, (#books > 0) and (#books .. " 本") or "空")
    lvgl.set_style_text_font(count, "puhui")
    lvgl.set_style_text_color(count, lvgl.color_hex(C_DIM))
    lvgl.set_style_text_align(count, 2)

    local div = lvgl.obj(r)
    lvgl.obj_set_pos(div, MARGIN, 43)
    lvgl.obj_set_size(div, CONTENT_W, 1)
    lvgl.set_style_bg_color(div, lvgl.color_hex(C_BORDER))
    lvgl.set_style_bg_opa(div, 255)
    lvgl.set_style_radius(div, 0)

    -- 页脚
    local foot = lvgl.label(r)
    lvgl.obj_set_pos(foot, MARGIN, 214)
    lvgl.obj_set_size(foot, CONTENT_W, 20)
    lvgl.label_set_text(foot, "A/B 选择 · BOOT 打开 · 长按返回")
    lvgl.set_style_text_font(foot, "puhui")
    lvgl.set_style_text_color(foot, lvgl.color_hex(C_DIM))

    local rlist, llist, bars = {}, {}, {}
    if #books == 0 then
        local e = lvgl.label(r)
        lvgl.obj_set_pos(e, MARGIN, 104)
        lvgl.obj_set_size(e, CONTENT_W, 60)
        lvgl.label_set_text(e, "书架是空的\n把 .txt 放到 /sdcard/books")
        lvgl.set_style_text_font(e, "puhui")
        lvgl.set_style_text_color(e, lvgl.color_hex(C_DANGER))
        lvgl.set_style_text_align(e, 2)
    else
        for i = 1, LIST_ROWS do
            local row = lvgl.obj(r)
            lvgl.obj_set_pos(row, MARGIN, LIST_TOP + (i - 1) * ROW_STEP)
            lvgl.obj_set_size(row, CONTENT_W, ROW_H)
            lvgl.set_style_bg_opa(row, 255)
            lvgl.set_style_radius(row, 12)
            lvgl.set_style_border_width(row, 1)
            rlist[i] = row

            -- 左侧焦点条：选中时点亮
            local bar = lvgl.obj(row)
            lvgl.obj_set_pos(bar, 0, 13)
            lvgl.obj_set_size(bar, 3, 20)
            lvgl.set_style_bg_color(bar, lvgl.color_hex(C_ACCENT))
            lvgl.set_style_bg_opa(bar, 0)
            lvgl.set_style_radius(bar, 2)
            bars[i] = bar

            local l = lvgl.label(row)
            lvgl.obj_set_pos(l, 14, 13)
            lvgl.obj_set_size(l, CONTENT_W - 28, 20)
            lvgl.set_style_text_font(l, "puhui")
            llist[i] = l
        end
    end
    return r, rlist, llist, bars
end

local function refresh()
    local offset = 0
    if sel > LIST_ROWS then offset = sel - LIST_ROWS end
    for i = 1, #items do
        local idx = i + offset
        local name = books[idx]
        local l = items[i]
        if name then
            local on = (idx == sel)
            set_sel_style(rows[i], on)
            lvgl.set_style_bg_opa(bars[i], on and 255 or 0)
            lvgl.label_set_text(l, utf8_trunc(string.sub(name, 1, -5), 12))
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

-- 吃掉进入书架瞬间的残留按键
delay.delay_ms(150)
while keys.poll() do end

while keys.game() do
    if not root then
        root, rows, items, bars = build()
    end
    refresh()
    local k = keys.poll()
    if k == "a" and #books > 0 then
        -- A：下一个
        sel = sel % #books + 1
    elseif k == "b" and #books > 0 then
        -- B：上一个
        sel = (sel - 2) % #books + 1
    elseif k == "s" and #books > 0 then
        local fname = books[sel]
        lvgl.obj_del(root)
        root, rows, items, bars = nil, nil, nil, nil
        _G.EBOOK_PATH = BOOK_DIR .. "/" .. fname
        _G.EBOOK_TITLE = string.sub(fname, 1, -5)
        _G.EBOOK_NAME = fname
        print("EBOOKOPEN " .. _G.EBOOK_PATH)
        keys.set_in_game(true)
        local ok, err = pcall(dofile, READER)
        keys.set_in_game(false)
        while keys.poll() do end
        if not ok then
            print("EBOOKERR " .. tostring(err))
        end
    end
    delay.delay_ms(40)
end

if root then lvgl.obj_del(root) end
