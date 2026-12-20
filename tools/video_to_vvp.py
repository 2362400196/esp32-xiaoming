#!/usr/bin/env python3
"""把普通视频（MP4/MKV/MOV…）转成设备可播放的帧包 + 音轨（.vvp + .mp3.b64）。

设备（ESP32-S3 / WT9932S31-TINY，240x240）没有视频解码器，所谓"视频"就是
逐帧 JPEG + 一条音轨。本脚本调用本机 ffmpeg：

  1. 按目标帧率抽帧，等比缩放并补黑边到 240x240，逐帧编码成 JPEG；
  2. 每帧转成 data:image/jpeg;base64,... 一行，拼成 .vvp 文本包
     （头部 VV01 / fps=N / count=N / say=）；
  3. 音轨转成 16kHz 单声道 MP3（设备声卡固定 16k，非 16k 会被固件拒绝），
     再整文件 base64 成 .mp3.b64。

产物放 --out-dir，文件名由 --name 决定（默认取输入文件名）。
只依赖标准库 + 本机 ffmpeg，不需要装任何第三方包。

用法示例：
    python tools/video_to_vvp.py D:\\clip.mp4
    python tools/video_to_vvp.py D:\\clip.mp4 --seconds 8 --fps 5 --name demo --copy-to-plugin
    python tools/video_to_vvp.py D:\\bxc_01.mp4 --name bxc1 --title 熊出没第1集 --copy-to-plugin
    python tools/video_to_vvp.py D:\\clip.mp4 --ffmpeg D:\\ffmpeg-8.0-essentials_build\\bin\\ffmpeg.exe

多分辨率：--size 收正方形边长或 宽x高。2.8 寸板（320x240 横屏）用
    python tools/video_to_vvp.py D:\\clip.mp4 --size 320x240 --name bxc@320x240
"""
from __future__ import annotations

import argparse
import base64
import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

DEVICE_SIZE = 240          # 屏幕 240x240
MAX_FRAMES = 240           # 超过没有意义（30s x 8fps）
DEFAULT_QUALITY = 5        # ffmpeg -q:v，2 最好 / 10 最省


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


# ── 定位 ffmpeg / ffprobe ──────────────────────────────────────────────
def find_tool(name: str, explicit: str = "") -> str | None:
    """按 显式路径 → 环境变量 → PATH → 常见安装目录 的顺序找可执行文件。"""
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
        die("%s失败（exit=%d）。\n命令：\n  %s\nffmpeg 输出：\n%s" % (what, proc.returncode, shown, tail))
    return proc


def probe(ffprobe: str | None, src: str) -> tuple[float, bool, bool]:
    """返回 (时长秒, 是否有音轨, 是否探测成功)。"""
    if not ffprobe:
        return 0.0, True, False
    try:
        p = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", src],
            text=True, encoding="utf-8", errors="replace",
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30,
        )
        duration = float(p.stdout.strip())
    except Exception:  # noqa: BLE001
        duration = 0.0
    try:
        a = subprocess.run(
            [ffprobe, "-v", "error", "-select_streams", "a",
             "-show_entries", "stream=index", "-of", "csv=p=0", src],
            text=True, encoding="utf-8", errors="replace",
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30,
        )
        has_audio = any(line.strip().isdigit() for line in a.stdout.splitlines())
    except Exception:  # noqa: BLE001
        has_audio = True
    return duration, has_audio, True


def default_plugin_dir() -> Path:
    return Path(__file__).resolve().parents[1] / "esp-ai-server" / "src" / "plugins" / "video_player" / "ebook"


def register_title(plugin_dir: Path, title: str, name: str) -> Path:
    """把中文片源名写进 ebook/titles.json（服务端按它把「熊出没第1集」翻成 bxc1）。

    已有条目保留，同名标题覆盖；写成 UTF-8 明文方便人工维护。
    """
    path = plugin_dir / "titles.json"
    data: dict[str, str] = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text("utf-8"))
            if isinstance(loaded, dict):
                data = {str(k): str(v) for k, v in loaded.items()}
        except (OSError, ValueError):
            warn("现有 titles.json 解析失败，将重写：%s" % path)
    data[title] = name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def parse_size(raw: str) -> tuple[int, int]:
    """解析 --size：240 → 240x240（正方形），320x240 → 宽 320 高 240。"""
    txt = str(raw).strip().lower().replace("×", "x").replace("*", "x")
    parts = [p for p in txt.split("x") if p]
    try:
        w = int(parts[0])
        h = int(parts[1]) if len(parts) > 1 else w
    except (IndexError, ValueError):
        die("--size 只认 240 或 320x240 这种写法：%s" % raw)
    if len(parts) > 2:
        die("--size 最多两段（宽x高）：%s" % raw)
    if not (64 <= w <= 480 and 64 <= h <= 480):
        die("--size 宽高都必须在 64..480 之间：%s" % raw)
    return w, h


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="把 MP4/MKV/MOV 转成设备可播放的 .vvp 帧包 + 16kHz 单声道 .mp3.b64",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    ap.add_argument("input", help="输入视频文件")
    ap.add_argument("--fps", type=int, default=6, help="目标帧率（设备实测上限约 7）")
    ap.add_argument("--size", default=str(DEVICE_SIZE),
                    help="输出尺寸：正方形写 240，横屏写 320x240（等比缩放补黑边，不裁剪）")
    ap.add_argument("--seconds", type=float, default=0, help="只转前 N 秒（0 = 整段）")
    ap.add_argument("--start", type=float, default=0, help="从第 N 秒开始")
    ap.add_argument("--name", default="", help="输出文件名（不含扩展名），默认用输入文件名")
    ap.add_argument("--title", default="",
                    help="中文片源名（如「熊出没第1集」），写进插件 ebook/titles.json 做别名，之后说中文名就能播")
    ap.add_argument("--out-dir", default="", help="输出目录，默认 ./vvp_out")
    ap.add_argument("--narration", default="", help="旁白文本（写进 say= 行，仅 Lua 回退时使用）")
    ap.add_argument("--no-audio", action="store_true", help="不生成音轨（固件路径需要音轨，会退化成 Lua 静音播放）")
    ap.add_argument("--quality", type=int, default=DEFAULT_QUALITY, help="JPEG 质量（ffmpeg -q:v，2 最好 / 10 最省）")
    ap.add_argument("--max-frames", type=int, default=MAX_FRAMES,
                    help="帧数上限（默认 %d；固件支持 SD 流式播放后可以放整集，传更大的值）" % MAX_FRAMES)
    ap.add_argument("--ffmpeg", default="", help="ffmpeg 可执行文件或所在目录（不在 PATH 时用）")
    ap.add_argument("--copy-to-plugin", action="store_true", help="转完拷进插件 ebook 目录")
    ap.add_argument("--plugin-dir", default="", help="插件 ebook 目录，默认取仓库里的路径")
    return ap.parse_args()


def main() -> None:
    args = parse_args()

    # ── ffmpeg ────────────────────────────────────────────────────────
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
    if ffprobe:
        ok("ffprobe: %s" % ffprobe)
    else:
        warn("没找到 ffprobe，跳过时长/音轨探测")

    # ── 参数与输入 ────────────────────────────────────────────────────
    if not (1 <= args.fps <= 60):
        die("--fps 必须在 1..60 之间")
    out_w, out_h = parse_size(args.size)
    if args.fps > 40:
        warn("直推屏实测约 39fps 上限（%dx%d），--fps %d 会掉帧" % (out_w, out_h, args.fps))

    src = Path(args.input).expanduser()
    if not src.is_file():
        die("输入文件不存在：%s" % src)
    src = src.resolve()

    name = args.name or src.stem
    if any(c in name for c in '\\/:*?"<>|'):
        die('输出名不能包含路径分隔符或非法字符：%s' % name)

    out_dir = Path(args.out_dir).expanduser() if args.out_dir else Path.cwd() / "vvp_out"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_dir = out_dir.resolve()

    # ── 探测 ──────────────────────────────────────────────────────────
    duration, has_audio, probed = probe(ffprobe, str(src))
    if probed:
        step("探测媒体信息")
        ok("时长 %.2fs，音轨：%s" % (duration, "有" if has_audio else "无"))

    limit = args.seconds if args.seconds > 0 else max(0.0, duration - args.start)
    max_frames = int(limit * args.fps + 0.999) if limit > 0 else 0
    if max_frames > args.max_frames:
        warn("按 %dfps / %.1fs 会生成 %d 帧，已截到 %d 帧（--max-frames 可调）"
             % (args.fps, limit, max_frames, args.max_frames))
        max_frames = args.max_frames

    with tempfile.TemporaryDirectory(prefix="vvp_") as tmp:
        tmp_dir = Path(tmp)

        # ── 抽帧 ──────────────────────────────────────────────────────
        step("抽帧并缩放到目标尺寸")
        # 小图不放大（scale 上限用 min(iw,W)/min(ih,H)），大图等比缩；再补黑边到目标尺寸
        vf = (
            "fps=%d,scale='min(iw,%d)':'min(ih,%d)':force_original_aspect_ratio=decrease:flags=lanczos,"
            "pad=%d:%d:(ow-iw)/2:(oh-ih)/2:color=black"
        ) % (args.fps, out_w, out_h, out_w, out_h)
        frame_tpl = str(tmp_dir / "f_%05d.jpg")
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y"]
        if args.start > 0:
            cmd += ["-ss", str(args.start)]
        if args.seconds > 0:
            cmd += ["-t", str(args.seconds)]
        cmd += ["-i", str(src), "-an", "-vf", vf, "-q:v", str(args.quality)]
        if max_frames > 0:
            cmd += ["-frames:v", str(max_frames)]
        cmd += [frame_tpl]
        run_cmd(cmd, "ffmpeg 抽帧")

        frames = sorted(tmp_dir.glob("f_*.jpg"))
        if not frames:
            die("没有抽到任何帧：输入可能不是视频，或 --start/--seconds 超出了时长")
        ok("共 %d 帧" % len(frames))

        # ── 音轨 ──────────────────────────────────────────────────────
        audio_b64_path: Path | None = None
        if not args.no_audio:
            mp3_path = tmp_dir / "audio.mp3"
            if has_audio:
                step("转换音轨（16kHz 单声道 MP3）")
                a_cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y"]
                if args.start > 0:
                    a_cmd += ["-ss", str(args.start)]
                if args.seconds > 0:
                    a_cmd += ["-t", str(args.seconds)]
                a_cmd += ["-i", str(src), "-vn", "-ac", "1", "-ar", "16000",
                          "-c:a", "libmp3lame", "-b:a", "32k", str(mp3_path)]
                proc = subprocess.run(
                    a_cmd, text=True, encoding="utf-8", errors="replace",
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                )
                if proc.returncode != 0 or not mp3_path.is_file():
                    warn("音轨转换失败，改用静音轨（画面照常播，口型可能不同步）")
                    has_audio = False
            if not has_audio:
                step("生成静音音轨（16kHz 单声道）")
                dur = limit if limit > 0 else len(frames) / args.fps
                run_cmd(
                    [ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                     "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono",
                     "-t", "%.3f" % dur, "-c:a", "libmp3lame", "-b:a", "32k", str(mp3_path)],
                    "静音轨生成",
                )
            audio_b64_path = out_dir / (name + ".mp3.b64")
            mp3_bytes = mp3_path.read_bytes()
            audio_b64_path.write_text(base64.b64encode(mp3_bytes).decode("ascii"), encoding="ascii")
            ok("音轨 %d KB -> %s" % (len(mp3_bytes) // 1024, audio_b64_path.name))
        else:
            warn("按要求跳过音轨：固件 video_play 需要音轨，只能回退 Lua 静音播放")

        # ── 拼 .vvp ───────────────────────────────────────────────────
        step("生成 .vvp 帧包")
        say = " ".join(args.narration.replace("\r", " ").replace("\n", " ").split())[:120]
        vvp_path = out_dir / (name + ".vvp")
        # 逐帧写盘：整集几十 MB，先在内存里拼成 list 会把 Python 撑爆
        with vvp_path.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write("VV01\nfps=%d\ncount=%d\nsay=%s\n" % (args.fps, len(frames), say))
            for f in frames:
                fh.write("data:image/jpeg;base64,")
                fh.write(base64.b64encode(f.read_bytes()).decode("ascii"))
                fh.write("\n")
        vvp_bytes = vvp_path.stat().st_size

    # ── 结果 ──────────────────────────────────────────────────────────
    secs = len(frames) / args.fps
    out("")
    out("转换完成")
    ok("帧数      : %d（%d fps，约 %.1f 秒）" % (len(frames), args.fps, secs))
    ok("分辨率    : %dx%d，JPEG q=%d" % (out_w, out_h, args.quality))
    ok("视频包    : %s  (%d KB)" % (vvp_path, vvp_bytes // 1024))
    if audio_b64_path:
        ok("音轨      : %s" % audio_b64_path)

    plugin_dir = Path(args.plugin_dir).expanduser() if args.plugin_dir else default_plugin_dir()
    if args.copy_to_plugin:
        if not plugin_dir.is_dir():
            die("插件目录不存在：%s" % plugin_dir)
        shutil.copy2(vvp_path, plugin_dir / vvp_path.name)
        if audio_b64_path:
            shutil.copy2(audio_b64_path, plugin_dir / audio_b64_path.name)
        ok("已拷入 %s" % plugin_dir)

    if args.title.strip():
        titles_path = register_title(plugin_dir, args.title.strip(), name)
        ok("中文片源名：%s → %s（%s）" % (args.title.strip(), name, titles_path))

    total_kb = vvp_bytes // 1024
    if audio_b64_path:
        total_kb += audio_b64_path.stat().st_size // 1024

    out("")
    out("下一步：把文件放到设备 SD 卡")
    out("  1) 拷进插件片源目录（或加 --copy-to-plugin 自动做）：")
    out("       %s" % plugin_dir)
    out("  2) 同步到服务器（热更新，不重建镜像）：")
    out("       powershell -ExecutionPolicy Bypass -File esp-ai-server\\scripts\\remote_update.ps1")
    out("  3) 打开插件页，在\"片源名\"里填 %s（或中文标题），点\"播放测试片（带声音）\"：" % name)
    out("       插件会自动比对设备 SD 上的大小并分块下发（约 %d KB），" % total_kb)
    out("       然后调用固件 video_play 边放音轨边出画面。")
    if not args.title.strip():
        out("   多集片源建议加 --title \"熊出没第1集\" 登记中文名，之后直接说中文名就能播。")


if __name__ == "__main__":
    main()
