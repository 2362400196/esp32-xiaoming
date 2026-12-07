"""小智 AI 音频编解码：Opus（16kHz / 单声道 / 60ms 帧）。

设备与服务器之间传输的二进制帧是裸 Opus 数据，而服务端 TTS 一般输出 PCM，
因此服务端需要本地 Opus 编解码器。

不依赖第三方 Python 封装（pyogg 0.6.x 的 ``OpusEncoder`` 只是占位实现），
这里直接用 ctypes 调用 libopus：

1. 优先使用 pyogg 随包附带的 ``opus.dll`` / ``libopus.so``（Windows wheel 自带）；
2. 回退系统库（Debian: ``apt install libopus0``，macOS: ``brew install opus``）；
3. 也可通过环境变量 ``ESP_AI_LIBOPUS`` 指定动态库绝对路径。

libopus 不可用时抛出 :class:`OpusUnavailableError`，由接入层给出明确日志。
"""
from __future__ import annotations

import ctypes
import ctypes.util
import os
import sys
import threading
from contextlib import suppress
from pathlib import Path

from src.infrastructure.logging import get_logger

logger = get_logger(__name__)

# 小智协议固定参数
SAMPLE_RATE = 16000
CHANNELS = 1
FRAME_DURATION_MS = 60
FRAME_SAMPLES = SAMPLE_RATE * FRAME_DURATION_MS // 1000  # 960
FRAME_BYTES = FRAME_SAMPLES * 2  # PCM16 单声道 60ms = 1920 字节

# libopus 常量
_OPUS_APPLICATION_AUDIO = 2049
_OPUS_MAX_PACKET_BYTES = 4000


class OpusUnavailableError(RuntimeError):
    """libopus 动态库不可用。"""


_lib = None
_lib_error: Exception | None = None
_lib_lock = threading.Lock()


def _candidate_paths() -> list[str]:
    """按优先级生成 libopus 候选路径/名称。"""
    candidates: list[str] = []

    env = os.environ.get("ESP_AI_LIBOPUS", "")
    if env:
        candidates.append(env)

    # pyogg wheel 自带的动态库（跨平台安装最省事的来源）
    try:
        import pyogg  # type: ignore

        base = Path(pyogg.__file__).resolve().parent
        if sys.platform.startswith("win"):
            candidates.append(str(base / "opus.dll"))
        elif sys.platform == "darwin":
            candidates.extend([str(base / "libopus.dylib"), str(base / "opus.dylib")])
        else:
            candidates.extend([str(base / "libopus.so"), str(base / "libopus.so.0")])
    except Exception:
        pass

    # 系统库
    if sys.platform.startswith("win"):
        candidates.append("opus.dll")
    elif sys.platform == "darwin":
        candidates.extend(["libopus.dylib", "opus.dylib"])
    else:
        candidates.extend(["libopus.so.0", "libopus.so"])
    for name in ("opus", "libopus"):
        found = ctypes.util.find_library(name)
        if found:
            candidates.append(found)

    # 去重且保持顺序
    seen: set[str] = set()
    unique: list[str] = []
    for item in candidates:
        if item and item not in seen:
            seen.add(item)
            unique.append(item)
    return unique


def _declare(lib: ctypes.CDLL) -> None:
    """声明 libopus 函数签名，避免 ctypes 默认 int 截断指针。"""
    lib.opus_encoder_create.argtypes = [
        ctypes.c_int32,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_int),
    ]
    lib.opus_encoder_create.restype = ctypes.c_void_p

    lib.opus_encode.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_int16),
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_ubyte),
        ctypes.c_int32,
    ]
    lib.opus_encode.restype = ctypes.c_int32

    lib.opus_encoder_destroy.argtypes = [ctypes.c_void_p]
    lib.opus_encoder_destroy.restype = None

    lib.opus_decoder_create.argtypes = [
        ctypes.c_int32,
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_int),
    ]
    lib.opus_decoder_create.restype = ctypes.c_void_p

    lib.opus_decode.argtypes = [
        ctypes.c_void_p,
        ctypes.c_char_p,
        ctypes.c_int32,
        ctypes.POINTER(ctypes.c_int16),
        ctypes.c_int,
        ctypes.c_int,
    ]
    lib.opus_decode.restype = ctypes.c_int

    lib.opus_decoder_destroy.argtypes = [ctypes.c_void_p]
    lib.opus_decoder_destroy.restype = None

    lib.opus_strerror.argtypes = [ctypes.c_int]
    lib.opus_strerror.restype = ctypes.c_char_p


def load_libopus() -> ctypes.CDLL:
    """加载 libopus（进程内单例）。不可用时抛 :class:`OpusUnavailableError`。"""
    global _lib, _lib_error
    if _lib is not None:
        return _lib
    with _lib_lock:
        if _lib is not None:
            return _lib
        if _lib_error is not None:
            raise OpusUnavailableError(str(_lib_error))

        errors: list[str] = []
        for candidate in _candidate_paths():
            try:
                lib = ctypes.CDLL(candidate)
                _declare(lib)
                # 探测一次编码器创建，确认动态库真的可用
                err = ctypes.c_int(0)
                probe = lib.opus_encoder_create(SAMPLE_RATE, CHANNELS, _OPUS_APPLICATION_AUDIO, ctypes.byref(err))
                if not probe or err.value != 0:
                    raise OSError(f"opus_encoder_create failed: {err.value}")
                lib.opus_encoder_destroy(probe)
                _lib = lib
                logger.info(f"[Xiaozhi] 已加载 libopus: {candidate}")
                return _lib
            except Exception as e:  # noqa: BLE001 - 逐个候选尝试，失败原因汇总
                errors.append(f"{candidate}: {e}")

        _lib_error = OpusUnavailableError(
            "未找到可用的 libopus 动态库；请安装 libopus（或 pip install pyogg 使用其自带库），"
            "也可用环境变量 ESP_AI_LIBOPUS 指定路径。尝试过："
            + "；".join(errors or ["(无候选)"])
        )
        raise _lib_error


def is_available() -> bool:
    """libopus 是否可用（不会抛异常，用于连接前快速判断）。"""
    try:
        load_libopus()
        return True
    except OpusUnavailableError:
        return False


def _opus_error(lib: ctypes.CDLL, code: int) -> str:
    try:
        raw = lib.opus_strerror(code)
        if raw:
            return raw.decode("utf-8", "ignore")
    except Exception:
        pass
    return f"opus error {code}"


class OpusEncoder:
    """单连接 Opus 编码器（16kHz / 单声道 / 60ms）。"""

    def __init__(
        self,
        sample_rate: int = SAMPLE_RATE,
        channels: int = CHANNELS,
        frame_duration_ms: int = FRAME_DURATION_MS,
    ) -> None:
        self._lib = load_libopus()
        self.sample_rate = sample_rate
        self.channels = channels
        self.frame_duration_ms = frame_duration_ms
        self.frame_samples = sample_rate * frame_duration_ms // 1000
        self.frame_bytes = self.frame_samples * channels * 2

        err = ctypes.c_int(0)
        self._handle = self._lib.opus_encoder_create(
            sample_rate, channels, _OPUS_APPLICATION_AUDIO, ctypes.byref(err)
        )
        if not self._handle or err.value != 0:
            raise OpusUnavailableError(
                f"opus_encoder_create 失败: {_opus_error(self._lib, err.value)}"
            )

    def encode(self, pcm: bytes) -> bytes:
        """编码一帧 PCM16（不足按静音补齐，超出截断）。"""
        if not self._handle:
            return b""
        data = pcm
        if len(data) < self.frame_bytes:
            data = data + b"\x00" * (self.frame_bytes - len(data))
        elif len(data) > self.frame_bytes:
            data = data[: self.frame_bytes]

        pcm_arr = (ctypes.c_int16 * self.frame_samples).from_buffer_copy(data)
        out = (ctypes.c_ubyte * _OPUS_MAX_PACKET_BYTES)()
        ret = self._lib.opus_encode(
            self._handle, pcm_arr, self.frame_samples, out, _OPUS_MAX_PACKET_BYTES
        )
        if ret < 0:
            logger.warning(f"[Xiaozhi] Opus 编码失败: {_opus_error(self._lib, ret)}")
            return b""
        return bytes(out[:ret])

    def close(self) -> None:
        if self._handle:
            try:
                self._lib.opus_encoder_destroy(self._handle)
            except Exception as e:
                logger.debug(f"[Xiaozhi] 销毁 Opus 编码器异常: {e}")
            self._handle = None

    def __del__(self):  # pragma: no cover - 解释器退出时的兜底
        with suppress(Exception):
            self.close()


class OpusDecoder:
    """单连接 Opus 解码器（默认 16kHz / 单声道 / 60ms）。"""

    def __init__(
        self,
        sample_rate: int = SAMPLE_RATE,
        channels: int = CHANNELS,
        frame_duration_ms: int = FRAME_DURATION_MS,
    ) -> None:
        self._lib = load_libopus()
        self.sample_rate = sample_rate
        self.channels = channels
        self.frame_samples = sample_rate * frame_duration_ms // 1000

        err = ctypes.c_int(0)
        self._handle = self._lib.opus_decoder_create(sample_rate, channels, ctypes.byref(err))
        if not self._handle or err.value != 0:
            raise OpusUnavailableError(
                f"opus_decoder_create 失败: {_opus_error(self._lib, err.value)}"
            )

    def decode(self, opus_data: bytes) -> bytes:
        """解码一个 Opus 包为 PCM16 字节；失败返回空字节串。"""
        if not self._handle or not opus_data:
            return b""
        out = (ctypes.c_int16 * self.frame_samples)()
        ret = self._lib.opus_decode(
            self._handle, opus_data, len(opus_data), out, self.frame_samples, 0
        )
        if ret < 0:
            logger.debug(f"[Xiaozhi] Opus 解码失败: {_opus_error(self._lib, ret)}")
            return b""
        return ctypes.string_at(out, ret * self.channels * 2)

    def close(self) -> None:
        if self._handle:
            try:
                self._lib.opus_decoder_destroy(self._handle)
            except Exception as e:
                logger.debug(f"[Xiaozhi] 销毁 Opus 解码器异常: {e}")
            self._handle = None

    def __del__(self):  # pragma: no cover - 解释器退出时的兜底
        with suppress(Exception):
            self.close()


__all__ = [
    "CHANNELS",
    "FRAME_BYTES",
    "FRAME_DURATION_MS",
    "FRAME_SAMPLES",
    "SAMPLE_RATE",
    "OpusDecoder",
    "OpusEncoder",
    "OpusUnavailableError",
    "is_available",
    "load_libopus",
]
