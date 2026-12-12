# ============================================================
# 激活 ESP-IDF 6.1.1 环境（本机 D:\idf）
#
# 用法（在 PowerShell 里执行，注意前面有个点）：
#   . .\idf-env.ps1
# 之后当前窗口即可直接使用：
#   idf.py menuconfig / idf.py build / idf.py -p COM6 flash / idf.py monitor
#
# 说明：只设环境变量，不改构建目录；每次新开窗口需要重新执行一次。
# 想一次到位也可以直接用 Windows Terminal 的 "ESP-IDF v6.1.1" 入口。
# ============================================================

$IDF_ROOT = "D:\idf\.espressif\v6.1.1"
$env:IDF_PATH            = "$IDF_ROOT\esp-idf"
$env:IDF_TOOLS_PATH      = $IDF_ROOT
$env:IDF_PYTHON_ENV_PATH = "$IDF_ROOT\tools\python\v6.1.1\venv"
$env:IDF_CCACHE_ENABLE   = "0"
$env:CCACHE_DIR          = "D:\esp32-build\ccache"
$env:PATH = "$env:IDF_PYTHON_ENV_PATH\Scripts;$env:PATH"

. "$env:IDF_PATH\export.ps1"

Write-Host ""
Write-Host "IDF 环境已激活（v6.1.1）。当前窗口可直接使用 idf.py。" -ForegroundColor Green
Write-Host "烧录本板（WT9932S31-TINY）请插 USB Serial/JTAG 口，例如：idf.py -p COM6 flash" -ForegroundColor Yellow
