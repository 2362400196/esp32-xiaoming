# 后台持续采样候选 GPIO（默认上拉），记录低电平命中的时间与引脚
$t = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJhMjJjNzI0ZS0yYjY4LTRjNWItYjYyMi05YzNmODA2NDkzZGMiLCJleHAiOjE3OTUxODUyMjcsInR5cGUiOiJhY2Nlc3MiLCJ0b2tlbl92ZXJzaW9uIjowfQ._5Pi0N5P8yPHC2WrKjqxEEyz0RHUWf577lPq20S4NeI"
$code = @'
local gpio=require("gpio")
local delay=require("delay")
local pins={0,1,2,3,7,8,10,11,12,14,18,21,40,44,45,46,47,48}
for _,p in ipairs(pins) do gpio.mode(p,"input_pullup") end
delay.delay_ms(5)
local s=""
for _,p in ipairs(pins) do if gpio.read(p)==0 then s=s..p.." " end end
if s=="" then s="none" end
print(s)
'@
$body = @{ args = @{ code = $code }; device_id = 'D8:3B:DA:6D:D9:3C' } | ConvertTo-Json -Depth 5
$bytes = [System.Text.Encoding]::UTF8.GetBytes($body)
$log = "C:\Users\23624\Desktop\esp32-xiaoming\.tmp-build\key_scan.log"
"==== start $(Get-Date -Format 'HH:mm:ss') ====" | Out-File -Encoding utf8 $log
$start = Get-Date
for ($i = 1; $i -le 900; $i++) {
    if (((Get-Date) - $start).TotalMinutes -ge 8) { break }
    $ts = Get-Date -Format "HH:mm:ss"
    try {
        $r = Invoke-RestMethod -Uri "http://127.0.0.1:8088/api/v1/plugins/device_control/tool/execute_lua" -Method Post -Headers @{Authorization="Bearer $t"} -ContentType "application/json; charset=utf-8" -Body $bytes -TimeoutSec 15
        $d = ($r.data -split "`n" | Select-Object -Last 2) -join " "
    } catch { $d = "ERR" }
    if ($d -notmatch "none" -and $d -notmatch "ERR") {
        "HIT $ts $d" | Out-File -Append -Encoding utf8 $log
        Write-Output "HIT $ts $d"
    }
    if ($i % 120 -eq 0) { "progress $i $ts" | Out-File -Append -Encoding utf8 $log }
    Start-Sleep -Milliseconds 500
}
"==== end $(Get-Date -Format 'HH:mm:ss') ====" | Out-File -Append -Encoding utf8 $log
