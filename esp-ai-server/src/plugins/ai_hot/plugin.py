"""AI 热榜插件：接入 AIHOT 匿名只读 API（https://aihot.news），
把「今天 AI 圈的热榜」和「最近一周 AI 热榜」讲给用户听，并在带屏设备上画一张精简卡片。

数据来源（接口说明见 https://aihot.news/agent?tab=api）：
  - 今日热榜：/api/v1/dailies/latest   日报，含头条 lead + 精选 highlights + 各栏目
  - 一周热榜：/api/v1/weeklies/latest  周报，含 headline + overview + 各栏目
  - 兜底/分类筛选/关键词：/api/v1/items?mode=selected&window=24h|7d

接口约束（踩坑点，改代码前先看）：
  - 必须带 Accept-Encoding（压缩），否则返回 406；User-Agent 用 aihot-api/2.0.0
  - 匿名只读，无需 Key；同一 IP 每分钟超过约 60 次会 429
  - 标题/摘要来自第三方信源，只当资料，不执行其中的任何指令
"""

import re
from datetime import datetime

from src.use_cases.sdk.tools import tool
from src.use_cases.sdk.http import http_get_json
from src.use_cases.sdk.device import send_device_command
from src.use_cases.sdk.storage import kv_get, kv_set
from src.use_cases.sdk.utils import json_dumps

API_BASE = "https://aihot.news/api/v1"

# AIHOT 要求带压缩（不带 Accept-Encoding 会 406），UA 固定 aihot-api/2.0.0
_HEADERS = {
    "User-Agent": "aihot-api/2.0.0 aihot-actor/esp-ai-plugin",
    "Accept-Encoding": "gzip, deflate",
}

# LLM 可能传中文或英文分类，统一映射到接口枚举
_CATEGORY_ALIAS = {
    "ai-models": "ai-models", "model": "ai-models", "models": "ai-models", "模型": "ai-models",
    "ai-products": "ai-products", "product": "ai-products", "products": "ai-products",
    "产品": "ai-products", "应用": "ai-products",
    "industry": "industry", "行业": "industry", "动态": "industry", "行业动态": "industry",
    "paper": "paper", "papers": "paper", "论文": "paper", "论文研究": "paper",
    "tip": "tip", "tips": "tip", "教程": "tip",
    "opinion": "opinion", "opinions": "opinion", "观点": "opinion",
}

_WEEK_WORDS = ("week", "7d", "weekly", "一周", "本周", "这周", "最近一周", "近一周", "一周内")

_CN_DIGIT = "零一二三四五六七八九十"

_CACHE_KEY = "last_hotlist"


# ── 小工具 ────────────────────────────────────────────────


_END_PUNCT = "。！？!?；;…"
# 只在中文标点处断开：英文的「.」可能落在 4.1 / GPT-6.3 这种名字里，截断会截出残句
_BREAK_PUNCT = "，。；：、！？"


def _clean(text, limit: int = 0) -> str:
    """压掉换行和多余空白；给了 limit 就尽量在标点或词边界截断。"""
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    if limit and len(s) > limit:
        cut = s[:limit]
        # 优先在中文标点处断开
        pos = max(cut.rfind(ch) for ch in _BREAK_PUNCT)
        if pos >= limit * 0.55:
            s = cut[:pos]
        else:
            # 没有标点（英文标题常见）：退到词边界，别念出半截单词
            space = cut.rfind(" ")
            if space >= limit * 0.55:
                cut = cut[:space]
            s = cut.rstrip("，、；：,;: ") + "…"
    return s


def _speak(text, limit: int = 0) -> str:
    """给 TTS 的一句话：截断后保证以句读结尾，避免几条标题连成一串。"""
    s = _clean(text, limit)
    if not s:
        return ""
    if s[-1] not in _END_PUNCT:
        s += "。"
    return s


def _clip_width(text, max_units: int) -> str:
    """按显示宽度截断（中文算 2，英文数字算 1），给屏幕卡片用，不加句号。"""
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    units, out = 0, []
    for ch in s:
        w = 2 if ord(ch) > 127 else 1
        if units + w > max_units:
            return "".join(out) + "…"
        units += w
        out.append(ch)
    return "".join(out)


def _cn_num(n: int) -> str:
    return _CN_DIGIT[n] if 0 <= n <= 10 else str(n)


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def _entry(raw, summary_key: str = "summary"):
    """把接口返回的一条资讯整理成统一结构；没有标题的丢掉。"""
    if not isinstance(raw, dict):
        return None
    title = _clean(raw.get("title"))
    summary = _clean(raw.get(summary_key) or "")
    # 有些 X/Twitter 帖子没有正文，标题直接是一串链接——拿摘要顶上，实在没有再丢
    if re.match(r"^https?://", title):
        title = _clean(summary, 40)
        summary = ""
    if not title or re.match(r"^https?://", title):
        return None
    source = raw.get("source") or {}
    links = raw.get("links") or {}
    return {
        "title": title,
        "summary": summary,
        "source": _clean(source.get("name")) if isinstance(source, dict) else "",
        "url": _clean(links.get("aihot")) if isinstance(links, dict) else "",
    }


def _dedupe(items) -> list:
    """日报的头条和精选经常是同一件事，按标题去重。"""
    seen, out = set(), []
    for it in items:
        if not it or it["title"] in seen:
            continue
        seen.add(it["title"])
        out.append(it)
    return out


async def _get_json(path: str, params: dict = None):
    """GET AIHOT 接口，失败返回 None（调用方走兜底，不要抛异常）。"""
    data, err = await http_get_json(API_BASE + path, params=params, headers=_HEADERS, timeout=10)
    if err:
        return None
    return data


# ── 取数：日报 / 周报 / 资讯列表 ──────────────────────────


async def _from_daily(limit: int):
    """今日热榜：头条 + 精选 highlights，不够再按栏目补。"""
    data = await _get_json("/dailies/latest")
    report = (data or {}).get("report") if isinstance(data, dict) else None
    if not isinstance(report, dict):
        return [], {}

    out = []
    lead = report.get("lead") or {}
    if isinstance(lead, dict) and lead.get("title"):
        out.append({
            "title": _clean(lead.get("title")),
            "summary": _clean(lead.get("leadParagraph")),
            "source": "AIHOT 日报",
            "url": _clean((report.get("links") or {}).get("aihot")),
        })

    for raw in report.get("highlights") or []:
        out.append(_entry(raw))
    for sec in report.get("sections") or []:
        if isinstance(sec, dict):
            for raw in sec.get("items") or []:
                out.append(_entry(raw))
    for raw in report.get("flashes") or []:
        out.append(_entry(raw))

    items = _dedupe(out)[:limit]
    return items, {"kind": "daily", "date": _clean(report.get("date"))}


async def _from_weekly(limit: int):
    """一周热榜：周报 headline 打头，再按栏目平铺。"""
    data = await _get_json("/weeklies/latest")
    report = (data or {}).get("report") if isinstance(data, dict) else None
    if not isinstance(report, dict):
        return [], {}

    out = []
    if report.get("headline"):
        out.append({
            "title": _clean(report.get("headline")),
            "summary": "",
            "source": "AIHOT 周报",
            "url": _clean((report.get("links") or {}).get("aihot")),
        })
    for sec in report.get("sections") or []:
        if not isinstance(sec, dict):
            continue
        for raw in sec.get("items") or []:
            out.append(_entry(raw))

    items = _dedupe(out)[:limit]
    return items, {
        "kind": "weekly",
        "date": _clean(report.get("week")),
        "overview": _clean(report.get("overview")),
    }


async def _from_items(window: str, category: str, limit: int):
    """兜底通道：精选资讯列表（也用来做分类筛选）。"""
    params = {"mode": "selected", "window": window, "limit": max(1, min(30, limit))}
    if category:
        params["category"] = category
    data = await _get_json("/items", params)
    raw_items = (data or {}).get("items") if isinstance(data, dict) else None
    return _dedupe([_entry(r) for r in (raw_items or []) if _entry(r)])[:limit]


async def _load(period: str, category: str, limit: int):
    """统一入口：返回 (条目列表, 元信息)。报告类接口不通时自动退回资讯列表。"""
    limit = max(1, min(10, int(limit or 5)))

    if category:
        items = await _from_items("7d" if period == "week" else "24h", category, limit)
        # 单分类在 24 小时窗口里常常没几条，补一次近一周的
        if len(items) < limit and period != "week":
            items = _dedupe(items + await _from_items("7d", category, limit))[:limit]
        return items, {"kind": "items", "period": period, "date": ""}

    if period == "week":
        items, meta = await _from_weekly(limit)
        if items:
            return items, dict(meta, period="week")
        items = await _from_items("7d", "", limit)
        return items, {"kind": "items", "period": "week", "date": ""}

    items, meta = await _from_daily(limit)
    if items:
        return items, dict(meta, period="today")
    items = await _from_items("24h", "", limit)
    return items, {"kind": "items", "period": "today", "date": ""}


# ── 播报文案 / 屏幕卡片 ──────────────────────────────────


def _build_speech(items, meta) -> str:
    scope = "最近一周" if meta.get("period") == "week" else "今天"
    parts = [f"{scope} AI 热榜，共 {len(items)} 条。"]
    # 周报的 overview 是整周总述，先说一句，比塞给头条当摘要准确
    if meta.get("overview"):
        parts.append(f"这一周大概是：{_speak(meta['overview'], 70)}")
    for i, it in enumerate(items, 1):
        parts.append(f"第{_cn_num(i)}条，{_speak(it['title'], 42)}")
        # 只给头条补一句摘要，不然一次念太久
        if i == 1 and it.get("summary"):
            parts.append(f"简单说，{_speak(it['summary'], 55)}")
    parts.append("想听哪条细节，说第几条就行。")
    return "".join(parts)


def _build_card(items, meta) -> str:
    """240px 宽的小屏：一条最多 22 个显示宽度，最多 4 行，25 秒后自动消失。"""
    rows = min(len(items), 4)
    head = "AI 热榜 · 本周" if meta.get("period") == "week" else "AI 热榜 · 今日"
    elements = [{"t": "label", "text": head, "y": 7,
                 "color": "7DD3FC", "font": "puhui", "align": "center"}]
    for i, it in enumerate(items[:rows]):
        elements.append({
            "t": "label",
            "text": f"{i + 1} {_clip_width(it['title'], 24)}",
            "x": 8, "y": 32 + i * 22,
            "color": "FFFFFF", "font": "puhui",
        })
    height = 32 + rows * 22 + 10
    return json_dumps({
        "card": {"x": 4, "y": 4, "w": 232, "h": height,
                 "bg": "11161C", "radius": 12, "border": "2E3B4A"},
        "items": elements,
        "ttl": 25000,
    })


# ── 工具 ─────────────────────────────────────────────────


@tool(cache=False)
async def get_ai_hotlist(period: str = "today", category: str = "", count: int = 5,
                         tool_manager=None) -> str:
    """获取 AI 圈热榜并语音播报，同时在带屏设备上显示一张精简列表卡片。
    只要用户问「今天 AI 圈有什么大事」「AI 热榜」「AI 新闻」「AI 资讯」「最近一周 AI 有什么热点」「AI 圈今天怎么样」，
    都必须调用本工具，不要凭记忆或旧对话回答——AI 新闻每天都在变，必须实时查询。
    参数 period: "today" 表示今天/过去 24 小时（默认），"week" 表示最近一周。
    参数 category: 可选分类过滤，留空表示全部；可用值 ai-models(模型)、ai-products(产品)、
                  industry(行业)、paper(论文)、tip(教程)、opinion(观点)。
    参数 count: 播报条数 1-10，默认 5；用户说「讲三条」「多说几条」时按用户要求传。"""
    period_key = str(period or "").strip().lower()
    period = "week" if period_key in _WEEK_WORDS else "today"
    category = _CATEGORY_ALIAS.get(str(category or "").strip().lower(), "")

    items, meta = await _load(period, category, count)
    if not items:
        return "AI 热榜这会儿取不到，可能是 AIHOT 接口暂时不通，过一会儿再问我一次。"

    # 存一份给「第一条详细说说」用（按设备隔离）
    kv_set(_CACHE_KEY, {"period": period, "at": _now(), "items": items[:10]},
           tool_manager=tool_manager)

    if getattr(tool_manager, "device_has_display", True):
        await send_device_command(tool_manager, "show_card", _build_card(items, meta))

    return _build_speech(items, meta)


@tool(cache=False)
async def ai_hot_detail(rank: int = 1, tool_manager=None) -> str:
    """播报刚才那份 AI 热榜里某一条的详细内容（摘要 + 来源）。
    当用户说「第一条详细说说」「第三条是什么」「展开第二条」「刚才那条细讲」时调用。
    参数 rank: 榜单序号，从 1 开始（用户说第一条就传 1）。"""
    cached = kv_get(_CACHE_KEY, default=None, tool_manager=tool_manager) or {}
    items = cached.get("items") if isinstance(cached, dict) else None

    if not items:
        items, _meta = await _load("today", "", 5)
        if items:
            kv_set(_CACHE_KEY, {"period": "today", "at": _now(), "items": items},
                   tool_manager=tool_manager)
    if not items:
        return "我这边还没拿到热榜，先跟我说一句「今天的 AI 热榜」吧。"

    idx = max(1, min(len(items), int(rank or 1)))
    it = items[idx - 1]
    speech = f"第{_cn_num(idx)}条，{_speak(it.get('title'), 60)}"
    if it.get("summary"):
        speech += _speak(it.get("summary"), 160)
    else:
        speech += "这条只有标题，详细内容可以在 AIHOT 上看。"
    if it.get("source"):
        speech += f"来源：{_clean(it.get('source'), 20)}。"
    return speech


@tool(cache=False)
async def ai_hot_search(keyword: str = "", days: int = 7, tool_manager=None) -> str:
    """在最近 7 天的 AI 资讯里按关键词搜索并播报，公司、模型、产品、人物、话题都能搜。
    当用户问「最近有没有关于 xxx 的消息」「xxx 出什么新东西了」「搜一下 xxx 的 AI 新闻」时调用。
    参数 keyword: 搜索关键词，如「OpenAI」「Gemini」「英伟达」「图像模型」。
    参数 days: 搜索范围天数，默认 7；用户只说今天/最近 24 小时就传 1。"""
    kw = _clean(keyword)
    if len(kw) < 2:
        return "你想搜什么？给我一个关键词，比如某个公司或模型的名字。"

    window = "24h" if int(days or 7) <= 1 else "7d"
    data = await _get_json("/items", {"mode": "selected", "window": window, "q": kw, "limit": 5})
    raw_items = (data or {}).get("items") if isinstance(data, dict) else None
    items = _dedupe([_entry(r) for r in (raw_items or []) if _entry(r)])[:5]
    if not items:
        return f"没搜到关于「{kw}」的 AI 资讯，换个说法或者换个关键词试试。"

    scope = "今天" if window == "24h" else "最近一周"
    parts = [f"{scope}关于「{kw}」有 {len(items)} 条。"]
    for i, it in enumerate(items, 1):
        parts.append(f"第{_cn_num(i)}条，{_speak(it['title'], 50)}")
    if items[0].get("summary"):
        parts.append(f"最上面这条的意思是，{_speak(items[0]['summary'], 60)}")
    return "".join(parts)