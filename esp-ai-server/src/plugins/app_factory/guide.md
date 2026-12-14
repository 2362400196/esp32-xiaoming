# 设备端 Lua 应用写法

设备是 ESP32-S3。**屏幕尺寸和按键布局因设备而异**（每位用户的 DIY 板都可能不同），
以本指南末尾的《本机硬件档案》为准——写代码前先看那一节，不要假设固定的
屏幕分辨率或按键数量。BOOT 长按退出应用由固件负责，脚本里不用管。

## 铁律

1. **可以拆文件**：main.lua 放在应用目录（`/apps/<id>/`），旁边的 `.lua`
   可以直接 `require("util")`；放子目录 `lib/` 里则 `require("lib.util")`。
   自带的文件要在 `make_app` 的 `files` 参数里一起提交，才会被装到设备上。
   小应用仍然建议单文件——不用拆就别拆。
2. **主循环必须 `delay.delay_ms(30~50)`**，否则看门狗会重启设备。
3. **只靠 `keys.poll()` 拿按键**，没按键返回 `nil`；本机实际有哪些键值
   看末尾《本机硬件档案》。
4. **界面两条路**：静态布局用 `lvgl.obj` / `lvgl.label` 拼；**要动的东西
   用 `canvas`**（波形、粒子、动画、像素画）。别每帧新建 LVGL 对象——几秒内存就满。
5. **不要 `os.time()` / `print` 输出结果**——没有 os 库，print 只进日志。
6. **硬件外设（gpio/led/i2c/uart/adc…）只有用户说清接线才用**。不知道引脚就
   用纯界面 + 按键做，别自己编一个 GPIO 号，接错了可能烧外设。

## 模块总表

`require` 能写下面这 27 个内置名字，加上你自己带进 `files` 的文件名。

| 模块 | 一句话用途 |
|---|---|
| `lvgl` | 画界面：矩形、文字、按钮、线段、图片 |
| `canvas` | **画布：脚本逐图元绘制，每帧重绘不新建对象** |
| `keys` | A/B 键（游戏模式下） |
| `delay` | 毫秒/微秒延时 |
| `system` | 时间戳、内存、芯片信息、NVS 读写、重启 |
| `storage` | SPIFFS 文件读写 |
| `json` | JSON 编解码 |
| `sound` | 8 个固定音效 + 自定义蜂鸣 |
| `net` | HTTP 下载（GET 到内存/文件） |
| `http` | 在设备上起 HTTP 服务器（最多 8 个路径） |
| `gpio` | 引脚电平读写 |
| `led` | WS2812 灯带 |
| `ledc` | PWM 输出 |
| `adc` | ADC 采样（返回毫伏） |
| `i2c` | I2C 总线 + 设备读写 |
| `uart` | 串口收发 |
| `pcnt` | 脉冲计数 / 编码器 |
| `rmt` | 精确时序收发（红外、WS2812 时序） |
| `mcpwm` | 电机 PWM |
| `button` | 独立按键（GPIO + 回调事件） |
| `touch` | 电容触摸按键 |
| `environmental_sensor` | DHT 温湿度 |
| `sci` | 配套 SCI 多参数传感器（I2C 0x21） |
| `ai` | **调云端 AI**：追问、语音识别、调服务端工具、TTS |
| `music` | 播放网络音乐流 |
| `device` | **通用指令桥**：能调固件全部 instruct 指令 |
| `thread` | 后台跑另一个 .lua（普通应用用不到） |

---

## 多文件：require 自己的模块

```lua
-- /apps/<id>/main.lua
local util = require("util")          -- 同目录的 util.lua
local gfx  = require("lib.gfx")       -- lib/gfx.lua（点号表示子目录）

util.log("hi")
```

```lua
-- /apps/<id>/util.lua
local M = {}
function M.log(msg) print("[app] " .. msg) end
return M                             -- 必须返回一个表，否则 require 拿到 true
```

要点：

- 模块文件**必须 `return` 一个值**（通常是表）。忘了 return，别的文件拿到的
  就是 `true`，调方法时会报 "attempt to index a boolean value"。
- 只能 require **自带的文件**和内置模块。不能 require 系统路径、不能 require
  别人的应用（`require("../other/main")` 会被设备拒绝并报错）。
- 同名模块加载过就缓存了（Lua 标准行为），改了文件要退出重进应用。

在 `make_app` 里这样提交：

```json
files = {"util": "local M = {}\nfunction M.log(m) print(m) end\nreturn M\n",
         "lib/gfx": "local M = {}\nfunction M.box(c,x,y,w,h,col) c:rect(x,y,w,h,col) end\nreturn M\n"}
```

---

## 画布：canvas（要"动"的东西都用它）

`lvgl` 适合摆静态界面；**每一帧内容都在变的东西用 `canvas`**。

```lua
local canvas = require("canvas")

local cv = canvas.new(W, H)     -- 不给 parent 就挂当前屏；也可 canvas.new(parent, W, H)

while keys.game() do
    cv:fill(0x101820)                       -- 底色（每帧第一笔）
    cv:rect(20, 20, 100, 60, 0x2E7D32)      -- 实心矩形
    cv:rect(20, 100, 100, 60, 0x2E7D32, 12) -- 圆角 12
    cv:circle(180, 60, 30, 0xFFC107)        -- 实心圆
    cv:line(0, 200, W, 200, 0x8FA3B5, 2)    -- 线宽 2
    cv:polyline({{x=0,y=100},{x=40,y=80},{x=80,y=130}}, 0x42A5F5, 3)  -- 折线/波形
    cv:text(10, 10, "得分 120", 0xFFFFFF, "puhui22")
    delay.delay_ms(33)
end
```

| 函数 | 说明 |
|---|---|
| `canvas.new([parent,] w, h)` | 建画布（RGB565，缓冲在 PSRAM） |
| `cv:fill(色)` | 整块刷底色 |
| `cv:rect(x, y, w, h, 色 [, 圆角 [, 透明度]])` | 矩形 |
| `cv:circle(cx, cy, r, 色 [, 透明度])` | 实心圆 |
| `cv:line(x1, y1, x2, y2, 色 [, 线宽 [, 透明度]])` | 单条线 |
| `cv:polyline({{x=,y=},...}, 色 [, 线宽 [, 透明度]])` | 折线，最多 1000 点 |
| `cv:text(x, y, 文本 [, 色 [, 字号]])` | 字号只认 `"puhui"`(16) / `"puhui22"`(22) |
| `cv:pixel(x, y, 色)` | 单像素；越界静默跳过 |
| `cv:get(x, y)` | 取像素，返回 `0xRRGGBB` 或 `nil` |
| `cv:size()` | 返回 `w, h` |
| `cv:obj()` | 底层 LVGL 对象，可交给 `lvgl.set_style_*` 加边框/阴影 |

- **颜色**一律 `0xRRGGBB`（如 `0xFF0000` 红），也可以用 `{r,g,b}` 表或
  `lvgl.color_hex()`。
- **透明度** 0~255，省略就是完全不透明。
- 画布**建一次就好**，主循环里只 `fill` + 画。每帧都 `canvas.new()` 会在
  几十帧后耗尽 PSRAM。
- 一块全屏 240×240 RGB565 约 **115KB**，实测内存不够会直接报
  "内存不足"。同时开两三块全屏画布就要留意。
- `cv:obj()` 返回的对象可以用 `lvgl.obj_set_pos` 挪位置、加边框，
  但**别对它用 `lvgl.obj_del`**——画布自己会回收。

---

## 界面：lvgl

| 类别 | 函数 |
|---|---|
| 屏幕 | `disp_hor_res()` `disp_ver_res()` `scr_act()` `scr_load(o)` |
| 创建 | `obj(parent)` `label(parent)` `btn(parent)` `line(parent)` `img(parent,path,w,h)` |
| 删除 | `obj_del(o)` |
| 布局 | `obj_set_pos(o,x,y)` `obj_set_size(o,w,h)` `obj_set_width(o,w)` `obj_set_height(o,h)` `obj_center(o)` |
| 文字 | `label_set_text(l,s)` |
| 线段 | `line_set_points(l, {{x=,y=}, {x=,y=}, ...})` |
| 样式 | `set_style_bg_color` `set_style_bg_opa` `set_style_radius` `set_style_border_width` `set_style_border_color` `set_style_text_color` `set_style_text_font` `set_style_text_align` `set_style_pad_all` `set_style_line_width` `set_style_line_color` `set_style_line_rounded` |
| 颜色 | `color_hex(0xRRGGBB)` `color_make(r,g,b)` `theme_color(name)` |

`*_create` 是同一函数的别名（`obj_create`/`label_create`/`btn_create`/`line_create`/`img_create`），用哪个都行。

`set_style_text_align` 用常量 `lvgl.LEFT` / `lvgl.CENTER` / `lvgl.RIGHT`。

`theme_color(name)` 取当前主题色，比自己调色更容易和桌面风格一致：
`card` `card_sel` `border` `text` `text_strong` `dim` `accent` `on_accent`
`accent_bg` `danger` `on_danger` `success` `warn` `track` `overlay`
（写错名字回退成 `bg`）。

**字体只有两种**：`"puhui"`（16px，正文）、`"puhui22"`（22px，大数字/标题）。
别的名字静默回退默认字体，没有中文字形 → 显示方块。

**`lvgl.img` 基本用不上**：它只读裸位图，文件必须是 `w*h*2` 字节 RGB565（小端）
紧跟 `w*h` 字节透明度，合计 `w*h*3` 字节，且 `w,h ≤ 240`。AI 现场生成的脚本
没法附带这种二进制文件。**要画图就用 `canvas`**（下方专门一节），
或者用 `obj` + `line` + `label` 拼静态形状。

---

## 输入：keys / button / touch

### keys（最常用）

```lua
local keys = require("keys")

local k = keys.poll()        -- "a" / "b" / nil，只在按下那一帧返回一次
keys.down()                  -- A 是否按住（长按判定用）
keys.down_b()                -- B 是否按住
keys.game()                  -- 应用是否还在前台；变 false 说明用户退出了
keys.flush()                 -- 清空积压事件
keys.suppressed()            -- 当前是否屏蔽了按键
```

主循环必须写成 `while keys.game() do ... end`，BOOT 长按退出时它会变 false。

### button（接独立按键时）

```lua
local btn = require("button")
local h, err = btn.new(4, 0, 800, 50)   -- gpio, 有效电平(0/1), 长按ms, 短按ms
if h then
    btn.on(h, "single_click", function(e) end)
    btn.on(h, "long_press_start", function(e) end)
end
-- 主循环里必须调，否则回调永远不触发
btn.dispatch()
btn.close(h)
```

事件名：`press_down` `press_up` `press_repeat` `press_repeat_done`
`single_click` `double_click` `multiple_click`
`long_press_start` `long_press_hold` `long_press_up` `press_end`。
回调参数是 `{ handle=, event=, repeat_count=, pressed_time_ms= }`。

### touch（电容触摸）

```lua
local touch = require("touch")
local t = touch.new{ gpios = {1, 2, 3}, threshold_milli = 40 }
local st = t:read()          -- { keys={...}, count=3, any_pressed=, pressed_count= }
local pressed = t:is_pressed(1)   -- 第 1 个键（从 1 开始）
t:close()
```

`keys[i]` 里有 `index` `channel` `gpio` `pressed` `smooth` `benchmark` `delta` `threshold`。

---

## 时间与系统：delay / system

```lua
local delay = require("delay")
local system = require("system")

delay.delay_ms(40)
delay.delay_us(500)

system.millis()        -- 开机毫秒数
system.micros()
system.free_heap()     -- 内部 RAM 剩余
system.free_psram()
system.chip_info()     -- 表：型号/核心数/频率等
system.read_nvs("k")   -- 读 NVS 字符串，没有返回 nil
system.write_nvs("k", "v")
system.restart()       -- 重启设备
```

计时用 `system.millis()` 做差，不要用 `os.time()`（没有 os 库）。

---

## 存储：storage

根目录固定是 **`/spiffs`**（不是 SD 卡，容量只有几 MB）。

```lua
local storage = require("storage")

storage.get_root_dir()                  -- "/spiffs"
storage.join_path("/spiffs", "a.txt")   -- "/spiffs/a.txt"
storage.exists(p)
storage.stat(p)                         -- { name=, type="file"|"dir", size=, mtime=, mode= }
storage.mkdir(p)
storage.write_file(p, "text")           -- 覆盖写
storage.read_file(p)                    -- 整个文件读成字符串
storage.read_chunk(p, offset, len)      -- 分块读，len 默认 4096，上限 8192
storage.listdir(p)                      -- 数组，每项 { name=, type= }
storage.remove(p)
storage.rename(old, new)
storage.get_free_space()                -- { total=, free=, used= }，单位字节
```

写盘可能失败（分区满），用 `pcall` 包一层，失败就当没存。

---

## 声音：sound

```lua
local sound = require("sound")

sound.play("score")   -- 只有这 8 个：score key jump miss hit over start level
sound.beep(880, 120)  -- 频率 Hz，时长 ms
```

没有 `sound.load("xx.wav")`，不能播自定义音频。

---

## 数据：json

```lua
local json = require("json")

local s = json.encode({ a = 1, b = { 2, 3 } })
local t = json.decode('{"a":1}')
json.pretty(t)
```

---

## 联网：net / http

### net（拉数据）

```lua
local net = require("net")
local json = require("json")

if net.online() then
    local body = net.get("https://api.example.com/tiny.json")  -- 失败返回 nil, err
    if body then local t = json.decode(body) end
end
net.save("https://x/y.bin", "/spiffs/y.bin")   -- 存文件，返回 bool, err
net.base()                                      -- 服务器地址
```

`net.get` / `net.save` 是**阻塞**的，会卡住主循环。只拉几 KB 的小 JSON，
别在循环里每帧调，也别下大文件。

### http（设备当服务器）

```lua
local http = require("http")

http.start(80)                              -- 返回 bool, err
http.set_page("/", "<h1>hello</h1>")        -- 最多 8 个路径，内容存 PSRAM
http.set_content_type("text/html; charset=utf-8")
http.is_running()
http.stop()
```

同局域网用 `http://<设备IP>/` 访问。适合做"手机打开网页看设备数据"这类小工具。

---

## 硬件外设

**通用前提**：这些都要真实接线。用户没说引脚就不要猜。用完 `close()`
释放资源，否则再开同一条总线会失败。
下面示例里的引脚号（38/4/5/3/8/9…）**全是占位**，必须换成用户实际接的引脚。

### gpio

```lua
local gpio = require("gpio")
gpio.mode(4, "output")          -- "output" / "input" / "input_pullup"
gpio.write(4, 1)                -- 1/0，也接受 true/false
local v = gpio.read(4)          -- 0 / 1
```

### led（WS2812 灯带）

```lua
local led = require("led")
led.init(38, 8)                 -- 引脚, 灯珠数
for i = 0, 7 do led.set(i, 255, 0, 0) end   -- 下标从 0 开始，R,G,B
led.show()                      -- 必须调，否则不亮
led.brightness(80)              -- 0~255，影响之后 show() 的亮度
led.clear(); led.show()
led.deinit()
```

`led.set_hsv(i, h, s, v)` 可直接给色相/饱和度/亮度。

### ledc（PWM：呼吸灯、舵机、调速）

```lua
local ledc = require("ledc")
local pwm = ledc.new{ gpio = 5, frequency_hz = 5000, duty_percent = 50 }
pwm:start()
pwm:set_duty(20)                -- 0~100，单位是百分比不是计数值
pwm:set_frequency(1000)
pwm:stop(); pwm:close()
```

### adc

```lua
local adc = require("adc")
local a = adc.new(3)            -- 必须是 ADC 引脚，否则直接报错
local mv = a:read()             -- 返回毫伏（已校准），不是 0~4095
a:get_gpio()
a:close()
```

### i2c

```lua
local i2c = require("i2c")
local bus = i2c.new(0, 8, 9, 100000)      -- port, sda, scl, hz(默认 100k)
local found = bus:scan()                   -- 数组，如 { 0x3C, 0x68 }
local dev = bus:device(0x3C)               -- 可加第 3 参数指定速率

dev:read_byte(0x00)                        -- (寄存器) -> 0~255
dev:write_byte(0x01, 0x00)                 -- (值, 寄存器)
local s = dev:read(4, 0x10)                -- (长度, 寄存器) -> 字符串
dev:write({0x10, 0x20}, 0x00)              -- (数据, 寄存器)，也接受字符串
dev:address()
dev:close(); bus:close()
```

寄存器地址可以省略（不传就按无寄存器设备读写）。

### uart

```lua
local uart = require("uart")
local u = uart.new(1, 17, 18, 115200)     -- port, tx, rx, baud（引脚按实际接线）
-- 第 5 个参数可选：{ data_bits=8, parity="none"|"even"|"odd", stop_bits=1|2 }

u:write("AT\r\n")                          -- 字符串或字节数组
local n = u:available()
local line = u:read_line(128)              -- 读到换行，最多 128 字节
local raw = u:read(16)
u:flush_input()
u:close()
```

### pcnt（脉冲计数 / 旋转编码器）

```lua
local pcnt = require("pcnt")
local c = pcnt.new{
    edge_gpio = 6,
    low_limit = -32768, high_limit = 32767,   -- low 必须 <0，high 必须 >0
    glitch_ns = 1000,                          -- 可选，滤毛刺
}
c:start()
local n = c:get_count()
c:clear(); c:stop(); c:close()
```

编码器要两个信号，用 `add_channel{ edge_gpio=, level_gpio=,
pos_edge="increase", neg_edge="hold", high_level="keep", low_level="keep" }`。
`pos_edge`/`neg_edge` 取值 `hold` / `increase` / `decrease`，
`high_level`/`low_level` 取值 `keep` / `inverse` / `hold`。

### rmt（精确时序：红外、单总线）

```lua
local rmt = require("rmt")
local tx = rmt.tx{ gpio = 4, resolution_hz = 1000000 }
tx:send({ {level0=1, duration0=500, level1=0, duration1=500} })  -- 时长单位：1/resolution_hz 秒
tx:close()

local rx = rmt.rx{ gpio = 4, resolution_hz = 1000000, max_symbols = 64,
                   signal_range_min_ns = 200, signal_range_max_ns = 12000000 }
rx:receive()
local data = rx:read()
rx:close()
```

`rmt.tx` 还支持 `mem_block_symbols` `trans_queue_depth` `carrier_hz` `carrier_duty`。

### mcpwm（电机）

```lua
local mcpwm = require("mcpwm")
local m = mcpwm.new{ gpio = 5, frequency_hz = 20000, duty_percent = 0,
                     resolution_hz = 1000000 }
m:start()
m:set_duty(60)                  -- 百分比；双通道用 m:set_duty(ch, 60)
m:set_frequency(10000)
m:set_enabled(true)
m:get_channel_count()
m:stop(); m:close()
```

### environmental_sensor（DHT 温湿度）

固件里只编进了 DHT 后端。

```lua
local env = require("environmental_sensor")
local s = env.new{ type = "dht", pin = 4, sensor_type = "dht22" }
local d = s:read()              -- { temperature = 25.3, humidity = 61.2 }
local t = s:read_temperature()
local h = s:read_humidity()
s:close()
```

`sensor_type` 可取 `dht11`（默认）、`dht22`、`dht21`、`am2301`、`am2302`、`si7021`。
DHT 采样慢，两次 `read()` 至少隔 2 秒，别在每帧调。

### sci（配套 SCI 多参数传感器）

只在用户明确说接了这块传感器（I2C 地址 0x21）时用。

```lua
local sci = require("sci")
local s = sci.new(0, 8, 9)      -- port, sda, scl, 默认地址 0x21, 默认 100kHz
s:get_sku()                     -- 传感器型号字符串
s:get_keys()                    -- 参数名数组
s:get_values()                  -- 参数值数组
s:get_value(1)  s:get_unit(1)   -- 第 1 个参数的值 / 单位
local rtc = s:get_rtc()         -- { year=, month=, day=, hour=, minute=, second=, week= }
s:close()
```

---

## 后台任务：thread

```lua
local thread = require("thread")

thread.run("/spiffs/worker.lua", { n = 3 })                          -- 同步，跑完才返回
thread.start("/spiffs/worker.lua", { n = 3 }, { name = "bg" })       -- 异步
thread.list()  thread.get("bg")  thread.stop("bg", 500)
-- 跨脚本同步：thread.sync 下有 queue_create/queue_send/queue_recv/queue_delete、
-- sem_create/sem_give/sem_take/sem_delete、lock_create/lock/unlock/lock_delete
```

普通应用**用不到**：应用只会装一个 `main.lua`，没有第二个文件可跑。别为了
"后台任务"去用 `thread`，主循环里分帧处理就够了。

---

## 长按判定

`poll()` 只在按下的那一帧返回一次；要判长按就接着轮询 `down()`：

```lua
local k = keys.poll()
if k == "a" then
    local held = 0
    while keys.down() and held < 900 do
        delay.delay_ms(20)
        held = held + 20
    end
    if held >= 900 then
        -- 长按：清零 / 回主界面
    else
        -- 短按：正常操作
    end
end
```

---

## 完整示例：记账本

```lua
-- 记账本：A 记 10 元、B 记 50 元、长按 A 清零；总额存盘，重开还在
local lvgl = require("lvgl")
local keys = require("keys")
local delay = require("delay")
local storage = require("storage")

local W = lvgl.disp_hor_res()
local H = lvgl.disp_ver_res()

local DATA = storage.join_path(storage.get_root_dir(), "ledger.txt")

local total, count = 0, 0

-- 读盘：文件里就一行 "总额,笔数"
local function load()
    if not storage.exists(DATA) then return end
    local ok, text = pcall(storage.read_file, DATA)
    if not ok or type(text) ~= "string" then return end
    local t, c = text:match("^(%-?%d+),(%d+)$")
    if t then total, count = tonumber(t), tonumber(c) end
end

local function save()
    pcall(storage.write_file, DATA, string.format("%d,%d", total, count))
end

-- 界面
local root = lvgl.obj(lvgl.scr_act())
lvgl.obj_set_size(root, W, H)
lvgl.set_style_bg_color(root, lvgl.color_hex(0x101820))
lvgl.set_style_bg_opa(root, 255)
lvgl.set_style_radius(root, 0)

local title = lvgl.label(root)
lvgl.obj_set_pos(title, 0, 20)
lvgl.obj_set_size(title, W, 24)
lvgl.set_style_text_font(title, "puhui")
lvgl.set_style_text_align(title, lvgl.CENTER)
lvgl.set_style_text_color(title, lvgl.color_hex(0x8FA3B5))
lvgl.label_set_text(title, "今日支出")

local amount = lvgl.label(root)
lvgl.obj_set_pos(amount, 0, 62)
lvgl.obj_set_size(amount, W, 40)
lvgl.set_style_text_font(amount, "puhui22")
lvgl.set_style_text_align(amount, lvgl.CENTER)
lvgl.set_style_text_color(amount, lvgl.color_hex(0xFFFFFF))

local sub = lvgl.label(root)
lvgl.obj_set_pos(sub, 0, 112)
lvgl.obj_set_size(sub, W, 22)
lvgl.set_style_text_font(sub, "puhui")
lvgl.set_style_text_align(sub, lvgl.CENTER)
lvgl.set_style_text_color(sub, lvgl.color_hex(0x6B7C8C))

local tip = lvgl.label(root)
lvgl.obj_set_pos(tip, 0, H - 40)
lvgl.obj_set_size(tip, W, 22)
lvgl.set_style_text_font(tip, "puhui")
lvgl.set_style_text_align(tip, lvgl.CENTER)
lvgl.set_style_text_color(tip, lvgl.color_hex(0x55636F))
lvgl.label_set_text(tip, "A +10   B +50   长按A清零")

local function render()
    lvgl.label_set_text(amount, "¥" .. total)
    lvgl.label_set_text(sub, count .. " 笔")
end

load()
render()

while keys.game() do
    local k = keys.poll()
    if k == "a" then
        local held = 0
        while keys.down() and held < 900 do
            delay.delay_ms(20)
            held = held + 20
        end
        if held >= 900 then
            total, count = 0, 0
        else
            total, count = total + 10, count + 1
        end
        save()
        render()
    elseif k == "b" then
        total, count = total + 50, count + 1
        save()
        render()
    end
    delay.delay_ms(40)
end
```

---

## 常见坑

- `lvgl.obj_set_size` 的宽高要显式给，label 不给宽度会按内容自适应，居中会歪。
- 中文必须用 `"puhui"` 或 `"puhui22"`，默认字体没有中文字形，会显示方块。
- `storage.write_file` 写的是 SPIFFS 分区（`/spiffs`），不是 SD 卡，空间很小，
  别拿它当缓存下大文件。
- 别在循环里反复 `lvgl.obj()` 建新对象——每帧建一个，几秒后内存就满了。
  只建一次，之后用 `label_set_text` 改文字；要画动态内容用 `canvas`。
- 自己写的模块文件**必须 `return` 一个表**，忘了 return 别的文件就拿到 `true`。
- `canvas.new()` 每帧调用会耗尽 PSRAM，一块就建一次，循环里只 `fill` + 画。
- `keys.game()` 在长按 BOOT 退出时变 false，循环自然结束，不需要自己清屏。
- `adc:read()` 返回**毫伏**，不是原始计数值；写"0~4095 映射"会全错。
- `ledc:set_duty()` / `mcpwm:set_duty()` 收的是**百分比 0~100**，不是计数值。
- `led.show()` 不调灯带不亮；`led.set` 的下标从 **0** 开始。
- `sound.play` 只认那 8 个名字，写别的静默无声。
- 硬件模块用完必须 `close()` / `deinit()`，否则第二次打开同一条 I2C/UART/PWM
  会失败，而且没有明显报错。
- `net.get` 是阻塞的，"边下边刷新"做不到，先拉完再画。
