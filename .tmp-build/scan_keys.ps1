# 连续采样 12 次，每次 1.6 秒，统计候选 GPIO 低电平占比
$t = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJhMjJjNzI0ZS0yYjY4LTRjNWItYjYyMi05YzNmODA2NDkzZGMiLCJleHAiOjE3OTUxODUyMjcsInR5cGUiOiJhY2Nlc3MiLCJ0b2tlbl92ZXJzaW9uIjowfQ._5Pi0N5P8yPHC2WrKjqxEEyz0RHUWf577lPq20S4NeI"
$code = @'
local gpio=require("gpio")
local delay=require("delay")
local pins={1,2,3,7,8,10,11,12,14,18,21,40,45,46,47}
local cnt={}
for _,p in ipairs(pins) do gpio.mode(p,"input_pullup"); cnt[p]=0 end
for i=1,80 do
  for _,p in ipairs(pins) do
    if gpio.read(p)==0 then cnt[p]=cnt[p]+1 end
  end
  delay.delay_ms(20)
end
local s=""
for _,p in ipairs(pins) do if cnt[p]>0 then s=s..p..":"..cnt[p].." " end end
if s=="" then s="none" end
print(s)
'@
$body = @{ args = @{ code = $code }; device_id = 'D8:3B:DA:6D:D9:3C' } | ConvertTo-Json -Depth 5
$json = "C:\Users\23624\Desktop\esp32-xiaoming\.tmp-build\luasample.json"
$body | Set-Content -Encoding utf8 $json
for ($i = 1; $i -le 12; $i++) {
    $ts = Get-Date -Format "HH:mm:ss"
    $r = curl.exe -s -X POST "http://127.0.0.1:8088/api/v1/plugins/device_control/tool/execute_lua" -H "Authorization: Bearer $t" -H "Content-Type: application/json" --data-binary "@$json"
    try {
        $o = $r | ConvertFrom-Json
        $d = ($o.data -replace "`n", " | ")
    } catch { $d = $r }
    "S$i $ts => $d"
    Start-Sleep -Milliseconds 250
}
