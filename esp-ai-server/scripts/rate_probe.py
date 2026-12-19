# -*- coding: utf-8 -*-
"""直播限速方案对比：同一源、同一套缩放/编码参数，只改"读流节奏"。

用法（容器内）：python3 /tmp/rate_probe.py <url> <fps> <q> <size> <秒> <mode> [sws]
  mode = re | readrate:1.3 | none
指标：起播（首帧）、产出 fps（=媒体时间/墙钟，<15 就是在慢慢落后直播边缘）、
出帧间隔、单帧字节。
"""
import asyncio
import os
import sys
import time

sys.path.insert(0, "/app")
from src.plugins.video_player import plugin as vp  # noqa: E402


async def main():
    url = sys.argv[1]
    fps = int(sys.argv[2])
    q = int(sys.argv[3])
    size = int(sys.argv[4])
    secs = float(sys.argv[5])
    mode = sys.argv[6] if len(sys.argv) > 6 else "re"
    sws = sys.argv[7] if len(sys.argv) > 7 else ""
    probe = await asyncio.to_thread(vp._probe_stream, url)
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
    if mode == "none":
        args = [a for a in args if a != "-re"]
    elif mode.startswith("readrate:"):
        i = args.index("-re")
        args[i:i + 1] = ["-readrate", mode.split(":", 1)[1]]
    if sws:
        # -sws_flags 是全局选项，插在输入前面才生效
        args.insert(1, "-sws_flags")
        args.insert(2, sws)
    print("mode=%s sws=%s src=%sx%s@%sfps" % (
        mode, sws or "default", probe.get("width"), probe.get("height"),
        probe.get("fps")), flush=True)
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
        try:
            chunk = await asyncio.wait_for(proc.stdout.read(65536), timeout=6)
        except asyncio.TimeoutError:
            print("!! 6 秒没有任何输出", flush=True)
            break
        if not chunk:
            break
        buf += chunk
        for f in vp._split_jpegs(buf):
            frames.append((time.perf_counter() - t0, len(f)))
    el = time.perf_counter() - t0
    try:
        proc.terminate()
        await asyncio.wait_for(proc.wait(), timeout=3)
    except Exception:
        pass
    err = b""
    try:
        err = await asyncio.wait_for(proc.stderr.read(), timeout=2)
    except Exception:
        pass
    if err:
        print("stderr:", err.decode("utf-8", "replace").strip()[-300:], flush=True)
    n = len(frames)
    if not n:
        print("结果：0 帧", flush=True)
        return
    sizes = [s for _, s in frames]
    first = frames[0][0]
    # 稳态帧率：丢掉前 20%，避免起播突发把均值抬高
    steady = frames[int(n * 0.2):]
    fps_steady = len(steady) / max(0.1, el - steady[0][0])
    print("结果：起播 %.1fs  总帧 %d  %.2ffps(稳态 %.2ffps)  媒体/墙钟 %.2f  "
          "单帧 %.2fKB  落后 %.1fs" % (
              first, n, n / el, fps_steady, n / el / fps,
              sum(sizes) / n / 1024.0, el - n / float(fps)), flush=True)
    gaps = sorted(frames[i][0] - frames[i - 1][0] for i in range(1, n))
    print("出帧间隔 ms: p50=%.0f p90=%.0f p99=%.0f max=%.0f" % (
        gaps[len(gaps) // 2] * 1000, gaps[int(len(gaps) * 0.9)] * 1000,
        gaps[min(len(gaps) - 1, int(len(gaps) * 0.99))] * 1000, gaps[-1] * 1000),
        flush=True)


asyncio.run(main())
