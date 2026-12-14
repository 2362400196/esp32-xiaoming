-- device_control_demo.lua
-- 用 Lua 控制设备全部功能的最小样例（放到 /sdcard/apps/ 下执行）
--
-- 关键：device.command(id, params) 可以调**任何** instruct 指令，
--       指令表里有什么就能调什么（device.list() 可查）。

local lvgl = require("lvgl")
local keys = require("keys")

-- 报个名字：资源锁冲突时别人能看到是谁占着
device.name("device_demo")

-- 订阅服务端下发的指令（比如语音/控制台改了音量，脚本能感知）
-- 注意：查询类指令（get_volume/get_ip…）的回执是发给【服务端】的，
--       不会回到设备，所以这里收不到 device_state_result。要读 IP 用 net.ip()。
device.on("set_volume", function(id, data)
    print("[demo] 音量被外部改为", tostring(data))
end)

-- 常用封装（字段名已与固件 C handler 对齐）
device.volume(60)
device.brightness(80)
device.battery()
device.get_ip()
device.write_file("/sdcard/demo.txt", "hello from device module\n")

-- 通用调用：任何指令都行
device.command("set_rotation", { rotate = 0 })

-- 资源锁：要独占屏幕时先占，做完释放
local ok, holder = device.claim("display", 30000)
if not ok then print("display busy by", holder) end

if lvgl and lvgl.init then
    lvgl.init()
    lvgl.clear(0x000000)
end

-- 常驻循环：A 键调音量，B 键退出
local n = 0
while not device.stopping() do
    local k = keys.poll and keys.poll() or nil
    if k == "a" then
        n = n + 1
        device.volume(50 + (n % 5) * 10)
    elseif k == "b" then
        break
    end
    if device.wait(100) == false then break end   -- 让 CPU + 分发事件 + 顺延超时
end

device.release("display")
print("[demo] exit")
