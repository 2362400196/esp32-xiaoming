# -*- coding: utf-8 -*-
"""只测 ffmpeg 出帧侧：和插件用同一套参数，看它到底能不能稳定吐出 N fps。

用法（容器内）：python /tmp/src_measure.py <url> <fps> <q> <size> <seconds>
"""
import asyncio
import json
import os
import sys
import tempfile
import time

sys.path.insert(0, "/app")
from src.plugins.video_player import plugin as vp  # noqa: E402


async def main():
    url = sys.argv[1]
    fps = int(sys.argv[2])
    q = int(sys.argv[3])
    size = int(sys.argv[4])
    secs = float(sys.argv[5])
    probe = await asyncio.to_thread(vp._probe_stream, url)
    print("probe:", json.dumps(probe, ensure_ascii=False), flush=True)
    has_audio = bool(probe.get("has_audio"))
    read_fd = write_fd = -1
    if has_audio:
        read_fd, write_fd = os.pipe()
        os.set_blocking(read_fd, False)
    args = vp._live_ffmpeg_args(vp._ffmpeg_bin(), url, fps, q, "", has_audio,
                                write_fd, False, probe.get("format", ""),
                                vcodec=probe.get("vcodec", ""),
                                width=int(probe.get("width") or 0),
                                height=int(probe.get("height") or 0),
                                size=size)
    if os.environ.get("NOR"):
        args = [a for a in args if a != "-re"]
        print("(去掉 -re：测解码/编码上限)", flush=True)
    print("args:", " ".join(args), flush=True)
    proc = await asyncio.create_subprocess_exec(
        *args, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        pass_fds=(write_fd,) if write_fd >= 0 else ())
    if write_fd >= 0:
        os.close(write_fd)
    t0 = time.perf_counter()
    buf = bytearray()
    frames = []
    while time.perf_counter() - t0 < secs:
        chunk = await asyncio.wait_for(proc.stdout.read(65536), timeout=5)
        if not chunk:
            break
        buf += chunk
        for f in vp._split_jpegs(buf):
            frames.append((time.perf_counter() - t0, len(f)))
    try:
        proc.terminate()
        await asyncio.wait_for(proc.wait(), timeout=3)
    except Exception:
        pass
    el = time.perf_counter() - t0
    if read_fd >= 0:
        try:
            os.close(read_fd)
        except OSError:
            pass
    err = b""
    try:
        err = await asyncio.wait_for(proc.stderr.read(), timeout=2)
    except Exception:
        pass
    if err:
        print("ffmpeg stderr:", err.decode("utf-8", "replace")[-500:], flush=True)
    n = len(frames)
    sizes = [s for _, s in frames]
    print("frames=%d elapsed=%.1fs fps=%.2f" % (n, el, n / el), flush=True)
    if n:
        print("size KB: min=%.2f mean=%.2f max=%.2f" % (
            min(sizes) / 1024.0, sum(sizes) / n / 1024.0, max(sizes) / 1024.0), flush=True)
        # 出帧间隔分布：看是不是"一大团 + 长时间静默"
        gaps = [frames[i][0] - frames[i - 1][0] for i in range(1, n)]
        gaps_sorted = sorted(gaps)
        print("gap ms: p50=%.0f p90=%.0f p99=%.0f max=%.0f" % (
            gaps_sorted[len(gaps_sorted) // 2] * 1000,
            gaps_sorted[int(len(gaps_sorted) * 0.9)] * 1000,
            gaps_sorted[min(len(gaps_sorted) - 1, int(len(gaps_sorted) * 0.99))] * 1000,
            gaps_sorted[-1] * 1000), flush=True)
        # 每 200ms 桶里的帧数：峰值就是"瞬时突发"
        buckets = {}
        for t, _ in frames:
            k = int(t / 0.2)
            buckets[k] = buckets.get(k, 0) + 1
        print("per-200ms frames: max=%d zero-buckets=%d/%d" % (
            max(buckets.values()), sum(1 for k in range(int(el / 0.2)) if buckets.get(k, 0) == 0),
            int(el / 0.2)), flush=True)


asyncio.run(main())
