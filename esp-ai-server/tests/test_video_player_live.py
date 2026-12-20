# -*- coding: utf-8 -*-
"""视频链接（直播）推流发送侧的单元测试——不需要设备、不需要 ffmpeg。

锁死两条不变量：
  1. 通道队列水位永远不超闸（LIVE_Q_HIGH），不会把几 MB 积压堆在发送侧；
  2. 丢帧可以，丢时间轴不行——"投入 + 闸丢 + 超时丢" 始终等于目标帧率×时长；
  3. 发送超时按丢帧处理，不抛异常（不会再塌成 1fps 或误判断流）。
"""
import asyncio
import time
import types

import pytest

from src.plugins.video_player import plugin as vp

JPEG = b"\xff\xd8" + b"\x00" * 5100 + b"\xff\xd9"


class _SlowChannel:
    """模拟 WSChannel：_lo 是 500 深队列，消费者按 drain_bps 排空。"""

    def __init__(self, drain_bps: float = 2048.0) -> None:
        self._lo: asyncio.Queue = asyncio.Queue(maxsize=500)
        self.drain_bps = drain_bps
        self.max_backlog = 0
        self.delivered = 0
        self._task = None

    async def start(self) -> None:
        self._task = asyncio.create_task(self._drain())

    async def _drain(self) -> None:
        while True:
            pkt = await self._lo.get()
            self.delivered += 1
            await asyncio.sleep(len(pkt) / self.drain_bps)

    async def send_bytes(self, data: bytes) -> None:
        self.max_backlog = max(self.max_backlog, self._lo.qsize())
        await self._lo.put(data)

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass


class _StuckChannel(_SlowChannel):
    """send_bytes 永远卡住超过 0.25s：验证超时=丢帧而不是中止。"""

    async def send_bytes(self, data: bytes) -> None:
        await asyncio.sleep(vp.LIVE_SEND_TIMEOUT_S + 0.2)


def _make_stream(channel, monkeypatch, fps: int = 20):
    monkeypatch.setattr(vp, "_job_log", lambda *a, **k: None)
    tm = types.SimpleNamespace(channel=channel)
    stream = vp._LiveStream("jid-test", "AA:BB:CC:DD:EE:FF", tm,
                            "http://example.com/live.m3u8", fps, vp.LIVE_JPEG_Q, "",
                            {"has_audio": False, "duration": 0.0, "format": "hls"}, 0)
    # 画质自适应会重拉 ffmpeg：单测里不能真起进程（example.com 是 404），
    # 只记录"第几次重拉、当时的 q"。
    stream.respawns = []

    async def _fake_respawn():
        stream.respawns.append(stream.quality)

    monkeypatch.setattr(stream, "_respawn_source", _fake_respawn)
    return stream


async def _feed(stream, fps: int, jpeg: bytes = JPEG) -> None:
    """按目标帧率往本地帧队列塞帧（相当于 ffmpeg 出帧）。"""
    while not stream.stop:
        stream._push_frame(jpeg)
        await asyncio.sleep(1.0 / fps)


def test_link_verdict_separates_path_from_device():
    """内核错误码为"发出无人确认"时要报通路中断，不能报成设备 WiFi 问题。

    现场证据：固件旁路探针 4 次 connect 超时 1.5s 满，同期 WiFi 关联/RSSI/CPU
    都正常 —— 是设备与服务器之间的数据通路间歇静默。
    """
    kind, why = vp._link_verdict(None, OSError(110, "Connection timed out"))
    assert kind == "path"
    assert "网络通路中断" in why and "非设备故障" in why
    assert "WiFi" not in why

    kind, why = vp._link_verdict(None, ConnectionResetError(104, "Connection reset"))
    assert kind == "path" and "连接被中途断开" in why

    # 拿不到任何证据（容器里看的是 caddy 桥接段）时不下结论
    kind, why = vp._link_verdict(None)
    assert kind == "unknown" and "链路静默" in why


@pytest.mark.asyncio
async def test_live_link_loss_reconnects_from_live_edge(monkeypatch):
    """直播断链不再中止：等设备新通道 → 重新收流 → 时间轴从 1 重排。

    实测空口静默会让设备整条 WS 断掉（cwnd→1、RTO 退避到 20 秒），10~20 秒后
    它带着新通道回来；直播没有"播到第几帧"可续，只能从最新分片整段重开。
    """
    ch = _SlowChannel()
    await ch.start()
    stream = _make_stream(ch, monkeypatch, 15)
    stream.seq = 500
    stream.audio_sent = 9999
    stream.queue.put_nowait(b"stale")
    calls = {}
    new_ch = _SlowChannel()

    async def fake_wait():
        return types.SimpleNamespace(channel=new_ch), new_ch

    async def fake_teardown():
        calls["teardown"] = True

    async def fake_spawn():
        calls["spawn"] = True

    async def fake_play(tm, fps, count):
        calls["play"] = (fps, count)

    monkeypatch.setattr(stream, "_wait_new_channel", fake_wait)
    monkeypatch.setattr(stream, "_teardown", fake_teardown)
    monkeypatch.setattr(stream, "_spawn", fake_spawn)
    monkeypatch.setattr(vp, "_net_play_cmd", fake_play)

    assert await stream._resume_after_link_loss(None) is True
    assert stream.channel is new_ch, "通道要换成设备重连后的新通道"
    assert stream.seq == 0 and stream.audio_sent == 0, "直播重开要重排时间轴"
    assert stream.queue.empty(), "旧分片的帧不能带进新会话"
    assert calls["play"] == (15, 0), "必须重新让设备进入收流状态（count=0 表示直播）"
    assert calls["teardown"] and calls["spawn"]
    assert stream.resumes == 1


@pytest.mark.asyncio
async def test_big_frames_raise_quality_instead_of_dropping_fps(monkeypatch):
    """单帧超预算时先抬 q 重拉流，帧率保持不变（用户口径：15fps 是硬指标）。

    实测同一条源单帧能从 1.8KB 跳到 3.4KB（切到高动态画面），固定 q 守不住
    15fps；码率闸必须先去压单帧，而不是把帧率降到 11fps。
    """
    ch = _SlowChannel(drain_bps=1024 * 1024)
    await ch.start()
    stream = _make_stream(ch, monkeypatch, 15)
    # 用显式预算，别依赖默认值：默认预算跟着链路拐点调过（见 LIVE_BYTE_BUDGET_MAX），
    # 这条用例要验的是"单帧×帧率超预算 → 先抬 q"，预算必须卡在 5.1KB×15fps 之下。
    stream.budget = 42 * 1024
    stream.video_burst = 2 * stream.budget
    assert stream.quality == vp.LIVE_JPEG_Q
    feed = asyncio.create_task(_feed(stream, 15))
    pump = asyncio.create_task(stream._pump_once())
    await asyncio.sleep(2.6)
    stream.stop = True
    await asyncio.sleep(0.05)
    for task in (pump, feed):
        task.cancel()
    for task in (pump, feed):
        try:
            await task
        except asyncio.CancelledError:
            pass
    await ch.stop()

    assert stream.respawns, "单帧 5.1KB×15fps 超预算，应当抬 q 重拉流"
    assert stream.respawns[0] == vp.LIVE_JPEG_Q + vp.LIVE_Q_STEP
    assert stream.abr_fps == 15, "抬 q 的路径不能再把帧率降下去"


@pytest.mark.asyncio
async def test_backlog_gated_and_timeline_kept(monkeypatch):
    """慢对端（0.5KB/s）下：水位不超闸，时间轴仍按目标帧率推进。

    对端排空速率要足够低（512B/s）：本地帧环加深到 24 之后，2KB/s 的对端在 4 秒
    窗口里还堆不到闸线，测不出水位闸。
    """
    ch = _SlowChannel(drain_bps=256.0)
    await ch.start()
    # 用 10fps：Windows 上 asyncio.sleep 有 ~15ms 粒度，20fps 量出来会偏低
    fps = 10
    stream = _make_stream(ch, monkeypatch, fps)
    # 这一条只验水位闸：用 1KB 的小帧，免得 80KB/2s 的平滑闸先把节拍卡住
    tiny = b"\xff\xd8" + b"\x00" * 1000 + b"\xff\xd9"
    feed = asyncio.create_task(_feed(stream, fps, tiny))
    pump = asyncio.create_task(stream._pump_once())
    t0 = time.perf_counter()
    await asyncio.sleep(5.0)
    elapsed = time.perf_counter() - t0
    stream.stop = True
    await asyncio.sleep(0.05)
    pump.cancel()
    feed.cancel()
    for task in (pump, feed):
        try:
            await task
        except asyncio.CancelledError:
            pass
    await ch.stop()

    # 1) 水位闸生效：从不超闸，队列不会堆成几 MB
    assert ch.max_backlog <= vp.LIVE_Q_HIGH, (ch.max_backlog, vp.LIVE_Q_HIGH)
    assert stream.gate_skip > 0, "慢对端下应当触发水位闸丢帧"
    # 2) 时间轴没丢：投入 + 丢弃 ≈ 目标帧率 × 时长
    pulls = stream.sent_frames + stream.gate_skip + stream.send_skip
    # Windows 上 asyncio.sleep 粒度 ~15ms，节拍会有 10%~20% 的亏损；Linux 上没这个问题
    # Windows 上 asyncio.sleep 粒度约 15ms，实测帧率会在目标值上下抖（7.5~12），
    # 这里只锁"时间轴没被水位闸带偏"，不追求精确帧率。
    assert pulls / elapsed == pytest.approx(fps, rel=0.35), (pulls, elapsed)
    # 3) 水位闸兜住了积压，正常不会走到"发送超时"这条兜底
    assert stream.send_skip == 0


@pytest.mark.asyncio
async def test_send_timeout_drops_frame_without_raising(monkeypatch):
    """发送超时 = 丢这一帧、seq 照常前进，不抛异常、不判断流。"""
    ch = _StuckChannel()
    stream = _make_stream(ch, monkeypatch, 10)
    stream.audio_eof = True
    ok = await stream._send_frame(JPEG)
    assert ok is False
    assert stream.send_skip == 1
    assert stream.sent_frames == 0
    assert stream.seq == 1, "丢帧也要递增 seq，否则设备会以为是同一帧"


# ── ebook/ 本地 AVI：MJPEG 已 240x240 时整段 copy，不二次编码 ──────────
def test_ffmpeg_args_copy_when_mjpeg_240(monkeypatch):
    args = vp._live_ffmpeg_args("ffmpeg", "/app/src/plugins/video_player/ebook/avi_demo.avi",
                                6, 7, "", True, -1, True, "avi",
                                vcodec="mjpeg", width=240, height=240, size=240)
    assert "-c:v" in args and args[args.index("-c:v") + 1] == "copy"
    assert "-q:v" not in args, "copy 路径不能再设编码质量"
    assert "-vf" not in args, "源本来就是 240x240，不需要缩放滤镜"
    assert "-re" in args, "本地点播也要按原生速率读，否则整段突发"


def test_ffmpeg_args_transcode_when_size_differs():
    args = vp._live_ffmpeg_args("ffmpeg", "http://example.com/a.m3u8", 6, 7, "",
                                True, -1, False, "hls",
                                vcodec="mjpeg", width=640, height=480, size=240)
    assert "-c:v" in args and args[args.index("-c:v") + 1] == "mjpeg"
    assert "-q:v" in args
    assert any("scale=240:240" in a for a in args)


def _local_avi() -> str:
    path = vp.MEDIA_DIR / "avi_demo.avi"
    if not path.is_file():
        pytest.skip("ebook/avi_demo.avi 不存在")
    try:
        vp._ffmpeg_bin()
    except vp.VideoError:
        pytest.skip("本机没有 ffmpeg")
    return str(path)


def test_probe_local_avi_reports_duration_and_codec():
    info = vp._probe_stream(_local_avi())
    assert info["ok"] is True
    assert info["duration"] > 1.0, "本地 AVI 必须拿到总时长，才能按点播收尾"
    assert info["vcodec"] == "mjpeg"
    assert (info["width"], info["height"]) == (240, 240)
    assert info["has_audio"] is True


def test_local_file_is_always_vod(monkeypatch):
    """本地文件即使探测不到时长也算点播：绝不能当直播无限重拉。"""
    monkeypatch.setattr(vp, "_job_log", lambda *a, **k: None)
    tm = types.SimpleNamespace(channel=_SlowChannel())
    stream = vp._LiveStream("jid", "AA", tm, _local_avi(), 6, 7, "",
                            {"has_audio": True, "duration": 0.0, "format": "avi"}, 0)
    assert stream.mode == "vod"


def test_audio_preroll_skipped_in_main_stream():
    """垫片推过的音频要在主拉流里用 -ss 跳过，否则设备会重复播这 2.4 秒。"""
    args = vp._live_ffmpeg_args("ffmpeg", "/app/src/plugins/video_player/ebook/avi_demo.avi",
                                6, 7, "", True, -1, True, "avi",
                                vcodec="mjpeg", width=240, height=240,
                                audio_ss=vp.LIVE_PREROLL_S)
    assert "-ss" in args
    assert float(args[args.index("-ss") + 1]) == pytest.approx(vp.LIVE_PREROLL_S)
    # 视频侧不能被 -ss 带走：画面必须从第 0 秒开始
    assert args.index("-ss") > args.index("-map")


@pytest.mark.asyncio
async def test_preroll_noop_for_url_source(monkeypatch):
    """网络链接没有本地随机读能力：不垫片，免得白拉一遍流。"""
    monkeypatch.setattr(vp, "_job_log", lambda *a, **k: None)
    tm = types.SimpleNamespace(channel=_SlowChannel())
    stream = vp._LiveStream("jid", "AA", tm, "http://example.com/a.m3u8", 6, 7, "",
                            {"has_audio": True, "duration": 0.0, "format": "hls"}, 0)
    await stream.send_preroll()
    assert stream.preroll_s == 0.0
    assert stream.audio_sent == 0


# ── 本地 VOD 断链续播 ──────────────────────────────────────────────
def _vod_stream(tm, monkeypatch):
    monkeypatch.setattr(vp, "_job_log", lambda *a, **k: None)
    return vp._LiveStream("jid", "AA", tm, _local_avi(), 6, 7, "",
                          {"has_audio": True, "duration": 826.5, "format": "avi",
                           "vcodec": "mjpeg", "width": 240, "height": 240}, 0)


def test_resume_seeks_ffmpeg_to_device_position():
    """续播用输入级 -ss 从设备报的位置重拉，且不再重复推音频垫片。"""
    args = vp._live_ffmpeg_args("ffmpeg", "/app/src/plugins/video_player/ebook/xyy.avi",
                                6, 7, "", True, -1, True, "avi",
                                vcodec="mjpeg", width=240, height=240,
                                audio_ss=0.0, seek_s=10.0, size=240)
    assert "-ss" in args
    assert float(args[args.index("-ss") + 1]) == pytest.approx(10.0)
    assert args.index("-ss") < args.index("-i"), "续播的 -ss 必须放在 -i 前面（输入级）"
    assert "-c:v" in args and args[args.index("-c:v") + 1] == "copy"


@pytest.mark.asyncio
async def test_resume_after_link_loss_continues_from_device_seq(monkeypatch):
    """通道被换掉后：等新通道、按设备帧号续上 seq，不从头重播。"""
    old_ch = _SlowChannel()
    new_ch = _SlowChannel()
    tm = types.SimpleNamespace(channel=old_ch)
    stream = _vod_stream(tm, monkeypatch)
    stream.seq = 40
    stream.sent_frames = 40
    stream.send_preroll_done = True
    stream.preroll_s = vp.LIVE_PREROLL_S

    async def fake_wait():
        return types.SimpleNamespace(channel=new_ch), new_ch

    async def fake_seq(tm_new):
        return 60

    spawned = []

    async def fake_spawn():
        spawned.append(stream.start_s)

    monkeypatch.setattr(stream, "_wait_new_channel", fake_wait)
    monkeypatch.setattr(stream, "_query_dev_seq", fake_seq)
    monkeypatch.setattr(stream, "_spawn", fake_spawn)

    assert await stream._resume_after_link_loss(tm) is True
    assert stream.channel is new_ch, "必须切到新通道，否则继续往死 socket 写"
    assert stream.seq == 60, "seq 要接着设备的帧号，不能归零"
    assert stream.start_s == pytest.approx(10.0), "60 帧 / 6fps = 片源第 10 秒"
    assert stream.preroll_s == 0.0, "垫片只在开头用一次，续播不能再跳 2.4 秒"
    assert stream.resumes == 1
    assert spawned == [pytest.approx(10.0)]


@pytest.mark.asyncio
async def test_resume_skipped_when_device_already_at_end(monkeypatch):
    """设备已经播到片尾：不再拉流，直接收尾。"""
    tm = types.SimpleNamespace(channel=_SlowChannel())
    stream = _vod_stream(tm, monkeypatch)

    async def fake_wait():
        return tm, tm.channel

    async def fake_seq(tm_new):
        return stream.total + 5

    async def fake_spawn():
        raise AssertionError("已经播完就不该再起 ffmpeg")

    monkeypatch.setattr(stream, "_wait_new_channel", fake_wait)
    monkeypatch.setattr(stream, "_query_dev_seq", fake_seq)
    monkeypatch.setattr(stream, "_spawn", fake_spawn)

    assert await stream._resume_after_link_loss(tm) is True
    assert stream.stop is True
    assert stream.resumes == 0


@pytest.mark.asyncio
async def test_resume_aborts_when_device_reports_no_position(monkeypatch):
    """设备重连后不回报位置（多半已退出网络播放）：不能盲推。"""
    tm = types.SimpleNamespace(channel=_SlowChannel())
    stream = _vod_stream(tm, monkeypatch)

    async def fake_wait():
        return tm, tm.channel

    async def fake_seq(tm_new):
        return None

    async def fake_spawn():
        raise AssertionError("拿不到设备位置就不该起 ffmpeg")

    monkeypatch.setattr(stream, "_wait_new_channel", fake_wait)
    monkeypatch.setattr(stream, "_query_dev_seq", fake_seq)
    monkeypatch.setattr(stream, "_spawn", fake_spawn)

    assert await stream._resume_after_link_loss(tm) is False
    assert stream.resumes == 0


@pytest.mark.asyncio
async def test_resume_not_used_for_live_source(monkeypatch):
    """直播流没有可续的位置：维持原行为（中止），不要对着死通道空转。"""
    monkeypatch.setattr(vp, "_job_log", lambda *a, **k: None)
    tm = types.SimpleNamespace(channel=_SlowChannel())
    stream = vp._LiveStream("jid", "AA", tm, "http://example.com/a.m3u8", 6, 7, "",
                            {"has_audio": True, "duration": 0.0, "format": "hls"}, 0)
    assert await stream._resume_after_link_loss(tm) is False
    assert stream.resumes == 0


# ── 判静默阈值 / 等待恢复窗口 ──────────────────────────────────────
def _live_stream(tm):
    return vp._LiveStream("jid", "AA", tm, "http://example.com/a.m3u8", 6, 7, "",
                          {"has_audio": True, "duration": 0.0, "format": "hls"}, 0)


def test_silence_threshold_leaves_room_for_radio_recovery():
    """判静默阈值必须留够空口自愈时间：设备 10~13 秒才带着新通道回来。

    历史事故：阈值 7 秒 + 等待窗口 20 秒，设备回来时任务已经被拆掉（4/4 次画面
    都没续上）。这里锁死"阈值 ≥ 60 秒、等待窗口与阈值同源、点播窗口比设备的
    25 秒续推窗口长"。
    """
    assert vp.LIVE_DEV_SILENCE_S >= 60.0
    assert vp.LIVE_RECOVER_WINDOW_S == vp.LIVE_DEV_SILENCE_S
    assert vp.LIVE_RESUME_WINDOW_S > 25.0, "设备续推窗口是 25 秒，服务端必须等得更久"
    assert vp._LiveStream._recover_window_s(
        types.SimpleNamespace(mode="live", is_file=False)) == vp.LIVE_RECOVER_WINDOW_S
    assert vp._LiveStream._recover_window_s(
        types.SimpleNamespace(mode="vod", is_file=True)) == vp.LIVE_RESUME_WINDOW_S


@pytest.mark.asyncio
async def test_wait_new_channel_logs_remaining_seconds(monkeypatch):
    """等待恢复期间要打"已等 / 还剩"进度，不能只留一句"没重连上，收尾"。"""
    logs = []
    monkeypatch.setattr(vp, "_job_log", lambda jid, msg, *a, **k: logs.append(msg))
    monkeypatch.setattr(vp, "_tm_for_mac", lambda mac: None)  # 设备还没回来
    monkeypatch.setattr(vp, "LIVE_RECOVER_WINDOW_S", 0.6)
    monkeypatch.setattr(vp, "LIVE_RECOVER_LOG_S", 0.0)
    stream = _live_stream(types.SimpleNamespace(channel=_SlowChannel()))

    t0 = time.perf_counter()
    assert await stream._wait_new_channel() is None
    assert time.perf_counter() - t0 < 3.0, "窗口到了就收，不能一直等"
    assert any("等待设备恢复" in m and "还剩" in m for m in logs), logs


@pytest.mark.asyncio
async def test_wait_new_channel_returns_at_once_when_user_stops(monkeypatch):
    """用户主动停止播放不能被 60 秒等待窗口拖住。"""
    monkeypatch.setattr(vp, "_job_log", lambda *a, **k: None)
    stream = _live_stream(types.SimpleNamespace(channel=_SlowChannel()))
    stream.stop = True
    t0 = time.perf_counter()
    assert await stream._wait_new_channel() is None
    assert time.perf_counter() - t0 < 0.2


# ── 拉流失败原因分类 / 降档后的重连帧率 ────────────────────────────
def test_pull_error_message_classifies():
    geo = vp._pull_error_message(
        "Error opening input files: Connection timed out", "https://idclive.hljtv.com/x.m3u8")
    assert "源不可达" in geo and "地区限制" in geo
    denied = vp._pull_error_message("Server returned 403 Forbidden", "https://a.com/x.m3u8")
    assert "源拒绝访问" in denied
    link = vp._pull_error_message("some weird io error", "https://a.com/x.m3u8")
    assert "链路问题" in link


def test_spawn_fps_follows_abr(monkeypatch):
    """降档后重连要按降下来的帧率出流，别再用用户填的 10fps 重拉。"""
    monkeypatch.setattr(vp, "_job_log", lambda *a, **k: None)
    tm = types.SimpleNamespace(channel=_SlowChannel())
    stream = vp._LiveStream("jid", "AA", tm, "http://example.com/a.m3u8", 10, 7, "",
                            {"has_audio": True, "duration": 0.0, "format": "hls"}, 0)
    assert stream._spawn_fps() == 10
    stream.abr_fps = 6
    assert stream._spawn_fps() == 6
    stream.abr_fps = 4
    assert stream._spawn_fps() == 4


class _RecChannel(_SlowChannel):
    """记下每次 send_bytes 的时刻与字节数，用来看"任意 2 秒窗口"的字节峰值。"""

    def __init__(self) -> None:
        super().__init__(drain_bps=1e9)   # 对端不慢，瓶颈只可能来自发送端平滑
        self.sent: list[tuple[float, int]] = []

    async def send_bytes(self, data: bytes) -> None:
        self.sent.append((time.perf_counter(), len(data)))
        await super().send_bytes(data)


@pytest.mark.asyncio
async def test_pacing_caps_two_second_bytes(monkeypatch):
    """发送端平滑：源给 200KB/s（10fps×20KB），发出去仍守 40KB/s+2 秒桶。

    实测 CCTV-13 这类源会在起播/换分片时把几帧挤在 100ms 内吐出来，
    2 秒滑窗峰值 102KB≈51KB/s——那种尖峰会把设备接收缓冲打满。
    """
    ch = _RecChannel()
    await ch.start()
    fps = 10
    big = b"\xff\xd8" + b"\x00" * 20000 + b"\xff\xd9"
    stream = _make_stream(ch, monkeypatch, fps)

    async def feed_big() -> None:
        while not stream.stop:
            stream._push_frame(big)
            await asyncio.sleep(1.0 / fps)

    feeder = asyncio.create_task(feed_big())
    pump = asyncio.create_task(stream._pump_once())
    await asyncio.sleep(4.0)
    stream.stop = True
    await asyncio.sleep(0.05)
    pump.cancel()
    feeder.cancel()
    for task in (pump, feeder):
        try:
            await task
        except asyncio.CancelledError:
            pass
    await ch.stop()

    sent = ch.sent
    assert sent, "一帧都没发出去"
    total = sum(n for _, n in sent)
    # 4 秒内最多：窗口容量（2×预算）+ 预算 × 4s，留 15% 余量给计时抖动
    assert total <= (stream.video_burst + stream.budget * 4) * 1.15, total
    # 任意 2 秒窗口不能超窗口容量太多
    for i, (t0, _) in enumerate(sent):
        win = sum(n for t, n in sent[i:] if t - t0 <= 2.0)
        assert win <= stream.video_burst * 1.15, (win, stream.video_burst)
    # 仍然在持续出帧（不是卡死），且节拍按目标帧率推进
    assert stream.sent_frames >= 5


@pytest.mark.asyncio
async def test_source_stall_reported_before_device_watchdog(monkeypatch):
    """上游停流要被报成「源已停流」，不能误报成「设备假在线」。

    实测 CCTV-13：HLS 分片列表冻结在 2023-01-19，ffmpeg 读满 8 秒就不再有新
    帧；设备收不到就不回报位置，7 秒看门狗先开火会把根因指错人到 WiFi 上。
    """
    ch = _SlowChannel(drain_bps=1e9)
    await ch.start()
    stream = _make_stream(ch, monkeypatch, 5)
    stream.src_respawns = vp.LIVE_SRC_RESPAWN_MAX     # 重拉次数已用尽
    stream.last_frame_at = time.perf_counter() - 30   # 半分钟没有新帧
    stream.dev_at = time.perf_counter() - 30          # 设备也不回报（表象相同）
    with pytest.raises(vp.VideoError) as ei:
        await asyncio.wait_for(stream._pump_once(), timeout=6.0)
    msg = str(ei.value)
    assert "源已停流" in msg
    assert "假在线" not in msg
    await ch.stop()


@pytest.mark.asyncio
async def test_source_stall_respawns_before_giving_up(monkeypatch):
    """第一次停流先重连拉流并清掉看门狗计时，不立刻收尾。"""
    ch = _SlowChannel(drain_bps=1e9)
    await ch.start()
    stream = _make_stream(ch, monkeypatch, 5)
    calls = []

    async def fake_respawn():
        calls.append(1)
        stream.last_frame_at = time.perf_counter()   # 新进程又开始出帧了

    monkeypatch.setattr(stream, "_respawn_source", fake_respawn)
    stream.last_frame_at = time.perf_counter() - 30
    stream.dev_at = time.perf_counter() - 30
    pump = asyncio.create_task(stream._pump_once())
    await asyncio.sleep(2.6)
    stream.stop = True
    await asyncio.sleep(0.05)
    pump.cancel()
    try:
        await pump
    except asyncio.CancelledError:
        pass
    await ch.stop()
    assert calls == [1], calls
    assert stream.src_respawns == 1
    assert stream.dev_at == 0.0


