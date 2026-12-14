# 固件指令参考

客户端固件的所有服务端指令都走同一套 **注册表 + 三层分发** 机制：在 `commands/` 下新建 `.c` 文件即可扩展，核心代码零改动。本文列出指令的注册机制与新增步骤；每条指令还会带上**能力等级**与**占用资源**，设备连上时会把整份清单上报给服务端（见文末「能力等级与清单上报」）。

## 分发架构

```
WebSocket 收到消息
   │
   ├─ 文本帧 → cJSON 解析 → 取 type
   │     ├─ instruct        → commands_dispatch(type, command_id, json)
   │     ├─ hardware-fns    → 硬件 IO 控制
   │     ├─ emotion         → 表情切换
   │     ├─ play_audio      → TTS 音频播放
   │     └─ session_*       → 会话状态管理
   │
   └─ 二进制帧 → TTS 音频帧（会话ID + 状态 + PCM）
```

`commands_dispatch(type, command_id, json)` 在注册表链表中按 `type` + `command_id` 精确匹配，命中后调用 `handler(cJSON *json)`：

```c
typedef struct command_entry {
    const char *type;                  // 如 "instruct"
    const char *command_id;            // 如 "on_iat_cb"
    esp_err_t (*handler)(cJSON *json); // 处理函数
    const char *description;           // 调试用描述
    uint8_t cap;                       // 能力等级 CMD_CAP_*（未填 → 注册时归一为常规）
    const char *resource;              // 占用资源（display/audio/storage/mic/gpio/net），可空
    struct command_entry *next;
} command_entry_t;
```

指令文件的注册函数在 `main.c` 初始化阶段显式调用（ESP-IDF 静态库里 `REGISTER_COMMAND` 宏的 constructor 可能不生效，所以各模块都提供显式的 `register_xxx_commands()`）。

多数指令的 `data` 字段是字符串；需要结构化参数时 `data` 内放 JSON 字符串或对象，处理器内部再解析。

## 指令清单

### 回调与字幕 · `callback_commands.c`

| command_id | data | 说明 |
|-----------|------|------|
| `on_iat_cb` | 识别文本 | ASR 识别结果，触发字幕显示并重置 LLM 文本缓冲 |
| `on_llm_cb` | LLM 文本块 | LLM 流式回复，进入 TTS 字幕同步 |
| `tts_duration` | 毫秒数 | TTS 总时长，用于播放进度与字幕节拍 |
| `tts_subtitle` | 字级时间戳 JSON | 逐字/逐词时间戳，驱动高亮字幕 |
| `on_tool_status` | 提示文本 | 工具调用状态，仅显示在状态栏，不进入 TTS |
| `music_gen_ing` | — | 音乐创作中状态（显示等待动画） |
| `clear_screen` | — | 清空屏幕字幕 |

### 音频与音乐 · `audio_commands.c`

| command_id | data | 说明 |
|-----------|------|------|
| `play_music` | 播放参数 JSON | 开始网络音乐播放 |
| `stop_music` | — | 停止网络音乐播放 |

### 歌词与元数据 · `lyric_commands.c`

| command_id | data | 说明 |
|-----------|------|------|
| `music_meta` | 元数据 JSON | 曲名/歌手/封面/总时长 |
| `lyric_line` | 歌词行 JSON | 当前行歌词（含时间轴） |
| `music_end` | — | 音乐播放结束 |

### 音量 · `volume_commands.c`

| command_id | data | 说明 |
|-----------|------|------|
| `set_volume` | `0.0`~`1.0` | 设置音量 |
| `add_volume` | 增量 | 增大音量 |
| `subtract_volume` | 增量 | 减小音量 |
| `get_volume` | — | 查询音量，回 `device_state_result`：`volume=60` |

### 显示与屏幕 · `display_commands.c`

| command_id | data | 说明 |
|-----------|------|------|
| `set_brightness` | `0`~`100` | 设置屏幕亮度 |
| `get_brightness` | — | 查询亮度，回 `brightness=80` |
| `screen_off` | — | 关屏（关背光） |
| `screen_on` | — | 亮屏（恢复关屏前亮度） |
| `status_led` | `on` / `off` | 状态灯总开关，回 `status_led=on` |
| `show_card` | 卡片 JSON | 通用卡片渲染（天气/时间等结构化信息） |
| `refresh_emo` | — | 刷新表情包（重新下载/加载 GIF） |
| `set_rotation` | `0` / `90` / `180` / `270` | 硬件级旋转（MADCTL） |

### 设备配置 · `config_commands.c`

| command_id | data | 说明 |
|-----------|------|------|
| `update_config` | 键值对 JSON | 写入 NVS（`esp-ai-kv`），部分项即时生效 |
| `config_updated` | — | 配置已变更，设备自动重连使新配置生效 |

`update_config` 支持并即时生效的字段：

| 字段 | 值 | 生效方式 |
|------|-----|----------|
| `volume` | `0.0`~`1.0` | 立即调音量 |
| `robot_mode` | `true` / `false` | 立即切换（只显示表情） |
| `wake_sensitivity` | `0.4`~`0.9` | 立即更新 WakeNet 阈值 |
| `vad_barge_in_enabled` | `true` / `false` | 立即切换实时打断 |
| `screensaver_enabled` | `true` / `false` | 立即生效 |
| `screensaver_timeout` | 秒 | 立即生效 |
| `power_save_enabled` / `power_save_dim_sec` / `power_save_off_sec` | `true/false` / 秒 / 秒 | 立即生效 |
| `ext4` / `ext5` / `ext6` | 协议 / 主机 / 端口 | 写入 NVS，重启后连新服务器 |

### 绑定与账号 · `bind_commands.c`

| command_id | data | 说明 |
|-----------|------|------|
| `show_bind_code` | 6 位绑定码 | 屏幕显示绑定码 |
| `show_wx_qrcode` | 二维码 URL/内容 | 显示微信登录二维码 |
| `wechat_msg` | 消息文本 | 显示微信消息（微信通道对话） |
| `wechat_bind_success` | — | 微信绑定成功提示 |
| `factory_reset` | — | 恢复出厂设置（清 NVS 并重启） |
| `restart` | — | 重启设备 |

### Lua 与游戏 · `lua_commands.c`

| command_id | data | 说明 |
|-----------|------|------|
| `execute_lua` | Lua 源码 | 执行 Lua 代码（改缓冲区 / 画图 / 清屏 / 控制硬件） |
| `execute_lua_file` | 文件路径 | 执行 Lua 文件（SD 卡或 SPIFFS） |
| `stop_lua` | — | 停止当前 Lua 执行 |
| `game_mode` | `enter` / `exit` / 文件路径 | 进入/退出游戏模式，或直接运行指定游戏 |
| `lua_ai_response` | JSON（req_id/op/结果） | Lua `ai.*` 调用服务端 AI 的回执，按 req_id 配对唤醒等待中的脚本 |

### 应用商店 · `game_mode.c`

应用商店的远程安装/卸载指令在 `game_mode.c` 中注册（不在 `commands/` 目录），与开机同步共用一套下载链路：

| command_id | data | 说明 |
|-----------|------|------|
| `install_app` | 应用 id（`[a-z0-9_]`） | 拉清单校验大小后下载 `<id>.lua` 到同步目录，登记 `installed.json` |
| `uninstall_app` | 应用 id | 删除 `<id>.lua`（SD 卡与内置存储都处理，封面保留），从 `installed.json` 移除 |

### SD 卡 · `sd_commands.c`

| command_id | data | 说明 |
|-----------|------|------|
| `sd_list` | 目录路径（空或 `/` 为根） | 列目录，回 `sd_list=path=/sdcard;item=name\|file\|size;...;count=N` |
| `sd_read` | 文件路径 | 读文本文件，回 `sd_read=path=...;size=...;read=...;truncated=0;content=...` |
| `sd_write` | `{"path":"...","content":"...","append":false}` | 写文本文件，回 `sd_write=ok` / `error` |
| `sd_download` | `{"url":"...","path":"..."}` | 从服务器下载文件到 SD 卡，回 `sd_download=ok` |

> 所有 SD 路径都限制在 `/sdcard` 下，拒绝 `..`；单次最多返回 40 个目录项、读取 1500 字节、写入 4096 字节，超出会截断（`truncated=1`）。

### 传感器与网络 · `battery_commands.c` / `network_commands.c`

| command_id | data | 说明 |
|-----------|------|------|
| `get_battery` | — | 回 `battery=88,voltage=4227,charging=1,full=0`；板型不支持时 `battery=unknown` |
| `get_ip` | — | 回 `ip=192.168.31.123,mac=28:84:85:5A:23:D4,ssid=MyWiFi,rssi=-52`；未联网 `ip=none` |

### OTA · `ota_commands.c`

| command_id | data | 说明 |
|-----------|------|------|
| `ota_update` | `{"url":"http://...","version":"1.2.0"}` | 强制升级：下载固件、显示进度页、切换分区并重启 |

### 对讲 · `intercom_commands.c`

| command_id | data | 说明 |
|-----------|------|------|
| `intercom_iat_result` | 识别文本 | 对讲听写模式的识别结果，设备端确认后作为文字留言发出 |

## 设备 → 服务端回执

查询类指令统一用一条回执格式，服务端按 `key=value` 解析：

```json
{"type": "instruct", "command_id": "device_state_result", "data": "battery=88,voltage=4227,charging=1,full=0"}
```

| 前缀 | 来源指令 | data 示例 |
|------|----------|-----------|
| `volume=` | `get_volume` | `volume=60` |
| `brightness=` | `get_brightness` | `brightness=80` |
| `status_led=` | `status_led` | `status_led=on` |
| `battery=` | `get_battery` | `battery=88,voltage=4227,charging=1,full=0` |
| `ip=` | `get_ip` | `ip=192.168.31.123,mac=...,ssid=...,rssi=-52` |
| `sd_list=` / `sd_read=` / `sd_write=` / `sd_download=` | `sd_*` | 见上表 |

## 新增一条指令

### 1. 新建指令文件

在 `main/commands/` 下创建 `my_commands.c`（CMake 用 GLOB 自动收集，无需改 CMakeLists）：

```c
#include "command_registry.h"
#include "esp_log.h"
#include "cJSON.h"

static const char *TAG = "cmd_my";

static esp_err_t cmd_my_hello(cJSON *json)
{
    cJSON *data = cJSON_GetObjectItem(json, "data");
    const char *who = cJSON_IsString(data) ? data->valuestring : "world";
    ESP_LOGI(TAG, "hello %s", who);
    return ESP_OK;
}

void register_my_commands(void)
{
    static command_entry_t entries[] = {
        {.type = "instruct", .command_id = "my_hello",
         .handler = cmd_my_hello, .description = "示例指令",
         .cap = CMD_CAP_STANDARD},        // 不填也是常规，显式标注意图更清楚
    };
    for (size_t i = 0; i < sizeof(entries) / sizeof(entries[0]); i++) {
        command_registry_add(&entries[i]);
    }
}
```

### 2. 声明并注册

在 `config.h` 里声明 `void register_my_commands(void);`，在 `main.c` 初始化阶段调用。各模块统一采用「静态数组 + 循环 `command_registry_add()`」的写法（`volume_commands.c`、`lyric_commands.c` 即此模式），避免依赖 constructor 段。

### 3. 服务端下发

```python
await send_device_command(tool_mgr, "my_hello", "小明")
```

对应的 WS 帧：

```json
{"type": "instruct", "command_id": "my_hello", "data": "小明"}
```

### 4. 调试

串口里调用 `commands_list()` 可打印所有已注册指令（type / command_id / description），确认新指令是否注册成功。

> 约定：`command_id` 用下划线小写；查询类指令请沿用 `device_state_result` 回执格式，方便服务端统一解析。

---

## 能力等级与清单上报

### 三个等级

注册时用 `.cap = CMD_CAP_*` 标注后果可逆性，Lua 与服务端都以它为准：

| 宏 | 对外等级 | 含义 | 例子 |
|----|---------|------|------|
| `CMD_CAP_READONLY` | 0 | 只看不动 | `get_volume`、`sd_list`、`clear_screen` |
| `CMD_CAP_STANDARD` | 1 | 可逆的日常操作（**默认**） | `set_volume`、`show_card`、`sd_write` |
| `CMD_CAP_TRUSTED` | 2 | 不可逆或影响可用性 | `restart`、`factory_reset`、`ota_update`、`sd_delete` |

**忘记标注 = 常规**。结构体存储值用「对外等级 + 1」，`0` 专门留给"未指定"，注册时由 `command_registry_add()` 归一化到常规 —— 这样漏标既不会把写操作错当只读放行，也不会把日常指令锁死在可信级。

### 占用资源

`.resource = CMD_RES_DISPLAY` 等，用于脚本的 `device.claim()` 冲突检测：

| 宏 | 值 |
|----|----|
| `CMD_RES_DISPLAY` | `display` |
| `CMD_RES_AUDIO` | `audio` |
| `CMD_RES_STORAGE` | `storage` |
| `CMD_RES_MIC` | `mic` |
| `CMD_RES_GPIO` | `gpio` |
| `CMD_RES_NET` | `net` |

### 清单只有一个来源

`command_registry_export_json("instruct")` 会把注册表导出成数组，设备连上后以 `device_commands` 消息上报：

```json
{"type":"device_commands","data":[
  {"id":"set_volume","lv":1,"res":"audio","desc":"设置音量"},
  {"id":"restart","lv":2,"desc":"重启设备"}
]}
```

服务端收到后以它为准（能力页已下线，但 Agent 的 `device_command` 工具、HTTP `invoke` 接口的校验都来自这份清单）；设备不在线或老固件不上报时回退到服务端内置兜底清单。

**这意味着新增一条指令只需改固件一处**：Lua 的 `device.list()` 与调用鉴权、服务端的指令校验都会自动跟上，不用再去别处同步第二份表。

设备端脚本怎么用这些指令，见 [设备能力调用（device 模块）](/lua/lua-device)。
