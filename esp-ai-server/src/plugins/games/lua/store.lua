-- 应用商店：从服务器拉目录（游戏 / 软件 / 已装 三类），按需下载到本机
-- 操作：A=下一款 / B=上一款 / 短按 BOOT=下载或打开 / 长按 A=切换分类
--       长按 B=卸载（仅「已装」页）/ 长按 BOOT=退出
-- 说明：商店页（游戏 / 软件）只列【未安装】的条目；已装的全部收进「已装」页，
--       在「已装」页长按 B 卸载，卸载后会立刻回到该条目所在的商店页。
local lvgl = require("lvgl")
local keys = require("keys")
local delay = require("delay")
local storage = require("storage")
local json = require("json")

-- 老固件没有 net 模块：进商店直接提示，不要一路报错
local ok_net, net = pcall(require, "net")

local W = lvgl.disp_hor_res()
local H = lvgl.disp_ver_res()

local MARGIN = 12
local CONTENT_W = W - MARGIN * 2
local TOP = 43            -- 顶栏高度（与游戏菜单一致）

-- 卡片 112x112：封面 bin 就是按 112 烘的，缩放会糊，所以与游戏菜单同尺寸。
-- 名字一律画在封面【下面】，图上不写任何字（与游戏菜单同一套版式）。
local CARD_W, CARD_H = 112, 112
local CARD_STEP = CARD_W + 12
local CARD_RADIUS = 15
local CARD_X = (W - CARD_W) / 2
local ICON_BYTES = CARD_W * CARD_H * 3

-- 竖向布局（两套都已按真实字体行高核对，互不重叠）：
--   240x240：卡片 47~159 / 名字 161~181 / 副行 181~199 / 按钮 202~232
--   240x320：卡片 69~181 / 名字 185~211 / 副行 211~229 / 描述 233~251 / 按钮 272~302
local NARROW = (H < 300)
local CARD_Y = TOP + (NARROW and 4 or 26)
local CAP_Y = CARD_Y + CARD_H + (NARROW and 2 or 4)
local CAP_FONT = NARROW and "puhui" or "puhui22"
local CAP_H = NARROW and 20 or 26
local SUB_Y = CAP_Y + CAP_H
local DESC_Y = SUB_Y + 22
local BTN_H = 30
local BTN_Y = H - (NARROW and 38 or 48)

-- 分类：服务端只下发 category 字段，中文名在此固定映射
-- （改分类名只改这里；新增分类在 CATS 里追加一项即可）
-- 「已装」不是服务端分类，而是客户端聚合页：把已装条目从商店页收过来集中管理。
local CATS = {
    { key = "game",      name = "游戏" },
    { key = "app",       name = "软件" },
    { key = "installed", name = "已装" },
}
local INSTALLED_CAT = "installed"
local cur_cat = 1

-- 顶栏：标题 + 三段分类标签（右侧）。240 宽实测：
-- 三段比两段窄，2 字标签 36px 够用（"已装"）；标题 12~108，标签 112~228。
local TAB_W = (W >= 300) and 44 or 36
local TAB_GAP = 4
local TAB_X0 = W - MARGIN - (TAB_W * #CATS + TAB_GAP * (#CATS - 1))
local TAB_H = 26
local TAB_Y = 8
local UL_H = 2
local UL_Y = TAB_Y + TAB_H + 1

-- 主题色（与游戏菜单同一套，缺省回退深色薄荷青）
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
local C_WHITE  = 0xFFFFFF

-- 界面对象引用（统一在这里声明，build 里赋值，其它函数里直接用）
local root = nil
local cards, rings, caps = {}, {}, {}
local detail_sub, desc_lbl, btn_lbl, cat_uls, cat_lbls, empty_lbl

-- 状态
local items_data = {}     -- 服务端全量目录
local view = {}           -- 当前分类的条目（items_data 的元素引用）
local installed, preinstall = {}, {}
local sel = 1
local boot_msg = ""       -- 状态条临时文案（下载中/失败/已卸载）
local boot_err = false

-- ==================== 工具 ====================
-- 按「字符」截断（字节数不等于字数，中文 3 字节）
local function utf8_trunc(s, maxc)
    s = tostring(s or "")
    local i, n, cnt = 1, #s, 0
    while i <= n and cnt < maxc do
        local b = string.byte(s, i)
        local cl = (b < 0x80) and 1 or ((b < 0xE0) and 2 or ((b < 0xF0) and 3 or 4))
        i = i + cl
        cnt = cnt + 1
    end
    if maxc > 1 and cnt >= maxc and i <= n then
        return string.sub(s, 1, i - 1) .. "…"
    end
    return string.sub(s, 1, math.min(i - 1, n))
end

local function fmt_size(n)
    n = tonumber(n) or 0
    if n >= 1024 then return string.format("%.1fK", n / 1024) end
    return tostring(n) .. "B"
end

local function is_installed_cat()
    return CATS[cur_cat].key == INSTALLED_CAT
end

-- ==================== 本地安装状态 ====================
-- 条目目录：与 menu.lua 同规则（SD 卡优先，其次内置存储）
local GAME_DIR = "/sdcard/games"
do
    local ok, items = pcall(storage.listdir, GAME_DIR)
    if not (ok and items and #items > 0) then
        local ok2, items2 = pcall(storage.listdir, "/spiffs/games")
        if ok2 and items2 and #items2 > 0 then
            GAME_DIR = "/spiffs/games"
        end
    end
end
local INSTALLED_PATH = GAME_DIR .. "/installed.json"

local function save_installed()
    local list, pre = {}, {}
    for id in pairs(installed) do list[#list + 1] = id end
    for id in pairs(preinstall) do pre[#pre + 1] = id end
    table.sort(list)
    table.sort(pre)
    pcall(storage.write_file, INSTALLED_PATH,
          json.encode({ installed = list, pre = pre }))
end

local function load_installed()
    installed, preinstall = {}, {}
    local ok, txt = pcall(storage.read_file, INSTALLED_PATH)
    if ok and type(txt) == "string" and #txt > 0 then
        local okj, d = pcall(json.decode, txt)
        if okj and type(d) == "table" then
            for _, id in ipairs(d.installed or {}) do installed[id] = true end
            for _, id in ipairs(d.pre or {}) do preinstall[id] = true end
            return
        end
    end
    -- 没有 installed.json（首次进商店 / 从老固件升级上来）：按目录里现有脚本推断，
    -- 否则明明装着 18 个游戏，商店却显示一个都没装
    local okl, items = pcall(storage.listdir, GAME_DIR)
    if okl and items then
        for _, f in ipairs(items) do
            local n = f.name or ""
            if f.type == "file" and string.sub(n, -4) == ".lua" then
                local id = string.sub(n, 1, -5)
                if id ~= "menu" and id ~= "store" and id ~= "titles" then
                    installed[id] = true
                end
            end
        end
    end
end

-- 封面：文件存在且字节数正确才算（尺寸不符的老图跳过，避免花屏）
local function cover_path(id)
    local p = GAME_DIR .. "/cover_" .. id .. ".bin"
    local ok, st = pcall(storage.stat, p)
    if ok and type(st) == "table" and st.size == ICON_BYTES then
        return p
    end
    return nil
end

-- ==================== 目录 / 分类视图 ====================
local BASE = ok_net and net.base() or nil
local catalog_err = nil

local function load_catalog()
    if not ok_net then return "本机固件不支持下载" end
    if not BASE then return "未连接服务器" end
    local body = net.get(BASE .. "/api/v1/plugins/games/content/lua/store.json")
    if type(body) ~= "string" or #body == 0 then return "商店目录下载失败" end
    local okj, d = pcall(json.decode, body)
    if not okj or type(d) ~= "table" or type(d.items) ~= "table" then
        return "商店目录格式错误"
    end
    items_data = d.items
    -- 服务端声明的预装名单是权威来源（改服务端即可调整"不可卸载"的条目）
    preinstall = {}
    for _, id in ipairs(d.preinstalled or {}) do preinstall[id] = true end
    return nil
end

-- 按当前分类重建 view：
--   游戏 / 软件 → 只放【未安装】的条目（服务端顺序）
--   已装       → 全部已装条目（游戏+软件合并，服务端顺序），在这里卸载
-- keep_id 用来让选中框停在原来那款上（分类/排序变化时不跳走）。
local function rebuild_view(keep_id)
    local cat = CATS[cur_cat].key
    view = {}
    if cat == INSTALLED_CAT then
        for _, it in ipairs(items_data) do
            if installed[it.id] then view[#view + 1] = it end
        end
    else
        for _, it in ipairs(items_data) do
            if (it.category or "game") == cat and not installed[it.id] then
                view[#view + 1] = it
            end
        end
    end

    if keep_id then
        for i, it in ipairs(view) do
            if it.id == keep_id then sel = i break end
        end
    end
    if sel < 1 then sel = 1 end
    if sel > #view then sel = #view end
    if #view == 0 then sel = 1 end
end

-- ==================== 界面 ====================
local function build_card(i)
    local it = view[i]
    local is_inst = installed[it.id] and true or false
    local c = lvgl.obj(root)
    lvgl.obj_set_pos(c, CARD_X + (i - sel) * CARD_STEP, CARD_Y)
    lvgl.obj_set_size(c, CARD_W, CARD_H)
    lvgl.set_style_radius(c, CARD_RADIUS)
    lvgl.set_style_border_width(c, 0)
    cards[i] = c

    local cp = is_inst and cover_path(it.id) or nil
    local img = nil
    if cp and type(lvgl.img) == "function" then
        pcall(function() img = lvgl.img(c, cp, CARD_W, CARD_H) end)
        if img then lvgl.obj_set_pos(img, 0, 0) end
    end
    -- 未装（或已装但封面缺失）用 C_BORDER 实心底：
    -- 原来的 C_CARD 与页面底色几乎同色，卸载后卡片看着就是个"空块"
    -- （现场反馈"连图标都没有"）。这里必须和背景有明显色差。
    lvgl.set_style_bg_color(c, lvgl.color_hex(img and C_CARD or C_BORDER))
    lvgl.set_style_bg_opa(c, img and 0 or 255)

    if not img then
        -- 占位：大字首字，居卡片中上部
        local g = lvgl.label(c)
        lvgl.obj_set_pos(g, 0, 30)
        lvgl.obj_set_size(g, CARD_W, 40)
        lvgl.set_style_text_font(g, "puhui22")
        lvgl.set_style_text_align(g, 2)
        lvgl.set_style_bg_opa(g, 0)
        lvgl.set_style_text_color(g, lvgl.color_hex(is_inst and C_TEXT or C_DIM))
        lvgl.label_set_text(g, utf8_trunc(it.title or it.id, 1))
    end

    -- 名字画在卡片【外面的下方】，父对象是 root：
    -- 卡片会被封面铺满并裁圆角，放卡内会被裁掉
    local cap = lvgl.label(root)
    lvgl.obj_set_pos(cap, CARD_X + (i - sel) * CARD_STEP, CAP_Y)
    lvgl.obj_set_size(cap, CARD_W, CAP_H)
    lvgl.set_style_text_font(cap, CAP_FONT)
    lvgl.set_style_text_align(cap, 2)
    lvgl.set_style_bg_opa(cap, 0)
    lvgl.label_set_text(cap, utf8_trunc(it.title or it.id, 5))
    caps[i] = cap

    -- 选中描边单独一层（封面会盖住卡片自己的边框）
    local ring = lvgl.obj(c)
    lvgl.obj_set_pos(ring, 0, 0)
    lvgl.obj_set_size(ring, CARD_W, CARD_H)
    lvgl.set_style_bg_opa(ring, 0)
    lvgl.set_style_radius(ring, CARD_RADIUS)
    lvgl.set_style_border_width(ring, 0)
    rings[i] = ring
end

local function build_tabs()
    cat_lbls, cat_uls = {}, {}
    for i, c in ipairs(CATS) do
        local x = TAB_X0 + (i - 1) * (TAB_W + TAB_GAP)
        local l = lvgl.label(root)
        lvgl.obj_set_pos(l, x, TAB_Y)
        lvgl.obj_set_size(l, TAB_W, TAB_H)
        lvgl.set_style_text_font(l, "puhui")
        lvgl.set_style_text_align(l, 2)
        lvgl.set_style_bg_opa(l, 0)
        lvgl.label_set_text(l, c.name)
        cat_lbls[i] = l

        local u = lvgl.obj(root)
        lvgl.obj_set_pos(u, x + (TAB_W - 24) / 2, UL_Y)
        lvgl.obj_set_size(u, 24, UL_H)
        lvgl.set_style_radius(u, 1)
        lvgl.set_style_bg_color(u, lvgl.color_hex(C_ACCENT))
        lvgl.set_style_bg_opa(u, 0)
        lvgl.set_style_border_width(u, 0)
        cat_uls[i] = u
    end
end

local function apply_tabs()
    for i, l in ipairs(cat_lbls or {}) do
        local on = (i == cur_cat)
        lvgl.set_style_text_color(l, lvgl.color_hex(on and C_STRONG or C_DIM))
        local u = (cat_uls or {})[i]
        if u then lvgl.set_style_bg_opa(u, on and 255 or 0) end
    end
end

local function build()
    root = lvgl.obj(lvgl.scr_act())
    lvgl.obj_set_pos(root, 0, 0)
    lvgl.obj_set_size(root, W, H)
    lvgl.set_style_bg_color(root, lvgl.color_hex(C_BG))
    lvgl.set_style_bg_opa(root, 255)
    lvgl.set_style_radius(root, 0)
    lvgl.set_style_bg_color(lvgl.scr_act(), lvgl.color_hex(C_BG))
    lvgl.set_style_bg_opa(lvgl.scr_act(), 255)

    local t = lvgl.label(root)
    lvgl.obj_set_pos(t, MARGIN, 7)
    lvgl.obj_set_size(t, TAB_X0 - MARGIN - 4, 28)
    lvgl.label_set_text(t, "应用商店")
    lvgl.set_style_text_font(t, "puhui22")
    lvgl.set_style_text_color(t, lvgl.color_hex(C_STRONG))

    build_tabs()
    apply_tabs()

    local div = lvgl.obj(root)
    lvgl.obj_set_pos(div, MARGIN, TOP)
    lvgl.obj_set_size(div, CONTENT_W, 1)
    lvgl.set_style_bg_color(div, lvgl.color_hex(C_BORDER))
    lvgl.set_style_bg_opa(div, 255)
    lvgl.set_style_radius(div, 0)

    cards, rings, caps = {}, {}, {}

    print(string.format("STORE_VIEW cat=%s n=%d", CATS[cur_cat].key, #view))

    if #view == 0 then
        local msg
        if is_installed_cat() then
            msg = "还没有装任何内容\n长按 A 切换分类\n长按 BOOT 退出"
        elseif catalog_err then
            msg = catalog_err .. "\n长按 A 切换分类\n长按 BOOT 退出"
        elseif next(installed) then
            -- 商店页空 = 这一类全都装好了（已装的都收进「已装」页了）
            msg = "这一类都装好了\n长按 A 去「已装」\n长按 BOOT 退出"
        else
            msg = "还没有上架的" .. CATS[cur_cat].name ..
                  "\n长按 A 切换分类\n长按 BOOT 退出"
        end
        empty_lbl = lvgl.label(root)
        lvgl.obj_set_pos(empty_lbl, MARGIN, CARD_Y + 16)
        lvgl.obj_set_size(empty_lbl, CONTENT_W, 96)
        lvgl.set_style_text_font(empty_lbl, "puhui")
        lvgl.set_style_text_align(empty_lbl, 2)
        lvgl.set_style_text_color(empty_lbl, lvgl.color_hex(C_DIM))
        lvgl.label_set_text(empty_lbl, msg)
        return
    end

    for i = 1, #view do build_card(i) end

    detail_sub = lvgl.label(root)
    lvgl.obj_set_pos(detail_sub, MARGIN, SUB_Y)
    lvgl.obj_set_size(detail_sub, CONTENT_W, 18)
    lvgl.set_style_text_font(detail_sub, "puhui")
    lvgl.set_style_text_align(detail_sub, 2)
    lvgl.set_style_text_color(detail_sub, lvgl.color_hex(C_DIM))
    lvgl.label_set_text(detail_sub, "")

    if not NARROW then
        desc_lbl = lvgl.label(root)
        lvgl.obj_set_pos(desc_lbl, MARGIN, DESC_Y)
        lvgl.obj_set_size(desc_lbl, CONTENT_W, 20)
        lvgl.set_style_text_font(desc_lbl, "puhui")
        lvgl.set_style_text_align(desc_lbl, 2)
        lvgl.set_style_text_color(desc_lbl, lvgl.color_hex(C_TEXT))
        lvgl.label_set_text(desc_lbl, "")
    end

    -- 主操作条（胶囊）
    btn_lbl = lvgl.label(root)
    lvgl.obj_set_pos(btn_lbl, MARGIN, BTN_Y)
    lvgl.obj_set_size(btn_lbl, CONTENT_W, BTN_H)
    lvgl.set_style_radius(btn_lbl, BTN_H / 2)
    lvgl.set_style_text_font(btn_lbl, "puhui")
    lvgl.set_style_text_align(btn_lbl, 2)
    lvgl.set_style_bg_opa(btn_lbl, 255)
    lvgl.set_style_border_width(btn_lbl, 1)
    lvgl.set_style_pad_all(btn_lbl, 0)
    lvgl.label_set_text(btn_lbl, "")
end

local function apply_status()
    if not btn_lbl then return end
    local it = view[sel]
    if not it then return end
    local text, bg, fg, border
    if boot_err then
        text = (boot_msg ~= "" and boot_msg) or "下载失败，再按一次"
        bg, fg, border = C_DANGER, C_WHITE, C_DANGER
    elseif boot_msg ~= "" then
        text, bg, fg, border = boot_msg, C_SEL, C_ACCENT, C_ACCENT
    elseif is_installed_cat() then
        local verb = ((it.category or "game") == "app") and "打开" or "开始游戏"
        text, bg, fg, border = "BOOT " .. verb, C_SEL, C_ACCENT, C_ACCENT
    else
        text = "BOOT 下载 · " .. fmt_size(it.size)
        bg, fg, border = C_CARD, C_TEXT, C_BORDER
    end
    lvgl.set_style_bg_color(btn_lbl, lvgl.color_hex(bg))
    lvgl.set_style_border_color(btn_lbl, lvgl.color_hex(border))
    lvgl.set_style_text_color(btn_lbl, lvgl.color_hex(fg))
    lvgl.label_set_text(btn_lbl, text)
end

local function apply_detail()
    local it = view[sel]
    if not it then return end
    if detail_sub then
        -- 状态写进副行：商店页都是未装，已装页给出能否卸载，用户不用猜
        local state
        if is_installed_cat() then
            state = preinstall[it.id] and "预装·不可卸载" or "长按 B 卸载"
        else
            state = "未安装"
        end
        local tag = (it.tag and it.tag ~= "") and (it.tag .. " · ") or ""
        lvgl.label_set_text(detail_sub, tag .. fmt_size(it.size) .. " · " .. state)
    end
    if desc_lbl then
        -- 只放一行（240 宽 16px 字体约 13 字），超出截断，避免压到状态条
        lvgl.label_set_text(desc_lbl, utf8_trunc(it.desc or "", 13))
    end
end

local function refresh()
    for i = 1, #view do
        local c = cards[i]
        if c then
            local d = i - sel
            lvgl.obj_set_pos(c, CARD_X + d * CARD_STEP, CARD_Y)
            local cap = caps[i]
            if cap then lvgl.obj_set_pos(cap, CARD_X + d * CARD_STEP, CAP_Y) end
            local on = (d == 0)
            local has = installed[view[i].id]
            local r = rings[i]
            if r then
                lvgl.set_style_border_color(r, lvgl.color_hex(on and C_ACCENT or C_BORDER))
                lvgl.set_style_border_width(r, on and 2 or (has and 0 or 1))
            end
            -- 选中项名字用 accent 强调，和描边呼应
            if cap then
                lvgl.set_style_text_color(cap,
                    lvgl.color_hex(on and C_ACCENT or (has and C_TEXT or C_DIM)))
            end
        end
    end
    apply_tabs()
    apply_detail()
    apply_status()
end

local function rebuild(keep_id)
    if root then lvgl.obj_del(root) end
    root = nil
    -- 必须把所有指向旧对象的引用清掉：build 在「分类为空」时会提前 return，
    -- 这些变量还指着已经 delete 的对象，后面 set_style 会踩到已释放内存
    detail_sub, desc_lbl, btn_lbl = nil, nil, nil
    empty_lbl = nil
    cat_uls, cat_lbls = {}, {}
    cards, rings, caps = {}, {}, {}
    rebuild_view(keep_id)
    build()
    if #view > 0 then refresh() end
    delay.delay_ms(20)
end

-- ==================== 下载 / 卸载 ====================
local function install(item)
    if not ok_net or not BASE then
        boot_msg, boot_err = "未连接服务器", true
        return false
    end
    local files = item.files or {}
    for i = 1, #files do
        boot_err = false
        boot_msg = string.format("下载中 %d/%d…", i, #files)
        apply_status()
        delay.delay_ms(60)   -- 先把进度画出来，再进阻塞下载
        local url = BASE .. "/api/v1/plugins/games/content/lua/" .. files[i].name
        local ok = net.save(url, GAME_DIR .. "/" .. files[i].name)
        if not ok then
            boot_err, boot_msg = true, "下载失败，再按一次"
            return false
        end
    end
    installed[item.id] = true
    save_installed()
    boot_err, boot_msg = false, ""
    return true
end

local function uninstall(item)
    -- 按服务端清单删（脚本 + 封面 + 以后可能追加的附属文件）
    local files = item.files or {}
    for i = 1, #files do
        pcall(storage.remove, GAME_DIR .. "/" .. files[i].name)
    end
    -- 兜底：目录不可用/清单缺失时也要把主脚本和封面删掉
    pcall(storage.remove, GAME_DIR .. "/" .. tostring(item.id) .. ".lua")
    pcall(storage.remove, GAME_DIR .. "/cover_" .. tostring(item.id) .. ".bin")
    installed[item.id] = nil
    save_installed()
end

-- 长按 A：切换分类（两键设备上最省事的入口，长按 B 已被卸载占用）
local function switch_cat()
    cur_cat = cur_cat % #CATS + 1
    boot_msg, boot_err = "", false
    sel = 1
    print("STORE_CAT " .. CATS[cur_cat].key)
    rebuild()
    return true
end

-- 卸载后回到该条目所在的商店页（游戏→游戏、软件→软件），
-- 这样用户立刻能看到它"回到货架"，可以重新下载
local function back_to_shop_of(item)
    local cat = item.category or "game"
    for i, c in ipairs(CATS) do
        if c.key == cat then cur_cat = i break end
    end
end

-- ==================== 启动 ====================
load_installed()
catalog_err = load_catalog()
if catalog_err then
    -- 服务器不可达时也要能看本机已装内容：用已装 id 拼一个最小目录
    items_data = {}
    local ids = {}
    for id in pairs(installed) do ids[#ids + 1] = id end
    table.sort(ids)
    for _, id in ipairs(ids) do
        items_data[#items_data + 1] = {
            id = id, title = id, desc = "", tag = "", size = 0,
            category = "game", files = {},
        }
    end
end

-- 空分类时自动落到第一个有内容的分类，避免一进来就是空白页。
-- 「已装」是兜底页：只有商店两个分类都没东西了才落过去（否则一进来
-- 就是卸载列表，太像"文件夹"不像"商店"）。
do
    local function has_items(cat)
        if cat == INSTALLED_CAT then
            return next(installed) ~= nil
        end
        for _, it in ipairs(items_data) do
            if (it.category or "game") == cat and not installed[it.id] then return true end
        end
        return false
    end
    if not has_items(CATS[cur_cat].key) then
        for i, c in ipairs(CATS) do
            if has_items(c.key) then cur_cat = i break end
        end
    end
end

rebuild_view()
build()
if #view > 0 then refresh() end

delay.delay_ms(150)
while keys.poll() do end   -- 吃掉残留按键（同一次 BOOT 不应直接触发安装）

while keys.game() do
    local n = #view
    local k = keys.poll()

    if k == "a" then
        if n > 0 then
            sel = sel % n + 1
            boot_msg, boot_err = "", false
            refresh()
        end
        -- 继续按住 A 超过 800ms = 切换分类（必须放在切卡之后：
        -- 单击仍然立刻翻页，长按才升级成切分类，不需要额外按键）
        local t = 0
        while keys.down() and t < 800 do
            delay.delay_ms(20)
            t = t + 20
        end
        if t >= 800 then
            switch_cat()
        end
    elseif k == "b" then
        if n > 0 then
            sel = (sel - 2) % n + 1
            boot_msg, boot_err = "", false
            refresh()
            -- 继续按住 B 超过 800ms = 卸载（只在「已装」页，且非预装）
            local it = view[sel]
            if it and is_installed_cat() and installed[it.id] and not preinstall[it.id] then
                local t = 0
                while keys.down_b() and t < 800 do
                    delay.delay_ms(20)
                    t = t + 20
                end
                if t >= 800 then
                    boot_err = false
                    boot_msg = "正在卸载…"
                    apply_status()
                    delay.delay_ms(80)
                    uninstall(it)
                    print("STORE_UNINSTALL " .. it.id)
                    -- 卸载完成：回到它所在的商店页，让它以「未安装」重新出现在货架上
                    back_to_shop_of(it)
                    boot_msg, boot_err = "已卸载，可重新下载", false
                    sel = 1
                    rebuild(it.id)
                end
            end
        end
    elseif k == "s" and n > 0 then
        local it = view[sel]
        if it and installed[it.id] then
            -- 已装页：直接开跑（先把商店页删掉，把屏幕让给游戏）
            local path = GAME_DIR .. "/" .. it.id .. ".lua"
            if root then lvgl.obj_del(root) end
            root = nil
            print("GAMESTART " .. path)
            keys.set_in_game(true)
            local ok, e = pcall(dofile, path)
            keys.set_in_game(false)
            if not ok then
                print("GAMEERR " .. path .. " -> " .. tostring(e))
                -- 商店里不再只打串口：屏上给一句话，否则用户只看到"闪一下回到商店"
                local first = tostring(e):match("^[^\n]*") or tostring(e)
                local mod = first:match("module '([^']+)' not found")
                boot_err = true
                boot_msg = mod and ("缺少组件 " .. mod) or "游戏启动失败"
            end
            rebuild(it.id)   -- 玩完回商店，停在同一款上
        elseif it then
            if install(it) then
                -- 装完就从商店页消失（改由「已装」页管理）；选中框留在原位，
                -- 后面的条目顺位补上，符合"从货架上拿掉一张卡"的直觉
                boot_msg = "已安装 · 去「已装」页管理"
                rebuild()
            else
                apply_status()
            end
        end
    end

    delay.delay_ms(30)
end

if root then lvgl.obj_del(root) end

-- build: 20261127-1059-store-3tabs-installed-page
