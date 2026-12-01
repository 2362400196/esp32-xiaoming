-- 中国象棋：你执红先行，AI 执黑
-- 短按 A/B：按当前方向移动（默认上下，长按 B 切换成左右）
-- 长按 A 0.6 秒：选中己方棋子 / 再次长按 A 放下棋子
-- 短按 BOOT：返回菜单

local lvgl = require("lvgl")
local keys = require("keys")
local delay = require("delay")
local system = require("system")
local sound = require("sound")
local kit = require("gamekit")

local W = lvgl.disp_hor_res()
local H = lvgl.disp_ver_res()

-- AI 随机种子：让每局的开局选择不完全一致
math.randomseed(system.millis())

local X0, Y0, STEP = 36, 28, 21
local COLS, ROWS = 9, 10

local NAMES = {
    [1] = { k = "帅", a = "仕", e = "相", h = "马", r = "车", c = "炮", p = "兵" },
    [2] = { k = "将", a = "士", e = "象", h = "马", r = "车", c = "炮", p = "卒" },
}
local VALUE = { k = 10000, r = 900, c = 450, h = 400, e = 200, a = 200, p = 100 }

-- ---------- 棋盘背景 ----------
local root = lvgl.obj(lvgl.scr_act())
lvgl.obj_set_pos(root, 0, 0)
lvgl.obj_set_size(root, W, H)
lvgl.set_style_bg_color(root, lvgl.color_hex(0x14202A))
lvgl.set_style_bg_opa(root, 255)
lvgl.set_style_radius(root, 0)
lvgl.set_style_border_width(root, 0)

local board_bg = lvgl.obj(root)
lvgl.obj_set_pos(board_bg, X0 - 10, Y0 - 10)
lvgl.obj_set_size(board_bg, (COLS - 1) * STEP + 20, (ROWS - 1) * STEP + 20)
lvgl.set_style_bg_color(board_bg, lvgl.color_hex(0xE8C99B))
lvgl.set_style_bg_opa(board_bg, 255)
lvgl.set_style_radius(board_bg, 6)
lvgl.set_style_border_width(board_bg, 2)
lvgl.set_style_border_color(board_bg, lvgl.color_hex(0x8A6A3C))

local function hline(x, y, w)
    local o = lvgl.obj(root)
    lvgl.obj_set_pos(o, x, y)
    lvgl.obj_set_size(o, w, 1)
    lvgl.set_style_bg_color(o, lvgl.color_hex(0x7A5A33))
    lvgl.set_style_bg_opa(o, 255)
    lvgl.set_style_radius(o, 0)
    lvgl.set_style_border_width(o, 0)
end

local function vline(x, y, h)
    local o = lvgl.obj(root)
    lvgl.obj_set_pos(o, x, y)
    lvgl.obj_set_size(o, 1, h)
    lvgl.set_style_bg_color(o, lvgl.color_hex(0x7A5A33))
    lvgl.set_style_bg_opa(o, 255)
    lvgl.set_style_radius(o, 0)
    lvgl.set_style_border_width(o, 0)
end

-- 横线（10 条）
for j = 0, ROWS - 1 do
    hline(X0, Y0 + j * STEP, (COLS - 1) * STEP + 1)
end
-- 竖线（楚河汉界处断开，最外侧两条贯通）
for i = 0, COLS - 1 do
    local x = X0 + i * STEP
    if i == 0 or i == COLS - 1 then
        vline(x, Y0, (ROWS - 1) * STEP + 1)
    else
        vline(x, Y0, 4 * STEP + 1)
        vline(x, Y0 + 5 * STEP, 4 * STEP + 1)
    end
end

-- 状态栏 / 提示
local status = lvgl.label(root)
lvgl.obj_set_pos(status, 8, 1)
lvgl.set_style_text_font(status, "puhui")
lvgl.set_style_text_color(status, lvgl.color_hex(0xFFD166))
lvgl.label_set_text(status, "你的回合 · 纵向")

-- 棋盘占满屏幕，操作提示见状态栏

-- 光标
local cur = lvgl.obj(root)
lvgl.obj_set_size(cur, 24, 24)
lvgl.set_style_bg_opa(cur, 0)
lvgl.set_style_radius(cur, 12)
lvgl.set_style_border_width(cur, 2)
lvgl.set_style_border_color(cur, lvgl.color_hex(0x00E5A0))

-- ---------- 棋局 ----------
local board = {}
local ents = {}       -- idx -> {obj, lbl}
local horizontal = false
local over = false
local panel = nil
local cx, cy = 4, 9   -- 光标位置
local sel = nil       -- 已选中的棋子
local legal = {}      -- 选中棋子的可走点

local function inside(x, y) return x >= 0 and x < COLS and y >= 0 and y < ROWS end
local function at(x, y)
    if not inside(x, y) then return nil end
    return board[y * COLS + x]
end

local function px_of(idx) return X0 + (idx % COLS) * STEP end
local function py_of(idx) return Y0 + math.floor(idx / COLS) * STEP end

local function cursor_sync()
    lvgl.obj_set_pos(cur, px_of(cy * COLS + cx) - 12, py_of(cy * COLS + cx) - 12)
end

local function draw_piece(idx)
    local p = board[idx]
    local x, y = px_of(idx), py_of(idx)
    local color = (p.s == 1) and 0xC0392B or 0x1B1B1B
    local o = lvgl.obj(root)
    lvgl.obj_set_pos(o, x - 10, y - 10)
    lvgl.obj_set_size(o, 20, 20)
    lvgl.set_style_radius(o, 10)
    lvgl.set_style_bg_color(o, lvgl.color_hex(0xF7E9D0))
    lvgl.set_style_bg_opa(o, 255)
    lvgl.set_style_border_width(o, 2)
    lvgl.set_style_border_color(o, lvgl.color_hex(color))
    lvgl.set_style_pad_all(o, 0)

    local l = lvgl.label(o)
    lvgl.label_set_text(l, NAMES[p.s][p.t])
    lvgl.set_style_text_font(l, "puhui")
    lvgl.set_style_text_color(l, lvgl.color_hex(color))
    lvgl.obj_center(l)
    ents[idx] = { obj = o, lbl = l }
end

-- 棋子高亮：选中时金边暖底，未选中恢复本色
local function paint_piece(idx)
    local p = board[idx]
    local e = ents[idx]
    if not p or not e then return end
    if sel == idx then
        lvgl.set_style_border_width(e.obj, 3)
        lvgl.set_style_border_color(e.obj, lvgl.color_hex(0xFFB300))
        lvgl.set_style_bg_color(e.obj, lvgl.color_hex(0xFFF1C1))
    else
        lvgl.set_style_border_width(e.obj, 2)
        lvgl.set_style_border_color(e.obj, lvgl.color_hex(p.s == 1 and 0xC0392B or 0x1B1B1B))
        lvgl.set_style_bg_color(e.obj, lvgl.color_hex(0xF7E9D0))
    end
end

-- 伪合法走法（不考虑自将）
local function gen(idx)
    local p = board[idx]
    if not p then return {} end
    local x, y = idx % COLS, math.floor(idx / COLS)
    local t, s = p.t, p.s
    local res = {}

    local function add(nx, ny)
        local q = at(nx, ny)
        if q and q.s == s then return end
        res[#res + 1] = ny * COLS + nx
    end

    if t == "r" or t == "c" then
        local dirs = { { 1, 0 }, { -1, 0 }, { 0, 1 }, { 0, -1 } }
        for _, d in ipairs(dirs) do
            local nx, ny = x + d[1], y + d[2]
            local jumped = false
            while inside(nx, ny) do
                local q = at(nx, ny)
                if t == "r" then
                    if not q then
                        res[#res + 1] = ny * COLS + nx
                    else
                        if q.s ~= s then res[#res + 1] = ny * COLS + nx end
                        break
                    end
                else
                    if not jumped then
                        if not q then
                            res[#res + 1] = ny * COLS + nx
                        else
                            jumped = true
                        end
                    elseif q then
                        if q.s ~= s then res[#res + 1] = ny * COLS + nx end
                        break
                    end
                end
                nx, ny = nx + d[1], ny + d[2]
            end
        end
    elseif t == "h" then
        local legs = {
            { 2, 1, 1, 0 }, { -2, 1, -1, 0 }, { 2, -1, 1, 0 }, { -2, -1, -1, 0 },
            { 1, 2, 0, 1 }, { -1, 2, 0, 1 }, { 1, -2, 0, -1 }, { -1, -2, 0, -1 },
        }
        for _, m in ipairs(legs) do
            local nx, ny = x + m[1], y + m[2]
            if inside(nx, ny) and not at(x + m[3], y + m[4]) then
                local q = at(nx, ny)
                if not q or q.s ~= s then res[#res + 1] = ny * COLS + nx end
            end
        end
    elseif t == "e" then
        local moves = { { 2, 2 }, { -2, 2 }, { 2, -2 }, { -2, -2 } }
        for _, m in ipairs(moves) do
            local nx, ny = x + m[1], y + m[2]
            local ex, ey = x + m[1] // 2, y + m[2] // 2
            if inside(nx, ny) and not at(ex, ey) then
                if (s == 1 and ny >= 5) or (s == 2 and ny <= 4) then
                    local q = at(nx, ny)
                    if not q or q.s ~= s then res[#res + 1] = ny * COLS + nx end
                end
            end
        end
    elseif t == "a" then
        local moves = { { 1, 1 }, { -1, 1 }, { 1, -1 }, { -1, -1 } }
        for _, m in ipairs(moves) do
            local nx, ny = x + m[1], y + m[2]
            if nx >= 3 and nx <= 5 and inside(nx, ny) then
                if (s == 1 and ny >= 7) or (s == 2 and ny <= 2) then
                    local q = at(nx, ny)
                    if not q or q.s ~= s then res[#res + 1] = ny * COLS + nx end
                end
            end
        end
    elseif t == "k" then
        local moves = { { 1, 0 }, { -1, 0 }, { 0, 1 }, { 0, -1 } }
        for _, m in ipairs(moves) do
            local nx, ny = x + m[1], y + m[2]
            if nx >= 3 and nx <= 5 and inside(nx, ny) then
                if (s == 1 and ny >= 7) or (s == 2 and ny <= 2) then
                    local q = at(nx, ny)
                    if not q or q.s ~= s then res[#res + 1] = ny * COLS + nx end
                end
            end
        end
    elseif t == "p" then
        local fy = (s == 1) and (y - 1) or (y + 1)
        if inside(x, fy) then
            local q = at(x, fy)
            if not q or q.s ~= s then res[#res + 1] = fy * COLS + x end
        end
        local crossed = (s == 1 and y <= 4) or (s == 2 and y >= 5)
        if crossed then
            for _, dx in ipairs({ -1, 1 }) do
                local nx = x + dx
                if inside(nx, y) then
                    local q = at(nx, y)
                    if not q or q.s ~= s then res[#res + 1] = y * COLS + nx end
                end
            end
        end
    end
    return res
end

-- 落子 / 吃子
local function do_move(from, to, side)
    local p = board[from]
    local q = board[to]
    if q and q.s ~= side then
        lvgl.obj_del(ents[to].obj)
        ents[to] = nil
        sound.play(q.t == "k" and "over" or "hit")
    else
        sound.play("key")
    end
    board[from] = nil
    board[to] = p

    local e = ents[from]
    ents[from] = nil
    ents[to] = e
    lvgl.obj_set_pos(e.obj, px_of(to) - 10, py_of(to) - 10)
    return q
end

-- ---------- AI：极小极大搜索 + 位置评估 ----------
local MATE = 100000

local function piece_score(p, x, y)
    local v = VALUE[p.t] or 0
    local adv = (p.s == 1) and (ROWS - 1 - y) or y
    if p.t == "p" then
        v = v + adv * 8
        if (p.s == 1 and y <= 4) or (p.s == 2 and y >= 5) then v = v + 60 end
    elseif p.t == "h" then
        v = v + (4 - math.abs(x - 4)) * 6 + adv * 3
    elseif p.t == "c" then
        v = v + (4 - math.abs(x - 4)) * 5
    elseif p.t == "r" then
        v = v + 10
    elseif p.t == "a" or p.t == "e" then
        v = v + 5
    end
    return v
end

-- 以黑方（AI）视角评估（增量维护，避免每次扫描全盘）
local eval_score = 0

local function compute_eval()
    local sc = 0
    for i = 0, COLS * ROWS - 1 do
        local p = board[i]
        if p then
            local v = piece_score(p, i % COLS, math.floor(i / COLS))
            if p.s == 2 then sc = sc + v else sc = sc - v end
        end
    end
    eval_score = sc
    return sc
end

local function sign_of(side) return side == 2 and 1 or -1 end

-- 试走时增量更新评估分；撤销时反向调用
local function eval_apply(from, to, p, cap)
    local sg = sign_of(p.s)
    eval_score = eval_score - sg * piece_score(p, from % COLS, math.floor(from / COLS))
    eval_score = eval_score + sg * piece_score(p, to % COLS, math.floor(to / COLS))
    if cap then
        eval_score = eval_score - sign_of(cap.s) * piece_score(cap, to % COLS, math.floor(to / COLS))
    end
end

local function eval_revert(from, to, p, cap)
    local sg = sign_of(p.s)
    eval_score = eval_score + sg * piece_score(p, from % COLS, math.floor(from / COLS))
    eval_score = eval_score - sg * piece_score(p, to % COLS, math.floor(to / COLS))
    if cap then
        eval_score = eval_score + sign_of(cap.s) * piece_score(cap, to % COLS, math.floor(to / COLS))
    end
end

local function gen_moves(side)
    local moves = {}
    for i = 0, COLS * ROWS - 1 do
        local p = board[i]
        if p and p.s == side then
            for _, t in ipairs(gen(i)) do
                local q = board[t]
                moves[#moves + 1] = {
                    from = i, to = t, p = p, cap = q,
                    ord = q and ((VALUE[q.t] or 0) * 10 - (VALUE[p.t] or 0)) or 0,
                }
            end
        end
    end
    table.sort(moves, function(a, b) return a.ord > b.ord end)
    return moves
end

-- 某方下一手能直接吃到的最大子力价值（近似威胁评估）
local function best_capture_gain(side)
    local best = 0
    for i = 0, COLS * ROWS - 1 do
        local p = board[i]
        if p and p.s == side then
            for _, t in ipairs(gen(i)) do
                local q = board[t]
                if q then
                    local v = VALUE[q.t] or 0
                    if v > best then best = v end
                end
            end
        end
    end
    return best
end

-- AI 走棋：位置评估 + 预判红方下一手最大吃子，并在接近最优的走法中随机挑选
local function ai_pick()
    compute_eval()

    local moves = gen_moves(2)
    if #moves == 0 then return nil, nil end

    local best = -MATE * 2
    local scored = {}
    for _, m in ipairs(moves) do
        local cap = m.cap
        board[m.from] = nil
        board[m.to] = m.p
        eval_apply(m.from, m.to, m.p, cap)
        local sc
        if cap and cap.t == "k" then
            sc = MATE
        else
            sc = eval_score - best_capture_gain(1)
        end
        eval_revert(m.from, m.to, m.p, cap)
        board[m.to] = cap
        board[m.from] = m.p
        scored[#scored + 1] = { m = m, sc = sc }
        if sc > best then best = sc end
    end

    local cand = {}
    for _, e in ipairs(scored) do
        if e.sc >= best - 10 then cand[#cand + 1] = e.m end
    end
    local m = cand[math.random(#cand)]
    return m.from, m.to
end

-- 结束 / 重开
local function game_over(info)
    over = true
    panel = lvgl.obj(root)
    lvgl.obj_set_pos(panel, 35, 66)
    lvgl.obj_set_size(panel, 170, 108)
    lvgl.set_style_bg_color(panel, lvgl.color_hex(0x1B2430))
    lvgl.set_style_bg_opa(panel, 255)
    lvgl.set_style_radius(panel, 10)
    lvgl.set_style_border_width(panel, 2)
    lvgl.set_style_border_color(panel, lvgl.color_hex(0xFFD166))

    local t1 = lvgl.label(panel)
    lvgl.obj_set_pos(t1, 12, 8)
    lvgl.label_set_text(t1, "游戏结束")
    lvgl.set_style_text_font(t1, "puhui")
    lvgl.set_style_text_color(t1, lvgl.color_hex(0xFF6B6B))

    local t2 = lvgl.label(panel)
    lvgl.obj_set_pos(t2, 12, 32)
    lvgl.label_set_text(t2, info)
    lvgl.set_style_text_font(t2, "puhui")
    lvgl.set_style_text_color(t2, lvgl.color_hex(0xFFD166))

    local t3 = lvgl.label(panel)
    lvgl.obj_set_pos(t3, 12, 58)
    lvgl.label_set_text(t3, "按 A 重新开始")
    lvgl.set_style_text_font(t3, "puhui")
    lvgl.set_style_text_color(t3, lvgl.color_hex(0xC8D2DA))

    local t4 = lvgl.label(panel)
    lvgl.obj_set_pos(t4, 12, 84)
    lvgl.label_set_text(t4, "短按BOOT返回菜单")
    lvgl.set_style_text_font(t4, "puhui")
    lvgl.set_style_text_color(t4, lvgl.color_hex(0x7C8A96))
end

local status_text

-- 按键状态必须在 reset() 之前声明：reset 里要重置它们，
-- 若声明在后面，reset 拿到的是全局 nil，一调用就崩。
local key_state = {
    a = { down = false, acted = false },
    b = { down = false, acted = false },
}
local hold_a_start, hold_a_done = nil, false
local hold_b_start, hold_b_done = nil, false

local function reset()
    if panel then lvgl.obj_del(panel) panel = nil end
    for i = 0, COLS * ROWS - 1 do
        if ents[i] then lvgl.obj_del(ents[i].obj) ents[i] = nil end
        board[i] = nil
    end

    local back = { "r", "h", "e", "a", "k", "a", "e", "h", "r" }
    local function put(x, y, t, s)
        local idx = y * COLS + x
        board[idx] = { t = t, s = s }
        draw_piece(idx)
    end
    for x = 0, 8 do put(x, 0, back[x + 1], 2) end
    put(1, 2, "c", 2)
    put(7, 2, "c", 2)
    for x = 0, 8, 2 do put(x, 3, "p", 2) end
    for x = 0, 8, 2 do put(x, 6, "p", 1) end
    put(1, 7, "c", 1)
    put(7, 7, "c", 1)
    for x = 0, 8 do put(x, 9, back[x + 1], 1) end

    over = false
    cx, cy = 4, 9
    sel = nil
    key_state.a.down, key_state.a.acted = false, false
    key_state.b.down, key_state.b.acted = false, false
    hold_a_start, hold_a_done = nil, false
    hold_b_start, hold_b_done = nil, false
    cursor_sync()
    lvgl.label_set_text(status, status_text())
    lvgl.set_style_text_color(status, lvgl.color_hex(0xFFD166))
    -- 重开一局也要等松手：这一局是按 A 重开的，
    -- 按键还按着的话 hold 计时立刻开始，会白走一步
    kit.ready(700)
end

-- ---------- 光标 ----------
status_text = function()
    if sel and board[sel] then
        local p = board[sel]
        return "已选 " .. NAMES[p.s][p.t] .. " · 选落点"
    end
    return "你的回合 · " .. (horizontal and "横向" or "纵向")
end

-- 上下移动一格；到边上自动换到相邻列
local function step(dir)
    cy = cy + dir
    if cy < 0 then
        cy = ROWS - 1
        cx = (cx - 1 + COLS) % COLS
    elseif cy >= ROWS then
        cy = 0
        cx = (cx + 1) % COLS
    end
    cursor_sync()
end

-- 左右移动一格；到边上换到另一端
local function step_h(dir)
    cx = cx + dir
    if cx < 0 then
        cx = COLS - 1
    elseif cx >= COLS then
        cx = 0
    end
    cursor_sync()
end

-- 长按动作：选中 / 落子
local function action()
    local idx = cy * COLS + cx
    local p = board[idx]

    if sel then
        for _, t in ipairs(legal) do
            if t == idx then
                local captured = do_move(sel, idx, 1)
                sel = nil
                legal = {}
                paint_piece(idx)

                if captured and captured.t == "k" then
                    lvgl.label_set_text(status, "你赢了")
                    game_over("你赢了！")
                    return
                end

                lvgl.label_set_text(status, "AI 思考中")
                lvgl.set_style_text_color(status, lvgl.color_hex(0x8899A6))
                delay.delay_ms(200)

                local af, atk = ai_pick()
                if af and atk then
                    local cap = do_move(af, atk, 2)
                    if cap and cap.t == "k" then
                        lvgl.label_set_text(status, "你输了")
                        lvgl.set_style_text_color(status, lvgl.color_hex(0xFF6B6B))
                        game_over("你输了…")
                        return
                    end
                end

                lvgl.label_set_text(status, status_text())
                lvgl.set_style_text_color(status, lvgl.color_hex(0xFFD166))
                return
            end
        end
    end

    if p and p.s == 1 then
        if sel == idx then
            -- 再次长按已选中的棋子：取消选择
            sel = nil
            legal = {}
            paint_piece(idx)
            lvgl.set_style_border_color(cur, lvgl.color_hex(0x00E5A0))
            lvgl.set_style_text_color(status, lvgl.color_hex(0xFFD166))
        else
            if sel then
                local old = sel
                sel = nil
                paint_piece(old)
            end
            sel = idx
            legal = gen(idx)
            sound.play("key")
            lvgl.set_style_border_color(cur, lvgl.color_hex(0xFFD166))
            paint_piece(idx)
            lvgl.set_style_text_color(status, lvgl.color_hex(0xFFB300))
        end
        lvgl.label_set_text(status, status_text())
    else
        if sel then
            local old = sel
            sel = nil
            paint_piece(old)
        end
        legal = {}
        lvgl.set_style_border_color(cur, lvgl.color_hex(0x00E5A0))
        lvgl.label_set_text(status, status_text())
        lvgl.set_style_text_color(status, lvgl.color_hex(0xFFD166))
    end
end

reset()

-- ---------- 主循环 ----------
-- 开局等松手由 reset() 里的 kit.ready 负责（棋盘用"按住 0.6 秒选中/落子"，
-- 进入时若还有键按着，hold 计时会立刻跑起来，白走一步）
while keys.game() do
    local k = keys.poll()
    if k == "L" then break end

    if over then
        if k then reset() end
        delay.delay_ms(40)
    else
        local now = system.millis()
        local a_down, b_down = keys.down(), keys.down_b()

        -- 短按松手：按当前方向移动一格
        local downs = { a = a_down, b = b_down }
        for kk, is_down in pairs(downs) do
            local st = key_state[kk]
            if is_down and not st.down then
                st.down = true
                st.acted = false
            elseif not is_down and st.down then
                st.down = false
                if not st.acted then
                    if horizontal then
                        step_h(kk == "a" and 1 or -1)
                    else
                        step(kk == "a" and -1 or 1)
                    end
                end
            end
        end

        -- 长按 A 0.6 秒：选中棋子 / 落下棋子
        if a_down then
            if not hold_a_start then
                hold_a_start = now
                hold_a_done = false
            end
            if not hold_a_done and now - hold_a_start >= 600 then
                hold_a_done = true
                key_state.a.acted = true
                action()
            end
        else
            hold_a_start = nil
            hold_a_done = false
        end

        -- 长按 B 0.6 秒：切换上下 / 左右移动
        if b_down then
            if not hold_b_start then
                hold_b_start = now
                hold_b_done = false
            end
            if not hold_b_done and now - hold_b_start >= 600 then
                hold_b_done = true
                key_state.b.acted = true
                horizontal = not horizontal
                sound.play("key")
                lvgl.label_set_text(status, status_text())
            end
        else
            hold_b_start = nil
            hold_b_done = false
        end

        delay.delay_ms(15)
    end
end

lvgl.obj_del(root)
