-- 电子书阅读器（牛皮纸风格）
-- 由 books.lua 通过 _G.EBOOK_PATH / _G.EBOOK_TITLE 传入书籍
-- A=下一页（下） / B=上一页（上） / 短按 BOOT=返回书架
local lvgl = require("lvgl")
local keys = require("keys")
local delay = require("delay")
local storage = require("storage")

local W = lvgl.disp_hor_res()
local H = lvgl.disp_ver_res()

local path = _G.EBOOK_PATH
local title = _G.EBOOK_TITLE or "电子书"

local WIN = 4096           -- 每次读取的字节数
local CHARS_PER_LINE = 9   -- 22px 字体下一行约 9 个汉字（需要固件 font_puhui_22_4，旧固件请改回 12/7）
local LINES_PER_PAGE = 7

-- 牛皮纸配色
local C_BG = 0xDCC9A8
local C_INK = 0x3E2C1C
local C_LINE = 0xB89A6E
local C_TITLE = 0x7A5A38
local C_FOOT = 0x8A6B48

local function utf8_len(b)
    if b < 0x80 then return 1
    elseif b < 0xE0 then return 2
    elseif b < 0xF0 then return 3
    else return 4 end
end

-- 顶部标题最多显示 7 个字，避免和右上角页码挤在一起
local function utf8_trunc(s, maxc)
    local i, n, cnt = 1, #s, 0
    while i <= n and cnt < maxc do
        local cl = utf8_len(string.byte(s, i))
        i = i + cl
        cnt = cnt + 1
    end
    return string.sub(s, 1, i - 1)
end

-- 从 offset 开始排版一页
-- 返回: 文本, 下一页起始偏移, 是否已到文件末尾
local function build_page(offset)
    local ok, buf = pcall(storage.read_chunk, path, offset, WIN)
    if not ok or not buf then
        return "（读取失败）", offset, true
    end
    local n = #buf
    local i = 1
    -- 跳过页首空行
    while i <= n do
        local b = string.byte(buf, i)
        if b == 13 or b == 10 then i = i + 1 else break end
    end

    local out = {}
    local cur = {}
    local col, lc = 0, 0
    while i <= n do
        local b = string.byte(buf, i)
        local cl = utf8_len(b)
        if i + cl - 1 > n then break end  -- 半个字符，留给下一页
        local ch = string.sub(buf, i, i + cl - 1)
        if ch == "\r" then
            i = i + 1
        elseif ch == "\n" then
            i = i + 1
            out[#out + 1] = table.concat(cur)
            cur = {}
            col = 0
            lc = lc + 1
        else
            if col >= CHARS_PER_LINE then
                out[#out + 1] = table.concat(cur)
                cur = {}
                col = 0
                lc = lc + 1
                if lc >= LINES_PER_PAGE then break end
            end
            cur[#cur + 1] = ch
            col = col + 1
            i = i + cl
        end
        if lc >= LINES_PER_PAGE then break end
    end
    if lc < LINES_PER_PAGE and #cur > 0 then
        out[#out + 1] = table.concat(cur)
    end

    local text = table.concat(out, "\n")
    local eof = (i > n) and (n < WIN)
    return text, offset + i - 1, eof
end

-- ---------- 界面 ----------
local root = lvgl.obj(lvgl.scr_act())
lvgl.obj_set_pos(root, 0, 0)
lvgl.obj_set_size(root, W, H)
lvgl.set_style_bg_color(root, lvgl.color_hex(C_BG))
lvgl.set_style_bg_opa(root, 255)
lvgl.set_style_radius(root, 0)

local frame = lvgl.obj(root)
lvgl.obj_set_pos(frame, 4, 4)
lvgl.obj_set_size(frame, W - 8, H - 8)
lvgl.set_style_bg_opa(frame, 0)
lvgl.set_style_border_width(frame, 2)
lvgl.set_style_border_color(frame, lvgl.color_hex(C_LINE))
lvgl.set_style_radius(frame, 4)

local head = lvgl.label(root)
lvgl.obj_set_pos(head, 16, 8)
lvgl.obj_set_size(head, 116, 18)
lvgl.label_set_text(head, utf8_trunc(title, 7))
lvgl.set_style_text_font(head, "puhui")
lvgl.set_style_text_color(head, lvgl.color_hex(C_TITLE))

-- 页码放右上角，和底部按键提示分开
local pagelbl = lvgl.label(root)
lvgl.obj_set_pos(pagelbl, W - 104, 8)
lvgl.obj_set_size(pagelbl, 88, 18)
lvgl.set_style_text_align(pagelbl, 2)
lvgl.set_style_text_font(pagelbl, "puhui")
lvgl.set_style_text_color(pagelbl, lvgl.color_hex(C_TITLE))
lvgl.label_set_text(pagelbl, "第 1 页")

local div = lvgl.obj(root)
lvgl.obj_set_pos(div, 16, 30)
lvgl.obj_set_size(div, W - 32, 1)
lvgl.set_style_bg_color(div, lvgl.color_hex(C_LINE))
lvgl.set_style_bg_opa(div, 255)
lvgl.set_style_radius(div, 0)

local body = lvgl.label(root)
lvgl.obj_set_pos(body, 16, 36)
lvgl.obj_set_size(body, W - 32, 168)
lvgl.set_style_text_font(body, "puhui22")
lvgl.set_style_text_color(body, lvgl.color_hex(C_INK))

local foot_l = lvgl.label(root)
lvgl.obj_set_pos(foot_l, 16, H - 22)
lvgl.label_set_text(foot_l, "B 上一页    A 下一页")
lvgl.set_style_text_font(foot_l, "puhui")
lvgl.set_style_text_color(foot_l, lvgl.color_hex(C_FOOT))

-- ---------- 分页状态 ----------
local starts = { 1 }   -- 每页起始字节偏移
local idx = 1
local cur_next, cur_eof

-- ---------- 阅读进度（按书名记忆页码与偏移） ----------
local PROG = "/sdcard/ebook/progress.lua"
local book_name = _G.EBOOK_NAME or title

local function load_all_progress()
    local ok, t = pcall(dofile, PROG)
    if ok and type(t) == "table" then return t end
    return {}
end

local function save_progress()
    local all = load_all_progress()
    all[book_name] = { idx = idx, pages = starts }

    local parts = { "return {" }
    for name, v in pairs(all) do
        if type(v) == "table" and type(v.pages) == "table" and #v.pages > 0 then
            local safe = string.gsub(tostring(name), "[\\\"]", "\\%0")
            local nums = {}
            for i = 1, #v.pages do nums[i] = tostring(v.pages[i]) end
            parts[#parts + 1] = string.format('["%s"]={idx=%d,pages={%s}},',
                safe, math.max(1, v.idx or 1), table.concat(nums, ","))
        end
    end
    parts[#parts + 1] = "}\n"
    pcall(storage.write_file, PROG, table.concat(parts))
end

-- 恢复上次阅读位置
local saved = load_all_progress()[book_name]
if saved and type(saved.pages) == "table" and #saved.pages > 0 then
    starts = saved.pages
    idx = math.max(1, math.min(tonumber(saved.idx) or 1, #starts))
end

local function show()
    local text, nxt, eof = build_page(starts[idx])
    cur_next, cur_eof = nxt, eof
    if text == "" or text == "\n" then
        lvgl.label_set_text(body, "（全书完）")
    else
        lvgl.label_set_text(body, text)
    end
    lvgl.label_set_text(pagelbl, "第 " .. idx .. " 页")
end

show()

while keys.game() do
    local k = keys.poll()
    if k == "a" then
        -- 下一页
        if starts[idx + 1] == nil and cur_next and cur_next > starts[idx] and not cur_eof then
            starts[idx + 1] = cur_next
        end
        if starts[idx + 1] then
            idx = idx + 1
            show()
        end
    elseif k == "b" then
        -- 上一页
        if idx > 1 then
            idx = idx - 1
            show()
        end
    elseif k == "L" or k == "l" or k == "s" then
        break
    end
    delay.delay_ms(40)
end

save_progress()
lvgl.obj_del(root)
