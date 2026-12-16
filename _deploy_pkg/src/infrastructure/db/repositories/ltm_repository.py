"""长期记忆仓储（SQL 实现，阶段 2：仓储层）

替代 ``JsonLongTermMemoryRepository``，使用 SQLAlchemy 异步会话。

- CRUD 模式（UPDATE in place），替代 JSONL 的 Event-Sourcing
- ``save`` 使用 SQLite UPSERT（INSERT ... ON CONFLICT DO UPDATE）
- ``_update_indexes_incremental`` 增量维护 ``summary_labels`` + ``keyword_index`` 两张索引表
- ``MemoryItem`` <-> ``LongTermMemoryRecordModel`` 相互转换

替代项：
- ``src/infrastructure/memory_repository.py`` 中的 ``JsonLongTermMemoryRepository``
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import delete, select, text as sql_text, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.domain.entities import MemoryItem
from src.domain.repositories import LongTermMemoryRepository
from src.infrastructure.db.models.memory import (
    LongTermMemoryKeywordIndexModel,
    LongTermMemoryRecordModel,
    LongTermMemorySummaryLabelModel,
)
from src.infrastructure.db.session import get_session_ctx
from src.infrastructure.logging import get_logger

logger = get_logger(__name__)


# ============================================================
# MemoryItem <-> LongTermMemoryRecordModel 转换
# ============================================================

def _model_to_item(model: LongTermMemoryRecordModel) -> MemoryItem:
    """将 ORM 模型转换为 MemoryItem 实体。"""
    return MemoryItem(
        memory_id=model.memory_id,
        device_id=model.device_id,
        content=model.content,
        tags=list(model.tags or []),
        keywords=list(model.keywords or []),
        source=model.source or "manual",
        created_at=model.created_at,
        updated_at=model.updated_at,
        access_count=model.access_count,
        deleted=model.deleted,
    )


def _item_to_fields(item: MemoryItem) -> dict:
    """将 MemoryItem 实体转换为 ORM 字段字典（不含 memory_id 主键）。"""
    return {
        "device_id": item.device_id,
        "content": item.content,
        "tags": list(item.tags or []),
        "keywords": list(item.keywords or []),
        "source": item.source or "manual",
        "access_count": item.access_count,
        "deleted": item.deleted,
        "created_at": item.created_at,
        "updated_at": item.updated_at,
    }


def _now_ts() -> float:
    """当前 UTC 时间戳（秒）"""
    return datetime.now(timezone.utc).timestamp()


# ============================================================
# FTS5 全文检索（中文二元组分词，unicode61 tokenizer）
# ============================================================

_FTS_TABLE_DDL = (
    "CREATE VIRTUAL TABLE IF NOT EXISTS long_term_memory_fts USING fts5("
    "memory_id UNINDEXED, device_id UNINDEXED, seg)"
)

_CJK_RANGES = ((0x4E00, 0x9FFF), (0x3400, 0x4DBF), (0xF900, 0xFAFF))


def _is_cjk(ch: str) -> bool:
    cp = ord(ch)
    return any(lo <= cp <= hi for lo, hi in _CJK_RANGES)


def _segment(text_in: str) -> str:
    """为 FTS5(unicode61) 生成可检索文本。

    unicode61 会把连续中文整句当成单个 token，导致无法子串匹配；
    这里把 CJK 连续串按二元组切分（单字串保留原字），ASCII 词原样保留，
    使任意 ≥2 字的中文查询都能命中。查询文本与索引文本用同一套切分。
    """
    if not text_in:
        return ""
    tokens: list[str] = []
    cjk_buf: list[str] = []
    ascii_buf: list[str] = []

    def flush_cjk() -> None:
        if not cjk_buf:
            return
        if len(cjk_buf) == 1:
            tokens.append(cjk_buf[0])
        else:
            for i in range(len(cjk_buf) - 1):
                tokens.append(cjk_buf[i] + cjk_buf[i + 1])
        cjk_buf.clear()

    def flush_ascii() -> None:
        if ascii_buf:
            tokens.append("".join(ascii_buf))
            ascii_buf.clear()

    for ch in text_in:
        if _is_cjk(ch):
            flush_ascii()
            cjk_buf.append(ch)
        elif ch.isalnum():
            flush_cjk()
            ascii_buf.append(ch)
        else:
            flush_cjk()
            flush_ascii()
    flush_cjk()
    flush_ascii()
    return " ".join(t for t in tokens if t)


def _seg_for_fields(fields: dict) -> str:
    """由字段字典生成索引/同步用分段文本（content + tags + keywords）"""
    parts = [
        fields.get("content") or "",
        " ".join(fields.get("tags") or []),
        " ".join(fields.get("keywords") or []),
    ]
    return _segment(" ".join(parts))


# ============================================================
# SqlLongTermMemoryRepository
# ============================================================

class SqlLongTermMemoryRepository(LongTermMemoryRepository):
    """长期记忆 SQL 仓储（异步）

    实现 ``LongTermMemoryRepository`` 接口，使用异步会话（``get_session_ctx``）。

    存储布局：
    - ``long_term_memory_records``：记忆主表（CRUD 模式，UPDATE in place）
    - ``long_term_memory_summary_labels``：摘要标签索引（tags[:3] 聚合）
    - ``long_term_memory_keyword_index``：关键词倒排索引
    """

    # ============================================================
    # 领域接口实现
    # ============================================================

    async def save(self, item: MemoryItem) -> None:
        """保存一条记忆条目（UPSERT + 索引重建）。

        - 新记忆：INSERT
        - 已存在记忆：UPDATE 所有字段（``created_at`` 保留，``updated_at`` 刷新）
        """
        if not item.memory_id or not item.device_id:
            return
        fields = _item_to_fields(item)
        # 构造 UPSERT 语句
        stmt = sqlite_insert(LongTermMemoryRecordModel).values(
            memory_id=item.memory_id, **fields
        )
        # ON CONFLICT DO UPDATE：更新所有字段，但保留 created_at
        update_cols = {
            k: getattr(stmt.excluded, k)
            for k in fields.keys()
            if k != "created_at"
        }
        update_cols["updated_at"] = _now_ts()
        stmt = stmt.on_conflict_do_update(
            index_elements=["memory_id"],
            set_=update_cols,
        )
        async with get_session_ctx() as session:
            # 取旧记录的 tags/keywords 供增量索引维护（记录此前必须活跃才计入）
            old = (
                await session.execute(
                    select(LongTermMemoryRecordModel).where(
                        LongTermMemoryRecordModel.memory_id == item.memory_id,
                        LongTermMemoryRecordModel.device_id == item.device_id,
                    )
                )
            ).scalar_one_or_none()
            was_active = old is not None and not old.deleted
            old_tags = list(old.tags or []) if was_active else []
            old_keywords = list(old.keywords or []) if was_active else []
            await session.execute(stmt)
            active = not item.deleted
            await self._update_indexes_incremental(
                session, item.device_id, item.memory_id,
                old_tags, old_keywords,
                list(item.tags or []), list(item.keywords or []),
                active,
            )
            # FTS5 索引同步（UPSERT = 先删旧行再插新行）
            # 注意：只建表，不做计数校验——事务内在途变更会让计数永远差 1
            await self._ensure_fts_table(session)
            await session.execute(
                sql_text("DELETE FROM long_term_memory_fts WHERE memory_id = :m"),
                {"m": item.memory_id},
            )
            if active:
                await session.execute(
                    sql_text(
                        "INSERT INTO long_term_memory_fts(memory_id, device_id, seg) "
                        "VALUES (:m, :d, :s)"
                    ),
                    {
                        "m": item.memory_id,
                        "d": item.device_id,
                        "s": _seg_for_fields(fields),
                    },
                )

    async def find_by_labels(
        self,
        device_id: str,
        summary_labels: tuple[str, ...],
        limit: int,
    ) -> list[MemoryItem]:
        """按摘要标签查找记忆，按 access_count 降序。

        - ``summary_labels`` 为空时返回所有活跃记忆
        - 否则返回 tags 包含任一标签的活跃记忆
        - ``limit=0`` 时使用默认值 8
        """
        if not device_id:
            return []
        async with get_session_ctx() as session:
            result = await session.execute(
                select(LongTermMemoryRecordModel).where(
                    LongTermMemoryRecordModel.device_id == device_id,
                    LongTermMemoryRecordModel.deleted.is_(False),
                )
            )
            rows = result.scalars().all()
            # 按标签过滤（匹配记录的任意 tag，与 JSON 实现一致）
            if summary_labels:
                rows = [
                    r for r in rows
                    if any(lb in (r.tags or []) for lb in summary_labels)
                ]
            # 按 access_count 降序
            rows.sort(key=lambda r: -r.access_count)
            effective_limit = limit or 8
            return [_model_to_item(r) for r in rows[:effective_limit]]

    async def find_all(self, device_id: str, limit: int = 50) -> list[MemoryItem]:
        """列出设备全部活跃记忆（默认最多 50 条），按 access_count 降序。"""
        if not device_id:
            return []
        async with get_session_ctx() as session:
            result = await session.execute(
                select(LongTermMemoryRecordModel).where(
                    LongTermMemoryRecordModel.device_id == device_id,
                    LongTermMemoryRecordModel.deleted.is_(False),
                ).order_by(LongTermMemoryRecordModel.access_count.desc()).limit(limit)
            )
            return [_model_to_item(r) for r in result.scalars().all()]

    async def find_by_id(
        self,
        memory_id: str,
        device_id: str,
    ) -> Optional[MemoryItem]:
        """查找单条活跃记忆，未找到返回 None。"""
        if not memory_id or not device_id:
            return None
        async with get_session_ctx() as session:
            result = await session.execute(
                select(LongTermMemoryRecordModel).where(
                    LongTermMemoryRecordModel.memory_id == memory_id,
                    LongTermMemoryRecordModel.device_id == device_id,
                    LongTermMemoryRecordModel.deleted.is_(False),
                )
            )
            model = result.scalar_one_or_none()
            if model is None:
                return None
            return _model_to_item(model)

    async def mark_deleted(self, memory_id: str, device_id: str) -> None:
        """软删除一条记忆（UPDATE deleted=True + 索引重建）。"""
        if not memory_id or not device_id:
            return
        async with get_session_ctx() as session:
            result = await session.execute(
                select(LongTermMemoryRecordModel).where(
                    LongTermMemoryRecordModel.memory_id == memory_id,
                    LongTermMemoryRecordModel.device_id == device_id,
                )
            )
            model = result.scalar_one_or_none()
            if model is None:
                return
            old_tags = list(model.tags or [])
            old_keywords = list(model.keywords or [])
            model.deleted = True
            model.updated_at = _now_ts()
            await session.flush()
            await self._update_indexes_incremental(
                session, device_id, memory_id,
                old_tags, old_keywords, [], [], False,
            )
            # FTS5 索引同步：删除对应的索引行（同上，只建表不校验计数）
            await self._ensure_fts_table(session)
            await session.execute(
                sql_text("DELETE FROM long_term_memory_fts WHERE memory_id = :m"),
                {"m": memory_id},
            )

    async def get_summary_labels(self, device_id: str, limit: int = 30) -> list[str]:
        """获取设备的摘要标签列表（默认最多 30 条，减少 LLM 上下文体积）。"""
        if not device_id:
            return []
        async with get_session_ctx() as session:
            result = await session.execute(
                select(LongTermMemorySummaryLabelModel.label).where(
                    LongTermMemorySummaryLabelModel.device_id == device_id,
                ).limit(limit)
            )
            return list(result.scalars().all())

    async def increment_access(self, memory_id: str, device_id: str) -> None:
        """增加活跃记忆的访问计数（access_count + 1）。

        使用原子 ``UPDATE ... SET access_count = access_count + 1``，
        避免读-改-写竞态条件，支持并发调用。

        已删除的记忆不会被增加。
        注意：这里刻意不刷新 updated_at——它必须只反映内容变化时间，
        否则时间衰减排序会把「常被访问的旧记忆」永远当成新记忆。
        """
        if not memory_id or not device_id:
            return
        async with get_session_ctx() as session:
            await session.execute(
                update(LongTermMemoryRecordModel)
                .where(
                    LongTermMemoryRecordModel.memory_id == memory_id,
                    LongTermMemoryRecordModel.device_id == device_id,
                    LongTermMemoryRecordModel.deleted.is_(False),
                )
                .values(access_count=LongTermMemoryRecordModel.access_count + 1)
            )

    # ============================================================
    # FTS5 全文检索
    # ============================================================

    async def _ensure_fts(self, session: AsyncSession) -> None:
        """兼容入口：建表 + 同步校验（读路径请直接用 _ensure_fts_synced）"""
        await self._ensure_fts_synced(session)

    async def _ensure_fts_table(self, session: AsyncSession) -> None:
        """仅确保 FTS5 虚拟表存在（幂等 DDL，供写入路径调用）。

        写入路径严禁做计数校验：同一事务内记录已插入而 FTS 行尚未同步，
        计数永远差 1，会导致每次写入都误判失步、触发全量重建（O(N) 写放大）。
        """
        await session.execute(sql_text(_FTS_TABLE_DDL))

    async def _ensure_fts_synced(self, session: AsyncSession) -> None:
        """确保 FTS5 表存在且与主表行数同步（不同步时全量重建）。

        只应在读路径（检索）调用：事务中无在途变更，计数才是真值。
        无进程内状态，天然兼容多 engine / 测试内存库场景。
        """
        await session.execute(sql_text(_FTS_TABLE_DDL))
        fts_cnt = (
            await session.execute(sql_text("SELECT count(*) FROM long_term_memory_fts"))
        ).scalar() or 0
        rec_cnt = (
            await session.execute(
                sql_text(
                    "SELECT count(*) FROM long_term_memory_records WHERE deleted = 0"
                )
            )
        ).scalar() or 0
        if fts_cnt == rec_cnt:
            return
        logger.info(f"[LTM-FTS] 索引不同步 (fts={fts_cnt}, records={rec_cnt})，全量重建")
        await session.execute(sql_text("DELETE FROM long_term_memory_fts"))
        rows = (
            await session.execute(
                select(LongTermMemoryRecordModel).where(
                    LongTermMemoryRecordModel.deleted.is_(False)
                )
            )
        ).scalars().all()
        for r in rows:
            await session.execute(
                sql_text(
                    "INSERT INTO long_term_memory_fts(memory_id, device_id, seg) "
                    "VALUES (:m, :d, :s)"
                ),
                {
                    "m": r.memory_id,
                    "d": r.device_id,
                    "s": _seg_for_fields(
                        {
                            "content": r.content,
                            "tags": list(r.tags or []),
                            "keywords": list(r.keywords or []),
                        }
                    ),
                },
            )

    async def search_fulltext(
        self, device_id: str, query_text: str, limit: int = 8
    ) -> list[MemoryItem]:
        """按自由文本全文检索记忆（FTS5 MATCH，bm25 相关度排序）。

        中文按二元组匹配：≥2 字的中文片段均可命中；
        单字中文或过短查询可能无结果（属预期，建议配合标签使用）。
        """
        if not device_id or not (query_text or "").strip():
            return []
        toks = [t for t in _segment(query_text).split() if t][:32]
        if not toks:
            return []
        # 构造 OR 查询：任一二元组/词条命中即视为相关，bm25 排序取最相关
        match_expr = " OR ".join('"%s"' % t.replace('"', "") for t in toks)
        async with get_session_ctx() as session:
            # 读路径：无在途变更，此时做同步校验才是真值
            await self._ensure_fts_synced(session)
            result = await session.execute(
                sql_text(
                    "SELECT f.memory_id FROM long_term_memory_fts f "
                    "JOIN long_term_memory_records r ON r.memory_id = f.memory_id "
                    "WHERE long_term_memory_fts MATCH :q "
                    "AND f.device_id = :d AND r.deleted = 0 "
                    "ORDER BY bm25(long_term_memory_fts) LIMIT :lim"
                ),
                {"q": match_expr, "d": device_id, "lim": max(1, int(limit))},
            )
            ids = [row[0] for row in result.fetchall()]
        if not ids:
            return []
        # 按相关度顺序取回完整记录
        async with get_session_ctx() as session:
            result = await session.execute(
                select(LongTermMemoryRecordModel).where(
                    LongTermMemoryRecordModel.memory_id.in_(ids),
                    LongTermMemoryRecordModel.device_id == device_id,
                    LongTermMemoryRecordModel.deleted.is_(False),
                )
            )
            by_id = {m.memory_id: _model_to_item(m) for m in result.scalars().all()}
        return [by_id[mid] for mid in ids if mid in by_id]

    async def get_storage_dir(self) -> str:
        """返回记忆存储路径（兼容接口）。

        对于 SQLite，返回数据库文件路径；对于内存数据库或其他后端，返回连接 URL。
        """
        from src.infrastructure.db.engine import get_engine

        engine = get_engine()
        url = engine.url
        if url.get_backend_name() == "sqlite":
            db = url.database
            if db and db != ":memory:":
                return str(db)
        return str(url)

    # ============================================================
    # 内部：增量索引维护
    # ============================================================

    async def _update_indexes_incremental(
        self,
        session: AsyncSession,
        device_id: str,
        memory_id: str,
        old_tags: list,
        old_keywords: list,
        new_tags: list,
        new_keywords: list,
        active: bool,
    ) -> None:
        """增量维护 summary_labels（ref_count 增减）与 keyword_index（单条记忆行）。

        只处理本次变更的记忆，写入成本 O(该记忆的标签/关键词数)，
        替代旧版「每次 save 全量重建两张索引」的 O(N) 写放大——
        记忆量到几千条时，全量重建单次写入要拉全表 + 重插数万索引行。

        Args:
            old_tags/old_keywords: 变更前该记忆的索引内容（记录此前必须活跃才计入），
                不活跃（已删除或不存在）时传空列表
            active: 本次变更后该记忆是否活跃（活跃则索引新内容，否则仅减计数）
        """
        # ── keyword_index：删该记忆的全部行，活跃则重插 ──
        await session.execute(
            delete(LongTermMemoryKeywordIndexModel).where(
                LongTermMemoryKeywordIndexModel.device_id == device_id,
                LongTermMemoryKeywordIndexModel.memory_id == memory_id,
            )
        )
        if active:
            seen: set[str] = set()
            for kw in (new_keywords or []):
                if not kw or kw in seen:
                    continue
                seen.add(kw)
                stmt = sqlite_insert(LongTermMemoryKeywordIndexModel).values(
                    device_id=device_id,
                    keyword=kw,
                    memory_id=memory_id,
                ).on_conflict_do_nothing(
                    index_elements=["device_id", "keyword", "memory_id"],
                )
                await session.execute(stmt)

        # ── summary_labels：移除的标签减计数（归零删除），新增的标签加计数 ──
        old_set = [t for t in (old_tags or [])[:3] if t]
        new_set = [t for t in (new_tags or [])[:3] if t] if active else []
        removed = [t for t in old_set if t not in new_set]
        added = [t for t in new_set if t not in old_set]
        for label in removed:
            await session.execute(
                update(LongTermMemorySummaryLabelModel)
                .where(
                    LongTermMemorySummaryLabelModel.device_id == device_id,
                    LongTermMemorySummaryLabelModel.label == label,
                )
                .values(ref_count=LongTermMemorySummaryLabelModel.ref_count - 1)
            )
            await session.execute(
                delete(LongTermMemorySummaryLabelModel).where(
                    LongTermMemorySummaryLabelModel.device_id == device_id,
                    LongTermMemorySummaryLabelModel.label == label,
                    LongTermMemorySummaryLabelModel.ref_count <= 0,
                )
            )
        for label in added:
            stmt = sqlite_insert(LongTermMemorySummaryLabelModel).values(
                device_id=device_id,
                label=label,
                ref_count=1,
            ).on_conflict_do_update(
                index_elements=["device_id", "label"],
                set_={"ref_count": LongTermMemorySummaryLabelModel.ref_count + 1},
            )
            await session.execute(stmt)


__all__ = ["SqlLongTermMemoryRepository"]
