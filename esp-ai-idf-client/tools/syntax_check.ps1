$ErrorActionPreference = 'Stop'
$root = 'C:\Users\23624\Desktop\esp32-xiaoming\esp-ai-idf-client'
$db = Get-Content "$root\build\compile_commands.json" -Raw -Encoding UTF8 | ConvertFrom-Json

$targets = @('launcher.c', 'eeui_port.cpp', 'display_commands.c')

foreach ($t in $targets) {
    $entry = $db | Where-Object { ($_.file -replace '\\','/') -like "*$t" } | Select-Object -First 1
    if (-not $entry) { Write-Output "SKIP $t (no entry)"; continue }

    $cmdline = $entry.command
    if (-not $cmdline) { $cmdline = ($entry.arguments -join ' ') }
    $argv = [System.Management.Automation.PSParser]::Tokenize($cmdline, [ref]$null) |
            Where-Object { $_.Type -eq 'String' } | ForEach-Object { $_.Content }

    $compiler = $argv[0]
    if ([string]::IsNullOrWhiteSpace($compiler) -or -not (Test-Path $compiler)) {
        # Tokenize 对 Windows 路径偶发解析不出，退回按空格切第一个词
        $compiler = ($cmdline -split '\s+')[0].Trim('"')
    }
    if (-not (Test-Path $compiler)) {
        Write-Output "SKIP $t (compiler not found: $compiler)"
        continue
    }
    # 只去掉 -o 及其输出文件，源文件必须留在参数里
    $args2 = @()
    $skip = $false
    for ($i = 1; $i -lt $argv.Count; $i++) {
        $a = $argv[$i]
        if ($skip) { $skip = $false; continue }
        if ($a -eq '-o') { $skip = $true; continue }
        $args2 += $a
    }
    $args2 += '-fsyntax-only'

    $out = & $compiler @args2 2>&1
    $code = $LASTEXITCODE
    Write-Output "=== $t exit=$code ==="
    if ($code -ne 0) {
        $out | Where-Object { $_ -match 'error|warning' } | Select-Object -First 30 | ForEach-Object { Write-Output $_ }
    }
}
