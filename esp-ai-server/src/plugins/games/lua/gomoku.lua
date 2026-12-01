-- 五子棋：你执黑先行，AI 执白
-- A 移动光标（长按连续移动），B 落子，短按 BOOT 返回菜单
-- 棋子用圆形绘制（带描边的黑白子 + 最后一手标记），不用方块

local lvgl = require("lvgl")
local keys = require("keys")
local delay = require("delay")
local system = require("system")
local sound = require("sound")
local kit = require("gamekit")

local W = lvgl.disp_hor_res()
local H = lvgl.disp_ver_res()

local N = 15          -- 15 路棋盘
local STEP = 12
local X0, Y0 = 36, 36 -- 左上角交叉点坐标

-- ---------- 界面骨架 ----------
local root = lvgl.obj(lvgl.scr_act())
lvgl.obj_set_pos(root, 0, 0)
lvgl.obj_set_size(root, W, H)
lvgl.set_style_bg_color(root, lvgl.color_hex(0x101820))
lvgl.set_style_bg_opa(root, 255)
lvgl.set_style_radius(root, 0)
lvgl.set_style_border_width(root, 0)

-- 木质棋盘底
local board = lvgl.obj(root)
lvgl.obj_set_pos(board, 30, 28)
lvgl.obj_set_size(board, 180, 180)
lvgl.set_style_bg_color(board, lvgl.color_hex(0xC9A26B))
lvgl.set_style_bg_opa(board, 255)
lvgl.set_style_radius(board, 6)
lvgl.set_style_border_width(board, 2)
lvgl.set_style_border_color(board, lvgl.color_hex(0x8A6A3C))

-- 棋格线
local line_color = lvgl.color_hex(0x7A5A33)
for i = 0, N - 1 do
    local h = lvgl.obj(root)
    lvgl.obj_set_pos(h, X0, Y0 + i * STEP)
    lvgl.obj_set_size(h, (N - 1) * STEP + 1, 1)
    lvgl.set_style_bg_color(h, line_color)
    lvgl.set_style_bg_opa(h, 255)
    lvgl.set_style_radius(h, 0)
    lvgl.set_style_border_width(h, 0)

    local v = lvgl.obj(root)
    lvgl.obj_set_pos(v, X0 + i * STEP, Y0)
    lvgl.obj_set_size(v, 1, (N - 1) * STEP + 1)
    lvgl.set_style_bg_color(v, line_color)
    lvgl.set_style_bg_opa(v, 255)
    lvgl.set_style_radius(v, 0)
    lvgl.set_style_border_width(v, 0)
end

-- 星位
for _, sp in ipairs({ { 3, 3 }, { 11, 3 }, { 7, 7 }, { 3, 11 }, { 11, 11 } }) do
    local d = lvgl.obj(root)
    lvgl.obj_set_pos(d, X0 + sp[1] * STEP - 1, Y0 + sp[2] * STEP - 1)
    lvgl.obj_set_size(d, 3, 3)
    lvgl.set_style_bg_color(d, lvgl.color_hex(0x5E4425))
    lvgl.set_style_bg_opa(d, 255)
    lvgl.set_style_radius(d, 1)
    lvgl.set_style_border_width(d, 0)
end

-- 顶部状态 / 底部按键提示
local status = lvgl.label(root)
lvgl.obj_set_pos(status, 10, 4)
lvgl.set_style_text_font(status, "puhui")
lvgl.set_style_text_color(status, lvgl.color_hex(0x00E5A0))
lvgl.label_set_text(status, "你的回合")

local foot = lvgl.label(root)
lvgl.obj_set_pos(foot, 10, H - 22)
lvgl.label_set_text(foot, "短按移动 长按落子 双击换向")
lvgl.set_style_text_font(foot, "puhui")
lvgl.set_style_text_color(foot, lvgl.color_hex(0x7C8A96))

-- 光标（镂空圆环）
local cur = lvgl.obj(root)
lvgl.obj_set_size(cur, 17, 17)
lvgl.set_style_bg_opa(cur, 0)
lvgl.set_style_radius(cur, 8)
lvgl.set_style_border_width(cur, 2)
lvgl.set_style_border_color(cur, lvgl.color_hex(0x00E5A0))

-- 最后一手标记
local mark = lvgl.obj(root)
lvgl.obj_set_size(mark, 4, 4)
lvgl.set_style_bg_color(mark, lvgl.color_hex(0xFF5C5C))
lvgl.set_style_bg_opa(mark, 255)
lvgl.set_style_radius(mark, 2)
lvgl.set_style_border_width(mark, 0)
lvgl.obj_set_pos(mark, -10, -10)

-- ---------- 棋局状态 ----------
local b = {}
local stones = {}
for i = 0, N * N - 1 do b[i] = 0 end

local cx, cy = 7, 7
local over = false
local panel = nil
local moves = 0
local horizontal = false   -- false=纵向移动，true=横向移动

local function cursor_sync()
    lvgl.obj_set_pos(cur, X0 + cx * STEP - 8, Y0 + cy * STEP - 8)
end

local function status_text()
    return "你的回合 · " .. (horizontal and "横向" or "纵向")
end

local function make_stone(x, y, p)
    local s = lvgl.obj(root)
    lvgl.obj_set_pos(s, X0 + x * STEP - 5, Y0 + y * STEP - 5)
    lvgl.obj_set_size(s, 11, 11)
    lvgl.set_style_radius(s, 5)
    lvgl.set_style_border_width(s, 1)
    lvgl.set_style_bg_opa(s, 255)
    if p == 1 then
        lvgl.set_style_bg_color(s, lvgl.color_hex(0x15191E))
        lvgl.set_style_border_color(s, lvgl.color_hex(0x46525F))
    else
        lvgl.set_style_bg_color(s, lvgl.color_hex(0xF2F2EC))
        lvgl.set_style_border_color(s, lvgl.color_hex(0x8E959C))
    end
    return s
end

local function wins(x, y, p)
    local dirs = { { 1, 0 }, { 0, 1 }, { 1, 1 }, { 1, -1 } }
    for _, d in ipairs(dirs) do
        local dx, dy = d[1], d[2]
        local c = 1
        for s = 1, 4 do
            local nx, ny = x + dx * s, y + dy * s
            if nx >= 0 and nx < N and ny >= 0 and ny < N and b[ny * N + nx] == p then
                c = c + 1
            else
                break
            end
        end
        for s = 1, 4 do
            local nx, ny = x - dx * s, y - dy * s
            if nx >= 0 and nx < N and ny >= 0 and ny < N and b[ny * N + nx] == p then
                c = c + 1
            else
                break
            end
        end
        if c >= 5 then return true end
    end
    return false
end

local function place(x, y, p)
    b[y * N + x] = p
    stones[y * N + x] = make_stone(x, y, p)
    lvgl.obj_set_pos(mark, X0 + x * STEP - 2, Y0 + y * STEP - 2)
    moves = moves + 1
    sound.play("key")
end

-- 某个点落子后，对 p 方的连子价值
local function point_score(x, y, p)
    local best = 0
    local dirs = { { 1, 0 }, { 0, 1 }, { 1, 1 }, { 1, -1 } }
    for _, d in ipairs(dirs) do
        local dx, dy = d[1], d[2]
        local cnt, open = 1, 0
        local i = 1
        while true do
            local nx, ny = x + dx * i, y + dy * i
            if nx < 0 or nx >= N or ny < 0 or ny >= N then break end
            if b[ny * N + nx] ~= p then break end
            cnt = cnt + 1
            i = i + 1
        end
        local nx, ny = x + dx * i, y + dy * i
        if nx >= 0 and nx < N and ny >= 0 and ny < N and b[ny * N + nx] == 0 then
            open = open + 1
        end
        i = 1
        while true do
            local mx, my = x - dx * i, y - dy * i
            if mx < 0 or mx >= N or my < 0 or my >= N then break end
            if b[my * N + mx] ~= p then break end
            cnt = cnt + 1
            i = i + 1
        end
        nx, ny = x - dx * i, y - dy * i
        if nx >= 0 and nx < N and ny >= 0 and ny < N and b[ny * N + nx] == 0 then
            open = open + 1
        end

        local s
        if cnt >= 5 then
            s = 1000000
        elseif cnt == 4 then
            s = (open == 2) and 50000 or ((open == 1) and 8000 or 0)
        elseif cnt == 3 then
            s = (open == 2) and 6000 or ((open == 1) and 900 or 0)
        elseif cnt == 2 then
            s = (open == 2) and 700 or ((open == 1) and 120 or 0)
        else
            s = (open == 2) and 60 or ((open == 1) and 12 or 0)
        end
        if s > best then best = s end
    end
    return best
end

local function near_stone(x, y)
    for dy = -2, 2 do
        for dx = -2, 2 do
            local nx, ny = x + dx, y + dy
            if nx >= 0 and nx < N and ny >= 0 and ny < N and b[ny * N + nx] ~= 0 then
                return true
            end
        end
    end
    return false
end

-- AI：攻守兼备的贪心评分
local function ai_pick()
    local best, bx, by = -1, 7, 7
    local ties = {}
    for y = 0, N - 1 do
        for x = 0, N - 1 do
            if b[y * N + x] == 0 and near_stone(x, y) then
                local s = point_score(x, y, 2) + point_score(x, y, 1) * 0.9
                s = s - (math.abs(x - 7) + math.abs(y - 7)) * 0.5
                if s > best + 0.001 then
                    best = s
                    bx, by = x, y
                    ties = { { x, y } }
                elseif math.abs(s - best) <= 0.001 then
                    ties[#ties + 1] = { x, y }
                end
            end
        end
    end
    if #ties > 1 then
        local p = ties[system.millis() % #ties + 1]
        bx, by = p[1], p[2]
    end
    return bx, by
end

-- ---------- 结束 / 重开 ----------
-- 输入状态：必须在 reset() 之前声明，否则 reset 里赋值会落到全局变量上，
-- 主循环再用另一份 local 变量，两边状态就对不上了。
local last_release_key, last_release_t = nil, 0
local hold_start, hold_done = nil, false

local function game_over(info)
    sound.play("over")
    over = true
    panel = lvgl.obj(root)
    lvgl.obj_set_pos(panel, 35, 70)
    lvgl.obj_set_size(panel, 170, 100)
    lvgl.set_style_bg_color(panel, lvgl.color_hex(0x1B2430))
    lvgl.set_style_bg_opa(panel, 255)
    lvgl.set_style_radius(panel, 10)
    lvgl.set_style_border_width(panel, 2)
    lvgl.set_style_border_color(panel, lvgl.color_hex(0x00E5A0))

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
    lvgl.obj_set_pos(t4, 12, 78)
    lvgl.label_set_text(t4, "短按BOOT返回菜单")
    lvgl.set_style_text_font(t4, "puhui")
    lvgl.set_style_text_color(t4, lvgl.color_hex(0x7C8A96))
end

local function reset()
    for i = 0, N * N - 1 do
        if stones[i] then
            lvgl.obj_del(stones[i])
            stones[i] = nil
        end
        b[i] = 0
    end
    if panel then
        lvgl.obj_del(panel)
        panel = nil
    end
    over = false
    last_release_key, last_release_t = nil, 0
    hold_start, hold_done = nil, false
    moves = 0
    cx, cy = 7, 7
    cursor_sync()
    lvgl.obj_set_pos(mark, -10, -10)
    lvgl.label_set_text(status, status_text())
    lvgl.set_style_text_color(status, lvgl.color_hex(0x00E5A0))
    -- 重开一局也要等松手：这局是靠"按一下 A"重开的，
    -- 如果这一按还按着，hold 计时会立刻跑起来，白走一步/白落一子
    kit.ready(700)
end

-- 按当前方向移动一格（横向时到边换行，纵向时到边换列），跳过已有棋子
local function step(dir)
    if horizontal then
        for _ = 1, N * N do
            cx = cx + dir
            if cx >= N then
                cx = 0
                cy = (cy + 1) % N
            elseif cx < 0 then
                cx = N - 1
                cy = (cy - 1 + N) % N
            end
            if b[cy * N + cx] == 0 then break end
        end
    else
        for _ = 1, N * N do
            cy = cy + dir
            if cy < 0 then
                cy = N - 1
                cx = (cx - 1 + N) % N
            elseif cy >= N then
                cy = 0
                cx = (cx + 1) % N
            end
            if b[cy * N + cx] == 0 then break end
        end
    end
    cursor_sync()
end

-- 落子 + AI 回合
local function human_move()
    if b[cy * N + cx] ~= 0 then return end
    place(cx, cy, 1)
    if wins(cx, cy, 1) then
        lvgl.label_set_text(status, "你赢了")
        lvgl.set_style_text_color(status, lvgl.color_hex(0xFFD166))
        game_over("你赢了！")
        return
    end

    lvgl.label_set_text(status, "AI 思考中")
    lvgl.set_style_text_color(status, lvgl.color_hex(0x8899A6))
    delay.delay_ms(280)

    local ax, ay = ai_pick()
    if b[ay * N + ax] == 0 then place(ax, ay, 2) end

    if wins(ax, ay, 2) then
        lvgl.label_set_text(status, "你输了")
        lvgl.set_style_text_color(status, lvgl.color_hex(0xFF6B6B))
        game_over("你输了…")
    elseif moves >= 200 then
        lvgl.label_set_text(status, "平局")
        lvgl.set_style_text_color(status, lvgl.color_hex(0xC8D2DA))
        game_over("平局")
    else
        lvgl.label_set_text(status, status_text())
        lvgl.set_style_text_color(status, lvgl.color_hex(0x00E5A0))
    end
end

cursor_sync()

-- ---------- 主循环 ----------
-- 说明：这里直接读按键电平（不依赖具体键位映射）：
--   短按松手 = 移动一格；按住 0.6 秒 = 落子（A/B 任意一个都行）
--   同一键 350ms 内快速按两下 = 切换横/竖方向
local key_state = {
    a = { down = false, acted = false },
    b = { down = false, acted = false },
}
last_release_key, last_release_t = nil, 0
hold_start, hold_done = nil, false

-- 开局先等按键松开：棋盘用"按住 0.6 秒落子"，
-- 如果进入时某个键还按着，hold 计时会立刻开始，白落一子
kit.ready(700)

while keys.game() do
    local k = keys.poll()

    if k == "L" then break end

    if over then
        if k then reset() end
        delay.delay_ms(40)
    else
        local now = system.millis()

        -- 按键按下 / 松开（电平检测，避免与具体键位映射耦合）
        local downs = { a = keys.down(), b = keys.down_b() }
        for kk, is_down in pairs(downs) do
            local st = key_state[kk]
            if is_down and not st.down then
                st.down = true
                st.acted = false
                if last_release_key == kk and now - last_release_t <= 350 then
                    -- 双击：切换方向
                    st.acted = true
                    horizontal = not horizontal
                    lvgl.label_set_text(status, status_text())
                    sound.play("key")
                    last_release_key = nil
                end
            elseif not is_down and st.down then
                st.down = false
                if not st.acted then
                    step(kk == "a" and -1 or 1)
                end
                last_release_key = kk
                last_release_t = now
            end
        end

        -- 按住 0.6 秒：落子（任意键均可，不依赖映射）
        if keys.down() or keys.down_b() then
            if not hold_start then
                hold_start = now
                hold_done = false
            end
            if not hold_done and now - hold_start >= 600 then
                hold_done = true
                key_state.a.acted = true
                key_state.b.acted = true
                human_move()
            end
        else
            hold_start = nil
            hold_done = false
        end

        delay.delay_ms(15)
    end
end

lvgl.obj_del(root)
