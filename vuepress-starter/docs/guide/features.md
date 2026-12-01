# 全功能总览

本文档介绍「小明同学」AI 语音解决方案当前支持的全部功能，按 服务端 / 客户端固件 / App / Web 控制台 / 硬件 五个维度整理。整体架构与指令系统设计可参考 [固件指令参考](/dev/client/idf-commands) 的「分发架构」章节。

## 架构设计

系统采用 **分层 + 模块化** 架构：云端服务 → 服务端核心 → 设备固件 → 用户交互，各层职责明确、通过标准接口解耦；服务端能力以模块化扩展（新增工具/技能/厂商无需改核心）。

<style>
:root {
  --surface: #ffffff;
  --surface-muted: #f5f5f7;
  --border: #e5e5ea;
  --text-primary: #1d1d1f;
  --text-muted: #86868b;
  --brand: #7c3aed;
  --brand-light: #ede9fe;
  --accent: #f59e0b;
  --accent-light: #fef3c7;
  --font-sans: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  --font-mono: "SF Mono", Monaco, Consolas, monospace;
}
</style>

<svg viewBox="0 0 720 620" width="100%" height="auto" xmlns="http://www.w3.org/2000/svg">
  <defs>
    <marker id="arr" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="8" markerHeight="8" markerUnits="userSpaceOnUse" orient="auto">
      <path d="M1,1 L7,4 L1,7 Z" fill="var(--text-muted)"/>
    </marker>
    <marker id="arr-brand" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="8" markerHeight="8" markerUnits="userSpaceOnUse" orient="auto">
      <path d="M1,1 L7,4 L1,7 Z" fill="var(--brand)"/>
    </marker>
  </defs>

  <!-- 背景 -->
  <rect width="720" height="620" fill="var(--surface)" rx="12"/>

  <!-- 区域：云端服务层 -->
  <text x="20" y="28" font-family="var(--font-sans)" font-size="13" font-weight="600" fill="var(--text-muted)">云端服务层</text>
  <line x1="20" y1="34" x2="340" y2="34" stroke="var(--border)" stroke-width="1"/>

  <rect x="50" y="46" width="190" height="52" rx="6" fill="var(--accent-light)" stroke="var(--accent)" stroke-width="1"/>
  <text x="145" y="70" font-family="var(--font-sans)" font-size="13" font-weight="600" fill="#92400e" text-anchor="middle">火山引擎</text>
  <text x="145" y="88" font-family="var(--font-sans)" font-size="10" fill="#92400e" text-anchor="middle">ASR · TTS 流式合成</text>

  <rect x="265" y="46" width="190" height="52" rx="6" fill="var(--accent-light)" stroke="var(--accent)" stroke-width="1"/>
  <text x="360" y="70" font-family="var(--font-sans)" font-size="13" font-weight="600" fill="#92400e" text-anchor="middle">DeepSeek / GPT</text>
  <text x="360" y="88" font-family="var(--font-sans)" font-size="10" fill="#92400e" text-anchor="middle">LLM 对话 · 工具调用</text>

  <rect x="480" y="46" width="190" height="52" rx="6" fill="var(--accent-light)" stroke="var(--accent)" stroke-width="1"/>
  <text x="575" y="70" font-family="var(--font-sans)" font-size="13" font-weight="600" fill="#92400e" text-anchor="middle">音乐服务</text>
  <text x="575" y="88" font-family="var(--font-sans)" font-size="10" fill="#92400e" text-anchor="middle">曲库搜索 · 歌词</text>

  <!-- 箭头：云端 -> 服务端 -->
  <line x1="145" y1="98" x2="145" y2="150" stroke="var(--text-muted)" stroke-width="1.5" marker-end="url(#arr)"/>
  <line x1="360" y1="98" x2="360" y2="150" stroke="var(--text-muted)" stroke-width="1.5" marker-end="url(#arr)"/>
  <line x1="575" y1="98" x2="575" y2="150" stroke="var(--text-muted)" stroke-width="1.5" marker-end="url(#arr)"/>

  <!-- 区域：服务端核心层 -->
  <text x="20" y="136" font-family="var(--font-sans)" font-size="13" font-weight="600" fill="var(--text-muted)">服务端核心层</text>
  <line x1="20" y1="142" x2="340" y2="142" stroke="var(--border)" stroke-width="1"/>

  <rect x="40" y="152" width="640" height="216" rx="8" fill="var(--brand-light)" stroke="var(--brand)" stroke-width="1.5"/>
  <text x="360" y="178" font-family="var(--font-sans)" font-size="14" font-weight="600" fill="var(--brand)" text-anchor="middle">esp-ai-server · FastAPI + asyncio</text>

  <!-- 接入层 -->
  <rect x="56" y="192" width="292" height="72" rx="6" fill="var(--surface)" stroke="var(--border)" stroke-width="1"/>
  <text x="202" y="214" font-family="var(--font-sans)" font-size="13" font-weight="600" fill="var(--brand)" text-anchor="middle">接入层</text>
  <text x="202" y="232" font-family="var(--font-sans)" font-size="11" fill="var(--text-muted)" text-anchor="middle">WebSocket 接入 · 鉴权 · 心跳 · 多设备</text>
  <text x="202" y="248" font-family="var(--font-sans)" font-size="11" fill="var(--text-muted)" text-anchor="middle">ws / wss · 绑定校验</text>

  <!-- 引擎层 -->
  <rect x="372" y="192" width="292" height="72" rx="6" fill="var(--surface)" stroke="var(--border)" stroke-width="1"/>
  <text x="518" y="214" font-family="var(--font-sans)" font-size="13" font-weight="600" fill="var(--brand)" text-anchor="middle">引擎层</text>
  <text x="518" y="232" font-family="var(--font-sans)" font-size="11" fill="var(--text-muted)" text-anchor="middle">会话状态机 · Pipeline 流水线</text>
  <text x="518" y="248" font-family="var(--font-sans)" font-size="11" fill="var(--text-muted)" text-anchor="middle">流控 · 硬打断</text>

  <!-- AI 能力 -->
  <rect x="56" y="280" width="292" height="76" rx="6" fill="var(--surface)" stroke="var(--border)" stroke-width="1"/>
  <text x="202" y="302" font-family="var(--font-sans)" font-size="13" font-weight="600" fill="var(--brand)" text-anchor="middle">AI 能力</text>
  <text x="202" y="320" font-family="var(--font-sans)" font-size="11" fill="var(--text-muted)" text-anchor="middle">ASR / LLM / TTS 网关 · 记忆系统</text>
  <text x="202" y="336" font-family="var(--font-sans)" font-size="11" fill="var(--text-muted)" text-anchor="middle">本领库 · 插件 / MCP</text>

  <!-- 生态与运维 -->
  <rect x="372" y="280" width="292" height="76" rx="6" fill="var(--surface)" stroke="var(--border)" stroke-width="1"/>
  <text x="518" y="302" font-family="var(--font-sans)" font-size="13" font-weight="600" fill="var(--brand)" text-anchor="middle">生态与运维</text>
  <text x="518" y="320" font-family="var(--font-sans)" font-size="11" fill="var(--text-muted)" text-anchor="middle">微信 · 音乐 · 闹钟 · 对讲</text>
  <text x="518" y="336" font-family="var(--font-sans)" font-size="11" fill="var(--text-muted)" text-anchor="middle">OTA · 监控 · SQLite 存储</text>

  <!-- 区域：硬件设备层 / 用户交互层 -->
  <text x="20" y="404" font-family="var(--font-sans)" font-size="13" font-weight="600" fill="var(--text-muted)">硬件设备层</text>
  <line x1="20" y1="410" x2="340" y2="410" stroke="var(--border)" stroke-width="1"/>

  <text x="380" y="404" font-family="var(--font-sans)" font-size="13" font-weight="600" fill="var(--text-muted)">用户交互层</text>
  <line x1="380" y1="410" x2="700" y2="410" stroke="var(--border)" stroke-width="1"/>

  <rect x="40" y="420" width="300" height="66" rx="8" fill="var(--brand-light)" stroke="var(--brand)" stroke-width="1.5"/>
  <text x="190" y="446" font-family="var(--font-sans)" font-size="13" font-weight="600" fill="var(--brand)" text-anchor="middle">ESP32-S3 · esp-ai-idf-client</text>
  <text x="190" y="466" font-family="var(--font-sans)" font-size="11" fill="var(--text-muted)" text-anchor="middle">麦克风 · 喇叭 · 彩屏 · 语音唤醒 · Lua · OTA · 对讲</text>

  <rect x="380" y="420" width="155" height="66" rx="6" fill="var(--accent-light)" stroke="var(--accent)" stroke-width="1"/>
  <text x="458" y="446" font-family="var(--font-sans)" font-size="13" font-weight="600" fill="#92400e" text-anchor="middle">手机 App</text>
  <text x="458" y="466" font-family="var(--font-sans)" font-size="10" fill="#92400e" text-anchor="middle">配网 · 管理 · 音色</text>

  <rect x="545" y="420" width="155" height="66" rx="6" fill="var(--accent-light)" stroke="var(--accent)" stroke-width="1"/>
  <text x="622" y="446" font-family="var(--font-sans)" font-size="13" font-weight="600" fill="#92400e" text-anchor="middle">微信</text>
  <text x="622" y="466" font-family="var(--font-sans)" font-size="10" fill="#92400e" text-anchor="middle">扫码绑定 · 聊天控制</text>

  <!-- 箭头：设备/交互 -> 服务端 -->
  <line x1="190" y1="420" x2="190" y2="370" stroke="var(--brand)" stroke-width="1.5" marker-end="url(#arr-brand)"/>
  <text x="190" y="404" font-family="var(--font-mono)" font-size="10" fill="var(--text-muted)" text-anchor="middle">WebSocket</text>

  <line x1="458" y1="420" x2="458" y2="370" stroke="var(--text-muted)" stroke-width="1.5" marker-end="url(#arr)"/>
  <line x1="622" y1="420" x2="622" y2="370" stroke="var(--text-muted)" stroke-width="1.5" marker-end="url(#arr)"/>

  <text x="360" y="522" font-family="var(--font-sans)" font-size="12" fill="var(--text-muted)" text-anchor="middle">固件实现 WebSocket 协议与指令注册即可接入 · 服务端能力以模块化扩展 · App/微信仅消费服务端 API</text>
</svg>

### 语音交互全链路

唤醒 → 采集 → 上传 → 识别 → 理解 → 合成 → 播放，全流程流式处理，支持随时打断与连续对话。

<svg viewBox="0 0 720 200" width="100%" height="auto" xmlns="http://www.w3.org/2000/svg">
  <defs>
    <marker id="arr2" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="8" markerHeight="8" markerUnits="userSpaceOnUse" orient="auto">
      <path d="M1,1 L7,4 L1,7 Z" fill="var(--text-muted)"/>
    </marker>
  </defs>

  <rect width="720" height="200" fill="var(--surface)" rx="12"/>

  <text x="20" y="28" font-family="var(--font-sans)" font-size="13" font-weight="600" fill="var(--text-muted)">语音交互全链路</text>
  <line x1="20" y1="34" x2="700" y2="34" stroke="var(--border)" stroke-width="1"/>

  <!-- 节点1：唤醒 -->
  <rect x="30" y="60" width="96" height="60" rx="8" fill="var(--brand-light)" stroke="var(--brand)" stroke-width="1.5"/>
  <text x="78" y="88" font-family="var(--font-sans)" font-size="13" font-weight="600" fill="var(--brand)" text-anchor="middle">语音唤醒</text>
  <text x="78" y="106" font-family="var(--font-sans)" font-size="10" fill="var(--text-muted)" text-anchor="middle">WakeNet9</text>

  <line x1="126" y1="90" x2="146" y2="90" stroke="var(--text-muted)" stroke-width="1.5" marker-end="url(#arr2)"/>

  <!-- 节点2：上传 -->
  <rect x="148" y="60" width="96" height="60" rx="8" fill="var(--brand-light)" stroke="var(--brand)" stroke-width="1.5"/>
  <text x="196" y="88" font-family="var(--font-sans)" font-size="13" font-weight="600" fill="var(--brand)" text-anchor="middle">音频上传</text>
  <text x="196" y="106" font-family="var(--font-sans)" font-size="10" fill="var(--text-muted)" text-anchor="middle">WebSocket</text>

  <line x1="244" y1="90" x2="264" y2="90" stroke="var(--text-muted)" stroke-width="1.5" marker-end="url(#arr2)"/>

  <!-- 节点3：ASR -->
  <rect x="266" y="60" width="96" height="60" rx="8" fill="var(--accent-light)" stroke="var(--accent)" stroke-width="1"/>
  <text x="314" y="88" font-family="var(--font-sans)" font-size="13" font-weight="600" fill="#92400e" text-anchor="middle">ASR 识别</text>
  <text x="314" y="106" font-family="var(--font-sans)" font-size="10" fill="#92400e" text-anchor="middle">火山 / 腾讯等</text>

  <line x1="362" y1="90" x2="382" y2="90" stroke="var(--text-muted)" stroke-width="1.5" marker-end="url(#arr2)"/>

  <!-- 节点4：LLM -->
  <rect x="384" y="60" width="96" height="60" rx="8" fill="var(--accent-light)" stroke="var(--accent)" stroke-width="1"/>
  <text x="432" y="88" font-family="var(--font-sans)" font-size="13" font-weight="600" fill="#92400e" text-anchor="middle">LLM 理解</text>
  <text x="432" y="106" font-family="var(--font-sans)" font-size="10" fill="#92400e" text-anchor="middle">DeepSeek</text>

  <line x1="480" y1="90" x2="500" y2="90" stroke="var(--text-muted)" stroke-width="1.5" marker-end="url(#arr2)"/>

  <!-- 节点5：TTS -->
  <rect x="502" y="60" width="96" height="60" rx="8" fill="var(--accent-light)" stroke="var(--accent)" stroke-width="1"/>
  <text x="550" y="88" font-family="var(--font-sans)" font-size="13" font-weight="600" fill="#92400e" text-anchor="middle">TTS 合成</text>
  <text x="550" y="106" font-family="var(--font-sans)" font-size="10" fill="#92400e" text-anchor="middle">火山流式</text>

  <line x1="598" y1="90" x2="618" y2="90" stroke="var(--text-muted)" stroke-width="1.5" marker-end="url(#arr2)"/>

  <!-- 节点6：播放 -->
  <rect x="620" y="60" width="80" height="60" rx="8" fill="var(--brand-light)" stroke="var(--brand)" stroke-width="1.5"/>
  <text x="660" y="88" font-family="var(--font-sans)" font-size="13" font-weight="600" fill="var(--brand)" text-anchor="middle">播放</text>
  <text x="660" y="106" font-family="var(--font-sans)" font-size="10" fill="var(--text-muted)" text-anchor="middle">I2S 喇叭</text>

  <text x="360" y="160" font-family="var(--font-sans)" font-size="12" fill="var(--text-muted)" text-anchor="middle">全程流式 · 随时打断 · 连续对话</text>
</svg>

> 各层职责明确、通过标准接口解耦：固件只需实现 WebSocket 协议与指令注册；服务端能力以模块化扩展（新增工具/技能/厂商无需改核心）；App 与微信仅消费服务端 API。

## 服务端功能（esp-ai-server）

服务端采用 **分层架构 + 插件体系**：ASR/LLM/TTS 网关由工厂按配置创建；对话能力全部以插件（`src/plugins/<id>/`）形式提供，靠 `manifest.json` 声明元信息与权限、用 `@tool` 注册工具，装/卸、启停、热重载都不需要改核心代码。

### 语音交互链路

| 模块 | 功能 | 说明 |
|------|------|------|
| ASR 识别 | 流式语音识别 | 火山引擎 / 腾讯云 / 阿里云 / 讯飞，工厂模式切换，带连接池 |
| LLM 大模型 | 对话理解 + 工具调用 | OpenAI 兼容网关，任意 base_url + model（DeepSeek / GPT / 自建） |
| TTS 合成 | 流式语音合成 | 火山引擎，逐句下发，音色/语速/音量/音调/方言可调 |
| 唤醒提示音 | 预合成 + 缓存 | 连接时预热，首唤醒零延迟；文本/来源/是否下一轮播报可配 |
| 连续对话 | 多轮自动聆听 | 对话结束自动进入下一轮 ASR，无需反复唤醒 |
| 硬打断 | 唤醒词打断 | cancel_event 全链路取消，清空队列并重置状态 |
| 实时打断 | VAD barge-in | 说话即打断（可在设备设置关闭，只保留唤醒词打断） |
| 唤醒灵敏度 | WakeNet 阈值 | 0.4~0.9 可调，越低越灵敏、误唤醒率越高 |

### 会话引擎与流水线

| 模块 | 功能 | 说明 |
|------|------|------|
| 会话状态机 | IDLE→ASR→LLM→TTS | 严格状态流转，防止指令乱序 |
| Pipeline | 4-Worker 流水线 | LLM → Splitter → TTS → Sender 并行，三级背压队列 |
| 背压队列 | 阻塞式降级 | 文本 100 / 音频 20 / 发送 256，满则阻塞等待，配合客户端可用缓冲上报 |
| 并发控制 | 全局会话限制 | 默认 500，CPU 线程池 8 worker |

### 智能能力

| 模块 | 功能 | 说明 |
|------|------|------|
| 记忆系统 | 会话 + 长期记忆 | 短期对话记忆 + 长期记忆（摘要标签 + 关键词索引，4 张表持久化） |
| 本领库 | 技能（SKILL）管理 | 每设备启用/停用，支持上传、创建、发布到市场；工具：`list_available_skills` 等 |
| 插件体系 | manifest + @tool | 17 个内置插件、82 个工具；权限声明、沙箱、插件前端页面、热重载、可选插件装卸 |
| MCP 集成 | 外部工具协议 | 每设备独立 MCP Server 配置，`mcp_manager` 插件支持会话内增删启停 |
| Function Calling | LLM 自动调用 | 工具描述注入 LLM，自动决策并执行；工具结果缓存 + 熔断 |
| 对讲 | 设备间通话 | 好友列表、呼叫/接听/挂断、双向音频中继、文字留言与历史记录 |

### 设备接入与通信

| 模块 | 功能 | 说明 |
|------|------|------|
| WebSocket 接入 | `/connect_espai_node` | 二进制音频流 + JSON 指令，支持 ws/wss |
| 设备鉴权 | 绑定码 + key 校验 | 未绑定设备下发 6 位绑定码后拒绝；已绑定设备校验 `key` |
| 心跳保活 | 应用层 keepalive | 服务端单向心跳，断线快速感知与恢复 |
| 多设备管理 | MAC + key 索引 | 每设备独立 LLM Key、音色、系统提示词、插件/MCP 配置 |
| 设备远程设置 | 后台下发即时生效 | 服务器地址、机器人模式、屏保/省电、唤醒灵敏度、实时打断、OTA 开关、显示配置 |
| 批量控制 | 全设备广播 | 批量唤醒 / 播报 / 待机 |
| 远程固件管理 | 按板卡+配网分槽 | 上传、设默认、删除、筛选分页；OTA 自检按槽位匹配 |

### 生态集成

| 模块 | 功能 | 说明 |
|------|------|------|
| 微信接入 | iLink Bot | 扫码登录、消息轮询、收发文本/图片 |
| 微信绑定 | 设备-微信绑定 | 扫码自动绑定；多设备用配对码。微信内直接聊天（设备控制类指令在微信通道禁用） |
| 音乐播放 | media_player 插件 | 曲库搜索、流式音频、歌词元数据、随机播放/续播、播放历史 |
| 闹钟/提醒 | alarm 插件 | 提醒/闹钟/睡眠定时器，支持 AI 智能解析与使用统计 |
| 天气 | weather 插件 | 实时天气、温湿度、空气质量，并推送天气卡片到屏幕 |
| 表情包 | GIF 表情管理 | 13 个标准槽位，多包切换，后台/App 上传，内置表情制作器（GIF 裁剪缩放） |
| 家庭留言板 | family_board 插件 | 设备间互留语音留言，对方在线立即播报、离线则唤醒时播报 |
| 小游戏/电子书 | games 插件 | SD 卡 Lua 小游戏与电子书，语音进入游戏菜单 |
| 插件市场 | 开发者发布 | 上传/审核/下载/评论，支持插件与本领两类市场 |

### 数据与运维

| 模块 | 功能 | 说明 |
|------|------|------|
| 数据库 | SQLite + SQLAlchemy | users / devices / short_term_memories / long_term_memory_* / skills / emo_packs / user_profiles / emotion_history / learning_logs / diaries / alarms / billing_* / marketplace_* / site_settings |
| 安全 | JWT + Fernet | 字段加密 + 接口鉴权，`DEPLOY_MODE=single/multi` 双模式 |
| OTA | 固件生命周期 | 内容哈希 bin_id、板卡+配网分槽、版本保留、批量推送、状态查询 |
| 监控 | Prometheus | `/metrics` 指标，业务请求追踪 |
| 健康检查 | /health/* | live / ready / stats 接口 |
| 计费 | billing 模块 | 记录与配置、日统计、按设备/用户账单查询 |
| 成长系统 | growth 插件 | 日记、用户画像、情绪趋势、对话质量分析、自学习本领 |
| 备份导出 | 后台运维 | 数据库备份/下载/删除，按数据类型导出 |

## 客户端固件功能（esp-ai-idf-client）

固件指令系统采用 **注册表 + 自动发现** 架构（详见[固件指令参考](/dev/client/idf-commands)）：`websocket.c` 收到指令后经 `commands_dispatch()` 分发给注册表，按 type + command_id 匹配 handler；`commands/*.c` 由 CMake GLOB 自动收集，目前 13 个指令文件共 44 条指令。

### 音频与语音

| 模块 | 功能 | 说明 |
|------|------|------|
| 音频采集 | I2S 麦克风 | INMP441 直连，或 ES8311 全双工编解码（menuconfig 切换） |
| 音频播放 | I2S 喇叭 + MP3 软解 | MAX98357A，24kHz，内置 Helix 解码器 |
| 语音唤醒 | WakeNet9 | 「小明同学」唤醒词 + BOOT 键唤醒兜底，灵敏度可远程下发 |
| 实时打断 | VAD barge-in | TTS 播放中说话即打断（可关闭，仅保留唤醒词打断） |
| 音乐播放 | 网络音频流 | 点歌搜索、随机播放、自动续播、歌词同步 |
| 音量控制 | 0~100 级 | A/B 键、App、语音、指令四条通道 |
| 功放省电 | 空闲自动静音 | 输出空闲 15 秒关闭 PA 并静音 DAC，新音频到来自动恢复 |

### 配网与连接

| 模块 | 功能 | 说明 |
|------|------|------|
| BLE 配网 | NimBLE | Service=0xBAAD，Char=0xF00D，JSON 分块传输 |
| AP 配网 | 热点页面 | 密码 `esp-ai-setup`，网页配置 + Captive Portal 自动弹窗 |
| WiFi 记忆 | 最近 5 个网络 | NVS 保存，设置页可直接切换 |
| WiFi 自愈 | 多级重连 | 重建 WiFi → 强制重连 → 整机重启 |
| WebSocket | ws/wss | 心跳保活，音频流 + 指令分发 |

### 屏幕与显示

| 模块 | 功能 | 说明 |
|------|------|------|
| 表情引擎 | LVGL 9 + EEUI | 13 个标准 GIF 槽位（快乐/聆听/说话/休息/错误/配网…），按需下载并缓存 |
| 多屏支持 | 驱动注册制 | SPI TFT（ST7789）/ UART 串口屏 |
| 启动菜单 | launcher | AI 聊天 / 游戏 / 商店 / 电子书 / 对讲 / 设置，A·B 切换、BOOT 确认，12 秒超时默认进 AI |
| 应用商店 | store.lua | 设备上直接浏览/下载/卸载游戏：封面卡片横滑，短按 BOOT 安装或开始，长按 B 卸载（预装游戏锁定）；开机只同步已装游戏，不再全量拉取 |
| 设置页 | settings | WiFi 网络切换与关于信息，长按 BOOT 返回 |
| 字幕显示 | TTS 节拍同步 | 识别文本与回答实时上屏，支持字级时间戳 |
| 歌词显示 | lyric_line | 播放音乐时逐行歌词 |
| 卡片显示 | show_card | 天气/时间等结构化卡片，机器人模式下仅显示表情 |
| 屏幕控制 | 指令驱动 | 亮度、旋转（MADCTL 硬件级）、开关屏、状态灯 |

### 设备能力

| 模块 | 功能 | 说明 |
|------|------|------|
| Lua 脚本 | Lua 5.4 | `lvgl/gpio/led/i2c/spi/uart/pwm/adc/ir/knob/http/json/storage/thread` 等模块，远程下发执行 |
| 小游戏 | 单键 Lua 游戏 | SD 卡 `/sdcard/games`，无卡时回退 SPIFFS；出厂仅预装 4 款，其余在设备的应用商店里按需下载 |
| 电子书 | Lua 阅读器 | SD 卡 `/sdcard/ebook`，支持安装与翻页 |
| 对讲 | 设备间通话 | 好友列表、呼入振铃、双向音频中继、文字留言 |
| 电量检测 | ADC | 板型配置 `battery_adc_gpio` 后生效，AI 可通过 `get_battery` 查询 |
| SD 卡 | 读写/下载 | 列目录、读写文件、HTTP 下载落盘，AI 可通过 `list_sd_files` 等工具操作 |
| OTA | 远程升级 | 启动自检 + 进度页显示真实下载进度，失败自动回滚 |
| 设备绑定 | 6 位绑定码 | 屏幕显示绑定码，App/Web 输入完成绑定 |
| 指令框架 | 44 条指令 | 13 个指令文件，详见[固件指令参考](/dev/client/idf-commands#指令清单) |

## App 功能（esp-ai-app）

uni-app 跨平台移动端，五个 Tab：首页 / 技能 / 商店 / 配网 / 我的。

| 功能 | 说明 |
|------|------|
| 首页 | 设备连接状态、唤醒/播报/停止、音量悬浮条、表情包切换与上传、OTA 升级、设备设置（机器人模式/屏保/省电/唤醒灵敏度/实时打断/服务器地址） |
| BLE 配网 | 雷达扫描设备，自定义 WiFi/服务器/引脚配置 |
| 设备管理 | 设备列表、6 位绑定码绑定/解绑、从服务器同步设备 |
| 技能管理 | 本领创建/编辑/详情、启停、MCP 服务与工具管理与选择器 |
| 插件商店 | 浏览并安装插件到当前设备，插件配置弹窗 |
| 音色管理 | TTS 模型 + 音色下拉搜索切换、试听 |
| 表情包管理 | 多包切换、上传、新建、删除；卡片式封面预览；用户私有包 + 管理员公共包 |
| 微信绑定 | 扫码登录自动绑定（单设备）/ 配对码绑定，仅支持私聊 |
| 账号与服务器 | 登录注册、服务器地址配置、唤醒配置（回复文本/是否播报提示音） |
| ASR 配置 | ASR 引擎与 API Key / AppID / Secret 配置 |

## Web 控制台（esp-ai-web）

Vue 3 + Vite 单页控制台，构建产物由服务端静态托管：

| 页面 | 说明 |
|------|------|
| 控制台（Control） | 设备实时状态、唤醒/播报/停止、对话与运行日志 |
| 设备（Devices） | 设备列表与详情、绑定/解绑、设备设置、OTA、服务器地址 |
| 好友（Friends） | 设备对讲好友关系与通话记录管理 |
| 表情（Emotion） | 表情包卡片化管理、上传、内置表情制作器 |
| 技能（Skills） | 本领 CRUD、启停、市场发布 |
| 商店（Store） | 插件市场浏览、安装、版本与评论 |
| 工具（Tool） | 工具列表、MCP 服务器与工具配置 |
| MCP | MCP Server 增删改、连通性测试 |
| 插件页（PluginPage） | 插件自带前端页面容器 |
| 个人（Profile） | 账号信息、密码、开发者身份 |
| 微信（Wechat） | 扫码登录、绑定管理 |
| 开发者（Developer） | 插件/本领发布、开发者资料 |
| 管理后台（Admin） | 用户、设备、固件、插件、计费、系统设置、备份导出 |

## 硬件支持

| 板型 | 说明 | 屏幕 |
|------|------|------|
| `esp32s3_breadboard` | S3 基础面包板（INMP441 + MAX98357A） | 无屏 |
| `esp32s3_breadboard_1.54_lcd` | 面包板 + 1.54 寸彩屏 | ST7789 240×240（SPI） |
| `ai_vox3` | AI-VOX3 成品机（ES8311 编解码、电池、SD 卡、音量键） | 240×240（SPI） |
| `esp32c3_supermini` | C3 超小板（体积优先） | 无屏 / UART 屏 |

> 主控以 **ESP32-S3** 为主（ESP-IDF v6.0），8MB PSRAM + 16MB Flash；C3 为精简板型。板型由 menuconfig 选择（`boards/Kconfig.gen` 由 `gen_boards.py` 生成），适配新板参考[适配自己的开发板](/dev/client/idf-board-adaptation)。

## 技术栈

| 端 | 技术栈 |
|----|--------|
| 服务端 | Python 3.10+ · FastAPI · asyncio · SQLAlchemy + SQLite · WebSocket |
| 固件 | C/C++ · ESP-IDF v6.0 · LVGL 9 · WakeNet9 · Lua 5.4 |
| App | uni-app · Vue 3 · 跨平台（Android / iOS / 小程序） |
| Web 控制台 | Vue 3 · Vite · Tailwind |
| 文档 | VuePress + theme-plume |

## 目录结构

```
esp-ai/
├── esp-ai-server/            # 服务端（FastAPI + asyncio）
│   └── src/
│       ├── interfaces/       # 接入层：websocket_handler / ws_session / 网关
│       ├── use_cases/        # 业务层：session / pipeline / memory / skill / tools / intercom
│       ├── infrastructure/   # 基础设施：db / config / web / security / plugin_host
│       ├── plugins/          # 插件（manifest.json + plugin.py + frontend/）
│       └── emos/ firmware/   # 表情包资源 / OTA 固件
├── esp-ai-idf-client/        # 客户端固件（ESP-IDF）
│   └── main/
│       ├── commands/         # 指令注册表 + 各指令模块（13 文件 / 44 指令）
│       ├── boards/           # 板级支持包（defs/ 一板一文件 + gen_boards.py）
│       ├── displays/         # 显示驱动（LCD / UART 串口屏）
│       ├── lua/              # Lua 5.4 运行时 + 模块绑定
│       ├── games/            # 内置 Lua 小游戏
│       └── websocket.c       # 消息接收 + 分发（勿改）
├── esp-ai-app/               # 手机 App（uni-app）
│   └── pages/                # index（五个 Tab）/ ble（配网）/ asr（引擎配置）
├── esp-ai-web/               # Web 控制台（Vue 3）
│   └── src/views/            # 设备/好友/表情/技能/商店/工具/管理后台…
└── vuepress-starter/         # 本文档站
```

## 开源协议

MIT License —— Python / C++ / Vue 全栈开源，本地化部署，数据自主可控。
