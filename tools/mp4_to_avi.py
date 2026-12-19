#!/usr/bin/env python3
"""把普通视频（MP4/MKV/MOV…）转成「电脑能播、设备也能播」的 AVI。

设备（WT9932S31-TINY / ESP32-S3 类板型，240x240）没有 H.264 解码器，
固件里的 AVI 播放器（video_play_avi）只认：

    视频：MJPEG（每一帧就是一张 JPEG）
    音频：PCM 16bit / 16000Hz / 单声道（AVI 里的 01wb 块）

所以本脚本用本机 ffmpeg 做一次重编码，产物是标准 AVI（带 idx1 索引），
Windows 播放器、VLC 直接能放，设备也能直接放，不需要再转私有格式。

用法示例：
    python tools/mp4_to_avi.py D:\\clip.mp4
    python tools/mp4_to_avi.py D:\\clip.mp4 --seconds 8 --fps 10 --name demo
    python tools/mp4_to_avi.py D:\\clip.mp4 --fps 12 --copy-to-plugin
    python tools/mp4_to_avi.py D:\\clip.mp4 --ffmpeg D:\\ffmpeg-8.0-essentials_build\\bin\\ffmpeg.exe

只依赖标准库 + 本机 ffmpeg。
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import shutil
import struct
import subprocess
import sys
from pathlib import Path

DEVICE_SIZE = 240
DEFAULT_FPS = 10
DEFAULT_QUALITY = 6


def out(msg: str = "") -> None:
    print(msg, flush=True)


def step(msg: str) -> None:
    out("==> " + msg)


def ok(msg: str) -> None:
    out("    " + msg)


def warn(msg: str) -> None:
    out("    [注意] " + msg)


def die(msg: str, code: int = 1) -> None:
    out("")
    out("[失败] " + msg)
    sys.exit(code)


def find_tool(name: str, explicit: str = "") -> str | None:
    exe = name + (".exe" if os.name == "nt" else "")
    if explicit:
        p = Path(explicit).expanduser()
        if p.is_file():
            return str(p)
        if p.is_dir() and (p / exe).is_file():
            return str(p / exe)
        return None

    env_key = "FFMPEG_PATH" if name == "ffmpeg" else "FFPROBE_PATH"
    env_val = os.environ.get(env_key, "").strip()
    if env_val:
        p = Path(env_val).expanduser()
        if p.is_file():
            return str(p)
        if p.is_dir() and (p / exe).is_file():
            return str(p / exe)

    found = shutil.which(name)
    if found:
        return found

    patterns = [
        rf"C:\ffmpeg\bin\{exe}",
        rf"D:\ffmpeg*\bin\{exe}",
        rf"C:\ProgramData\chocolatey\bin\{exe}",
        os.path.expandvars(rf"%LOCALAPPDATA%\Microsoft\WinGet\Packages\*\ffmpeg*\bin\{exe}"),
        os.path.expandvars(rf"%USERPROFILE%\scoop\apps\ffmpeg\current\bin\{exe}"),
        f"/usr/bin/{name}",
        f"/usr/local/bin/{name}",
        f"/opt/homebrew/bin/{name}",
    ]
    for pat in patterns:
        hits = sorted(glob.glob(pat))
        if hits:
            return hits[0]
    return None


def run_cmd(cmd: list[str], what: str) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        cmd, text=True, encoding="utf-8", errors="replace",
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    if proc.returncode != 0:
        shown = " ".join('"%s"' % c if " " in c else c for c in cmd)
        tail = (proc.stderr or proc.stdout or "").strip()[-2000:]
        die("%s失败（exit=%d）。\n命令：\n  %s\nffmpeg 输出：\n%s"
            % (what, proc.returncode, shown, tail))
    return proc


def probe_streams(ffprobe: str, src: str) -> list[dict]:
    p = subprocess.run(
        [ffprobe, "-v", "error", "-show_entries",
         "stream=index,codec_type,codec_name,sample_rate,channels,width,height",
         "-of", "json", src],
        text=True, encoding="utf-8", errors="replace",
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    if p.returncode != 0:
        die("ffprobe 读取媒体信息失败：%s" % (p.stderr or "").strip()[-800:])
    try:
        return json.loads(p.stdout or "{}").get("streams", [])
    except ValueError:
        return []


def first_stream(streams: list[dict], kind: str) -> dict | None:
    for s in streams:
        if s.get("codec_type") == kind:
            return s
    return None


def verify_avi(path: Path) -> tuple[int, int, bool]:
    """回读封装结构：返回 (视频块数, 音频块数, 是否带 idx1)。"""
    data = path.read_bytes()
    if len(data) < 12 or data[0:4] != b"RIFF" or data[8:12] != b"AVI ":
        die("产物不是合法的 RIFF/AVI 文件：%s" % path)

    video_blocks = audio_blocks = 0
    has_idx1 = False
    pos = 12
    riff_end = min(len(data), struct.unpack("<I", data[4:8])[0] + 8)
    while pos + 8 <= riff_end:
        cid = data[pos:pos + 4]
        size = struct.unpack("<I", data[pos + 4:pos + 8])[0]
        if cid == b"LIST" and pos + 12 <= riff_end and data[pos + 8:pos + 12] == b"movi":
            o, end = pos + 12, min(riff_end, pos + 8 + size)
            while o + 8 <= end:
                c = data[o:o + 4]
                s = struct.unpack("<I", data[o + 4:o + 8])[0]
                if c[2:4] in (b"dc", b"db"):
                    video_blocks += 1
                elif c[2:4] == b"wb":
                    audio_blocks += 1
                o += 8 + s + (s & 1)
        elif cid == b"idx1":
            has_idx1 = True
        pos += 8 + size + (size & 1)
    return video_blocks, audio_blocks, has_idx1


def default_plugin_dir() -> Path:
    return Path(__file__).resolve().parents[1] / "esp-ai-server" / "src" / "plugins" / "video_player" / "ebook"


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="把 MP4/MKV/MOV 转成设备可播放的 AVI（MJPEG + 16kHz 单声道 PCM）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    ap.add_argument("input", help="输入视频文件")
    ap.add_argument("--fps", type=int, default=DEFAULT_FPS,
                    help="目标帧率（设备直推屏实测上限约 30fps，10~15 最稳）")
    ap.add_argument("--size", type=int, default=DEVICE_SIZE, help="输出边长（正方形，自动补黑边）")
    ap.add_argument("--seconds", type=float, default=0, help="只转前 N 秒（0 = 整段）")
    ap.add_argument("--start", type=float, default=0, help="从第 N 秒开始")
    ap.add_argument("--name", default="", help="输出文件名（不含扩展名），默认用输入文件名")
    ap.add_argument("--quality", type=int, default=DEFAULT_QUALITY,
                    help="JPEG 质量（ffmpeg -q:v，2 最好 / 10 最省）")
    ap.add_argument("--out-dir", default="", help="输出目录，默认 ./avi_out")
    ap.add_argument("--ffmpeg", default="", help="ffmpeg 可执行文件或所在目录（不在 PATH 时用）")
    ap.add_argument("--copy-to-plugin", action="store_true",
                    help="转完拷进服务端 video_player 插件 ebook 目录（设备可直接 sd_download）")
    ap.add_argument("--plugin-dir", default="", help="插件 ebook 目录，默认取仓库里的路径")
    return ap.parse_args()


def main() -> None:
    args = parse_args()

    step("查找 ffmpeg")
    ffmpeg = find_tool("ffmpeg", args.ffmpeg)
    if not ffmpeg:
        die(
            "找不到 ffmpeg。三种解决办法：\n"
            "  1) 安装后重开终端：winget install Gyan.FFmpeg\n"
            '  2) 已有绿色版：--ffmpeg "D:\\ffmpeg-8.0-essentials_build\\bin\\ffmpeg.exe"\n'
            "  3) 设置环境变量 FFMPEG_PATH 指向 ffmpeg.exe 或其所在目录"
        )
    ok("ffmpeg: %s" % ffmpeg)
    ffprobe = find_tool("ffprobe", Path(ffmpeg).parent if args.ffmpeg else "")
    if not ffprobe:
        die("找不到 ffprobe（与 ffmpeg 同目录），无法校验产物编码")
    ok("ffprobe: %s" % ffprobe)

    if not (1 <= args.fps <= 60):
        die("--fps 必须在 1..60 之间")
    if not (64 <= args.size <= 480):
        die("--size 必须在 64..480 之间")
    if args.fps > 30:
        warn("设备直推屏约 30fps 上限（240x240），--fps %d 可能掉帧" % args.fps)

    src = Path(args.input).expanduser()
    if not src.is_file():
        die("输入文件不存在：%s" % src)
    src = src.resolve()

    name = args.name or src.stem
    if any(c in name for c in '\\/:*?"<>|'):
        die("输出名不能包含路径分隔符或非法字符：%s" % name)

    out_dir = Path(args.out_dir).expanduser() if args.out_dir else Path.cwd() / "avi_out"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_dir = out_dir.resolve()
    dst = out_dir / (name + ".avi")

    step("探测源文件")
    streams = probe_streams(ffprobe, str(src))
    vs = first_stream(streams, "video")
    aus = first_stream(streams, "audio")
    if not vs:
        die("源文件里没有视频轨：%s" % src)
    ok("视频: %s %sx%s" % (vs.get("codec_name"), vs.get("width"), vs.get("height")))
    ok("音频: %s" % (("%s %sHz %sch" % (aus.get("codec_name"), aus.get("sample_rate"),
                                       aus.get("channels"))) if aus else "无（将补静音轨）"))

    # 小图不放大；大图等比缩小；再补黑边成正方形
    vf = ("fps=%d,scale='min(iw,%d)':'min(ih,%d)':force_original_aspect_ratio=decrease:flags=lanczos,"
          "pad=%d:%d:(ow-iw)/2:(oh-ih)/2:color=black"
          % (args.fps, args.size, args.size, args.size, args.size))

    step("重编码为 AVI（MJPEG + PCM 16k 单声道）")
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y"]
    if args.start > 0:
        cmd += ["-ss", str(args.start)]
    if args.seconds > 0:
        cmd += ["-t", str(args.seconds)]
    cmd += ["-i", str(src)]
    if not aus:
        cmd += ["-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono"]
    cmd += ["-map", "0:v:0"]
    cmd += ["-map", "0:a:0"] if aus else ["-map", "1:a:0"]
    cmd += ["-vf", vf, "-c:v", "mjpeg", "-q:v", str(args.quality), "-pix_fmt", "yuvj420p"]
    cmd += ["-c:a", "pcm_s16le", "-ar", "16000", "-ac", "1", "-shortest"]
    cmd += [str(dst)]
    run_cmd(cmd, "ffmpeg 转 AVI")

    if not dst.is_file() or dst.stat().st_size == 0:
        die("没有生成输出文件：%s" % dst)

    step("校验产物")
    vstreams = probe_streams(ffprobe, str(dst))
    v = first_stream(vstreams, "video")
    a = first_stream(vstreams, "audio")
    if not v or v.get("codec_name") != "mjpeg":
        die("产物视频编码不是 mjpeg：%s" % (v or {}))
    if not a or a.get("codec_name") != "pcm_s16le":
        die("产物音频编码不是 pcm_s16le：%s" % (a or {}))
    if int(a.get("sample_rate", 0)) != 16000 or int(a.get("channels", 0)) != 1:
        die("产物音频参数不对：%sHz %sch（需要 16000Hz 1ch）"
            % (a.get("sample_rate"), a.get("channels")))
    ok("video: mjpeg %sx%s 音频: pcm_s16le 16000Hz 1ch"
       % (v.get("width"), v.get("height")))

    blocks_v, blocks_a, has_idx1 = verify_avi(dst)
    if blocks_v == 0 or blocks_a == 0:
        die("产物里没有 %s（video=%d audio=%d）"
            % ("视频块或音频块", blocks_v, blocks_a))
    ok("块统计: %d 个视频块 / %d 个音频块 / idx1=%s"
       % (blocks_v, blocks_a, "有" if has_idx1 else "无（固件会顺序扫 movi）"))

    if v.get("width") and int(v["width"]) > DEVICE_SIZE:
        warn("视频宽度 %s > %d，设备会拒绝播放" % (v["width"], DEVICE_SIZE))
    if v.get("height") and int(v["height"]) > DEVICE_SIZE:
        warn("视频高度 %s > %d，设备会拒绝播放" % (v["height"], DEVICE_SIZE))

    size_kb = dst.stat().st_size // 1024
    out("")
    out("转换完成")
    ok("产物      : %s (%d KB)" % (dst, size_kb))
    ok("视频/音频 : MJPEG %sx%s @%dfps / PCM 16k mono" % (v.get("width"), v.get("height"), args.fps))
    ok("封装      : AVI（标准 idx1 索引，电脑播放器也能直接放）")

    plugin_dir = Path(args.plugin_dir).expanduser() if args.plugin_dir else default_plugin_dir()
    if args.copy_to_plugin:
        if not plugin_dir.is_dir():
            die("插件目录不存在：%s" % plugin_dir)
        shutil.copy2(dst, plugin_dir / dst.name)
        ok("已拷入 %s" % plugin_dir)

    out("")
    out("下一步：把 AVI 放到设备 SD 卡 /sdcard/video/")
    out("  1) 走服务端已有通路（插件 ebook 目录里的文件可被设备 HTTP 直下）：")
    if not args.copy_to_plugin:
        out("       先加 --copy-to-plugin，或手动复制到：")
        out("       %s" % plugin_dir)
    out('     下发给设备（X-API-Key 换成自己的）：')
    out('       POST /api/v1/devices/{mac}/... 或让插件把文件推到卡上；')
    out("       sd_download 的 url 可填 /api/v1/plugins/video_player/content/%s" % dst.name)
    out("  2) 播放（服务端 / 调试工具下发 instruct）：")
    out('       {"type":"instruct","command_id":"video_play_avi",')
    out('        "data":"{\\"path\\":\\"/sdcard/video/%s\\"}"}' % dst.name)
    out("     回执：video_play_avi=started / done:frames=... / error:<中文原因>")
    out("  3) 设备上按 B 键退出播放。")


if __name__ == "__main__":
    main()
