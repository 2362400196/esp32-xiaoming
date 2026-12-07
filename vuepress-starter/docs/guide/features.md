# 全功能总览

本文档介绍「小明同学」当前支持的全部功能。它已经不只是一个「AI 聊天机器人」，而是一套**可编程的 AI 语音硬件平台**：

- **语音 AI 助手**：流式对话、记忆系统、情绪表情、连续对话
- **设备端应用生态**：应用商店按需安装小游戏 / 应用 / 电子书，远程安装卸载
- **插件生态**：17 个内置插件、86 个语音工具，LLM 自动调用；插件市场发布安装
- **Lua 在线编程**：浏览器三栏 IDE 写脚本 → 设备在线运行，25 个硬件模块
- **自动化规则**：微信消息 / 设备上线 / 定时等事件自动执行 Lua 脚本

功能按 服务端 / 客户端固件 / App / Web 控制台 / 硬件 五个维度整理。整体架构与指令系统设计可参考 [固件指令参考](/dev/client/idf-commands) 的「分发架构」章节。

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

### 系统架构与语音链路（动效）

三层运行时架构与语音一问一答七步时序合并展示：① 唤醒词本地命中 → ② 麦克风音频分片上行 → ③ ASR → ④ LLM（可调用插件工具）→ ⑤ TTS → ⑥ 音频分片下行 → ⑦ 扬声器播放。↻ 可多轮追问，任何时刻喊唤醒词可打断。

<style>
.xm-arch{--xa-text:var(--vp-c-text-1,#1f2937);--xa-muted:var(--vp-c-text-2,#64748b);--xa-border:var(--vp-c-divider,#e5e7eb);--xa-soft:var(--vp-c-bg-soft,#f6f8fa);--xa-card:var(--vp-c-bg,#ffffff);--xa-blue:#3b82f6;--xa-teal:#0d9488;--xa-purple:#8b5cf6;--xa-amber:#d97706;--xa-gray:#94a3b8}
.xm-grid{display:grid;grid-template-columns:162px 52px 242px 52px 162px;align-items:stretch;width:100%}
.xm-panel{border:0.5px solid var(--xa-border);border-radius:12px;background:var(--xa-card);padding:10px;display:flex;flex-direction:column;gap:7px}
.xm-ph{font-size:13px;font-weight:600;color:var(--xa-text);line-height:1.3}
.xm-ps{font-size:11px;color:var(--xa-muted);line-height:1.3}
.xm-mod{border:0.5px solid var(--xa-border);background:var(--xa-soft);border-radius:8px;padding:6px 8px}
.xm-mt{font-size:12px;font-weight:600;color:var(--xa-text);line-height:1.3}
.xm-ms{font-size:11px;color:var(--xa-muted);line-height:1.4}
.xm-mod.is-blue{background:rgba(59,130,246,.10);border-color:rgba(59,130,246,.5)}
.xm-mod.is-blue .xm-mt{color:var(--xa-blue)}
.xm-mod.is-purple{background:rgba(139,92,246,.10);border-color:rgba(139,92,246,.5)}
.xm-mod.is-purple .xm-mt{color:var(--xa-purple)}
.xm-mod.is-amber{background:rgba(217,119,6,.10);border-color:rgba(217,119,6,.5)}
.xm-mod.is-amber .xm-mt{color:var(--xa-amber)}
.xm-mod.is-teal{background:rgba(13,148,136,.10);border-color:rgba(13,148,136,.5)}
.xm-mod.is-teal .xm-mt{color:var(--xa-teal)}
.xm-vregion{border:0.5px solid var(--xa-border);border-radius:8px;padding:7px 8px;display:flex;flex-direction:column;gap:5px}
.xm-vh{font-size:11px;font-weight:600;color:var(--xa-teal)}
.xm-vstep{border:0.5px solid var(--xa-border);background:var(--xa-soft);border-radius:6px;padding:4px 7px;font-size:11px;color:var(--xa-text);line-height:1.35}
.xm-gut{position:relative;display:flex;flex-direction:column;justify-content:space-between;align-items:center;padding:6px 0;overflow:hidden}
.xm-gl{font-size:11px;color:var(--xa-muted);text-align:center;line-height:1.25}
.xm-dot{position:absolute;top:-8px;left:50%;margin-left:-3px;width:6px;height:6px;border-radius:50%}
.xm-vmark{font-size:11px;color:var(--xa-muted);text-align:center;line-height:1}
.xm-merge{position:relative;height:16px;overflow:hidden}
@keyframes xm-fall{from{top:-8px}to{top:104%}}
@keyframes xm-rise{from{top:104%}to{top:-8px}}
@media (prefers-reduced-motion: no-preference){
.xm-fall{animation:xm-fall 2.8s linear infinite}
.xm-rise{animation:xm-rise 3.4s linear infinite}
.xm-fast{animation:xm-fall 1.6s linear infinite}
}
.xm-legend{display:flex;flex-wrap:wrap;gap:6px 16px;margin-top:10px;padding-top:8px;border-top:0.5px solid var(--xa-border)}
.xm-li{display:flex;align-items:center;gap:6px;font-size:11px;color:var(--xa-muted)}
.xm-sw{width:8px;height:8px;border-radius:50%;flex:none}
.xm-seq{margin-top:8px;font-size:12px;color:var(--xa-muted);line-height:1.7}
</style>
<div class="xm-arch">
<div class="xm-grid">
<div class="xm-panel">
<div><div class="xm-ph">浏览器 · esp-ai-web</div><div class="xm-ps">Vue 3 控制台（Vite :5173）</div></div>
<div class="xm-mod"><div class="xm-mt">设备管理页</div><div class="xm-ms">设备列表・在线状态・配置</div></div>
<div class="xm-mod"><div class="xm-mt">Lua 开发 IDE</div><div class="xm-ms">三栏布局・▶ 运行・■ 停止・日志栏</div></div>
<div class="xm-mod"><div class="xm-mt">插件开发页</div><div class="xm-ms">插件列表・多文件编辑・权限声明</div></div>
<div class="xm-ps" style="margin-top:auto">api.js 统一封装 REST 调用</div>
</div>
<div class="xm-gut">
<div class="xm-gl" style="color:var(--xa-blue)">REST<br>请求</div>
<div class="xm-dot xm-fall" style="background:var(--xa-blue)"></div>
<div class="xm-dot xm-fall" style="background:var(--xa-blue);animation-delay:.9s"></div>
<div class="xm-dot xm-fall" style="background:var(--xa-blue);animation-delay:1.8s"></div>
<div class="xm-dot xm-rise" style="background:var(--xa-gray);animation-delay:.4s"></div>
<div class="xm-dot xm-rise" style="background:var(--xa-gray);animation-delay:2.1s"></div>
<div class="xm-gl">结果<br>回传</div>
</div>
<div class="xm-panel">
<div><div class="xm-ph">服务端 · esp-ai-server</div><div class="xm-ps">FastAPI（:8088）— 系统大脑</div></div>
<div class="xm-mod is-blue"><div class="xm-mt">REST API</div><div class="xm-ms">/lua_trigger run・stop、插件管理、规则 CRUD</div></div>
<div class="xm-vmark">▾</div>
<div class="xm-mod is-purple"><div class="xm-mt">插件运行时</div><div class="xm-ms">沙箱裁决 + 权限门・约 50 个 SDK 操作</div></div>
<div class="xm-mod is-amber"><div class="xm-mt">Lua 触发引擎</div><div class="xm-ms">事件/定时/设备上线 → 自动下发脚本</div></div>
<div class="xm-vregion">
<div class="xm-vh">语音 AI 管线 · 一问一答</div>
<div class="xm-vstep"><b style="color:var(--xa-teal)">③ ASR</b> 语音识别：音频 → 文本</div>
<div class="xm-vstep"><b style="color:var(--xa-purple)">④ LLM</b> 生成回复：可调用插件工具</div>
<div class="xm-vstep"><b style="color:var(--xa-teal)">⑤ TTS</b> 合成语音：文本 → 音频分片</div>
</div>
<div class="xm-merge">
<div class="xm-dot xm-fast" style="background:var(--xa-purple);left:22%"></div>
<div class="xm-dot xm-fast" style="background:var(--xa-amber);left:50%;margin-left:-3px;animation-delay:.5s"></div>
<div class="xm-dot xm-fast" style="background:var(--xa-teal);left:78%;margin-left:-3px;animation-delay:1s"></div>
</div>
<div class="xm-mod is-teal"><div class="xm-mt">WebSocket 设备会话</div><div class="xm-ms">长连接枢纽：指令与音频汇合点</div></div>
</div>
<div class="xm-gut">
<div class="xm-gl" style="color:var(--xa-teal)">② 麦克风<br>音频上行</div>
<div class="xm-dot xm-rise" style="background:var(--xa-teal)"></div>
<div class="xm-dot xm-rise" style="background:var(--xa-teal);animation-delay:1.1s"></div>
<div class="xm-dot xm-rise" style="background:var(--xa-teal);animation-delay:2.2s"></div>
<div class="xm-dot xm-fall" style="background:var(--xa-blue);animation-delay:.3s"></div>
<div class="xm-dot xm-fall" style="background:var(--xa-blue);animation-delay:1.4s"></div>
<div class="xm-dot xm-fall" style="background:var(--xa-purple);animation-delay:.9s"></div>
<div class="xm-dot xm-fall" style="background:var(--xa-amber);animation-delay:1.8s"></div>
<div class="xm-gl" style="color:var(--xa-blue)">⑥ TTS<br>下行 / 指令</div>
</div>
<div class="xm-panel">
<div><div class="xm-ph">设备端 · esp-ai-idf-client</div><div class="xm-ps">ESP32-S3 固件（IDF v6.0.2）</div></div>
<div class="xm-mod is-amber"><div class="xm-mt">① 唤醒词「小明同学」</div><div class="xm-ms">本地检测命中 → 开始拾音（不经服务器）</div></div>
<div class="xm-mod is-teal"><div class="xm-mt">WebSocket 客户端</div><div class="xm-ms">音频分片上行・接收下行音频与指令</div></div>
<div class="xm-mod is-teal"><div class="xm-mt">⑦ 扬声器播放</div><div class="xm-ms">TTS 边收边播・说完可继续追问 ↻</div></div>
<div class="xm-mod is-blue"><div class="xm-mt">Lua 运行时</div><div class="xm-ms">25 个注册模块・3s 指令超时・print 日志随脚本结束回传</div></div>
<div class="xm-mod"><div class="xm-mt">网络音频任务</div><div class="xm-ms">独立任务拉流解码・脚本结束后继续播</div></div>
<div class="xm-mod"><div class="xm-mt">本地 HTTP 服务器</div><div class="xm-ms">http.start 状态页・通配符路由</div></div>
<div class="xm-mod"><div class="xm-mt">外设驱动</div><div class="xm-ms">GPIO/I2C/I2S/传感器/LVGL 屏</div></div>
</div>
</div>
<div class="xm-legend">
<div class="xm-li"><span class="xm-sw" style="background:var(--xa-blue)"></span>WS 下行：TTS 音频（⑥）/ 脚本指令</div>
<div class="xm-li"><span class="xm-sw" style="background:var(--xa-purple)"></span>插件 SDK → execute_lua</div>
<div class="xm-li"><span class="xm-sw" style="background:var(--xa-amber)"></span>触发规则下发 / 本地唤醒词</div>
<div class="xm-li"><span class="xm-sw" style="background:var(--xa-teal)"></span>上行语音音频（②）</div>
<div class="xm-li"><span class="xm-sw" style="background:var(--xa-gray)"></span>日志与结果回传</div>
</div>
<div class="xm-seq">语音一问一答：① 唤醒词本地命中 → ② 麦克风音频分片上行 → ③ ASR → ④ LLM（可调插件）→ ⑤ TTS → ⑥ 音频分片下行 → ⑦ 扬声器播放。↻ 多轮追问重复 ②~⑦（会话上下文在服务端保持）；任何时刻喊唤醒词可打断播放与采集。</div>
</div>

> 各层职责明确、通过标准接口解耦：固件只需实现 WebSocket 协议与指令注册；服务端能力以模块化扩展（新增工具/技能/厂商无需改核心）；App 与微信仅消费服务端 API。

## 服务端功能（esp-ai-server）

服务端采用 **分层架构 + 插件体系**：ASR/LLM/TTS 网关由工厂按配置创建；对话能力全部以插件（`src/plugins/<id>/`）形式提供，靠 `manifest.json` 声明元信息与权限、用 `@tool` 注册工具，装/卸、启停、热重载都不需要改核心代码。设备 Lua 应用统一托管在服务端 `data/apps`（应用商店），自动化脚本由 Lua 触发引擎按规则下发执行。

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
| 插件体系 | manifest + @tool | 17 个内置插件（4 核心 + 13 可选）、86 个工具；插件代码跑在服务端沙箱内，通过约 50 个 SDK 操作（设备指令 / HTTP / WebSocket / 存储 / 记忆 / LLM / TTS）操纵设备与外部世界，`require_permission` 权限门 + 沙箱裁决双重防护；详见 [插件 SDK](/plugin/plugin-sdk) 与 [插件沙箱机制](/plugin/sandbox) |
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
| 自动化规则引擎 | Lua 触发 | 微信消息 / 设备上线 / 定时等事件自动执行设备 Lua 脚本；规则在 Web 控制台「自动化」页配置 |
| 音乐播放 | media_player 插件 | 曲库搜索、流式音频、歌词元数据、随机播放/续播、播放历史 |
| 闹钟/提醒 | alarm 插件 | 提醒/闹钟/睡眠定时器，支持 AI 智能解析与使用统计 |
| 天气 | weather 插件 | 实时天气、温湿度、空气质量，并推送天气卡片到屏幕 |
| 表情包 | GIF 表情管理 | 13 个标准槽位，多包切换，后台/App 上传，内置表情制作器（GIF 裁剪缩放） |
| 家庭留言板 | family_board 插件 | 设备间互留语音留言，对方在线立即播报、离线则唤醒时播报 |
| 小游戏/电子书 | 应用商店 + 应用工厂 | 游戏/应用统一由应用商店管理（`data/apps`），语音工具（进游戏菜单/装游戏/电子书）由应用工厂提供 |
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

固件指令系统采用 **注册表 + 自动发现** 架构（详见[固件指令参考](/dev/client/idf-commands)）：`websocket.c` 收到指令后经 `commands_dispatch()` 分发给注册表，按 type + command_id 匹配 handler；`commands/*.c` 由 CMake GLOB 自动收集，目前 14 个指令文件共 50 条指令（另有 `game_mode.c` 注册的应用商店安装/卸载指令）。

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
| Lua 脚本 | Lua 5.4 在线编程 | 固件注册 **25 个模块**（ai / music / lvgl / gpio / adc / ledc / http / net / storage / json / thread / button / keys / sound / sci / i2c / uart / pcnt / rmt / touch / mcpwm 等），从 Web 端 Lua IDE 远程下发在线运行；可起设备本地 HTTP 服务器、播网络音乐、查本机 IP（`net.ip`）、调服务端 AI（`ai.ask/tts/call`）。模块 API 见 [Lua 模块 API 参考](/lua/lua-capabilities)，可跑示例见 [Lua 示例合集](/lua/lua-examples) |
| 应用商店 | 设备端 Lua 应用 | 脚本统一存服务端 `data/apps`，开机自动同步；设备端商店按需安装，Web 后台可远程安装/卸载 |
| 小游戏 | 单键 Lua 游戏 | SD 卡 `/sdcard/games`，无卡时回退 SPIFFS；出厂仅预装 4 款，其余在设备的应用商店里按需下载 |
| 电子书 | Lua 阅读器 | SD 卡 `/sdcard/ebook`，支持安装与翻页 |
| 对讲 | 设备间通话 | 好友列表、呼入振铃、双向音频中继、文字留言 |
| 电量检测 | ADC | 板型配置 `battery_adc_gpio` 后生效，AI 可通过 `get_battery` 查询 |
| SD 卡 | 读写/下载 | 列目录、读写文件、HTTP 下载落盘，AI 可通过 `list_sd_files` 等工具操作 |
| OTA | 远程升级 | 启动自检 + 进度页显示真实下载进度，失败自动回滚 |
| 设备绑定 | 6 位绑定码 | 屏幕显示绑定码，App/Web 输入完成绑定 |
| 指令框架 | 50 条指令 | 14 个指令文件，详见[固件指令参考](/dev/client/idf-commands#指令清单) |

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
| 应用商店（Apps） | 设备 Lua 应用统一管理：上传 zip、上架/下架、查看当前设备已装应用、远程安装/卸载 |
| 自动化（Automation） | 事件触发规则：微信消息/设备上线/定时等事件自动执行设备 Lua 脚本 |
| 工具（Tool） | 工具列表、MCP 服务器与工具配置 |
| MCP | MCP Server 增删改、连通性测试 |
| 插件页（PluginPage） | 插件自带前端页面容器 |
| 个人（Profile） | 账号信息、密码、开发者身份 |
| 微信（Wechat） | 扫码登录、绑定管理 |
| 开发者（Developer） | 插件/本领发布、开发者资料、**Lua 开发 IDE**（三栏布局：脚本列表 / 编辑器 / 运行日志，选设备在线运行、■ 停止中断后台脚本，一键发布到应用商店）、**插件开发**（多文件编辑、权限声明、选设备试运行） |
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
│       ├── commands/         # 指令注册表 + 各指令模块（14 文件 / 50 指令）
│       ├── boards/           # 板级支持包（defs/ 一板一文件 + gen_boards.py）
│       ├── displays/         # 显示驱动（LCD / UART 串口屏）
│       ├── lua/              # Lua 5.4 运行时 + 模块绑定
│       ├── games/            # 出厂内置 Lua 游戏（更多游戏从应用商店同步）
│       ├── game_mode.c       # 游戏模式 + 应用商店同步/远程安装卸载
│       └── websocket.c       # 消息接收 + 分发（勿改）
├── esp-ai-app/               # 手机 App（uni-app）
│   └── pages/                # index（五个 Tab）/ ble（配网）/ asr（引擎配置）
├── esp-ai-web/               # Web 控制台（Vue 3）
│   └── src/views/            # 设备/好友/表情/技能/商店/应用商店/自动化/工具/管理后台…
└── vuepress-starter/         # 本文档站
```

## 开源协议

MIT License —— Python / C++ / Vue 全栈开源，本地化部署，数据自主可控。
