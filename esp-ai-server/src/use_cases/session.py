"""
Session Management - 会话管理

与旧架构(app/session/session.py, app/websocket/session_runtime.py)完全对齐：
- SessionRuntime: ASR/TTS生命周期管理
- Session: 完整会话类（ASR → Pipeline → 下一轮ASR循环）
- Watchdog: 超时监控
"""
from __future__ import annotations

import asyncio
import os
import time
import uuid
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Optional

from src.domain.entities import SessionState
from src.infrastructure.logging import get_logger, trace_id_var
from src.infrastructure.monitoring import get_metrics
from src.use_cases.auxiliary_services import AudioProcessor, ConversationMemory
from src.use_cases.billing import BillingAccumulator
from src.use_cases import wallet as wallet_svc
from src.use_cases.pipeline import ConversationPipeline, PipelineConfig
from src.use_cases.session_fsm import SessionFSM, WSChannel
from src.use_cases.voice_generator import VoiceGenerator
from src.infrastructure.config import SID_TTS

# 设备上行音频队列上限（包）。按 32KB/s 约等于数秒音频；超出后丢最旧，
# 防止 ASR 消费受阻时队列无限增长。正常消费速率下队列长度为 0-1。
AUDIO_QUEUE_MAX_SIZE = 200

if TYPE_CHECKING:
    from src.interfaces.asr.base import BaseASRGateway
    from src.interfaces.llm_gateways import OpenAILLMGateway
    from src.interfaces.tts_gateways import VolcEngineTTSGateway
    from src.use_cases.memory import LongTermMemoryServiceImpl
    from src.use_cases.ports import MemoryRepository
    from src.use_cases.tools_system import PerUserToolManager

logger = get_logger(__name__)


class _AsrAudioDumper:
    """【临时诊断】把喂给 ASR 的上行 PCM 原样落盘，用于定位"打断后识别不完整"。

    环境变量 ESP_AI_ASR_DUMP=1 时开启（默认关闭，无额外开销）：
    每轮 ASR 生成 logs/asr_dump/<时间>_<sid>.pcm（16kHz/16bit/单声道，可直接转 wav）
    和同名 .csv（每包到达的相对时刻），用来区分"设备少发/发错内容"与"ASR 侧丢音频"。
    """

    def __init__(self, session_id: str):
        self.enabled = os.environ.get("ESP_AI_ASR_DUMP", "") not in ("", "0")
        self.bytes_written = 0
        self.path: Optional[Path] = None
        self._pcm = None
        self._csv = None
        self._t0 = 0.0
        if not self.enabled:
            return
        try:
            out_dir = Path(__file__).resolve().parents[2] / "logs" / "asr_dump"
            out_dir.mkdir(parents=True, exist_ok=True)
            base = out_dir / f"{time.strftime('%Y%m%d_%H%M%S')}_{session_id}"
            self._pcm = open(base.with_suffix(".pcm"), "wb")
            self._csv = open(base.with_suffix(".csv"), "w", encoding="utf-8")
            self._csv.write("elapsed_s,chunk_bytes,total_bytes\n")
            self.path = base.with_suffix(".pcm")
        except OSError as e:
            logger.warning(f"[AsrDump] 落盘文件打开失败，本次不落盘: {e}")
            self.enabled = False

    def write(self, payload: bytes) -> None:
        if not self.enabled or not payload:
            return
        try:
            if not self._t0:
                self._t0 = time.time()
            self._pcm.write(payload)
            self.bytes_written += len(payload)
            self._csv.write(f"{time.time() - self._t0:.3f},{len(payload)},{self.bytes_written}\n")
            self._csv.flush()
        except (OSError, ValueError) as e:
            logger.warning(f"[AsrDump] 写盘异常，停止落盘: {e}")
            self.enabled = False

    def close(self) -> None:
        for fh in (self._pcm, self._csv):
            if fh is not None:
                try:
                    fh.close()
                except OSError:
                    pass
        if self.enabled and self.bytes_written:
            logger.info(
                f"[AsrDump] 已落盘 {self.bytes_written} bytes "
                f"({self.bytes_written / 32000:.2f}s) -> {self.path}"
            )


class SessionRuntime:
    """ASR/TTS 生命周期运行时"""

    def __init__(self):
        self.asr_full_text = ""
        self.asr_processed = False
        self.asr_last_audio_time = None
        self.asr_last_result_time = None
        self.asr_start_time = None
        self.asr_duration_ms = 0  # 计费：ASR 音频时长（毫秒），取自响应 audio_info.duration
        self.asr_stop_event: asyncio.Event | None = None
        self.asr_task: asyncio.Task | None = None
        # 好友文字消息口述模式：本轮 ASR 结果直接回设备确认，不走 LLM/TTS
        self.intercom_dictation = False
        self.audio_queue: asyncio.Queue | None = None
        self.pre_asr_ws = None
        self._pre_asr_time = 0

    def reset(self):
        self.asr_full_text = ""
        self.asr_processed = False
        self.asr_last_audio_time = None
        self.asr_last_result_time = None
        self.asr_start_time = None
        self.asr_duration_ms = 0
        self.asr_stop_event = None
        self.asr_task = None
        self.audio_queue = None


class Session:
    """
    完整会话类（与旧架构 app/session/session.py 完全对齐）

    管理完整的 ASR → Pipeline → 下一轮 ASR 对话循环
    """

    _WS_MAX_SIZE = 20 * 1024 * 1024
    _WS_PING_INTERVAL = None

    def __init__(
        self,
        device_id: str,
        channel: WSChannel,
        fsm: SessionFSM,
        voice_generator: VoiceGenerator,
        llm_processor: Optional["OpenAILLMGateway"],
        tts_processor: Optional["VolcEngineTTSGateway"],
        asr_client: Optional["BaseASRGateway"],
        tool_mgr: Optional["PerUserToolManager"],
        user_config: Optional[dict] = None,
        no_speech_timeout: float = 8.0,
        silence_timeout: float = 3.0,
        ltm_service: Optional["LongTermMemoryServiceImpl"] = None,
        client_max_buffer: int = 10240,
        memory_repository: Optional["MemoryRepository"] = None,
    ) -> None:
        self.device_id = device_id
        self.channel = channel
        self.fsm = fsm
        self.voice_generator = voice_generator
        self.llm_processor = llm_processor
        self.tts_processor = tts_processor
        self.asr_client = asr_client
        self.tool_mgr = tool_mgr
        self.user_config = user_config
        self.ltm_service = ltm_service
        self.client_max_buffer = client_max_buffer

        self.session_id = str(uuid.uuid4())[:8]
        self.runtime = SessionRuntime()
        self.audio_processor = AudioProcessor()
        self.billing = BillingAccumulator(device_id, self.session_id)
        # 计费累加器挂到 tool_manager：插件工具通过 sdk.billing.add_* 上报用量
        if tool_mgr is not None:
            tool_mgr.billing = self.billing

        self.cancel_event = asyncio.Event()
        self._current_pipeline = None
        # 当前是否有已下发、尚未收到 client_out_audio_over 的音频播放。
        # 用于过滤迟到的/意外的播放完成上报，防止误取消新一轮 pipeline。
        self._pending_out_audio_over = False
        # 播放完成回执的旁路订阅者（无副作用，只收通知，不改变会话轮次）。
        # 绘本逐页朗读要按"这一页真的播完了"翻页：走 _pending_out_audio_over
        # 那条路会把 FSM 拉到 IDLE 并触发下一轮 ASR（游戏模式下开麦），
        # 真机上表现为播到第二页设备掉线重启；这里只通知、不动会话状态。
        self.audio_over_listeners: list = []
        # 最近一次下发 session_end 的时间（0 = 从没发过）。
        # 设备收到 session_end 后要关麦、停喇叭、重启唤醒检测、降频省电，
        # 这段拆解动作期间塞音频只会播出前几个字就断（06:58 事故）。
        # 后台任务播报前靠它判断要不要留静默期。
        self._last_session_end_at = 0.0

        # 通过构造函数注入会话记忆仓储（由接口层负责提供具体实现）
        repository = memory_repository
        self.conversation_memory = ConversationMemory(device_id=self.device_id, repository=repository)

        self._tts_playing = False
        self._tts_playing_lock = asyncio.Lock()
        self.tts_playback_done = asyncio.Event()
        self.tts_drain_ack = asyncio.Event()
        self.tts_audio_ended = asyncio.Event()

        self._device_buffer = client_max_buffer
        self._buffer_lock = asyncio.Lock()

        self._watchdog_task: asyncio.Task | None = None
        self._closed = False
        self.session_start_time = time.time()
        self.trace_id = ""
        self._wake_audio_played = asyncio.Event()
        self._waiting_wake_audio = False  # 标记 _do_wake_start 是否正在等待唤醒音频完成
        self._wake_audio_round = 0  # 唤醒轮次号，防止迟到消息串扰
        self._wake_audio_task_id = None  # 当前唤醒音频的 tts_task_id，用于区分音频来源
        self._last_emotion = None

        # 后台任务引用（防止被 GC 回收导致协程中途取消且无告警）
        self._bg_tasks: set = set()

        self.no_speech_timeout = no_speech_timeout
        self.silence_timeout = silence_timeout

    def _billing_asr_minutes(self) -> float:
        """ASR 计费时长（分钟）：优先用响应 audio_info.duration，缺失时回退墙钟时长"""
        dur_ms = getattr(self.runtime, "asr_duration_ms", 0) or 0
        if dur_ms > 0:
            return dur_ms / 1000.0 / 60.0
        st = self.runtime.asr_start_time
        if st:
            return max(0.0, time.time() - st) / 60.0
        return 0.0

    @property
    def tts_playing(self):
        return self._tts_playing

    async def set_tts_playing(self, value: bool):
        async with self._tts_playing_lock:
            self._tts_playing = value

    @property
    def device_buffer(self):
        return self._device_buffer

    async def set_device_buffer(self, value: int):
        async with self._buffer_lock:
            self._device_buffer = value

    async def start_asr(self, on_text, on_vad_end):
        # 业务指标：会话创建/激活（每轮 ASR 启动时记录）
        try:
            get_metrics().track_session_created()
        except Exception:
            pass
        if self.runtime.asr_task and not self.runtime.asr_task.done():
            logger.info(f"[Session:{self.session_id}] 检测到旧的 ASR 任务，先行取消")
            self.runtime.asr_task.cancel()
            self.runtime.asr_task = None
        if self.runtime.asr_stop_event:
            self.runtime.asr_stop_event.set()
        self.runtime.reset()
        self.audio_processor.reset()
        self.runtime.asr_start_time = time.time()
        self.runtime.asr_last_audio_time = None
        if not self.runtime.audio_queue:
            self.runtime.audio_queue = asyncio.Queue(maxsize=AUDIO_QUEUE_MAX_SIZE)
        elif not self.runtime.audio_queue.empty():
            logger.info(f"[Session:{self.session_id}] 清空旧音频队列，丢弃 {self.runtime.audio_queue.qsize()} 个数据包")
            while not self.runtime.audio_queue.empty():
                self.runtime.audio_queue.get_nowait()
                self.runtime.audio_queue.task_done()
        self.runtime.asr_stop_event = asyncio.Event()

        def _vad_cb():
            if not self.runtime.asr_processed:
                _t = asyncio.create_task(on_vad_end())
                self._bg_tasks.add(_t)
                _t.add_done_callback(self._bg_tasks.discard)

        pre_ws = None
        pre_wrapper = None
        pre_time = self.runtime._pre_asr_time
        self.runtime._pre_asr_time = 0

        if self.asr_client:
            try:
                pre_ws, pre_wrapper = self.asr_client.take_pre_ws()
            except Exception as e:
                logger.debug(f"[Session] 取走预连接 WS 异常: {e}")

        if pre_ws and time.time() - pre_time > 25:
            logger.debug(f"[Session] ASR 预连接已过期 ({time.time() - pre_time:.0f}s)，丢弃")
            try:
                _t = asyncio.create_task(self._safe_close_ws(pre_ws))
                self._bg_tasks.add(_t)
                _t.add_done_callback(self._bg_tasks.discard)
            except Exception as e:
                logger.debug(f"[Session] 关闭过期预连接 WS 异常: {e}")
            pre_ws = None
            pre_wrapper = None

        if self.asr_client and getattr(self.asr_client, 'is_plugin', False):
            # 插件 ASR 模式：使用专有流式循环（插件内部管理 WS 连接）
            self.runtime.asr_task = asyncio.create_task(
                self._plugin_asr_streaming_loop(on_text, _vad_cb, self.runtime.asr_stop_event)
            )
            logger.info(f"[Session:{self.session_id}] 插件 ASR 流式识别已启动")
        else:
            self.runtime.asr_task = asyncio.create_task(
                self._asr_streaming_loop(
                    on_text, _vad_cb,
                    self.runtime.asr_stop_event,
                    pre_ws, pre_wrapper,
                )
            )
            logger.info(f"[Session:{self.session_id}] ASR 流式识别已启动")

    async def _connect_asr_ws(self, url: str, headers: dict):
        """创建 ASR WebSocket 连接"""
        import websockets as _websockets
        # 向下游 ASR 服务传播 trace_id（从 contextvar 读取，WS 日志已注入）
        _asr_headers = dict(headers) if headers else {}
        try:
            _tid = trace_id_var.get()
            if _tid:
                _asr_headers["X-Trace-Id"] = _tid
        except Exception:
            pass
        return await _websockets.connect(
            url,
            additional_headers=_asr_headers,
            max_size=self._WS_MAX_SIZE,
            ping_interval=self._WS_PING_INTERVAL,
        )

    async def _asr_streaming_loop(self, on_text, vad_end_callback, stop_event, pre_ws=None, pre_wrapper=None):
        import json as _json
        import struct as _struct
        import websockets as _websockets
        from websockets.exceptions import ConnectionClosed

        asr_client = self.asr_client
        audio_queue = self.runtime.audio_queue

        ws = pre_ws
        own_ws = pre_ws is None
        pool_wrapper = pre_wrapper
        send_done = False
        need_binary_protocol = getattr(asr_client, 'binary_protocol', False)
        reconnect_lock = asyncio.Lock()
        reconnect_event = asyncio.Event()
        reconnect_event.set()
        reconnect_result = {"success": False, "new_ws": None, "new_wrapper": None}

        async def handle_reconnect():
            nonlocal ws, own_ws, pool_wrapper
            reconnect_event.clear()
            reconnect_result["success"] = False
            reconnect_result["new_ws"] = None
            reconnect_result["new_wrapper"] = None
            try:
                logger.warning("[ASR] 池连接失效，自动重建新连接...")
                try:
                    await ws.close()
                except Exception as e:
                    logger.debug(f"[ASR] 关闭失效连接异常: {e}")
                if pool_wrapper and hasattr(asr_client, 'get_pool'):
                    pool = asr_client.get_pool()
                    if pool:
                        try:
                            await pool.release(pool_wrapper)
                        except Exception as ex:
                            logger.debug(f"[ASR] 归还失效连接异常: {ex}")
                        pool_wrapper = None
                headers = asr_client._get_headers()
                new_ws = await self._connect_asr_ws(
                    asr_client._ws_url if hasattr(asr_client, '_ws_url') else asr_client._build_url(),
                    headers,
                )
                if need_binary_protocol:
                    success = await asr_client.init_connection(new_ws)
                    if not success:
                        logger.error("[ASR] 重建新连接后初始化失败")
                        return
                reconnect_result["success"] = True
                reconnect_result["new_ws"] = new_ws
                ws = new_ws
                own_ws = True
                logger.info("[ASR] 新连接已建立，继续发送音频")
            except Exception as e:
                logger.error(f"[ASR] 重建连接失败: {e}")
            finally:
                reconnect_event.set()

        async def send_audio():
            nonlocal send_done, ws, own_ws, pool_wrapper

            audio_sent = 0
            audio_buffer = bytearray()
            # 性能优化：首个音频块使用更小缓冲（3200B=100ms），让 ASR 更快开始识别
            # 后续块恢复正常大小（6400B=200ms）以平衡网络开销
            target_chunk_size = 6400 if need_binary_protocol else 0
            first_chunk_size = 3200 if need_binary_protocol else 0
            first_chunk_logged = False

            while not send_done and not stop_event.is_set():
                try:
                    audio_data = await asyncio.wait_for(audio_queue.get(), timeout=0.5)
                    if stop_event.is_set():
                        break
                    if audio_data is None:
                        if need_binary_protocol and ws:
                            try:
                                end_request = asr_client._make_header(message_type=2, flags=2)
                                await ws.send(end_request)
                                logger.info("[ASR] 发送火山ASR音频结束标记")
                            except Exception as e:
                                logger.debug(f"发送火山ASR结束标记失败: {e}")
                        elif not need_binary_protocol and ws:
                            try:
                                await ws.send(b"")
                                logger.info("[ASR] 发送腾讯ASR音频结束标记")
                            except Exception as e:
                                logger.debug(f"发送腾讯ASR结束标记失败: {e}")
                        break
                    if ws:
                        try:
                            if need_binary_protocol:
                                audio_buffer.extend(audio_data)
                                # 首个块用小缓冲快速发送，后续块用正常缓冲
                                current_chunk_size = first_chunk_size if not first_chunk_logged else target_chunk_size
                                while len(audio_buffer) >= current_chunk_size:
                                    chunk = bytes(audio_buffer[:current_chunk_size])
                                    del audio_buffer[:current_chunk_size]
                                    await asr_client.send_audio_data(ws, chunk)
                                    audio_sent += len(chunk)
                                    if not first_chunk_logged:
                                        first_chunk_logged = True
                                        logger.info(f"[ASR] 首个音频块已发送: {len(chunk)} bytes, 总计: {audio_sent} bytes")
                                    elif audio_sent % (target_chunk_size * 20) == 0:
                                        logger.debug(f"[ASR] 已发送音频数据: {audio_sent} bytes")
                                    # 首块发送后切换到正常大小
                                    current_chunk_size = target_chunk_size
                            else:
                                await ws.send(audio_data)
                                audio_sent += len(audio_data)
                                if not first_chunk_logged:
                                    first_chunk_logged = True
                                    logger.info(f"[ASR] 首个音频块已发送: {len(audio_data)} bytes")
                                elif audio_sent % 4096 == 0:
                                    logger.debug(f"已发送音频数据: {audio_sent} bytes")
                        except Exception as e:
                            logger.info(f"ASR send_audio 失败: {e}")
                            break
                except asyncio.TimeoutError:
                    continue
                except Exception as e:
                    logger.info(f"ASR send_audio 异常: {e}")
                    break

            if audio_sent > 0:
                logger.info(f"[ASR] send_audio 结束, 共发送 {audio_sent} bytes")
            else:
                logger.warning(f"[ASR] send_audio 结束, 未发送任何音频数据!")

        async def recv_audio():
            nonlocal ws, send_done, own_ws, pool_wrapper
            first_message = True
            reconnect_attempts = 0
            max_reconnect = 2
            logger.info("[ASR] recv_audio 启动")
            while not send_done and not stop_event.is_set():
                try:
                    response = await asyncio.wait_for(ws.recv(), timeout=10.0)
                    logger.info(f"[ASR] 收到响应: {len(response) if isinstance(response, bytes) else response[:200] if isinstance(response, str) else type(response).__name__}")

                    if need_binary_protocol:
                        result = asr_client.parse_response(response)
                        if result is None:
                            if isinstance(response, bytes) and b"Timeout" in response:
                                logger.error("[ASR] 检测到超时错误，尝试重新连接...")
                                if not reconnect_event.is_set():
                                    await reconnect_event.wait()
                                    continue
                                if reconnect_attempts >= max_reconnect:
                                    logger.error("[ASR] 重新连接次数已达上限，停止")
                                    break
                                reconnect_attempts += 1
                                _t = asyncio.create_task(handle_reconnect())
                                self._bg_tasks.add(_t)
                                _t.add_done_callback(self._bg_tasks.discard)
                                await reconnect_event.wait()
                                if reconnect_result["success"]:
                                    reconnect_attempts = 0
                                continue
                            logger.debug(f"[ASR] parse_response 返回 None, raw={response[:100] if isinstance(response, (bytes, str)) else response}")
                            continue
                        text = result.get("text", "")
                        is_final = result.get("is_final", False)
                        # 计费：记录 ASR 音频时长（毫秒），取最大值（最终响应最完整）
                        _dur = result.get("duration") or 0
                        if _dur:
                            self.runtime.asr_duration_ms = max(self.runtime.asr_duration_ms, int(_dur))
                        if text:
                            logger.info(f"ASR 识别: {text}")
                        on_text(text)
                        if is_final:
                            logger.info("ASR 识别完成")
                            send_done = True
                            try:
                                if vad_end_callback and not stop_event.is_set():
                                    logger.info("[ASR] 调用 vad_end_callback 触发 LLM 流程")
                                    cb_result = vad_end_callback()
                                    if asyncio.iscoroutine(cb_result):
                                        await cb_result
                            except Exception as e:
                                logger.error(f"[ASR] vad_end_callback 异常: {e}")
                            break
                        if stop_event.is_set():
                            logger.info("[ASR] 检测到停止信号，退出recv_audio")
                            send_done = True
                            break
                    else:
                        result = _json.loads(response)
                        logger.debug(f"ASR 响应: {response}")

                        if first_message and not own_ws and result.get("code") != 0:
                            first_message = False
                            error_msg = result.get("message", "")
                            if "未发送音频" in error_msg or "timeout" in error_msg.lower():
                                logger.error(f"预连接 WS 已超时，尝试重连: {error_msg}")
                                try:
                                    await ws.close()
                                except Exception as e:
                                    logger.debug(f"[ASR] 关闭超时预连接 WS 异常: {e}")
                                enable_pool = getattr(asr_client, '_enable_pool', False)
                                if enable_pool and pool_wrapper and hasattr(asr_client, 'get_pool'):
                                    pool = asr_client.get_pool()
                                    if pool:
                                        await pool.release(pool_wrapper)
                                        pool_wrapper = None
                                if hasattr(asr_client, '_get_headers'):
                                    headers = asr_client._get_headers()
                                    url = asr_client._build_url()
                                    ws = await self._connect_asr_ws(url, headers)
                                else:
                                    url = asr_client._build_url()
                                    ws = await _websockets.connect(url, max_size=self._WS_MAX_SIZE)
                                own_ws = True
                                logger.info("ASR WebSocket 重连成功")
                                continue
                        first_message = False

                        if result.get("code") != 0:
                            logger.error(f"ASR 错误: {result.get('message', 'Unknown')}")
                            send_done = True
                            break
                        if result.get("result"):
                            text_data = result["result"]
                            text = text_data.get("voice_text_str", "") if isinstance(text_data, dict) else str(text_data)
                            if text:
                                logger.info(f"ASR 识别: {text}")
                        on_text(text)
                        if result.get("is_final", False):
                            logger.info("ASR 识别完成")
                            send_done = True
                            break
                        if result.get("result", {}).get("slice_type") == 2:
                            send_done = True
                            vad_end_callback()
                            break
                except asyncio.TimeoutError:
                    if not send_done and not stop_event.is_set():
                        logger.debug("[ASR] recv 等待超时(10s)，继续等待...")
                        continue
                    break
                except ConnectionClosed:
                    logger.info("[ASR] 连接已关闭")
                    break
                except Exception as e:
                    logger.error(f"ASR 接收异常: {e}")
                    send_done = True
                    break

        # 业务指标：ASR 请求计时起点
        _asr_track_start = time.time()
        _asr_track_status = "success"
        try:
            if own_ws:
                enable_pool = getattr(asr_client, '_enable_pool', False)
                if enable_pool and pool_wrapper and hasattr(asr_client, 'get_pool'):
                    pool = asr_client.get_pool()
                    if pool:
                        try:
                            wrapped = await pool.acquire(timeout=10.0)
                            ws = wrapped.connection
                            pool_wrapper = wrapped
                            logger.info("ASR WebSocket 已连接 (pool)")
                        except Exception as e:
                            logger.error(f"ASR 从池获取连接失败: {e}")
                            if hasattr(asr_client, '_get_headers'):
                                headers = asr_client._get_headers()
                                url = asr_client._build_url()
                                ws = await self._connect_asr_ws(url, headers)
                            else:
                                url = asr_client._build_url()
                                ws = await _websockets.connect(url, max_size=self._WS_MAX_SIZE)
                            own_ws = True
                            pool_wrapper = None
                            logger.info("ASR WebSocket 已连接")
                else:
                    if hasattr(asr_client, '_get_headers'):
                        headers = asr_client._get_headers()
                        url = asr_client._build_url()
                        logger.debug(f"ASR URL: {url[:80]}...")
                        ws = await self._connect_asr_ws(url, headers)
                    else:
                        url = asr_client._build_url()
                        logger.debug(f"ASR URL: {url[:80]}...")
                        ws = await _websockets.connect(url, max_size=self._WS_MAX_SIZE)
                    logger.info("ASR WebSocket 已连接")
            else:
                logger.debug("使用预连接的 ASR WebSocket")

            if need_binary_protocol:
                logger.info("[ASR] 发送 config 初始化会话...")
                init_success = False
                try:
                    init_success = await asr_client.init_connection(ws)
                except Exception as e:
                    logger.error(f"[ASR] config 初始化异常: {e}")

                if not init_success:
                    logger.warning("[ASR] config 初始化失败，尝试创建新连接")
                    try:
                        await ws.close()
                    except Exception as e:
                        logger.debug(f"[ASR] 关闭初始化失败连接异常: {e}")
                    if pool_wrapper and hasattr(asr_client, 'get_pool'):
                        pool = asr_client.get_pool()
                        if pool:
                            try:
                                await pool.release(pool_wrapper)
                            except Exception as e:
                                logger.debug(f"[ASR] 归还失效连接池异常: {e}")
                            pool_wrapper = None
                    try:
                        headers = asr_client._get_headers()
                        new_ws = await self._connect_asr_ws(
                            asr_client._ws_url if hasattr(asr_client, '_ws_url') else asr_client._build_url(),
                            headers,
                        )
                        init_success = await asr_client.init_connection(new_ws)
                        if init_success:
                            ws = new_ws
                            own_ws = True
                            pool_wrapper = None
                            logger.info("[ASR] 新连接 config 初始化成功")
                        else:
                            try:
                                await new_ws.close()
                            except Exception as e:
                                logger.debug(f"[ASR] 关闭新连接异常: {e}")
                            logger.error("[ASR] 新连接 config 初始化也失败，放弃")
                            return
                    except Exception as e2:
                        logger.error(f"[ASR] 创建新连接失败: {e2}")
                        return
                else:
                    logger.info("[ASR] config 初始化成功，会话已就绪")

            send_task = asyncio.create_task(send_audio())
            recv_task = asyncio.create_task(recv_audio())
            stop_waiter = asyncio.create_task(stop_event.wait())

            logger.info(f"[ASR] 任务已创建，stop_event.is_set()={stop_event.is_set()}")

            try:
                done, pending = await asyncio.wait([send_task, recv_task, stop_waiter], return_when=asyncio.FIRST_COMPLETED)
                send_done = True
                logger.info(f"[ASR] 有任务完成，完成的数量: {len(done)}, 等待中的数量: {len(pending)}")
                for t in pending:
                    t.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                await asyncio.gather(*done, return_exceptions=True)

                if stop_waiter in done and ws:
                    try:
                        await ws.close()
                    except Exception as e:
                        logger.debug(f"[ASR] 停止时关闭 WS 异常: {e}")
            except Exception as e:
                _asr_track_status = "error"
                logger.error(f"ASR 任务执行异常: {e}")
        except Exception as e:
            _asr_track_status = "error"
            logger.error(f"ASR 流式识别异常: {e}")
        finally:
            send_done = True
            enable_pool = getattr(asr_client, '_enable_pool', False)
            if enable_pool and pool_wrapper and hasattr(asr_client, 'get_pool'):
                pool = asr_client.get_pool()
                if pool:
                    try:
                        await pool.release(pool_wrapper)
                        logger.debug("ASR 连接已归还池")
                    except Exception as e:
                        logger.debug(f"ASR 归还连接池异常: {e}")
            elif ws and (not pre_ws or stop_event.is_set()):
                try:
                    await ws.close()
                except Exception as e:
                    logger.debug(f"[ASR] finally 关闭 WS 异常: {e}")

            # 业务指标：ASR 请求结果与耗时
            try:
                _asr_provider = "unknown"
                try:
                    _cfg = getattr(asr_client, "config", None) or {}
                    _asr_provider = _cfg.get("provider", "unknown") or "unknown"
                except Exception:
                    pass
                get_metrics().track_asr_request(_asr_provider, _asr_track_status, time.time() - _asr_track_start)
            except Exception:
                pass

    async def _plugin_asr_streaming_loop(self, on_text, vad_end_callback, stop_event):
        """插件 ASR 流式循环

        插件模式下 ASR 由插件内部管理 WebSocket 连接和协议解析。
        框架只需：
          1. 创建插件 ASR 会话（已由 init_connection 完成）
          2. 发送音频数据
          3. 轮询获取识别结果
          4. 结束时关闭会话
        """
        asr_client = self.asr_client
        audio_queue = self.runtime.audio_queue

        send_done = False
        _asr_track_start = time.time()
        _asr_track_status = "success"

        try:
            # 创建插件 ASR 会话（如果尚未创建）
            if not getattr(asr_client, 'plugin_session_active', lambda: False)():
                success = await asr_client.init_connection(None)
                if not success:
                    logger.error("[PluginASR] 创建插件 ASR 会话失败")
                    return
                logger.info(f"[Session:{self.session_id}] 插件 ASR 会话已就绪，开始监听")

            async def send_audio():
                nonlocal send_done
                audio_sent = 0
                # 批量发送：每次子进程 RPC 开销不小，把多个音频分片累积成
                # 一块再发送，避免 31 次/秒的 IPC 导致音频滞后于实时速率
                batch_size = 5120  # 160ms @ 16kHz 16bit
                buf = bytearray()
                first_sent = False
                dumper = _AsrAudioDumper(self.session_id)

                async def _emit(payload: bytes) -> None:
                    """落盘（仅在开启诊断时）后再送给插件 ASR"""
                    dumper.write(payload)
                    await asr_client.send_audio_data(None, payload)

                try:
                    while not send_done and not stop_event.is_set():
                        try:
                            audio_data = await asyncio.wait_for(audio_queue.get(), timeout=0.5)
                            if stop_event.is_set():
                                break
                            if audio_data is None:
                                # 音频结束标记：先冲刷缓冲，再发结束信号
                                if buf:
                                    await _emit(bytes(buf))
                                    audio_sent += len(buf)
                                    buf.clear()
                                await asr_client.send_audio_end(None)
                                break
                            if not first_sent:
                                # 首块立即发送，保证首个部分结果尽快返回
                                await _emit(audio_data)
                                audio_sent += len(audio_data)
                                first_sent = True
                            else:
                                buf.extend(audio_data)
                                if len(buf) >= batch_size:
                                    await _emit(bytes(buf))
                                    audio_sent += len(buf)
                                    buf.clear()
                        except asyncio.TimeoutError:
                            if buf:
                                await _emit(bytes(buf))
                                audio_sent += len(buf)
                                buf.clear()
                            continue
                        except Exception as e:
                            logger.debug(f"[PluginASR] send_audio 异常: {e}")
                            break
                    if buf:
                        await _emit(bytes(buf))
                        audio_sent += len(buf)
                finally:
                    dumper.close()
                if audio_sent > 0:
                    logger.info(f"[PluginASR] 发送结束, 共 {audio_sent} bytes")

            async def poll_result():
                nonlocal send_done
                _last_text = ""
                while not send_done and not stop_event.is_set():
                    try:
                        result = await asyncio.wait_for(
                            asr_client.plugin_get_result(), timeout=0.5
                        )
                        text = result.get("text", "")
                        is_final = result.get("is_final", False)
                        # 插件返回累积文本：仅当文本变化时才回调，避免重复刷屏
                        if text and text != _last_text:
                            _last_text = text
                            logger.info(f"[PluginASR] 识别: {text}")
                            on_text(text)
                        if is_final:
                            err = result.get("error")
                            if err:
                                logger.error(f"[PluginASR] 会话异常终止: {err}")
                            logger.info("[PluginASR] 识别完成")
                            send_done = True
                            if vad_end_callback and not stop_event.is_set():
                                cb_result = vad_end_callback()
                                if asyncio.iscoroutine(cb_result):
                                    await cb_result
                            break
                    except asyncio.TimeoutError:
                        continue
                    except Exception as e:
                        logger.debug(f"[PluginASR] poll_result 异常: {e}")
                        break

            send_task = asyncio.create_task(send_audio())
            poll_task = asyncio.create_task(poll_result())
            stop_waiter = asyncio.create_task(stop_event.wait())

            try:
                done, pending = await asyncio.wait(
                    [send_task, poll_task, stop_waiter],
                    return_when=asyncio.FIRST_COMPLETED,
                )
                send_done = True
                for t in pending:
                    t.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                await asyncio.gather(*done, return_exceptions=True)
            except Exception as e:
                _asr_track_status = "error"
                logger.error(f"[PluginASR] 任务异常: {e}")
        except Exception as e:
            _asr_track_status = "error"
            logger.error(f"[PluginASR] 流式识别异常: {e}")
        finally:
            send_done = True
            # 无论何种退出路径（超时/识别完成/异常），都关闭插件 ASR 会话，
            # 避免残留会话被下一轮复用（旧 WS 连接已失效，音频全部静默丢失）
            try:
                if getattr(asr_client, "plugin_session_active", lambda: False)():
                    final_text = await asr_client.send_audio_end(None)
                    if final_text:
                        logger.info(f"[PluginASR] 关闭会话，补取最终文本: {final_text}")
            except Exception as e:
                logger.debug(f"[PluginASR] 关闭插件会话异常: {e}")
            try:
                get_metrics().track_asr_request("plugin", _asr_track_status, time.time() - _asr_track_start)
            except Exception:
                pass

    async def pre_connect_asr(self):
        if not self.asr_client:
            return
        try:
            if hasattr(self.asr_client, "pre_connect"):
                ws = await self.asr_client.pre_connect()
                if ws:
                    self.runtime.pre_asr_ws = ws
                    self.runtime._pre_asr_time = time.time()
                    logger.info(f"[Session:{self.session_id}] ASR 预连接成功")
        except Exception as e:
            logger.debug(f"[Session:{self.session_id}] ASR 预连接失败: {e}")

    def cancel_pre_asr(self):
        if self.runtime.pre_asr_ws:
            try:
                _t = asyncio.create_task(self._safe_close_ws(self.runtime.pre_asr_ws))
                self._bg_tasks.add(_t)
                _t.add_done_callback(self._bg_tasks.discard)
            except Exception as e:
                logger.debug(f"[Session] 取消预连接 ASR 异常: {e}")
        self.runtime.pre_asr_ws = None
        self.runtime._pre_asr_time = 0

    async def _safe_close_ws(self, ws):
        try:
            await ws.close()
        except Exception as e:
            logger.debug(f"[Session] 安全关闭 WS 异常: {e}")

    def stop_asr(self):
        if self.runtime.asr_stop_event:
            self.runtime.asr_stop_event.set()
        if self.runtime.asr_task and not self.runtime.asr_task.done():
            self.runtime.asr_task.cancel()
        if self._watchdog_task and not self._watchdog_task.done():
            self._watchdog_task.cancel()
            self._watchdog_task = None
        if self.runtime.audio_queue:
            while not self.runtime.audio_queue.empty():
                try:
                    self.runtime.audio_queue.get_nowait()
                    self.runtime.audio_queue.task_done()
                except asyncio.QueueEmpty:
                    break
        self.runtime.asr_task = None
        self.runtime.audio_queue = None
        self.runtime.asr_stop_event = None

    async def drain_asr(self, flush_timeout: float = 1.5):
        """结束本轮 ASR：投递结束哨兵，等待消费任务把队列中剩余音频发送完毕后自然退出。

        旧实现投递哨兵后立即清空队列并取消任务——队列中尚未发往 ASR 服务的
        句尾音频全部丢失（识别积压时表现为最后一个字被截断）。
        消费循环收到 None 哨兵会向 ASR 服务发送结束标记后正常退出，
        这里只需限时等待；超时才强制停止（兜底）。
        """
        if self.runtime.audio_queue:
            with suppress(asyncio.QueueFull):
                self.runtime.audio_queue.put_nowait(None)
        task = self.runtime.asr_task
        if task and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=flush_timeout)
            except asyncio.TimeoutError:
                logger.warning(
                    f"[Session:{self.session_id}] ASR 消费任务未在 {flush_timeout}s 内完成收尾，强制停止"
                )
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.debug(f"[Session:{self.session_id}] ASR 收尾异常: {e}")
        self.stop_asr()

    def can_queue_audio(self):
        return (
            self.runtime.asr_task is not None
            and not self.runtime.asr_task.done()
            and self.runtime.audio_queue is not None
            and not self.runtime.asr_processed
        )

    async def queue_audio(self, data: bytes):
        """上行音频入队（有界队列 + 丢最旧，绝不阻塞 WS 主循环）。"""
        q = self.runtime.audio_queue
        if q and not self.runtime.asr_processed:
            try:
                q.put_nowait(data)
            except asyncio.QueueFull:
                # ASR 消费受阻（网络抖动等）：丢弃最旧一包腾位，避免队列无限增长
                try:
                    q.get_nowait()
                    q.task_done()
                except asyncio.QueueEmpty:
                    pass
                with suppress(asyncio.QueueFull):
                    q.put_nowait(data)
                logger.warning(
                    f"[Session:{self.session_id}] 音频队列已满({q.maxsize})，丢弃最旧一包"
                )
            qsize = q.qsize()
            # 仅在队列积压时记录（正常消费时 qsize=0-1），避免每秒 60+ 行日志阻塞事件循环
            if qsize >= 10:
                logger.debug(f"[Session:{self.session_id}] 音频积压: 队列长度: {qsize}")

    async def _speak_and_end(self, text: str) -> None:
        """单次 TTS 播报一段提示文本并结束会话（余额不足等场景，不走 LLM）。

        用 TTS 网关直接合成，按设备音频帧协议下发（会话ID+状态码+音频），
        最后发 "03" 结束帧让设备回到待机。
        """
        import time as _time
        from src.interfaces.tts_factory import TTSRoute, stream_audio
        from src.use_cases.voice_generator import VoiceGenerator
        vg = VoiceGenerator()
        sid = "0001"
        try:
            await self.channel.send_json({"type": "session_status", "status": "tts_chunk_start"})
            # 复用已装配好的网关，但通过 tts_factory 统一取音频块：
            # 内置网关有 synthesize_audio()，插件网关只有 create_session().synthesize()，
            # 直接调 self.tts_processor.synthesize_audio 在插件网关下会 AttributeError。
            route = TTSRoute(
                provider=getattr(self.user_config, "tts_type", "") or "volcengine",
                gateway=self.tts_processor,
                is_plugin=not hasattr(self.tts_processor, "synthesize_audio"),
            )
            async for audio in stream_audio(route, text):
                if not audio or self.cancel_event.is_set():
                    break
                await self.channel.send_bytes(vg.make_tts_frame(sid, audio, status="01"))
            await self.channel.send_bytes(vg.make_end_frame(sid, status="03"))
            await self.channel.send_json({"type": "session_status", "status": "session_end"})
        except Exception as e:
            logger.warning(f"[Session:{self.session_id}] 播报提示失败: {e}")
            await self.send_session_end()

    async def run_pipeline(self, iat_text: str):
        """运行完整Pipeline"""
        self.cancel_event.clear()
        from src.use_cases.pipeline import PipelineConfig
        pipeline_config = PipelineConfig(client_max_buffer=self.client_max_buffer)
        pipeline = ConversationPipeline(
            llm_processor=self.llm_processor,
            tts_processor=self.tts_processor,
            channel=self.channel,
            fsm=self.fsm,
            voice_generator=self.voice_generator,
            conversation_memory=self.conversation_memory,
            user_config=self.user_config,
            cancel_event=self.cancel_event,
            device_id=self.device_id,
            ltm_service=self.ltm_service,
            config=pipeline_config,
            billing=self.billing,
        )
        self._current_pipeline = pipeline
        # 标记"已下发音频、等待设备回 client_out_audio_over"：
        # 播放完成上报处理用它过滤迟到的/意外的上报（防误取消新一轮 pipeline）
        self._pending_out_audio_over = True
        try:
            result = await pipeline.run(iat_text)
            return result
        except Exception as e:
            logger.error(f"[Session:{self.session_id}] Pipeline 异常: {e}")
            return None
        finally:
            self._current_pipeline = None

    async def interrupt(self):
        logger.info(f"[Session:{self.session_id}] 执行硬中断...")
        self.cancel_event.set()

        if self._current_pipeline is not None:
            pipeline = self._current_pipeline
            for t in pipeline._tasks:
                if not t.done():
                    t.cancel()
            pipeline._tasks.clear()
            logger.info(f"[Session:{self.session_id}] 已取消当前 Pipeline 的所有 tasks")

        if self._watchdog_task and not self._watchdog_task.done():
            self._watchdog_task.cancel()
            self._watchdog_task = None

        self.stop_asr()
        self.runtime.reset()

        # 打断后不再期待设备回 client_out_audio_over（旧播放被终止）
        self._pending_out_audio_over = False

        await self.set_tts_playing(False)
        self.tts_playback_done.set()
        self.tts_audio_ended.set()

        # 注意会话 ID：pipeline/唤醒音/闹钟的音频都用 SID_TTS("0010")，
        # 必须结束同一会话，否则设备端正在播放的会话收不到结束帧、播放状态残留
        await self.channel.send_bytes(self.voice_generator.make_end_frame(SID_TTS))
        try:
            await self.channel.send_json({"type": "session_status", "status": "tts_real_end"})
        except Exception as e:
            logger.debug(f"[Session:{self.session_id}] 发送中断结束状态失败: {e}")

        logger.info(f"[Session:{self.session_id}] 硬中断完成")

    async def send_session_end(self):
        self.runtime.asr_processed = True
        # 通知 pipeline 停止发送数据，避免 session_end 后仍有 TTS 指令到达设备
        self.cancel_event.set()
        self._pending_out_audio_over = False
        await self.channel.send_json({"type": "session_status", "status": "iat_end"})
        await self.drain_asr()
        await self.fsm.set(SessionState.IDLE)
        await self.channel.send_json({"type": "session_status", "status": "session_end"})
        await self.channel.send_text("session_end")
        self._last_session_end_at = time.time()
        logger.info(f"[Session:{self.session_id}] 会话结束消息已发送")

    async def start_auto_conversation(self):
        """启动完整自动对话循环：ASR → Pipeline → 下一轮 ASR"""
        if self._closed:
            return

        await self.fsm.set(SessionState.ASR)
        await self.pre_connect_asr()

        def on_text(text):
            # 空文本（ASR 结束帧）不覆盖已有识别结果（同 ws_session_handler.on_asr_text 修复）
            if text:
                self.runtime.asr_full_text = text
                self.runtime.asr_last_result_time = time.time()
                # 实时下发 ASR 中间结果，屏幕边听边显示（VAD 结束后不再发，避免覆盖 LLM 字幕）
                if not self.runtime.asr_processed:
                    try:
                        asyncio.create_task(self._send_iat_partial(text))
                    except Exception:
                        pass

        async def _on_vad_end_auto():
            if self.runtime.asr_processed:
                return
            self.runtime.asr_processed = True

            await self.channel.send_json({"type": "session_status", "status": "iat_end"})

            text = self.runtime.asr_full_text
            logger.info(f"[Session:{self.session_id}] ASR 最终: {text}")
            self.billing.add_asr(self._billing_asr_minutes())
            await self.drain_asr()

            if not text.strip():
                await self.send_session_end()
                return

            # 钱包：余额不足时拒绝对话，播报充值提示
            if not await wallet_svc.device_can_chat(self.device_id):
                logger.info(f"[Session:{self.session_id}] 设备 {self.device_id} 归属用户余额不足，拒绝对话")
                await self._speak_and_end("余额不足，请联系管理员充值后再使用")
                return

            try:
                await self.channel.send_json({"type": "instruct", "command_id": "on_iat_cb", "data": text})
            except Exception as e:
                logger.debug(f"[Session:{self.session_id}] 发送 on_iat_cb 失败: {e}")

            result = await self.run_pipeline(text)

            # 钱包：本轮对话完成，按单次费用扣减归属用户余额
            from src.infrastructure.config import get_settings as _gs
            _cost = float(_gs().wallet_cost_per_round)
            if _cost > 0:
                await wallet_svc.deduct_for_device(self.device_id, _cost, "对话扣费")

            if self._closed or self.cancel_event.is_set():
                self.cancel_event.clear()
                return

            if result and getattr(result, 'stop_pipeline', False):
                logger.info(f"[Session:{self.session_id}] Pipeline 被 StopPipeline 终止，不启动下一轮")
                await self.fsm.set(SessionState.IDLE)
                # 计费：本轮对话结束（工具接管），保存记录并重置累计器
                await self.billing.save_record_and_reset()
                return

            # 计费：本轮对话结束，保存记录并重置累计器
            await self.billing.save_record_and_reset()
            await self._start_next_cycle()

        await self.start_asr(on_text, _on_vad_end_auto)
        await self.channel.send_json({"type": "session_status", "status": "iat_start"})
        logger.info(f"[Session:{self.session_id}] 自动对话循环已启动")
        await self.start_watchdog(_on_vad_end_auto)

    async def _start_next_cycle(self):
        await self.fsm.set(SessionState.ASR)
        if self.runtime.asr_processed:
            self.runtime.asr_processed = False
        await self.pre_connect_asr()

        def on_text(text):
            # 空文本（ASR 结束帧）不覆盖已有识别结果（同 ws_session_handler.on_asr_text 修复）
            if text:
                self.runtime.asr_full_text = text
                self.runtime.asr_last_result_time = time.time()
                # 实时下发 ASR 中间结果，屏幕边听边显示（VAD 结束后不再发，避免覆盖 LLM 字幕）
                if not self.runtime.asr_processed:
                    try:
                        asyncio.create_task(self._send_iat_partial(text))
                    except Exception:
                        pass

        async def _on_vad_end_cycle():
            if self.runtime.asr_processed:
                return
            self.runtime.asr_processed = True

            await self.channel.send_json({"type": "session_status", "status": "iat_end"})

            text = self.runtime.asr_full_text
            self.billing.add_asr(self._billing_asr_minutes())
            await self.drain_asr()

            if not text.strip():
                await self.send_session_end()
                return

            try:
                await self.channel.send_json({"type": "instruct", "command_id": "on_iat_cb", "data": text})
                await asyncio.sleep(0.03)
            except Exception as e:
                logger.debug(f"[Session:{self.session_id}] 发送 on_iat_cb 失败: {e}")

            result = await self.run_pipeline(text)

            if self._closed or self.cancel_event.is_set():
                return

            if result and getattr(result, 'stop_pipeline', False):
                logger.info(f"[Session:{self.session_id}] Pipeline 被 StopPipeline 终止，不启动下一轮")
                await self.fsm.set(SessionState.IDLE)
                # 计费：本轮对话结束（工具接管），保存记录并重置累计器
                await self.billing.save_record_and_reset()
                return

            # 计费：本轮对话结束，保存记录并重置累计器
            await self.billing.save_record_and_reset()
            await self._start_next_cycle()

        await self.start_asr(on_text, _on_vad_end_cycle)
        await self.channel.send_json({"type": "session_status", "status": "iat_start"})
        logger.info(f"[Session:{self.session_id}] 下一轮 ASR 已启动")
        await self.start_watchdog(_on_vad_end_cycle)

    async def _send_iat_partial(self, text: str) -> None:
        """实时下发 ASR 中间结果，让屏幕边听边显示"""
        try:
            await self.channel.send_json({"type": "instruct", "command_id": "on_iat_cb", "data": text})
        except Exception as e:
            logger.debug(f"[Session:{self.session_id}] 发送 ASR 中间结果失败: {e}")

    async def start_watchdog(self, on_vad_end):
        if self._watchdog_task and not self._watchdog_task.done():
            self._watchdog_task.cancel()

        async def _watchdog():
            try:
                max_asr_duration = 30.0
                while not self.runtime.asr_processed:
                    await asyncio.sleep(0.2)
                    if self.fsm.get() != SessionState.ASR:
                        continue
                    now = time.time()
                    lat = self.runtime.asr_last_audio_time
                    lr = self.runtime.asr_last_result_time
                    st = self.runtime.asr_start_time

                    if st and lr is None and now - st > self.no_speech_timeout:
                        # ASR 一直未产出任何识别结果 → 用户没有说话（mic 一直在传底噪音频，
                        # asr_last_audio_time 会持续更新，不能用它判断"没说话"）。
                        # 注意：用户开口后火山 ASR 首结果一般 <2s，5s 超时足以覆盖；
                        # 若个别情况下用户已开口但结果延迟，会走 30s max_asr_duration 兜底。
                        if lat is None:
                            logger.warning(
                                f"[Session:{self.session_id}] {self.no_speech_timeout}s 未收到音频"
                            )
                        else:
                            logger.warning(
                                f"[Session:{self.session_id}] {self.no_speech_timeout}s 无有效语音"
                            )
                        await self.send_session_end()
                        return

                    if lr and now - lr > self.silence_timeout and not self.runtime.asr_processed:
                        # 【绝不能在 watchdog 任务内 await on_vad_end()】on_vad_end 的
                        # drain_asr → stop_asr() 会 self._watchdog_task.cancel()——
                        # 而此时正在执行 on_vad_end 的恰恰就是 watchdog 任务自己，
                        # 取消会在下一个 await 点把 on_vad_end 静默杀死：iat_end 已发、
                        # final text 已打日志，但 pipeline 永远不启动、会话也不结束，
                        # 设备停在"等 TTS"直到 60s 看门狗（2026-10-25 11:38 实测：
                        # 打断后说话"多半"被整句丢弃，日志在 final text 后戛然而止）。
                        # 改成独立 task，与 _vad_cb 的 create_task 路径同构。
                        _t = asyncio.create_task(on_vad_end())
                        self._bg_tasks.add(_t)
                        _t.add_done_callback(self._bg_tasks.discard)
                        return

                    if st and now - st > max_asr_duration:
                        logger.warning(
                            f"[Session:{self.session_id}] ASR 运行超过 {max_asr_duration}s，强制停止"
                        )
                        self.stop_asr()
                        # 兜底：强制停止后必须通知设备结束会话，否则设备会一直停在"聆听中"
                        await self.send_session_end()
                        return
            except asyncio.CancelledError:
                pass
            except Exception as e:
                logger.error(f"[Session:{self.session_id}] Watchdog 异常: {e}")

        self._watchdog_task = asyncio.create_task(_watchdog())

    async def close(self):
        if self._closed:
            return
        self._closed = True

        logger.info(f"[Session:{self.session_id}] 开始关闭...")

        self.cancel_event.set()

        if self._watchdog_task and not self._watchdog_task.done():
            self._watchdog_task.cancel()

        # 清理预连接的 ASR WebSocket
        self.cancel_pre_asr()

        self.stop_asr()
        self.runtime.reset()
        self._pending_out_audio_over = False

        # 关闭本会话持有的网关（每次连接都会新建，内含 AsyncOpenAI 的
        # HTTPS 连接与 TTS 网关资源）——不释放的话进程退出时 GC 会在
        # 已关闭的事件循环上报 'Event loop is closed'
        for _gw_name in ("llm_processor", "tts_processor"):
            _gw = getattr(self, _gw_name, None)
            if _gw is not None and hasattr(_gw, "aclose"):
                try:
                    await asyncio.wait_for(_gw.aclose(), timeout=3.0)
                except asyncio.TimeoutError:
                    logger.warning(f"[Session:{self.session_id}] 关闭 {_gw_name} 超时")
                except Exception as e:
                    logger.debug(f"[Session:{self.session_id}] 关闭 {_gw_name} 异常: {e}")
                setattr(self, _gw_name, None)
        # asr_client 由连接层共享管理，此处只清理其预连接资源（上方 cancel_pre_asr）

        await self.set_tts_playing(False)
        self.tts_playback_done.set()
        self.tts_audio_ended.set()
        self._wake_audio_played.set()  # 唤醒 _do_wake_start 防止卡死

        self.conversation_memory._messages.clear()

        # 业务指标：会话关闭，记录会话时长
        try:
            get_metrics().track_session_closed(time.time() - self.session_start_time)
        except Exception:
            pass

        # 计费：保存本次会话用量记录（后台任务，失败不阻断关闭）
        try:
            from src.infrastructure.task_manager import background_task
            background_task(self.billing.save_record(), name=f"billing_save_{self.session_id}")
        except Exception as e:
            logger.debug(f"[Session:{self.session_id}] 保存计费记录调度失败: {e}")

        logger.info(f"[Session:{self.session_id}] 已关闭")


__all__ = ["Session", "SessionRuntime"]
