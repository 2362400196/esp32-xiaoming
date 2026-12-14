# 设备能力调用（`device` 模块）

设备端一共有 **56 条 instruct 指令**（设音量、切表情、转屏幕、写文件、播音乐、装应用……）。除了给服务端下发，这些指令**全部可以由设备上的 Lua 脚本调用** —— 这一层就是 `device` 模块。

```lua
device.command("set_volume", { volume = 60 })   -- 就是这么简单
```

::: tip 指令清单只有一个来源
所有指令都注册在固件注册表（`main/commands/command_registry.c`），每条自带**能力等级**与**占用资源**。Lua 侧 `device.list()` 直接遍历这张表，服务端在设备连上时也会收到同一份清单 —— 所以**不存在「两边对不上」的情况**。

新增一条指令只需要在固件里注册（见 [固件指令参考](/dev/client/idf-commands)），Lua 与服务端会自动跟上，不需要改这里也不需要改服务端。
:::

---

## 一、三种调用方式

同一条指令有三个入口，按场景挑：

| 入口 | 谁在用 | 说明 |
|------|--------|------|
| **Lua `device.*`** | 设备端脚本（应用 / 常驻服务） | 本页重点。零网络开销，受等级与资源锁约束 |
| **Agent 工具 `device_command`** | 通用 Agent 后台自主调用 | 只允许操作「只读 + 常规」级指令，可信级一律拒绝 |
| **HTTP `POST /api/v1/devices/{device_id}/invoke`** | 调试、第三方集成 | 下发一条指令并等 2.5 秒回执，等价于原来控制台「试一下」 |

### HTTP 调试示例

```bash
# 1) 拿 token
TOKEN=$(curl -s -X POST http://127.0.0.1:8088/api/v1/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"email":"you@example.com","password":"***"}' | python -c "import sys,json;print(json.load(sys.stdin)['data']['access_token'])")

# 2) 下发一条指令（data 按固件协议：单参数传裸值，多参数传 JSON）
curl -s -X POST "http://127.0.0.1:8088/api/v1/devices/1C:29:04:D7:A6:D2/invoke" \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"command_id":"set_volume","data":{"volume":60}}'
```

返回里 `payload` 是**实际发给设备的 data**（`"60"`），`reply` 是设备回执（查询类指令才有，其它为 `null`）：

```json
{"code":0,"data":{"sent":true,"command_id":"set_volume","payload":"60","reply":null}}
```

`data` 传对象即可，服务端会按固件协议自动拆成裸值；也可以直接传 `"60"` 这样的字符串。

---

## 二、5 分钟上手

```lua
-- 设音量到 60（0~100，内部会夹到这个范围）
local ok, err = device.volume(60)
if not ok then print("失败: " .. tostring(err)) end

-- 切表情（名字必须是中文，见下方清单）
device.emotion("快乐")

-- 屏幕转 180°
device.command("set_rotation", { rotate = 180 })

-- 亮度和开关屏
device.brightness(80)
device.screen_off()
device.screen_on()

-- 在屏幕上显示一张卡片
device.card({
  card  = { w = 200, h = 90 },
  items = { { t = "label", text = "吃药提醒", align = "center", y = 30,
              color = "FFFFFF", font = "puhui" } },
})

-- 读本机 IP（同步，不走网络）
print(net.ip() or "未联网")
```

::: warning 一定接住第二个返回值
`device.command` / 所有封装都返回 `(ok, err)`。失败时 `ok = false`，`err` 是原因（等级不够、资源被占、指令不存在）。**不接 `err` 就会静默失败**，然后你只能靠猜：

```lua
local ok, err = device.command("sd_write", { path = "/sdcard/a.txt", content = "hi" })
if not ok then print("[device] " .. err) end   -- 例：sd_write busy (held by lua-app3)
```
:::

---

## 三、参数怎么传（最容易踩坑的一节）

固件的指令 handler 只认**固定形态的 `data` 字符串**，不同指令要的不一样。`device` 模块帮你做了转换，规则只有一条：

> **单键 + 标量 → 发裸值；多键 / 嵌套 / 数组 → 发 JSON 字符串。**

对照表（左列你写的，右列实际下发给设备的）：

| 脚本里写的 | 实际 data | 说明 |
|-----------|-----------|------|
| `device.command("set_volume", { volume = 60 })` | `60` | 单个数字 → 裸值 |
| `device.command("set_volume", { volume = 0.6 })` | `0.6` | 也支持 0.0~1.0 系数 |
| `device.command("set_brightness", { brightness = 80 })` | `80` | |
| `device.command("set_rotation", { rotate = 180 })` | `180` | |
| `device.command("set_emotion", { emotion = "快乐" })` | `快乐` | 单个字符串 → 裸值 |
| `device.command("sd_list", { path = "/sdcard" })` | `/sdcard` | |
| `device.command("status_led", { state = "on" })` | `on` | |
| `device.command("sd_write", { path = "…", content = "…" })` | `{"path":"…","content":"…"}` | 多个键 → JSON |
| `device.card({ card = {...}, items = {...} })` | `{"card":{…},"items":[…]}` | 嵌套 → JSON |
| `device.command("set_rotation", "180")` | `180` | 也可以直接传字符串 |
| `device.command("clear_screen")` | 无 data | 无参数指令 |

::: danger 两个曾经真实坑过人的写法

**1）不要把整个 JSON 当字符串再套一层**

```lua
device.command("set_volume", '{"volume":60}')   -- 旧固件会把这个字符串直接 atoi → 0
```
现在（固件 v2 起）Lua 桥会识别单键 JSON 并拆包，音量正确变成 60；老固件上则会变成 0 或 100。**升级固件**是唯一彻底的解法。

**2）不要用 JSON 的冒号写 Lua 表**

```lua
device.command({"volume": 60})     -- ❌ 语法错误（而且漏了指令名）
device.command("set_volume", { volume = 60 })   -- ✅
```
:::

---

## 四、常用封装

这些函数等价于某个指令，但参数是普通数字/字符串，写起来更顺手：

| 封装 | 等价指令 | 参数 |
|------|----------|------|
| `device.volume(n)` | `set_volume` | 0~100 整数 |
| `device.volume_up()` / `volume_down()` | `add_volume` / `subtract_volume` | — |
| `device.get_volume()` | `get_volume` | —（见第七节：拿不到数值） |
| `device.brightness(n)` | `set_brightness` | 0~100 整数 |
| `device.get_brightness()` | `get_brightness` | — |
| `device.screen_on()` / `screen_off()` | `screen_on` / `screen_off` | — |
| `device.emotion("快乐")` | `set_emotion` | 中文表情名 |
| `device.card{tbl}` | `show_card` | 卡片描述表 |
| `device.write_file(path, content)` | `sd_write` | 路径 + 文本 |
| `device.list_files()` | `sd_list` | 根目录 |
| `device.clear_screen()` | `clear_screen` | — |
| `device.refresh_launcher()` | `refresh_launcher` | — |
| `device.battery()` | `get_battery` | — |
| `device.get_ip()` | `get_ip` | — |
| `device.stop_music()` | `stop_music` | — |
| `device.restart()` | `restart` | **等级 2** |

没有封装的指令直接用 `device.command(id, params)` 即可，能力完全一样（封装内部就是走这条路径，等级与资源检查一字不差）。

---

## 五、全部指令清单

::: tip 标记含义
- **有回执**：设备会回一条 `device_state_result`（查询类、SD 操作、状态灯）。
- **内部**：会话/播放过程中由服务端自动下发，**不要手动调用**，手动调没有可观察效果。
- **占用资源**：执行时会占用该资源，可与 `device.claim()` 配合做冲突检测。
:::

<!-- 只读（等级 0） -->
| 指令 | 占用资源 | data | 说明 | 标记 |
|------|----------|------|------|------|
| `clear_screen` | 屏幕 | — | 清空字幕 | — |
| `daemon_list` | — | — | 列出常驻脚本 | — |
| `get_battery` | — | — | 读取电量 | 有回执 |
| `get_brightness` | — | — | 读取屏幕亮度 | 有回执 |
| `get_ip` | — | — | 读取 IP | 有回执 |
| `get_volume` | — | — | 读取音量 | 有回执 |
| `lyric_line` | — | — | 推送歌词行 | 内部 |
| `music_gen_ing` | — | — | 音乐生成中 | 内部 |
| `music_meta` | — | — | 音乐元信息 | 内部 |
| `on_iat_cb` | — | {"text": ""} | 显示识别结果 | 内部 |
| `on_llm_cb` | — | {"text": ""} | 显示回复文本 | 内部 |
| `on_tool_status` | — | {"message": ""} | 工具状态提示 | 内部 |
| `sd_list` | — | {"path": "/"} | 列出目录 | 有回执 |
| `sd_read` | — | {"path": "/sdcard/demo.txt"} | 读文件 | 有回执 |
| `tts_duration` | — | — | TTS 时长同步 | 内部 |
| `tts_subtitle` | — | — | TTS 字级时间戳 | 内部 |

<!-- 常规（等级 1，默认） -->
| 指令 | 占用资源 | data | 说明 | 标记 |
|------|----------|------|------|------|
| `add_volume` | 音频 | {"volume": 10} | 音量调大 | — |
| `bt_speaker_connect` | — | — | 连接蓝牙音箱 | — |
| `bt_speaker_disconnect` | — | — | 断开蓝牙音箱 | — |
| `config_updated` | — | — | 配置已变更（触发重连） | 内部 |
| `daemon_start` | — | {"name": "demo", "path": "/sdcard/apps/demo.lua"} | 把脚本转为常驻执行 | — |
| `daemon_stop` | — | {"name": "demo"} | 停止常驻脚本 | — |
| `execute_lua` | — | {"code": "print(1)"} | 执行 Lua 片段 | — |
| `execute_lua_file` | — | {"path": "/sdcard/apps/x.lua"} | 执行 Lua 文件 | — |
| `game_mode` | — | {"action": "exit"} | 进入/退出游戏模式 | — |
| `install_app` | 存储 | `{"id": "snake"}` | 安装应用到设备（data 为裸 app id） | — |
| `intercom_iat_result` | — | — | 对讲识别结果 | 内部 |
| `lua_ai_response` | — | — | 回填 AI 请求结果 | 内部 |
| `music_end` | 音频 | — | 音乐播放结束 | 内部 |
| `play_music` | 音频 | {"url": ""} | 播放音乐 | — |
| `refresh_emo` | 屏幕 | — | 重新下载表情包（不改当前表情） | — |
| `refresh_launcher` | 屏幕 | — | 重建桌面图标 | — |
| `screen_off` | 屏幕 | — | 关闭背光 | — |
| `screen_on` | 屏幕 | — | 点亮背光 | — |
| `sd_download` | 存储 | {"url": "", "path": "/sdcard/x.bin"} | 下载文件到 SD | 有回执 |
| `sd_write` | 存储 | {"path": "/sdcard/demo.txt", "content": "hi"} | 写文件 | 有回执 |
| `set_brightness` | 屏幕 | {"brightness": 60} | 设置屏幕亮度 | — |
| `set_emotion` | 屏幕 | {"emotion": "快乐"} | 切换表情（立即生效） | — |
| `set_rotation` | 屏幕 | {"rotate": 180} | 设置屏幕旋转 0/90/180/270 | — |
| `set_volume` | 音频 | {"volume": 60} | 设置音量（0-100） | — |
| `show_bind_code` | 屏幕 | — | 显示绑定码 | — |
| `show_card` | 屏幕 | {"card": {"w": 200, "h": 90}, "items": [{"t": "label", "text": "Hi", "align": "center", "y": 30, "color": "FFFFFF", "font": "puhui"}]} | 渲染卡片（20 秒后自动消失，ttl:0 常驻） | — |
| `show_wx_bind_qr` | 屏幕 | — | 显示微信绑定码 | — |
| `show_wx_qrcode` | 屏幕 | — | 显示微信二维码 | — |
| `status_led` | 屏幕 | {"state": "on"} | 状态灯开关 | 有回执 |
| `stop_lua` | — | — | 停止 Lua 脚本 | — |
| `stop_music` | 音频 | — | 停止音乐 | — |
| `subtract_volume` | 音频 | {"volume": 10} | 音量调小 | — |
| `uninstall_app` | 存储 | `{"id": "snake"}` | 从设备卸载应用 | — |
| `wechat_bind_success` | 屏幕 | — | 微信绑定成功提示 | — |
| `wechat_msg` | 屏幕 | — | 显示微信消息 | — |

<!-- 可信（等级 2） -->
| 指令 | 占用资源 | data | 说明 | 标记 |
|------|----------|------|------|------|
| `factory_reset` | — | — | 恢复出厂（不可逆） | — |
| `ota_update` | — | {"url": ""} | 固件升级 | — |
| `restart` | — | — | 重启设备 | — |
| `sd_delete` | 存储 | {"path": "/sdcard/demo.txt"} | 删除文件（不可逆） | 有回执 |
| `update_config` | — | {"key": "", "value": ""} | 改写设备配置 | — |

---

## 六、权限等级

每条指令有一个等级，脚本有一个当前等级，**等级不够就拒绝执行**：

| 等级 | 含义 | 例子 |
|------|------|------|
| **0 只读** | 只看不动，永远安全 | `get_volume`、`sd_list`、`clear_screen` |
| **1 常规**（脚本默认） | 可逆的日常操作 | `set_volume`、`show_card`、`set_emotion`、`sd_write` |
| **2 可信** | 不可逆或影响可用性 | `restart`、`factory_reset`、`ota_update`、`sd_delete`、`update_config` |

```lua
print(device.level())        -- 当前等级，默认 1

local ok, err = device.command("restart")
-- ok = false
-- err = "restart needs level 2, current level 1"

device.set_level(2)          -- 提权后才能调（存在 NVS，重启保留）
```

`device.list()` 返回**以指令 id 为键**的表（注意用 `pairs`，不是 `ipairs`）：

```lua
for id, c in pairs(device.list()) do
  print(id, c.level, c.allowed, c.resource or "-", c.desc or "")
end
```

::: warning 这不是安全边界
`set_level` 就在脚本能调的范围内，脚本可以自己给自己提权。它的作用是**防手滑**（避免脚本顺手删文件、重启设备），不是防恶意代码。

如果以后要让第三方脚本上架，真正需要的是「由用户/服务端授权的提权」，那是另一件事，目前没有做。
:::

---

## 七、查询类指令：回执去哪儿了

这是一个**必须知道**的机制：

```
脚本 device.command("get_volume")
      ↓
设备执行 → 把 volume=60 发回【服务端】
      ↓
服务端用它回答控制台 / Agent 工具 / HTTP invoke
      ↓
❌ 不会转发回设备 → 脚本收不到这条回执
```

所以：

```lua
local ok = device.get_volume()   -- ok = true 表示"指令发出去了"，不是"拿到了音量"
```

**想拿到值有三个办法**：

| 想要的值 | 脚本里怎么做 |
|----------|--------------|
| 本机 IP / 联网状态 / 服务器地址 | `net.ip()`、`net.online()`、`net.base()`（同步读本地网卡） |
| 自己刚设过的音量 / 亮度 | 自己存进变量，别去查 |
| 电量、信号等只能设备侧采集的值 | 让服务端工具去查（Agent 的 `get_battery` / `get_ip`），或用 HTTP `invoke` 看 `reply` |

---

## 八、接收服务端下发的指令

`device.on(id, fn)` 在**服务端把某条指令发给这台设备时**触发：

```lua
-- 有人（语音/控制台/别的插件）调了音量，脚本也跟着同步一次
device.on("set_volume", function(id, data)
  print("音量被外部改为", data)     -- data 是裸值字符串，如 "60"
end)

device.on("show_card", function(id, data)
  print("收到卡片:", data)          -- data 是 JSON 字符串
end)
```

配套 API：

| API | 作用 |
|-----|------|
| `device.on(id, fn)` | 订阅某条指令，`fn(id, data)`；`data` 为原样字符串（可能为 nil） |
| `device.off(id)` | 取消订阅 |
| `device.poll()` | 处理队列里的事件，返回处理条数 |
| `device.wait(ms)` | 让出 CPU 并顺延脚本超时预算（常驻脚本靠它保活） |

::: tip 事件是队列化的
WebSocket 任务只把消息**拷进环形队列**（深度 12），不直接调 Lua。脚本必须自己 `device.poll()`（或 `device.wait()`）才会收到回调 —— 死循环里不调它，事件会一直堆积到丢。
:::

::: warning 12 条内部指令不要手动发
`on_iat_cb`、`on_llm_cb`、`tts_duration`、`tts_subtitle`、`on_tool_status`、`music_gen_ing`、`music_meta`、`lyric_line`、`music_end`、`config_updated`、`lua_ai_response`、`intercom_iat_result` —— 这些由会话流程自己下发，脚本发出去只会打乱当前会话的显示/字幕。
:::

---

## 九、资源占用（避免脚本和语音抢屏）

脚本要独占屏幕（比如自己全屏绘图）时，先占住，别人就画不上来了：

```lua
local ok, holder = device.claim("display", 60000)   -- 占 60 秒
if not ok then
  print("屏幕被占着: " .. holder)                   -- 如 lua-a1b2c3
end

-- …画点东西…

device.release("display")     -- 用完一定要还
```

- 资源名：`display`、`audio`、`storage`、`mic`、`gpio`、`net`
- 被占用时，其它脚本/Agent 调相关指令会直接失败：`set_volume busy (held by lua-a1b2c3)`
- `device.resources()` 查看全部资源的占用情况
- `device.name("我的脚本")` 给自己起名，冲突时对方看到的就是这个名字

不占资源时脚本之间不会互相阻塞 —— 只有显式抢占才生效，这个设计是为了「不打扰」。

---

## 十、常驻脚本（daemon）

普通脚本跑完就退出（3 秒硬超时）。需要长期驻留的用常驻形态：

```lua
-- 脚本里用 device.wait() 续命，用 device.stopping() 判断要不要退出
device.name("ticker")
while not device.stopping() do
  device.volume(60)
  if device.wait(1000) == false then break end
end
print("bye")
```

从服务端/控制台转成常驻：`daemon_start`、`daemon_stop`、`daemon_list`（`{"name": "...", "path": "/sdcard/apps/x.lua"}`）。这也可以直接在脚本里调：

```lua
device.command("daemon_start", { name = "ticker", path = "/sdcard/apps/ticker.lua" })
```

::: tip 让脚本能被 Agent 调用
开发者中心写好的脚本会自动注册成 Agent 工具（`lua_script_<脚本id>`），在 Agent 编辑页的「**我的脚本**」分组里勾选即可。执行方式是读源码 → 下发到设备跑 → 把 `print` 输出交给 Agent 继续推理，所以改完脚本立刻生效，不需要重新安装。
:::

---

## 十一、排错清单

| 现象 | 原因 | 怎么做 |
|------|------|--------|
| 「已下发，但设备没反应」 | ① 这条指令本来**不回执**（`screen_on`、`set_volume`、`set_emotion`…）② 它是**内部指令** ③ 设备不在线 / 忙 | 看第五节「标记」列；效果用眼睛/耳朵确认 |
| 设音量 60，结果变成 **100** | 旧固件的 Lua 桥把 `{"volume":60}` 整串当 data，解析失败回落默认值 1.0 | 升级固件；或传 `device.volume(60)` 并用 `err` 检查 |
| 执行后**黑屏，只能重新上电** | 旧固件 `show_card` 会先铺一张全屏不透明黑底 | 升级固件（现在默认不铺黑底、20 秒自动清除、`clear_screen` 可清） |
| 旋转**不生效** | 传了 `1`、`45` 这类值；或旧固件被 SLPOUT 抢走了 MADCTL | 用 `0/90/180/270`（非 90 倍数会四舍五入） |
| 切表情却变成了**下载表情包** | 用了 `refresh_emo`（那是重新拉 GIF） | 用 `set_emotion` / `device.emotion("快乐")` |
| 表情不生效 | 名字用了英文或不在表里 | 可用：联网中、请配网、发生错误、聆听中、说话中、休息中、唱歌中、无情绪、快乐、伤心、愤怒、意外、否定 |
| `get_brightness` 永远回 **0** | 历史脏值被写进了 NVS（旧固件把非法参数存成了 0） | 下发 `set_brightness=100` 一次即可把 NVS 修回正常 |
| `device.command` 报 `unknown command` | 指令名拼错，或该指令在当前固件里没注册 | `for id in pairs(device.list()) do print(id) end` |

---

## 十二、想新增一条能力

只需要改固件，一处即可（Lua、服务端、Agent 工具全部自动跟上）：

```c
static command_entry_t cmd_my_feature = {
    .type = "instruct", .command_id = "my_feature",
    .handler = cmd_my_feature,
    .description = "我的新能力",
    .cap = CMD_CAP_STANDARD,          // 0 只读 / 1 常规 / 2 可信
    .resource = CMD_RES_DISPLAY,      // 可省略
};
```

完整步骤（注册位置、参数解析、回执格式、等级怎么定）见 [固件指令参考](/dev/client/idf-commands)。