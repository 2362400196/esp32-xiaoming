# API 文档

## 基础信息

| 项目 | 值 |
|------|-----|
| Base URL | `http://<server-ip>:8088` |
| 业务 API 前缀 | `/api/v1` |
| 设备 SDK 前缀 | `/sdk`（设备自检，无 JWT） |
| 数据格式 | JSON（上传接口为 `multipart/form-data`） |
| WebSocket | `/connect_espai_node`，协议详见 [WebSocket 通信](/dev/server/ws) |
| 静态资源 | `/firmware/*`（OTA 固件）、`/emos/*`（表情包） |

## 鉴权

服务端使用 **JWT 用户认证**（管理/业务 API）+ **设备 key 认证**（WebSocket）双轨模型。

- **业务接口**：`Authorization: Bearer <JWT>` Header
- **WebSocket 设备连接**：URL 参数 `?key=`；未绑定设备自动进入绑定模式
- **无需鉴权的白名单**：`/api/health`、`/health/*`、`/api/v1/auth/*`、`/sdk/*`、`/metrics`

```bash
curl -H "Authorization: Bearer <your-jwt-token>" http://localhost:8088/api/v1/devices
```

> 插件/固件/用户管理类接口要求管理员角色（`role=admin`），普通用户访问返回 `403`。

## 响应格式

```json
// 成功
{"code": 0, "message": "ok", "data": {...}}
// 失败
{"code": 1, "message": "错误描述", "data": null}
```

### HTTP 状态码

| 状态码 | 说明 |
|--------|------|
| `200` | 请求成功（业务逻辑错误也返回 200，通过 `code` 字段区分）|
| `400` | 参数不合法 |
| `401` | 未提供 JWT Token，或 Token 无效 / 已过期 |
| `403` | 无权限（非设备所有者 / 非管理员）|
| `404` | 资源不存在 |
| `422` | 请求参数校验失败（Pydantic）|

## 用户认证

### 注册

**POST** `/api/v1/auth/register`

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `email` | string | 是 | 邮箱或手机号（唯一标识）|
| `password` | string | 是 | 密码（至少 6 位）|
| `nickname` | string | 否 | 昵称 |

```bash
curl -X POST http://localhost:8088/api/v1/auth/register \
  -H "Content-Type: application/json" \
  -d '{"email": "user@example.com", "password": "123456", "nickname": "我的设备"}'
```

### 登录

**POST** `/api/v1/auth/login`

```json
{"code": 0, "message": "ok", "data": {
  "access_token": "eyJhbGciOiJIUzI1NiIs...",
  "refresh_token": "eyJhbGciOiJIUzI1NiIs...",
  "user_id": "uuid-xxx",
  "email": "user@example.com",
  "nickname": "我的昵称"
}}
```

### 刷新与账号

| 接口 | 方法 | 说明 |
|------|------|------|
| `/api/v1/auth/refresh` | POST | 用 `refresh_token` 换新 `access_token` |
| `/api/v1/user/me` | GET | 当前用户信息 |
| `/api/v1/user/me` | PUT | 修改昵称等资料 |
| `/api/v1/user/password` | PUT | 修改密码 |

## 健康检查与监控（无需鉴权）

| 接口 | 方法 | 说明 |
|------|------|------|
| `/api/health` | GET | 健康检查 |
| `/health/live` | GET | 存活检查 |
| `/health/ready` | GET | 就绪检查 |
| `/stats` | GET | 服务统计概览 |
| `/metrics` | GET | Prometheus 指标 |

## 设备管理

### 设备列表

**GET** `/api/v1/devices`

普通用户返回自己绑定的设备，管理员返回全部设备。

```json
{"code": 0, "data": {"devices": [
  {"device_id": "5d47bb925ea440b3b", "mac": "5d47bb925ea440b3b", "name": "客厅设备",
   "device_key": "bound_xxxxxxxxxxxxxxxx", "online": true, "bound_at": 1720000000.0}
]}}
```

### 创建并绑定设备

**POST** `/api/v1/devices`

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `mac` | string | 是 | 设备 MAC（作为设备唯一 ID）|
| `key` | string | 是 | 设备连接密钥（WebSocket `?key=`）|
| `name` | string | 是 | 设备显示名称 |
| `asr_provider` | string | 否 | ASR 厂商 |
| `llm_api_key` / `llm_base_url` / `llm_model` / `llm_system_prompt` | string | 否 | 设备级 LLM 配置（不填继承 `.env`）|
| `tts_voice_type` | string | 否 | TTS 音色 ID |

### 绑定 / 解绑

| 接口 | 方法 | 说明 |
|------|------|------|
| `/api/v1/bind` | POST | 用 6 位绑定码绑定（body：`bind_code`、`name`）|
| `/api/v1/devices/{device_id}/bind` | POST | 已知设备 ID + 绑定码绑定 |
| `/api/v1/devices/{device_id}/unbind` | POST | 解绑（清空设备配置与插件 KV，在线时立即下发重置指令）|

```json
// POST /api/v1/bind 成功（device_id 返回在顶层）
{"code": 0, "message": "Device bound successfully", "device_id": "5d47bb925ea440b3b"}
```

### 设备详情

**GET** `/api/v1/devices/{device_id}`

路径参数可传 MAC / `device_key` / `device_id`，只返回**运行时状态**（完整配置见管理员接口 `/api/v1/admin/devices/{device_id}/detail`）。`data` 字段：

| 字段 | 类型 | 说明 |
|------|------|------|
| `device_id` | string | 设备 ID（MAC）|
| `name` | string | 设备名 |
| `connected` | bool | 是否在线 |
| `state` | string | 会话状态（`idle` / `asr` / `llm` / `tts`）|
| `session_id` | string | 当前会话 ID |
| `tts_playing` | bool | 是否正在播放 TTS |

> 设备不在连接注册表里时返回 `code=1` 且 `message="Device not found: ..."`。

### 设备控制

| 接口 | 方法 | 请求体 | 说明 |
|------|------|--------|------|
| `/api/v1/wakeup` | POST | `{"device_id":"..."}` | 唤醒设备 |
| `/api/v1/speak` | POST | `{"device_id":"...","text":"≤500字"}` | 播报 TTS |
| `/api/v1/stop` | POST | `{"device_id":"..."}` | 进入待机 |
| `/api/v1/devices/{device_id}/wakeup` | POST | — | 同上（路径带设备）|
| `/api/v1/devices/{device_id}/speak` | POST | `{"text":"..."}` | 同上（路径带设备）|
| `/api/v1/devices/{device_id}/action` | POST | `{"action":"weather","text":""}` | 快捷指令，**真实执行**功能（`weather` / `music` / `alarm` / `diary` / `chat`），`chat` 走完整对话 |
| `/api/v1/admin/devices/batch/wakeup` | POST | — | 批量唤醒（管理员）|
| `/api/v1/admin/devices/batch/speak` | POST | `{"text":"..."}` | 批量播报（管理员）|
| `/api/v1/admin/devices/batch/stop` | POST | — | 批量待机（管理员）|

```bash
curl -X POST http://localhost:8088/api/v1/speak \
  -H "Authorization: Bearer <token>" -H "Content-Type: application/json" \
  -d '{"device_id": "5d47bb925ea440b3b", "text": "你好，我是小明同学"}'
```

### 设备设置（保存并即时下发）

以下接口均先写库、再通过 WebSocket `update_config` 下发，设备在线时**无需重启**即可生效（服务器地址除外，写入 NVS 后重启）。

| 接口 | 方法 | 请求体 | 说明 |
|------|------|--------|------|
| `/api/v1/devices/{mac}/robot_mode` | POST | `{"enabled": true}` | 机器人模式：只显示表情，隐藏文字/图标 |
| `/api/v1/devices/{mac}/display_config` | POST | `{"robot_mode":false,"screensaver_enabled":true,"screensaver_timeout":30}` | 显示配置（机器人模式 + 屏保）|
| `/api/v1/devices/{mac}/wake_sensitivity` | POST | `{"value": 0.55}` | 唤醒灵敏度 0.4~0.9，越低越灵敏 |
| `/api/v1/devices/{mac}/vad_barge_in_enabled` | POST | `{"enabled": true}` | 实时打断开关（关闭后仅唤醒词可打断）|
| `/api/v1/devices/{mac}/ota_config` | POST | `{"enabled": true}` | 设备 OTA 开关（关闭后仍查询但服务端回复无新版本）|
| `/api/v1/devices/{mac}/server_url` | POST | `{"server_url": "ws://192.168.1.10:8088"}` | 修改设备连接的服务器地址，写入 NVS 后重启生效 |

### 设备配置（全量读取 / 部分更新）

| 接口 | 方法 | 说明 |
|------|------|------|
| `/api/v1/devices/{mac}/config` | GET | 读取设备完整配置 |
| `/api/v1/devices/{mac}/config` | POST | 部分更新（只传要改的字段，写库并热更新）|

POST 支持的主要字段（均可选）：

| 分组 | 字段 |
|------|------|
| 基础 | `name`、`key`、`asr_provider`、`llm_type`、`tts_type`、`rate_limit_rpm` |
| 开关 | `disabled_tools`、`disabled_skills`、`enabled_plugins`、`has_display` |
| LLM | `llm_api_key`、`llm_base_url`、`llm_model`、`llm_system_prompt`、`memory_enabled`、`memory_max_messages` |
| TTS | `tts_api_key`、`tts_resource_id`、`voice_type`、`speed_ratio`、`volume_ratio` |

```bash
curl -X POST http://localhost:8088/api/v1/devices/5d47bb925ea440b3b/config \
  -H "Authorization: Bearer <token>" -H "Content-Type: application/json" \
  -d '{"llm_api_key": "sk-xxx", "llm_model": "deepseek-v4-flash"}'
```

### 音量与亮度

| 接口 | 方法 | 请求体 | 说明 |
|------|------|--------|------|
| `/api/v1/devices/{mac}/volume` | GET | — | 读音量（设备在线时下发 `get_volume` 取真值，离线回退缓存）|
| `/api/v1/devices/{mac}/volume` | POST | `{"volume": 0.8}` | 设音量，范围 `0.0`~`1.0` |
| `/api/v1/devices/{mac}/brightness` | GET | — | 读亮度（`get_brightness`）|
| `/api/v1/devices/{mac}/brightness` | POST | `{"brightness": 80}` | 设亮度，整数 `0`~`100` |

### 远程 WiFi

**POST** `/api/v1/devices/{mac}/wifi`

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `ssid` | string | 是 | 新 WiFi 名称 |
| `password` | string | 否 | 新 WiFi 密码（默认空）|

下发后设备重启生效；更推荐用前面的 `/server_url` + 配网页切换网络。

### 设备级 OTA

| 接口 | 方法 | 说明 |
|------|------|------|
| `/api/v1/devices/{mac}/ota` | POST | 推送升级（带版本/bin_id 检查）|
| `/api/v1/devices/{mac}/ota/force` | POST | 强制升级（跳过检查）|
| `/api/v1/devices/{mac}/stats` | GET / POST | 设备运行统计 |

请求体（可省略，缺省按 设备配置 → 全局配置 → 本地固件 依次回退）：

```json
{"url": "http://192.168.1.100:8088/firmware/1.0.bin", "version": "1.0.0", "bin_id": "abc123", "is_official": "0"}
```

> 面向管理员的批量接口在 `/api/v1/admin/devices/{id}/ota-force` 与 `/api/v1/admin/devices/{id}/ota-check`。

### 对话历史与表情

| 接口 | 方法 | 说明 |
|------|------|------|
| `/api/v1/devices/{mac}/history` | GET | 对话历史（`?limit=20`，1~100；在线读内存，离线回退 DB）|
| `/api/v1/devices/{mac}/history` | POST | 清空对话历史 |
| `/api/v1/devices/{mac}/emotion` | POST | 推送表情到屏幕（body：`{"emotion":"快乐"}`）|

### 音色复刻

| 接口 | 方法 | 说明 |
|------|------|------|
| `/api/v1/tts/clone-voices` | GET | 复刻音色列表（`?mac=`，使用该设备的火山凭证）|
| `/api/v1/tts/clone-voices/preview` | GET | 试听 |

> MCP 服务器不再有独立 REST 接口，改为由 `mcp_manager` 插件提供工具（`list_mcp_servers` / `add_mcp_server` / `remove_mcp_server` / `toggle_mcp_server_status`），或在 App/Web 的 MCP 面板中管理。

### 设备工具

**GET** `/api/v1/tools` — 列出当前设备可用工具（带 `parameters`）。

## 本领（技能）

| 接口 | 方法 | 说明 |
|------|------|------|
| `/api/v1/skills` | GET | 本领列表（`?device_id=xxx` 返回该设备可见列表）|
| `/api/v1/skills` | POST | 创建本领 |
| `/api/v1/skills/{skill_id}` | GET / PUT / DELETE | 详情 / 更新 / 删除 |
| `/api/v1/skills/{skill_id}/toggle` | POST | 启停（query：`device_id`、`disabled`）|
| `/api/v1/skills/upload` | POST | 上传 SKILL 包 |
| `/api/v1/skills/reload` | POST | 热重载本领 |

POST `/api/v1/skills` 请求体：

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `name` | string | 是 | 本领名 |
| `description` | string | 是 | 描述 |
| `instructions` | string | 是 | 指令/提示词正文 |
| `category` / `tags` / `cap_groups` | list | 否 | 分类 / 标签 / 能力组，默认 `[]` |
| `device_id` | string | 否 | 绑定到指定设备，默认全局 |

### 本领市场

| 接口 | 方法 | 说明 |
|------|------|------|
| `/api/v1/skills/marketplace` | GET | 市场列表（支持分类/搜索）|
| `/api/v1/skills/marketplace/categories` | GET | 分类 |
| `/api/v1/skills/marketplace/mine` | GET | 我发布的 |
| `/api/v1/skills/marketplace/{slug}` | GET / DELETE | 详情 / 下架 |
| `/api/v1/skills/marketplace/publish` | POST | 发布 |
| `/api/v1/skills/marketplace/{slug}/install` | POST | 安装到本机 |

## 插件

插件是服务端能力的载体：每个插件目录含 `manifest.json`、`plugin.py`（`@tool` 注册工具），可选 `frontend/` 页面。

| 接口 | 方法 | 说明 |
|------|------|------|
| `/api/v1/plugins` | GET | 插件列表（含元信息与工具）|
| `/api/v1/plugins/installed` | GET | 已安装插件 |
| `/api/v1/plugins/optional` | GET | 可选插件（系统中带但未启用）|
| `/api/v1/plugins/updates` | GET | 可用更新 |
| `/api/v1/plugins/install` | POST | 安装插件包 |
| `/api/v1/plugins/{name}/update` | POST | 更新 |
| `/api/v1/plugins/{name}` | DELETE | 卸载 |
| `/api/v1/plugins/reload` | POST | 热重载全部插件（管理员）|
| `/api/v1/plugins/create-local` | POST | 后台新建本地插件 |
| `/api/v1/plugins/{name}/source` | GET / PUT | 读取 / 写入插件源码 |
| `/api/v1/plugins/{name}/logs` | GET / DELETE | 插件运行日志 / 清空。查询参数：`limit`、`level`、`since_seq`；响应额外带 `seq` 游标（见下）|
| `/api/v1/plugins/optional/{name}/install` | POST | 启用可选插件 |
| `/api/v1/plugins/optional/{name}/uninstall` | POST | 停用可选插件 |

### 设备维度

| 接口 | 方法 | 说明 |
|------|------|------|
| `/api/v1/devices/{device_id}/plugins` | GET | 该设备可见插件 |
| `/api/v1/devices/{device_id}/plugins` | PUT | 设置启用列表（body：`{"enabled_plugins":["memory","weather"]}`，空列表 = 全部启用）|
| `/api/v1/devices/{device_id}/plugins/{plugin_name}/config` | PUT | 写入插件配置（body：`{"config":{...}}`，仅接受 manifest 声明过的字段）|
| `/api/v1/plugins/{plugin_name}/tool/{tool_name}` | POST | 直接调用插件工具（body：`{"args":{...},"device_id":"..."}`）|

#### 插件日志的「本次窗口」游标

每条插件日志带一个全局单调递增的 `seq`。查询接口除了返回 `data`（最新在前），还会返回
当前游标 `seq`；带上 `since_seq=<游标>` 就只返回该游标之后的日志。

```jsonc
// GET /api/v1/plugins/bilibili/logs?limit=100
{ "code": 0, "message": "ok", "data": [ { "seq": 128, "time": "2026-12-09T19:40:12",
                                         "level": "info", "message": "..." } ], "seq": 128 }

// GET /api/v1/plugins/bilibili/logs?limit=100&since_seq=128   → 只返回 129 之后的新日志
```

前端就是这么做到「关掉窗口再打开，日志从零开始」的：第一次只取 `seq` 当基线、丢弃历史
（基线只存内存，不落 localStorage），之后每次带基线增量拉取。从 `plugin.log` 恢复的历史
条目 `seq` 恒为 0，所以任何基线都能把它们过滤掉；想回看历史就用不带 `since_seq` 的请求。

### 插件前端

| 接口 | 方法 | 说明 |
|------|------|------|
| `/api/v1/plugins/frontend-pages` | GET | 已注册的插件页面清单（导航用）|
| `/api/v1/plugins/{name}/frontend/{path}` | GET | 插件前端静态文件 |
| `/api/v1/plugins/{name}/content/{path}` | GET | 插件内容资源（如 app_factory 的设备图标）；设备端应用商店内容已迁到 `/api/v1/apps/device/...`|
| `/api/v1/plugins/{name}/tools` | GET | 插件工具（仅 `name` / `description`）|
| `/api/v1/plugins/theme.css` | GET | 插件注入的主题样式 |
| `/api/v1/plugins/{name}/exec` | POST | 插件前端调用后端能力 |

### 设备端应用商店（统一应用库 data/apps）

游戏与应用统一存放在 `esp-ai-server/data/apps/<app_id>/`（manifest.json +
store_meta.json + 应用脚本），由插件商店退役后的专用路由供数。设备上的
「商店」入口直接调用这些接口，不需要登录态（内网设备 HTTP 直连）。

**商店目录** `GET /api/v1/apps/device/store.json`

```json
{
  "version": 1,
  "preinstalled": ["flappy", "stack", "whack", "snake"],
  "items": [
    {
      "id": "flappy",
      "title": "像素小鸟",
      "desc": "按一下扇一次翅膀，别撞上水管",
      "tag": "游戏",
      "category": "game",
      "size": 48614,
      "preinstalled": true,
      "files": [
        {"name": "flappy.lua", "size": 10982},
        {"name": "cover_flappy.bin", "size": 37632}
      ]
    }
  ]
}
```

上架/下架只改 `data/apps/<id>/store_meta.json` 的 `published`（Web 后台应用商店
可视化管理）；`featured` 决定设备端「不允许卸载」的预装名单。`device_flat: false`
的多文件应用（如电子书）不进设备平铺视图。

**按需同步清单** `GET /api/v1/apps/device/index.json?installed=flappy,stack`

| 参数 | 说明 |
|------|------|
| `installed` | 设备已安装的应用 id（逗号分隔）。传了只下发 `menu.lua`/`store.lua` + 这些应用的文件；不传返回全量（兼容没有商店的旧固件）|
| `device` | 设备标识（紧凑 MAC，如 `AABBCCDDEEFF`）。新固件上报后，服务端把已装清单登记到 `data/apps/_device_installed.json`，供 Web 后台展示「已安装」并支持远程卸载 |

设备开机同步一次，之后装/卸应用只影响下次同步的下发内容，不会重复下载已存在的同名同大小文件。

**文件下载** `GET /api/v1/apps/device/file/<name>`（`<id>.lua` 自动映射到包内
`entry` 脚本；`titles.lua` 按 manifest 中文名动态生成）
**电子书直下** `GET /api/v1/apps/device/books/<name>`

**已装查询 / 远程卸载**（管理员 JWT）

| 接口 | 方法 | 说明 |
|------|------|------|
| `/api/v1/apps/installed/{device_id}` | GET | 查询设备已装应用快照（`reported=false` 表示该设备从未上报过，老固件）|
| `/api/v1/apps/install/{device_id}/{app_id}` | POST | 向在线设备下发 `instruct install_app`；设备拉清单校验大小后下载脚本并登记 `installed.json`。未上架 404、多文件应用 400、离线 409 |
| `/api/v1/apps/uninstall/{device_id}/{app_id}` | POST | 向在线设备下发 `instruct uninstall_app`；设备删除 `<id>.lua` 并更新 `installed.json`（封面保留）。预装（featured）应用拒绝卸载，设备离线返回 409 |

> 兼容：老固件把 URL 硬编码在 `game_mode.c` 与旧 `store.lua` 里，
> 旧路径 `/api/v1/plugins/games/content/lua/...`、`.../content/books/...`
> 由同一 handler 原样保留，老设备不升级固件也能继续同步。

### Lua 脚本在线开发（开发者页）

Web 开发者页「Lua 脚本」Tab 的后端。脚本包与应用商店共用 `data/apps/<id>/` 存储，
发布（`published=true`）后即出现在应用商店供所有设备安装。

> 通道边界：这里只出现**用户自己开发的脚本**。系统内置应用（电子书、平衡球等，
> `store_meta.builtin=true`，由 `scripts/mark_builtin_apps.py` 依 manifest.author=="系统" 标记）
> 与 featured 系统入口不进列表、不可经此通道编辑/删除/在线运行，仅通过应用商店分发安装。
> 多文件设备应用（`manifest.device_flat=false`，常驻循环）不支持在线运行。

| 接口 | 方法 | 说明 |
|------|------|------|
| `/api/v1/lua/dev/scripts` | GET | 可编辑脚本列表（排除 featured 系统入口与 builtin 系统内置应用），需 admin |
| `/api/v1/lua/dev/scripts/{id}` | GET | 脚本详情（含入口 Lua 源码 `code`） |
| `/api/v1/lua/dev/scripts` | POST | 新建：`{id, name, desc, category, code}` → 生成 manifest + `<id>.lua` + store_meta；ID 重复 409 |
| `/api/v1/lua/dev/scripts/{id}` | PUT | 保存源码/名称/分类，`{published}` 即上架/下架开关 |
| `/api/v1/lua/dev/scripts/{id}` | DELETE | 删除脚本包（先改名再删，Windows 句柄锁安全） |
| `/api/v1/lua_trigger/run` | POST | **在线运行**：`{device_id, code, timeout}` → 设备 `execute_lua` 指令执行，等待 `lua_result` 回传；需登录且设备已绑定给当前用户 |

### 插件市场

| 接口 | 方法 | 说明 |
|------|------|------|
| `/api/v1/marketplace/plugins` | GET | 市场插件列表 |
| `/api/v1/marketplace/plugins/{slug}` | GET | 详情 |
| `/api/v1/marketplace/plugins/{slug}/versions` | GET | 版本列表 |
| `/api/v1/marketplace/plugins/{slug}/download` | GET | 下载包 |
| `/api/v1/marketplace/plugins/{slug}/icon` | GET | 图标 |
| `/api/v1/marketplace/plugins/{slug}/reviews` | GET / POST | 评论列表 / 发表评论 |
| `/api/v1/marketplace/categories` | GET | 分类 |
| `/api/v1/marketplace/developer/enable` | POST | 开通开发者 |
| `/api/v1/marketplace/developer/info` / `bio` | GET / PUT | 开发者资料 |
| `/api/v1/marketplace/developer/plugins` | GET | 我发布的插件 |
| `/api/v1/marketplace/plugins/create` / `upload` | POST | 创建 / 上传新版本 |
| `/api/v1/marketplace/plugins/{slug}` | DELETE | 下架 |
| `/api/v1/marketplace/plugins/{slug}/source` | GET / PUT | 源码读写 |

## 表情包

| 接口 | 方法 | 说明 |
|------|------|------|
| `/api/v1/emos/packs/list` | GET | 表情包列表（含封面、槽位数量、归属）|
| `/api/v1/emos/packs/{pack_name}` | GET / PATCH / DELETE | 详情 / 改名与封面 / 删除 |
| `/api/v1/emos/packs/create` | POST | 创建（query：`name`）|
| `/api/v1/emos/packs/{pack_name}/upload` | POST | 上传 GIF（form-data：`file`、`name`、`size`）|
| `/api/v1/emos/upload` | POST | 兼容上传入口 |
| `/api/v1/emos/{device_id}` | GET | 设备当前表情 |
| `/api/v1/emos/active/{device_id}` | GET / POST | 读取 / 切换激活表情包（`?pack=default`）|
| `/api/v1/emos/maker/sources` | POST | 表情制作器：解析素材（视频/GIF/图片）|
| `/api/v1/emos/maker/process` | POST | 表情制作器：裁剪/缩放/生成 GIF |

标准槽位（13 个）：`happy` `sad` `angry` `sleep` `listen` `tts_ing` `music` `no` `accident` `error` `wifi` `wx_qrcode` `ap_qrcode`。

## 成长系统

| 接口 | 方法 | 说明 |
|------|------|------|
| `/api/v1/growth/diary/{device_id}` | GET | 日记列表 |
| `/api/v1/growth/diary/{device_id}/{date}` | GET | 指定日期日记 |
| `/api/v1/growth/profile/{device_id}` | GET | 用户画像 |
| `/api/v1/growth/emotions/{device_id}` | GET | 情绪趋势 |

## 闹钟与提醒

| 接口 | 方法 | 说明 |
|------|------|------|
| `/api/v1/alarm/list` | GET | 列表（query：`device_id`）|
| `/api/v1/alarm/cancel` | POST | 取消 |

## 对讲与好友

| 接口 | 方法 | 说明 |
|------|------|------|
| `/api/v1/intercom/friends` | GET | 好友列表（query：`device_id`，含在线状态）|
| `/api/v1/intercom/friends` | POST | 添加好友（body：`device_id`、`friend_device_id`、`name`）|
| `/api/v1/intercom/friends/{friend_device_id}` | PUT / DELETE | 改备注名 / 删除 |
| `/api/v1/intercom/candidates` | GET | 可添加的设备（query：`device_id`；管理员返回全部设备）|
| `/api/v1/intercom/state` | GET | 当前通话状态 |

## 微信

| 接口 | 方法 | 说明 |
|------|------|------|
| `/api/v1/wechat/pairing-code` | POST | 生成微信绑定配对码（body：`device_id`，有效期 10 分钟）|

> 绑定流程：Web 控制台生成 6 位配对码 → 微信里发送「绑定 <配对码>」→ 完成绑定。替代旧版「未绑定自动绑到第一台设备」的行为。

## 管理后台（`/api/v1/admin`）

| 分类 | 接口 | 方法 |
|------|------|------|
| 概览 | `/metrics` `/stats` `/system/info` `/logs` `/operation-logs` `/conversations` `/ws-status` | GET |
| 用户 | `/users`、`/users/{id}`（PUT/DELETE）、`/users/{id}/devices`、`/users/{id}/balance`、`/users/{id}/reset-password`、`/users/{id}/toggle-developer` | GET / POST / PUT / DELETE |
| 设备 | `/devices`、`/devices/{id}`（PUT/DELETE）、`/devices/{id}/detail`、`/devices/{id}/unbind`、`/devices/{id}/ban`、`/devices/{id}/unban`、`/devices/{id}/wakeup` | GET / POST / PUT / DELETE |
| 固件 | `/firmwares`、`/firmwares/upload`、`/firmwares/{filename}/set-active`、`/firmwares/{filename}`（DELETE）、`/devices/{id}/ota-check`、`/devices/{id}/ota-force` | GET / POST / DELETE |
| 配置 | `/settings`、`/site-settings`、`/llm-configs`（PUT `/llm-configs/{device_id}`）、`/log-level` | GET / PUT |
| 计费 | `/billing/config`、`/billing/records`、`/billing/stats`、`/billing/daily` | GET / PUT |
| 表情 | `/emojis`、`/emojis/create`、`/emojis/{name}`（PATCH/DELETE）、`/emojis/upload`、`/emojis/{pack_name}/emoji/{filename}`（DELETE） | GET / POST / PATCH / DELETE |
| 市场 | `/marketplace/plugins`、`/marketplace/reviews` | GET / PUT / DELETE |
| 任务 | `/scheduled-tasks`、`/scheduled-tasks/{id}`（DELETE） | GET / POST / DELETE |
| 备份 | `/backup`、`/backups`、`/backup/download/{filename}`、`/backup/{filename}`（DELETE）、`/export/{data_type}` | GET / POST / DELETE |

### 固件上传（`POST /api/v1/admin/firmwares/upload`）

multipart/form-data，需管理员 JWT：

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `file` | file | 是 | 固件文件（`.bin` / `.elf` / `.hex`，≤32MB）|
| `version` | string | 否 | 版本号（不填则从固件内嵌签名读取）|

服务端行为：

1. **bin_id 自动识别** — 从 app 描述符的 `app_elf_sha256` 取前 16 字节生成 32 位十六进制内容哈希，与设备 OTA 上报的 `bin_id` 一致，不再依赖 git commit。
2. **结构化签名** — 优先解析固件内嵌 `esp-ai-fw:prov=...;board=...;ver=...`，得到配网类型、板卡名与版本。
3. **分槽激活** — 按「板卡 + 配网类型」划分槽位（如 `ai_vox3+wifi`），上传新版只替换同槽位，不会覆盖其他板型的默认固件。
4. **版本保留与筛选** — 元数据原子读写，列表支持按板卡/配网类型/版本筛选与分页。

```bash
curl -X POST http://localhost:8088/api/v1/admin/firmwares/upload \
  -H "Authorization: Bearer <admin-token>" \
  -F "file=@esp32s3-xiaoming-a1b2c3d.bin" \
  -F "version=1.0.0"
```

## SDK 接口（无需鉴权）

**GET** `/sdk/query_new_ota`

| 参数 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `version` | string | 否 | 设备当前固件版本号 |
| `bin_id` | string | 否 | 设备当前固件内容哈希 |
| `is_official` | string | 否 | 是否官方版本（`0` / `1`），默认 `0` |
| `mac` | string | 否 | 设备 MAC，用于查询设备级 OTA 配置与开关 |
| `prov_type` | string | 否 | 固件配网类型：`ble`（蓝牙配网版）/ `wifi`（AP 配网版）|
| `board` | string | 否 | 板卡名（如 `ai_vox3`），用于匹配固件槽位 |

```json
{"success": true, "data": {"latest": false, "bin_url": "http://..."}}
```

**判断优先级（从高到低）**：

1. 设备级 `ota_bin_id` 与客户端 `bin_id` 比对（设备 OTA 开关关闭时直接返回无新版本）
2. 全局 `ota_bin_id`（环境变量 `OTA_BIN_ID`）与客户端 `bin_id` 比对
3. 版本号比对（设备级 > 全局）
4. 未上报 `prov_type`/`board` 的老固件回退到旧行为（取任意槽位的默认固件）

## 完整配网与绑定流程

```
1. 设备开机 → 连接 WiFi
2. 设备通过 WebSocket 连接服务器（不带 key）
3. 服务端检测设备未绑定 → 生成 6 位绑定码 → 发回设备屏幕显示 → 关闭连接
4. 用户注册/登录（POST /api/v1/auth/register + login）
5. 获取 JWT token（POST /api/v1/auth/login）
6. 输入绑定码 + 设备名称 → 绑定设备（POST /api/v1/bind）
7. 设备自动重连 → 服务端识别已绑定 → 加载 ASR/LLM/TTS/插件配置 → 正常对话
```

> 设备连接后还会注册对讲（`intercom_join`）并领取离线留言（`deliver_pending`），协议见 [WebSocket 通信](/dev/server/ws#对讲协议)。
