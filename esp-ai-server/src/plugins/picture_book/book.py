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
    """为绘本第 index/total 页构造图像生成提示词。

    从旧版"生成 SVG 矢量图"改为"生成图像的描述词"——交给图像生成模型
    直接产出 JPEG，质量远高于 Lua 矢量手绘。
    """
    bg_hex = f"#{bg:06X}" if isinstance(bg, int) else (bg or "#101A2B")
    return (
        f"为儿童绘本的第 {index}/{total} 页画一幅插画。\n"
        f"画面内容：{scene}\n"
        f"背景色：{bg_hex}\n"
        f"要求：扁平卡通风格，色彩明亮温暖，构图简洁，主体突出占画面一半以上，"
        f"适合 3-8 岁儿童阅读，无文字、无暴力、无恐怖元素。"
    )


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


def build_script(book: dict, server_base: str = "", slug: str = "") -> str:
    """把书稿拼成能直接在设备上跑的 Lua 脚本。

    server_base: 服务端基址（如 http://esp.zlovey.top），仅用于拼 HTTP 兜底
    URL。正常情况下每页插画已经由插件以 base64 落到设备 SD
    （page["image_data_path"]），播放时直接读本地文件——**播放期间不联网**。

    为什么不用 HTTP 下载：设备每 show_image 一次就要新建一条 HTTPS 连接，
    内部 RAM 只剩十几 KB 时 TLS 握手会越来越慢（串口实测第 3 页起卡、第 4 页
    极慢），而且下载线程会跟 TTS 的 WS 抢 CPU/内存，声音跟着断。落盘 + 本地
    解码后，翻页只花几十毫秒，和音频互不影响。
    """
    pages_chunks = []
    for p in book["pages"]:
        img_url = p.get("image_url", "")
        if img_url and not img_url.startswith("http"):
            # 相对路径拼上服务端基址，设备才能下载
            if server_base:
                img_url = server_base.rstrip("/") + img_url
        img_lua = _lua_str(img_url) if img_url else "''"
        data_path = p.get("image_data_path", "") or ""
        file_lua = _lua_str(data_path) if data_path else "''"
        pages_chunks.append(
            "    {\n"
            f"      text = {_lua_str(p['text'])},\n"
            f"      bg = 0x{p['bg']:06X},\n"
            f"      image = {img_lua},   -- HTTP 兜底（本地文件读不到时才用）\n"
            f"      file = {file_lua},   -- 设备 SD 上的 base64 data URL\n"
            "    },"
        )

    pages_lua = "\n".join(pages_chunks)
    title_lua = _lua_str(book["title"])

    return (_PLAYER_TEMPLATE
            .replace("__TITLE__", title_lua)
            .replace("__SLUG__", slug or "book")
            .replace("__PAGES__", pages_lua))


# 播放器模板。__TITLE__ / __PAGES__ 由 build_script 替换。
# 从旧版"canvas 矢量手绘插画"改为"show_image 显示图片 + TTS 朗读"——
# LLM 生图质量远高于用直线和圆拼的简笔画。
_PLAYER_TEMPLATE = r'''-- 绘本《__TITLE__》
-- 由 picture_book 插件生成；改这本书请重新生成，不要手改这个文件。
-- 注意：设备指令桥是 device 模块的 device.command(id, params)，
-- ai 模块只有 tts/ask/call/listen，没有 command 方法（曾因此在第 71 行崩溃）。
local keys   = require("keys")
local delay  = require("delay")
local ai     = require("ai")
local device = require("device")
local sound  = require("sound")

-- storage 模块不一定存在（老固件）：没有它就退化成 HTTP 下载
local has_storage, storage = pcall(require, "storage")

local BOOK_DIR  = "/sdcard/books"
local BOOK_SLUG = "__SLUG__"

local BOOK = {
  title = __TITLE__,
  pages = {
__PAGES__
  },
}

-- 取这一页的插画：优先读服务端预先落到 SD 的 base64 data URL 文件，
-- 交给 show_image 本地解码（base64 → JPEG → RGB565），播放期间不联网。
local function page_image(page)
  local file = page.file
  if has_storage and file and file ~= "" then
    local ok, data = pcall(storage.read_file, file)
    if ok and type(data) == "string" and #data > 64 then
      return data
    end
    print("page image unreadable, fallback to url:", file)
  end
  return page.image or ""
end

-- 清"孤儿"插画：对应的 .lua 已经不在了（被裁掉的旧书 / 半路中断的书）。
-- 不能像旧版那样把别的书的 .b64 全删了——历史绘本重放要靠它们。
local function drop_orphan_files()
  if not has_storage then return end
  local ok, list = pcall(storage.listdir, BOOK_DIR)
  if not ok or type(list) ~= "table" then return end
  local files = {}
  for _, e in ipairs(list) do
    local name = (type(e) == "table" and e.name) or ""
    if #name > 0 then files[name] = true end
  end
  for name in pairs(files) do
    local slug = string.match(name, "^(.-)_p%d+%.b64$")
    if slug and not files[slug .. ".lua"] then
      pcall(storage.remove, BOOK_DIR .. "/" .. name)
    end
  end
end

-- 问服务端"这一页念完了吗"。服务端等设备回 client_out_audio_over（真播完），
-- 不是按字数估算——TTS 卡顿时画面就等着，不会声画不同步。
-- on_text 非空 = 开始念这一页；为空 = 只查状态。
local function page_audio(on_text, seq)
  local ok, st = pcall(ai.call, "picture_book_page_audio",
    { seq = seq, text = on_text or "", wait_ms = 1400 }, { timeout = 30000 })
  if not ok then return nil end
  return st
end

-- 念一页并等它真的播完。返回 (是否被按键跳过, 最后一次状态, 按键名)
-- 按键约定：A = 快进下一页，B = 不听了（立刻退出，不念结束语）
-- 注意：请求失败（超时/断线，page_audio 返回 nil）不能当成"念完了"——
-- 那样这一页会被静默跳过，用户只看到画面没声音。这里继续等，
-- 只有连续多次都问不到（约 17 秒）才放弃。
local function speak_page(text, seq)
  local st = page_audio(text, seq)
  local misses = 0
  while st ~= "done" and st ~= "failed" do
    local k = keys.poll()
    if k then return true, st, k end
    st = page_audio(nil, seq)
    if st == nil then
      misses = misses + 1
      if misses >= 12 then break end
      delay.delay_ms(300)
    else
      misses = 0
    end
  end
  return false, st
end

-- 显示一页：有图显示插画（本地解码 → LVGL 渲染），
-- 无图则铺深色背景作为纯文字页；文字统一交给 text 字段由固件画在底部文字栏。
local function show_page(page)
  local ok, err = device.command("show_image", {
    url = page_image(page),
    text = page.text or "",
    bg = string.format("%06X", page.bg or 0x101A2B),
  })
  if not ok then
    -- show_image 失败不能静默：把错误打到日志，便于服务端排查
    print("show_image failed:", err)
  end
end

-- 纯文字页（没有插画）：收尾提示用
local function show_text(text, bg)
  local ok, err = device.command("show_image", {
    url = "",
    text = text,
    bg = string.format("%06X", bg or 0x101A2B),
  })
  if not ok then
    print("show_text failed:", err)
  end
end

-- 播放前顺手清掉上次半路退出留下的孤儿插画（本次的刚写入，不能删）
drop_orphan_files()

sound.play("start")

for i = 1, #BOOK.pages do
  local page = BOOK.pages[i]
  show_page(page)

  -- 念这一页，并等设备回"真播完"才翻页（TTS 卡顿时画面就等着）
  local skipped, _st, key = speak_page(page.text, i)
  if key == "b" then
    -- B = 不听了：直接收尾回桌面，不念结束语、不联动下一本
    sound.play("key")
    delay.delay_ms(300)
    return
  end
  if skipped then
    sound.play("key")
    -- 把连按留下的多余按键事件吃干净，别让后面的页跟着一起被跳掉
    while keys.poll() do end
  end

  -- 每页读完立刻回收上一页的 base64 字符串/JSON 临时对象，
  -- 避免十几页的长绘本把 Lua 堆撑满
  collectgarbage("collect")
end

-- 收尾必须明确告诉用户"读完了"：以前脚本结束固件直接回桌面，
-- 用户分不清是放完了还是被中断了。
-- 循环播放时服务端会接着放下一本，所以先说一句问服务端要不要接。
local more = "stop"
local ok_ask, ans = pcall(ai.call, "picture_book_book_end",
  { phase = "ask" }, { timeout = 20000 })
if ok_ask and ans == "next" then more = "next" end

local ending
if more == "next" then
  ending = "《" .. BOOK.title .. "》读完啦，接着放下一本。不想听就按 B。"
else
  ending = "《" .. BOOK.title .. "》读完啦。想再听一本，就跟我说：讲个故事。"
end
show_text("读 完 啦\n\n" .. BOOK.title, 0x123024)
local _skip_end, _st_end, end_key = speak_page(ending, #BOOK.pages + 1)

-- 结束语真的播完了才叫服务端放下一本；期间按了 B 就到此为止
if more == "next" and end_key ~= "b" then
  pcall(ai.call, "picture_book_book_end", { phase = "done" }, { timeout = 20000 })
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
    image_gen: Callable | None = None,
) -> dict:
    """生成一本书稿（含插画图片 URL，不含脚本组装）。

    llm(prompt, system) -> 回复文本。注入而不是直接调用，方便离线测试。
    progress(msg) 用于把阶段写进任务状态，用户能在前端看到"正在画第 3 页"。
    image_gen(prompt, device_llm_config) -> (图片URL, 错误信息)。
      注入图像生成器，缺省时跳过插画（纯文字绘本降级）。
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
            if image_gen is None:
                page["art"] = []
                page["image_url"] = ""
                page["art_error"] = "未配置图像生成器"
                continue
            img_url, err = await image_gen(
                _art_prompt(page["scene"], f"#{page['bg']:06X}", idx, total),
                device_llm_config=None,
            )
            if err:
                page["art"] = []
                page["image_url"] = ""
                page["art_error"] = err[:80]
                logger.warning(f"[picture_book] 第 {idx} 页插画生成失败: {err}")
            else:
                page["art"] = []
                page["image_url"] = img_url
                page["art_error"] = ""
                logger.info(f"[picture_book] 第 {idx} 页插画已生成: {img_url}")
        except Exception as e:
            # 单页画不出来就退化成纯文字页，不拖垮整本书
            page["art"] = []
            page["image_url"] = ""
            page["art_error"] = str(e)[:80]
            logger.warning(f"[picture_book] 第 {idx} 页插画降级为纯文字: {e}")

    note("正在装到设备")
    return book
