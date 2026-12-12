# 火山引擎语音合成 3.0（Seed TTS 3.0）接入说明

> 适用版本：`esp-ai-server`（TTS 网关 + `tts_volcengine` 服务插件）
> 官方文档：[单向流式语音合成（HTTP）](https://docs.volcengine.com/docs/doubao-voice/seed-tts-3-0-http-streaming)、[音色列表 TTS3.0](https://docs.volcengine.com/docs/doubao-voice/voice-list-3-0-1)、[语种列表](https://docs.volcengine.com/docs/doubao-voice/seed-tts-3-0-language-support)

## 1. 为什么单独实现

3.0 不是 2.0 的"换一个 resource_id"，而是**独立产品线**，协议与音色都不通用：

| 项目 | 语音合成 2.0 / 1.0（原有） | 语音合成 3.0（新增） |
|---|---|---|
| 端点 | `wss://openspeech.bytedance.com/api/v3/tts/unidirectional/stream` | `POST https://voice.cn-beijing.volces.com/api/v3/text-to-speech/{voice_id}/streaming` |
| 协议 | 自定义二进制 WebSocket 帧（V3） | HTTP 流式，响应为 **JSONL 事件流** |
| 版本选择 | 请求头 `X-Api-Resource-Id: seed-tts-2.0` | 由路径里的 `voice_id` 决定（**没有** `X-Api-Resource-Id`） |
| 音色 | `zh_*_bigtts` / `*_uranus_bigtts` / 复刻 `S_*` 等 | `multi_*_v3_uranus_bigtts` |
| 字幕 | `TTSSubtitle(364)` 事件 | `alignment` 事件（`startTime`/`endTime`，单位**秒**） |

因此 3.0 音色在 2.0 端点上必然失败（鉴权/参数错误），2.0 音色在 3.0 端点上同样不可用。

## 2. 实现方式与代码位置

| 位置 | 内容 |
|---|---|
| `src/interfaces/tts_gateways.py` | 版本判定、请求体构造、`VolcEngineTTS3Gateway` / `VolcEngineTTS3Session`、工厂路由 |
| `data/plugins/installed/tts_volcengine/plugin.py` | 插件侧 3.0 实现（通过 SDK `http_stream_*` 做流式读取） |
| `src/interfaces/ws_session/setup.py` | 按音色/`resource_id` 选择插件或内置网关，透传方言、字幕开关 |
| `src/infrastructure/routes/admin.py` | 健康检查的 TTS 连通性探测（2.0 走 WS 握手，3.0 走极短真实合成，能直接暴露"未开通服务"） |
| `esp-ai-web/src/data/ttsVoices.js`、`DeviceSettings.vue` | 前端 `Seed TTS 3.0` 模型卡片与 3.0 音色列表 |

**为什么 3.0 用 HTTP 而不是官方也提供的双向流式 WebSocket？**

本项目的 TTS 管线是"LLM 流式出句 → 每句一次合成请求 → 音频帧即时下发"。3.0 的双向流式 WebSocket 面向"一条连接持续灌入增量文本"的场景，
按句使用需要每句新建连接（首句延迟不降反升）。HTTP 单向流式配合共享 `httpx` 客户端（keep-alive）即可复用 TCP/TLS 连接，
既保留逐句流式的低延迟，又不需要维护 WS 连接池与二进制帧解析。

## 3. 版本判定规则

```
resolve_tts_api_version(resource_id, voice_type)
  1. resource_id 以 seed-tts-3 / doubao-seed-tts-3 / seed-icl-3 开头  → 3.0
  2. voice_type 含 "_v3_"（3.0 音色命名特征）                          → 3.0
  3. 其它                                                              → 2.0（原有链路）
```

规则 2 优先于旧 `resource_id`：老设备只存了音色、或用户先选 3.0 音色再改配置时，
残留的 `seed-tts-2.0` 不会把请求拉回 2.0 而必然失败。

`seed-tts-3.0` 沿用 `resource_id` 字段承载"用哪个模型版本"，因此**不需要新增配置项**，
设备配置、`users.json`、前端模型卡片都复用现有 `tts_config.resource_id`。

## 4. 参数映射

| 本项目配置 | 3.0 请求字段 | 说明 |
|---|---|---|
| `voice_type` | URL 路径 `{voice_id}` | 完整百分号编码 |
| — | `model_id` | 固定 `doubao-seed-tts-3.0` |
| `sample_rate` | `output_format.sample_rate` | `ogg_opus` 强制 48000 |
| `audio_format` | `output_format.format` | `mp3`（默认）/ `pcm` / `ogg_opus`，非法值回退 `mp3` |
| — | `output_format.bit_rate` | `mp3`/`ogg_opus` 固定 64000；`pcm` 不传 |
| `speed_ratio` | `voice_settings.speed` | 等于 1.0 时不传 |
| `volume_ratio` | `voice_settings.volume` | 等于 1.0 时不传 |
| `pitch_ratio`（0.5~2.0 倍率） | `voice_settings.pitch`（整数半音） | 按 `12·log2(ratio)` 折算并裁剪到 ±12；1.0 时不传 |
| `explicit_dialect`（`sichuan`…） | `language_code`（`zh-CN-x-sichuan`…） | 见下表；未配置则不传（服务端 `auto`） |
| `enable_subtitle` | `enable_subtitle` | 开启后返回 `alignment` 事件（JSON，与音频格式无关） |
| — | `text_normalization` | 默认 `true`（由服务端默认值决定，本项目不传） |

方言映射（`TTS3_DIALECT_LANGUAGE_CODES`）：

| `explicit_dialect` | `language_code` |
|---|---|
| `beijing` / `dongbei` / `henan` / `shaanxi` | `zh-CN-x-beijing` / `-dongbei` / `-henan` / `-shaanxi` |
| `shanghai` / `sichuan` / `tianjin` / `yue` | `zh-CN-x-shanghai` / `-sichuan` / `-tianjin` / `yue` |
| `changsha` / `hubei` / `kejia` / `minnan` / `nanchang` / `nanjing` | `zh-CN-x-<对应拼音>` |
| `shandong` / `taiwan` / `tangshan` | `zh-CN-x-<对应拼音>` |

## 5. 事件处理

3.0 响应为按行返回的 JSONL，`event` 字段区分类型：

| 事件 | 处理 |
|---|---|
| `ready` | 忽略（会话就绪） |
| `audio` | base64 直接解码成音频帧下发；插件侧不二次编解码，原样透传 |
| `alignment` | 转成统一字级时间戳 `{word, start_ms, end_ms}`（秒 × 1000） |
| `final` + `TTS_STREAM_FINAL_REASON_FLUSHED` | 批次结束，继续读（本项目单批提交，一般不会出现） |
| `final` + `TTS_STREAM_FINAL_REASON_CLOSED` | 本句合成完成，结束读取并释放流 |
| `error` | 记录 `code`/`message` 并结束本句（不让异常拖垮整轮对话） |

## 6. 配置示例

设备级（前端"设备设置 → 语音合成"或 `users.json`）：

```json
{
  "tts_config": {
    "api_key": "your-api-key",
    "resource_id": "seed-tts-3.0",
    "voice_type": "multi_female_tuanzi_v3_uranus_bigtts",
    "speed_ratio": 1.0,
    "volume_ratio": 1.0,
    "explicit_dialect": "",
    "enable_subtitle": true
  }
}
```

全局（`.env`）：

```bash
TTS_VOLCENGINE_API_KEY=your-api-key
TTS_VOLCENGINE_RESOURCE_ID=seed-tts-3.0
TTS_VOLCENGINE_VOICE_TYPE=multi_female_tuanzi_v3_uranus_bigtts
```

可选：`TTS3_BASE_URL` 覆盖 3.0 接口域名（默认 `https://voice.cn-beijing.volces.com`），
用于代理或私有网关场景。

### 3.0 未开通时的兜底

账号没开通 3.0（或 API Key 没被授权）时，3.0 接口会返回
`403 [resource_id=volc.seedtts3.default] requested resource not granted`。
为避免设备直接没声音，网关默认会自动改用 2.0 音色兜底合成**同一句文本**（声音会变，日志有 WARNING）：

```bash
TTS3_FALLBACK_TO_V2=1          # 默认 1：3.0 不可用时用 2.0 兜底；0 关闭（直接无音频）
TTS3_FALLBACK_VOICE=           # 兜底音色，留空则复用 TTS_VOLCENGINE_VOICE_TYPE（若它不是 3.0 音色）
TTS3_AUTH_COOLDOWN=600         # 鉴权失败后的熔断秒数，窗口内不再请求 3.0，直接兜底
```

设备/全局配置里也可以写 `fallback_voice` 指定兜底音色（优先级高于环境变量）。
兜底用的是 1.0/2.0 音色，`X-Api-Resource-Id` 会按该音色自动推导
（`*_moon_bigtts` → `seed-tts-1.0`，其余大模型音色 → `seed-tts-2.0`，复刻音色 → `seed-icl-2.0`）。

> 想真正用上 3.0：到火山引擎控制台开通「语音合成大模型 3.0（Seed TTS 3.0）」，
> 并在「API Key 管理」确认该 Key 已授权 3.0 资源；开通后熔断会在 `TTS3_AUTH_COOLDOWN` 到期后自动恢复，
> 也可重启服务立即恢复。

## 7. 注意事项

1. **计费**：3.0 按输入字符计费（官方价 1.5 元/万字，中日汉字每字按 2 字符计）。本项目按句调用 `billing.add_tts(len(text))`
   的统计口径未变，但 3.0 的字符计价规则与 2.0 不同，账单对账时以控制台为准。
2. **音色互斥**：3.0 音色只能走 3.0 接口。前端切换模型时会自动把不匹配的音色换成该版本第一个音色。
3. **MP3 分段**：3.0 每批音频都带独立 MP3 头，本项目按"一句一请求"合成，句内只有一批，句间本就独立下发，不受影响。
4. **字幕时间戳**：`alignment` 的时间是相对**本句**音频起点的秒值，与 2.0 `TTSSubtitle` 语义一致，管线按句累加绝对流位置。
5. **不支持的字幕语种**：`language_code=auto` 且识别出的语种不支持字幕时，服务端会直接拒绝请求；固定中文场景建议显式配置 `language_code`
   或将 `enable_subtitle` 关闭。
6. **连接复用**：3.0 网关不参与 WS 连接池（`enable_pool` 对其无效），复用由共享 `httpx` 客户端的 keep-alive 承担。

## 8. 常见错误

| 现象 | 原因 |
|---|---|
| HTTP 401 `invalid_api_key` | `X-Api-Key` 无效，或 Key 与接入站点不符 |
| HTTP 403 `[resource_id=volc.seedtts3.default] requested resource not granted` | **账号未开通语音合成 3.0**，或 API Key 未被授权 3.0 资源（最常见）。到控制台开通服务并确认 Key 权限；未开通时网关会按上文自动回退 2.0 音色 |
| HTTP 403 `voice_access_denied` / `model_access_denied` | 账号无权使用该 3.0 音色或 `doubao-seed-tts-3.0` 模型 |
| `error` 事件提示音色不可用 | 用了 2.0/1.0 音色调 3.0 接口（或反之） |
| 合成返回 0 字节 | 多为账号未开通 3.0 或音色不在账号可用列表；`/admin` 健康检查的 TTS 项现在会真实合成 2 个字符，未开通时会直接返回带"开通"提示的错误 |

鉴权类错误会在日志里给出可操作提示（含服务端 `request_id`），并进入 `TTS3_AUTH_COOLDOWN`
熔断窗口，窗口内不再重复请求 3.0，避免每句都先吃一次 403。
