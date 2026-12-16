"""Splitter Worker：text_queue → audio_queue。"""
from __future__ import annotations

import asyncio

from src.infrastructure.logging import get_logger

logger = get_logger(__name__)


class SplitterWorkerMixin:
    """Splitter Worker：合并短句后送入 TTS 队列。"""

    MERGE_THRESHOLD = 40  # 短句合并长度阈值（字符），减少 TTS 请求数

    async def _splitter_task(self):
        """Splitter Worker：text_queue → audio_queue（合并短块，减少 TTS 请求数）

        首句立即发出保证首响延迟；后续软切分短句累积合并，
        遇到硬切分（。！？）或达到长度阈值时一次性发出。
        """
        pending = ""
        pending_seq = -1
        first_emitted = False
        emitted_blocks = 0
        emitted_chars = 0
        exit_reason = "unknown"
        try:
            while True:
                if self.cancel_event.is_set():
                    exit_reason = "cancel_event"
                    logger.warning(
                        f"[Pipeline] Splitter 因取消退出，丢弃 pending {len(pending)}字: {pending[:40]}"
                    )
                    return

                seq_id, sentence = await self.queues.text.get()
                try:
                    if seq_id == -1 or sentence is None:
                        if pending:
                            await self.queues.audio.put((pending_seq, pending, pending))
                            emitted_blocks += 1
                            emitted_chars += len(pending)
                            pending = ""
                        await self.queues.audio.put((-1, None, None))
                        exit_reason = "text_queue_end"
                        return

                    if not sentence.strip() or len(sentence.strip()) <= 1:
                        continue

                    if not first_emitted:
                        await self.queues.audio.put((seq_id, sentence, sentence))
                        emitted_blocks += 1
                        emitted_chars += len(sentence)
                        first_emitted = True
                        continue

                    if not pending:
                        pending_seq = seq_id
                    pending += sentence
                    is_hard_stop = sentence[-1] in "。！？.!?"
                    if is_hard_stop or len(pending) >= self.MERGE_THRESHOLD:
                        await self.queues.audio.put((pending_seq, pending, pending))
                        emitted_blocks += 1
                        emitted_chars += len(pending)
                        pending = ""
                finally:
                    self.queues.text.task_done()
        except asyncio.CancelledError:
            exit_reason = "cancelled"
        except Exception as e:
            exit_reason = f"error: {e}"
            logger.error(f"[Pipeline] Splitter 任务异常: {e}")
        finally:
            logger.info(
                f"[Pipeline] Splitter 退出({exit_reason})，转发 {emitted_blocks} 块/{emitted_chars}字 → TTS"
            )
