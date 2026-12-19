-- video_player 设备端播放器（由服务端 video_player 插件下发到 /sdcard/video/player.lua）
-- 数据文件 /sdcard/video/current.vvp：
--   VV01
--   fps=6
--   count=N
--   每行一个 data:image/jpeg;base64,... 帧
--
-- 设备端只有 show_image 这一条现成的图片渲染通路（JPEG → RGB565 → LVGL）。
-- 实测 240x240 全屏逐帧约 110~140ms/帧（LVGL 刷新本身 66ms），所以默认 6fps。
local storage = require("storage")
local device = require("device")
local delay = require("delay")
local sys = require("system")

-- 老固件可能没有 keys 模块：没有按键模块也照常播放
local has_keys, keys = pcall(require, "keys")

local BUNDLE = "/sdcard/video/current.vvp"

local data = storage.read_file(BUNDLE)
if not data or #data < 16 then
  print("video: bundle not found")
  return
end

local pos = 1
local function next_line()
  if pos > #data then return nil end
  local s = string.find(data, "\n", pos, true)
  if not s then
    local line = string.sub(data, pos)
    pos = #data + 1
    return line
  end
  local line = string.sub(data, pos, s - 1)
  pos = s + 1
  return line
end

local magic = next_line()
if magic ~= "VV01" then
  print("video: bad bundle magic=" .. tostring(magic))
  return
end
local fps = tonumber(string.match(next_line() or "", "%d+")) or 6
local count = tonumber(string.match(next_line() or "", "%d+")) or 0

-- 第 4 行是可选的旁白（say=...）。旧包没有这一行，要把位置退回去当成第一帧。
local say_line = next_line() or ""
local narration = ""
if string.sub(say_line, 1, 4) == "say=" then
  narration = string.sub(say_line, 5)
else
  pos = pos - #say_line - 1
end

if fps < 1 or fps > 20 or count < 1 then
  print("video: bad header fps=" .. tostring(fps) .. " count=" .. tostring(count))
  return
end

local started = sys.millis()
local shown = 0
for i = 1, count do
  local frame = next_line()
  if not frame or #frame < 32 then break end
  local ok, err = device.command("show_image", { url = frame })
  if not ok then
    print("video: show_image failed: " .. tostring(err))
    break
  end
  shown = shown + 1

  -- 旁白只在第一帧显示后触发一次。带音轨的片源由固件 video_play 负责，
  -- 本 Lua 播放器只用于无音轨/旧固件兜底。
  if i == 1 and narration ~= "" then
    local ok_ai, ai = pcall(require, "ai")
    if ok_ai and ai and ai.tts then
      pcall(ai.tts, narration)
    end
  end

  -- 按目标时间轴节流：渲染比目标快就补睡，比目标慢就自然掉帧
  local target = math.floor(i * 1000 / fps)
  local now = sys.millis() - started
  if target > now then delay.delay_ms(target - now) end

  if has_keys then
    local k = keys.poll()
    if k == "b" then break end
  end
end
print(string.format("video: done frames=%d/%d cost=%dms", shown, count, sys.millis() - started))
