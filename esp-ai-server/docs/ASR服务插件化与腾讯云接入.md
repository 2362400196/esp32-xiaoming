# ASR 服务插件化与腾讯云接入

## 一、设计原则

语音链路的三种能力（ASR / LLM / TTS）统一走"服务插件"：

- **一切皆插件**：每种能力都由插件实现，插件在 `manifest.json` 里用
  `provides` 声明自己能提供哪些 provider，例如：

  ```json
  { "provides": { "asr": ["tencent"] } }
  ```

- **系统核心插件**：`author = "system"` 且提供 `asr` / `llm` / `tts` 的插件
  视为系统核心插件（火山 ASR、火山 TTS、OpenAI 兼容 LLM/DeepSeek），
  随服务器分发、**不可卸载**，UI 中也不显示卸载按钮。
- **可插拔提供商**：其余提供商插件（如腾讯云 ASR `asr_tencent`）可安装、可卸载，
  卸载后该 provider 即从可用列表消失。

## 二、目录与清单

```
src/plugins/asr_tencent/
├── manifest.json
└── plugin.py
```

`manifest.json` 关键字段：

| 字段 | 说明 |
|---|---|
| `id` | 必须等于目录名（`asr_tencent`），工具名以它为前缀 |
| `author` | 非 `system` → 可卸载的第三方/可选提供商 |
| `permissions` | 至少 `network`（WebSocket / HTTP） |
| `provides.asr` | `["tencent"]`，即设备配置里的 `asr_provider` 取值 |
| `config_fields` | 供管理端渲染配置项（AppID / SecretID / SecretKey / 引擎） |

## 三、工具契约

框架按 `<插件名>_<动作>` 查找工具，ASR 必须实现四个：

| 工具 | 入参 | 返回 |
|---|---|---|
| `asr_tencent_start_session` | `config` | `{"session_id": str, "error": str\|null}` |
| `asr_tencent_send_audio` | `session_id`, `audio`(base64 PCM) | `{"text", "is_final", "error"}` |
| `asr_tencent_get_result` | `session_id` | `{"text", "is_final", "error"}` |
| `asr_tencent_end_session` | `session_id` | `{"final_text", "error"}` |

可选：

| 工具 | 说明 |
|---|---|
| `asr_tencent_prewarm` | 设备连接时预热连接池，返回 `{"created": int}`；不支持时返回 0 |

注意：
- `text` 约定为**整句累积文本**（框架只在文本变化时回调，见 `session.py` 的
  `poll_result`），因此插件内部要维护当前句子的最新文本。
- `is_final = true` 会让框架结束本轮识别并触发 VAD 结束回调，错误也用
  `is_final = true` + `error` 表达，避免无意义轮询。
- 插件跑在子进程沙箱里：只能用 SDK（`ws_connect/ws_send/ws_recv/ws_close`、
  `plugin_log` 等），不能 `import websockets` / `httpx`；
  `import urllib.parse` 这类**子模块**也会被 import 钩子拦下，
  需要百分号编码时自行实现（见 `_urlquote`）。

## 四、provider 路由

选择逻辑在 `src/interfaces/ws_session/setup.py`：

1. 取 provider：多用户模式读 `user_config.asr_provider`，单用户模式读
   `.env` 的 `ASR_PROVIDER`；
2. 插件配置里带上 `"provider": <provider>` 与全部凭据字段
   （火山 `api_key/resource_id/model_name`，腾讯 `app_id/secret_id/secret_key/engine_model_type`）；
3. `create_plugin_asr_gateway` 用 `get_service_plugin("asr", provider)` 判断
   **该 provider 是否真有插件**，命中则用 `PluginASRGateway`；
4. 未命中则回退内置网关（`src/interfaces/asr/`），并打日志：
   `未找到 provider=xxx 的 ASR 插件，回退内置网关`。

> 历史缺陷：早期 `create_plugin_asr_gateway` 只判断"有没有任意 ASR 插件"，
> 且创建会话时没传 provider，导致装了火山 ASR 插件后，选腾讯也会被火山插件接走。
> 现已按 provider 精确路由。

### ASR / LLM / TTS 统一的三条规则

三类服务的插件路由完全同构，改动任何一类都要同步检查其余两类：

| 规则 | 实现位置 | 说明 |
|---|---|---|
| ① provider 精确匹配 | `get_service_plugin(kind, provider)` | 设备选 tencent 就不能被 volcengine 插件接走；网关把 provider 透传给适配器，否则会退化成"第一个注册的插件" |
| ② 可选插件需已安装 | `has_service_provider(kind, provider, enabled_plugins)` | 内置可选插件启动时就会注册 provider，所以必须再校验设备 `enabled_plugins`；未安装则回退内置网关，而不是拿空凭据去调插件 |
| ③ 系统插件免安装 | `is_system_plugin()` | `author=system` 且提供 asr/llm/tts 的插件（火山 ASR/TTS、OpenAI LLM）永远可用、不可卸载 |

provider 取值优先级（三类一致）：设备级字段（`asr_provider` / `llm_type` / `tts_type`）
→ `.env`（`ASR_PROVIDER` / `LLM_PROVIDER` / `TTS_PROVIDER`）→ 内置默认值。

> 凭据存储目前只有 ASR 做到了"按 provider 分块"（`asr_config.volcengine` /
> `asr_config.tencent`，保存时按 provider 合并、互不覆盖）。TTS 的 `tts_config`
> 仍是扁平结构、LLM 用 `llm_*` 扁平列，切换到第二个 TTS/LLM provider 时会覆盖
> 前一家的凭据——需要按 provider 分块时再迁移。

## 五、腾讯云实现要点

- **地址**：`wss://asr.cloud.tencent.com/asr/v2/{app_id}?...`
- **鉴权**：全部放在 query 里，无需请求头

  ```
  signature = urlquote(base64(hmac_sha1(secret_key,
      "asr.cloud.tencent.com/asr/v2/{app_id}?<参数按字典序拼串>")))
  ```

  参与签名的参数：`engine_model_type / expired / filter_empty_result / needvad /
  nonce / secretid / timestamp / vad_silence_time / voice_format / voice_id`
  （可选 `hotword_id`）。`signature` 自己**不参与**签名。
- **音频**：16bit PCM / 16000Hz / 单声道，直接发二进制帧；`voice_format=1`。
- **收尾**：发一个空二进制帧 `b""`（不是关闭连接），服务端吐最后一片后
  `final=1`；再 `ws_close`。
- **结果**：JSON 文本帧（沙箱按 UTF-8 转成 bytes 返回），字段
  `code`（0 成功）、`result.voice_text_str`、`final` / `result.slice_type=2`（句末）。
- **不支持预热**：连接池 key 包含完整 URL，而 URL 带一次性 `voice_id` 与
  `timestamp`，预热连接无法被后续会话命中，因此 `prewarm` 直接返回 0。

## 六、安装 / 卸载 / 热加载

- 插件目录放在 `src/plugins/asr_tencent/`（内置可选插件，`optional: true`），
  随服务一起分发，启动时自动加载；**未安装**时在插件商店 ASR 分类下显示可安装；
- 安装 = 加入设备插件白名单（`enabled_plugins`）；卸载 = 从白名单移除并清空配置，
  代码保留在 `src/plugins/asr_tencent/`，可随时重新安装（不会删源码）；
- 设置页的引擎列表由 `GET /api/v1/plugins/providers?kind=asr&device_id=<mac>`
  下发：系统插件恒可用，可选插件只有"已安装"才出现，
  因此**没装 asr_tencent 时设置页不会出现「腾讯云」**；
- 修改后调用 `POST /api/v1/plugins/reload`（或重启服务）生效；
- 旧版把插件放在 `data/plugins/installed/asr_tencent/` 的做法已废弃：该目录属于
  第三方上传插件，卸载会直接删目录。
  系统核心插件（火山 ASR/TTS、LLM）会被拒绝：
  `系统核心服务插件 xxx 不可卸载（ASR/LLM/TTS 基础能力）`；
  第三方包也不允许用相同 ID 覆盖系统核心插件。

卸载腾讯插件后，若设备仍配置 `asr_provider=tencent`，会回退到内置
`TencentASRGateway`（保留兼容旧配置）。如需彻底禁用该兜底，
可删除 `src/interfaces/asr/tencent.py` 及工厂分支。

## 七、设备配置字段

ASR / TTS / LLM 三类服务的凭据**统一按 provider 分块存储**，切换引擎时不会互相覆盖：

```json
{
  "asr_provider": "tencent",
  "asr_config": {
    "tencent": { "app_id": "...", "secret_id": "...", "secret_key": "..." },
    "volcengine": { "api_key": "...", "resource_id": "volc.bigasr.sauc.duration" }
  },
  "tts_type": "volcengine",
  "tts_config": {
    "volcengine": { "api_key": "...", "voice_type": "...", "volc_openapi": {...} },
    "tencent": { "secret_id": "...", "secret_key": "...", "voice_type": "..." }
  },
  "llm_type": "openai",
  "llm_config": {
    "openai": { "api_key": "sk-...", "base_url": "https://api.deepseek.com/v1", "model": "deepseek-v4-flash" }
  }
}
```

### 存取规则

| 环节 | 行为 |
|---|---|
| 读配置 | `DeviceConfig.get_tts_config(provider)` / `get_llm_config(provider)` 按 provider 精确取块；旧扁平数据自动归到默认 provider（`volcengine` / `openai`）名下 |
| 写配置 | `tts_config` / `llm_config` / `asr_config` 走**分块合并**：只替换本次提交的那一块 |
| 平面字段 | 设置页仍可提交 `tts_api_key`、`voice_type` 这类平面字段，落库时自动路由到「设备当前 provider」的块里 |
| 运行时 | `ws_session/setup.py` 按 `asr_provider` / `tts_type` / `llm_type` 取对应块，切到腾讯就读腾讯的凭据 |

旧库升级：`scripts/migrate_provider_config_blocks.py`（幂等，自动备份）。
`tts_config` 为扁平的设备，第一次在设置页保存后也会自动转为分块结构。

单用户模式（`.env`）：

```bash
ASR_PROVIDER=tencent
ASR_TENCENT_APP_ID=
ASR_TENCENT_SECRET_ID=
ASR_TENCENT_SECRET_KEY=
ASR_TENCENT_ENGINE=16k_zh
```

## 八、设备设置页的引擎列表

`GET /api/v1/plugins/providers?kind=asr|tts|llm&device_id=<mac>` 返回该设备可选的引擎：

```json
{"code":0,"data":{"asr":[
  {"provider":"tencent","plugin":"asr_tencent","label":"腾讯云","system":false,"optional":true,"installed":false},
  {"provider":"volcengine","plugin":"asr_volcengine","label":"字节跳动","system":true,"optional":false,"installed":true}
]}}
```

- `installed=false` 表示该可选插件还没装到这台设备上（前端渲染成灰态 chip）
- 前端（Web / App）不再写死引擎列表，一律从该接口拉取
- 卸载服务插件时，`_reset_device_service_provider()` 会把指向它的设备 provider 复位为空

## 九、排查

| 现象 | 原因 |
|---|---|
| 日志出现 `未找到 provider=tencent 的 ASR 插件，回退内置网关` | 插件未安装 / 未加载成功，先看 `data/plugins/state/asr_tencent_stderr.log` |
| `腾讯云 ASR 缺少配置: secret_id` | 设备配置里没填 SECRET_ID/KEY，或 `.env` 为空 |
| 握手 401 / 403 | SecretID/SecretKey 与 AppID 不匹配，或密钥被禁用 |
| 一直无识别结果 | 音频不是 16k PCM 单声道，或服务端未收到空帧收尾 |
| 插件加载报 `import of urllib.parse halted` | 沙箱不允许导入标准库子模块，改用内置 `_urlquote` 之类实现 |
