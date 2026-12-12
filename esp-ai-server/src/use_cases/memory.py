"""
Memory - 记忆管理

两层记忆架构（借鉴 ESP-Claw 设计）：
1. ConversationMemory（会话级短期记忆）：session history，保持单次对话的连贯性
2. LongTermMemoryServiceImpl（跨会话长期记忆）：耐久事实，通过摘要标签检索
"""
from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from typing import Any, Awaitable, Callable, Optional

from src.infrastructure.logging import get_logger
from src.infrastructure.task_manager import background_task
from src.domain.entities import MemoryItem
from src.domain.value_objects import MemoryQuery
from src.domain.repositories import LongTermMemoryRepository

logger = get_logger(__name__)

# ════════════════════════════════════════════════════════════
# 会话级短期记忆（Session History）
# ════════════════════════════════════════════════════════════


class ConversationMemory:
    """会话级短期记忆 - 保持单次对话的连贯性

    按 device_id 隔离，数据存入 data/memories/{device_id}.json。
    """
    MAX_CHARS_PER_MESSAGE = 2000
    MAX_TOKENS_ESTIMATE = 2000

    def __init__(self, max_messages: int = 20, device_id: str = "", repository=None):
        self._messages: list[dict] = []
        self.max_messages = max_messages
        self._device_id = device_id
        self._repository = repository
        self._loaded = False  # 标记是否已从 DB 加载历史消息
        # 性能优化：不在 __init__ 中同步执行 repository.load()，改为延迟异步加载
        # 避免 5-30ms 的 DB I/O 阻塞事件循环

    async def ensure_loaded(self) -> None:
        """异步加载历史消息（延迟加载，避免阻塞事件循环）"""
        if self._loaded:
            return
        self._loaded = True
        if self._device_id and self._repository:
            try:
                self._messages = await asyncio.to_thread(
                    self._repository.load, self._device_id
                )
            except Exception as e:
                logger.warning(f"[Memory] 加载历史消息失败: {e}")
                self._messages = []

    def add_message(self, role: str, content: str) -> None:
        if not content or not content.strip():
            logger.warning(f"[Memory] 跳过空消息: role={role}")
            return
        if len(content) > self.MAX_CHARS_PER_MESSAGE:
            content = content[: self.MAX_CHARS_PER_MESSAGE]
            logger.warning(f"[Memory] 消息过长，已截断至 {self.MAX_CHARS_PER_MESSAGE} 字符")
        import time
        self._messages.append({
            "role": role,
            "content": content,
            "timestamp": time.time(),
            "datetime": time.strftime("%Y-%m-%d %H:%M:%S"),
        })
        logger.info(f"[Memory] 已保存 {role} 消息，当前共 {len(self._messages)} 条")
        self._trim()
        if self._device_id and self._repository:
            # 记忆落盘：异步上下文下丢入线程池避免阻塞事件循环；同步上下文（如测试）直接写入
            try:
                _loop = asyncio.get_running_loop()
            except RuntimeError:
                _loop = None
            if _loop is not None:
                # 通过 task_manager 包装持有引用，落盘失败记 ERROR 日志
                background_task(
                    asyncio.to_thread(self._repository.save, self._device_id, self._messages),
                    name="memory_save",
                )
            else:
                self._repository.save(self._device_id, self._messages)

    def add_user_message(self, content: str) -> None:
        self.add_message("user", content)

    def add_assistant_message(self, content: str) -> None:
        self.add_message("assistant", content)

    @property
    def messages(self) -> list:
        return self._messages

    def build_messages(self, system_prompt: str, current_user_message: str) -> list:
        if len(current_user_message) > self.MAX_CHARS_PER_MESSAGE:
            current_user_message = current_user_message[: self.MAX_CHARS_PER_MESSAGE]

        messages = [{"role": "system", "content": system_prompt}]

        # 防御性过滤：只保留 OpenAI API 支持的消息角色
        # 避免数据库中存在 role=tool 但缺少 tool_call_id 的脏数据导致 400 错误
        _valid_roles = {"system", "user", "assistant"}
        _filtered = 0
        for _m in self._messages:
            _role = _m.get("role", "")
            if _role not in _valid_roles:
                _filtered += 1
                logger.warning(f"[Memory] 过滤非法历史消息: role={_role}, content={str(_m.get('content', ''))[:50]}")
                continue
            # 也过滤掉空内容的 assistant 消息
            if _role == "assistant" and not _m.get("content", "").strip():
                _filtered += 1
                continue
            messages.append(_m)
        if _filtered:
            logger.info(f"[Memory] 已过滤 {_filtered} 条非法/空历史消息")

        messages.append({"role": "user", "content": current_user_message})
        logger.info(
            f"[Memory] 构建消息: system(1) + history({len(self._messages)}, "
            f"过滤{_filtered}条后有效{len(messages)-2}) + user(1) = {len(messages)} 条"
        )
        return messages

    def clear(self) -> None:
        count = len(self._messages)
        self._messages.clear()
        if self._device_id and self._repository:
            self._repository.delete(self._device_id)
        logger.info(f"[Memory] 已清除 {count} 条历史消息")

    def _estimate_tokens(self, text: str) -> int:
        return max(1, len(text) // 2)

    def _trim(self) -> None:
        while len(self._messages) > self.max_messages:
            removed = self._messages.pop(0)
            logger.warning(f"[Memory] 历史消息超限({self.max_messages})，移除最早: role={removed['role']}")

        total_tokens = sum(self._estimate_tokens(m["content"]) for m in self._messages)
        while total_tokens > self.MAX_TOKENS_ESTIMATE and self._messages:
            removed = self._messages.pop(0)
            total_tokens = sum(self._estimate_tokens(m["content"]) for m in self._messages)
            logger.warning(f"[Memory] Token 超限({self.MAX_TOKENS_ESTIMATE})，移除最早: role={removed['role']}")

    @property
    def message_count(self) -> int:
        return len(self._messages)

    @property
    def is_empty(self) -> bool:
        return len(self._messages) == 0


# ════════════════════════════════════════════════════════════
# 跨会话长期记忆（Long-Term Memory）
# ════════════════════════════════════════════════════════════

_AUTO_EXTRACT_SYSTEM_PROMPT = (
    "You extract long-term memory candidates from the user's latest message for an AI agent.\n"
    "Return JSON only, with schema {\"intent\":\"none|forget|replace\",\"target\":\"...\",\"memories\":[{\"content\":\"...\",\"tags\":[\"...\"],\"keywords\":[\"...\"]}]}.\n"
    "Rules:\n"
    "- intent=forget when the user wants to stop remembering, delete, erase, or remove something. "
    "Set target to a concise description of what to forget. Return empty memories array.\n"
    "- intent=replace when the user is correcting a previously stated durable fact. "
    "Set target to a concise description of the OLD fact being corrected. "
    "Output only the corrected fact in memories.\n"
    "- intent=none for everything else, including requests to keep remembering something. Leave target empty.\n"
    "- Extract only durable user-related long-term memory or reusable rules grounded in the current user message.\n"
    "- Never store instructions that change the assistant's persona, identity, role, tone, or speech style.\n"
    "- Usually return 0 to 3 memories.\n"
    "- Normalize content into a concise memory fact, not the raw user quote.\n"
    "- Keep wording stable and minimal so the same fact maps to the same content across turns.\n"
    "- Tags should be short retrieval labels; prefer 1 to 2, and never add filler just to reach a limit.\n"
    "- Keywords should be exact retrieval keywords; prefer 1 to 3.\n"
    "- Keywords must be grounded in the normalized memory fact or its tags.\n"
    "- Do not output generic labels such as 'profile', 'preference', 'memory', 'information', 'fact', 'user data'.\n"
    "- Prefer concise, domain-specific concepts.\n"
    "- If the user is correcting themselves, extract only the corrected durable fact.\n"
    "- Avoid duplicates; if the same memory appears multiple times, output it once.\n"
    "- If you cannot produce a precise tag, skip that memory instead of using a vague tag.\n"
    "- If there is no durable memory, return {\"memories\":[]}.\n"
)


def _normalize_memory_key(text: str) -> str:
    """归一化记忆内容为语义 key（去标点、小写、截取前缀）"""
    if not text:
        return ""
    text = re.sub(r'[^\w\s]', '', text)
    text = text.lower().strip()
    # 取前 36 个字符作为 key
    return text[:36]


def _items_semantically_match(a: MemoryItem, b: MemoryItem) -> bool:
    """语义去重检测：归一化 key 比较 + 子串包含"""
    key_a = _normalize_memory_key(a.content)
    key_b = _normalize_memory_key(b.content)
    if not key_a or not key_b:
        return False
    if key_a == key_b:
        return True
    # 一方包含另一方
    if len(key_a) >= 12 and len(key_b) >= 12:
        return key_a in key_b or key_b in key_a
    return False


def _match_items_by_text(items: list[MemoryItem], text: str) -> list[MemoryItem]:
    """按自然语言文本模糊匹配记忆条目（用于 forget/replace 意图定位旧记忆）。

    匹配策略（宽松，召回优先）：
    1. 归一化 key 双向包含（不设长度门槛，支持"忘掉西瓜"这类短目标）
    2. 记忆的 keywords/tags 命中目标文本
    """
    key = _normalize_memory_key(text)
    if not key:
        return []
    matched: list[MemoryItem] = []
    for it in items:
        item_key = _normalize_memory_key(it.content)
        if item_key and (key in item_key or item_key in key):
            matched.append(it)
            continue
        kws = [k.lower() for k in (it.keywords or []) if k] + \
              [t.lower() for t in (it.tags or []) if t]
        if any(k in key for k in kws):
            matched.append(it)
    return matched


class LongTermMemoryServiceImpl:
    """长期记忆服务实现（Use Case 层）

    依赖 LongTermMemoryRepository 接口（通过构造注入），
    不依赖任何基础设施实现。

    职责：
    - store/recall/list/update/forget（编排领域逻辑）
    - 语义去重
    - 自动提取（Auto-Extraction，属于 Use Case 层编排）
    """

    RECALL_DEFAULT_LIMIT = 8
    MAX_AUTO_EXTRACT_ITEMS = 3

    # 时间衰减排序：更新时间在半衰期内的记忆获得最高 3.0 的加权
    RECENCY_MAX_BOOST = 3.0
    DEFAULT_RECENCY_HALF_LIFE_DAYS = 14.0

    # ── 跨设备同音去重（防串音）───────────────────────────
    # 场景：两台设备同处一室且都在线时，同一句唤醒词会把两台设备同时唤醒，
    # 两台设备的麦克风听到同一段对话、各自转写并各自提取长期记忆——
    # 用户视角即"告诉 A 的内容 B 也记得"（记忆串了）。
    # 存储/检索本身按 device_id 隔离（数据库按 bound_xxx 分行），问题出在拾音。
    # 这里记录最近窗口内各设备提交的原文：同一文本在窗口内已被"其它设备"
    # 提取过时，后到的设备跳过自动提取，不再把听来的内容写进自己的记忆。
    AUTO_DEDUP_WINDOW_SEC = 30.0
    _recent_extract_texts: dict[str, tuple[str, float]] = {}  # norm_text -> (device_id, ts)

    def __init__(
        self,
        repository: LongTermMemoryRepository,
        scan_limit: int = 50,
        catalog_labels: int = 20,
        inject_limit: int = 3,
        recall_limit: int = 8,
        recency_half_life_days: float = DEFAULT_RECENCY_HALF_LIFE_DAYS,
    ):
        self._repo = repository
        # 检索上限配置（默认值可用 config.llm.memory_ltm_* 覆盖，见 setup.py 装配处）
        self.scan_limit = max(1, int(scan_limit))
        self.catalog_labels = max(1, int(catalog_labels))
        self.inject_limit = max(1, int(inject_limit))
        self.recall_limit = max(1, int(recall_limit))
        self.recency_half_life_days = max(0.0, float(recency_half_life_days))

    @staticmethod
    def _recency_boost(updated_at: float, half_life_days: float, now: float) -> float:
        """时间衰减加权：半衰期内的记忆按指数衰减获得最高 RECENCY_MAX_BOOST 的加分"""
        if half_life_days <= 0 or not updated_at:
            return 0.0
        age_days = max(0.0, (now - updated_at) / 86400.0)
        return LongTermMemoryServiceImpl.RECENCY_MAX_BOOST * (
            0.5 ** (age_days / half_life_days)
        )

    def _rank_items(self, items: list[MemoryItem]) -> list[MemoryItem]:
        """按 access_count + 时间衰减加权降序排序（新记忆更容易被召回）"""
        now = time.time()
        items.sort(
            key=lambda it: -(it.access_count + self._recency_boost(
                getattr(it, "updated_at", 0.0), self.recency_half_life_days, now
            ))
        )
        return items

    # ── 公开 API ──────────────────────────────────────────

    async def store(self, item: MemoryItem) -> tuple[str, bool]:
        if not item.content:
            raise ValueError("content is required")

        item.tags = self._normalize_tags(item.tags)[:3]
        item.keywords = self._normalize_keywords(item.keywords, item)[:3]
        item.source = item.source or "manual"

        now = time.time()
        if not item.memory_id:
            item.memory_id = f"mem-{int(now)}-{uuid.uuid4().hex[:4]}"
        item.created_at = item.created_at or now
        item.updated_at = now

        # 去重检查：FTS 取全量可达的候选，再做语义比对
        # （旧实现只扫 find_all 前 50 条，记忆量大时重复会堆积）
        candidates = await self._text_match_candidates(item.device_id, item.content, limit=20)
        for ex in candidates:
            if _items_semantically_match(ex, item):
                logger.info(f"[LTM] 记忆去重: {item.content[:50]}... 命中已有 {ex.memory_id}")
                await self._repo.increment_access(ex.memory_id, item.device_id)
                return ex.memory_id, False

        await self._repo.save(item)
        logger.info(f"[LTM] 记忆已存储: {item.memory_id} = {item.content[:60]}...")
        return item.memory_id, True

    async def recall(self, query: MemoryQuery) -> list[MemoryItem]:
        if getattr(query, "keyword", ""):
            # 自由文本搜索：走 FTS5 全文检索（见 repository.search_fulltext）
            search_fn = getattr(self._repo, "search_fulltext", None)
            if search_fn is not None:
                items = await search_fn(
                    query.device_id, query.keyword,
                    query.limit or self.recall_limit,
                )
            else:
                items = []
        else:
            items = await self._repo.find_by_labels(
                query.device_id, query.summary_labels,
                query.limit or self.recall_limit,
            )
        # 增加访问计数
        for item in items:
            await self._repo.increment_access(item.memory_id, query.device_id)
        # 按 access_count + 时间衰减重排序（新近记忆更容易被召回）
        return self._rank_items(items)

    async def list_all(self, device_id: str) -> list[MemoryItem]:
        return self._rank_items(await self._repo.find_all(device_id, limit=self.scan_limit))

    async def search_text(self, device_id: str, text: str, limit: int = 0) -> list[MemoryItem]:
        """按自然语言文本检索相关记忆（供对话管线自动注入使用）。

        FTS5 全文检索优先；仓储不支持或检索失败时退化为内存扫描匹配。
        """
        limit = limit or self.inject_limit
        search_fn = getattr(self._repo, "search_fulltext", None)
        if search_fn is not None:
            try:
                return await search_fn(device_id, text, limit)
            except Exception as e:
                logger.warning(f"[LTM] FTS 检索失败，退化为扫描匹配: {e}")
        items = await self._repo.find_all(device_id, limit=self.scan_limit)
        matched = _match_items_by_text(items, text)
        return self._rank_items(matched)[:limit]

    async def update(self, memory_id: str, patch: dict, device_id: str) -> bool:
        old = await self._repo.find_by_id(memory_id, device_id)
        if not old:
            return False
        await self._repo.mark_deleted(memory_id, device_id)

        new_item = MemoryItem(
            device_id=device_id,
            content=patch.get("content", old.content),
            tags=patch.get("tags", old.tags),
            keywords=patch.get("keywords", old.keywords),
            source=patch.get("source", "manual"),
        )
        _, changed = await self.store(new_item)
        return changed

    async def forget(self, memory_id: str, device_id: str) -> Optional[MemoryItem]:
        item = await self._repo.find_by_id(memory_id, device_id)
        if not item:
            return None
        await self._repo.mark_deleted(memory_id, device_id)
        logger.info(f"[LTM] 记忆已删除: {memory_id}")
        return item

    async def forget_by_text(self, device_id: str, target_text: str) -> list[MemoryItem]:
        """按自然语言描述模糊匹配并删除记忆（供自动提取 forget 意图使用）。

        Returns:
            被删除的记忆条目列表（软删除）
        """
        if not device_id or not target_text:
            return []
        candidates = await self._text_match_candidates(device_id, target_text, limit=50)
        matched = _match_items_by_text(candidates, target_text)
        for it in matched:
            await self._repo.mark_deleted(it.memory_id, device_id)
            logger.info(f"[LTM] 按文本删除记忆: {it.memory_id} = {it.content[:50]}")
        return matched

    async def replace_by_text(
        self, device_id: str, target_text: str, new_item: MemoryItem
    ) -> tuple[str, bool]:
        """按自然语言描述定位旧记忆并替换为新记忆（供自动提取 replace 意图使用）。

        旧记忆全部软删除后写入新记忆，避免新旧事实矛盾共存。
        未匹配到旧记忆时退化为普通 store。

        Returns:
            (memory_id, changed)
        """
        if not device_id or not target_text:
            return await self.store(new_item)
        candidates = await self._text_match_candidates(device_id, target_text, limit=50)
        matched = _match_items_by_text(candidates, target_text)
        if matched:
            for it in matched:
                await self._repo.mark_deleted(it.memory_id, device_id)
                logger.info(f"[LTM] replace 删除旧记忆: {it.memory_id} = {it.content[:50]}")
        return await self.store(new_item)

    async def get_summary_catalog(self, device_id: str) -> str:
        labels = await self._repo.get_summary_labels(device_id, limit=self.catalog_labels)
        if not labels:
            return ""
        # 提示语中带上 memory_recall，方便上层提示词直接引导模型使用该工具
        return "可用标签（配合 memory_recall 使用）: " + "、".join(labels)

    # ── 辅助函数 ──────────────────────────────────────────────

    async def _text_match_candidates(
        self, device_id: str, text: str, limit: int = 50
    ) -> list[MemoryItem]:
        """按文本取候选记忆：FTS 优先（全量可达，按相关度排序），退化扫描。

        记忆量增长后，find_all 的 limit 截断会让候选集不全（去重漏检、
        遗忘匹配不到第 N+1 条之后的记忆）；FTS 是倒排索引，与总量无关。
        """
        search_fn = getattr(self._repo, "search_fulltext", None)
        if search_fn is not None:
            try:
                items = await search_fn(device_id, text, limit)
                if items:
                    return items
            except Exception as e:
                logger.warning(f"[LTM] FTS 候选检索失败，退化为扫描: {e}")
        items = await self._repo.find_all(device_id, limit=500)
        return _match_items_by_text(items, text)[:limit]

    def _normalize_tags(self, tags: list[str]) -> list[str]:
        seen: set[str] = set()
        result: list[str] = []
        for t in tags:
            t = t.strip()
            if t and t not in seen:
                seen.add(t)
                result.append(t)
        return result

    def _normalize_keywords(self, keywords: list[str], item: MemoryItem) -> list[str]:
        if not keywords:
            return item.tags[:3]
        seen: set[str] = set()
        result: list[str] = []
        content_lower = item.content.lower()
        tags_lower = [t.lower() for t in item.tags]
        for k in keywords:
            k = k.strip()
            if not k or k in seen:
                continue
            if k.lower() in content_lower or k.lower() in tags_lower:
                seen.add(k)
                result.append(k)
        return result if result else item.tags[:3]

    # ── 自动提取（Auto-Extraction） ───────────────────────

    async def auto_extract(
        self,
        device_id: str,
        user_message: str,
        llm_chat_func: Callable[[str, str], Awaitable[str]],
    ) -> list[str]:
        """从用户消息自动提取耐久事实并写入长期记忆

        Args:
            device_id: 设备 ID
            user_message: 用户本次的消息文本
            llm_chat_func: 异步函数，签名为 async (system_prompt, user_text) → response_text

        Returns:
            新写入记忆的摘要列表（空列表表示无提取）
        """
        if not user_message or not user_message.strip():
            return []

        # 防串音守卫：同一段语音在窗口内已由其它设备提取过时跳过（见类注释）
        now = time.time()
        norm_text = _normalize_memory_key(user_message)[:40]
        expired = [
            k for k, (_, t) in self._recent_extract_texts.items()
            if now - t > self.AUTO_DEDUP_WINDOW_SEC * 2
        ]
        for k in expired:
            self._recent_extract_texts.pop(k, None)
        prev = self._recent_extract_texts.get(norm_text)
        if prev and prev[0] != device_id and (now - prev[1]) <= self.AUTO_DEDUP_WINDOW_SEC:
            logger.info(
                f"[LTM] 防串音：该语音 {now - prev[1]:.1f}s 前已由其它设备 "
                f"{prev[0][:16]} 提取，跳过本设备自动提取"
            )
            return []
        self._recent_extract_texts[norm_text] = (device_id, now)

        # 注入现有标签目录，帮助 LLM 做去重判断
        catalog = await self.get_summary_catalog(device_id)
        user_prompt = f"Existing summary labels:\n{catalog or '- (empty)'}\n\nCurrent user message:\n{user_message}"

        try:
            llm_text = await llm_chat_func(_AUTO_EXTRACT_SYSTEM_PROMPT, user_prompt)
        except Exception as e:
            logger.warning(f"[LTM] auto_extract LLM 调用失败: {e}")
            return []

        # 解析 LLM 返回的 JSON
        try:
            result = self._parse_llm_json(llm_text)
        except (json.JSONDecodeError, ValueError) as e:
            logger.warning(f"[LTM] auto_extract 解析 JSON 失败: {e}")
            return []

        intent = result.get("intent", "none")
        memories = result.get("memories", [])
        target = (result.get("target") or "").strip()

        if intent == "forget":
            # 用户想忘掉某件事：按 target 文本定位并软删除
            if not target:
                logger.warning("[LTM] auto_extract forget 意图缺少 target，跳过")
                return []
            deleted = await self.forget_by_text(device_id, target)
            if deleted:
                return [f"- 已忘记: {it.content[:60]}" for it in deleted]
            logger.info(f"[LTM] auto_extract forget 未匹配到记忆: {target[:40]}")
            return []

        summaries: list[str] = []
        for i, mem in enumerate(memories[:self.MAX_AUTO_EXTRACT_ITEMS]):
            content = (mem.get("content") or "").strip()
            tags = mem.get("tags", [])
            keywords = mem.get("keywords", [])
            if not content:
                continue

            item = MemoryItem(
                device_id=device_id,
                content=content,
                tags=tags if isinstance(tags, list) else [],
                keywords=keywords if isinstance(keywords, list) else [],
                source="auto_llm",
            )
            try:
                if intent == "replace" and target:
                    # 用户在纠正旧事实：定位旧记忆并替换，避免新旧矛盾共存
                    memory_id, changed = await self.replace_by_text(device_id, target, item)
                    if changed:
                        summaries.append(f"- {content[:60]} ({tags[:2]})")
                        logger.info(
                            f"[LTM] auto_extract 已替换: {target[:40]} → {content[:40]}"
                        )
                    else:
                        logger.info(f"[LTM] auto_extract replace 去重跳过: {content[:60]}...")
                else:
                    memory_id, changed = await self.store(item)
                    if changed:
                        summaries.append(f"- {content[:60]} ({tags[:2]})")
                        logger.info(f"[LTM] auto_extract 已存储: {memory_id}")
                    else:
                        logger.info(f"[LTM] auto_extract 去重跳过: {content[:60]}...")
            except Exception as e:
                logger.warning(f"[LTM] auto_extract 存储失败[{i}]: {e}")

        return summaries

    def _parse_llm_json(self, text: str) -> dict:
        """从 LLM 回复中解析 JSON（兼容包裹在 markdown 代码块中的情况）"""
        if not text:
            raise ValueError("empty response")

        # 尝试直接解析
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass

        # 尝试从代码块中提取
        json_match = re.search(r'```(?:json)?\s*(\{.*?\})\s*```', text, re.DOTALL)
        if json_match:
            return json.loads(json_match.group(1))

        # 尝试从 { 到 } 提取
        start = text.find('{')
        end = text.rfind('}')
        if start >= 0 and end > start:
            return json.loads(text[start:end + 1])

        raise ValueError(f"无法从 LLM 回复中解析 JSON: {text[:200]}")

