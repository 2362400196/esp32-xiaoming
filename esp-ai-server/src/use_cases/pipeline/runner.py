"""流水线主流程：一轮对话的完整 run() 实现。"""
from __future__ import annotations

import asyncio
import time

from src.infrastructure.logging import get_logger
from src.infrastructure.monitoring import get_metrics
from src.use_cases.pipeline.prompt_cache import (
    PROMPT_CACHE_TTL,
    _fetch_profile_summary,
    _get_prompt_cache,
)
from src.use_cases.pipeline.signals import DEFAULT_MEMORY_SEARCH_KEYWORDS
from src.use_cases.pipeline.types import PipelineResult, PipelineState

logger = get_logger(__name__)


def _is_agent_mode(llm) -> bool:
    """当前会话网关是否处于 Agent 模式（设备级开关 > 服务端默认）。

    OpenAILLMGateway 自己会解析，直接问；PluginLLMGateway 只能看 config。
    任何异常都当作关闭（旧行为），不让 prompt 注入把会话打断。
    """
    try:
        fn = getattr(llm, "_effective_agent_mode", None)
        if callable(fn):
            return bool(fn())
        cfg = getattr(llm, "config", None) or {}
        raw = cfg.get("agent_mode") if isinstance(cfg, dict) else None
        if raw is None:
            from src.infrastructure.config import get_settings
            raw = getattr(get_settings().llm, "agent_mode", False)
        if isinstance(raw, bool):
            return raw
        return str(raw).strip().lower() in ("1", "true", "on")
    except Exception:
        return False


class RunnerMixin:
    """组装 prompt、启动 4 个 Worker 并等待一轮对话结束。"""

    async def run(self, iat_text: str, system_prompt: str = "") -> PipelineResult:
        """
        运行完整流水线

        Args:
            iat_text: ASR识别的文本
            system_prompt: 系统提示词

        Returns:
            PipelineResult
        """
        start_time = time.time()
        # 业务指标：Pipeline 启动
        _pipeline_track_status = "completed"
        logger.info(f"[Pipeline] run() 被调用, iat_text='{iat_text[:30] if iat_text else '空'}', ltm={'有' if self.ltm_service else '无'}")
        try:
            get_metrics().track_pipeline_run("started")
        except Exception:
            pass
        self.tts_playback_done.clear()
        self.tts_drain_ack.clear()
        self.tts_audio_ended.clear()
        self.queues.clear_all()
        self.splitter.reset()

        await self.set_tts_playing(True)
        await self.set_device_buffer(self.config.client_max_buffer)
        self.tts_drain_ack.clear()

        from src.domain.entities import SessionState
        await self.fsm.set(SessionState.LLM)

        llm = self.llm_processor
        self._tool_manager = getattr(llm, "tool_manager", None)
        # 把用户原话挂到 ToolManager 上：插件判断"要不要新做一个"这类意图时
        # 不能只看模型给的参数——模型会把"重新生成"这类词从 topic 里裁掉。
        if self._tool_manager is not None:
            try:
                self._tool_manager.current_user_text = iat_text or ""
                self._tool_manager.current_user_text_at = time.time()
            except Exception:
                pass
        memory_enabled = True
        memory_max = 10
        if self.user_config:
            if getattr(self.user_config, "llm_memory_enabled", None) is not None:
                memory_enabled = self.user_config.llm_memory_enabled
            if getattr(self.user_config, "llm_memory_max_messages", None) is not None:
                memory_max = self.user_config.llm_memory_max_messages

        # 优先使用 user_config.llm_system_prompt（支持热重载），回退到 LLM 处理器内置值
        _user_sp = ""
        if self.user_config and getattr(self.user_config, "llm_system_prompt", None):
            _user_sp = self.user_config.llm_system_prompt
        _llm_sp = llm.system_prompt if hasattr(llm, "system_prompt") else ""
        sp = system_prompt or _user_sp or _llm_sp

        # === 静态块前置 ===
        # system prompt 的拼装顺序对 LLM 供应商的前缀缓存（如 DeepSeek 上下文缓存）
        # 至关重要：所有逐字节稳定的内容（回复风格/工具规则、设备能力边界、设备 ID）
        # 必须在最前，多轮对话间才能命中缓存，显著降低 TTFT 与费用。
        # 动态内容（skill/记忆/画像）放在后部，也更贴近对话消息、利于模型注意力。
        # 注入回复风格要求（静态字符串）
        sp = sp + self._reply_style
        # Agent 模式：追加执行纪律（静态字符串，不改前缀缓存键）
        if _is_agent_mode(llm):
            sp = sp + self._agent_commit_rule

        # 注入设备能力边界（插件商店语义）：设置过插件白名单的设备，未列入的插件功能不可用
        try:
            _tm = getattr(llm, "tool_manager", None)
            if _tm is not None and hasattr(_tm, "_enabled_plugins"):
                _installed = _tm._enabled_plugins
                if _installed is not None and len(_installed) > 0:
                    _cap_note = (f"\n\n【设备能力边界】本设备的系统基础功能（音量、亮度、电量、IP、屏幕、"
                                 f"状态灯、SD 卡等）始终可用，不受插件白名单限制；额外启用的插件: "
                                 f"{'、'.join(sorted(_installed))}。"
                                 "需要设备数据时必须调用对应工具获取，只有工具明确返回不支持/失败时，"
                                 "才回答\"该功能未安装/设备暂不支持\"；绝不可以用猜测、编造或历史经验代替工具结果，"
                                 "也不要假装执行了操作。")
                    sp = sp + _cap_note
        except Exception:
            pass

        # 设备 ID（静态）
        sp = sp + f"\nDevice ID: {self.device_id}"

        # === 动态块：skill 目录/长期记忆/画像/相关记忆四路并行获取 ===
        # 串行执行时这段是 ASR 完成→LLM 请求发出之间的主要额外延迟。
        _prompt_t0 = time.time()

        _pcache = _get_prompt_cache(self.device_id)

        async def _skill_catalog_block() -> str:
            """Skill 目录（按用户输入动态检索；缓存键含 query，逐查询重渲染）"""
            try:
                from src.use_cases import skill_system
                _skills = getattr(self.user_config, 'skills', None) if self.user_config else None
                _disabled = getattr(self.user_config, 'disabled_skills', None) if self.user_config else None
                _skill_key = f"{self.device_id}:{_skills}:{_disabled}:{iat_text}"
                if self._cached_skill_catalog is None or getattr(self, '_skill_cache_key', '') != _skill_key:
                    catalog = skill_system.render_skills_catalog(
                        device_id=self.device_id,
                        skills=_skills,
                        disabled_skills=_disabled,
                        query=iat_text,
                    )
                    self._cached_skill_catalog = catalog
                    self._skill_cache_key = _skill_key
                else:
                    catalog = self._cached_skill_catalog
                return ("\n\n" + catalog) if (catalog and sp) else catalog
            except Exception as e:
                logger.debug(f"[Pipeline] 注入 Skill 目录失败: {e}")
                return ""

        async def _ltm_catalog_block() -> str:
            if not self.ltm_service:
                return ""
            _now = time.time()
            if _pcache.ltm_catalog is not None and (_now - _pcache.ltm_catalog_ts) < PROMPT_CACHE_TTL:
                _catalog = _pcache.ltm_catalog
            else:
                _catalog = await self.ltm_service.get_summary_catalog(self.device_id)
                _pcache.ltm_catalog = _catalog
                _pcache.ltm_catalog_ts = _now
            if not _catalog:
                return ""
            return (
                "\n\n[Long-term Memory Summary Labels]\n"
                "用户提到相关话题时，主动调用 memory_recall 回忆（标签见下）：\n"
                f"{_catalog}\n"
                "[/Long-term Memory]"
            )

        async def _profile_block() -> str:
            _now = time.time()
            if _pcache.profile_summary is not None and (_now - _pcache.profile_ts) < PROMPT_CACHE_TTL:
                _profile_summary = _pcache.profile_summary
            else:
                _profile_summary = await _fetch_profile_summary(self.device_id)
                _pcache.profile_summary = _profile_summary
                _pcache.profile_ts = _now
            if not _profile_summary or _profile_summary == "暂无用户信息":
                return ""
            return (
                "\n\n[User Profile]\n"
                "以下是该用户的画像信息，帮助你在回答时更个性化：\n"
                f"{_profile_summary}\n"
                "[/User Profile]"
            )

        async def _memory_block() -> str:
            if not (self.ltm_service and iat_text and len(iat_text) > 3):
                return ""
            _inject_limit = getattr(self.ltm_service, "inject_limit", 3) or 3

            # 优先 FTS5 全文检索（服务层内部带兜底）
            if hasattr(self.ltm_service, "search_text"):
                try:
                    _fts_items = await self.ltm_service.search_text(
                        self.device_id, iat_text, limit=_inject_limit
                    )
                    if _fts_items:
                        logger.info(f"[Pipeline] FTS 命中 {len(_fts_items)} 条相关记忆")
                        _mem_block = (
                            "\n\n[Relevant Memories]\n"
                            "以下是和你当前话题相关的记忆，回答时可以自然联系：\n"
                        )
                        for _m in _fts_items[:_inject_limit]:
                            _mem_block += f"- {_m.content}\n"
                        return _mem_block + "[/Relevant Memories]"
                except Exception as e:
                    logger.warning(f"[Pipeline] FTS 记忆检索失败: {e}")

            _now = time.time()
            if _pcache.ltm_items is not None and (_now - _pcache.ltm_items_ts) < PROMPT_CACHE_TTL:
                _all_items = _pcache.ltm_items
            else:
                _all_items = await self.ltm_service.list_all(self.device_id)
                _pcache.ltm_items = _all_items
                _pcache.ltm_items_ts = _now
            if not _all_items:
                return ""
            _search = iat_text.lower()
            _matched = []
            for _item in _all_items:
                _content = _item.content.lower()
                _score = 0
                # 整词匹配（中文按字符连续匹配）
                for w in (self.memory_search_keywords or DEFAULT_MEMORY_SEARCH_KEYWORDS):
                    if w in _search or w in _content:
                        _score += 1
                # 关键词字段匹配
                if _item.keywords:
                    for kw in _item.keywords:
                        if kw.lower() in _search:
                            _score += 2
                        if kw.lower() in _content:
                            _score += 1
                if _score > 0:
                    _matched.append((_score, _item))
            _matched.sort(key=lambda x: -x[0])
            if not _matched:
                logger.info(f"[Pipeline] 无匹配记忆 (len={len(_all_items)}, search='{iat_text[:30]}')")
                return ""
            logger.info(f"[Pipeline] 自动注入 {len(_matched)} 条相关记忆")
            _mem_block = "\n\n[Relevant Memories]\n以下是和你当前话题相关的记忆，回答时可以自然联系：\n"
            for _score, _m in _matched[:_inject_limit]:
                _mem_block += f"- {_m.content}\n"
            return _mem_block + "[/Relevant Memories]"

        _ltm_result, _profile_result, _skill_result, _memory_result = await asyncio.gather(
            _ltm_catalog_block(), _profile_block(), _skill_catalog_block(), _memory_block(),
            return_exceptions=True,
        )
        # 拼装顺序（与获取并行解耦）：稳定块（LTM/画像）在前扩大前缀缓存命中面，
        # 逐查询变化的块（skill/相关记忆）最后，贴近对话消息
        for _name, _res in (("LTM", _ltm_result), ("画像", _profile_result),
                            ("Skill", _skill_result), ("记忆", _memory_result)):
            if isinstance(_res, asyncio.CancelledError):
                # 中断打断 prompt 组装时保持取消语义（gather 会吞掉 CancelledError）
                raise _res
            if isinstance(_res, BaseException):
                logger.debug(f"[Pipeline] {_name} 注入失败: {_res}")
            elif _res:
                sp = sp + _res

        # 最终长度提醒：置于 system prompt 最末尾（所有注入块之后），
        # 利用模型对 prompt 末尾的高权重重新压住回复长度（技能等块会把回复带长）
        sp = sp + self._reply_style_tail

        self._perf["prompt_assembly_ms"] = int((time.time() - _prompt_t0) * 1000)
        logger.info(f"[Pipeline] prompt 组装完成: {self._perf['prompt_assembly_ms']}ms（含 skill/记忆/画像目录）")

        if memory_enabled and self.conversation_memory:
            self.conversation_memory.max_messages = memory_max
            # 性能优化：异步延迟加载历史消息，避免阻塞事件循环
            await self.conversation_memory.ensure_loaded()
            messages = self.conversation_memory.build_messages(sp, iat_text)
        else:
            messages = [
                {"role": "system", "content": sp},
                {"role": "user", "content": iat_text},
            ]

        # 诊断：prompt 体积（TTFT 与 prompt 大小强相关，体积随会话/记忆增长时
        # 会在性能报告里直接暴露出来）
        self._perf["prompt_chars"] = len(sp)
        self._perf["history_chars"] = sum(
            len(m.get("content") or "") for m in messages if isinstance(m, dict)
        )

        # 调试：system prompt 含长期记忆、用户画像等隐私内容，仅 debug 级别打印前 500 字符，
        # 避免隐私泄露和每轮全量打印导致日志暴涨
        logger.debug(f"[Prompt] system prompt 共 {len(sp)} 字符: {sp[:500]}...")

        await self.fsm.set(SessionState.TTS)
        # play_audio 和 tts_chunk_start 延迟到第一帧音频数据到达时再发送
        # 避免 LLM+TTS 耗时超过客户端看门狗超时（10秒）
        self._play_audio_sent = False

        volc_tts = self.tts_processor

        # 把进度心跳挂到 LLM 网关：网关在流式循环里每收到一个原始 chunk 就刷新一次
        # （包括工具调用参数的流式分片——这部分不产出文本，pipeline 外部看不到任何动静）。
        # 见 core.py 的 _last_progress_ts 说明。
        self._note_progress()
        _set_hook = getattr(self.llm_processor, "set_progress_hook", None)
        if callable(_set_hook):
            try:
                _set_hook(self._note_progress)
                # 插桩：挂载成功也要留痕。13:37 轮心跳全断，需要确认这条
                # 出现过（若缺失说明 llm_processor 类型/实例不对）。
                logger.info("[Pipeline] 进度心跳已挂载到 LLM 网关")
            except Exception as _e:
                logger.debug(f"[Pipeline] 进度心跳挂载失败: {_e}")

        # 并行启动 TTS 建连和 LLM（减少 150-400ms 串行延迟）
        tts_session_fut = asyncio.create_task(volc_tts.create_session(cancel_event=self.cancel_event, tool_manager=self._tool_manager))
        # LLM 可以立即开始，不需要等 TTS 建连
        t_llm = asyncio.create_task(self._llm_task(llm, messages))
        t_splitter = asyncio.create_task(self._splitter_task())
        t_sender = asyncio.create_task(self._sender_task())

        # 独立外部心跳：不管 LLM 流内部卡在哪（思考模型 TTFT 30s+、工具参数
        # 流式生成、适配器等待循环失灵——2026-12-05 15:47 生产实测等待循环
        # 整段 30s 没醒过），这个独立任务每 2s 刷新一次进度，30s 死线永远
        # 不会在 LLM 活动期间到期。pipeline 结束/取消时自动停止。
        # 真死锁兜底：ws_session 的 300s 硬上限仍然生效。
        async def _external_heartbeat():
            try:
                while not self.cancel_event.is_set():
                    await asyncio.sleep(2.0)
                    self._note_progress()
            except asyncio.CancelledError:
                pass

        t_heartbeat = asyncio.create_task(_external_heartbeat())
        self._bg_tasks.add(t_heartbeat)
        t_heartbeat.add_done_callback(self._bg_tasks.discard)
        # pipeline 任何退出路径都要停掉心跳，防止任务泄漏
        self._heartbeat_task = t_heartbeat

        # 等待 TTS 建连完成（此时 LLM 可能已经在产出 token）
        tts_session = None
        try:
            tts_session = await tts_session_fut
        except Exception as e:
            logger.error(f"[Pipeline] TTS 预连接失败，将自行创建: {e}")

        self.state = PipelineState.RUNNING
        full_text = ""
        stop_pipeline = False
        self._total_duration_ms = 0.0  # 重置累计TTS音频总时长
        self._cumulative_duration_ms = 0.0  # 重置累计实际时长（字级时间戳绝对流位置基准）

        try:
            t_tts = asyncio.create_task(self._tts_task(volc_tts, tts_session))
            self._tasks = [t_llm, t_splitter, t_tts, t_sender]
            logger.info("[Pipeline] 4-Worker 已启动")

            done, pending = await asyncio.wait(
                self._tasks, return_when=asyncio.FIRST_EXCEPTION
            )

            for t in pending:
                t.cancel()

            from src.use_cases.tools_system import StopPipeline
            for t in done:
                exc = t.exception()
                if isinstance(exc, StopPipeline):
                    stop_pipeline = True
                    logger.info("[Pipeline] Worker 抛出 StopPipeline")
                elif exc and not isinstance(exc, asyncio.CancelledError):
                    logger.error(f"[Pipeline] Worker 异常: {exc}")

            for t in pending:
                try:
                    await t
                except (asyncio.CancelledError, StopPipeline):
                    pass
                except Exception as e:
                    logger.error(f"[Pipeline] Worker 清理异常: {e}")

            try:
                full_text = t_llm.result()
            except (asyncio.CancelledError, StopPipeline):
                pass
            except Exception as e:
                logger.debug(f"[Pipeline] 获取 LLM 结果异常: {e}")

        except asyncio.CancelledError:
            _pipeline_track_status = "error"
            logger.info("[Pipeline] 被取消")
            for t in self._tasks:
                if not t.done():
                    t.cancel()
            _hb = getattr(self, "_heartbeat_task", None)
            if _hb and not _hb.done():
                _hb.cancel()
        except StopPipeline:
            logger.info("[Pipeline] 工具请求停止 Pipeline")
            stop_pipeline = True
            for t in self._tasks:
                if not t.done():
                    t.cancel()
            _hb = getattr(self, "_heartbeat_task", None)
            if _hb and not _hb.done():
                _hb.cancel()
        except Exception as e:
            _pipeline_track_status = "error"
            logger.error(f"[Pipeline] 异常: {e}")
            for t in self._tasks:
                if not t.done():
                    t.cancel()
            _hb = getattr(self, "_heartbeat_task", None)
            if _hb and not _hb.done():
                _hb.cancel()

        # 注意：不在 Pipeline 结束时设置 tts_playing=False
        # 应该等客户端确认播放完成（client_out_audio_over）后再设置
        # 避免状态不一致导致无法启动下一轮 ASR

        if stop_pipeline:
            logger.info("[Pipeline] StopPipeline: 工具已接管音频通道，跳过 end_frame/tts_real_end")
        elif self.cancel_event.is_set():
            # cancel_event 在 send_session_end 时被设置，表示会话已结束或新唤醒已打断
            # 此时再发送 end_frame 会占用 channel，导致新唤醒的"叮"无法及时发送而超时
            logger.info("[Pipeline] cancel_event 已设置，跳过 end_frame/tts_real_end")
        elif self._play_audio_sent:
            # status="02"：继续对话语义，设备 drain 后不会恢复唤醒/闪"等待唤醒"，直接进入下一轮聆听
            await self.channel.send_bytes(self.voice_generator.make_end_frame(self.config.tts_session_id, status="02"))
            await asyncio.sleep(0.05)
            await self.channel.send_json({"type": "session_status", "status": "tts_real_end"})
            logger.info("[Pipeline] 已发送 end_frame + tts_real_end")
        else:
            logger.info("[Pipeline] 未发送任何音频帧，跳过 end_frame/tts_real_end")

        duration = time.time() - start_time
        self.state = PipelineState.STOPPED

        # 停掉外部心跳（正常完成路径；取消/异常路径已在各 except 分支处理）
        _hb = getattr(self, "_heartbeat_task", None)
        if _hb and not _hb.done():
            _hb.cancel()

        # 业务指标：Pipeline 执行结束（completed / error）
        try:
            get_metrics().track_pipeline_run(_pipeline_track_status, duration)
        except Exception:
            pass

        # 累计总音频时长（从实例变量获取）
        total_duration_ms = self._total_duration_ms
        logger.info(f"[Pipeline] 总音频时长: {total_duration_ms}ms ({total_duration_ms/1000:.1f}s)")

        # 关闭预创建的 TTS session（如果 _tts_task 没有关闭它）
        if tts_session is not None:
            try:
                await tts_session.close()
            except Exception as e:
                logger.debug(f"[Pipeline] 关闭预创建 TTS session 失败: {e}")

        return PipelineResult(
            state=self.state,
            duration=duration,
            full_text=full_text,
            stop_pipeline=stop_pipeline,
            total_duration_ms=total_duration_ms,
        )
