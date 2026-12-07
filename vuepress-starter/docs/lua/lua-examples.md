# 设备端 Lua 示例合集（可直接测试）

> 本文按模块给出**可直接运行**的 Lua 示例，从「一句话看效果」到「多模块组合」递进。全部 API 与[《模块 API 参考》](./lua-capabilities.md)逐一核对过，示例里的每个调用都是固件实际注册的能力。
> 测试入口：Web 控制台 → **开发者 → Lua 开发** 页，选中设备、粘贴代码、点 **▶ 运行**，右侧日志栏看 `print` 输出。

## 通用测试须知

- **设备在线**：涉及硬件/网络的示例需要设备在线；纯计算类（示例一）不依赖。
- **只有 `print` 会回传**：脚本 `return` 的值会被丢弃，想看到结果必须 `print(...)`。
- **脚本超时两层**：① 设备端纯 Lua 代码有 3 秒指令超时（防死循环卡死设备，阻塞调用如 `ai.ask` 会自动顺延）；② 运行结果（含全部 print 日志）在**脚本结束时**一次性回传，在线运行只等约 20 秒——脚本总时长要控制在 20 秒内。超时的脚本可能仍在设备上继续跑，点 **■ 停止** 可中断；「一直在后台跑」的需求（如播放音乐、起 HTTP 服务）应该让脚本快速启动后退出，靠独立后台任务维持，不要用长延时保活脚本。
- **引脚注意**：GPIO48 被板载情绪灯占用；ESP32-S3 的 ADC 引脚是 GPIO1~10。
- **复现实验后收尾**：涉及 PWM/灯带/HTTP 服务器的示例，跑完记得 `close()` / `stop()` 释放资源。

---

## 示例一：Hello Lua（系统信息）

**目标**：第一个脚本，打印芯片信息与运行时间，验证「设备在线 → 下发 → 日志回传」整条通路。

```lua
local sys = require("system")
local json = require("json")

local info = sys.chip_info()
print(json.encode(info))        -- {"model":"ESP32-S3","cores":2,...}
print("已运行 " .. sys.millis() .. " ms")
print("剩余堆内存: " .. sys.free_heap() .. " 字节")
print("PSRAM 剩余: " .. sys.free_psram() .. " 字节")
```

**要点**：

| 要素 | 说明 |
|------|------|
| `require("模块名")` | 每个能力域一个模块，全部预注册，无需安装 |
| `sys.chip_info()` | 返回表（model/cores/revision 等） |
| `json.encode(表)` | 表 → JSON 字符串，方便打印结构化数据 |
| `sys.millis()` | 设备开机以来的毫秒数（另有 `micros()`） |

**测试**：运行后日志应看到 JSON 芯片信息和三行数值。这是最快速的连通性测试。

---

## 示例二：GPIO 点灯与电平读取

**目标**：控制一个 GPIO 输出高低电平，并读取另一个引脚的输入电平。

```lua
local gpio = require("gpio")
local delay = require("delay")

gpio.mode(4, "output")                  -- GPIO4 输出
gpio.mode(5, "input_pullup")            -- GPIO5 输入（内部上拉）

for i = 1, 5 do
    gpio.write(4, 1)
    print("输出高电平, 读 GPIO5 = " .. gpio.read(5))
    delay.delay_ms(200)
    gpio.write(4, 0)
    delay.delay_ms(200)
end
```

**要点**：

| 要素 | 说明 |
|------|------|
| `gpio.mode(pin, 模式)` | 模式：`output` / `input` / `input_pullup` / `input_pulldown` |
| `gpio.write(pin, 0或1)` | 写数字电平 |
| `gpio.read(pin)` | 读电平，返回 0/1 |
| `delay.delay_ms(200)` | 阻塞延时（另有 `delay_us`） |

**测试**：接了 LED 就能看到闪 5 次；日志打印 5 行电平值。循环共 2 秒，不会触发超时。

---

## 示例三：ADC 电压采样

**目标**：读一个模拟引脚的电压（毫伏），连采 5 次取平均。

```lua
local adc = require("adc")

local ch = adc.new(4)                   -- GPIO4（S3 的 ADC 引脚 1~10 均可）
local sum = 0
for i = 1, 5 do
    local mv = ch:read()                -- 校准后的电压，单位 mV
    sum = sum + mv
    print(string.format("第 %d 次: %d mV", i, mv))
end
print(string.format("平均: %d mV", sum // 5))
ch:close()
```

**要点**：

| 要素 | 说明 |
|------|------|
| `adc.new(gpio)` | 创建 ADC 通道，非 ADC 引脚会直接报错 |
| `ch:read()` | 返回校准后的毫伏整数（eFuse 校准） |
| `ch:get_gpio()` | 查询绑定的引脚号 |
| `ch:close()` | 释放通道 |

**测试**：悬空引脚读数会跳动属正常；接 GND 应接近 0，接 3.3V 应接近 3300。

---

## 示例四：PWM 呼吸灯

**目标**：用 `ledc` 做 PWM 渐变，实现 LED 呼吸效果。

```lua
local ledc = require("ledc")
local delay = require("delay")

local pwm = ledc.new({gpio = 4, frequency_hz = 5000, duty_percent = 0})
pwm:start()

for cycle = 1, 3 do
    for duty = 0, 100, 5 do             -- 渐亮
        pwm:set_duty(duty)
        delay.delay_ms(30)
    end
    for duty = 100, 0, -5 do            -- 渐灭
        pwm:set_duty(duty)
        delay.delay_ms(30)
    end
end
pwm:stop()
pwm:close()
print("呼吸灯演示结束")
```

**要点**：

| 要素 | 说明 |
|------|------|
| `ledc.new({gpio, frequency_hz, ...})` | 配置表创建 PWM；`duty_percent` 默认 50 |
| `pwm:set_duty(0-100)` | 占空比百分比，运行中即时生效 |
| `pwm:set_frequency(hz)` | 改频率；定时器被同频句柄共享时会报错 |
| `pwm:stop()` / `pwm:close()` | 停止输出 / 释放通道 |

**测试**：GPIO4 上的 LED 呼吸 3 个周期后熄灭，日志打印结束行。总时长约 2.5 秒。

---

## 示例五：WS2812 灯带跑马灯

**目标**：驱动板载或外接 NeoPixel 灯带，红绿蓝三色轮播一圈。

```lua
local led = require("led")
local delay = require("delay")

led.init(48, 8)                         -- 引脚48，8 个灯（按实际接线改）
for round = 1, 3 do
    for i = 0, 7 do
        led.clear()
        if round == 1 then led.set(i, 255, 0, 0)      -- 红
        elseif round == 2 then led.set_hsv(i, 120, 255, 255)  -- 绿
        else led.set(i, 0, 0, 255) end                -- 蓝
        led.show()
        delay.delay_ms(100)
    end
end
led.clear()
led.show()
led.deinit()
print("跑马灯结束")
```

**要点**：

| 要素 | 说明 |
|------|------|
| `led.init(pin, count)` | 初始化灯带（RMT TX 驱动） |
| `led.set(idx, r, g, b)` | 设置第 idx 个灯（0 起始，GRB 顺序） |
| `led.set_hsv(idx, hue, sat, val)` | HSV 方式，hue 0-359 |
| `led.brightness(0-255)` | 全局亮度调节 |

**测试**：8 灯 × 3 色 × 100ms ≈ 2.4 秒，结束后清空释放。注意 GPIO48 是板载情绪灯引脚。

---

## 示例六：DHT11 温湿度读取（pcall 重试）

**目标**：读 DHT11 温湿度，演示「偶发校验失败 → pcall 包裹 → 延时重试」的标准写法。

```lua
local sensor = require("environmental_sensor")
local delay = require("delay")

local dht = sensor.new({type = "dht", pin = 20, sensor_type = "dht11"})
local ok, data = pcall(function() return dht:read() end)

if ok then
    print(string.format("温度 %.1f°C, 湿度 %.1f%%",
        data.temperature, data.humidity))
else
    print("读取失败，500ms 后重试")
    delay.delay_ms(500)
    local data2 = dht:read()            -- 重试一般能成功
    print(string.format("重试成功: %.1f°C, %.1f%%",
        data2.temperature, data2.humidity))
end
dht:close()
```

**要点**：

| 要素 | 说明 |
|------|------|
| `sensor.new({type="dht", pin, sensor_type})` | `sensor_type` 支持 `dht11`/`dht22`/`si7021` 等 |
| `dht:read()` | 返回 `{temperature, humidity}`（浮点） |
| `dht:read_temperature()` / `read_humidity()` | 单读温度/湿度 |
| `pcall` 包裹 | DHT 单总线偶发校验失败会抛错，读系列建议都包一层 |

**测试**：正常返回温湿度两行；固件驱动固定预等 200ms，多次重试注意 3 秒超时。

---

## 示例七：屏幕显示文字（LVGL + 中文字体）

**目标**：在设备屏幕上写一行中文（必须切中文字体）。

```lua
local lv = require("lvgl")

local scr = lv.scr_act()
local label = lv.label_create(scr)
lv.obj_set_pos(label, 10, 20)
lv.label_set_text(label, "你好，Lua！")
lv.set_style_text_color(label, lv.color_hex(0xFFD700))
lv.set_style_text_font(label, "puhui")   -- 中文字体，必切
print("已写入屏幕")
```

**要点**：

| 要素 | 说明 |
|------|------|
| `lv.scr_act()` / `lv.scr_load(obj)` | 取当前屏幕 / 加载屏幕 |
| `lv.label_create(parent)` | 创建标签（别名 `lv.label`） |
| `lv.set_style_text_font(obj, "puhui")` | **中文必须**切换到内置中文字体（16px 全量汉字） |
| `lv.color_hex(0xRRGGBB)` / `color_make(r,g,b)` | 两种造颜色方式 |
| `lv.obj_set_pos / obj_set_size / obj_center` | 布局 |

**测试**：屏幕出现金色「你好，Lua！」。不切 `puhui` 字体中文会显示乱码或空白。

---

## 示例八：配置存取（JSON + storage）

**目标**：把一张配置表写进设备 flash（SPIFFS），读回验证，再演示分段读取大文件。

```lua
local storage = require("storage")
local json = require("json")

-- 写入
local cfg = {ssid = "MyWiFi", volume = 70, night_mode = true}
storage.write_file("/spiffs/lua_demo_cfg.json", json.encode(cfg))
print("写入完成, 大小: " .. storage.stat("/spiffs/lua_demo_cfg.json").size)

-- 读回
local raw = storage.read_file("/spiffs/lua_demo_cfg.json")
local back = json.decode(raw)
print("volume = " .. back.volume .. ", night = " .. tostring(back.night_mode))

-- 分段读取（大文件场景）
local chunk = storage.read_chunk("/spiffs/lua_demo_cfg.json", 0, 10)
print("前 10 字节: " .. chunk)

-- 清理
storage.remove("/spiffs/lua_demo_cfg.json")
print("已删除, 文件存在? " .. tostring(storage.exists("/spiffs/lua_demo_cfg.json")))
```

**要点**：

| 要素 | 说明 |
|------|------|
| `storage.write_file(path, content)` | 覆盖写入，根目录 `/spiffs` |
| `storage.read_file(path)` | 全量读，不存在抛错 |
| `storage.read_chunk(path, offset, len)` | 分段读，适合大文件 |
| `storage.stat / exists / listdir / get_free_space` | 状态查询系列 |

**测试**：日志依次出现「写入完成 → volume = 70 → 前 10 字节 → 已删除, 文件存在? false」。

---

## 示例九：网络下载（net）

**目标**：检测在线状态，下载服务器上的文本资源到内存与文件。

```lua
local net = require("net")
local storage = require("storage")

if not net.online() then
    print("设备未联网，先配网")
    return
end
print("本机 IP: " .. tostring(net.ip()))
print("服务器地址: " .. tostring(net.base()))

local data = net.get(net.base() .. "/store/list.json")
if data then
    print("清单前 80 字符: " .. string.sub(data, 1, 80))
else
    print("下载失败（select(nil, err) 形式取错误）")
end

-- 下载到文件（游戏/封面等资源）
local ok, err = net.save(net.base() .. "/store/hello.lua", "/spiffs/hello_dl.lua")
print(ok and ("已保存到 /spiffs/hello_dl.lua, 大小 " .. storage.stat("/spiffs/hello_dl.lua").size)
      or ("保存失败: " .. tostring(err)))
```

**要点**：

| 要素 | 说明 |
|------|------|
| `net.online()` | WiFi 已连且拿到 IP |
| `net.ip()` | 当前 IPv4 地址（string），未联网返回 `nil` |
| `net.base()` | 服务器 HTTP 根地址（未配置为 nil） |
| `net.get(url)` | 下载到内存，返回字符串或 `nil, err` |
| `net.save(url, path)` | 下载写文件，返回 `true` 或 `false, err` |

**测试**：设备联网且服务器可达时，日志出现本机 IP、清单内容片段和保存成功行；下载大文件不要并发调用。

---

## 示例十：设备端 HTTP 状态页

**目标**：在设备上起一个 HTTP 服务器，浏览器访问设备 IP 看实时状态页。

```lua
local http = require("http")
local sys = require("system")
local net = require("net")

local ip = net.ip() or "<设备IP>"
local html = string.format(
    [[<html><head><meta charset="utf-8"><title>设备状态</title></head>
<body><h1>小明同学</h1>
<p>剩余堆内存: %d 字节</p>
<p>运行时长: %d 秒</p>
<p>使用方法: 保持脚本运行，浏览器访问设备 IP</p>
</body></html>]],
    sys.free_heap(), sys.millis() // 1000)

http.start(80)
http.set_page("/", html)
http.set_page("/raw", "plain text ok")
http.set_content_type("text/html; charset=utf-8")
print("服务器运行中? " .. tostring(http.is_running()))
print("浏览器访问 http://" .. ip .. "/ 查看")
```

**要点**：

| 要素 | 说明 |
|------|------|
| `http.start(port)` | 后台启动，**脚本结束后服务器依然存活** |
| `http.set_page(path, html)` | 设置路径内容，最多 8 个路径 |
| `http.set_content_type(type)` | 全局默认 Content-Type |
| `http.stop()` | 演示完手动收尾；长期服务页则不要 stop |

**测试**：运行后日志直接打印设备真实 IP（如 `http://192.168.1.130/`），浏览器访问即可看到状态页。确认 `is_running` 打印 true。测完想释放资源时再运行 `http.stop()` 一次。

---

## 示例十一：AI 能力（播报 / 问答 / 调工具）

**目标**：设备端一句话触发服务端 TTS 播报、LLM 问答、插件工具调用。

```lua
local ai = require("ai")

-- 1. TTS 播报（fire-and-forget，立即返回）
print("播报提交: " .. tostring(ai.tts("Lua 示例测试，我能说话了")))

-- 2. LLM 问答（阻塞，自动顺延超时）
local ans = ai.ask("用一句话介绍你自己")
print("LLM 应答: " .. (ans or "失败"))

-- 3. 调用服务端插件工具（与 LLM 同一套权限体系）
local weather = ai.call("get_weather", {city = "杭州"})
print("天气工具: " .. (weather or "未安装天气插件或调用失败"))
```

**要点**：

| 要素 | 说明 |
|------|------|
| `ai.tts(text)` | 服务端合成并推流播放，成功 `true` |
| `ai.ask(text, opts?)` | 返回应答文本；`opts`: `{system=..., timeout=...}`（默认 15s） |
| `ai.call(tool, params?, opts?)` | 调插件工具，返回结果文本（默认 30s） |
| `ai.listen(opts?)` | 开麦 ASR 听写，会话空闲时才能用（计 ASR 费用） |

**测试**：设备喇叭先播报一句话，随后日志打出 LLM 应答；`ask`/`call`/`listen` 同一时刻只允许一个进行中。需固件与服务端均为最新版本。

---

## 示例十二：播放网络音乐

**目标**：让设备播放一个 MP3 直链，演示 play/stop/is_playing 生命周期与**失败自诊断**。

```lua
local music = require("music")
local delay = require("delay")

-- URL 必须是可直接下载的 MP3 直链（浏览器地址栏打开就能播放/下载的那种）
local url = "http://192.168.31.176:2233/song.mp3"   -- 换成你的直链

local ok = music.play(url)
print("play 返回: " .. tostring(ok) .. "（false = 命令未接受，URL 为空或播放器被占用）")
delay.delay_ms(2000)   -- 给拉流留 2 秒建立连接
print("正在播? " .. tostring(music.is_playing()))
-- 脚本到此结束。音乐在独立播放任务里继续放，不需要脚本保活！
```

**要点**：

| 要素 | 说明 |
|------|------|
| `music.play(url, opts?)` | 非阻塞拉流播放，返回 `true`=已启动 / `false`=未接受；`opts`: `{auto_next = true}` 歌曲结束自动续播 |
| `music.is_playing()` | 是否播放中（play 后立刻查可能还是 false，拉流建连需要一点时间） |
| `music.stop()` | 停止并清空扬声器缓冲 |
| 脚本结束 ≠ 音乐停止 | 音乐跑在独立播放任务里，**脚本结束后继续播**——不要用长延时保活脚本 |
| URL 要求 | 必须是无防盗链的 **MP3 直链**：浏览器地址栏直接打开就能播的才有效 |
| 播放中途失败 | `play` 返回 true 但 `is_playing` 很快变 false = 拉流失败（URL 404/防盗链/重定向），先用浏览器验证直链 |

**怎么停**：播放期间点编辑页的 **■ 停止** 按钮（脚本结束后也有效，会连音乐一起停），或喊唤醒词打断，或运行一次 `music.stop()`。与 TTS 共用扬声器——播放音乐会打断正在播的播报。

::: warning 不要为了「一直在播」把脚本挂着不动
运行结果（含所有 print 日志）是**脚本结束时**一次性回传的，在线运行只等约 20 秒。脚本里写 `delay.delay_ms(200000)` 这类长延时只会得到「执行超时 + 一条日志都没有」，而且设备运行时被占住，期间再点运行会被拒。让脚本快速结束、音乐后台继续播，才是正确用法。
:::

---

## 示例十三：GPIO 按键事件（button）

**目标**：注册单击/双击/长按回调，轮询派发事件队列。

```lua
local button = require("button")
local delay = require("delay")

local btn = button.new(4, 0)            -- GPIO4，低电平触发
button.on(btn, "single_click", function(e)
    print("单击, 按下 " .. e.pressed_time_ms .. "ms")
end)
button.on(btn, "double_click", function(e)
    print("双击!")
end)
button.on(btn, "long_press_start", function(e)
    print("长按开始")
end)

local deadline = 2500
while deadline > 0 do
    local n = button.dispatch()         -- 派发队列中的事件
    if n > 0 then print("本次派发 " .. n .. " 个事件") end
    delay.delay_ms(50)
    deadline = deadline - 50
end
button.close(btn)
```

**要点**：

| 要素 | 说明 |
|------|------|
| `button.new(gpio, active_level?, ...)` | `active_level` 默认 0（低电平触发）；最多 8 个句柄 |
| `button.on(handle, event, fn)` | 事件：`single_click`/`double_click`/`long_press_start` 等 |
| `button.dispatch()` | 必须主动轮询调用，回调才会触发 |
| `button.off(handle, event?)` / `close(handle)` | 注销回调 / 释放 |

**测试**：2.5 秒内按 GPIO4 上的按键，日志按动作打印；示例轮询窗口固定 2.5 秒防止超时。需要持续监听请配合多次执行或自动化触发。

---

## 示例十四：游戏按键 + 内置音效（keys + sound）

**目标**：进入游戏模式后轮询 A/B 键，按键播放固件本地合成音效（不占网络）。

```lua
local keys = require("keys")
local sound = require("sound")
local delay = require("delay")

keys.set_in_game(true)                  -- A/B 键从"调音量"切换为"游戏键"
sound.play("start")                     -- 开场音效

local deadline = 2000
while keys.game() and deadline > 0 do
    local k = keys.poll()               -- 取按键事件: "a" / "b" / nil
    if k == "a" then
        sound.play("score")             -- 得分音
        print("A 键 -> score")
    elseif k == "b" then
        sound.beep(880, 50)             -- 自定义蜂鸣 880Hz/50ms
        print("B 键 -> beep")
    end
    delay.delay_ms(30)
    deadline = deadline - 30
end
keys.set_in_game(false)
print("退出游戏模式")
```

**要点**：

| 要素 | 说明 |
|------|------|
| `keys.set_in_game(bool)` / `keys.game()` | 进入/退出/查询游戏模式 |
| `keys.poll()` | 取事件 `"a"`/`"b"`，无事件 `nil`；另有 `down()`/`down_b()` 读电平 |
| `sound.play(id)` | 内置 8 种音效：`score/key/jump/miss/hit/over/start/level` |
| `sound.beep(freq, ms)` | 自定义方波蜂鸣（默认 880Hz、50ms） |

**测试**：进入游戏模式后 2 秒内按 A/B 键（设备实体键），听对应音效并看日志。音效是固件本地合成，完全不依赖网络。

---

## 示例十五：后台作业（thread）

**目标**：把一段脚本放到独立 FreeRTOS 任务里异步跑，主脚本查询作业状态。

```lua
local storage = require("storage")
local thread = require("thread")
local delay = require("delay")

-- 1. 先把作业脚本写进文件（作业以文件为单位）
storage.write_file("/spiffs/worker_demo.lua", [[
for i = 1, 3 do
    print("worker 第 " .. i .. " 轮")
    delay.delay_ms(300)
end
]])

-- 2. 异步启动（返回作业 ID）
local id = thread.start("/spiffs/worker_demo.lua", nil, {name = "demo_worker"})
print("作业 ID: " .. tostring(id))

-- 3. 主脚本继续做别的事，再回头查状态
delay.delay_ms(1200)
print("作业状态: " .. tostring(thread.get(id)))
print("全部作业: " .. tostring(thread.list()))
thread.stop(id, 1000)                   -- 需要时可强制停止
storage.remove("/spiffs/worker_demo.lua")
```

**要点**：

| 要素 | 说明 |
|------|------|
| `thread.start(path, args?, opts?)` | 异步执行脚本文件，返回作业 ID（如 `JOB0001`） |
| `thread.get(id)` / `thread.list()` | 查状态 / 列全部（JSON，含 output） |
| `thread.stop(id, wait_ms?)` | 停止作业 |
| `thread.sync.*` | 队列/信号量/互斥锁，供作业间同步 |

**测试**：日志先出作业 ID，1.2 秒后 get 应看到 output 里 1~2 轮打印。作业同样受 3 秒硬超时与最多 4 并发限制。

---

## 综合示例：温度超阈值自动播报

**目标**：组合 `environmental_sensor` + `json` + `ai.tts`：读温湿度，超阈值就播报，并把数据存进 NVS 供后续读取。

```lua
local sensor = require("environmental_sensor")
local sys = require("system")
local json = require("json")
local ai = require("ai")
local delay = require("delay")

local dht = sensor.new({type = "dht", pin = 20, sensor_type = "dht11"})
local ok, data = pcall(function() return dht:read() end)
dht:close()

if not ok then
    print("传感器读取失败，本次跳过")
    return
end

local payload = json.encode({
    t = data.temperature,
    h = data.humidity,
    ts = sys.millis() // 1000,
})
print("数据: " .. payload)

-- 历史存 NVS（掉电不丢）
sys.write_nvs("last_temp", string.format("%.1f", data.temperature))

-- 阈值判断 + 播报
if data.temperature > 30 then
    ai.tts(string.format("警告，当前温度 %.1f 度，偏高", data.temperature))
    print("已触发高温播报")
else
    print("温度正常: " .. string.format("%.1f", data.temperature)
          .. ", 上次记录: " .. tostring(sys.read_nvs("last_temp")))
end
```

**要点**：这是 Lua 相对插件 SDK 设备 IO 的价值所在——**多步时序 + 条件分支 + 组合逻辑**在一个脚本里闭环。要周期性执行，把它配到「自动化规则」里用定时器触发即可（见[自动化规则操作指南](/guide/app/automation)）。

---

## 常见问题排查

| 现象 | 原因与处理 |
|------|-----------|
| 运行成功但日志什么都没有 | 结果必须 `print`，`return` 值不回传 |
| 提示执行超时且日志一条都没有 | 脚本总时长超过约 20 秒（日志在脚本结束时一次性回传，前端只等 20 秒）——缩短延时让脚本快点结束；脚本可能仍在设备上跑，点 **■ 停止** 中断；后台常驻需求（音乐/HTTP 服务）让脚本启动后即退出 |
| 日志出现 `script timeout` | 纯 Lua 代码超 3 秒指令超时；缩短循环、减少等待，阻塞调用（ai.*）会自动顺延无需处理 |
| `module 'xxx' not found` | 模块名拼错；或用了未注册的 `display`/`ir`/`knob`（固件未编译注册） |
| `adc.new` 直接报错 | 引脚不是 ADC 引脚（S3 为 GPIO1~10） |
| 中文显示乱码/空白 | 忘了 `lv.set_style_text_font(obj, "puhui")` |
| `http.is_running()` 为 true 但浏览器访问不了 | 确认浏览器与设备在同一局域网；检查端口是否被设备上其他网络服务占用（换端口重试） |
| `ai.ask` 报 `another request in flight` | 阻塞 AI 调用全局互斥，等上一个结束 |
| `music.play` 返回 true 但听不到声音 | URL 不是纯直链——网易云/QQ 音乐等平台的 CDN 链接带防盗链和时效签名，设备拉不到流。先用浏览器地址栏验证 URL 能否直接打开播放，不行就换直链 |
| 权限错误 | 通过**插件** `lua_execute` 调用时，插件 `manifest.json` 需声明 `device` 权限；在 Lua 开发页手动运行不受限 |

## 下一步

- 查完整 API：[《模块 API 参考》](./lua-capabilities.md)
- 了解执行机制与架构：[《Lua 能力总览》](./lua-support.md)
- 把 Lua 嵌进插件：[《公共工具库（Plugin SDK）》](/plugin/plugin-sdk) 的 `lua_execute`
- 定时/事件自动执行 Lua：[《自动化规则操作指南》](/guide/app/automation)
