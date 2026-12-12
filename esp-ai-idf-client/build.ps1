# ============================================================
# esp-ai-idf-client build script (ESP-IDF 6.1.1)
#
# Usage:
#   .\build.ps1                # build
#   .\build.ps1 flash          # build + flash (default COM3)
#   .\build.ps1 -p COM5 flash
#   .\build.ps1 monitor
#
# Toolchain layout on this machine:
#   D:\idf\.espressif\v6.1.1\esp-idf   (6.1.1, GCC 15.2.0)  USED BY THIS PROJECT
#   D:\idf\.espressif\v6.1.1\tools     (cmake 4.0.3 / ninja 1.12.1 / ccache 4.12.1 ...)
# Old 6.0.2 install was removed during the 6.1.1 upgrade to free disk space.
# ============================================================

$ErrorActionPreference = "Stop"

# 允许从任意目录调用（脚本自己切到工程根目录）
Set-Location -LiteralPath $PSScriptRoot

# --- IDF 6.1.1 paths ---
$IDF6_ROOT   = "D:\idf\.espressif\v6.1.1"
$IDF6_PATH   = "$IDF6_ROOT\esp-idf"
$IDF6_VENV   = "$IDF6_ROOT\tools\python\v6.1.1\venv"
$IDF6_XTENSA = "$IDF6_ROOT\tools\xtensa-esp-elf\esp-15.2.0_20251204\xtensa-esp-elf\bin"
$IDF6_CMAKE  = "$IDF6_ROOT\tools\cmake\4.0.3\bin"
$NINJA       = "$IDF6_ROOT\tools\ninja\1.12.1"
$CCACHE      = "$IDF6_ROOT\tools\ccache\4.12.1\ccache-4.12.1-windows-x86_64"

# --- sanity checks ---
foreach ($p in @($IDF6_PATH, $IDF6_VENV, $IDF6_XTENSA, $IDF6_CMAKE, $NINJA)) {
    if (-not (Test-Path $p)) { Write-Host "[ERROR] Path not found: $p" -ForegroundColor Red; exit 1 }
}

# --- set environment ---
# 注意：idf_tools 按 $IDF_TOOLS_PATH\tools\<name>\<version> 找工具，
# 所以这里必须指到版本目录本身（不能再带一层 tools）。
$env:IDF_PATH = $IDF6_PATH
$env:IDF_TOOLS_PATH = $IDF6_ROOT
$env:IDF_PYTHON_ENV_PATH = $IDF6_VENV
$env:IDF_CCACHE_ENABLE = "0"
# ccache 默认把缓存写到 C:\Users\<u>\AppData\Local\ccache，一次全量编译就吃掉 0.8GB，
# C 盘只剩几十 MB，必须挪到 D 盘（否则可能写满系统盘）。
$env:CCACHE_DIR = "D:\esp32-build\ccache"
$env:CCACHE_MAXSIZE = "5G"

# Build a clean PATH: drop any stale IDF toolchain entries, prepend 6.1.1 ones
$clean = $env:PATH -split ';' | Where-Object {
    $_ -and $_ -notmatch 'xtensa-esp-elf|riscv32-esp-elf|esp-clang|idf5\.5|python_env\\idf5|frameworks\\esp-idf-v5'
}
$env:PATH = (
    "$IDF6_VENV\Scripts;" +
    "$IDF6_XTENSA;" +
    "$IDF6_CMAKE;" +
    "$NINJA;" +
    "$CCACHE;" +
    ($clean -join ';')
)

# --- parse args (support -p port) ---
$idfPy = "$IDF6_PATH\tools\idf.py"
$pythonExe = "$IDF6_VENV\Scripts\python.exe"

$port = "COM8"
$argsList = @()
$i = 0
while ($i -lt $args.Count) {
    if ($args[$i] -eq "-p" -and ($i + 1) -lt $args.Count) { $port = $args[$i + 1]; $i += 2; continue }
    $argsList += $args[$i]
    $i++
}
if ($argsList.Count -eq 0) { $argsList = @("build") }

# 构建目录放 D 盘：C 盘只剩 1GB 出头，默认 ./build 会写爆系统盘。
# 用户显式传 -B 时以用户为准。
$BUILD_DIR = "D:\esp32-build\build"
if ($argsList -notcontains "-B") { $argsList = @("-B", $BUILD_DIR) + $argsList }

Write-Host "==========================================" -ForegroundColor Cyan
Write-Host "  ESP-IDF: 6.1.1  (D:\idf\.espressif\v6.1.1)" -ForegroundColor Cyan
Write-Host "  Toolchain: xtensa-esp-elf 15.2.0 | clang 21.1.3" -ForegroundColor Cyan
Write-Host "  CMake: 4.0.3 | Ninja: 1.12.1" -ForegroundColor Cyan
Write-Host "  Port: $port" -ForegroundColor Cyan
Write-Host "  Command: idf.py $($argsList -join ' ')" -ForegroundColor Cyan
Write-Host "==========================================" -ForegroundColor Cyan

# idf.py 会把 Kconfig 的 NOTE 打到 stderr，PowerShell 在 ErrorActionPreference=Stop
# 下会把原生命令的 stderr 当成终止性错误（NativeCommandError），编译刚开始就中断。
# 调用期间切到 Continue，只按真实退出码判断成败。
$ErrorActionPreference = "Continue"
if ($argsList -contains "flash") {
    & $pythonExe $idfPy -p $port @argsList
} else {
    & $pythonExe $idfPy @argsList
}
$rc = $LASTEXITCODE
$ErrorActionPreference = "Stop"

exit $rc
