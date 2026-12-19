<#
.SYNOPSIS
    把普通视频（MP4/MKV/MOV…）转成设备可播放的帧包 + 音轨（.vvp + .mp3.b64）。

.DESCRIPTION
    设备（ESP32-S3 / WT9932S31-TINY，240x240）没有视频解码器，所谓"视频"就是
    逐帧 JPEG + 一条音轨。本脚本调用本机 ffmpeg：

      1. 按目标帧率抽帧，等比缩放并补黑边到 240x240，逐帧编码成 JPEG；
      2. 每帧转成 data:image/jpeg;base64,... 一行，拼成 .vvp 文本包
         （头部 VV01 / fps=N / count=N / say=）；
      3. 音轨转成 16kHz 单声道 MP3（设备声卡固定 16k，非 16k 会被固件拒绝），
         再整文件 base64 成 .mp3.b64。

    产物放同目录，文件名由 -Name 决定（默认取输入文件名）。

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File tools\video_to_vvp.ps1 -InputFile D:\clip.mp4

.EXAMPLE
    # 只取前 8 秒、5fps、转完顺便拷进插件 ebook 目录
    powershell -ExecutionPolicy Bypass -File tools\video_to_vvp.ps1 `
        -InputFile D:\clip.mp4 -Seconds 8 -Fps 5 -Name demo -CopyToPlugin

.EXAMPLE
    # ffmpeg 不在 PATH
    powershell -ExecutionPolicy Bypass -File tools\video_to_vvp.ps1 -InputFile D:\clip.mp4 `
        -Ffmpeg D:\ffmpeg-8.0-essentials_build\bin\ffmpeg.exe
#>
param(
    [Parameter(Mandatory = $true)]
    [string]$InputFile,

    # 目标帧率：设备实测上限约 7fps，再高只会跳帧
    [ValidateRange(1, 20)]
    [int]$Fps = 6,

    # 输出边长（屏幕是 240x240）
    [ValidateRange(64, 480)]
    [int]$Size = 240,

    # 只转前 N 秒（0 = 整段）
    [ValidateRange(0, 600)]
    [double]$Seconds = 0,

    # 从第 N 秒开始（0 = 从头）
    [ValidateRange(0, 36000)]
    [double]$Start = 0,

    # 输出文件名（不含扩展名），默认用输入文件名
    [string]$Name = "",

    # 输出目录，默认 .\vvp_out
    [string]$OutDir = "",

    # 视频里同步说的旁白（可选，写进 .vvp 的 say= 行，Lua 回退播放时才用）
    [string]$Narration = "",

    # 不生成音轨（只出 .vvp，走静音 Lua 播放）
    [switch]$NoAudio,

    # 指定 ffmpeg 可执行文件（不在 PATH 时用；ffprobe 自动在同目录找）
    [string]$Ffmpeg = "",

    # 转完顺手拷到插件 ebook 目录，配合 remote_update.ps1 同步到服务器
    [switch]$CopyToPlugin,

    # 插件 ebook 目录（默认取仓库里的路径）
    [string]$PluginDir = ""
)

$ErrorActionPreference = 'Stop'
$script:Fail = 0

function Write-Step([string]$msg) { Write-Host "==> $msg" -ForegroundColor Cyan }
function Write-Ok([string]$msg) { Write-Host "    $msg" -ForegroundColor Green }
function Write-Warn2([string]$msg) { Write-Host "    [注意] $msg" -ForegroundColor Yellow }

function Fail([string]$msg) {
    Write-Host "`n[失败] $msg" -ForegroundColor Red
    exit 1
}

# ── 定位 ffmpeg / ffprobe ───────────────────────────────────────────────
function Find-Tool([string]$name, [string]$explicit) {
    if ($explicit) {
        if (Test-Path -LiteralPath $explicit -PathType Leaf) { return (Resolve-Path -LiteralPath $explicit).Path }
        if (Test-Path -LiteralPath $explicit -PathType Container) {
            $inner = Join-Path $explicit ($name + '.exe')
            if (Test-Path -LiteralPath $inner) { return (Resolve-Path -LiteralPath $inner).Path }
        }
        return $null
    }
    $envKey = if ($name -eq 'ffmpeg') { 'FFMPEG_PATH' } else { 'FFPROBE_PATH' }
    $fromEnv = [Environment]::GetEnvironmentVariable($envKey)
    if ($fromEnv -and (Test-Path -LiteralPath $fromEnv)) {
        if (Test-Path -LiteralPath $fromEnv -PathType Container) {
            $inner = Join-Path $fromEnv ($name + '.exe')
            if (Test-Path -LiteralPath $inner) { return $inner }
        } else {
            return $fromEnv
        }
    }
    $cmd = Get-Command $name -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }

    $patterns = @(
        "C:\ffmpeg\bin\$name.exe",
        "D:\ffmpeg*\bin\$name.exe",
        "C:\ProgramData\chocolatey\bin\$name.exe",
        "$env:LOCALAPPDATA\Microsoft\WinGet\Packages\*\ffmpeg*\bin\$name.exe",
        "$env:USERPROFILE\scoop\apps\ffmpeg\current\bin\$name.exe"
    )
    foreach ($p in $patterns) {
        $hit = Get-ChildItem -Path $p -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($hit) { return $hit.FullName }
    }
    return $null
}

Write-Step '查找 ffmpeg'
$ffmpegExe = Find-Tool 'ffmpeg' $Ffmpeg
if (-not $ffmpegExe) {
    Fail @"
找不到 ffmpeg。三种解决办法：
  1) 安装后重开终端：winget install Gyan.FFmpeg
  2) 已有绿色版：加 -Ffmpeg "D:\ffmpeg-8.0-essentials_build\bin\ffmpeg.exe"
  3) 设置环境变量 FFMPEG_PATH 指向 ffmpeg.exe 所在目录或文件
"@
}
Write-Ok "ffmpeg: $ffmpegExe"
$ffprobeExplicit = ''
if ($Ffmpeg) { $ffprobeExplicit = Split-Path -Parent $ffmpegExe }
$ffprobeExe = Find-Tool 'ffprobe' $ffprobeExplicit

# ── 校验输入 ───────────────────────────────────────────────────────────
if (-not (Test-Path -LiteralPath $InputFile -PathType Leaf)) {
    Fail "输入文件不存在：$InputFile"
}
$inFull = (Resolve-Path -LiteralPath $InputFile).Path
$inBase = [System.IO.Path]::GetFileNameWithoutExtension($inFull)
if (-not $Name) { $Name = $inBase }
if ($Name -match '[\\/:*?"<>|]') { Fail "输出名不能包含路径分隔符或非法字符：$Name" }

if (-not $OutDir) { $OutDir = Join-Path (Get-Location) 'vvp_out' }
if (-not (Test-Path -LiteralPath $OutDir)) {
    New-Item -ItemType Directory -Path $OutDir -Force | Out-Null
}
$OutDir = (Resolve-Path -LiteralPath $OutDir).Path

# ── 探测时长 / 是否有音轨 ──────────────────────────────────────────────
$hasAudio = $true
$duration = 0.0
if ($ffprobeExe) {
    Write-Step '探测媒体信息'
    try {
        $duration = [double](& $ffprobeExe -v error -show_entries format=duration -of default=nw=1:nk=1 $inFull 2>$null)
        $audioStreams = & $ffprobeExe -v error -select_streams a -show_entries stream=index -of csv=p=0 $inFull 2>$null
        $hasAudio = [bool]($audioStreams -and ($audioStreams | Where-Object { $_ -match '\d' }))
    } catch {
        Write-Warn2 "ffprobe 解析失败，改用 ffmpeg 兜底"
        $hasAudio = $true
    }
    if ($duration -gt 0) { Write-Ok ("时长 {0:N2}s，音轨：{1}" -f $duration, $(if ($hasAudio) { '有' } else { '无' })) }
} else {
    Write-Warn2 '没找到 ffprobe，跳过时长/音轨探测，按"有音轨"处理'
}

$limit = if ($Seconds -gt 0) { $Seconds } else { if ($duration -gt 0) { $duration - $Start } else { 0 } }
if ($limit -le 0) { $limit = 0 }
$maxFrames = if ($limit -gt 0) { [int][Math]::Ceiling($Fps * $limit) } else { 0 }
$capFrames = 240   # 设备侧超过这个量没有意义（30s x 8fps）
if ($maxFrames -gt $capFrames) {
    Write-Warn2 "按 $Fps fps / $limit 秒会生成 $maxFrames 帧，已截到 $capFrames 帧"
    $maxFrames = $capFrames
}

# ── 抽帧 ───────────────────────────────────────────────────────────────
$tmp = Join-Path ([System.IO.Path]::GetTempPath()) ("vvp_" + [Guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $tmp -Force | Out-Null

try {
    Write-Step '抽帧并缩放到目标尺寸'
    # 小图不放大（scale 上限用 min(iw,N)），大图等比缩；再补黑边到正方形
    $vf = "fps=$Fps,scale='min(iw,$Size)':'min(ih,$Size)':force_original_aspect_ratio=decrease:flags=lanczos,pad=${Size}:${Size}:(ow-iw)/2:(oh-ih)/2:color=black"
    $framePattern = Join-Path $tmp 'f_%05d.jpg'
    $ffArgs = @('-hide_banner', '-loglevel', 'error', '-y')
    if ($Start -gt 0) { $ffArgs += @('-ss', "$Start") }
    if ($Seconds -gt 0) { $ffArgs += @('-t', "$Seconds") }
    $ffArgs += @('-i', $inFull, '-an', '-vf', $vf, '-q:v', '5')
    if ($maxFrames -gt 0) { $ffArgs += @('-frames:v', "$maxFrames") }
    $ffArgs += @($framePattern)

    & $ffmpegExe @ffArgs
    if ($LASTEXITCODE -ne 0) { Fail "ffmpeg 抽帧失败（exit=$LASTEXITCODE）。可先单独运行它看报错：`n  `"$ffmpegExe`" $($ffArgs -join ' ')" }

    $frames = @(Get-ChildItem -Path (Join-Path $tmp 'f_*.jpg') | Sort-Object Name)
    if ($frames.Count -eq 0) { Fail "没有抽到任何帧：输入可能不是视频，或 -Start/-Seconds 超出了时长" }
    Write-Ok ("共 {0} 帧" -f $frames.Count)

    # ── 音轨 ───────────────────────────────────────────────────────────
    $audioB64Path = $null
    if (-not $NoAudio) {
        $mp3Path = Join-Path $tmp 'audio.mp3'
        if ($hasAudio) {
            Write-Step '转换音轨（16kHz 单声道 MP3）'
            $aArgs = @('-hide_banner', '-loglevel', 'error', '-y')
            if ($Start -gt 0) { $aArgs += @('-ss', "$Start") }
            if ($Seconds -gt 0) { $aArgs += @('-t', "$Seconds") }
            $aArgs += @('-i', $inFull, '-vn', '-ac', '1', '-ar', '16000', '-c:a', 'libmp3lame', '-b:a', '32k', $mp3Path)
            & $ffmpegExe @aArgs
            if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $mp3Path)) {
                Write-Warn2 '音轨转换失败，改用静音轨（画面照常播，看口型会不同步）'
                $hasAudio = $false
            }
        }
        if (-not $hasAudio) {
            Write-Step '生成静音音轨（16kHz 单声道）'
            $dur = if ($limit -gt 0) { $limit } else { $frames.Count / $Fps }
            & $ffmpegExe -hide_banner -loglevel error -y -f lavfi -i "anullsrc=r=16000:cl=mono" -t "$dur" -c:a libmp3lame -b:a 32k $mp3Path
            if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $mp3Path)) { Fail '静音轨生成失败' }
        }
        $audioB64Path = Join-Path $OutDir ($Name + '.mp3.b64')
        $mp3Bytes = [System.IO.File]::ReadAllBytes($mp3Path)
        $audioB64 = [Convert]::ToBase64String($mp3Bytes)
        [System.IO.File]::WriteAllText($audioB64Path, $audioB64, [System.Text.Encoding]::ASCII)
        Write-Ok ("音轨 {0} KB -> {1}" -f [int]($mp3Bytes.Length / 1024), (Split-Path -Leaf $audioB64Path))
    } else {
        Write-Warn2 '按要求跳过音轨：固件 video_play 需要音轨，只能回退 Lua 静音播放'
    }

    # ── 拼 .vvp ────────────────────────────────────────────────────────
    Write-Step '生成 .vvp 帧包'
    $sb = New-Object System.Text.StringBuilder
    [void]$sb.AppendLine('VV01')
    [void]$sb.AppendLine("fps=$Fps")
    [void]$sb.AppendLine("count=" + $frames.Count)
    $say = ($Narration -replace '[\r\n]+', ' ').Trim()
    if ($say.Length -gt 120) { $say = $say.Substring(0, 120) }
    [void]$sb.AppendLine("say=$say")
    foreach ($f in $frames) {
        $b64 = [Convert]::ToBase64String([System.IO.File]::ReadAllBytes($f.FullName))
        [void]$sb.Append('data:image/jpeg;base64,').Append($b64).Append("`n")
    }
    $vvpPath = Join-Path $OutDir ($Name + '.vvp')
    [System.IO.File]::WriteAllText($vvpPath, $sb.ToString(), (New-Object System.Text.UTF8Encoding($false)))
    $vvpBytes = (Get-Item -LiteralPath $vvpPath).Length

    # ── 结果 ───────────────────────────────────────────────────────────
    $secs = $frames.Count / $Fps
    Write-Host ''
    Write-Host '转换完成' -ForegroundColor Green
    Write-Ok ("帧数      : {0}（{1} fps，约 {2:N1} 秒）" -f $frames.Count, $Fps, $secs)
    Write-Ok ("分辨率    : {0}x{0}，JPEG q=5" -f $Size)
    Write-Ok ("视频包    : {0}  ({1} KB)" -f $vvpPath, [int]($vvpBytes / 1024))
    if ($audioB64Path) { Write-Ok ("音轨      : {0}" -f $audioB64Path) }

    if ($CopyToPlugin) {
        if (-not $PluginDir) {
            $PluginDir = Join-Path (Split-Path -Parent $PSScriptRoot) 'esp-ai-server\src\plugins\video_player\ebook'
        }
        if (-not (Test-Path -LiteralPath $PluginDir)) { Fail "插件目录不存在：$PluginDir" }
        Copy-Item -LiteralPath $vvpPath -Destination $PluginDir -Force
        if ($audioB64Path) { Copy-Item -LiteralPath $audioB64Path -Destination $PluginDir -Force }
        Write-Ok "已拷入 $PluginDir"
    }

    Write-Host ''
    Write-Host '下一步：把文件放到设备 SD 卡' -ForegroundColor Cyan
    $pluginHint = $PluginDir
    if (-not $pluginHint) {
        $pluginHint = Join-Path (Split-Path -Parent $PSScriptRoot) 'esp-ai-server\src\plugins\video_player\ebook'
    }
    $totalKB = [int]($vvpBytes / 1024)
    if ($audioB64Path) { $totalKB += [int]((Get-Item -LiteralPath $audioB64Path).Length / 1024) }
    Write-Host @"
  1) 拷进插件片源目录（或上面加 -CopyToPlugin 已自动做）：
       $pluginHint
  2) 同步到服务器（热更新，不重建镜像）：
       powershell -ExecutionPolicy Bypass -File esp-ai-server\scripts\remote_update.ps1
  3) 打开插件页，在"片源名"里填 $Name，点"播放测试片（带声音）"：
       插件会自动比对设备 SD 上的大小并分块下发（约 $totalKB KB），
       然后调用固件 video_play 边放音轨边出画面。
"@ -ForegroundColor DarkGray
}
finally {
    Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
}
