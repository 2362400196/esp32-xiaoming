"""绘本的内容生成与设备端脚本组装。

链路
----
主题 → LLM 出故事（每页文案 + 场景描述）→ 每页 LLM 出 SVG 插画 →
svg2lua 编译成画布指令 → 拼成一个**自包含** Lua 脚本 → 写到设备 → 播放。

为什么拼成一个自包含脚本，而不是"下发数据 + 设备端固定播放器"
--------------------------------------------------------------
- 设备上多一个文件就多一处"装不全 / 版本对不上"的失败点。绘本是一次性
  消费的内容，不值得为它维护一套运行时依赖。
- 播放器本身只有一百多行，内联进去也就几 KB，换来"翻页完全不依赖网络"——
  断网、服务端重启都不影响孩子把这本书看完。
- 播完脚本自然结束，固件会自动退出游戏模式回桌面，不需要额外的收尾逻辑。

失败降级的原则
--------------
单页插画画不出来（LLM 给的 SVG 没有可画元素、或 XML 坏了）**不让整本书失败**：
那一页保留背景色和文字，照样能读。只有"一页都没有"才算整体失败。
"""

from __future__ import annotations

import contextlib
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

# 用绝对导入（和 app_factory 一致）：plugin_loader 以合成模块名从文件路径
# 加载插件，但项目根始终在 sys.path 上，包路径一定能解析。
from src.plugins.picture_book.svg2lua import SvgError, _lua_str, parse_color, svg_to_ops, to_lua_table

logger = logging.getLogger(__name__)

# 每页文案的字数窗口。上限来自屏幕：240px 宽、16px 中文字，一行 14 字，
# 两行 28 字是"读着舒服"的上限，再长就得压字号或截断。
TEXT_MIN, TEXT_MAX = 8, 36

# 一本绘本的页数窗口
PAGES_MIN, PAGES_MAX = 3, 10

DEFAULT_BG = 0x101A2B


STORY_SYSTEM = (
    "你是给学龄前儿童画绘本的作家兼插画师。你写的句子短、口语化、能直接朗读，"
    "画面感强。你从不说教，也不写恐怖、暴力、死亡的内容。"
)

ART_SYSTEM = (
    "你是儿童绘本插画师，用极简的几何 SVG 作画。你的画风是扁平、大色块、粗描边，"
    "一眼能认出画的是什么。你只输出 SVG 代码，不解释。"
)


def _story_prompt(topic: str, pages: int, age: int) -> str:
    return f"""为一本给孩子看的绘本写故事。

主题：{topic or "一个温暖的小故事"}
读者年龄：{age} 岁
页数：{pages}

要求：
1. 每页一句话，{TEXT_MIN}~{TEXT_MAX} 个汉字，口语化，适合大人念给小孩听。
2. 结构要有起伏：开篇引入 → 遇到一个小麻烦 → 想办法 → 温暖的结尾。
3. 主角要具体（小熊、小兔、一只叫团子的猫），不要"小朋友"这种泛称。
4. 不写暴力、死亡、恐怖、说教。

严格输出这个 JSON，不要任何解释和 markdown 围栏：
{{
  "title": "书名，不超过 8 个字",
  "pages": [
    {{"text": "这一页念的话",
      "scene": "这一页画什么，一句话，例如：小熊站在夜晚的森林里抬头看天",
      "bg": "这一页的背景色，形如 #101A2B"}}
  ]
}}"""


def _art_prompt(scene: str, bg: str, index: int, total: int) -> str:
    return f"""为儿童绘本的第 {index}/{total} 页画插画，只输出 SVG。

画面内容：{scene}
背景色：{bg}

硬性要求：
1. 画布必须是 viewBox="0 0 100 100"，且没有任何 <style>、<defs>、<filter>、<image>、<text>。
2. 只用这几种元素：<circle>、<rect>、<ellipse>、<line>、<polygon>、<path>。
3. 用 hex 颜色（如 #FFD166）。背景用 {bg} 铺一个整屏 <rect>。
4. 扁平风格：纯色块 + 粗描边（stroke-width 1.5~3），不要渐变、阴影、透明度堆叠。
5. 元素总数控制在 6~12 个，构图要大：主体占画面一半以上，放在中间偏上。
6. 底部约 25% 的高度是文字区，不要在那里放重要内容。
7. 不要画任何文字。

只输出 <svg ...>...</svg>，不要解释、不要 markdown 围栏。"""


def _extract_json(text: str) -> dict | None:
    """从 LLM 回复里抠出第一个 JSON 对象。

    模型经常前面加一句"好的，这是故事："后面挂个围栏，所以不能直接
    json.loads。用括号配对扫描，避免被字符串里的花括号骗到。
    """
    if not text:
        return None
    s = text.strip()
    if "```" in s:
        start = s.find("\n", s.find("```"))
        if start != -1:
            end = s.find("```", start)
            s = s[start + 1:end if end != -1 else len(s)]

    start = s.find("{")
    while start != -1:
        depth, in_str, esc = 0, False, False
        for i in range(start, len(s)):
            ch = s[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        obj = json.loads(s[start:i + 1])
                    except json.JSONDecodeError:
                        break
                    if isinstance(obj, dict):
                        return obj
                    break
        start = s.find("{", start + 1)
    return None


def _normalize_bg(raw: Any) -> int:
    c = parse_color(str(raw)) if raw else None
    return c if c is not None else DEFAULT_BG


def normalize_story(obj: dict, want_pages: int) -> dict:
    """把 LLM 给的故事 JSON 收敛成内部结构。

    模型会少给页、多给页、字段名写错、或者把 pages 写成字符串。这里全部
    归一化，宁可按现有内容成书，也不因为一处格式问题让用户空等一分钟。
    """
    title = str(obj.get("title") or "").strip()[:12] or "小故事"
    raw_pages = obj.get("pages")
    if not isinstance(raw_pages, list):
        raw_pages = []

    pages = []
    for item in raw_pages:
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        # 超长就截到最后一个句号内，不要硬切出半个词
        if len(text) > TEXT_MAX:
            cut = text.rfind("。", 0, TEXT_MAX)
            text = text[:cut + 1] if cut > TEXT_MIN else text[:TEXT_MAX]
        scene = str(item.get("scene") or "").strip() or text
        pages.append({
            "text": text,
            "scene": scene,
            "bg": _normalize_bg(item.get("bg")),
            "art": [],
        })

    if not pages:
        raise ValueError("故事里一页都没有")

    # 页数不够就只保留现有的（宁可短也不要编造），多了就截断
    pages = pages[:PAGES_MAX]
    return {"title": title, "pages": pages, "want_pages": want_pages}


def build_script(book: dict) -> str:
    """把书稿拼成能直接在设备上跑的 Lua 脚本。"""
    pages_chunks = []
    for p in book["pages"]:
        art = p.get("art") or []
        art_lua = to_lua_table(art, indent="        ") if art else ""
        pages_chunks.append(
            "    {\n"
            f"      text = {_lua_str(p['text'])},\n"
            f"      bg = 0x{p['bg']:06X},\n"
            f"      art = {{\n{art_lua}\n      }},\n"
            "    },"
        )

    pages_lua = "\n".join(pages_chunks)
    title_lua = _lua_str(book["title"])

    return _PLAYER_TEMPLATE.replace("__TITLE__", title_lua).replace(
        "__PAGES__", pages_lua)


# 播放器模板。__TITLE__ / __PAGES__ 由 build_script 替换。
# 里面的每个坐标换算、扫描线填充的细节都在注释里说明了原因 —— 这段代码
# 只在设备上跑，出问题时唯一的线索就是这些注释。
_PLAYER_TEMPLATE = r'''-- 绘本《__TITLE__》
-- 由 picture_book 插件生成；改这本书请重新生成，不要手改这个文件。
local canvas = require("canvas")
local keys   = require("keys")
local delay  = require("delay")
local ai     = require("ai")
local sound  = require("sound")
local lvgl   = require("lvgl")

local W = lvgl.disp_hor_res()
local H = lvgl.disp_ver_res()

-- 版面分区：上方 78% 是插画，下方 22% 是文字栏。
-- 早先是"插画铺满全屏 + 半透明黑条压在底部"，问题很明显：插画的下半部
-- 永远被文字盖掉一块（任何把主体画在画面中下部的构图都会中招）。
-- 分成两个画布之后，插画区是完整可用的，文字也不再需要半透明遮罩。
local ART_H = math.floor(H * 0.72)
local TXT_H = H - ART_H

local BOOK = {
  title = __TITLE__,
  pages = {
__PAGES__
  },
}

-- ─────────────── 坐标换算 ───────────────
-- 生成时坐标已归一化到 0~1000 的正方形网格（保持宽高比、短边居中）。这里按
-- 实际画布还原。y 用 ART_H 而不是 H：插画画布比屏幕矮，用 H 会把图画出界。
-- 240x180 的插画区不是正方形，圆形会有约 25% 的纵向压扁 —— 这在 240x240 的
-- 屏上肉眼看不出，换来的是"文字永远不压画"。
local function SX(v) return math.floor(v * W / 1000 + 0.5) end
local function SY(v) return math.floor(v * ART_H / 1000 + 0.5) end
local function SW(v)
  local r = math.floor(v * W / 1000 + 0.5)
  if r < 1 then return 1 end
  return r
end

-- ─────────────── 多边形填充 ───────────────
-- 设备没有填充多边形的原语，只有圆和矩形能原生填。这里用 even-odd 规则
-- 逐行求交、每行画一条水平线。一页最多几百次 line 调用，只在翻页时发生
-- 一次，翻完就静止显示，不影响观感。
-- p 是扁平数组 {x1,y1,x2,y2,...}；Lua 下标从 1 开始，所以第 i 个点（0 起）
-- 是 p[i*2+1], p[i*2+2]。
local function fill_poly(cv, p, color)
  local n = #p / 2
  if n < 3 then return end
  local ymin, ymax = 1e9, -1e9
  for i = 1, #p, 2 do
    local y = SY(p[i + 1])
    if y < ymin then ymin = y end
    if y > ymax then ymax = y end
  end
  if ymin < 0 then ymin = 0 end
  if ymax > ART_H - 1 then ymax = ART_H - 1 end
  for y = math.floor(ymin), math.floor(ymax) do
    local xs, k = {}, 0
    for i = 0, n - 1 do
      local j = (i + 1) % n
      local x1, y1 = SX(p[i * 2 + 1]), SY(p[i * 2 + 2])
      local x2, y2 = SX(p[j * 2 + 1]), SY(p[j * 2 + 2])
      if (y1 <= y and y2 > y) or (y2 <= y and y1 > y) then
        k = k + 1
        -- 交点必须取整：canvas.line 的坐标走 luaL_checkinteger，而 Lua 5.3
        -- 的 "/" 永远产出浮点数（5.0 也不行），传进去直接抛
        -- "number has no integer representation"，整页插画当场全丢。
        xs[k] = math.floor(x1 + (y - y1) * (x2 - x1) / (y2 - y1) + 0.5)
      end
    end
    if k >= 2 then
      table.sort(xs)
      local i = 1
      while i < k do
        cv:line(xs[i], y, xs[i + 1], y, color)
        i = i + 2
      end
    end
  end
end

-- ─────────────── 画一条指令 ───────────────
local function draw_op(cv, o)
  local op = o.op
  if op == "circle" then
    cv:circle(SX(o.x), SY(o.y), SW(o.r), o.c, o.a)
  elseif op == "rect" then
    cv:rect(SX(o.x), SY(o.y), SX(o.w), SX(o.h), o.c,
            o.r and SW(o.r) or 0, o.a)
  elseif op == "line" then
    cv:line(SX(o.x1), SY(o.y1), SX(o.x2), SY(o.y2), o.c, SW(o.w or 1), o.a)
  elseif op == "poly" then
    if o.f == 1 then
      fill_poly(cv, o.p, o.c)
    else
      local pts = {}
      for i = 1, #o.p, 2 do
        pts[#pts + 1] = { SX(o.p[i]), SY(o.p[i + 1]) }
      end
      cv:polyline(pts, o.c, SW(o.w or 1), o.a)
    end
  elseif op == "text" then
    cv:text(SX(o.x), SY(o.y), o.s, o.c,
            o.sz == 22 and "puhui22" or "puhui")
  end
end

-- ─────────────── 文字排版 ───────────────
-- 中文按字折行。用 utf8 库按码点切，不能按字节切 —— 一个汉字 3 个字节，
-- 按字节切会把字劈成两半，屏幕上出现乱码方块。
local function wrap_text(text, per_line)
  local lines, cur, cnt = {}, {}, 0
  for _, cp in utf8.codes(text) do
    cur[#cur + 1] = utf8.char(cp)
    cnt = cnt + 1
    if cnt >= per_line then
      lines[#lines + 1] = table.concat(cur)
      cur, cnt = {}, 0
    end
  end
  if #cur > 0 then
    lines[#lines + 1] = table.concat(cur)
  end
  return lines
end

local FS = 16
local LH = 20
local PAD = 10

-- 文字画在独立的文字画布上（高度 TXT_H），坐标是相对这个画布的，
-- 所以在 y 方向上用 TXT_H 而不是 H。
local function draw_text(cv, text)
  if not text or text == "" then return end
  local per = math.max(6, math.floor((W - PAD * 2) / FS))
  local lines = wrap_text(text, per)

  -- 行数超出文字栏高度时，挤不下的行直接不画（而不是画出画布外）
  local max_lines = math.max(1, math.floor((TXT_H - PAD) / LH))
  while #lines > max_lines do
    table.remove(lines)
  end

  local block_h = #lines * LH
  local top = math.floor((TXT_H - block_h) / 2)
  if top < 2 then top = 2 end

  for i = 1, #lines do
    cv:text(PAD, top + (i - 1) * LH, lines[i], 0xF2F4F8, "puhui")
  end
end

-- ─────────────── 播放 ───────────────
-- 等一下，期间按键可以跳过。返回 true 表示被跳过。
local function nap(ms)
  local t = 0
  while t < ms do
    if keys.poll() then return true end
    delay.delay_ms(50)
    t = t + 50
  end
  return false
end

local cv = canvas.new(W, ART_H)
if not cv then
  ai.tts("屏幕初始化失败，这本绘本打不开")
  return
end
local cv_obj = cv:obj()
if cv_obj then lvgl.obj_set_pos(cv_obj, 0, 0) end

local tcv = canvas.new(W, TXT_H)
if tcv then
  local t_obj = tcv:obj()
  if t_obj then lvgl.obj_set_pos(t_obj, 0, ART_H) end
  tcv:fill(0x0C0E12)
end

sound.play("start")

for i = 1, #BOOK.pages do
  local page = BOOK.pages[i]
  cv:fill(page.bg or 0x101A2B)
  for k = 1, #page.art do
    draw_op(cv, page.art[k])
  end
  if tcv then
    -- 文字画布每页必须先清底再画。canvas 没有"擦除"原语，fill 就是清屏：
    -- 少了这一句，第 2 页的字直接压在第 1 页的字上，几页之后整块变成
    -- 一团看不出是什么的色块（现场 2026-12-14 23:01 的照片）。
    tcv:fill(0x0C0E12)
    draw_text(tcv, page.text)
  end

  ai.tts(page.text)

  -- 估朗读时长：中文 TTS 大约每字 220ms，再加 900ms 余量给起播和尾音。
  -- ai.tts 是 fire-and-forget（不等播完），所以只能按字数估。
  local chars = utf8.len(page.text) or #page.text
  if nap(chars * 220 + 900) then
    sound.play("key")
  end

  if i < #BOOK.pages then
    delay.delay_ms(260)
  end
end

sound.play("level")
delay.delay_ms(700)
'''


async def generate_book(
    topic: str,
    pages: int,
    age: int,
    llm: Callable[[str, str], Awaitable[str]],
    progress: Callable[[str], None] | None = None,
) -> dict:
    """生成一本书稿（不含脚本组装）。

    llm(prompt, system) -> 回复文本。注入而不是直接调用，方便离线测试。
    progress(msg) 用于把阶段写进任务状态，用户能在前端看到"正在画第 3 页"。
    """
    pages = max(PAGES_MIN, min(PAGES_MAX, int(pages or 6)))
    age = max(2, min(10, int(age or 4)))

    def note(msg: str) -> None:
        if progress:
            # 进度回调是"锦上添花"：它挂了不该让整本书生成失败
            with contextlib.suppress(Exception):
                progress(msg)

    note("正在编故事")
    raw = await llm(_story_prompt(topic, pages, age), STORY_SYSTEM)
    obj = _extract_json(raw)
    if obj is None:
        raise ValueError("模型没按 JSON 格式给故事")

    book = normalize_story(obj, pages)

    # 逐页出插画：串行而不是并发，一是要实时汇报进度，二是并发容易撞
    # 供应商的速率限制，反而更慢。
    total = len(book["pages"])
    for idx, page in enumerate(book["pages"], start=1):
        note(f"正在画第 {idx}/{total} 页")
        try:
            svg = await llm(
                _art_prompt(page["scene"], f"#{page['bg']:06X}", idx, total),
                ART_SYSTEM,
            )
            items, notes = svg_to_ops(svg)
            # 降级不能是静默的：现场出现"6 页只有 2 页有插画"，日志里一个字
            # 都没有，只能靠猜。这里把失败原因和丢弃说明都打出来。
            if notes:
                logger.info(f"[picture_book] 第 {idx} 页编译降级: {'; '.join(notes[:4])}")
            if not items:
                page["art"] = []
                page["art_error"] = "编译后没有可画元素"
                logger.warning(f"[picture_book] 第 {idx} 页没有可画元素"
                               f"（SVG {len(svg)} 字符，开头 {svg[:40]!r}）")
            else:
                page["art"] = items
        except (SvgError, ValueError) as e:
            # 单页画不出来就退化成纯文字页，不拖垮整本书
            page["art"] = []
            page["art_error"] = str(e)[:80]
            logger.warning(f"[picture_book] 第 {idx} 页插画降级为纯文字: {e}")

    note("正在装到设备")
    return book
