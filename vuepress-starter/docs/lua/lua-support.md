# 设备端 Lua：能力总览

小明同学的固件里内置了一个完整的 **Lua 5.4 运行时**。服务端可以把 Lua 脚本下发到设备上实时执行——读传感器、控硬件、画屏幕、跑自定义逻辑，甚至反过来调用服务端的 AI 能力。本文是设备端 Lua 的**能力总览**：讲清楚它能做什么、怎么执行、边界在哪。

各模块的完整 API 清单见 **[设备端 Lua：模块 API 参考](./lua-capabilities.md)**，本文不重复罗列函数签名。

::: tip 什么时候用 Lua
插件 SDK 的设备 IO（`gpio_read()` / `adc_read()` 等）适合单次原子操作；当需要**多步时序、组合逻辑、条件分支**（比如"DHT11 按协议时序读 3 次取平均"、"ADC 采样后按阈值动态调 PWM"）时，写一段 Lua 下发执行是更自然的表达方式。
:::

---

## 一、整体架构

Lua 脚本的执行是一条「服务端 → 设备 → 服务端」的往返通路：

```
插件代码 (Python)                    设备固件 (ESP32-S3)
─────────────────                    ─────────────────────
lua_execute(tool_manager, code)
        │
        │  WS instruct: execute_lua
        ▼
┌────────────────────────────────────────────────┐
│ 设备 Lua 运行时                                  │
│  · 执行队列（不阻塞 WebSocket 回调线程）           │
│  · 独立 Lua 任务（16KB 栈，Lua 5.4 解释器）       │
│  · 22 个能力模块（gpio/lvgl/i2c/ai/music…）      │
│  · 3 秒硬超时守护（阻塞 API 可自动顺延）           │
└────────────────────────────────────────────────┘
        │
        │  print 输出捕获 + 执行状态
        ▼
插件拿到 (result, status, detail)
```

几个关键设计：

- **队列化执行**：脚本进入设备端执行队列，由独立 Lua 任务消化，不会卡住 WebSocket 的音频/指令收发。
- **print 即返回值**：脚本里 `print()` 的输出被捕获回传，是脚本与插件之间最简单的数据通道（建议用 `string.format` 拼接，多参数默认以 tab 分隔）。
- **超时双保险**：设备端 3 秒硬超时兜底防脚本失控；服务端 `lua_execute` 的 `timeout`（默认 8 秒）等回传。带阻塞等待的 API（如 `ai.ask`）会自动顺延设备端预算，不会把等待中的脚本误杀。
- **`args` 传参**：设备端提供全局 `args` 表，配合 `execute_lua_file` 可把 JSON 参数传给脚本文件。

## 二、能力全景（22 个模块）

固件启动时注册 22 个 Lua 模块，按用途分六类：

| 类别 | 模块 | 一句话说明 |
|------|------|-----------|
| **系统与存储** | `system` `storage` `json` | 芯片信息/堆内存、SPIFFS 文件读写、JSON 编解码 |
| **基础硬件** | `gpio` `adc` `ledc` `led` | 数字 IO、模数转换、任意引脚 PWM、WS2812 灯带 |
| **总线与外设** | `i2c` `uart` `pcnt` `rmt` `mcpwm` | I2C 传感器、串口设备、脉冲计数、红外/自定义协议、电机/舵机 |
| **交互与显示** | `lvgl` `sci` `button` `touch` `sound` | 屏幕绘制（LVGL）、SCI 协议屏、按键、触摸、蜂鸣器 |
| **网络与并发** | `http` `net` `thread` `delay` | 设备端 HTTP 服务器、网络工具、多线程任务+同步原语、延时 |
| **AI 服务桥** | `ai` `music` | 调用服务端 TTS/LLM/插件工具/听写 ASR、本地播放网络 MP3 |

前五类跑在设备本地；最后一类 `ai` / `music` 是「设备脚本 ⇄ 服务端」的桥，让 Lua 具备了调用云端 AI 的能力——这是 Lua 能力里最有想象空间的部分。

## 三、AI 服务桥：Lua 能调用服务端了

`ai` 模块通过 WS 指令桥把服务端能力开放给设备脚本：

```lua
local ai = require("ai")

ai.tts("当前温度 25 度")                      -- 服务端 TTS 播报，立即返回
local ans = ai.ask("用一句话介绍你自己")       -- LLM 补全，阻塞返回文本
local wx  = ai.call("weather", {city = "杭州"}) -- 调用服务端插件工具（天气/微信/记忆…）
local said = ai.listen()                      -- 开麦听写，返回用户说的话
```

四个函数各走一条服务端通路，且都复用既有机制而非旁路重造：

| 函数 | 服务端通路 | 复用的机制 |
|------|-----------|-----------|
| `ai.tts` | TTS 合成 → 音频下行 | 正常播报通路（含打断、播放完成回报） |
| `ai.ask` | 当前设备配置的 LLM 网关 | 非流式补全，25s 服务端上限 |
| `ai.call` | ToolManager 插件工具 | 设备级权限、参数校验、高危熔断、缓存全部生效 |
| `ai.listen` | 流式 ASR + VAD 断句 | 对话录音通路（iat_start 开麦/watchdog 兜底），计入 ASR 计费 |

`music` 模块则是纯设备侧能力：`music.play(url)` 直接 HTTP 拉流播放 MP3（与服务端 `play_music` 指令同一通路，含歌词与播放器 UI），`music.stop()` / `music.is_playing()` 管理状态。

::: warning 阻塞调用互斥
`ai.ask` / `ai.call` / `ai.listen` 共用一把互斥锁，同一时刻只允许一个在途阻塞调用；并发发起会抛 `ai: another request in flight`。`ai.tts` 与 `music.play` 是非阻塞的，不受此限制。
:::

## 四、并发模型

默认执行是**单任务串行**的：同一时刻设备上跑一个脚本，后到的排队。需要"后台常驻"式的逻辑时，用 `thread` 模块：

```lua
local thread = require("thread")
local id = thread.start("/spiffs/scripts/worker.lua", {n = 10}, {name = "worker"})
-- 异步作业：独立 FreeRTOS 任务 + 独立 Lua 状态，最多 4 个并发
-- 配套 queue / semaphore / lock 同步原语，可安全与主脚本交换数据
```

要点：

- 每个异步作业用**独立的 Lua 状态机**，互不干扰，也不污染主脚本的 LVGL 界面状态。
- 作业仍受 3 秒硬超时约束；需要更长时间的脚本用轮询/分片的方式拆解（每轮做完一件事就返回，由插件侧驱动下一轮）。
- 还有 `game` 模式（`execute_lua` 带 game 标记）：不限时长、可被 `stop_lua` 随时中断，专为屏幕小游戏这类常驻脚本设计。

## 五、典型使用场景

结合插件 SDK，Lua 能力常见的打开方式：

**① 传感器采集与播报**（dht11_sensor 插件的做法）

```python
# 插件工具里下发 Lua：读 DHT11 三次取成功值，print 输出解析后 TTS 播报
result, status, detail = await lua_execute(tool_manager, _DHT_LUA % {"pin": pin}, timeout=5.0)
```

**② 自定义屏幕界面**：`lvgl` 模块画状态卡片、进度条、小游戏；配合 `storage` 记住界面状态，下次开机恢复。

**③ 自动化联动**：`button`/`touch` 监听物理按键，`led` 点灯带反馈，再调 `ai.call` 查天气、`ai.tts` 播报——一段脚本完成"按键 → 查询 → 播报"的完整闭环。

**④ 对话式编程（语音写脚本）**：LLM 生成 Lua 代码 → `lua_execute` 下发执行 → `print` 结果回传给模型继续迭代。设备变成"语音可编程"的终端。

## 六、事件触发：服务端事件自动执行 Lua

除了"服务端主动调 Lua"，还有反向通道：**事件触发引擎**——服务端发生某件事（微信来消息、设备上线、定时器到点）时，自动把预配置的 Lua 脚本下发到设备执行。规则持久化在数据库 `lua_triggers` 表，服务端重启自动恢复。**规则的可视化配置在 Web 控制台「自动化」页**，面向使用的完整说明见[自动化规则操作指南](/guide/app/automation)，本节侧重机制。

支持五种触发事件：

| 事件 | 说明 | 典型用法 |
|------|------|----------|
| `wechat_message` | 收到微信消息（可按文本关键词过滤） | 来消息在屏幕上弹通知、特定关键词触发自动化 |
| `device_online` | 设备上线 | 开机播报日程 / 恢复界面状态 |
| `session_start` | 语音会话开始 | 每次对话前刷新屏幕卡片 |
| `timer_interval` | 固定间隔（≥15 秒） | 每 5 分钟读传感器上报 |
| `timer_daily` | 每日定时（HH:MM，10 分钟补触发窗口） | 早安播报、整点报时 |

脚本里可以通过 **`__event` 变量**读取事件载荷（服务端自动注入）：

```lua
-- wechat_message 触发的规则脚本
local t = __event.text
if t then
  ai.tts("收到微信消息: " .. t)
end
```

管理 API（JWT 认证 + 设备归属校验，`/api/v1/lua_trigger/*`）：

| 端点 | 说明 |
|------|------|
| `GET /list?device_id=` | 查看规则（设备可空 = 全部） |
| `POST /save` | 新建/更新规则（带 `id` 即更新） |
| `POST /remove?id=` | 删除规则 |
| `POST /test?id=` | 手动触发一次，回显执行结果（忽略防抖） |
| `POST /run` | 临时脚本立即执行（不落库） |

行为细节：事件触发带**防抖**（`cooldown_seconds`）；设备离线时跳过并记日志；执行结果（status/result）写入服务端日志（`[LuaTrigger]` 前缀）便于排查。定时规则由服务端 15 秒周期的检查循环驱动，设备离线期间的 daily 到期在窗口内仍会补触发一次。

## 七、约束与最佳实践

| 约束 | 说明 | 建议 |
|------|------|------|
| 3 秒硬超时 | 超时脚本被强制终止 | 长任务拆成多轮，插件侧轮询驱动；或用 `thread` 分片 |
| 服务端默认 8s 等待 | `lua_execute(timeout=...)` 可调 | 与脚本预期时长匹配，留余量 |
| print 长度限制 | 输出超长截断（`[output truncated]`） | 返回精简数据，大结果走 `storage` 存文件 |
| 无任意文件访问 | `storage` 限定 SPIFFS 命名空间 | 持久化数据用 storage，不要依赖文件系统结构 |
| 屏幕操作需会话 | `lvgl` 与桌面 UI 共享屏幕 | 脚本结束恢复现场；游戏类用 game 模式并处理 stop |
| 两端版本配套 | 新模块（ai/music 等）需固件与服务端同时更新 | 升级脚本前确认设备固件版本 |

**权限**：插件调用 `lua_execute` 需在 `manifest.json` 的 `permissions` 中声明 `device`；`ai.call` 调用的服务端工具同样经过工具权限体系（未安装/被禁用的工具会被拒绝）。

## 八、设计取舍

为什么选 Lua 而不是别的方案：

- **够小**：Lua 5.4 解释器 + 22 模块在 ESP32-S3 上只占用有限的 Flash/RAM，不影响语音链路（唤醒/ASR/TTS 都是内存敏感型负载）。
- **够快**：解释执行 + 队列化，下发即执行，无编译烧录环节，适合"插件动态下发逻辑"的场景。
- **够安全**：设备端超时守护 + 服务端权限体系 + 无任意文件系统访问，脚本失控的爆炸半径有限。
- **够通用**：C 模块扩展成本低（一个 `luaopen_xxx` + 注册一行），硬件能力可以随固件版本持续扩充。

---

## 相关文档

- **[Lua 示例合集](./lua-examples.md)** —— 16 个可直接运行的示例，从 Hello Lua 到 AI 播报综合案例
- **[设备端 Lua：模块 API 参考](./lua-capabilities.md)** —— 25 个模块的完整函数清单与示例
- **[插件 SDK](/plugin/plugin-sdk)** —— `lua_execute` 的调用细节与设备 IO 工具
- **[插件开发教程](/plugin/plugin-dev)** —— 从零写一个插件
- **[插件沙箱机制](/plugin/sandbox)** —— 插件权限与安全模型
