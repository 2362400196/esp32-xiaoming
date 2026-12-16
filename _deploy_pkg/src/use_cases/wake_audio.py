from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import socket
import uuid
from dataclasses import dataclass, field
from typing import Any, List, Optional

from src.infrastructure.config import get_settings, SID_TTS, SID_CONNECTED, SCREEN_WIDTH, SCREEN_HEIGHT
from src.infrastructure.logging import get_logger
from src.interfaces.tts_factory import build_tts_route, synthesize_once
from src.interfaces.tts_gateways import VoiceGenerator
from src.domain.services import MemoryService
from src.domain.entities import Conversation, Message
from src.use_cases.session_fsm import SessionState

logger = get_logger(__name__)

_CHUNK_SIZE = 2048

# TTS 合成结果的最小有效长度（字节）。
# 火山 TTS 流式合成中途失败（SessionFailed/Error/超时）时可能不抛异常而提前 return，
# 此时已收到的部分音频（截断的 MP3）会被当作完整结果发送，设备端播放极短片段近乎无声。
# 低于该阈值视为合成失败，触发重试。64kbps/24kHz 下 2048 字节 ≈ 0.25s，正常“我在呢”≥8KB。
_MIN_WAKE_AUDIO_BYTES = 2048

# 唤醒音频 TTS 合成总超时（秒）。
# 火山 TTS 连接/合成偶发半开无响应时，若无总超时，ensure_cache 的 _cache_lock
# 会被长时间占用，导致后续所有唤醒都卡在等待锁上（只能靠重启服务端恢复）。
WAKE_AUDIO_SYNTH_TIMEOUT = 15.0


class WakeAudioManager:
    def __init__(self, voice_generator: VoiceGenerator | None = None):
        self._mp3_cache: bytes | None = None
        self._voice_generator = voice_generator or VoiceGenerator()
        self._cache_lock = asyncio.Lock()  # 防止并发 ensure_cache 竞争
        self._cache_config_signature: str | None = None  # 缓存对应的配置签名

    @property
    def voice_generator(self) -> VoiceGenerator:
        return self._voice_generator

    def _get_wakeup_cfg(self, user_config, key: str, default):
        """从 user_config.wakeup_config 取值，回退到 settings.wakeup 全局配置"""
        if user_config and hasattr(user_config, 'wakeup_config') and user_config.wakeup_config:
            return user_config.wakeup_config.get(key, default)
        return default

    def _build_config_signature(self, user_config=None) -> str:
        """根据唤醒音频相关配置生成签名，用于检测配置是否变化"""
        settings = get_settings()
        wake_text = self._get_wakeup_cfg(user_config, 'text', settings.wakeup.text)
        audio_source = self._get_wakeup_cfg(user_config, 'source', settings.wakeup.audio_source)
        # 包含 TTS provider 与音色：不同设备/不同引擎要用各自的声音，
        # 只比 voice_type 会漏掉"provider 换了但音色名恰好相同"的情况
        provider = ""
        if user_config is not None:
            provider = getattr(user_config, "tts_type", "") or ""
        voice_type = ""
        if user_config and hasattr(user_config, 'tts_config') and user_config.tts_config:
            voice_type = user_config.tts_config.get("voice_type", "")
        return f"{wake_text}|{audio_source}|{provider}|{voice_type}"

    async def ensure_cache(self, user_config=None):
        """确保唤醒音频缓存已就绪，加锁防止并发竞争，配置变化时自动重建缓存"""
        settings = get_settings()
        if not self._get_wakeup_cfg(user_config, 'cache_enabled', settings.wakeup.audio_cache_enabled):
            logger.info("[WakeAudio] 缓存已关闭，跳过加载")
            return None

        # 检查配置是否变化：如果缓存对应的配置与当前请求的配置不同，清除旧缓存
        current_signature = self._build_config_signature(user_config)
        if self._mp3_cache is not None and self._cache_config_signature != current_signature:
            logger.info(f"[WakeAudio] 配置已变化 (旧={self._cache_config_signature}, 新={current_signature})，清除旧缓存")
            self._mp3_cache = None
            self._cache_config_signature = None

        if self._mp3_cache is not None:
            return self._mp3_cache

        # 加锁防止多个协程同时合成（如连接初始化预热 + 首次唤醒 play 同时触发）
        async with self._cache_lock:
            # 双重检查：拿到锁后可能已被其他协程填充
            if self._mp3_cache is not None:
                return self._mp3_cache

            mp3_file = os.path.join(
                os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                "app", "audio", "dou.mp3",
            )

            audio_source = self._get_wakeup_cfg(user_config, 'source', settings.wakeup.audio_source)
            if audio_source == "file" and os.path.isfile(mp3_file):
                try:
                    with open(mp3_file, "rb") as f:
                        self._mp3_cache = f.read()
                    self._cache_config_signature = current_signature
                    logger.info(f"[WakeAudio] 已加载唤醒音频文件: {mp3_file} ({len(self._mp3_cache)} bytes)")
                except Exception as e:
                    logger.error(f"[WakeAudio] 加载唤醒音频文件失败: {e}")
                    self._mp3_cache = None
            else:
                if audio_source == "file":
                    logger.info(f"[WakeAudio] 唤醒音频文件不存在: {mp3_file}，回退到 TTS 合成")
                else:
                    logger.info("[WakeAudio] 音频来源=tts，使用 TTS 合成")
                self._mp3_cache = await self._tts_synthesize(user_config=user_config)
                if self._mp3_cache is None:
                    # 冷启动/网络波动时 TTS 连接可能不稳，首次失败后重建网关重试一次
                    logger.warning("[WakeAudio] 首次 TTS 合成失败/结果异常，重试一次")
                    self._mp3_cache = await self._tts_synthesize(user_config=user_config)
                if self._mp3_cache is not None:
                    self._cache_config_signature = current_signature
            return self._mp3_cache

    async def _tts_synthesize(self, user_config=None) -> bytes | None:
        settings = get_settings()
        wake_text = self._get_wakeup_cfg(user_config, 'text', settings.wakeup.text)
        logger.info(f"[WakeAudio] TTS 预合成唤醒音频: {wake_text}")

        # 统一 TTS 路由：provider 由设备的 tts_type 决定，插件优先、内置回退。
        # 凭据字段完全交给该 provider 的插件/网关解释（腾讯是 app_id/secret_id/
        # secret_key，千问/讯飞又不一样），这里不再拼火山的专属字段。
        route = build_tts_route(user_config=user_config, sample_rate=24000, purpose="唤醒音频")
        if route is None:
            logger.error(
                "[WakeAudio] 当前 TTS provider 无可用实现（插件未安装且无内置网关），"
                "无法合成唤醒音频"
            )
            return None

        logger.info(
            f"[WakeAudio] TTS 路由: provider={route.provider}, "
            f"来源={'插件' if route.is_plugin else '内置'}"
        )

        result = await synthesize_once(
            route, wake_text, timeout=WAKE_AUDIO_SYNTH_TIMEOUT
        )
        if not result:
            logger.error("[WakeAudio] TTS 合成唤醒音频失败：未取到音频数据")
            return None
        if len(result) < _MIN_WAKE_AUDIO_BYTES:
            # 截断/异常数据不可用：不缓存，交给上层重试
            logger.error(
                f"[WakeAudio] TTS 合成结果异常过短: {len(result)} bytes "
                f"(< {_MIN_WAKE_AUDIO_BYTES})，视为合成失败"
            )
            return None
        logger.info(f"[WakeAudio] TTS 合成完成: {len(result)} bytes")
        return result

    async def play(self, channel, user_config=None) -> bool:
        """播放唤醒音频。

        Returns:
            True: 已成功下发音频（设备会回复 client_out_audio_over）
            False: 无可用音频（TTS 合成失败/结果异常/播放被关闭），调用方应跳过等待
        """
        settings = get_settings()
        if not self._get_wakeup_cfg(user_config, 'play_enabled', settings.wakeup.audio_play_enabled):
            logger.info("[WakeAudio] 播放已关闭，跳过")
            return False
        audio_data = await self.ensure_cache(user_config=user_config)
        if not audio_data:
            logger.error("[WakeAudio] 无音频数据，跳过唤醒提示")
            return False

        try:
            await channel.send_json({"type": "play_audio", "tts_task_id": SID_TTS})
            await channel.send_json({"type": "session_status", "status": "tts_chunk_start"})

            _TOTAL = len(audio_data)
            sent = 0
            while sent < _TOTAL:
                chunk = audio_data[sent : sent + _CHUNK_SIZE]
                sent += len(chunk)
                frame = self._voice_generator.make_tts_frame(SID_TTS, chunk, "00")
                await channel.send_bytes(frame)
                await asyncio.sleep(0.02)

            # status="02"：唤醒音频播完即进入 ASR，避免设备恢复唤醒监听产生空窗
            await channel.send_bytes(self._voice_generator.make_end_frame(SID_TTS, status="02"))
            await channel.send_json({"type": "session_status", "status": "tts_real_end"})

            logger.info(f"[WakeAudio] 唤醒音频已发送: {_TOTAL} bytes")
            return True
        except Exception as e:
            logger.error(f"[WakeAudio] 播放唤醒音频失败: {e}")
            return False
    def clear_cache(self):
        self._mp3_cache = None
        self._cache_config_signature = None
        logger.info("[WakeAudio] 唤醒音频缓存已清除")

