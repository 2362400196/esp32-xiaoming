"""video_player — 设备端视频播放插件。

设备侧没有视频解码器，官方所说的"视频播放"本质是把视频拆成一帧帧图片。
本插件负责：

1. 把 GIF/WebP 动图或内置演示动画，按目标帧率采样成 240x240 JPEG 帧；
2. 每帧编码成 `data:image/jpeg;base64,...`，拼成一个 `.vvp` 文本包；
3. 用固件已有的 `sd_write` 指令分块写进设备 SD（不用 sd_download：
   实测设备 HTTPS 只有 3~4KB/s，100KB 包要几十秒，弱网下回执还容易丢）；
4. 有音轨的片源优先调固件 `video_play`：固件从 SD 读帧包 + MP3，PCM 直通
   I2S，并以音频为主时钟做丢帧/保持；旧固件或无音轨时才回退 Lua 播放器。

两种播放来源，按需选：
  - SD 模式（_play_asset，默认）：整包先落 SD，播放期间完全不联网，最稳；
  - 网络模式（_play_net，`net` API / play_video_net 工具）：服务端把同一个
    .vvp 按帧经 WS 实时推给固件（session_id="2000"/"2001"），固件收帧进小
    环形缓冲、解码直推屏，MP3 边解边喂 I2S。点开就出画面、不占 SD；弱网
    来不及就跳帧、音频优先、缓冲空了定格等待。240x240 q6 约 6KB/帧，
    8fps ≈ 50KB/s，接近实测 WS 下行上限，所以默认 8fps。

实测能力（wt9932s31_tiny / 240x240）：
  - LVGL 全屏刷新单帧约 66ms，硬上限约 15fps；
  - 直推（draw_bitmap）解码约 21ms/帧，SD 15fps 片源能跑满 15fps；
  - 网络模式实测 5fps×8.4KB（42KB/s）连续 22 秒：实收 4.9fps、跳帧 0、
    音画时钟差 ±40ms、音频缓冲 100~300ms、两端丢帧 0。
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import re
import secrets
import shutil
import socket
import struct
import subprocess
import time
import unicodedata
import zlib
from pathlib import Path

from PIL import Image, ImageDraw, UnidentifiedImageError

from src.use_cases._plugin_helpers import (
    get_device_registry,
    get_logger,
    http_request,
    request_device_result,
    send_device_command,
    tool,
)

logger = get_logger(__name__)

PLUGIN_DIR = Path(__file__).resolve().parent
MEDIA_DIR = PLUGIN_DIR / "ebook"

FRAME_W = 240
FRAME_H = 240
JPEG_QUALITY = 72
DEFAULT_FPS = 6
MAX_FPS = 7
MIN_FPS = 3
DEFAULT_SECONDS = 12
MAX_SECONDS = 30
MAX_FRAMES = 240

DEVICE_DIR = "/sdcard/video"
DEVICE_BUNDLE = DEVICE_DIR + "/current.vvp"
DEVICE_AUDIO = DEVICE_DIR + "/current.mp3.b64"
DEVICE_PLAYER = DEVICE_DIR + "/player.lua"

# 中文片源别名表：{"熊出没第1集": "bxc1"}。文件本身仍用短 ASCII 名（拷卡方便、
# 路径字节少），说中文名时按这张表翻成实际文件名。
TITLES_FILE = MEDIA_DIR / "titles.json"

KEEP_BUNDLES = 12

# 大素材提醒阈值：超过这个量级仍然允许 SD 下发，但会明确提示很慢
# （不再硬拦截——用户要 SD 模式就按 SD 模式走，不偷偷换成网络播放）。
UPLOAD_WARN_BYTES = 12 * 1024 * 1024

# ── 网络边下边播（WS 推流，不落 SD）──────────────────────────────
# 固件收到 session_id="2000"/"2001" 的二进制消息后进小环形缓冲：JPEG 就地
# 解码直推屏、MP3 边解边喂 I2S，音频是唯一主时钟。服务端只负责把 ebook/
# 里现成的 .vvp 按帧、.mp3.b64 按块推下去，**不重新转码**。
NET_SID_VIDEO = b"2000"
NET_SID_AUDIO = b"2001"
NET_FRAME_HDR = struct.Struct("<HHBB")   # seq / total / fps / flags
NET_FPS_DEFAULT = 15
# 上限 20（片源 15fps 时会被 src_fps 卡在 15）：240x240 q6 每帧约 5~6KB，
# 20fps ≈ 100~118KB/s，仍在天线修复后实测的 123KB/s 天花板之下。
# 200KB/s 会掉到 17KB/s（TCP 反压），所以不要超过 128。
NET_FPS_MAX = 20
NET_FPS_MIN = 3
NET_AUDIO_CHUNK = 2500
# 发送侧字节预算（B/s）：链路实测在 34~110KB/s 之间波动，超过这条线就宁可
# 跳帧不发——数据灌进 TCP/设备接收缓冲后只会换来 5 秒阻塞和"假在线"停流。
# 96KB/s ≈ 15fps×5.3KB 视频 + 4KB/s 音频，留出约 20% 余量给重传。
NET_BYTE_BUDGET_BPS = 96 * 1024
NET_AUDIO_LEAD_S = 1.6      # 音频提前量：设备靠它吸收抖动，音频绝不丢
NET_LATE_DROP_S = 0.30      # 视频晚到超过这个值就丢帧，往回追时间轴
NET_TICK_S = 0.008
# 单次发送超时：设备 WiFi 掉线后内核里的 TCP 缓冲还能"吃掉"几十 KB，服务端
# send_bytes 会一直返回成功，页面看着像"还在推流"（实测就这样假活了 100+ 秒）。
# 一旦某次发送阻塞超过这个时间，说明对端不再收包，直接中止并报真因。
NET_SEND_TIMEOUT_S = 5.0
NET_TAIL_WAIT_S = 2.0       # 推完后再等设备把音频尾巴播完
# 断线续推：设备断链后不会立刻收尾（固件把时间轴钉住、音频停喂，最多等
# 15 秒），服务端这边等它重连上新通道、报出"播到第几帧"，再从那里接着推。
# 服务端窗口要比设备略长，免得先放弃。
NET_RESUME_WINDOW_S = 20.0
NET_RESUME_TICK_S = 0.4
# 闭环流控：时间轴基准是**服务端墙钟**（= 片源实时），设备上报的位置只用来封顶
# ——发送点最多领先设备播放位置 NET_DEV_WINDOW_FRAMES 帧。
NET_FEEDBACK_S = 1.0          # 位置反馈周期
# 发送点最多领先设备播放位置多少帧（信用窗口）。设备侧帧环 24 槽、TCP 窗口
# 100~290KB（320x240 一帧 6~12KB），12 帧既不会打满环，也不会灌死 TCP。
# 以前这里是"设备位置 + 0.6s 外推"直接当时间轴基准，等于把"音频喂入速率"和
# "设备媒体时钟"接成闭环：喂得慢 → 设备音频主时钟慢 → 上报位置慢 → 喂得更慢，
# 整条链稳定在任意小于 1.0 的倍速上（2026-12-19 现场实测 0.52x 和 0.9x：
# 320x240 6fps 片源只上屏 3.1~5.4fps，而设备解码 30ms/推屏 45ms、环常空）。
# 2026-12-20 实测：12 帧（2s@6fps）时设备一旦被断链/续推推歪 1.5~3.5s，就再也追不
# 回来——发送点被"设备位置+12"钉住，设备永远只拿到刚够播的帧（环 0 帧、跳帧 0），
# A/V 偏差从 -1.3s 一路固定到 -3.5s。放到 18 帧（3s）给设备留出追赶余量。
NET_DEV_WINDOW_FRAMES = 18
NET_VIDEO_LEAD_S = 0.30       # 视频最多领先设备播放位置这么多
NET_RESYNC_BACK_S = 2.0       # 设备落后超过这么多秒就把发送位置拉回来
# 弱网自适应：一条有序 WS 通道上，视频字节会挡在音频前面（头阻塞）。链路吃不
# 下推流帧率时音频被拖慢，设备的音频主时钟就整体变慢（实测 20fps / ~34KB/s
# 时只跑到 0.44 倍速）。所以按"设备前进倍率"回调视频帧率：掉帧、但音频和
# 时间轴保持实时。倍率的分母是**实际发帧率**（见 feedback_loop），不是片源帧率。
NET_ABR_LOW = 0.50            # 倍率低于它 → 降帧（只当"真顶住"用；见 feedback_loop）
NET_ABR_HIGH = 0.97           # 倍率高于它 → 慢慢升回
NET_ABR_FPS_MIN = 4.0
# 反馈丢了就别抢跑：没有设备位置时服务端只能按墙钟发，一旦发满片源帧率
# （15fps×5.3KB ≈ 80KB/s）就会把一条实测只有 ~40KB/s 的链路灌死——设备接收
# 窗口关闭、双向静默（"假在线"），最后靠 15 秒读超时才恢复。这里在无反馈
# 期间同时压两样东西：帧率上限和字节预算。设备一回报位置就自动解封。
NET_FEEDBACK_LOST_FPS = 8.0
NET_BYTE_BUDGET_LOST_BPS = 48 * 1024

# ── 通用「视频链接」：ffmpeg 拉流 → 240x240 JPEG + 16k 单声道 MP3 ──────
# 和上面的网络播放共用同一条 WS 推流通道（2000/2001）与帧头格式，区别只在
# 片源由 ffmpeg 现场拉：点播（MP4/FLV 等有总时长）把总帧数写进帧头、播完收尾；
# 直播（HLS/RTSP 等无尽头）总帧数填 0，帧序号 seq 只按已推帧数递增，靠设备的
# 音频主时钟对齐——所以不需要知道总帧数。
LIVE_DEFAULT_FPS = 15        # 15fps 是硬指标：低于它的画面肉眼就是卡顿
# 分辨率档：0 = 设备屏幕原生（按设备上报的宽高 1:1 出帧，设备端铺满、不留黑边），
# 页面默认就是这一档；正数是"最长边框"——编码尺寸按屏幕比例缩进这个框
# （见 _fit_encode_size）。这里**不再是白名单**：页面选 208 就按 208 出帧，
# 不允许被悄悄换成别的档（历史上就是把非白名单值兜底成 160，设备 320x240
# 上报了却一直按 160x120 出帧，画面糊得看不清）。
LIVE_SIZE_NATIVE = 0
LIVE_SIZE_MIN = 64           # 小于这个值没意义，按原生处理前的下限保护
LIVE_SIZE_MAX = 640          # 再大设备也铺不下，纯属浪费带宽
LIVE_DEFAULT_SIZE = LIVE_SIZE_NATIVE
LIVE_FPS_MIN = 3
LIVE_FPS_MAX = 20
LIVE_JPEG_Q = 10             # 起始画质（-q:v，数值越大越省字节）；内容变复杂时按下面自动抬高
# 画质自适应：帧率是硬指标（用户口径："至少 15fps，5fps 完全不能接受"），单帧
# 字节超预算时先抬 q 把画面压小、重拉一次流，绝不先掉帧率。同一场景里 q 抬到
# 上限还超预算（极少见）才退回降帧。
LIVE_Q_MAX = 20
LIVE_Q_STEP = 2
LIVE_Q_ESCALATE_MIN_S = 8.0   # 两次抬 q 的最小间隔（含重拉流的启动耗时）
LIVE_AUDIO_RATE = 16000     # 设备 ES8311 链路 SPK_SAMPLE_RATE=16k，同率不做重采样
LIVE_AUDIO_KBPS = 20        # 实测 20k 与 16k 都落到 2.0KB/s（24k 是 3.0KB/s），省 1KB/s 给视频
LIVE_AUDIO_CHUNK = NET_AUDIO_CHUNK
# 固件 NET_PREBUFFER_BYTES=6000：设备攒够 6KB 音频才起播。视频必须等音频攒够
# 之后再发第一帧，否则预缓冲期间 8 槽帧环被最早的帧占满、新帧全丢，起播后
# 画面永远落后音频一个环深度（实测会持续定格）。
LIVE_PREBUF_BYTES = 6400
# 本地片源（ebook 里的 AVI）的音频垫片时长：设备要攒够 6KB 音频才起播，按 24kbps
# 实时等要 2.1 秒，这 2 秒里 ffmpeg 已经出了 2 秒画面、全被丢掉，于是整个片子
# 音画错位 2 秒。本地文件是随机读的，先把开头这段音频一次性解出来推给设备占位，
# 主拉流再从这段之后接上音频，画面从第 0 秒开始。
LIVE_PREROLL_S = 2.4
# 本地 VOD 断链续播：通道被设备重连换掉后，等新通道出现，再按设备回报的帧号
# 重新拉流。设备自己的续推窗口是 25 秒（固件 NET_RESUME_WINDOW_MS），服务端必须
# 等得比它长——否则设备还在窗口里等服务端，服务端已经判失败收尾了。
LIVE_RESUME_WINDOW_S = 30.0
LIVE_RESUME_TICK_S = 0.4
LIVE_RESUME_MAX = 30        # 单次任务内最多续播次数，防止死循环重连风暴
# 等设备恢复期间，每 5 秒往任务日志打一条"还剩多少秒"：把"还在等"和"已经判
# 失败"在日志里分开，页面/日志不会看着像卡死。
LIVE_RECOVER_LOG_S = 5.0
LIVE_TICK_S = 0.008
# 本地帧环深度：ffmpeg 出帧不是匀速的（实测 CCTV-13 一簇 7~9 帧挤在 200ms 里，
# 然后静默 200~400ms）。深度 3 时每簇只能留住 3 帧，其余全被当"丢帧"扔掉：
# 50 秒实测投入 547 帧、丢 163 帧，白丢 3.3fps。留 24 帧（≈1.6 秒）把这簇吸收
# 掉，由发送节拍均匀吐出去；满了仍按"丢最旧"处理，延迟不会累积。
LIVE_QUEUE_DEPTH = 45       # 本地帧环深度（≈3 秒@15fps）：-readrate 追边时上游会
                            # 一次吐出一两秒的帧，环浅了只能丢最旧；环深同时就是
                            # 端到端延迟上限（45 帧≈3 秒，卡住"延迟不超 3 秒"这条线）
LIVE_SEND_TIMEOUT_S = 0.25  # 单帧发送超时：超时按"丢帧"处理，绝不让发送把节拍拖死
LIVE_Q_HIGH = 24            # 通道队列水位闸（≈4 秒缓冲）：超了直接丢帧，延迟不累积
LIVE_ABR_POLL_S = 5.0       # 向设备问一次"播到第几帧"（闭环流控基准）的周期
LIVE_ABR_COOLDOWN_S = 12.0  # 重拉 ffmpeg 后的冷却：这段时间的"实收骤降"不算数
LIVE_ABR_RATIO = 0.6        # 设备实收 / 目标帧率 低于它 → 降一档 fps
LIVE_ABR_FPS_MIN = 4        # 自适应最低帧率；再低就只记日志建议手动降画质
# 视频字节预算（B/s）：一帧多大是画面内容决定的，能发几帧受设备 WS 下行约束。
# 两个画质预设各自带预算：流畅档 160/q10/15fps≈28KB/s；清晰档设备原生/q11/15fps
# 约 97KB/s（见下），预算 112KB/s 留余量，免得码率闸以为"发不起"而去抬 q（越抬越糊）。
LIVE_BYTE_BUDGET_BPS = 96 * 1024
# 预算上限 = 实测链路拐点。2026-12-19 在对端（ESP32-S31，家宽出口 18Mbps 下行）
# 上用插件自带的 wsdown 纯下行压测：48KB/s→实收 46.4、120KB/s→实收 104.8
# （87%），再往上 160/200KB/s 时设备端 WiFi 直接掉线（射频假死 + DNS 失败）。
# 也就是说这条 WS 的可持续下行是 105~120KB/s，以前的 80KB/s 硬上限把 15fps
# 卡死：320x240 一帧 q9 实测 8.2KB，15fps 要 123KB/s，80KB/s 只够 9~10fps，
# 而且码率闸会先抬 q（q9→19）把画面压到 5KB 一帧——这就是"又模糊又卡"。
LIVE_BYTE_BUDGET_MAX = 112 * 1024
# 画质预设：**只给"页面上没填"的项兜底**（见 _api_live）。帧率/质量/分辨率三个
# 框只要填了就以页面为准，预设绝不覆盖用户显式选的尺寸——历史上就是预设无条件
# 覆盖 size，设备上报了 320x240 却一直按预设的 160 出帧。
#   流畅 = 160 q10 15fps ≈ 28KB/s
#   清晰 = 设备原生 320x240 q13 15fps ≈ 97KB/s（固定片源实测单帧 6.4KB；q11 要
#          108KB/s、q9 要 123KB/s，都会顶到甚至越过链路拐点。q13 是"15fps 稳在
#          拐点以内"与"画面不糊"的交点；高动态时段单帧会涨到 8.6KB，码率闸
#          再抬到 q15（实测仍能守 15fps）。
LIVE_PRESETS = {
    "smooth": {"size": 160, "fps": 15, "quality": 10, "budget_kb": 64},
    "sharp": {"size": LIVE_SIZE_NATIVE, "fps": 15, "quality": 13, "budget_kb": 112},
}
LIVE_DEFAULT_PRESET = "sharp"
# 设备看门狗：设备会"WS 看着还在、其实一个字节都收不到"（假在线/射频假死）。
# 这时服务端 send 全是 0ms、吞吐正常、队列不涨，页面只会显示"推流中"骗人。
# 用设备回报播放位置的鲜度判定：60 秒没回报才判静默（设备正常时 5 秒必回一次）。
# 阈值不能像以前那样卡 7 秒：固件旁路探针已证实这类静默是**数据通路**间歇断
# （同期 WiFi 关联/RSSI/CPU 全正常），设备 10~13 秒就能自愈并带着新通道回来；
# 7 秒就判死的结果是设备回来时任务已被拆掉（实测 4/4 次画面都没续上）。
# 真离线另有快路：流控轮询拿到 offline 会立刻报"设备已离线"，不等这里。
LIVE_DEV_SILENCE_S = 60.0
# 判静默后等设备重连的窗口：与静默阈值同源，留够"设备回来 + 重拉 ffmpeg 重建
# 会话"的时间。用户主动停止不受影响：等待循环里 stop 一置位就立刻返回。
LIVE_RECOVER_WINDOW_S = LIVE_DEV_SILENCE_S
# 发送端平滑（滑动窗口）：ffmpeg 即使加了 -re，HLS 起播时也会把同一分段的前几帧
# 一起吐出来（实测 CCTV-13：5 帧挤在 90ms 内，2 秒滑窗峰值 102KB≈51KB/s），
# 这种瞬时尖峰正是在设备接收缓冲上打出空洞的元凶。这里硬卡"任意 2 秒窗口内的
# 视频字节 ≤ 2×预算"，窗口满了这一帧留到下一拍发，不丢帧、不破坏时间轴。
LIVE_VIDEO_BPS = 40 * 1024
LIVE_WINDOW_S = 2.0
LIVE_VIDEO_BURST = int(2 * LIVE_VIDEO_BPS)
# 发送端平滑（令牌桶）：ffmpeg 即使加了 -re，HLS 起播时也会把同一分段的前几帧
# 上游停流：直播 HLS 的分片列表如果不再刷新（实测 CCTV-13 那条是 2023-01-19 的
# 冻结列表，MEDIA-SEQUENCE 12 秒不变），ffmpeg 会卡在最后一个分片后面一直等，
# 服务端就没有新帧可发。这时设备当然也不回报位置——但根因在源，不能报成
# "设备假在线"。超过这个秒数没有新帧就先重连拉流，两次都拉不到就按源停流收尾。
LIVE_SRC_STALL_S = 6.0
LIVE_SRC_RESPAWN_MAX = 2
# 读流倍速：0 = 用 -re（1.0 倍速）；>0 = 用 -readrate（追到直播边缘再跟着走）。
LIVE_READRATE = float(os.environ.get("ESP_AI_LIVE_READRATE", "1.3"))
LIVE_RECONNECT_DELAY_S = 1.2
LIVE_RECONNECT_MAX = 5      # 单次任务内最多重连次数（0 = 不限）
LIVE_PROC_TERM_WAIT_S = 2.0
LIVE_PROXY_ENV = "ESP_AI_STREAM_PROXY"
LIVE_FFMPEG_ENV = "ESP_AI_FFMPEG"
# 容器里没有 ffmpeg，静态版放在持久卷（/app/data）里——重建镜像/容器都不丢。
LIVE_FFMPEG_CANDIDATES = ("/app/data/bin/ffmpeg",)
LIVE_URL_SCHEMES = ("http://", "https://", "rtsp://", "rtmp://", "udp://", "tcp://")

# 进程兜底：任务被取消/异常时也要把 ffmpeg 收掉，别留在服务器上
_LIVE_PROCS: set = set()

# ── 链路层证据：直接读内核 tcp_info ──────────────────────────────
# "假在线"到底是设备空口死了、还是家宽上行/NAT 掉了？只看应用层永远分不清
# ——两边都只是"没数据"。每次上报都读一次内核的 tcp_info，用它一锤定音：
#   unacked>0 且 retrans 在涨 → 数据发出去没人 ACK，路径/空口断了
#   unacked=0 但 snd_wnd=0    → 对端活着但不再收，是设备侧收包/消费卡住
#   cwnd 塌到 1 + rto 指数退避 → 空口静默，等它自己恢复（实测要 5~15 秒）
# 注意：这里只读不改 socket。压 SNDBUF / 设 TCP_USER_TIMEOUT 会改变链路行为
# （6 秒 unacked 就直接把还能自愈的静默判成死链，实测反而更早断），不要加。


def _socket_of(channel):
    """从 WSChannel 上取底层 socket（拿不到就返回 None，调用方降级）。

    WSChannel 只存 starlette 的 WebSocket 对象，transport 挂在 uvicorn 的协议
    实例上（绑定方法 `ws._send.__self__`）——以前直接
    `getattr(channel, "transport")` 永远是 None，所以日志里的 tcp 段一直是空串，
    "假在线"排查全靠猜。这里按"WebSocket → 绑定的 send/receive → 协议对象"逐级
    找 transport，任何一步失败就降级返回 None。
    """
    ws = getattr(channel, "websocket", None) or channel
    for cand in (ws, getattr(ws, "_send", None), getattr(ws, "_receive", None),
                 getattr(channel, "transport", None)):
        if cand is None:
            continue
        obj = getattr(cand, "__self__", cand)   # 绑定方法 → 协议实例
        tr = getattr(obj, "transport", None)
        if tr is None:
            continue
        try:
            sock = tr.get_extra_info("socket")
            # uvloop 给 WS transport 的是 PseudoSocket，fileno() 是 -1：拿它
            # getsockopt 会抛 ValueError("negative file descriptor")，把整个
            # 推流任务打死（实测设备重连换通道后必现）。没有真 fd 就直接降级。
            if sock is None or sock.fileno() < 0:
                continue
        except Exception:  # noqa: BLE001
            continue
        return sock
    return None


def _tune_socket(channel) -> bool:
    """收敛发送缓冲 + 限制"发出未确认"时长，让死链在 1~2 帧内显形。"""
    s = _socket_of(channel)
    if s is None:
        return False
    try:
        # 只开 TCP_NODELAY（小帧别被 Nagle 攒着）。SNDBUF / TCP_USER_TIMEOUT
        # 一律不碰：实测链路会自愈的 5~15 秒静默，一旦被 6 秒 user timeout 判死，
        # 反而从"卡一下"变成"断流"。
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        return True
    except (OSError, ValueError) as e:  # 非 Linux / 已关闭的连接 / 伪 socket
        logger.debug("[video_player] 设置 socket 参数失败: %s", e)
        return False


def _tcp_stat(channel) -> str:
    """读一次 tcp_info，返回可直接拼进日志的一小段（取不到返回空串）。

    带 rtt / cwnd：跨网络推流出问题时，"RTO 退避 + cwnd 塌到 1" 比单纯的
    重传计数更能说明是空口静默还是公网丢包（实测设备静默时 rtt 89ms→472ms、
    cwnd 38→1、unacked 26，而重传率只有 0.69%）。
    """
    s = _socket_of(channel)
    if s is None:
        return ""
    try:
        raw = s.getsockopt(socket.IPPROTO_TCP, getattr(socket, "TCP_INFO", 11), 256)
    except (OSError, ValueError):
        # ValueError = uvloop PseudoSocket（fd 为 -1）：这条通道读不到内核统计，
        # 直接留空，绝不能让它把推流任务带崩。
        return ""
    if len(raw) < 104:
        return ""
    rto, = struct.unpack_from("<I", raw, 8)
    unacked, = struct.unpack_from("<I", raw, 24)
    rtt_us, = struct.unpack_from("<I", raw, 68)
    cwnd, = struct.unpack_from("<I", raw, 80)
    retrans, = struct.unpack_from("<I", raw, 100)
    wnd = struct.unpack_from("<I", raw, 228)[0] if len(raw) >= 232 else -1
    return (" | tcp unacked %d retrans %d rtt %.0fms cwnd %d wnd %d rto %dms"
            % (unacked, retrans, rtt_us / 1000.0, cwnd, wnd, rto))


def _link_verdict(channel, err: BaseException | None = None) -> tuple[str, str]:
    """判断"推不动"是**网络通路断了**还是**设备装死**，返回 (类别, 给用户看的话)。

    现场证据（固件旁路探针）：4 次 connect 超时 1.5s 满，同期 WiFi 关联正常、
    RSSI 稳定、CPU 空闲 —— 设备好好的，是设备与服务器之间的数据通路
    （家宽上行 / AP NAT / 运营商）间歇静默。所以别再让用户"检查 WiFi"。

    判定依据，按可信度排序：
      1. 内核错误码：ETIMEDOUT(110) = RTO/TCP_USER_TIMEOUT 耗尽、数据发出去没人
         ACK，这是路径断；ECONNRESET/EPIPE = 对端或中间设备把连接关了。
      2. tcp_info：unacked>0 且 retrans 在涨 → 同样"发出去了没人确认"（路径断）；
         unacked=0 但 snd_wnd=0 → 对端活着但不再收（设备侧消费卡住）。
      3. 都拿不到（容器里看到的是 caddy 桥接段）：只说"链路静默"，不下结论。
    """
    if isinstance(err, OSError):
        code = getattr(err, "errno", None)
        if code in (110, getattr(socket, "ETIMEDOUT", 110)):
            return "path", "网络通路中断（非设备故障，正在重连）：发出数据无人确认（内核超时）"
        if code in (104, 32) or isinstance(err, (ConnectionResetError, BrokenPipeError)):
            return "path", "网络通路中断（非设备故障，正在重连）：连接被中途断开"
    s = _socket_of(channel)
    if s is not None:
        try:
            raw = s.getsockopt(socket.IPPROTO_TCP, getattr(socket, "TCP_INFO", 11), 256)
        except (OSError, ValueError):
            raw = b""
        if len(raw) >= 232:
            unacked, = struct.unpack_from("<I", raw, 24)
            retrans, = struct.unpack_from("<I", raw, 100)
            wnd = struct.unpack_from("<I", raw, 228)[0]
            if unacked > 0 and retrans > 0:
                return "path", ("网络通路中断（非设备故障，正在重连）：%d 个包未确认、"
                                "已重传 %d 次" % (unacked, retrans))
            if unacked == 0 and wnd == 0:
                return "peer", ("设备侧不再收数据（网络通路正常，接收窗口为 0）")
    return "unknown", "链路静默（无法判断是通路还是设备），正在重连"


class VideoError(Exception):
    """播放前置步骤失败（设备离线、下载失败等）。"""


class _LinkLost(Exception):
    """推流中链路断了：交给续推逻辑处理，不是终止条件。"""


# ────────────────────────── 播放任务队列 ──────────────────────────
# 设备指令是单通道：一条新指令会顶掉上一条尚未回执的指令。插包要几十秒，
# 期间如果重复点按钮、语音又触发一次、或后台恰好查音量，sd_write 的回执
# 就会被顶掉。这里做三件事：
#   1. 每个设备同一时间只允许一个播放任务（_ACTIVE + asyncio.Lock）；
#   2. 前端 play 立即返回 job_id，由前端轮询 progress，避免长请求被网关/浏览器掐断；
#   3. sd_write 每块带 if_busy，遇到"忙"就等，不覆盖别人的回执。

_JOBS: dict[str, dict] = {}
_ACTIVE: dict[str, str] = {}
_DEVICE_LOCKS: dict[str, asyncio.Lock] = {}
_BG_TASKS: set = set()
# 每台设备当前在跑的后台任务（SD 上传 / 网络推流）：停止时要能真的取消
_TASKS: dict[str, asyncio.Task] = {}
JOB_TTL_SECONDS = 600


def _active_job(mac: str) -> str:
    """返回占着这台设备的任务号，顺手清掉"卡死"的占位。

    占位只在任务自己的 finally 里释放。一旦任务异常退出（或 600 秒的硬超时
    兜底），这台设备就会一直回"已有播放任务在进行"，用户点多少次都播不了，
    只能重启服务——现场踩过。这里做成自愈：任务不存在/已结束/超时都立刻
    释放，并把原因写进日志。
    """
    jid = _ACTIVE.get(mac)
    if not jid:
        return ""
    job = _JOBS.get(jid)
    if job is None:
        _ACTIVE.pop(mac, None)
        logger.warning("[video_player] 释放失效占位 %s（任务记录已过期）", jid)
        return ""
    if job.get("state") != "running":
        _ACTIVE.pop(mac, None)
        return ""
    if time.time() - float(job.get("started") or 0) > JOB_TTL_SECONDS:
        _ACTIVE.pop(mac, None)
        job["state"] = "error"
        job["error"] = "任务超过 %d 秒未结束，已强制释放设备" % JOB_TTL_SECONDS
        logger.warning("[video_player] 强制释放超时任务 %s", jid)
        return ""
    return jid



class JobBusy(VideoError):
    """同一设备已有播放任务在跑。"""


def _device_lock(mac: str) -> asyncio.Lock:
    lock = _DEVICE_LOCKS.get(mac)
    if lock is None:
        lock = asyncio.Lock()
        _DEVICE_LOCKS[mac] = lock
    return lock


def _notify(progress, message: str) -> None:
    if progress is None:
        return
    try:
        progress(message)
    except Exception:  # noqa: BLE001
        logger.debug("[video_player] progress 回调异常", exc_info=True)


def _new_job(mac: str) -> str:
    now = time.time()
    for jid, job in list(_JOBS.items()):
        if now - job["started"] > JOB_TTL_SECONDS:
            _JOBS.pop(jid, None)
    jid = secrets.token_hex(6)
    _JOBS[jid] = {
        "id": jid,
        "device": mac,
        "state": "running",
        "step": "排队中",
        "steps": [],
        "started": now,
        "finished": None,
        "result": None,
        "error": None,
    }
    return jid


def _job_log(jid: str, message: str) -> None:
    job = _JOBS.get(jid)
    if not job:
        return
    job["step"] = message
    job["steps"].append({"t": int(time.time() * 1000), "msg": message})
    if len(job["steps"]) > 60:
        job["steps"] = job["steps"][-60:]
    logger.info("[video_player] %s %s", jid, message)


async def _run_job(jid: str, mac: str, tm, asset: str, url: str,
                   fps: int, seconds: int, narration: str,
                   bench: int = 0, direct: int = 1, stream: int = 0) -> None:
    job = _JOBS[jid]
    lock = _device_lock(mac)
    try:
        async with lock:
            _job_log(jid, "已锁定设备，开始准备")
            prog = lambda msg: _job_log(jid, msg)  # noqa: E731
            if asset:
                info = await _play_asset(tm, asset, progress=prog,
                                         bench=bench, direct=direct, stream=stream)
            else:
                info = await _play(tm, None, url, fps, seconds, narration, progress=prog)
            job["state"] = "done"
            job["result"] = info
            job["step"] = "播放已启动"
            _job_log(jid, "播放已启动：%s" % info.get("mode", "lua"))
    except asyncio.CancelledError:
        job["state"] = "error"
        job["error"] = "用户取消"
        job["step"] = "已取消"
        _job_log(jid, "任务已取消")
        raise
    except Exception as e:  # noqa: BLE001
        job["state"] = "error"
        job["error"] = str(e)
        job["step"] = "失败：%s" % e
        _job_log(jid, "失败：%s" % e)
        logger.warning("[video_player] 任务失败: %s", e, exc_info=True)
    finally:
        job["finished"] = time.time()
        if _ACTIVE.get(mac) == jid:
            _ACTIVE.pop(mac, None)


# ────────────────────────── 素材 → 帧 ──────────────────────────

def _ensure_media_dir() -> None:
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)


def _fit_frame(img: Image.Image) -> Image.Image:
    """等比缩到 240x240 内，四周补黑边；小图不放大，避免糊。"""
    img = img.convert("RGB")
    scale = min(FRAME_W / img.width, FRAME_H / img.height)
    if scale < 1:
        nw = max(1, int(img.width * scale))
        nh = max(1, int(img.height * scale))
        img = img.resize((nw, nh), Image.LANCZOS)
    else:
        nw, nh = img.width, img.height
    if nw == FRAME_W and nh == FRAME_H:
        return img
    canvas = Image.new("RGB", (FRAME_W, FRAME_H), (0, 0, 0))
    canvas.paste(img, ((FRAME_W - nw) // 2, (FRAME_H - nh) // 2))
    return canvas


def _sample_animation(raw: bytes, fps: int, seconds: int) -> list[Image.Image]:
    """把 GIF/WebP/静态图按目标帧率采样成帧序列。

    按源帧的 duration 推进时间轴，每个目标时刻取当前正在显示的那一帧：
    源帧率低时自动复制，源帧率高时自动抽帧，最终帧数 ≈ fps * seconds。
    """
    im = Image.open(io.BytesIO(raw))
    total = max(1, getattr(im, "n_frames", 1))
    max_frames = max(1, min(int(round(fps * seconds)), MAX_FRAMES))

    frames: list[Image.Image] = []
    t = 0.0
    for i in range(total):
        im.seek(i)
        try:
            duration = float(im.info.get("duration", 100) or 100) / 1000.0
        except (TypeError, ValueError):
            duration = 0.1
        if duration <= 0 or duration > 5:
            duration = 0.1
        while len(frames) < max_frames and (len(frames) / fps) < (t + duration):
            frames.append(_fit_frame(im))
        t += duration
        if len(frames) >= max_frames:
            break

    if not frames:
        im.seek(0)
        frames = [_fit_frame(im)]
    # 素材太短就复制最后一帧铺满目标时长，避免播放器一闪而过
    while len(frames) < max_frames:
        frames.append(frames[-1].copy())
    return frames


def _demo_frames(fps: int, seconds: int) -> list[Image.Image]:
    """内置演示动画：渐变背景 + 弹跳球 + 进度条，用来验证播放链路。"""
    n = max(1, min(int(fps * seconds), MAX_FRAMES))
    frames: list[Image.Image] = []
    for i in range(n):
        t = i / max(1, n - 1)
        img = Image.new("RGB", (FRAME_W, FRAME_H), (8, 18, 32))
        d = ImageDraw.Draw(img)
        for y in range(0, FRAME_H, 8):
            d.rectangle(
                [0, y, FRAME_W, y + 7],
                fill=(8 + int(40 * y / FRAME_H), 18 + int(90 * t), 40 + int(110 * (1 - t))),
            )
        x = int(24 + (FRAME_W - 72) * abs(((t * 2) % 2) - 1))
        y = int(54 + 84 * abs(((t * 3) % 2) - 1))
        d.ellipse([x, y, x + 36, y + 36], fill=(16, 185, 129))
        d.text((12, 10), "VIDEO DEMO", fill=(255, 255, 255))
        d.text((12, 28), "%d/%d" % (i + 1, n), fill=(170, 230, 210))
        d.rectangle([0, FRAME_H - 14, FRAME_W, FRAME_H], fill=(20, 30, 45))
        d.rectangle([0, FRAME_H - 14, int(FRAME_W * t), FRAME_H], fill=(16, 185, 129))
        frames.append(img)
    return frames


def _jpeg_data_url(img: Image.Image) -> str:
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=JPEG_QUALITY, optimize=True)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def _build_bundle(frames: list[Image.Image], fps: int, narration: str = "") -> str:
    say = " ".join(narration.replace("\r", " ").replace("\n", " ").split())[:120]
    lines = ["VV01", "fps=%d" % fps, "count=%d" % len(frames), "say=%s" % say]
    lines.extend(_jpeg_data_url(img) for img in frames)
    return "\n".join(lines) + "\n"


def _write_bundle(text: str) -> str:
    _ensure_media_dir()
    name = "v%d_%s.vvp" % (int(time.time()), secrets.token_hex(3))
    (MEDIA_DIR / name).write_text(text, encoding="utf-8")
    _cleanup_bundles()
    return name


def _cleanup_bundles() -> None:
    try:
        # 只清"临时生成的" v<时间戳>_<随机>.vvp。ebook/ 里还有正式片源
        # （bxc.vvp 这类整集包，也可能是用户手放的其他片源），按 mtime 一刀切
        # 会把它们删掉——踩过一次，这里用文件名严格区分。
        files = [p for p in MEDIA_DIR.glob("*.vvp") if re.match(r"^v\d+_[0-9a-f]+\.vvp$", p.name)]
        files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        for old in files[KEEP_BUNDLES:]:
            old.unlink(missing_ok=True)
    except OSError as e:
        logger.debug("[video_player] 清理旧视频包失败: %s", e)


# ────────────────────────── 设备下发 ──────────────────────────

def _clamp(value: int, low: int, high: int) -> int:
    try:
        value = int(value)
    except (TypeError, ValueError):
        value = low
    return max(low, min(high, value))


SD_WRITE_CHUNK = 3000
WRITE_ATTEMPTS = 3


async def _sd_write_text(tm, text: str, dev_path: str,
                         progress=None, label: str = "") -> None:
    """按固件 4KB WS 缓冲把文本分块写进设备 SD。

    这里不用 sd_download：现场设备 HTTPS 实测只有 3~4KB/s（TLS + SD 写锁），
    100KB 视频包要几十秒，还经常在断线窗口里前功尽弃。
    sd_write 每块都有 device_state_result 回执，3000 字符一块。

    关键：每块带 if_busy，设备通道被别的指令占着时先等，不覆盖别人的回执；
    任何一块失败都整文件从第 0 块重写（首块 append=false 截断），避免半包。
    """
    mac = getattr(tm, "device_id", "")
    chunks = [text[i:i + SD_WRITE_CHUNK] for i in range(0, len(text), SD_WRITE_CHUNK)] or [""]
    total = len(chunks)
    name = label or Path(dev_path).name
    last = "设备未连接"

    for attempt in range(WRITE_ATTEMPTS):
        ok = True
        for i, chunk in enumerate(chunks):
            live = _tm_for_mac(mac) or tm
            payload = json.dumps(
                {"path": dev_path, "content": chunk, "append": i > 0},
                ensure_ascii=False,
            )
            result, status, detail = None, "busy", ""
            for _wait in range(30):  # 最多等 15 秒，让别的短指令先完成
                result, status, detail = await request_device_result(
                    live, "sd_write", "_pending_device_state_future",
                    timeout=20.0, data=payload, if_busy="busy",
                )
                if status != "busy":
                    break
                await asyncio.sleep(0.5)
            if status != "ok" or not str(result or "").startswith("sd_write=ok"):
                last = "%s %s" % (status, detail or str(result)[:80])
                ok = False
                break
            if (i + 1) % 10 == 0 or i + 1 == total:
                _notify(progress, "上传 %s %d/%d 块（%d%%）" % (
                    name, i + 1, total, (i + 1) * 100 // total))
            await asyncio.sleep(0.03)
        if ok:
            _notify(progress, "上传 %s 完成（%d 块）" % (name, total))
            return
        logger.warning(
            "[video_player] 写入 %s 中断（第 %d 次）：%s，等待重连后重写",
            dev_path, attempt + 1, last,
        )
        _notify(progress, "上传 %s 中断（%d/%d）：%s，整包重写" % (
            name, attempt + 1, WRITE_ATTEMPTS, last))
        await asyncio.sleep(2.0)

    raise VideoError("写入 %s 失败：%s" % (dev_path, last))


async def _start_game(tm) -> None:
    from src.use_cases.sdk.device import device_command_ack

    mac = getattr(tm, "device_id", "")
    last = ""
    for _attempt in range(2):
        live = _tm_for_mac(mac) or tm
        _result, status, detail = await device_command_ack(
            live, "game_mode", "play:%s" % DEVICE_PLAYER, timeout=10.0
        )
        if status == "ok":
            return
        last = "%s %s" % (status, detail)
        await asyncio.sleep(1.0)
    raise VideoError("启动播放器失败（%s）" % last)


async def _device_request(tm, command_id: str, data: str, prefix: str,
                          timeout: float = 10.0, attempts: int = 3) -> str:
    """下发指令并等到**匹配前缀**的回执。

    设备回执都走同一条 device_state_result 通道：前面 fire-and-forget 的
    stop_lua / video_stop 的回执可能刚好落在这里，把本次等待顶掉（实测拿到
    "video_stop=ok" 而不是 sd_list 的结果）。拿到不匹配的内容就再发一次。
    """
    text = ""
    for _i in range(max(1, attempts)):
        result, status, _detail = await request_device_result(
            tm, command_id, "_pending_device_state_future", timeout=timeout, data=data
        )
        text = str(result or "")
        if status == "ok" and text.startswith(prefix):
            return text
        if status == "offline":
            return ""
        await asyncio.sleep(0.3)
    return ""


async def _device_request_any(tm, command_id: str, data: str = "",
                              timeout: float = 3.0) -> str:
    """下发指令并拿回**任意**回执（不校验前缀）。

    设备的错误回执前缀和成功回执不一样（例如 `video_net=error:link:live` vs
    `video_net_resume=seq=..`），用 _device_request 会被前缀过滤掉，于是服务端
    只能干等看门狗。这里把原文取回来自己判断。
    """
    try:
        result, status, _detail = await request_device_result(
            tm, command_id, "_pending_device_state_future", timeout=timeout, data=data
        )
    except Exception as e:  # noqa: BLE001
        logger.debug("[video_player] 指令回执读取失败: %s", e)
        return ""
    if status == "offline":
        return "__offline__"
    return str(result or "")


async def _sd_file_sizes(tm, dev_dir: str = DEVICE_DIR) -> dict[str, int]:
    """列出设备目录里每个文件的字节数（文件名 → size）。

    优先用固件的 sd_list：它是 C 指令，不依赖 Lua VM。这一点很关键——
    固件播完视频会把 Lua 停掉，之后 execute_lua 查大小会失败，于是每次重播
    都被判成"大小不一致"而重传整包。只有老固件没有 sd_list 时才退回 Lua。
    """
    sizes: dict[str, int] = {}
    text = await _device_request(tm, "sd_list", dev_dir, "sd_list=", timeout=10.0)
    if text:
        for part in text.split(";"):
            if not part.startswith("item="):
                continue
            fields = part[5:].split("|")
            if len(fields) >= 3 and fields[1] == "file":
                try:
                    sizes[fields[0]] = int(fields[2])
                except ValueError:
                    continue
        return sizes

    logger.info("[video_player] sd_list 不可用，退回 Lua 查大小")
    from src.use_cases.sdk.device import lua_execute

    for fname in (DEVICE_BUNDLE.rsplit("/", 1)[-1], DEVICE_AUDIO.rsplit("/", 1)[-1]):
        code = (
            'local s=require("storage");'
            'local ok,st=pcall(s.stat,"%s/%s");'
            'if ok and type(st)=="table" then print(st.size) else print(-1) end'
        ) % (dev_dir, fname)
        r, st, _d = await lua_execute(tm, code, timeout=8.0)
        try:
            size = int(str(r or "").strip())
        except (TypeError, ValueError):
            size = -1
        if size >= 0:
            sizes[fname] = size
    return sizes


def _meta_from_flat(text: str) -> dict:
    """从 sd_read 返回的单行文本里抠 fps/count（控制字符已被设备替换成 '.'）。"""
    import re

    fps_m = re.search(r"fps=(\d+)", text)
    cnt_m = re.search(r"count=(\d+)", text)
    fps = int(fps_m.group(1)) if fps_m else 6
    count = int(cnt_m.group(1)) if cnt_m else 0
    return {"fps": fps, "count": count, "seconds": round(count / max(1, fps), 1)}


async def _sd_bundle_meta(tm, dev_path: str) -> dict:
    """读 SD 上帧包的头几行，拿 fps/count（用于手拷片源的展示信息）。"""
    text = await _device_request(tm, "sd_read", dev_path, "sd_read=", timeout=10.0)
    if text:
        idx = text.find("content=")
        if idx >= 0:
            return _meta_from_flat(text[idx + 8:])
    return {"fps": 6, "count": 0, "seconds": 0}


async def _video_play_fw(tm, video_path: str = DEVICE_BUNDLE,
                         audio_path: str = DEVICE_AUDIO, timeout: float = 8.0,
                         bench: int = 0, direct: int = 1, stream: int = 0) -> bool:
    """让固件直接播 SD 上的帧包+音轨（audio 为主时钟）。旧固件会超时。

    bench>0 时固件脱离音频时钟、按最大速度重复推 N 遍（量画面链路上限）；
    direct=0 时固件退回老的 lv_image 合成路径（对照用）。老固件会忽略这两个字段。
    """
    payload = {"video": video_path, "audio": audio_path}
    if bench:
        payload["bench"] = int(bench)
    if not int(direct):
        payload["direct"] = 0
    if int(stream):
        payload["stream"] = 1
    text = await _device_request(tm, "video_play",
                                 json.dumps(payload, ensure_ascii=False),
                                 "video_play=", timeout=timeout, attempts=2)
    if text.startswith("video_play=started"):
        return True
    logger.info("[video_player] 固件 video_play 不可用: %s", text[:120] or "(无回执)")
    return False


def _bundle_meta(text: str) -> dict:
    lines = text.split("\n")[:4]
    meta = {"fps": 6, "count": 0}
    for line in lines:
        if line.startswith("fps="):
            meta["fps"] = int(line[4:] or 6)
        elif line.startswith("count="):
            meta["count"] = int(line[6:] or 0)
    meta["seconds"] = round(meta["count"] / max(1, meta["fps"]), 1)
    return meta


# ────────────────────────── 中文片源名 → 文件名 ──────────────────────────

_CN_DIGIT = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
             "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_NUM_CHARS = "".join(_CN_DIGIT) + "十"


def _cn_to_digits(text: str) -> str:
    """1~99 的中文数字转阿拉伯数字：一→1、十二→12、二十三→23、两→2。"""
    if not text or text.isdigit():
        return text
    if "十" not in text:
        out = ""
        for ch in text:
            if ch not in _CN_DIGIT:
                return text
            out += str(_CN_DIGIT[ch])
        return out
    left, _, right = text.partition("十")
    tens = (_CN_DIGIT.get(left, 1) if left else 1)
    ones = (_CN_DIGIT.get(right, 0) if right else 0)
    return str(tens * 10 + ones)


def _norm_title(text: str) -> str:
    """片源名归一化，"熊出没 第一集" 和 "熊出没第1集" 归一成同一个 key。

    处理：全角转半角、去空白/标点/书名号、大小写、"第X集/第X话" 的中文数字、
    集数前导零（第01集 → 第1集）。
    """
    s = unicodedata.normalize("NFKC", text or "")
    for ch in " \t\r\n《》<>「」『』\"'“”‘’·.,，。、-—_()（）[]【】":
        s = s.replace(ch, "")
    s = s.lower()

    def _fix(m: "re.Match") -> str:
        num = _cn_to_digits(m.group(2))
        return m.group(1) + (str(int(num)) if num.isdigit() else m.group(2))

    s = re.sub(r"(第)([%s]+)" % _CN_NUM_CHARS, _fix, s)
    s = re.sub(r"0+(\d)", r"\1", s)
    return s


def _load_titles() -> list[tuple[str, str, str]]:
    """读 ebook/titles.json，返回 [(归一化标题, 原标题, 文件名主干), ...]。

    两种写法都认：
        {"熊出没第1集": "bxc1"}
        [{"title": "熊出没第1集", "file": "bxc1"}]
    """
    if not TITLES_FILE.exists():
        return []
    try:
        raw = json.loads(TITLES_FILE.read_text("utf-8"))
    except (OSError, ValueError) as e:
        logger.warning("[video_player] titles.json 解析失败: %s", e)
        return []
    if isinstance(raw, dict):
        pairs = list(raw.items())
    elif isinstance(raw, list):
        pairs = [(str(it.get("title", "")), str(it.get("file", "")))
                 for it in raw if isinstance(it, dict)]
    else:
        return []

    titles: list[tuple[str, str, str]] = []
    for title, base in pairs:
        base = Path(str(base).strip()).name
        base = base[:-4] if base.lower().endswith(".vvp") else base
        title = str(title).strip()
        key = _norm_title(title)
        if key and base:
            titles.append((key, title, base))
    return titles


def _resolve_asset(asset: str) -> tuple[str, str]:
    """把"熊出没第一集"/"bxc1"解析成 (实际文件名主干, 中文标题或 "")。

    顺序：titles.json 里按归一化标题/文件名完全命中 → 唯一模糊命中（输入与
    标题互相包含，例如只说"熊出没"）→ 当作文件名直接用（bxc 或中文文件名）。
    模糊命中多集时抛错列出候选，避免放错集。
    """
    name = Path((asset or "").strip()).name
    base = name[:-4] if name.lower().endswith(".vvp") else name
    if not base:
        raise VideoError("片源名不能为空")

    titles = _load_titles()
    key = _norm_title(base)
    for k, title, fname in titles:
        if k == key or fname == base:
            return fname, title

    fuzzy = [it for it in titles if key and (key in it[0] or it[0] in key)]
    if len(fuzzy) == 1:
        return fuzzy[0][2], fuzzy[0][1]
    if len(fuzzy) > 1:
        raise VideoError("「%s」对应多个片源：%s。请说具体哪一集" % (
            asset, "、".join(it[1] for it in fuzzy[:8])))
    return base, ""


def _device_info(tm) -> dict:
    """设备握手上报的板型信息（device_info 消息），没上报就是空字典。"""
    reg = get_device_registry()
    key = getattr(tm, "device_id", "") or ""
    if not reg or not key:
        return {}
    dev = reg.resolve(key) or reg.get_by_mac(key)
    return (dev or {}).get("device_info") or {}


def _device_screen(tm) -> tuple[int, int]:
    """设备屏幕 (宽, 高)。

    来自固件握手报文里的 display_w/display_h——固件取的是面板初始化用的
    同一份 board 配置（本板 240x240），不是另写的一份常量。老固件不上报或
    字段非法时按 240x240 兜底，行为和以前一致。
    """
    info = _device_info(tm)
    try:
        w = int(info.get("display_w"))
        h = int(info.get("display_h"))
    except (TypeError, ValueError):
        return FRAME_W, FRAME_H
    if not (0 < w <= 4096 and 0 < h <= 4096):
        return FRAME_W, FRAME_H
    return w, h


def _pick_variant(base: str, sizes: dict[str, int],
                  screen_w: int, screen_h: int, label: str = "") -> str:
    """同名多分辨率版本里挑与设备屏幕一致的一份。

    版本命名约定：<base>@<宽>x<高>.vvp（音轨同名 <base>@<宽>x<高>.mp3.b64）；
    没有 @ 后缀的 <base>.vvp 是历史片源，等价于 FRAME_W x FRAME_H（240x240）。
    一个多版本都没有时原样返回 base（保持老片源行为）；有多版本但没有匹配屏幕的，
    抛 VideoError 说明现有版本 + 当前屏幕，绝不硬播。
    """
    variants = {n[:-4] for n in sizes
                if n.startswith(base + "@") and n.lower().endswith(".vvp")}
    variants |= {p.stem for p in MEDIA_DIR.glob(base + "@*.vvp")}
    if not variants:
        return base
    want = "%s@%dx%d" % (base, screen_w, screen_h)
    if want in variants:
        return want
    # 原文件本身就是 240x240 那一份：补了 320 版本之后，1.54 寸设备仍播原文件，
    # 不能因为"没有 <base>@240x240.vvp"就把老设备判成无片可播。
    if (screen_w, screen_h) == (FRAME_W, FRAME_H):
        return base
    names = sorted(v.split("@", 1)[-1] for v in variants)
    if (base + ".vvp") in sizes or (MEDIA_DIR / (base + ".vvp")).is_file():
        names.append("%dx%d（原文件）" % (FRAME_W, FRAME_H))
    avail = "、".join(names)
    raise VideoError(
        "片源「%s」只有 %s 版本，当前设备屏幕 %dx%d 没有对应版本；"
        "请换匹配的片源，或用转换工具按 %dx%d 补做 %s.vvp"
        % (label or base, avail, screen_w, screen_h, screen_w, screen_h, want)
    )


async def _play_asset(tm, asset: str, progress=None,
                      bench: int = 0, direct: int = 1, stream: int = 0) -> dict:
    """播放带音轨片源 —— **纯 SD 模式**，只播设备卡上的文件：

      1. 设备 SD 上有同名且等大的 <base>.vvp/.mp3.b64：直接本地播，不上传；
      2. 服务端 ebook 有、设备没有：整包分块写进 SD 再播（慢，但仍是 SD 模式）；
      3. 服务端也没有：只认设备 SD 上手拷的那份（读卡器拷卡）。

    这里**不会**改走网络推流：选了 SD 就只会报 SD 的错，网络播放见 _play_net。

    asset 可以是中文标题（按 ebook/titles.json 翻成实际文件名），也可以是
    文件名主干；SD 上的文件本身用中文名也能播（固件 FATFS 已按 UTF-8 处理）。
    """
    if tm is None:
        raise VideoError("设备未连接")
    base, title = _resolve_asset(asset)
    if title:
        _notify(progress, "片源：%s → %s" % (title, base))

    await send_device_command(tm, "stop_lua")
    # video_stop 会回一条 device_state_result；这里同步吃掉，别让它抢走后面 sd_list 的回执
    await _device_request(tm, "video_stop", "", "video_stop=", timeout=3.0, attempts=1)
    await asyncio.sleep(0.2)

    _notify(progress, "检查设备 SD 上的 %s" % base)
    sizes = await _sd_file_sizes(tm, DEVICE_DIR)

    # 清单里配的是短名，但用户也可能直接把中文名文件拷到卡上：短名在 SD 上
    # 找不到、而原始输入的中文名文件存在时，按中文名播。
    raw_name = Path((asset or "").strip()).name
    raw_base = raw_name[:-4] if raw_name.lower().endswith(".vvp") else raw_name
    if raw_base != base and (base + ".vvp") not in sizes and (raw_base + ".vvp") in sizes:
        base = raw_base

    # 同名多分辨率版本（<base>@240x240.vvp / <base>@320x240.vvp）：按设备上报的
    # 屏幕尺寸挑对应版本。一个都对不上就明确报错——尺寸不符时整帧直接推屏会被
    # 拉伸/裁屏，宁可让用户换片源或补一版，也别硬播。
    screen_w, screen_h = _device_screen(tm)
    picked = _pick_variant(base, sizes, screen_w, screen_h, title or base)
    if picked != base:
        _notify(progress, "设备屏幕 %dx%d，选用 %s.vvp" % (screen_w, screen_h, picked))
        base = picked

    video_path = MEDIA_DIR / (base + ".vvp")
    audio_path = MEDIA_DIR / (base + ".mp3.b64")
    dev_video = "%s/%s.vvp" % (DEVICE_DIR, base)
    dev_audio = "%s/%s.mp3.b64" % (DEVICE_DIR, base)

    if not video_path.exists():
        # 服务端没有这份片源 → 只认设备 SD 上手拷的文件（读卡器拷卡走这条路）
        if sizes.get(base + ".vvp", -1) < 0:
            raise VideoError("SD 模式：ebook 里没有 %s.vvp，设备 SD 上也没有 %s"
                             % (base, dev_video))
        _notify(progress, "直接播放设备 SD 上的 %s（不上传）" % dev_video)
        if not await _video_play_fw(tm, dev_video, dev_audio, bench=bench, direct=direct, stream=stream):
            raise VideoError("SD 上的 %s.vvp 无法起播：需要带 video_play 的新固件，"
                             "并同时放入 %s.mp3.b64" % (base, base))
        meta = await _sd_bundle_meta(tm, dev_video)
        logger.info("[video_player] 片源开播(sd): %s %d帧 %dfps",
                    base, meta["count"], meta["fps"])
        return {
            "frames": meta["count"], "fps": meta["fps"],
            "seconds": meta["seconds"], "size_kb": sizes.get(base + ".vvp", 0) // 1024,
            "bundle": base + ".vvp", "mode": "firmware-sd", "title": title or base,
        }

    if not audio_path.exists():
        raise VideoError("找不到音轨：%s" % audio_path.name)

    # 设备 SD 上已经有**同名且等大**的整包：直接从卡上播，不要白传一遍。
    # 整集片源（bxc 73MB）在弱网下上传要几小时，这条路是玩整集片的关键。
    v_bytes = video_path.stat().st_size
    a_bytes = audio_path.stat().st_size
    if sizes.get(base + ".vvp", -1) == v_bytes and sizes.get(base + ".mp3.b64", -1) == a_bytes:
        _notify(progress, "设备 SD 上已有同名等大片源，直接本地播放（不上传）")
        if await _video_play_fw(tm, dev_video, dev_audio, bench=bench, direct=direct, stream=stream):
            meta = await _sd_bundle_meta(tm, dev_video)
            logger.info("[video_player] 片源开播(sd-equal): %s %d帧 %dfps",
                        base, meta["count"], meta["fps"])
            return {
                "frames": meta["count"], "fps": meta["fps"],
                "seconds": meta["seconds"], "size_kb": v_bytes // 1024,
                "bundle": base + ".vvp", "mode": "firmware-sd", "title": title or base,
            }
        _notify(progress, "同名文件起播失败，改为整包下发")
    elif v_bytes > UPLOAD_WARN_BYTES:
        # 大整集也允许下发（用户明确要 SD 模式），只提示耗时：现场 SD 写入
        # 实测 3~6KB/s，70MB 要按小时算。想立刻看就改用网络播放。
        _notify(progress, "片源 %d MB，SD 上传会很慢（实测 3~6KB/s，可能数小时）；"
                          "要立刻看请用网络播放" % (v_bytes // 1048576))

    _notify(progress, "读取片源 %s" % video_path.name)
    video_text = video_path.read_text("utf-8")
    audio_text = audio_path.read_text("ascii")
    meta = _bundle_meta(video_text)
    size_kb = (len(video_text) + len(audio_text)) // 1024

    # 重复播放同一片源时跳过上传：按设备上**实际文件大小**判断，
    # 这样进程重启、或者用户用读卡器直接拷了同名文件，都能被识别。
    _notify(progress, "比对设备 SD 上的现有文件")
    skipped = (sizes.get(DEVICE_BUNDLE.rsplit("/", 1)[-1], -1) == v_bytes
               and sizes.get(DEVICE_AUDIO.rsplit("/", 1)[-1], -1) == a_bytes)
    if skipped:
        _notify(progress, "设备上已有完整文件（%d / %d bytes），跳过上传" % (v_bytes, a_bytes))
        logger.info("[video_player] 设备上已有视频包/音轨(%d/%d bytes)，跳过上传", v_bytes, a_bytes)
    else:
        _notify(progress, "设备上的文件不匹配，开始分块下发")
        logger.info("[video_player] 设备上文件不匹配(sd: %s/%s, local: %d/%d)，开始上传",
                    sizes.get(DEVICE_BUNDLE.rsplit("/", 1)[-1]),
                    sizes.get(DEVICE_AUDIO.rsplit("/", 1)[-1]), v_bytes, a_bytes)
        await _sd_write_text(tm, video_text, DEVICE_BUNDLE, progress=progress, label="视频包")
        await _sd_write_text(tm, audio_text, DEVICE_AUDIO, progress=progress, label="音轨")

    mode = "firmware"
    _notify(progress, "尝试固件音轨播放（audio 主时钟）")
    if not await _video_play_fw(tm, bench=bench, direct=direct, stream=stream):
        if skipped:
            # 大小对得上但起不来（文件被截断/卡损坏）：整包重写再试一次
            _notify(progress, "同名文件起播失败，整包重写后再试一次")
            logger.info("[video_player] 跳过上传但起播失败，重写后重试")
            await _sd_write_text(tm, video_text, DEVICE_BUNDLE, progress=progress, label="视频包")
            await _sd_write_text(tm, audio_text, DEVICE_AUDIO, progress=progress, label="音轨")
            if await _video_play_fw(tm, bench=bench, direct=direct, stream=stream):
                _notify(progress, "固件已起播（带声音）")
                logger.info("[video_player] 片源开播(%s): %s %d帧 %dfps %dKB",
                            mode, base, meta["count"], meta["fps"], size_kb)
                return {
                    "frames": meta["count"], "fps": meta["fps"],
                    "seconds": meta["seconds"], "size_kb": size_kb,
                    "bundle": video_path.name, "mode": mode, "title": title or base,
                }
        # 旧固件退回静音 Lua 播放器，至少画面能看
        mode = "lua"
        _notify(progress, "固件不支持 video_play，回退 Lua 静音播放")
        player_text = (MEDIA_DIR / "player.lua").read_text("utf-8")
        await _sd_write_text(tm, player_text, DEVICE_PLAYER, progress=progress, label="播放器")
        _notify(progress, "启动 Lua 播放器")
        await _start_game(tm)
    else:
        _notify(progress, "固件已起播（带声音）")

    logger.info("[video_player] 片源开播(%s): %s %d帧 %dfps %dKB",
                mode, base, meta["count"], meta["fps"], size_kb)
    return {
        "frames": meta["count"], "fps": meta["fps"],
        "seconds": meta["seconds"], "size_kb": size_kb,
        "bundle": video_path.name, "mode": mode, "title": title or base,
    }


# ────────────────────────── 网络边下边播 ──────────────────────────
# 与 SD 路径的关系：SD 路径（_play_asset）一行不动，网络播放是**另一条**
# 入口，播不了的片源随时可以退回 SD 模式。网络模式的取舍：
#   + 不用等几十秒把几十 MB 塞进 SD，点开就能出画面；
#   + 弱网下仍然能播：来不及就跳帧，音频优先，缓冲空了就定格等；
#   - 240x240 q6 平均 ~6KB/帧，8fps ≈ 50KB/s，刚好在实测 WS 下行上限内，
#     所以默认 8fps；再高只会让服务端丢更多帧。

def _kv_int(raw: bytes, key: bytes, default: int) -> int:
    if not raw.startswith(key):
        return default
    try:
        return int(raw[len(key):].strip() or default)
    except ValueError:
        return default


def _vvp_index(path: Path) -> tuple[int, int, list[tuple[int, int]]]:
    """扫一遍 .vvp 建"每帧行偏移"索引，播放时按需 seek 读一帧。

    整集帧包几十 MB，整份读进内存再 base64 解码要多占一倍内存；索引只要
    8 字节/帧（9000 帧 ≈ 70KB），逐帧 seek+read 的开销完全可以忽略。
    """
    fps = 0
    count = 0
    idx: list[tuple[int, int]] = []
    with path.open("rb") as f:
        lineno = 0
        while True:
            pos = f.tell()
            line = f.readline()
            if not line:
                break
            body = line.rstrip(b"\r\n")
            lineno += 1
            if lineno == 1:
                if body != b"VV01":
                    raise VideoError("%s 不是 VV01 帧包" % path.name)
            elif lineno == 2:
                fps = _kv_int(body, b"fps=", 0)
            elif lineno == 3:
                count = _kv_int(body, b"count=", 0)
            elif lineno == 4:
                pass                      # say= 旁白占位行
            elif body:
                idx.append((pos, len(body)))
    if fps <= 0 or not idx:
        raise VideoError("%s 帧包头不合法（fps=%d 帧=%d）" % (path.name, fps, len(idx)))
    return fps, (count or len(idx)), idx


def _frame_bytes(f, off: int, ln: int) -> bytes:
    """读第 N 帧行并解成原始 JPEG。

    行格式有两种：`data:image/jpeg;base64,xxx`（ebook 里的现成片源）和
    `1,data:image/jpeg;base64,xxx`（带序号的老格式），统一按最后一个
    "base64," 之后取正文。
    """
    f.seek(off)
    line = f.read(ln)
    cut = line.rfind(b"base64,")
    if cut >= 0:
        payload = line[cut + 7:]
    else:
        comma = line.find(b",")
        payload = line[comma + 1:] if comma >= 0 else line
    pad = (-len(payload)) % 4
    return base64.b64decode(payload + b"=" * pad)


_B64_WS = b"\r\n \t"


def _audio_total(path: Path) -> int:
    """base64 音轨解码后的总字节数：只数字符，不把整段读进内存。"""
    chars = 0
    pad = 0
    with path.open("rb") as f:
        while True:
            buf = f.read(65536)
            if not buf:
                break
            chars += len(buf.translate(None, _B64_WS))
    # 末尾填充 '='（最多两字节），单独统计，避免把填充也算成 3/4
    with path.open("rb") as f:
        f.seek(max(0, path.stat().st_size - 16))
        tail = f.read().rstrip(_B64_WS)
        pad = len(tail) - len(tail.rstrip(b"="))
    return max(0, chars * 3 // 4 - pad)


def _audio_iter(path: Path, chunk: int = 65536):
    """按块解码 base64 音轨文本：内存只占一个块（长片源也不整读）。

    每块都按 4 字符对齐再解码，余数留到下一块，所以块边界不会解错。
    """
    carry = b""
    with path.open("rb") as f:
        while True:
            buf = f.read(chunk)
            if not buf:
                break
            data = carry + buf.translate(None, _B64_WS)
            usable = (len(data) // 4) * 4
            carry = data[usable:]
            if usable:
                yield base64.b64decode(data[:usable])
    if carry.strip(b"="):
        yield base64.b64decode(carry + b"=" * ((-len(carry)) % 4))


def _load_audio_mp3(path: Path) -> bytes:
    return base64.b64decode(path.read_text("ascii") + "==")


def _audio_iter_from(path: Path, skip: int, chunk: int = 65536):
    """从解码后的第 skip 字节开始产出 MP3（断线续推用）。

    音轨是 base64 文本，只能从头解、边解边丢，文件仍然流式读，不驻留内存。
    """
    if skip <= 0:
        yield from _audio_iter(path, chunk)
        return
    done = 0
    for blk in _audio_iter(path, chunk):
        if done + len(blk) <= skip:
            done += len(blk)
            continue
        cut = skip - done
        done = skip
        rest = blk[cut:]
        if rest:
            yield rest


_RESUME_SEQ_RE = re.compile(r"seq=(\d+)")


async def _net_resume_wait(mac: str, old_ch, fi: int, out_count: int,
                           jid: str) -> tuple:
    """等设备重连，并问出续推起点（帧号）。

    设备断链后不会立刻收尾：固件把时间轴钉住、音频停喂，最多等
    NET_RESUME_WINDOW_MS。这里等到新通道出现、且能应答 video_net_resume
    就返回，真正的"从哪继续"以设备回复的 seq 为准——服务端只知道发到哪，
    不知道设备解码上屏到哪。
    """
    t0 = time.perf_counter()
    last = "设备还没回到注册表"
    while time.perf_counter() - t0 < NET_RESUME_WINDOW_S:
        await asyncio.sleep(NET_RESUME_TICK_S)
        live = _tm_for_mac(mac)
        if live is None:
            last = "设备不在注册表里"
            continue
        ch = getattr(live, "channel", None)
        if ch is None or ch is old_ch:
            last = "通道还是旧的"
            continue
        text = await _device_request(live, "video_net_resume", "",
                                     "video_net_resume=", timeout=3.0, attempts=1)
        if not text:
            last = "续推询问无应答"
            continue
        if text.startswith("video_net_resume=none"):
            raise VideoError("设备上的网络播放已经结束（%s），无法续推" % text[:40])
        m = _RESUME_SEQ_RE.search(text)
        if not m:
            last = text[:60]
            continue
        seq = max(0, min(int(m.group(1)), max(0, out_count - 1)))
        return ch, seq, time.perf_counter() - t0
    raise VideoError("设备断线后 %.0f 秒内未恢复续推（%s），网络播放中止"
                     "（已推 %d/%d 帧）" % (NET_RESUME_WINDOW_S, last, fi, out_count))


async def _net_play_cmd(tm, fps: int, count: int) -> None:
    """让固件进入"收流"状态。固件回执 video_net=started 后服务端才开始推。

    上一段会话收尾时会回一条 video_net=done:...，它可能还排在接收队列里，
    被当成这次的应答（实测直接把新播放掐掉）。所以这里只认 started，
    读到 done/error 就当"上一条尾巴"，重发一次。
    """
    payload = json.dumps({"fps": int(fps), "count": int(count)}, ensure_ascii=False)
    last = ""
    for _ in range(4):
        text = await _device_request(tm, "video_net_play", payload, "video_net=",
                                     timeout=8.0, attempts=1)
        if text.startswith("video_net=started"):
            return
        last = text
        logger.info("[video_player] 忽略上一条会话的收尾回执：%s", text[:80])
    raise VideoError("设备没有进入网络播放状态（%s）；需要带 video_net_play 的新固件"
                     % (last[:80] or "无回执"))


async def _net_push(jid: str, mac: str, tm, vpath: Path, src_fps: int, src_count: int,
                    idx: list[tuple[int, int]], apath: Path, naudio: int, out_fps: int,
                    out_count: int, duration: float) -> dict:
    """按时间轴把 JPEG 帧和 MP3 块推给设备。

    节奏以服务端单调时钟为准：
      - 音频：到了"提前量 NET_AUDIO_LEAD_S"就立刻发，**永不丢块**；
      - 视频：到点才发，且只发"当前时刻最新的那一帧"，中间的全算跳帧。
        这样设备端缓冲不会被追尾，弱网下先掉画质不掉声音；
      - 因为 WS 是单条有序通道，音频和视频按同一个循环交替发，顺序天然正确。
    duration 是本次要推的时长（秒，可能被 seconds 参数截短）。

    内存：视频按索引 seek 逐帧读、音频按块流式解码，内存恒定几百 KB，
    与片源长度无关（整集 73MB / 611 秒也不会整包进内存）。

    断线续推：链路一断不中止会话，而是等设备在新通道上应答
    video_net_resume（报出"已经播到第几帧"），从那一帧、以及音轨里与之
    对应的时间点继续推。设备侧同样按这个 seq 重建时间轴，所以画面不重起、
    内容不跳秒；等待时长记进 resumes 供页面/日志展示。
    """
    channel = getattr(tm, "channel", None)
    if channel is None:
        raise VideoError("网络模式：设备连接不可用（拿不到 WebSocket 通道）")
    _tune_socket(channel)

    async def send(payload: bytes) -> None:
        """发送一块数据；设备掉线时 send_bytes 会卡在 TCP 反压上，超时即判死。"""
        try:
            await asyncio.wait_for(channel.send_bytes(payload), timeout=NET_SEND_TIMEOUT_S)
        except asyncio.TimeoutError:
            raise _LinkLost("发送超时 %.0fs（已推 %d/%d 帧）"
                            % (NET_SEND_TIMEOUT_S, fi, out_count)) from None
        except Exception as e:  # noqa: BLE001
            raise _LinkLost("写入失败：%s（已推 %d/%d 帧）"
                            % (e, fi, out_count)) from None

    audio_step = (NET_AUDIO_CHUNK / float(naudio) * duration) if naudio else 0.0

    f = vpath.open("rb")
    audio_it = _audio_iter(apath)
    audio_buf = bytearray()
    audio_eof = False
    t0 = time.perf_counter()
    wall0 = t0
    fi = ai = 0
    sent_frames = 0
    sent_bytes = 0
    dropped = 0
    resumes: list[dict] = []
    last_report = t0
    # ── 闭环流控 ────────────────────────────────────────────────────
    # 不按服务端墙钟抢跑，而是每 NET_FEEDBACK_S 问设备一次"播到第几帧"，
    # 以设备位置为发送基准（+ 提前量）。按墙钟推的两个坑都在这条链路上实测过：
    #   1) 网络卡 8 秒后服务端已经走到 8 秒之后，设备只能整段丢帧，画面定格；
    #      而音频照旧按时间点发，音画就此永久错开 8 秒，再也回不来；
    #   2) 服务端比设备快十几秒，数据全堆在 TCP 里，越堆越多最后把连接灌死
    #      （表现为 transport_ws read(-1) 断线）。
    dev_seq = 0
    dev_t = 0.0
    dev_ok = False
    last_query = 0.0
    fb_pause = False
    qlock = asyncio.Lock()
    send_fps = float(out_fps)     # 实际发帧率（弱网自适应下调）
    # ── 发送侧余量（字节预算）────────────────────────────────────────
    # 闭环流控按"设备内容位置"控的是延迟，控不住瞬时码率：链路实测在
    # 34~110KB/s 之间波动，一旦持续高过链路能力，数据就堆在 TCP 和设备
    # 接收缓冲里，最终 5 秒阻塞 / 假在线静默停流。这里再压一层硬预算：
    # 最近 2 秒实际发出去的平均码率超过 NET_BYTE_BUDGET_BPS 就跳帧不发
    # （宁可丢帧，也不让接收缓冲长期打满）。
    win_bytes = 0
    win_t0 = t0
    net_rate = 0.0
    last_video_t = 0.0
    last_resync = 0.0             # 上次"拉回设备位置"的时刻（防抖）
    last_resync_seq = -1

    def est_pos(now2: float) -> float:
        """该发到第几秒：以墙钟（片源实时）为准，设备位置只用来封顶。

        以前直接拿"设备上报位置 + 外推"当基准，看着最省缓冲，实际把音频喂入和
        设备媒体时钟接成了闭环，整条链会稳定在某个 <1.0 的倍速（见
        NET_DEV_WINDOW_FRAMES 注释）。封顶只防"设备真跟不上时把缓冲灌满"。
        """
        pos = now2 - t0
        if dev_ok:
            cap = (dev_seq + NET_DEV_WINDOW_FRAMES) / float(out_fps)
            if pos > cap:
                pos = cap
        return pos

    async def feedback_loop() -> None:
        """后台问设备播放位置（顺带做弱网降帧）。问不到也不影响发帧节奏。"""
        nonlocal dev_seq, dev_t, dev_ok, send_fps
        prev_seq = 0
        prev_fi = 0
        prev_t = time.perf_counter()
        while True:
            await asyncio.sleep(NET_FEEDBACK_S)
            if fb_pause or channel is None:
                continue
            live = _tm_for_mac(mac)
            if live is None:
                continue
            try:
                async with qlock:
                    text = await _device_request(live, "video_net_resume", "",
                                                 "video_net_resume=", timeout=2.0,
                                                 attempts=1)
            except Exception:  # noqa: BLE001
                continue
            m = _RESUME_SEQ_RE.search(text or "")
            if not m:
                continue
            seq = max(0, min(int(m.group(1)), out_count))
            now_t = time.perf_counter()
            dt = now_t - prev_t
            if dt >= 0.8 and dev_ok:
                # 设备位置回退（断线续推 / 强制对齐把时间轴钉回去）不是弱网，
                # 只重置基准；以前它会让倍率变成负数（现场日志"设备前进 -0.02x"）。
                if seq < prev_seq:
                    prev_seq, prev_t = seq, now_t
                    prev_fi = fi
                    dev_seq, dev_t, dev_ok = seq, now_t, True
                    continue
                # 设备前进倍率：1.0 = 设备把我们推进的内容全消化了。
                # 分母取这一窗口**发送点推进了多少帧**（fi 含跳帧），既不能取片源
                # 帧率（降帧后设备位置只会按实发帧率推进，按 out_fps 比恒 <1，每秒
                # 再乘 0.85 → 自己喂自己的下降螺旋，实测一路砸到 NET_ABR_FPS_MIN=4
                # 卡死：6fps 片源只剩 3.5fps，而设备解码 30ms/推屏 45ms、环常空），
                # 也不能取 1/dt 的实发帧率（发送点被闭环流控冻住的那部分会被算成
                # "设备跟不上"）。只有"设备消化 < 我们推进"才是真的顶住了。
                pushed = fi - prev_fi
                prev_fi = fi
                r = (seq - prev_seq) / float(max(1, pushed))
                if r < NET_ABR_LOW:
                    new_fps = max(NET_ABR_FPS_MIN, send_fps * 0.85)
                    if int(new_fps) != int(send_fps):
                        _job_log(jid, "弱网降帧：设备前进 %.2fx，发帧 %.0f→%.0f fps" % (
                            r, send_fps, new_fps))
                    send_fps = new_fps
                elif r > NET_ABR_LOW and send_fps < out_fps - 0.01:
                    # 回升条件不能卡在 NET_ABR_HIGH：发帧被限速时"发送点"照墙钟推进，
                    # 被丢掉的那些帧都算进分母，倍率天然到不了 0.97（实测稳在 0.93），
                    # 于是既降不了也升不回——send_fps 被开局"无反馈"的 8fps 钉死一整场，
                    # 服务端只发 7fps、另 8fps 全记成"丢帧"（2026-12-20 xyy15 实测：
                    # 发送 1721/3600 帧、均 29.8KB/s，而预算 96KB/s 一个字节都没顶到）。
                    # 只要设备还跟得上（倍率 > NET_ABR_LOW），每窗口 +1fps 线性爬回去。
                    send_fps = min(float(out_fps), send_fps + 1.0)
            prev_seq, prev_t = seq, now_t
            dev_seq, dev_t, dev_ok = seq, now_t, True

    fb_task = asyncio.create_task(feedback_loop())

    try:
        while fi < out_count or ai < naudio:
            try:
                vwall = time.perf_counter()
                if dev_ok and vwall - dev_t > 3.0:
                    # 反馈连续 3 秒拿不到（设备指令回执槽被别的流程抢走时会这样）：
                    # 撤掉设备封顶、纯按墙钟发（时间轴照样实时，不会再慢放），
                    # 同时把节奏压下来——没有位置反馈就等于不知道链路还剩多少
                    # 余量，继续按片源帧率发只会把接收缓冲灌满（实测就是这么把
                    # 设备推到"假在线"的）。设备一回报位置，ABR 会自己升回去。
                    dev_ok = False
                    if send_fps > NET_FEEDBACK_LOST_FPS:
                        send_fps = NET_FEEDBACK_LOST_FPS
                    _job_log(jid, "设备位置反馈中断 3s，退回墙钟节奏（已知第 %d 帧，"
                                  "限速到 %.0ffps / %dKB/s）"
                             % (int(dev_seq), send_fps,
                                NET_BYTE_BUDGET_LOST_BPS // 1024))
                now = est_pos(vwall)

                while ai < naudio:
                    # 音频只看墙钟（片源实时），**不能**跟着视频的封顶走：救急封顶
                    # 一压，音频也跟着停喂，设备音频缓冲见底（实测 1~4ms）→ 音频
                    # 主时钟停走 → 设备判"音频 12 秒未前进"直接收尾。音频只有
                    # 4KB/s，吃不掉链路余量。
                    due = (ai / float(naudio)) * duration if naudio else 0.0
                    if due > (vwall - t0) + NET_AUDIO_LEAD_S:
                        break
                    # 从磁盘按块补齐，内存里只留一个待发块
                    while len(audio_buf) < NET_AUDIO_CHUNK and not audio_eof:
                        try:
                            audio_buf += next(audio_it)
                        except StopIteration:
                            audio_eof = True
                    if not audio_buf:
                        ai = naudio      # 音轨实际字节比估算短：别死等
                        break
                    n = min(NET_AUDIO_CHUNK, len(audio_buf), naudio - ai)
                    chunk = bytes(audio_buf[:n])
                    del audio_buf[:n]
                    await send(NET_SID_AUDIO + b"00" + chunk)
                    ai += n
                    sent_bytes += 6 + len(chunk)
                    win_bytes += 6 + len(chunk)

                if fi < out_count:
                    # 按 send_fps 限速发帧，帧号取"设备当前内容位置"那一帧：链路慢
                    # 就跳帧，时间轴不跟着慢。设备位置还没走到 fi 时一帧都不发——
                    # 这里一旦"补发"就会重新把 TCP 灌满（踩过）。
                    vnow = time.perf_counter()
                    j = int((now + NET_VIDEO_LEAD_S) * out_fps)
                    if j >= out_count:
                        j = out_count - 1
                    if j >= fi and vnow - last_video_t >= 1.0 / send_fps:
                        # 2 秒滑窗码率：超过预算就只推进帧号、不发这一帧
                        if vnow - win_t0 >= 2.0:
                            net_rate = win_bytes / max(0.001, vnow - win_t0)
                            win_bytes = 0
                            win_t0 = vnow
                        # 无位置反馈时按更低的预算卡：这时候服务端是在"盲发"，
                        # 只有设备真实上报过位置才敢用 96KB/s 的余量。
                        budget = NET_BYTE_BUDGET_BPS if dev_ok else NET_BYTE_BUDGET_LOST_BPS
                        if net_rate > budget and j > fi:
                            dropped += j - fi
                            fi = j
                            # 必须让出一次 tick：net_rate 两秒才更新一次，直接
                            # continue 会在预算超限期间空转打满一个核。
                            await asyncio.sleep(NET_TICK_S)
                            continue
                        if j > fi:
                            dropped += j - fi
                        src_i = min(src_count - 1, int(j * src_fps / float(out_fps)))
                        jpeg = _frame_bytes(f, idx[src_i][0], idx[src_i][1])
                        flags = 0x01 if j >= out_count - 1 else 0x00
                        hdr = NET_FRAME_HDR.pack(j & 0xFFFF, out_count & 0xFFFF,
                                                 out_fps & 0xFF, flags)
                        await send(NET_SID_VIDEO + b"00" + hdr + jpeg)
                        fi = j + 1
                        last_video_t = time.perf_counter()
                        sent_frames += 1
                        sent_bytes += 6 + len(hdr) + len(jpeg)
                        win_bytes += 6 + len(hdr) + len(jpeg)

                if fi >= out_count and ai >= naudio:
                    break

                now2 = time.perf_counter()
                # 通道校验：设备换通道立刻转续推（纯本地判断，不阻塞推流）
                if now2 - last_query >= NET_FEEDBACK_S:
                    last_query = now2
                    live = _tm_for_mac(mac)
                    live_ch = getattr(live, "channel", None) if live is not None else None
                    if live_ch is not None and live_ch is not channel:
                        raise _LinkLost("设备已换到新通道（已推 %d/%d 帧）"
                                        % (fi, out_count))
                    # 设备位置落后太多：说明中间卡了很久，服务端已经跑到前头。
                    # 把发送点拉回设备那里（音轨同点），否则会一路跳帧、设备
                    # 一路丢帧，画面和声音再也对不上。
                    behind = fi - int(dev_seq)
                    if (dev_ok and behind > int(out_fps * NET_RESYNC_BACK_S)
                            and now2 - last_resync >= 3.0
                            and int(dev_seq) > last_resync_seq):
                        last_resync = now2
                        last_resync_seq = int(dev_seq)
                        _job_log(jid, "设备落后 %d 帧（%.1fs），发送位置拉回第 %d 帧" % (
                            behind, behind / float(out_fps), int(dev_seq)))
                        fi = int(dev_seq)
                        ai = int(naudio * (fi / float(out_fps)) / duration) \
                            if (naudio and duration > 0) else 0
                        ai = max(0, min(ai, naudio))
                        audio_it = _audio_iter_from(apath, ai)
                        audio_buf = bytearray()
                        audio_eof = False
                        t0 = time.perf_counter() - fi / float(out_fps)

                if now2 - last_report >= 2.0:
                    last_report = now2
                    el = max(0.5, now2 - wall0)
                    _job_log(jid, "推流中 视频 %d/%d 帧（丢 %d）音频 %d/%dKB %.1fKB/s"
                             " 设备第 %s 帧%s%s" % (
                                 fi, out_count, dropped, ai // 1024, naudio // 1024,
                                 sent_bytes / 1024.0 / el,
                                 dev_seq if dev_ok else "-",
                                 "" if dev_ok else "（无反馈，按墙钟）",
                                 _tcp_stat(channel)))
                await asyncio.sleep(NET_TICK_S)
            except _LinkLost as e:
                _job_log(jid, "推流中断：%s，等待设备续推" % e)
                fb_pause = True
                try:
                    # 与后台询问互斥：两者都用设备指令通道的回执槽位
                    async with qlock:
                        new_ch, seq, waited = await _net_resume_wait(mac, channel, fi,
                                                                     out_count, jid)
                finally:
                    fb_pause = False
                channel = new_ch
                # 音画同点续推：音轨跳到与该帧对应的时间点，减去已经播过的部分
                fi = int(seq)
                ai = int(naudio * (fi / float(out_fps)) / duration) if (naudio and duration > 0) else 0
                ai = max(0, min(ai, naudio))
                # 对齐到下一个 MP3 帧同步字，少几个坏字节
                audio_it = _audio_iter_from(apath, ai)
                audio_buf = bytearray()
                audio_eof = False
                t0 = time.perf_counter() - fi / float(out_fps)
                dev_seq = fi
                dev_t = time.perf_counter()
                dev_ok = True
                last_query = dev_t
                last_video_t = 0.0       # 续推后第一帧立刻发
                last_report = 0.0        # 下一轮立刻打一次"推流中"
                resumes.append({"wait_s": round(waited, 1), "seq": fi})
                _job_log(jid, "断线续推：等待 %.1fs，从第 %d 帧（音轨 %d/%dKB）继续，"
                              "恢复耗时 %.1fs" % (
                                  waited, fi, ai // 1024, naudio // 1024, waited))
    finally:
        f.close()
        fb_task.cancel()
        try:
            await fb_task
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001
            pass

    # 音轨结束标记：设备收到后才知道"不是断流"，不用干等 12 秒超时
    try:
        await asyncio.wait_for(channel.send_bytes(NET_SID_AUDIO + b"03"),
                               timeout=NET_SEND_TIMEOUT_S)
    except Exception as e:  # noqa: BLE001
        logger.debug("[video_player] 发送音轨结束标记失败: %s", e)

    # 尾巴：设备还在把提前发下去的音频播完
    await asyncio.sleep(NET_TAIL_WAIT_S)
    elapsed = max(0.5, time.perf_counter() - wall0)
    return {
        "frames": out_count,
        "sent": sent_frames,
        "dropped": dropped,
        "audio_kb": naudio // 1024,
        "audio_chunk_s": round(audio_step, 3),
        "seconds": round(elapsed, 1),
        "kb_s": round(sent_bytes / 1024.0 / elapsed, 1),
        "resumes": resumes,
    }


async def _net_run_job(jid: str, mac: str, tm, asset: str, fps: int,
                       seconds: int) -> None:
    job = _JOBS.get(jid)
    if job is None:
        return
    try:
        if tm is None:
            raise VideoError("设备未连接")
        base, title = _resolve_asset(asset)
        # 同名多分辨率版本（<base>@240x240.vvp / <base>@240x320.vvp）：按设备
        # 上报的屏幕尺寸挑对应版本；一个都对不上就明确报错，绝不把不匹配的
        # 帧硬塞给设备（设备端只有等比缩放兜底，尺寸不符会留黑边/看不清）。
        screen_w, screen_h = _device_screen(tm)
        picked = _pick_variant(base, {}, screen_w, screen_h, title or base)
        if picked != base:
            _job_log(jid, "设备屏幕 %dx%d，选用 %s.vvp" % (screen_w, screen_h, picked))
            base = picked
        vpath = MEDIA_DIR / (base + ".vvp")
        apath = MEDIA_DIR / (base + ".mp3.b64")
        if not vpath.exists():
            raise VideoError("网络模式：服务端没有 ebook/%s.vvp，无法边下边播。"
                             "要播设备卡上的文件请改用 SD 模式" % base)
        if not apath.exists():
            raise VideoError("网络模式：找不到音轨 ebook/%s.mp3.b64" % apath.name)
        _job_log(jid, "网络播放：%s（%s）" % (title or base, base))

        src_fps, src_count, idx = await asyncio.to_thread(_vvp_index, vpath)
        audio_total = await asyncio.to_thread(_audio_total, apath)
        out_fps = max(NET_FPS_MIN, min(int(fps or NET_FPS_DEFAULT), NET_FPS_MAX, src_fps))
        out_count = max(1, int(src_count * out_fps / float(src_fps)))
        if seconds and seconds > 0:
            out_count = max(1, min(out_count, int(seconds * out_fps)))
        # 截短播放时音轨也要跟着截：否则视频只推 N 秒、声音却按整集慢慢放，
        # 会话会一直挂到整集结束（实测 12 秒的片段挂了 611 秒）。
        src_duration = src_count / float(src_fps)
        clip_s = min(src_duration, out_count / float(out_fps))
        naudio = audio_total
        if clip_s < src_duration and audio_total > 0:
            naudio = max(1, int(audio_total * clip_s / src_duration))
        _job_log(jid, "片源 %d 帧 / %dfps / 音轨 %dKB → 按 %dfps 推 %d 帧 / %.1fs" % (
            src_count, src_fps, naudio // 1024, out_fps, out_count, clip_s))

        await send_device_command(tm, "stop_lua")
        await _device_request(tm, "video_stop", "", "video_stop=", timeout=3.0, attempts=1)
        await asyncio.sleep(0.2)

        await _net_play_cmd(tm, out_fps, out_count)
        _job_log(jid, "设备已就绪，开始推流（%d 帧 / 音频提前 %.1fs）" % (
            out_count, NET_AUDIO_LEAD_S))
        info = await _net_push(jid, mac, tm, vpath, src_fps, src_count, idx, apath,
                               naudio, out_fps, out_count, clip_s)
        info.update({"mode": "net", "title": title or base, "bundle": vpath.name,
                     "fps": out_fps})
        job["state"] = "done"
        job["result"] = info
        job["step"] = "网络播放结束"
        _job_log(jid, "推流结束：上屏计划 %d 帧，服务端丢帧 %d，总 %.1f 秒，均 %.1fKB/s" % (
            out_count, info["dropped"], info["seconds"], info["kb_s"]))
        if info.get("resumes"):
            _job_log(jid, "断线续推 %d 次：%s" % (
                len(info["resumes"]),
                "；".join("等 %.1fs → 第 %d 帧" % (r["wait_s"], r["seq"])
                         for r in info["resumes"])))
    except asyncio.CancelledError:
        job["state"] = "done"
        job["result"] = {"mode": "net", "cancelled": True}
        job["step"] = "已取消"
        _job_log(jid, "推流已取消")
        raise
    except Exception as e:  # noqa: BLE001
        job["state"] = "error"
        job["error"] = str(e)
        job["step"] = "失败：%s" % e
        _job_log(jid, "失败：%s" % e)
        logger.warning("[video_player] 网络播放失败: %s", e, exc_info=True)
    finally:
        job["finished"] = time.time()
        _TASKS.pop(mac, None)
        if _ACTIVE.get(mac) == jid:
            _ACTIVE.pop(mac, None)


# ────────────────── 通用「视频链接」：拉流转码 + 实时推流 ──────────────────
# 一条路径同时服务直播和点播：ffmpeg 拉流 → 240x240 JPEG（stdout）+ 16k 单声道
# MP3（另一个管道）→ 按单调时钟排帧经 WS 推给设备。不依赖总时长/总帧数：
# 直播总帧数填 0、帧序号只按已推帧数递增；点播把总帧数写进帧头、播完补结束标记。

def _ffmpeg_bin() -> str:
    """找 ffmpeg：环境变量 > 持久卷里的静态版 > PATH。

    容器里没有 ffmpeg（python:3.10-slim），改依赖要重建镜像、重建容器还会挂
    空卷，所以静态二进制放在 /app/data/bin（命名卷，重建容器/镜像都还在）。
    """
    cands = [os.environ.get(LIVE_FFMPEG_ENV, "").strip()]
    cands.extend(LIVE_FFMPEG_CANDIDATES)
    for cand in cands:
        if cand and Path(cand).is_file() and os.access(cand, os.X_OK):
            return cand
    found = shutil.which("ffmpeg")
    if found:
        return found
    raise VideoError(
        "服务器没有可用的 ffmpeg：把静态版放到 /app/data/bin/ffmpeg（持久卷），"
        "或设置环境变量 %s" % LIVE_FFMPEG_ENV)


def _ffprobe_bin(ffmpeg: str) -> str:
    sibling = Path(ffmpeg).with_name("ffprobe")
    if sibling.is_file() and os.access(sibling, os.X_OK):
        return str(sibling)
    return shutil.which("ffprobe") or ""


def _url_host(url: str) -> str:
    m = re.match(r"^[a-zA-Z][\w+.-]*://([^/:?#]+)", url or "")
    return m.group(1) if m else (url or "")[:60]


def _pull_error_message(err: str, url: str) -> str:
    """把 ffmpeg/ffprobe 的报错翻成用户能看懂的原因，别一律叫"链路问题"。

    分四类：源连不上（域名解析/连接超时，境外服务器最常见是被地区限制）、
    源拒绝访问（401/403/404，防盗链或地址失效）、源能连但给不出画面（格式不
    支持）、其余才归到链路。
    """
    e = (err or "").lower()
    host = _url_host(url)
    detail = (err or "无更多信息").strip()[:160]
    if any(k in e for k in ("connection timed out", "connection refused", "timed out",
                            "failed to resolve", "name or service not known",
                            "no route to host", "network is unreachable",
                            "failed to resolve hostname", "getaddrinfo")):
        return ("源不可达：%s 连不上（域名解析失败/连接超时；境外服务器拉国内源常见于"
                "地区限制）。换一个源，或给插件配拉流代理。原始错误：%s" % (host, detail))
    if any(k in e for k in (" 401", " 403", " 404", "forbidden", "unauthorized",
                            "not found", "access denied")):
        return ("源拒绝访问：%s 返回 HTTP 错误（可能要鉴权/防盗链，或地址已失效）。"
                "原始错误：%s" % (host, detail))
    if any(k in e for k in ("invalid data", "could not find codec", "unsupported",
                            "moov atom not found", "protocol not found",
                            "no such protocol", "invalid argument")):
        return ("源可连通但没有可用画面：%s（格式/编码不支持，或需要额外请求头）。"
                "原始错误：%s" % (host, detail))
    return "拉流失败（链路问题）：%s。原始错误：%s" % (host, detail)


def _is_local_source(src: str) -> bool:
    """ebook/ 里的本地片源（AVI 等）：不是 URL，直接交给 ffmpeg 当文件读。"""
    if not src or "://" in src:
        return False
    try:
        return Path(src).is_file()
    except OSError:
        return False


def _probe_stream(url: str, proxy: str = "", timeout: float = 30.0) -> dict:
    """探测流的音轨与总时长（同步，放线程里跑）。

    直播流拿不到总时长 → duration=0，按"无尽头"处理；探测失败也按直播处理
    （拿不到时长不影响推流，只影响能不能按总帧数收尾）。
    视频编码/尺寸一起带回来：MJPEG 且已经是 240x240 的片源（ebook 里的 AVI）
    可以整段 copy，不再重新编码一遍 JPEG。失败时 err 带 ffprobe 的最后一行报错，
    用来区分"源不可达/地区限制"和"链路问题"。
    """
    info = {"ok": False, "duration": 0.0, "has_audio": True, "format": "",
            "vcodec": "", "width": 0, "height": 0, "err": ""}
    try:
        ffprobe = _ffprobe_bin(_ffmpeg_bin())
    except VideoError:
        return info
    if not ffprobe:
        return info
    args = [ffprobe, "-hide_banner", "-v", "error"]
    if not _is_local_source(url):
        if proxy:
            args += ["-http_proxy", proxy]
        args += ["-rw_timeout", "15000000"]
    args += ["-show_entries", "format=duration,format_name",
             "-show_entries", "stream=codec_type,codec_name,width,height",
             "-of", "json", url]
    try:
        out = subprocess.run(args, capture_output=True, timeout=timeout, check=False)
        data = json.loads((out.stdout or b"{}").decode("utf-8", "replace") or "{}")
    except subprocess.TimeoutExpired:
        info["err"] = "探测超时（%.0fs 内源没有响应）" % timeout
        logger.info("[video_player] ffprobe 探测超时（按直播处理）: %s", url)
        return info
    except Exception as e:  # noqa: BLE001
        info["err"] = "探测失败：%s" % e
        logger.info("[video_player] ffprobe 探测失败（按直播处理）: %s", e)
        return info
    tail = (out.stderr or b"").decode("utf-8", "replace").strip().splitlines()
    info["err"] = tail[-1][:200] if tail else ""
    try:
        info["duration"] = float((data.get("format") or {}).get("duration") or 0.0)
    except (TypeError, ValueError):
        info["duration"] = 0.0
    info["format"] = str((data.get("format") or {}).get("format_name") or "")
    streams = data.get("streams") or []
    if streams:
        info["has_audio"] = any(s.get("codec_type") == "audio" for s in streams)
        for s in streams:
            if s.get("codec_type") == "video":
                info["vcodec"] = str(s.get("codec_name") or "")
                info["width"] = int(s.get("width") or 0)
                info["height"] = int(s.get("height") or 0)
                break
    info["ok"] = out.returncode == 0
    return info


def _is_hls(url: str, fmt: str) -> bool:
    return "hls" in (fmt or "") or ".m3u8" in (url or "").lower()


def _fit_encode_size(screen_w: int, screen_h: int, box: int) -> tuple[int, int]:
    """按设备屏幕宽高比，算编码输出尺寸（宽高对齐到 16 的倍数）。

    设备端直推是「等比缩放铺满整屏、多余留黑边」：编码尺寸与屏幕同比例时
    正好铺满；方形编码塞进 320x240 屏会左右各留 40px 黑边。

    box 语义：
      - `LIVE_SIZE_NATIVE`(0)：设备屏幕原生 —— 直接按设备上报的宽高出帧，
        1:1 铺满、不缩放不补边（页面默认档，本机 320x240）；
      - 正数：最长边框 —— 按屏幕比例等比缩进 box×box，不放大超过屏幕。
    以前非白名单的 box 会被兜底成 160，导致「选了 208 实际按 160 编码」，
    所以这里不再做白名单校验，只做上下限保护。

    对齐必须按 **16 的倍数**（不只是偶数）：设备 JPEG 解码按 16x16 宏块走，
    宽度/高度不是 16 倍数时尾部宏块缺行（历史上 200 档就是这样整屏花屏）。
    320x240 原生正好都满足，所以原生档不受影响。
    """
    if screen_w <= 0 or screen_h <= 0:
        screen_w, screen_h = FRAME_W, FRAME_H
    try:
        box = int(box)
    except (TypeError, ValueError):
        box = LIVE_SIZE_NATIVE
    if box <= 0:
        w, h = screen_w, screen_h
    else:
        box = max(LIVE_SIZE_MIN, min(box, LIVE_SIZE_MAX))
        scale = min(box / screen_w, box / screen_h, 1.0)
        w = max(16, int(screen_w * scale))
        h = max(16, int(screen_h * scale))
    # 就近对齐到 16：向下舍会让画面被竖向拉长（160x120 → 160x112 差 7%），
    # 就近取 128 只差 6%，肉眼基本看不出来。
    w = max(16, int(round(w / 16.0)) * 16)
    h = max(16, int(round(h / 16.0)) * 16)
    return w, h


def _parse_live_size(value) -> int:
    """把前端传来的分辨率档解析成整数：空/native/auto/0 → 设备原生档。

    页面给的是下拉的字符串值，exec 桥不做类型转换；这里一次收口，避免 "0"
    这种字符串漏到 `size in (...)` 之类的比较里被当成未知档兜底。
    """
    if isinstance(value, str):
        v = value.strip().lower()
        if v in ("", "native", "auto", "device", "0"):
            return LIVE_SIZE_NATIVE
        value = v
    try:
        box = int(float(value))
    except (TypeError, ValueError):
        return LIVE_SIZE_NATIVE
    return box if box > LIVE_SIZE_NATIVE else LIVE_SIZE_NATIVE


def _live_ffmpeg_args(ffmpeg: str, url: str, fps: int, quality: int, proxy: str,
                      has_audio: bool, audio_fd: int, vod: bool, fmt: str,
                      vcodec: str = "", width: int = 0, height: int = 0,
                      audio_ss: float = 0.0, seek_s: float = 0.0,
                      size: int = LIVE_DEFAULT_SIZE,
                      out_w: int = 0, out_h: int = 0) -> list[str]:
    # 出帧尺寸以 out_w/out_h 为准（_fit_encode_size 算好的）；调用方都传了，
    # size 只作兜底。原生档(0)不能当边长用，兜底退回方形默认，绝不能给 0 边长。
    size = _parse_live_size(size)
    if size <= LIVE_SIZE_NATIVE:
        size = FRAME_W
    out_w = out_w if out_w > 0 else size
    out_h = out_h if out_h > 0 else size
    args = [ffmpeg, "-hide_banner", "-loglevel", "warning", "-nostdin"]
    if proxy and not _is_local_source(url):
        args += ["-http_proxy", proxy]
    low = (url or "").lower()
    if low.startswith(("http://", "https://")):
        # 断流交给 ffmpeg 自己先重连一层；外层还有一次重拉兜底
        args += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"]
    if _is_hls(url, fmt):
        # 直播 HLS 默认从倒数第 3 个切片起播（多几十秒延迟），贴到最新切片
        args += ["-live_start_index", "-1"]
    # 一定要按原生速率读：直播 HLS 常常是 10 秒一个大切片，ffmpeg 会把整段
    # 60 帧一次性吐出来、然后静默到下一段。那样本地帧环（深度 3）每次只剩 3 帧，
    # 接着 9 秒没帧可发，设备 3 秒收不到数据就主动重连（实测就是这样"假在线"）。
    # 让 ffmpeg 匀速出帧（点播按原生速率、直播也按原生速率），配合上面的节拍才连续。
    # 读流节奏：实测 CCTV-13 这条 HLS 中继用 -re 只能给出 0.92 倍速（稳态
    # 14.6fps/15fps），延迟每分钟涨约 1.5 秒——因为 -re 是按输入时间戳匀速读，
    # 而上游切片本身供得比实时略慢。改成 -readrate 1.3：先追到直播边缘再跟着
    # 边缘走，媒体/墙钟 ≈1.0、延迟不累积；代价是追边时会有一两秒没有新帧，
    # 服务端本地帧环（24 帧≈1.6 秒）能吃掉大部分。
    # 本地点播一律 -re（按原生速率读，不能抢跑）；直播用 -readrate 追边（见上）。
    if not vod and LIVE_READRATE > 0:
        args += ["-readrate", "%g" % LIVE_READRATE]
    else:
        args += ["-re"]
    if seek_s > 0:
        # 断链续播：从设备报的帧号换算出的时间点重新拉，画面接着往下走，
        # 设备端时间轴不用回拨。放在 -i 前面是输入级 seek，本地文件能精确跳。
        args += ["-ss", "%.3f" % seek_s]
    args += ["-i", url, "-map", "0:v:0"]
    copy_ok = (vcodec == "mjpeg" and int(width or 0) == out_w
               and int(height or 0) == out_h)
    if copy_ok:
        # MJPEG 片源本身就是 JPEG，而且已经是目标分辨率：整段 copy 出去，不缩放、
        # 不重编码（二次 JPEG 编码只会掉画质）。目标帧率由服务端节拍抽样实现：
        # ffmpeg 按原生帧率出帧，主循环按 1/fps 取"最新一帧"，多出来的算跳帧。
        args += ["-c:v", "copy", "-f", "image2pipe", "pipe:1"]
    else:
        args += [
            "-vf", "scale=%d:%d:force_original_aspect_ratio=decrease,"
                   "pad=%d:%d:(ow-iw)/2:(oh-ih)/2:black,setsar=1"
                   % (out_w, out_h, out_w, out_h),
            "-r", str(fps), "-f", "image2pipe", "-c:v", "mjpeg",
            "-q:v", str(quality), "pipe:1",
        ]
    if has_audio:
        args += ["-map", "0:a:0"]
        if audio_ss > 0:
            # 音频垫片已经把这开头一段单独推过了：主拉流跳过它，别重复播
            args += ["-ss", "%.3f" % audio_ss]
        args += ["-ac", "1", "-ar", str(LIVE_AUDIO_RATE),
                 "-c:a", "libmp3lame", "-b:a", "%dk" % LIVE_AUDIO_KBPS,
                 "-f", "mp3", "pipe:%d" % audio_fd]
    return args


def _split_jpegs(buf: bytearray) -> list[bytes]:
    """从累积缓冲里切出完整 JPEG（SOI…EOI），剩下的留到下次。

    MJPEG 的熵编码数据做过 0xFF 字节填充，正文里不会出现 FFD8/FFD9，所以
    按标记切帧是安全的。
    """
    frames: list[bytes] = []
    while True:
        start = buf.find(b"\xff\xd8")
        if start < 0:
            if len(buf) > 1:        # 没有帧头的垃圾，只留最后一字节（可能是半个标记）
                del buf[:-1]
            break
        if start:
            del buf[:start]
        end = buf.find(b"\xff\xd9", 2)
        if end < 0:
            break                   # 半个帧，等下一块
        frames.append(bytes(buf[:end + 2]))
        del buf[:end + 2]
    return frames


class _LiveStream:
    """一次「视频链接」推流：ffmpeg 拉流 → 逐帧/逐块推到设备。

    节奏以服务端单调时钟为准，不依赖总时长：
      - 音频：有多少发多少，永不丢（设备的主时钟就是它）；
      - 视频：攒够设备预缓冲的音频后，按 1/fps 的节拍发"当前最新"的一帧，
        中间来不及发的算跳帧，保证延迟不累积；
      - 直播断了重拉 ffmpeg（计入断流次数），点播播完补结束标记收尾。
    seq 只按"已推帧数"递增，设备用音频时钟算目标帧号来取帧，所以总帧数未知
    也能对齐画面。
    """

    def __init__(self, jid: str, mac: str, tm, url: str, fps: int, quality: int,
                 proxy: str, probe: dict, limit_s: int = 0,
                 size: int = LIVE_DEFAULT_SIZE,
                 budget_bps: int = LIVE_BYTE_BUDGET_BPS,
                 screen: tuple[int, int] | None = None) -> None:
        self.jid = jid
        self.mac = mac
        self.tm = tm
        self.url = url
        # 分辨率档：0 = 设备屏幕原生，正数 = 最长边框（见 _fit_encode_size）
        self.size = _parse_live_size(size)
        # 编码尺寸按设备屏幕比例（见 _fit_encode_size），设备端再等比铺满屏幕
        _sw, _sh = screen if screen else (FRAME_W, FRAME_H)
        self.out_w, self.out_h = _fit_encode_size(_sw, _sh, self.size)
        self.fps = max(LIVE_FPS_MIN, min(int(fps), LIVE_FPS_MAX))
        self.quality = max(1, min(int(quality), 31))
        # 预算跟着画质预设走（清晰档要 112KB/s 才发得起 320x240/q11/15fps），但必须有
        # 上下限：低于 24KB/s 连 5fps 的 240 都发不出，高于链路拐点（实测 105~120KB/s）
        # 会把设备 WiFi 打挂（见 LIVE_BYTE_BUDGET_MAX）。
        self.budget = max(24 * 1024, min(int(budget_bps), LIVE_BYTE_BUDGET_MAX))
        self.video_burst = int(2 * self.budget)   # 任意 2 秒窗口的视频字节上限
        self.proxy = proxy
        self.has_audio = bool(probe.get("has_audio", True))
        self.duration = float(probe.get("duration") or 0.0)
        self.fmt = str(probe.get("format") or "")
        self.vcodec = str(probe.get("vcodec") or "")
        self.width = int(probe.get("width") or 0)
        self.height = int(probe.get("height") or 0)
        self.is_file = _is_local_source(url)   # ebook/ 里的 AVI：本地文件，不走重连
        # 有总时长且不是"伪时长"的就是点播；直播流 duration 拿不到（填 0）。
        # 本地文件一定是点播：播完就收尾，绝不能当直播无限重拉。
        self.mode = "vod" if (self.is_file or 1.0 <= self.duration <= 36000.0) else "live"
        self.total = (min(int(self.duration * self.fps), 0xFFFE)
                      if self.mode == "vod" else 0)
        self.limit_s = max(0, int(limit_s or 0))
        self.channel = getattr(tm, "channel", None)
        if self.channel is None:
            raise VideoError("设备连接不可用（拿不到 WebSocket 通道）")

        self.queue: asyncio.Queue = asyncio.Queue(LIVE_QUEUE_DEPTH)
        self.audio_buf = bytearray()
        self.audio_fd = -1
        self.audio_eof = not self.has_audio
        self.proc = None
        self.reader_task = None
        self.stderr_task = None
        self.stderr_tail: list[str] = []

        self.seq = 0
        self.sent_frames = 0
        self.dropped = 0
        self.send_skip = 0          # 发送超时丢掉的帧（通道彻底不排空时）
        self.send_timeouts = 0
        self.gate_skip = 0          # 队列水位闸丢掉的帧
        self.sent_bytes = 0
        self.frame_bytes = 0        # 视频帧字节累计（算"每帧多大"，反推码率预算）
        self.win_bytes = 0          # 最近一个 2 秒统计窗口内的帧字节（自适应画质用）
        self.win_frames = 0
        self.q_escalated_at = 0.0   # 上次抬 q 的时刻（限速，避免反复重拉）
        self.last_respawn_at = 0.0  # 上次重拉 ffmpeg 的时刻（闭环流控冷却用）
        self.blank_warned = False   # "画面全灰"提醒只报一次
        self.dev_at = 0.0           # 最近一次设备回报播放位置的时刻（看门狗用）
        self.dev_err = ""           # 设备主动报的错误（如 error:link:live）
        self.audio_sent = 0
        self.send_ms_total = 0.0
        self.send_ms_max = 0.0
        self.send_count = 0
        self.reconnects = 0
        self.dev_seq: int | None = None      # 设备回报"已播到第几帧"
        self.dev_fps: int | None = None
        self.abr_fps = self.fps              # 自适应后的目标帧率
        self.abr_task = None
        self.preroll_s = 0.0        # 已单独推过的音频垫片时长（本地片源）
        self.start_s = 0.0          # 本次 ffmpeg 从片源第几秒起拉（续播用）
        self.resumes = 0            # 断链续播次数
        self.resume_wait_s = 0.0    # 续播累计等设备重连的时间
        self.resuming = False
        self.pace_skip = 0          # 平滑闸丢掉的帧（2 秒字节峰值超限）
        self.pending_jpeg: bytes | None = None   # 窗口满了暂时没发的那一帧
        self.win: list[tuple[float, int]] = []   # 最近 2 秒已发帧 (时刻, 字节)
        self.last_frame_at = time.perf_counter()   # 最近一次从 ffmpeg 收到新帧
        self.src_respawns = 0                        # 上游停流触发的重拉次数
        self.stop = False
        self.video_eof = False
        self.last_jpeg: bytes | None = None
        self.first_frame_at = 0.0
        self.t0 = time.perf_counter()

    # ── 子进程 ──────────────────────────────────────────
    def _spawn_fps(self) -> int:
        """本次 ffmpeg 该按多少帧出流：降档之后重连，别再按用户填的原始帧率重拉。

        码流大小由"每秒发多少帧"决定（每帧 5KB 上下），按 10fps 重拉只会让设备
        继续过载、又被打回 0fps；重连就按当前自适应帧率出流。
        """
        return max(LIVE_FPS_MIN, min(int(self.fps), int(round(self.abr_fps))))

    async def _spawn(self) -> None:
        ffmpeg = _ffmpeg_bin()
        read_fd = write_fd = -1
        if self.has_audio:
            if os.name != "posix":
                raise VideoError("直播推流需要 Linux 服务器（当前环境不支持多管道子进程）")
            read_fd, write_fd = os.pipe()
            os.set_blocking(read_fd, False)
        args = _live_ffmpeg_args(ffmpeg, self.url, self._spawn_fps(), self.quality, self.proxy,
                                 self.has_audio, write_fd, self.mode == "vod", self.fmt,
                                 self.vcodec, self.width, self.height, self.preroll_s,
                                 self.start_s, self.size, self.out_w, self.out_h)
        try:
            proc = await asyncio.create_subprocess_exec(
                *args,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                pass_fds=(write_fd,) if write_fd >= 0 else (),
            )
        except Exception as e:  # noqa: BLE001
            for fd in (read_fd, write_fd):
                if fd >= 0:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            raise VideoError("启动 ffmpeg 失败：%s" % e) from None
        finally:
            if write_fd >= 0:
                try:
                    os.close(write_fd)   # 父进程必须关掉写端，否则读端收不到 EOF
                except OSError:
                    pass

        self.proc = proc
        _LIVE_PROCS.add(proc)
        self.audio_fd = read_fd
        self.audio_eof = not self.has_audio
        self.video_eof = False
        self.stderr_tail = []
        if read_fd >= 0:
            asyncio.get_running_loop().add_reader(read_fd, self._on_audio_readable)
        self.reader_task = asyncio.create_task(self._pump_video())
        self.stderr_task = asyncio.create_task(self._pump_stderr())

    async def _respawn_source(self) -> None:
        """上游停流后重拉一次：杀掉旧 ffmpeg、清掉旧缓冲，从最新分片重新起。

        直播 HLS 分片列表停止刷新时，ffmpeg 会一直等在最后一个分片之后（不再
        输出任何字节），重拉一次能从"当前最新分片"重新对齐；两次都拉不到就是
        源真的停了，交给调用方按源停流收尾。
        """
        old = self.proc
        self.proc = None
        for task in (self.reader_task, self.stderr_task):
            if task is not None:
                task.cancel()
        self.reader_task = None
        self.stderr_task = None
        if self.audio_fd >= 0:
            try:
                asyncio.get_running_loop().remove_reader(self.audio_fd)
            except Exception:  # noqa: BLE001
                pass
            try:
                os.close(self.audio_fd)
            except OSError:
                pass
            self.audio_fd = -1
        await self._kill_proc(old)
        # 旧帧属于已经停掉的那段流：继续发只会让画面倒回几秒前
        while not self.queue.empty():
            try:
                self.queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        self.audio_buf.clear()
        self.audio_eof = not self.has_audio
        self.video_eof = False
        self.preroll_s = 0.0
        self.start_s = 0.0
        self.last_frame_at = time.perf_counter()
        # 重拉期间会有一两秒没有帧，设备回报的帧率会被摊薄成"实收骤降"；给闭环
        # 流控一个冷却期，别把这次重拉误判成设备跟不上而降档。
        self.last_respawn_at = time.perf_counter()
        await self._spawn()

    def _on_audio_readable(self) -> None:
        fd = self.audio_fd
        if fd < 0:
            return
        try:
            chunk = os.read(fd, 65536)
        except BlockingIOError:
            return
        except OSError:
            chunk = b""
        if not chunk:
            self.audio_eof = True
            try:
                asyncio.get_running_loop().remove_reader(fd)
            except Exception:  # noqa: BLE001
                pass
            return
        self.audio_buf.extend(chunk)

    async def _pump_video(self) -> None:
        proc = self.proc
        if proc is None or proc.stdout is None:
            self.video_eof = True
            return
        buf = bytearray()
        try:
            while True:
                chunk = await proc.stdout.read(65536)
                if not chunk:
                    break
                buf += chunk
                for jpeg in _split_jpegs(buf):
                    self._push_frame(jpeg)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.warning("[video_player] 读帧失败: %s", e)
        finally:
            # 只在自己还是当前子进程时置 EOF：停流重拉会换掉 self.proc，
            # 旧读协程结束时不能把新进程的 video_eof 也带成 True。
            if self.proc is proc:
                self.video_eof = True

    async def _pump_stderr(self) -> None:
        proc = self.proc
        if proc is None or proc.stderr is None:
            return
        try:
            async for line in proc.stderr:
                text = line.decode("utf-8", "replace").strip()
                if not text:
                    continue
                self.stderr_tail.append(text)
                del self.stderr_tail[:-8]
                logger.info("[video_player] ffmpeg: %s", text[:200])
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.debug("[video_player] ffmpeg stderr 读取结束", exc_info=True)

    def _push_frame(self, jpeg: bytes) -> None:
        """进队；队满就丢最旧的，保证设备拿到的永远是最新的画面。"""
        self.last_frame_at = time.perf_counter()
        while self.queue.full():
            try:
                self.queue.get_nowait()
                self.dropped += 1
            except asyncio.QueueEmpty:
                break
        try:
            self.queue.put_nowait(jpeg)
        except asyncio.QueueFull:
            self.dropped += 1

    @staticmethod
    async def _kill_proc(proc) -> None:
        if proc is None:
            return
        _LIVE_PROCS.discard(proc)
        if proc.returncode is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                return
            try:
                await asyncio.wait_for(proc.wait(), timeout=LIVE_PROC_TERM_WAIT_S)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
                except asyncio.TimeoutError:
                    logger.warning("[video_player] ffmpeg 子进程没退出（pid=%s）", proc.pid)

    # ── 发送 ────────────────────────────────────────────
    def _channel_backlog(self) -> int:
        """通道里还没真正写进 socket 的包数（WSChannel 的低优先级队列）。

        send_bytes 只是 put 进 500 深队列就返回，所以"发了多少帧"不等于
        "设备收了多少帧"；这个水位才是真实积压，超过 LIVE_Q_HIGH 就必须丢帧，
        否则积压会一路堆到几 MB、延迟涨到几十秒。
        """
        q = getattr(self.channel, "_lo", None)
        try:
            return int(q.qsize()) if q is not None else 0
        except Exception:  # noqa: BLE001
            return 0

    async def _send(self, payload: bytes, timeout: float = NET_SEND_TIMEOUT_S,
                    drop_on_timeout: bool = False) -> bool:
        """发一块数据。drop_on_timeout=True 时超时只丢这一块，不判设备死亡。

        视频帧用它：直播宁可丢帧也不能让发送把节拍拖死（实测 9KB/帧、
        对端排空 10KB/s 时，同步等发送会把 8fps 拖成 1fps）。
        """
        _t_send = time.perf_counter()
        try:
            await asyncio.wait_for(self.channel.send_bytes(payload), timeout=timeout)
        except asyncio.TimeoutError:
            if drop_on_timeout:
                self.send_skip += 1
                self.send_timeouts += 1
                self.send_ms_max = max(self.send_ms_max, timeout * 1000.0)
                return False
            kind, why = _link_verdict(self.channel)
            raise VideoError("%s（发送阻塞 %.0fs，已推 %d 帧）"
                             % (why, timeout, self.sent_frames)) from None
        except asyncio.CancelledError:
            raise
        except OSError as e:
            kind, why = _link_verdict(self.channel, e)
            raise VideoError("%s（写入失败：%s，已推 %d 帧）"
                             % (why, e, self.sent_frames)) from None
        except Exception as e:  # noqa: BLE001
            raise VideoError("推流写入失败：%s（已推 %d 帧）"
                             % (e, self.sent_frames)) from None
        self.sent_bytes += len(payload)
        _ms = (time.perf_counter() - _t_send) * 1000.0
        self.send_ms_total += _ms
        self.send_ms_max = max(self.send_ms_max, _ms)
        self.send_count += 1
        return True

    async def _send_audio(self) -> bool:
        """把已收到的音频按块发下去（音频永不丢）。返回是否发过。"""
        if not self.audio_buf:
            return False
        n = min(LIVE_AUDIO_CHUNK, len(self.audio_buf))
        if n < LIVE_AUDIO_CHUNK and not self.audio_eof:
            return False            # 攒满一块再发，减少小包
        chunk = bytes(self.audio_buf[:n])
        del self.audio_buf[:n]
        await self._send(NET_SID_AUDIO + b"00" + chunk)
        self.audio_sent += n
        return True

    async def send_audio_eof(self) -> None:
        """无音轨片源：先补一条音轨结束标记，设备才不用干等 8 秒预缓冲超时。"""
        try:
            await asyncio.wait_for(self.channel.send_bytes(NET_SID_AUDIO + b"03"),
                                   timeout=3.0)
        except Exception as e:  # noqa: BLE001
            logger.debug("[video_player] 发送音轨结束标记失败: %s", e)

    async def send_preroll(self) -> None:
        """本地片源：先把开头一段音频整段解出来一次性推下去，秒过设备预缓冲。

        设备要攒够 6KB 音频（24kbps 下约 2.1 秒）才起播；按实时等这 2 秒的话，
        ffmpeg 已经出了 2 秒画面、全被本地帧环丢掉，设备就从第 2 秒起播，整片
        音画错位 2 秒。本地文件能随机读，直接把这段音频单独转出来先发，主拉流
        再用 -ss 从这段之后接音频，画面照旧从第 0 秒开始。
        """
        if not (self.is_file and self.has_audio):
            return
        try:
            args = [_ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-nostdin",
                    "-t", "%.2f" % LIVE_PREROLL_S, "-i", self.url, "-vn",
                    "-ac", "1", "-ar", str(LIVE_AUDIO_RATE),
                    "-c:a", "libmp3lame", "-b:a", "%dk" % LIVE_AUDIO_KBPS,
                    "-f", "mp3", "pipe:1"]
            proc = await asyncio.create_subprocess_exec(
                *args, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            data, _ = await proc.communicate()
            await proc.wait()
        except Exception as e:  # noqa: BLE001
            logger.info("[video_player] 音频垫片失败（按常规预缓冲走）: %s", e)
            return
        if not data:
            return
        for i in range(0, len(data), LIVE_AUDIO_CHUNK):
            chunk = data[i:i + LIVE_AUDIO_CHUNK]
            await self._send(NET_SID_AUDIO + b"00" + chunk)
            self.audio_sent += len(chunk)
        self.preroll_s = LIVE_PREROLL_S
        _job_log(self.jid, "音频垫片 %.1fs / %dB 已推（设备可立刻起播）" % (
            LIVE_PREROLL_S, len(data)))

    async def _send_frame(self, jpeg: bytes) -> bool:
        """发一帧。返回 False 表示这一帧被丢掉（发送超时），seq 照样前进。

        seq 必须递增：设备是用"音频时钟算出来的目标帧号"去取最新一帧，
        seq 中间留空缺无害；反而重复用同一个 seq 会让设备以为是同一帧。
        """
        flags = 0x01 if (self.total and self.seq >= self.total - 1) else 0x00
        hdr = NET_FRAME_HDR.pack(self.seq & 0xFFFF, self.total & 0xFFFF,
                                 int(self.abr_fps) & 0xFF, flags)
        # 对账：前 20 帧在发送前记下 jpeg 长度 + crc32，设备端用同 seq 的
        # "收包 crc / 入槽 crc" 对比，就能定位是 WS 收包坏了还是拷贝进槽坏了。
        if self.sent_frames < 20:
            _job_log(self.jid, "对账 seq=%d len=%d crc=%08x 首4=%s 尾4=%s" % (
                self.seq & 0xFFFF, len(jpeg), zlib.crc32(jpeg) & 0xFFFFFFFF,
                jpeg[:4].hex(), jpeg[-4:].hex()))
        ok = await self._send(NET_SID_VIDEO + b"00" + hdr + jpeg,
                              timeout=LIVE_SEND_TIMEOUT_S, drop_on_timeout=True)
        self.seq += 1
        if not ok:
            return False
        self.sent_frames += 1
        self.frame_bytes += len(jpeg)
        self.win_bytes += len(jpeg)
        self.win_frames += 1
        self.last_jpeg = jpeg
        if not self.first_frame_at:
            self.first_frame_at = time.perf_counter() - self.t0
        return True

    # ── 主循环 ──────────────────────────────────────────
    async def _pump_once(self) -> None:
        """推一轮（一次 ffmpeg 进程的生命周期）。"""
        next_due = None
        last_report = time.perf_counter()
        while not self.stop:
            now = time.perf_counter() - self.t0
            if self.limit_s and now >= self.limit_s:
                _job_log(self.jid, "到达设定时长 %ds，收尾" % self.limit_s)
                self.stop = True
                return
            _did_audio = await self._send_audio()
            if _did_audio:
                continue
            # 视频要等音频攒够设备预缓冲再起（见 LIVE_PREBUF_BYTES 注释）
            if self.seq == 0 and self.audio_sent < LIVE_PREBUF_BYTES and not self.audio_eof:
                await asyncio.sleep(LIVE_TICK_S)
                continue
            if next_due is None:
                next_due = now
            if now >= next_due:
                jpeg = self.pending_jpeg
                self.pending_jpeg = None
                if jpeg is None:
                    try:
                        jpeg = self.queue.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                if jpeg is not None:
                    # 平滑闸：任意 2 秒窗口内的视频字节 ≤ self.video_burst（=2×预算，
                    # 流畅档 84KB / 清晰档 104KB）。HLS 起播/换分片时 ffmpeg 会把几帧
                    # 挤在 100ms 内吐出来（实测 CCTV-13 起播 5 帧/90ms、2 秒窗口
                    # 102KB），那种尖峰正是把设备接收缓冲打满的元凶。窗口满了就留着
                    # 下一拍发，不丢帧、不破坏时间轴。
                    now_t = time.perf_counter()
                    while self.win and now_t - self.win[0][0] > LIVE_WINDOW_S:
                        self.win.pop(0)
                    used = sum(n for _, n in self.win)
                    if used + len(jpeg) > self.video_burst > len(jpeg):
                        self.pending_jpeg = jpeg
                        next_due = now - 1.0 / self.abr_fps
                    else:
                        # 水位闸：通道里还积压着一堆没写出去的包时，这一帧直接丢。
                        # 节拍照样按 1/fps 推进——直播丢帧可以，丢时间轴不行。
                        if self._channel_backlog() > LIVE_Q_HIGH:
                            self.gate_skip += 1
                            self.dropped += 1
                        else:
                            self.win.append((now_t, len(jpeg)))
                            await self._send_frame(jpeg)
                    # 节拍按"上一帧 + 1/fps"推进；只有落后超过一整帧才重新对时。
                    # 以前是 `if next_due < now`（now 还是本轮开头的旧值）：只要
                    # 晚到 1~2ms 就把余量抹掉，每帧都慢一点点，15fps 实测只发出
                    # 10.9fps。允许落后一帧内直接补发，超出才对齐。
                    period = 1.0 / self.abr_fps
                    next_due += period
                    now_after = time.perf_counter() - self.t0
                    if next_due < now_after - period:
                        next_due = now_after
            if (self.video_eof and self.queue.empty() and self.pending_jpeg is None
                    and self.audio_eof and not self.audio_buf):
                return
            now_pc = time.perf_counter()
            if now_pc - last_report >= 2.0:
                last_report = now_pc
                el = max(0.5, now_pc - self.t0)
                # 口径分开：投入=交给通道的帧，队列=通道里还没写进 socket 的包，
                # 设备=设备回报的媒体时钟帧号（真实的"送达"），别再拿投入冒充送达
                _job_log(self.jid,
                         "推流中 投入 %d 帧(%.1ffps) 丢 %d(闸 %d/平滑 %d/超时 %d) 队列 %d"
                         " | 设备 %s | %.1fKB/s%s | send 均 %.0fms max %.0fms%s" % (
                             self.sent_frames, self.sent_frames / el,
                             self.dropped, self.gate_skip, self.pace_skip, self.send_skip,
                             self._channel_backlog(),
                             ("第 %d 帧(%.1ffps)" % (self.dev_seq, self.dev_fps))
                             if self.dev_seq is not None else "无反馈",
                             self.sent_bytes / 1024.0 / el,
                             "" if self.mode == "live" else " / 总 %d 帧" % self.total,
                             self.send_ms_total / max(1, self.send_count),
                             self.send_ms_max,
                             _tcp_stat(self.channel)))
                self.send_ms_total = 0.0
                self.send_ms_max = 0.0
                self.send_count = 0
                # 码率闸：每帧多大是"画面内容 + 画质参数"决定的，能发多少帧受链路
                # 字节预算约束。实测同一条 CCTV-13，一帧可以从 1.8KB 跳到 3.4KB（切到
                # 高动态画面），固定 q 根本守不住 15fps。用户口径是"帧率优先"，
                # 所以先抬 q（数值越大越省字节）把单帧压下去，q 抬到上限还不够才降帧。
                if self.win_frames > 0:
                    mean = self.win_bytes / self.win_frames
                    # 一帧 240x240 q7 正常在 4~9KB；长期只有 1KB 左右说明画面
                    # 基本是纯灰（解码失败/DRM 加密，实测腾讯 CDRM 源就是这样：
                    # 音频正常、视频每帧都报 MB 解码错误）。直接提示换源。
                    if (self.sent_frames >= 24 and not self.blank_warned
                            and self.win_frames >= 8 and mean < 1500):
                        self.blank_warned = True
                        _job_log(self.jid,
                                 "画面几乎全灰（均 %.1fKB/帧）：源视频可能被 DRM 加密或"
                                 "解码失败，换一个源试试" % (mean / 1024))
                    cap = int(self.budget / max(1.0, mean))
                    can_escalate = (self.mode == "live" and self.quality < LIVE_Q_MAX
                                    and time.perf_counter() - self.q_escalated_at
                                    > LIVE_Q_ESCALATE_MIN_S)
                    if cap < self.fps and can_escalate:
                        old_q = self.quality
                        self.quality = min(LIVE_Q_MAX, self.quality + LIVE_Q_STEP)
                        self.q_escalated_at = time.perf_counter()
                        _job_log(self.jid,
                                 "单帧 %.1fKB，%dfps 要 %dKB/s 超过 %dKB/s 预算："
                                 "画质 %d→%d 重拉流，帧率保持 %dfps（队列 %d）" % (
                                     mean / 1024, self.fps,
                                     int(mean * self.fps) // 1024,
                                     self.budget // 1024,
                                     old_q, self.quality, self.fps,
                                     self._channel_backlog()))
                        self.win_bytes = 0
                        self.win_frames = 0
                        next_due = None
                        self.dev_at = 0.0      # 重拉期间设备必然静默，别让看门狗误判"假在线"
                        await self._respawn_source()
                        continue
                    # 15fps 是硬指标：只有"预算连 14fps 都撑不住"才降帧，别被
                    # 四舍五入砍掉一帧（实测 6.5KB/帧 × 15fps=97.5KB 只超 96KB 预算
                    # 1.5%，cap=14 就把 15fps 降到 14，而当时真实吞吐只有 55KB/s）。
                    if cap < self.abr_fps - 1:
                        new_fps = max(LIVE_ABR_FPS_MIN, cap)
                        if new_fps < self.abr_fps:
                            _job_log(self.jid,
                                     "码率闸：均 %.1fKB/帧，%dKB/s 预算只够 %dfps，"
                                     "帧率降到 %dfps（队列 %d）" % (
                                         mean / 1024, self.budget // 1024,
                                         cap, new_fps, self._channel_backlog()))
                            self.abr_fps = new_fps
                    self.win_bytes = 0
                    self.win_frames = 0
                _refresh_job_ttl(self.jid)
                # 设备主动报"我退出了"（error:link:live 等）：立刻按真因收尾，
                # 别等看门狗把它误报成"WiFi 假在线"。
                if self.dev_err:
                    raise VideoError(
                        "直播断流，设备已退出（%s）" % self.dev_err[:120]
                        if self.mode == "live" else
                        "设备断流退出（%s）" % self.dev_err[:120])
                # 上游停流：直播 HLS 的分片列表不再刷新时，ffmpeg 会卡在最后一个
                # 分片后面一直等（实测 CCTV-13 那条列表冻结在 2023-01-19，
                # MEDIA-SEQUENCE 12 秒不变），服务端随后就一帧都拿不到。设备这时
                # 当然也不回报位置——但根因在源，必须排在设备看门狗之前判，否则
                # 会被误报成"设备假在线，请检查 WiFi"。
                if (self.mode == "live" and not self.video_eof
                        and time.perf_counter() - self.last_frame_at > LIVE_SRC_STALL_S):
                    if self.src_respawns < LIVE_SRC_RESPAWN_MAX:
                        self.src_respawns += 1
                        _job_log(self.jid,
                                 "源 %.0f 秒没有新帧：上游切片列表不再刷新，重连拉流"
                                 "（第 %d/%d 次）" % (LIVE_SRC_STALL_S,
                                                     self.src_respawns,
                                                     LIVE_SRC_RESPAWN_MAX))
                        await self._respawn_source()
                        self.dev_at = 0.0      # 重拉后重新给设备计看门狗
                        next_due = None
                        last_report = time.perf_counter()
                        continue
                    raise VideoError(
                        "源已停流：上游 %.0f 秒没有新切片（HLS 分片列表不再刷新，"
                        "重连 %d 次也没拉到），换一个源试试%s" % (
                            LIVE_SRC_STALL_S, self.src_respawns,
                            _tcp_stat(self.channel)))
                # 设备断线重连后旧通道的 send_bytes 只往内核缓冲里写、不报错，
                # 继续推就是白烧流量；每 2 秒校验一次通道身份。本地点播在设备
                # 重连上新通道后按它的播放位置续播；直播从最新分片重新起流。
                live = _tm_for_mac(self.mac)
                live_ch = getattr(live, "channel", None) if live is not None else None
                if live_ch is not None and live_ch is not self.channel:
                    if await self._resume_after_link_loss(live):
                        next_due = None
                        continue
                    raise VideoError("设备断线后直播没能恢复（已推 %d 帧）"
                                     % self.sent_frames)
                # 看门狗：设备曾回报过位置，但现在连续 60 秒一个字都没回。固件旁路
                # 探针已证实这是**数据通路**间歇静默（同期 WiFi 关联/RSSI/CPU 都正常），
                # 所以先把 dev_at 往后挪一拍去等设备重连（实测 10~13 秒回来），
                # 重连不上才收尾，并且报"通路"而不是让用户去查设备。
                if (self.dev_at
                        and time.perf_counter() - self.dev_at > LIVE_DEV_SILENCE_S):
                    kind, why = _link_verdict(self.channel)
                    if self.mode == "live" and not self.is_file:
                        _job_log(self.jid,
                                 "设备 %.0f 秒没回报位置（停在 %s 帧）：%s；"
                                 "进入等待恢复，最多等 %.0f 秒%s" % (
                                     LIVE_DEV_SILENCE_S,
                                     "%d" % self.dev_seq if self.dev_seq is not None else "未知",
                                     why, self._recover_window_s(),
                                     _tcp_stat(self.channel)))
                        self.dev_at = 0.0
                        if await self._reconnect_live(live):
                            next_due = None
                            last_report = time.perf_counter()
                            continue
                    raise VideoError(
                        "判定失败：%s，设备 %.0f 秒没有回报播放位置（停在 %s 帧），"
                        "等重连也没成功%s" % (
                            why, LIVE_DEV_SILENCE_S,
                            "%d" % self.dev_seq if self.dev_seq is not None else "未知",
                            _tcp_stat(self.channel)))
            # 睡到"下一帧到点"那一刻，而不是固定 8ms：固定节拍每次都会被 tick
            # 抖掉最多 8ms，10fps 实测只有 9.4fps。
            wait = LIVE_TICK_S
            if next_due is not None:
                remain = next_due - (time.perf_counter() - self.t0)
                if remain > 0:
                    wait = min(wait, remain)
            await asyncio.sleep(max(0.001, wait))

    async def _send_eof_markers(self) -> None:
        """补结束标记：设备不用干等 12 秒断流超时，直接收尾回桌面。"""
        if self.seq == 0 or self.channel is None:
            return
        try:
            if self.last_jpeg is not None:
                hdr = NET_FRAME_HDR.pack((self.seq - 1) & 0xFFFF, self.total & 0xFFFF,
                                         self.fps & 0xFF, 0x01)
                await asyncio.wait_for(
                    self.channel.send_bytes(NET_SID_VIDEO + b"00" + hdr + self.last_jpeg),
                    timeout=3.0)
            await asyncio.wait_for(self.channel.send_bytes(NET_SID_AUDIO + b"03"),
                                   timeout=3.0)
        except Exception as e:  # noqa: BLE001
            logger.debug("[video_player] 发送结束标记失败: %s", e)

    async def _abr_loop(self) -> None:
        """闭环流控：按设备回报的媒体时钟帧号算实收帧率，明显低于目标就降档。

        设备端 `video_net_resume` 在正常播放时只回"播到第几帧"（无副作用），
        固件注释里就写明是给服务端做闭环基准用的。
        """
        last_seq = None
        last_at = 0.0
        while not self.stop:
            await asyncio.sleep(LIVE_ABR_POLL_S)
            if self.stop:
                return
            if self.resuming:
                continue            # 续播期间别抢设备指令通道
            try:
                text = await _device_request_any(self.tm, "video_net_resume", "",
                                                 timeout=2.0)
            except Exception as e:  # noqa: BLE001
                logger.debug("[video_player] 询问设备帧号失败: %s", e)
                continue
            if text == "__offline__":
                self.dev_err = "设备已离线"
                return
            if "error" in text:
                # 设备明确说自己退出了（常见 `video_net=error:link:live`：设备端
                # 判定链路断了，主动退出网络播放）。这时候服务端再推也没人收，
                # 立刻收尾报真因，别让看门狗 60 秒后误报成"WiFi 假在线"。
                self.dev_err = text.strip()
                _job_log(self.jid, "设备回报退出：%s" % self.dev_err[:80])
                return
            if not text or "none" in text:
                continue
            body = text.split("=", 1)[1] if "=" in text else ""
            kv = dict(p.split("=", 1) for p in body.split(",") if "=" in p)
            try:
                seq = int(kv.get("seq", ""))
                fps = int(kv.get("fps", "0") or 0)
            except (TypeError, ValueError):
                continue
            now = time.perf_counter()
            self.dev_seq = seq
            self.dev_fps = fps
            self.dev_at = now
            if now - self.last_respawn_at < LIVE_ABR_COOLDOWN_S:
                # 刚重拉过 ffmpeg（抬画质/重连）：设备这段确实慢，但不是跟不上的
                # 证据，只重置基准，不降档。
                last_seq, last_at = seq, now
                continue
            if last_seq is not None and now - last_at >= 1.0:
                delta = (seq - last_seq) % 65536
                if delta < 32768:
                    real = delta / (now - last_at)
                    self.dev_fps = round(real, 1)     # 日志里报实测，不报设备标称值
                    if real < self.abr_fps * LIVE_ABR_RATIO:
                        if self.abr_fps > LIVE_ABR_FPS_MIN:
                            self.abr_fps -= 1
                            _job_log(self.jid,
                                     "自适应降档：设备实收 %.1ffps < 目标 %dfps 的 %d%%，"
                                     "降到 %dfps（队列 %d）" % (
                                         real, self.abr_fps + 1,
                                         int(LIVE_ABR_RATIO * 100), self.abr_fps,
                                         self._channel_backlog()))
                        else:
                            _job_log(self.jid,
                                     "设备实收 %.1ffps，已到最低 %dfps："
                                     "建议手动把画质降到 q8/q9（队列 %d）" % (
                                         real, self.abr_fps,
                                         self._channel_backlog()))
                last_seq = seq
            else:
                last_seq = seq
            last_at = now

    async def run(self) -> None:
        try:
            self.abr_task = asyncio.create_task(self._abr_loop())
            # 只开 TCP_NODELAY；不压 SNDBUF、不设 TCP_USER_TIMEOUT（见 _tune_socket
            # 注释：硬判死会把还能自愈的 5~15 秒空口静默变成断流）。
            if _tune_socket(self.channel):
                _job_log(self.jid, "通道调优：TCP_NODELAY 已开")
            while not self.stop:
                await self._spawn()
                _job_log(self.jid, "拉流已启动（%s，%dfps%s）" % (
                    "点播" if self.mode == "vod" else "直播", self._spawn_fps(),
                    "" if self._spawn_fps() == self.fps
                    else "（原填 %dfps，已按自适应降档）" % self.fps))
                await self._pump_once()
                if self.stop or self.mode == "vod":
                    if self.sent_frames == 0:
                        raise VideoError(_pull_error_message(
                            (self.stderr_tail or [""])[-1], self.url))
                    break
                # 直播：ffmpeg 自己重连失败/切片断了，外层重拉一次
                self.reconnects += 1
                if self.sent_frames == 0 and self.reconnects > 2:
                    raise VideoError(_pull_error_message(
                        (self.stderr_tail or [""])[-1], self.url))
                if LIVE_RECONNECT_MAX and self.reconnects > LIVE_RECONNECT_MAX:
                    raise VideoError("直播流连续中断 %d 次，已停止重连（%s）" % (
                        self.reconnects, (self.stderr_tail or ["无 ffmpeg 报错"])[-1]))
                _job_log(self.jid, "直播流中断（第 %d 次），%.1fs 后重连" % (
                    self.reconnects, LIVE_RECONNECT_DELAY_S))
                await self._kill_proc(self.proc)
                self.proc = None
                await asyncio.sleep(LIVE_RECONNECT_DELAY_S)
        finally:
            await self._send_eof_markers()
            await self.close()

    async def _teardown(self) -> None:
        """收掉当前 ffmpeg 子进程与读流任务（续播/收尾共用）。"""
        for task in (self.reader_task, self.stderr_task):
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception:  # noqa: BLE001
                    logger.debug("[video_player] 读流任务收尾异常", exc_info=True)
        self.reader_task = None
        self.stderr_task = None
        proc, self.proc = self.proc, None
        await self._kill_proc(proc)
        if self.audio_fd >= 0:
            try:
                asyncio.get_running_loop().remove_reader(self.audio_fd)
            except Exception:  # noqa: BLE001
                pass
            try:
                os.close(self.audio_fd)
            except OSError:
                pass
            self.audio_fd = -1

    async def close(self) -> None:
        self.stop = True
        task, self.abr_task = self.abr_task, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:  # noqa: BLE001
                logger.debug("[video_player] 流控任务收尾异常", exc_info=True)
        await self._teardown()

    # ── 本地 VOD 断链续播 ────────────────────────────────
    def _recover_window_s(self) -> float:
        """等设备重连的窗口：直播与静默阈值同源，本地点播按设备续推窗口留余量。"""
        if self.mode == "live" and not self.is_file:
            return LIVE_RECOVER_WINDOW_S
        return LIVE_RESUME_WINDOW_S

    async def _wait_new_channel(self):
        """等设备重连后出现的新 WS 通道；超时返回 None。

        等待期间每 LIVE_RECOVER_LOG_S 打一条"还剩多少秒"（日志里能分清"还在等"
        和"已经判失败"）；self.stop（用户主动停止播放）一置位就立刻返回，不等满窗口。
        """
        window = self._recover_window_s()
        t0 = time.perf_counter()
        deadline = t0 + window
        next_log = t0 + LIVE_RECOVER_LOG_S
        while not self.stop and time.perf_counter() < deadline:
            tm = _tm_for_mac(self.mac)
            ch = getattr(tm, "channel", None) if tm is not None else None
            if tm is not None and ch is not None and ch is not self.channel:
                return tm, ch
            now = time.perf_counter()
            if now >= next_log:
                next_log = now + LIVE_RECOVER_LOG_S
                _job_log(self.jid, "等待设备恢复：已等 %.0fs，还剩 %.0fs" % (
                    now - t0, max(0.0, deadline - now)))
            await asyncio.sleep(LIVE_RESUME_TICK_S)
        return None

    async def _query_dev_seq(self, tm) -> int | None:
        """问设备"现在播到第几帧"。刚重连时设备可能还没就绪，多试两次。"""
        for _ in range(3):
            try:
                text = await _device_request(tm, "video_net_resume", "",
                                             "video_net_resume=", timeout=3.0, attempts=1)
            except Exception as e:  # noqa: BLE001
                logger.debug("[video_player] 续播查询设备位置失败: %s", e)
                text = ""
            body = text.split("=", 1)[1] if "=" in (text or "") else ""
            kv = dict(p.split("=", 1) for p in body.split(",") if "=" in p)
            try:
                seq = int(kv.get("seq", ""))
            except (TypeError, ValueError):
                seq = None
            if seq is not None:
                self.dev_seq = seq
                return seq
            if self.stop:
                return None
            await asyncio.sleep(0.5)
        return None

    async def _resume_after_link_loss(self, tm) -> bool:
        """本地 VOD 断链后续播：等设备重连、按它回报的位置重拉，而不是中止。

        直播流没有"位置"可续（内容一直在往前走），所以只对本地点播生效；
        直播走 _reconnect_live。
        """
        if self.mode == "live" and not self.is_file:
            return await self._reconnect_live(tm)
        if not (self.is_file and self.mode == "vod"):
            return False
        if self.resumes >= LIVE_RESUME_MAX:
            _job_log(self.jid, "续播已 %d 次，停止重连" % self.resumes)
            return False
        self.resuming = True
        try:
            t0 = time.perf_counter()
            got = await self._wait_new_channel()
            if got is None:
                _job_log(self.jid, "断链 %.0fs 内设备没重连上，收尾"
                         % self._recover_window_s())
                return False
            tm_new, ch = got
            seq = await self._query_dev_seq(tm_new)
            if seq is None:
                # 设备没回报"播到第几帧"：可能它已经退出网络播放（25 秒续推窗口
                # 过期就收尾回桌面）。这时候盲推只会重演"看着在推、其实没播"，
                # 所以按失败收尾，让用户重开。
                _job_log(self.jid, "设备重连后没回报播放位置，停止续播")
                return False
            if self.total and seq >= self.total:
                # 设备已经播到片尾：不用再拉流，直接走收尾补结束标记
                self.seq = int(seq)
                self.stop = True
                return True

            await self._teardown()
            self.tm = tm_new
            self.channel = ch
            self.start_s = max(0.0, seq / float(self.fps))
            self.seq = int(seq)
            self.preroll_s = 0.0        # 音频垫片只在开头用一次
            self.audio_buf.clear()
            while True:
                try:
                    self.queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
            self.audio_eof = not self.has_audio
            self.video_eof = False
            await self._spawn()
            waited = time.perf_counter() - t0
            self.resumes += 1
            self.resume_wait_s += waited
            _job_log(self.jid, "断链续播：等设备 %.1fs，从第 %d 帧（片源 %.1fs）接着拉"
                     % (waited, self.seq, self.start_s))
            return True
        finally:
            self.resuming = False

    async def _reconnect_live(self, tm) -> bool:
        """直播断链后自动恢复：等设备重连上新通道，从最新分片重新起流。

        直播没有"播到第几帧"可续（内容一直在往前走），设备那边的网络播放会话
        也已经随旧通道一起结束（实测设备会回 error:link:live 回桌面）。所以这里
        做的是"整段重开"：等新通道 → 重新下一次 video_net_play → 重拉 ffmpeg 到
        直播最新位置 → seq 从 1 重新编号、音频重新攒预缓冲。代价是恢复期间画面
        定格几秒，但比直接报错退出好。

        实测空口静默时 cwnd 会塌到 1、RTO 退避到 8~20 秒，设备 10~13 秒后才带着
        新通道回来，所以等待窗口用 LIVE_RECOVER_WINDOW_S（与静默阈值同源，60 秒）。
        """
        if self.resumes >= LIVE_RESUME_MAX:
            _job_log(self.jid, "直播已重连 %d 次，停止重连" % self.resumes)
            return False
        self.resuming = True
        try:
            t0 = time.perf_counter()
            _job_log(self.jid, "直播断流，等待设备重连（第 %d 次，最多 %.0f 秒）"
                     % (self.resumes + 1, self._recover_window_s()))
            got = await self._wait_new_channel()
            if got is None:
                _job_log(self.jid, "断链 %.0fs 内设备没重连上，收尾"
                         % self._recover_window_s())
                return False
            tm_new, ch = got
            _job_log(self.jid, "设备已重连（%.1fs），重新开始收流"
                     % (time.perf_counter() - t0))
            await self._teardown()
            self.tm, self.channel = tm_new, ch
            # 时间轴从 0 重排：直播的 seq 只是给设备的帧序号，重开一段新会话
            self.seq = 0
            self.start_s = 0.0
            self.preroll_s = 0.0
            self.audio_buf.clear()
            self.audio_sent = 0
            while True:
                try:
                    self.queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
            self.win.clear()
            self.pending_jpeg = None
            self.audio_eof = not self.has_audio
            self.video_eof = False
            self.dev_at = 0.0
            self.dev_seq = None
            self.abr_fps = int(self.fps)
            try:
                await _net_play_cmd(tm_new, self.fps, self.total)
            except VideoError as e:
                _job_log(self.jid, "设备重连后没能进入收流状态：%s" % e)
                return False
            await self._spawn()
            self.last_respawn_at = time.perf_counter()
            waited = time.perf_counter() - t0
            self.resumes += 1
            self.resume_wait_s += waited
            _job_log(self.jid, "直播已恢复：中断 %.1fs，从最新分片重新起流"
                     "（第 %d 次重连，累计中断 %.1fs）" % (
                         waited, self.resumes, self.resume_wait_s))
            return True
        finally:
            self.resuming = False

    def result(self) -> dict:
        elapsed = max(0.5, time.perf_counter() - self.t0)
        return {
            "mode": "live" if self.mode == "live" else "net",
            "source": "live" if self.mode == "live" else "vod",
            "url": self.url,
            "fps": self.fps,
            "abr_fps": self.abr_fps,
            "total": self.total,
            "sent": self.sent_frames,
            "dropped": self.dropped,
            "gate_skip": self.gate_skip,
            "send_skip": self.send_skip,
            "dev_seq": self.dev_seq,
            "reconnects": self.reconnects,
            "resumes": self.resumes,
            "resume_wait_s": round(self.resume_wait_s, 1),
            "first_frame_s": round(self.first_frame_at, 2),
            "seconds": round(elapsed, 1),
            "kb_s": round(self.sent_bytes / 1024.0 / elapsed, 1),
        }


def _refresh_job_ttl(jid: str) -> None:
    """直播可能跑很久：刷新任务起始时间，别被"600 秒未结束"的自愈逻辑掐掉。"""
    job = _JOBS.get(jid)
    if job is not None:
        job["started"] = time.time()


async def _live_run_job(jid: str, mac: str, tm, url: str, fps: int, quality: int,
                        proxy: str, limit_s: int, size: int = LIVE_DEFAULT_SIZE,
                        budget_bps: int = LIVE_BYTE_BUDGET_BPS) -> None:
    job = _JOBS.get(jid)
    if job is None:
        return
    stream = None
    try:
        if tm is None:
            raise VideoError("设备未连接")
        _job_log(jid, "探测视频链接：%s" % url)
        probe = await asyncio.to_thread(_probe_stream, url, proxy)
        stream = _LiveStream(jid, mac, tm, url, fps, quality, proxy, probe, limit_s,
                             size, budget_bps, _device_screen(tm))
        _job_log(jid, "%s流%s，%dfps，编码 %dx%d%s" % (
            "点播" if stream.mode == "vod" else "直播",
            ("（总时长 %.0fs）" % stream.duration) if stream.mode == "vod" else "（无尽头，直到停止）",
            stream.fps, stream.out_w, stream.out_h,
            "" if stream.has_audio else "，无音轨",
        ))

        await send_device_command(tm, "stop_lua")
        await _device_request(tm, "video_stop", "", "video_stop=", timeout=3.0, attempts=1)
        await asyncio.sleep(0.2)
        # 总帧数按 0 下发：固件用音频时钟算目标帧号，不依赖总帧数
        await _net_play_cmd(tm, stream.fps, stream.total)
        if not stream.has_audio:
            await stream.send_audio_eof()
        else:
            await stream.send_preroll()
        _job_log(jid, "设备已就绪，开始推流（音频先攒 %d 字节起播）" % LIVE_PREBUF_BYTES)
        await stream.run()

        info = stream.result()
        job["state"] = "done"
        job["result"] = info
        job["step"] = "直播结束" if stream.mode == "live" else "点播结束"
        _job_log(jid, "推流结束：%d 帧 / %.1fs / 跳帧 %d / 断流 %d / 续播 %d / 均 %.1fKB/s" % (
            info["sent"], info["seconds"], info["dropped"], info["reconnects"],
            info.get("resumes", 0), info["kb_s"]))
    except asyncio.CancelledError:
        job["state"] = "done"
        job["result"] = {"mode": "live", "cancelled": True,
                         "sent": stream.sent_frames if stream else 0}
        job["step"] = "已取消"
        _job_log(jid, "推流已取消")
        raise
    except Exception as e:  # noqa: BLE001
        job["state"] = "error"
        job["error"] = str(e)
        job["step"] = "失败：%s" % e
        _job_log(jid, "失败：%s" % e)
        logger.warning("[video_player] 视频链接推流失败: %s", e, exc_info=True)
    finally:
        if stream is not None:
            try:
                await stream.close()
            except Exception:  # noqa: BLE001
                logger.debug("[video_player] 清理拉流进程失败", exc_info=True)
        job["finished"] = time.time()
        _TASKS.pop(mac, None)
        if _ACTIVE.get(mac) == jid:
            _ACTIVE.pop(mac, None)


def on_shutdown() -> None:
    """进程退出前把还活着的 ffmpeg 全杀掉，不留孤儿进程。"""
    for proc in list(_LIVE_PROCS):
        _LIVE_PROCS.discard(proc)
        try:
            if proc.returncode is None:
                proc.kill()
        except Exception:  # noqa: BLE001
            logger.debug("[video_player] 关闭 ffmpeg 失败", exc_info=True)


async def _play(tm, raw: bytes | None, url: str, fps: int, seconds: int,
                narration: str = "", progress=None) -> dict:
    if tm is None:
        raise VideoError("设备未连接")

    fps = _clamp(fps, MIN_FPS, MAX_FPS)
    seconds = _clamp(seconds, 3, MAX_SECONDS)

    if raw is None and url:
        if not url.startswith(("http://", "https://")):
            raise VideoError("只支持 http(s) 视频/动图地址")
        _notify(progress, "下载素材")
        resp, err = await http_request("GET", url, timeout=20.0)
        if err:
            raise VideoError("下载素材失败：%s" % err)
        raw = resp.content
        if not raw:
            raise VideoError("素材内容为空")

    _notify(progress, "生成 240x240 视频帧")
    try:
        frames = _demo_frames(fps, seconds) if raw is None else _sample_animation(raw, fps, seconds)
    except UnidentifiedImageError:
        raise VideoError("无法识别该素材：当前只支持 GIF/WebP/图片，MP4 需要服务器安装 ffmpeg") from None
    except OSError as e:
        raise VideoError("解析素材失败：%s" % e) from None
    bundle = _build_bundle(frames, fps, narration)
    name = _write_bundle(bundle)
    size_kb = len(bundle) // 1024
    _notify(progress, "生成视频包 %d 帧 / %dKB" % (len(frames), size_kb))

    # 先停掉正在跑的脚本，避免它占着显示/和播放器抢 LVGL
    await send_device_command(tm, "stop_lua")
    await asyncio.sleep(0.6)

    player_text = (MEDIA_DIR / "player.lua").read_text("utf-8")
    await _sd_write_text(tm, player_text, DEVICE_PLAYER, progress=progress, label="播放器")
    await _sd_write_text(tm, bundle, DEVICE_BUNDLE, progress=progress, label="视频包")
    _notify(progress, "启动 Lua 播放器")
    await _start_game(tm)

    logger.info(
        "[video_player] 已开播: frames=%d fps=%d size=%dKB bundle=%s",
        len(frames), fps, size_kb, name,
    )
    return {
        "frames": len(frames),
        "fps": fps,
        "seconds": round(len(frames) / fps, 1),
        "size_kb": size_kb,
        "bundle": name,
    }


def _tm_for_mac(mac: str):
    reg = get_device_registry()
    if not reg or not mac:
        return None
    dev = reg.resolve(mac) or reg.get_by_mac(mac)
    return dev.get("tool_manager") if dev else None


# ────────────────────────── LLM 工具 ──────────────────────────

async def _run_locked(tm, coro):
    """LLM 工具走的同步路径：同样要占住设备，避免和网页任务互相顶指令。"""
    mac = getattr(tm, "device_id", "") or ""
    if _active_job(mac):
        raise VideoError("设备上已有播放任务在进行，请稍候")
    jid = secrets.token_hex(4)
    _ACTIVE[mac] = jid
    try:
        async with _device_lock(mac):
            return await coro
    finally:
        if _ACTIVE.get(mac) == jid:
            _ACTIVE.pop(mac, None)


@tool()
async def play_video(url: str = "", seconds: int = DEFAULT_SECONDS,
                     fps: int = DEFAULT_FPS, narration: str = "",
                     tool_manager=None) -> str:
    """在设备的屏幕上播放视频/动画。

设备是 240x240 小屏，只能播 6~7 帧/秒，适合短动画（几秒到半分钟）。
当用户说"放个视频/看动画/播放这个 GIF"时调用。

参数：
- url: GIF/WebP/静态图片的 http(s) 地址；留空播放内置演示动画。
- seconds: 播放时长（3~30 秒），默认 12。
- fps: 帧率（3~7），默认 6；超过设备能力会自动掉帧。
- narration: 可选，播放开始时同步说的话（故事旁白）；留空则静音。
"""
    try:
        info = await _run_locked(
            tool_manager, _play(tool_manager, None, url.strip(), fps, seconds, narration)
        )
    except VideoError as e:
        return "播放失败：%s" % e
    except Exception as e:  # noqa: BLE001
        logger.warning("[video_player] 播放异常: %s", e, exc_info=True)
        return "播放失败：%s" % e
    return "已开始播放：%d 帧 / %d fps / 约 %.1f 秒（视频包 %dKB）" % (
        info["frames"], info["fps"], info["seconds"], info["size_kb"],
    )


@tool()
async def play_video_asset(asset: str = "bxc", tool_manager=None) -> str:
    """在设备上播放预置的整集片源（带声音）。

当用户说"播放熊出没第1集 / 放个带声音的片子 / 播某个预置片源"时调用。
asset 直接填用户说的名字即可：可以是中文标题（插件按 ebook/titles.json 的
别名表换算成实际文件，支持"第一集/第1集"、"第01集"这类写法），也可以是
文件名主干（如 bxc、bxc1）。标题匹配到多集时会返回候选让用户确认。
"""
    try:
        info = await _run_locked(tool_manager, _play_asset(tool_manager, asset))
    except VideoError as e:
        return "播放失败：%s" % e
    except Exception as e:  # noqa: BLE001
        logger.warning("[video_player] 片源播放异常: %s", e, exc_info=True)
        return "播放失败：%s" % e
    return "已开始播放 %s：%d 帧 / %dfps / 约 %.1f 秒（%s）" % (
        info.get("title") or asset, info["frames"], info["fps"],
        info["seconds"], info["mode"],
    )


@tool()
async def stop_video(tool_manager=None) -> str:
    """停止设备上正在播放的视频（.vvp 片源、网络推流、SD 卡 AVI 都停）。"""
    tm = tool_manager
    if tm is None or getattr(tm, "channel", None) is None:
        return "停止失败：设备未连接"
    err = await send_device_command(tm, "stop_lua")
    if err:
        return "停止指令已生成（%s）" % err
    await _device_request(tm, "video_stop", "", "video_stop=", timeout=3.0, attempts=1)
    await _avi_break(tm)      # AVI 没有停止指令：用"播一个不存在的文件"把它顶掉
    return "已发送停止指令"


@tool()
async def play_local_avi(name: str = "", tool_manager=None) -> str:
    """播放设备 SD 卡里现成的 AVI 视频（本地文件，直接从卡上解码，不下载也不联网）。

当用户说"播放本地 AVI / 播卡里的视频 / 播放喜羊羊那部 AVI / 播放 SD 卡上的动画"时调用。
和 play_video_asset 的区别：那个播服务端打包的 .vvp 片源，这个只播设备卡上
/sdcard/video/ 里已经存在的 .avi 文件。

参数：
- name: 用户说的名字，可以是文件名（avi_demo.avi / avi_demo），也可以是中文片名
  （如"喜羊羊"按 ebook/titles.json 别名表换算成 xyy 再对卡上的文件）；留空表示
  播放卡上唯一的那部 AVI。
"""
    tm = tool_manager
    if tm is None:
        return "播放失败：设备未连接"
    mac = getattr(tm, "device_id", "") or ""
    if _active_job(mac):
        return "播放失败：设备上已有播放任务在进行，请先停止"
    try:
        items = await _avi_device_items(tm)
    except Exception as e:  # noqa: BLE001
        logger.warning("[video_player] 读取设备 AVI 目录失败: %s", e, exc_info=True)
        return "播放失败：读取设备目录失败（%s）" % e
    if not items:
        return "设备 SD 卡 %s 下没有 .avi 文件" % DEVICE_DIR
    item, err = _pick_avi(items, name)
    if err:
        return err
    async with _device_lock(mac):
        result = await _avi_play(tm, item["path"])
    if not result.get("ok"):
        return "播放失败：%s" % result.get("message", "")
    return "已开始播放本地 AVI：%s（%s）" % (item["name"], _fmt_size(item["size"]))


@tool()
async def play_video_net(asset: str = "bxc", seconds: int = 0,
                         fps: int = NET_FPS_DEFAULT, tool_manager=None) -> str:
    """不占 SD、边下边播：服务端把片源按帧实时推给设备（弱网也能看）。

当用户说"不用拷卡直接播 / 网络播放某某片 / 边下边播"时调用。片源只能是
服务端 ebook/ 里已有的 .vvp（titles.json 里的中文标题也行）；设备 SD 上
独有的片源请改用 play_video_asset（SD 模式）。

参数：
- asset: 片源名或中文标题，默认 bxc。
- seconds: 只推前 N 秒，0 表示整集。
- fps: 输出帧率（3~10，默认 8；240x240 每帧约 6KB，8fps ≈ 50KB/s，再高会掉帧）。
"""
    if not (asset or "").strip():
        return "播放失败：片源名不能为空"
    tm = tool_manager
    if tm is None:
        return "播放失败：设备未连接"
    mac = getattr(tm, "device_id", "") or ""
    if _active_job(mac):
        return "播放失败：设备上已有任务在进行，请先停止"
    jid = _new_job(mac)
    _ACTIVE[mac] = jid
    try:
        task = asyncio.create_task(
            _net_run_job(jid, mac, tm, asset.strip(), int(fps), int(seconds))
        )
        _TASKS[mac] = task
        _BG_TASKS.add(task)
        task.add_done_callback(_BG_TASKS.discard)
        await asyncio.sleep(1.2)          # 让"解析片源/设备就绪"的失败尽快反馈
        job = _JOBS.get(jid) or {}
        if job.get("state") == "error":
            return "网络播放失败：%s" % job.get("error")
    except Exception as e:  # noqa: BLE001
        logger.warning("[video_player] 网络播放异常: %s", e, exc_info=True)
        return "网络播放失败：%s" % e
    return "已开始网络播放 %s：按 %dfps 边下边播，不占 SD 卡（弱网会自动跳帧保音频）" % (
        asset, max(NET_FPS_MIN, min(int(fps), NET_FPS_MAX)))


# ────────────────────────── 插件前端 API ──────────────────────────

async def _api_play(mac: str = "", url: str = "", seconds: int = DEFAULT_SECONDS,
                    fps: int = DEFAULT_FPS, narration: str = "",
                    asset: str = "", bench: int = 0, direct: int = 1,
                    stream: int = 0) -> dict:
    """创建播放任务并立即返回 job_id，真正工作放后台。

    不能在这里同步等 30~60 秒：经 Caddy/浏览器时容易被长连接超时掐成
    "Failed to fetch"，用户看不到任何细节；而且等待期间很容易重复点击，
    第二次请求会把第一次的 sd_write 回执顶掉。
    """
    tm = _tm_for_mac(mac)
    if tm is None:
        return {"ok": False, "message": "设备未连接"}
    busy = _active_job(mac)
    if busy:
        job = _JOBS.get(busy) or {}
        return {"ok": False, "message": "设备上已有播放任务在进行（%s：%s），请等它结束或点停止"
                                       % (busy, job.get("step") or "准备中")}

    jid = _new_job(mac)
    _ACTIVE[mac] = jid
    task = asyncio.create_task(
        _run_job(jid, mac, tm, asset.strip(), (url or "").strip(), fps, seconds, narration,
                 bench=bench, direct=direct, stream=stream)
    )
    _TASKS[mac] = task
    _BG_TASKS.add(task)
    task.add_done_callback(_BG_TASKS.discard)
    return {"ok": True, "message": "任务已创建", "data": {"job_id": jid}}


def _api_progress(job_id: str = "") -> dict:
    """查任务进度。任务记录只在内存里，容器一重启就没了。

    重启后页面手里的 job_id 查不到，这里回一个"已结束"的合成记录，让前端
    立刻收尾，而不是一直转圈等一个永远不会出现的状态。
    """
    job = _JOBS.get(job_id)
    if not job:
        return {"ok": True, "data": {
            "id": job_id, "state": "done", "step": "已结束（服务端重启，任务记录已失效）",
            "steps": [], "started": 0, "finished": time.time(),
            "result": {"mode": "unknown", "note": "服务端重启，任务记录已失效"},
            "error": None,
        }}
    return {"ok": True, "data": job}


async def _api_stop(mac: str = "") -> dict:
    """停止播放：先取消后台任务（上传/推流中也能停），再让固件停画面。

    设备离线时不能报"停止失败"——本地任务已经取消了，用户要的是"别再推了"，
    所以按"设备已离线，任务已取消"返回 ok。
    """
    task = _TASKS.get(mac)
    had_task = task is not None and not task.done()
    if task is not None and not task.done():
        task.cancel()
        _TASKS.pop(mac, None)
    jid = _ACTIVE.pop(mac, None)
    if jid:
        job = _JOBS.get(jid)
        if job is not None and job.get("state") == "running":
            job["state"] = "cancelled"
            job["step"] = "已取消"
            job["error"] = "用户取消"
            job["finished"] = time.time()
    tm = _tm_for_mac(mac)
    if tm is None or getattr(tm, "channel", None) is None:
        return {"ok": True,
                "message": "设备已离线，任务已取消" if had_task else "设备已离线（没有正在跑的任务）"}
    err1 = await send_device_command(tm, "stop_lua")
    err2 = await send_device_command(tm, "video_stop")
    err = err1 or err2
    return {"ok": not err, "message": err or "已发送停止指令"}


async def _api_start(mac: str = "") -> dict:
    """不重新生成/下载，直接播设备上已有的 current.vvp（联调/重播用）。"""
    if _active_job(mac):
        return {"ok": False, "message": "播放任务进行中，请稍候"}
    tm = _tm_for_mac(mac)
    if tm is None:
        return {"ok": False, "message": "设备未连接"}
    try:
        await _start_game(tm)
        return {"ok": True, "message": "已开始播放"}
    except VideoError as e:
        return {"ok": False, "message": str(e)}


async def _api_net(mac: str = "", asset: str = "", fps: int = NET_FPS_DEFAULT,
                   seconds: int = 0) -> dict:
    """网络边下边播：不写 SD，服务端把 ebook/ 里的片源按帧实时推给设备。

    和 play 的区别：play 要先把整包分块写进 SD（现场 3~6KB/s，几十秒起步），
    这里点开就出画面；代价是播放期间必须保持连接，弱网靠跳帧兜底。
    """
    if not (asset or "").strip():
        return {"ok": False, "message": "请填写片源名（网络播放只认服务端 ebook/ 里的片源）"}
    tm = _tm_for_mac(mac)
    if tm is None:
        return {"ok": False, "message": "设备未连接"}
    if getattr(tm, "channel", None) is None:
        return {"ok": False, "message": "设备 WebSocket 通道不可用"}
    busy = _active_job(mac)
    if busy:
        job = _JOBS.get(busy) or {}
        return {"ok": False, "message": "设备上已有任务在进行（%s：%s），请先停止"
                                       % (busy, job.get("step") or "准备中")}

    jid = _new_job(mac)
    _ACTIVE[mac] = jid
    _job_log(jid, "创建网络播放任务")
    task = asyncio.create_task(
        _net_run_job(jid, mac, tm, asset.strip(), int(fps), int(seconds))
    )
    _TASKS[mac] = task
    _BG_TASKS.add(task)
    task.add_done_callback(_BG_TASKS.discard)
    return {"ok": True, "message": "网络播放已开始", "data": {"job_id": jid, "mode": "net"}}


async def _api_live(mac: str = "", url: str = "", fps: int | None = None,
                    quality: int | None = None, proxy: str = "",
                    seconds: int = 0, file: str = "",
                    size: int | str | None = None, preset: str = "",
                    budget_kb: int = 0) -> dict:
    """通用「视频链接」：ffmpeg 拉流 → 按设备屏幕比例编码的 MJPEG 帧 + 16k MP3 → WS 推给设备。

    不分格式：m3u8/HLS、HTTP MP4、FLV、RTSP 都走同一条路径；有总时长的按点播
    收尾，没有的（直播）一直推到用户点停止。proxy 留空则取环境变量。
    也接受 ebook/ 里的本地片源名（`.avi` 等）：MJPEG 片源整段 copy、不重编码。

    参数优先级：`file`（本地片源）优先于 `url`（链接）。页面上的「播放本地视频
    文件」只会填 file，「直播 / 播视频链接」只会填 url——两边互不借用对方的值，
    免得下拉选了 xyy.avi、链接框还留着上次的 m3u8，结果去拉了直播。
    """
    src = (file or "").strip()
    if src:
        url = src
    else:
        url = (url or "").strip()
    if not url:
        return {"ok": False, "message": "请填写视频链接或 ebook/ 里的片源名"}
    if not url.lower().startswith(LIVE_URL_SCHEMES):
        # 不是 URL：按 ebook/ 里的文件名处理（只认文件名，挡掉 ../ 穿越）
        cand = MEDIA_DIR / Path(url).name
        if not cand.is_file():
            return {"ok": False, "message": "只支持 http(s) 的 m3u8/mp4/flv、rtsp/rtmp 地址，"
                                            "或 ebook/ 里已有的片源文件（如 avi_demo.avi）"}
        if cand.suffix.lower() not in (".avi", ".mp4", ".mkv", ".flv", ".mov", ".ts"):
            return {"ok": False, "message": "ebook/ 里只接受视频文件（.avi/.mp4/.mkv/.flv/.mov/.ts）"}
        url = str(cand)
    try:
        _ffmpeg_bin()
    except VideoError as e:
        return {"ok": False, "message": str(e)}
    tm = _tm_for_mac(mac)
    if tm is None:
        return {"ok": False, "message": "设备未连接"}
    if getattr(tm, "channel", None) is None:
        return {"ok": False, "message": "设备 WebSocket 通道不可用"}
    busy = _active_job(mac)
    if busy:
        job = _JOBS.get(busy) or {}
        return {"ok": False, "message": "设备上已有任务在进行（%s：%s），请先停止"
                                       % (busy, job.get("step") or "准备中")}
    proxy = (proxy or "").strip() or os.environ.get(LIVE_PROXY_ENV, "").strip()
    # 画质预设：只给页面上**没填**的项兜底（缺省 = None）。三个框都填了就以页面为准，
    # 预设绝不覆盖用户显式选的尺寸——否则页面选"设备屏幕原生"也会被改成预设的档位。
    preset = (preset or "").strip().lower()
    cfg = LIVE_PRESETS.get(preset) or {}
    if size is None:
        size = cfg.get("size", LIVE_DEFAULT_SIZE)
    size = _parse_live_size(size)
    if fps is None:
        fps = cfg.get("fps", LIVE_DEFAULT_FPS)
    if quality is None:
        quality = cfg.get("quality", LIVE_JPEG_Q)
    budget_bps = int(cfg["budget_kb"]) * 1024 if cfg else LIVE_BYTE_BUDGET_BPS
    if int(budget_kb or 0) > 0:
        # 现场调参口子：只用于"抬预算找链路天花板"这类压测，前端不填。
        budget_bps = int(budget_kb) * 1024
    # 先探一下源：连不上/被地区限制直接回明确原因，别让用户等一个"已开始"再
    # 在后台失败；本地文件也走这条路（损坏/编码不支持同样能提前拦下）。
    # 注意：HLS 要读到第一个分片才知道流结构，8 秒分片的源十几秒很常见——探测
    # "超时"不等于源坏了，照常往下推（推不起来后台会再报真因），只有明确的
    # 连接/HTTP 错误才在这里拦。
    info = await asyncio.to_thread(_probe_stream, url, proxy, 18.0)
    if not info.get("ok") and "探测超时" not in (info.get("err") or ""):
        return {"ok": False, "message": _pull_error_message(info.get("err", ""), url)}

    jid = _new_job(mac)
    _ACTIVE[mac] = jid
    scr_w, scr_h = _device_screen(tm)
    enc_w, enc_h = _fit_encode_size(scr_w, scr_h, size)
    _job_log(jid, "创建视频链接任务（设备 %dx%d，编码 %dx%d，分辨率档 %s%s）" % (
        scr_w, scr_h, enc_w, enc_h,
        "设备原生" if size == LIVE_SIZE_NATIVE else str(size),
        "，%s" % preset if cfg else ""))
    task = asyncio.create_task(
        _live_run_job(jid, mac, tm, url, int(fps), int(quality), proxy, int(seconds),
                      int(size), int(budget_bps))
    )
    _TASKS[mac] = task
    _BG_TASKS.add(task)
    task.add_done_callback(_BG_TASKS.discard)
    return {"ok": True, "message": "视频链接推流已开始",
            "data": {"job_id": jid, "mode": "live"}}


def _vvp_dims(name: str) -> tuple[str, int, int]:
    """<base>@<W>x<H>.vvp → (base, W, H)；没有 @ 后缀的老片源按 240x240。

    页面要标"这条会不会铺满"，只能从文件名拿分辨率（vvp 帧尺寸与文件名一致，
    转换工具就是这么命名的）。
    """
    stem = name[:-4] if name.lower().endswith(".vvp") else name
    m = re.search(r"@(\d+)x(\d+)$", stem)
    if m:
        return stem[:m.start()], int(m.group(1)), int(m.group(2))
    return stem, FRAME_W, FRAME_H


_VIDEO_DIMS_CACHE: dict[str, tuple[float, int, int]] = {}


def _video_dims(path: Path) -> tuple[int, int]:
    """ffprobe 读片源宽高（只读文件头），按 mtime 缓存。

    AVI/MP4 文件名里没有尺寸，不 probe 就没法在列表上标"方形母版会留边"。
    ffprobe 不可用或读取失败时返回 (0,0)，页面显示"未知"。
    """
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return 0, 0
    key = str(path)
    hit = _VIDEO_DIMS_CACHE.get(key)
    if hit and hit[0] == mtime:
        return hit[1], hit[2]
    w = h = 0
    try:
        ffprobe = _ffprobe_bin(_ffmpeg_bin())
        out = subprocess.run(
            [ffprobe, "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height", "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=10).stdout.strip()
        first = out.splitlines()[0] if out else ""
        parts = [p for p in first.split(",") if p.strip()]
        if len(parts) >= 2:
            w, h = int(parts[0]), int(parts[1])
    except Exception:  # noqa: BLE001 - probe 失败只影响列表标注，不影响播放
        w = h = 0
    _VIDEO_DIMS_CACHE[key] = (mtime, w, h)
    return w, h


def _bundle_entry(p: Path) -> dict:
    """.vvp 列表项：带 base/宽高，页面据此标「适配本机 / 会留边」。"""
    base, w, h = _vvp_dims(p.name)
    return {"name": p.name, "size_kb": p.stat().st_size // 1024,
            "mtime": int(p.stat().st_mtime), "base": base, "width": w, "height": h}


def _avi_entry(p: Path) -> dict:
    """.avi/.mp4 列表项：真实宽高（ffprobe），读不到给 0。"""
    w, h = _video_dims(p)
    return {"name": p.name, "size_mb": round(p.stat().st_size / 1024 / 1024, 1),
            "mtime": int(p.stat().st_mtime), "width": w, "height": h}


def _api_status(mac: str = "") -> dict:
    _ensure_media_dir()
    tm = _tm_for_mac(mac)
    screen_w, screen_h = _device_screen(tm)
    info = _device_info(tm)
    files = sorted(MEDIA_DIR.glob("*.vvp"), key=lambda p: p.stat().st_mtime, reverse=True)
    # ebook/ 里的原始视频（AVI 等）：不用先转 .vvp，ffmpeg 直接解出来推流
    avis = sorted((p for p in MEDIA_DIR.iterdir()
                   if p.is_file() and p.suffix.lower() in (".avi", ".mp4", ".mkv", ".flv", ".mov")),
                  key=lambda p: p.stat().st_mtime, reverse=True)
    return {
        "online": tm is not None,
        # 设备屏幕尺寸：设备握手上报值优先，没上报按 240x240（reported=false）
        "screen": {
            "w": screen_w, "h": screen_h,
            "reported": bool(info.get("display_w")),
            "board": info.get("display") or "",
        },
        "bundles": [_bundle_entry(p) for p in files[:KEEP_BUNDLES]],
        "titles": [{"title": t, "file": f} for _k, t, f in _load_titles()],
        "avi": [_avi_entry(p) for p in avis[:KEEP_BUNDLES]],
        "fps_limit": MAX_FPS,
    }


# ────────────────────────── 本地 AVI（设备 SD 卡上的 .avi） ──────────────────────────
# 固件 video_play_avi 是独立指令：只认 /sdcard/ 下现成的 .avi（MJPEG + 16kHz
# 单声道 16bit PCM），从卡上边读边解、直推屏，不联网、不转码、不占服务端。
# 插件这边只做三件事：列卡上的 .avi、下发播放、中断播放。
#
# 「停止」没有独立指令（固件只给了 B 键）：但 cmd_video_play_avi 起播新片前会
# 先收掉旧任务（s_avi_stop，最多等 5 秒）。所以停 AVI 的办法是让它去播一个不
# 存在的文件——旧播放被正常收尾，新任务在 open 失败后立刻退出，屏幕和音频都按
# 正常路径恢复。回执里的"打不开文件"就是停成功。
AVI_SUFFIX = ".avi"
AVI_STOP_PATH = DEVICE_DIR + "/__stop__.avi"
AVI_SEND_TIMEOUT_S = 12.0
AVI_WATCH_S = 2.0     # 起播后再守一小段，接住"编码不支持"这类立刻失败


def _fmt_size(size: int) -> str:
    size = int(size or 0)
    if size >= 1024 * 1024:
        return "%.1fMB" % (size / 1024 / 1024)
    return "%dKB" % max(1, round(size / 1024))


def _avi_items(sizes: dict[str, int]) -> list[dict]:
    """SD 目录清单里的 .avi（按名字排序）。"""
    items = [{"name": n, "size": int(s or 0), "path": "%s/%s" % (DEVICE_DIR, n)}
             for n, s in sizes.items() if n.lower().endswith(AVI_SUFFIX)]
    return sorted(items, key=lambda it: it["name"].lower())


async def _avi_device_items(tm) -> list[dict]:
    sizes = await _sd_file_sizes(tm, DEVICE_DIR)
    return _avi_items(sizes)


def _avi_device_path(path: str = "", name: str = "") -> str:
    """把前端/语音给的名字收敛成设备上的路径（只认文件名，挡路径穿越）。"""
    raw = (path or name or "").strip().replace("\\", "/")
    fname = raw.rsplit("/", 1)[-1]
    if not fname.lower().endswith(AVI_SUFFIX) or len(fname) <= len(AVI_SUFFIX):
        return ""
    return "%s/%s" % (DEVICE_DIR, fname)


def _avi_error(text: str) -> str:
    """设备回执是否失败：固件失败时回一条裸中文（"AVI 播放错误：…"）。"""
    t = (text or "").strip()
    if t and ("错误" in t or t.startswith("video_play_avi=error")):
        return t
    return ""


async def _avi_send(tm, payload: str, timeout: float = AVI_SEND_TIMEOUT_S,
                    attempts: int = 2) -> str:
    """下发 video_play_avi 并取回执。

    回执有两种：`video_play_avi=started/done/stat:…` 和裸中文报错。设备所有
    回执共用同一个槽位，拿到别的指令的旧回执就重发一次。
    """
    text = ""
    for _ in range(max(1, attempts)):
        result, status, _detail = await request_device_result(
            tm, "video_play_avi", "_pending_device_state_future",
            timeout=timeout, data=payload,
        )
        text = str(result or "")
        if status != "ok":
            return ""
        if text.startswith("video_play_avi=") or _avi_error(text):
            return text
        await asyncio.sleep(0.3)
    return text


async def _avi_watch(tm, seconds: float = AVI_WATCH_S) -> str:
    """占住设备回执槽位，接住起播后的第一条 AVI 回执（立刻报错 / 已播完）。

    回执只投给当前槽位（见 ws_session/messages.py），槽位空着就丢。这里不额外
    下发指令，只等；槽位正被别的指令占着就直接放弃，不抢别人的回执。
    """
    loop = asyncio.get_running_loop()
    current = getattr(tm, "_pending_device_state_future", None)
    if current is not None and not current.done():
        return ""
    future = loop.create_future()
    tm._pending_device_state_future = future
    try:
        return str(await asyncio.wait_for(future, timeout=seconds) or "")
    except asyncio.TimeoutError:
        return ""
    except Exception:  # noqa: BLE001  被新指令顶掉的 stale future
        return ""
    finally:
        if getattr(tm, "_pending_device_state_future", None) is future:
            tm._pending_device_state_future = None


async def _avi_play(tm, path: str) -> dict:
    """让固件播 SD 卡上的 AVI，返回 {ok, message, path}。

    先停掉 .vvp / 网络推流：AVI 指令自己也会拒绝"已有视频在播放"，但那样只能
    报错，不如替用户停掉再播。起播后再守 2 秒，把"编码不支持"这类立刻失败直接
    带回来（固件失败时只回一条裸中文，不守就永远看不到）。
    """
    await send_device_command(tm, "stop_lua")
    # video_stop 的回执会落到同一个槽位，先吃掉，别和 AVI 的回执抢
    await _device_request(tm, "video_stop", "", "video_stop=", timeout=3.0, attempts=1)
    await asyncio.sleep(0.2)

    reply = await _avi_send(tm, json.dumps({"path": path}, ensure_ascii=False))
    err = _avi_error(reply)
    if err:
        return {"ok": False, "message": err, "path": path}
    if not reply:
        return {"ok": False, "message": "设备没有回执：需要支持 video_play_avi 的新固件",
                "path": path}
    if not reply.startswith("video_play_avi="):
        return {"ok": False, "message": "设备回执异常：%s" % reply[:80], "path": path}

    follow = await _avi_watch(tm)
    err = _avi_error(follow)
    if err:
        return {"ok": False, "message": err, "path": path}
    if follow.startswith("video_play_avi=done"):
        return {"ok": True, "message": "已播完：%s" % follow[len("video_play_avi="):],
                "path": path, "done": True}
    return {"ok": True, "message": "正在播放", "path": path}


async def _avi_break(tm) -> str:
    """中断正在播的 AVI（见本节注释）。返回给人看的说明。"""
    reply = await _avi_send(tm, json.dumps({"path": AVI_STOP_PATH}, ensure_ascii=False),
                            timeout=10.0, attempts=1)
    if _avi_error(reply):
        return "已停止"
    if reply.startswith("video_play_avi="):
        # 这个"起播"是假的：__stop__.avi 打不开，任务马上回一条中文错误。
        # 顺手吃掉，别让它抢下一条指令（比如页面紧接着的刷新列表）的回执。
        await _avi_watch(tm, 1.0)
        return "已中断播放"
    return "已发送停止指令"


def _pick_avi(items: list[dict], name: str) -> tuple[dict, str]:
    """按用户说的名字挑一部 AVI：(item, 错误说明)。

    顺序：文件名 > 中文片源别名（ebook/titles.json，如"喜羊羊"→xyy）> 互相包含。
    名字留空时只有一部才播，多部就让用户选。
    """
    raw = (name or "").strip()
    if not raw:
        if len(items) == 1:
            return items[0], ""
        return {}, "设备上有 %d 部 AVI：%s。要播哪一部？" % (
            len(items), "、".join(it["name"] for it in items[:8]))

    by_name = {it["name"].lower(): it for it in items}
    by_stem = {_norm_title(Path(it["name"]).stem): it for it in items}
    fname = raw.replace("\\", "/").rsplit("/", 1)[-1].lower()
    if fname in by_name:
        return by_name[fname], ""
    if fname + AVI_SUFFIX in by_name:
        return by_name[fname + AVI_SUFFIX], ""

    key = _norm_title(fname)
    if key in by_stem:
        return by_stem[key], ""
    # 中文片名 → titles.json 别名（"喜羊羊" → xyy），再拿短名对卡上的文件名
    try:
        base, _title = _resolve_asset(raw)
    except VideoError:
        base = ""
    if base:
        stem = _norm_title(Path(base).stem)
        if stem in by_stem:
            return by_stem[stem], ""

    hits = [it for it in items
            if key and (key in _norm_title(Path(it["name"]).stem)
                        or _norm_title(Path(it["name"]).stem) in key)]
    if len(hits) == 1:
        return hits[0], ""
    if len(hits) > 1:
        return {}, "「%s」对应多部 AVI：%s。要播哪一部？" % (
            raw, "、".join(it["name"] for it in hits[:8]))
    return {}, "设备 SD 卡上没有「%s」。现有：%s" % (
        raw, "、".join(it["name"] for it in items[:8]))


async def _api_avi_list(mac: str = "") -> dict:
    """列设备 SD 卡 /sdcard/video 下现成的 .avi（含字节数）。"""
    tm = _tm_for_mac(mac)
    if tm is None:
        return {"ok": False, "message": "设备未连接"}
    try:
        items = await _avi_device_items(tm)
    except Exception as e:  # noqa: BLE001
        logger.warning("[video_player] 读取设备 AVI 目录失败: %s", e, exc_info=True)
        return {"ok": False, "message": "读取设备目录失败：%s" % e}
    if not items and _active_job(mac):
        return {"ok": False, "message": "设备正在播放，SD 列表暂时读不到，先停止再刷新"}
    return {"ok": True, "data": {"dir": DEVICE_DIR, "items": items}}


async def _api_sd_files(mac: str = "", dir: str = "") -> dict:
    """列设备 SD 卡 /sdcard/video 下的文件（.vvp 等片源），页面第 4 张卡用。

    走固件 sd_list（C 指令，不依赖 Lua VM）；只回文件名和字节数，不读内容。
    """
    tm = _tm_for_mac(mac)
    if tm is None:
        return {"ok": False, "message": "设备未连接"}
    target = (dir or "").strip() or DEVICE_DIR
    if not target.startswith("/sdcard/"):
        return {"ok": False, "message": "只支持 /sdcard/ 下的目录"}
    text = await _device_request(tm, "sd_list", target, "sd_list=", timeout=10.0)
    if not text:
        if _active_job(mac):
            return {"ok": False, "message": "设备正在播放，SD 列表暂时读不到，先停止再刷新"}
        return {"ok": False, "message": "设备没有回 SD 目录列表（可能不在桌面/正忙）"}
    items = []
    for part in text.split(";"):
        if not part.startswith("item="):
            continue
        fields = part[5:].split("|")
        if len(fields) < 3 or fields[1] != "file":
            continue
        try:
            size = int(fields[2])
        except ValueError:
            continue
        items.append({"name": fields[0], "size": size})
    return {"ok": True, "data": {"dir": target, "items": items}}


async def _api_avi_play(mac: str = "", path: str = "", name: str = "") -> dict:
    """点一下播设备卡上的 .avi（不写 SD、不推流）。"""
    tm = _tm_for_mac(mac)
    if tm is None:
        return {"ok": False, "message": "设备未连接"}
    target = _avi_device_path(path, name)
    if not target:
        return {"ok": False, "message": "只支持 %s 下的 .avi 文件" % DEVICE_DIR}
    busy = _active_job(mac)
    if busy:
        job = _JOBS.get(busy) or {}
        return {"ok": False, "message": "设备上已有播放任务在进行（%s），请先停止"
                                       % (job.get("step") or "准备中")}
    async with _device_lock(mac):
        return await _avi_play(tm, target)


async def _api_avi_stop(mac: str = "") -> dict:
    """停 AVI（顺带把 .vvp / 网络推流也停掉，一个按钮管全部）。"""
    tm = _tm_for_mac(mac)
    if tm is None:
        return {"ok": False, "message": "设备未连接"}
    await send_device_command(tm, "stop_lua")
    await _device_request(tm, "video_stop", "", "video_stop=", timeout=3.0, attempts=1)
    return {"ok": True, "message": await _avi_break(tm)}


# ────────────────────────── 设备 SD 传输测速（诊断用） ──────────────────────────
# 只给联调/诊断用，不参与正常播放流程；只写 /sdcard/video/bench*.bin，不碰
# bxc 之类正在用的片源。目的是量化"把大文件弄进 SD"到底卡在哪一段。

async def _api_bench(mac: str = "", kind: str = "list", url: str = "",
                     path: str = "/sdcard/video/bench.bin",
                     chunk: int = 3000, chunks: int = 30, ack: int = 1,
                     rate_kb: int = 64, seconds: int = 10, frame: int = 8192,
                     freeze_ui: int = 1, ps: int = 0) -> dict:
    """设备 SD 传输测速。

    kind=list      sd_list 往返耗时（固定往返开销）
    kind=download  sd_download 拉 url 落到 path，等设备回执，算实际 KB/s
    kind=write     sd_write 连写 chunks 块：ack=1 逐块等回执，ack=0 连发不等回执
    kind=wsdown    纯下行吞吐：固件只数字节（不写 SD/不解码），按 rate_kb 推 seconds 秒
    """
    tm = _tm_for_mac(mac)
    if tm is None:
        return {"ok": False, "message": "设备未连接"}

    if kind == "list":
        rtts = []
        text = ""
        for _ in range(5):
            t0 = time.perf_counter()
            text = await _device_request(tm, "sd_list", "/sdcard/video", "sd_list=", timeout=10.0)
            rtts.append(round((time.perf_counter() - t0) * 1000))
        return {"ok": True, "data": {"kind": "list", "rtt_ms": rtts, "reply": text}}

    if kind == "download":
        if not url:
            return {"ok": False, "message": "缺少 url"}
        t0 = time.perf_counter()
        result, status, detail = await request_device_result(
            tm, "sd_download", "_pending_device_state_future", timeout=600.0,
            data=json.dumps({"url": url, "path": path}),
        )
        elapsed = time.perf_counter() - t0
        text = str(result or "")
        size = 0
        if "bytes=" in text:
            try:
                size = int(text.rsplit("bytes=", 1)[1])
            except ValueError:
                size = 0
        return {"ok": text.startswith("sd_download=ok"), "data": {
            "kind": "download", "url": url, "reply": text, "status": status,
            "detail": detail, "bytes": size, "seconds": round(elapsed, 2),
            "kb_s": round(size / 1024 / elapsed, 1) if elapsed > 0 and size else 0,
        }}

    if kind == "write":
        chunk = max(256, min(int(chunk), 3900))
        chunks = max(1, min(int(chunks), 400))
        block = "A" * chunk
        t0 = time.perf_counter()
        slowest = fastest = 0.0
        if ack:
            fastest = 1e9
            for i in range(chunks):
                tb = time.perf_counter()
                payload = json.dumps({"path": path, "content": block, "append": i > 0},
                                     ensure_ascii=False)
                result, status, detail = await request_device_result(
                    tm, "sd_write", "_pending_device_state_future", timeout=30.0, data=payload,
                )
                dt = time.perf_counter() - tb
                slowest = max(slowest, dt)
                fastest = min(fastest, dt)
                if status != "ok" or not str(result or "").startswith("sd_write=ok"):
                    return {"ok": False, "message": "第 %d 块失败: %s %s %s" % (
                        i + 1, status, detail, result)}
        else:
            for i in range(chunks):
                payload = json.dumps({"path": path, "content": block, "append": i > 0},
                                     ensure_ascii=False)
                await send_device_command(tm, "sd_write", payload)
            # 连发不等于写完：轮询 sd_list 直到文件大小追平，才算真正落盘
            expect = chunk * chunks
            for _ in range(240):
                await asyncio.sleep(0.5)
                sizes = await _sd_file_sizes(tm, "/sdcard/video")
                if sizes.get(Path(path).name, -1) >= expect:
                    break
        elapsed = time.perf_counter() - t0
        sent = chunk * chunks
        data = {"kind": "write", "ack": bool(ack), "chunk": chunk, "chunks": chunks,
                "bytes": sent, "seconds": round(elapsed, 2),
                "kb_s": round(sent / 1024 / elapsed, 1) if elapsed > 0 else 0}
        if ack:
            data["slowest_ms"] = round(slowest * 1000)
            data["fastest_ms"] = round(fastest * 1000)
        return {"ok": True, "data": data}

    if kind == "wsdown":
        # 纯下行：固件端只累加收到的二进制字节数，不落 SD、不解码、不出声。
        # 这是回答"能不能不走 SD 直接边下边播"的关键数据——先前测出来的
        # 3~6KB/s 其实是 SD 写入的天花板，跟网络能力无关。
        channel = getattr(tm, "channel", None)
        if channel is None:
            return {"ok": False, "message": "设备未连接"}
        seconds = max(3, min(int(seconds), 30))
        rate_kb = max(8, min(int(rate_kb), 512))
        frame = max(1024, min(int(frame), 16384))
        payload = bytes(frame)

        waiter = asyncio.create_task(request_device_result(
            tm, "net_bench", "_pending_device_state_future",
            timeout=float(seconds) + 25.0,
            data=json.dumps({"secs": seconds, "freeze_ui": int(freeze_ui), "ps": int(ps)}),
        ))
        await asyncio.sleep(0.4)  # 让 net_bench 指令先落地，再开始灌数据
        interval = frame / (rate_kb * 1024.0)
        t0 = time.perf_counter()
        sent = 0
        stalls = 0
        max_stall = 0.0
        nxt = 0.0
        while time.perf_counter() - t0 < seconds:
            tb = time.perf_counter()
            try:
                await channel.send_bytes(payload)
            except Exception as e:  # noqa: BLE001
                waiter.cancel()
                return {"ok": False, "message": "推流中断：%s" % e}
            dt = time.perf_counter() - tb
            if dt > max(interval, 0.05):
                stalls += 1
                max_stall = max(max_stall, dt)
            sent += frame
            nxt += interval
            wait = nxt - (time.perf_counter() - t0)
            if wait > 0:
                await asyncio.sleep(wait)
        push_s = time.perf_counter() - t0

        result, status, detail = await waiter
        text = str(result or "")
        dev = {}
        for part in text.split(";"):
            if "=" in part:
                k, v = part.split("=", 1)
                dev[k.strip()] = v.strip()
        dev_bytes = int(dev.get("bytes", 0) or 0)
        dev_ms = int(dev.get("ms", 0) or 0)
        return {"ok": text.startswith("net_bench=ok"), "data": {
            "kind": "wsdown", "rate_kb": rate_kb, "seconds": seconds, "frame": frame,
            "freeze_ui": int(freeze_ui),
            "reply": text, "status": status, "detail": detail,
            "device_bytes": dev_bytes, "device_frames": int(dev.get("frames", 0) or 0),
            "device_ms": dev_ms, "device_kb_s": round(dev_bytes / 1024 / (dev_ms / 1000.0), 1) if dev_ms else 0,
            "server_sent_bytes": sent, "server_push_s": round(push_s, 2),
            "server_kb_s": round(sent / 1024 / push_s, 1) if push_s > 0 else 0,
            "stalls": stalls, "max_stall_ms": round(max_stall * 1000),
        }}

    if kind == "netinfo":
        # WiFi 链路实况：省电模式/RSSI/信道/PHY 支持/堆余量，用来判断瓶颈在网络还是设备
        result, status, detail = await request_device_result(
            tm, "net_info", "_pending_device_state_future", timeout=10.0,
        )
        text = str(result or "")
        dev = {}
        for part in text.split(";"):
            if "=" in part:
                k, v = part.split("=", 1)
                dev[k.strip()] = v.strip()
        return {"ok": text.startswith("net_info=ok"), "data": {
            "kind": "netinfo", "reply": text, "status": status, "detail": detail, **dev,
        }}

    if kind == "httpdown":
        # HTTP 纯下载：固件读完直接丢弃，不落 SD、不解码。用来测 HTTP 下载
        # 能力本身（sd_download 的 2.5~3.6KB/s 全被写卡吃掉了）。
        if not url:
            return {"ok": False, "message": "缺少 url"}
        secs = max(3, min(int(seconds), 30))
        buf_kb = max(1, min(int(chunk) // 1024 if chunk > 1024 else 4, 16))
        t0 = time.perf_counter()
        result, status, detail = await request_device_result(
            tm, "http_bench", "_pending_device_state_future", timeout=float(secs) + 35.0,
            data=json.dumps({"url": url, "secs": secs, "buf": buf_kb * 1024}),
        )
        elapsed = time.perf_counter() - t0
        text = str(result or "")
        dev = {}
        for part in text.split(";"):
            if "=" in part:
                k, v = part.split("=", 1)
                dev[k.strip()] = v.strip()
        return {"ok": text.startswith("http_bench=ok"), "data": {
            "kind": "httpdown", "url": url, "secs": secs, "reply": text,
            "status": status, "detail": detail, "wall_s": round(elapsed, 2),
            "bytes": int(dev.get("bytes", 0) or 0),
            "ms": int(dev.get("ms", 0) or 0),
            "kb_s": int(dev.get("kb_s", 0) or 0),
            "http_status": dev.get("st", ""),
        }}

    return {"ok": False, "message": "kind 只能是 list / download / write / wsdown / httpdown"}


frontend_api = {
    "play": _api_play,
    "net": _api_net,
    "live": _api_live,
    "progress": _api_progress,
    "stop": _api_stop,
    "start": _api_start,
    "status": _api_status,
    "avi_list": _api_avi_list,
    "sd_files": _api_sd_files,
    "avi_play": _api_avi_play,
    "avi_stop": _api_avi_stop,
    "bench": _api_bench,
}
