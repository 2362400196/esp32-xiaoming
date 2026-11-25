$ErrorActionPreference = "Stop"
$IDF6_ROOT   = "D:\idf\.espressif\v6.0.2"
$IDF6_PATH   = "$IDF6_ROOT\esp-idf"
$IDF6_VENV   = "$IDF6_ROOT\tools\python\v6.0.2\venv"
$IDF6_XTENSA = "$IDF6_ROOT\tools\xtensa-esp-elf\esp-15.2.0_20251204\xtensa-esp-elf\bin"
$IDF6_CMAKE  = "$IDF6_ROOT\tools\cmake\4.0.3\bin"
$NINJA       = "C:\Espressif\tools\ninja\1.12.1"
$CCACHE      = "C:\Espressif\tools\ccache\4.12.1\ccache-4.12.1-windows-x86_64"

$env:IDF_PATH = $IDF6_PATH
$env:IDF_TOOLS_PATH = $IDF6_ROOT
$env:IDF_PYTHON_ENV_PATH = $IDF6_VENV
$env:IDF_CCACHE_ENABLE = "0"

# idf.py refuses to run when MSYS markers leak in from Git Bash
foreach ($k in @("MSYSTEM", "MINGW_PREFIX", "MINGW_CHOST", "MSYS")) {
    if (Test-Path "Env:$k") { Remove-Item "Env:$k" }
}

$clean = $env:PATH -split ';' | Where-Object {
    $_ -and $_ -notmatch 'xtensa-esp-elf|riscv32-esp-elf|esp-clang|idf5\.5|python_env\\idf5|frameworks\\esp-idf-v5'
}
$env:PATH = ("$IDF6_VENV\Scripts;" + "$IDF6_XTENSA;" + "$IDF6_CMAKE;" + "$NINJA;" + "$CCACHE;" + ($clean -join ';'))

Set-Location "C:\Users\23624\Desktop\esp32-xiaoming\esp-ai-idf-client"
& "$IDF6_VENV\Scripts\python.exe" "$IDF6_PATH\tools\idf.py" -B build_vox3 "-DSDKCONFIG=sdkconfig.vox3" build
exit $LASTEXITCODE