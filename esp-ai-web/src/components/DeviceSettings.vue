﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿﻿<template>
  <div class="settings-mask" @click.self="$emit('close')">
    <div class="settings-panel">
      <div class="settings-head">
        <div class="head-titles">
          <h3 class="settings-title">设备设置</h3>
          <span class="settings-device">{{ device?.name || '设备' }}</span>
        </div>
        <button class="settings-close" @click="$emit('close')" aria-label="关闭">✕</button>
      </div>

      <!-- 选项卡 -->
      <div class="tabs-bar">
        <button v-for="t in tabs" :key="t.id" class="tab-item"
          :class="{ active: activeTab === t.id }" @click="activeTab = t.id">
          {{ t.label }}
        </button>
      </div>

      <div v-if="loading" class="settings-loading">加载中…</div>

      <div v-else class="settings-body">
        <transition name="tab-slide" mode="out-in">
        <!-- ============ ASR ============ -->
        <section v-if="activeTab === 'asr'" key="asr" class="tab-pane">
          <div class="block">
            <p class="block-label">引擎</p>
            <div class="engine-row">
              <button v-for="e in asrEngines" :key="e.id" class="engine-chip"
                :class="{ active: asrEngine === e.id, 'engine-chip-dim': e.installed === false }"
                :title="e.installed === false ? '对应插件未安装，请在插件商店安装' : ''"
                @click="asrEngine = e.id">{{ e.name }}</button>
            </div>
          </div>
          <div class="block" v-if="asrEngine === 'volcengine'">
            <p class="block-label">API Key</p>
            <div class="input-wrap">
              <input class="input input-inner" :type="showKey.volcengine ? 'text' : 'password'"
                placeholder="请输入字节跳动 API Key" v-model="form.asr_api_key" />
              <button class="eye-btn" @click="showKey.volcengine = !showKey.volcengine">
                <span class="eye-icon" :class="{ off: !showKey.volcengine }"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/></svg></span>
              </button>
            </div>
          </div>
          <div class="block" v-if="asrEngine === 'volcengine'">
            <div class="collapse-head" @click="asrPoolOpen = !asrPoolOpen">
              <span class="collapse-title">超时与连接池</span>
              <span class="collapse-arrow" :class="{ open: asrPoolOpen }">▾</span>
            </div>
            <div v-if="asrPoolOpen" class="collapse-body">
              <div class="block">
                <p class="block-label">无人说话超时（秒）</p>
                <input class="input" type="number" min="1" max="120" placeholder="5（留空用全局默认）" v-model.number="form.asr_no_speech_timeout" />
                <p class="form-tip">ASR 启动后无识别结果时退出，留空则用服务器全局配置</p>
              </div>
              <div class="block">
                <p class="block-label">说话后静默超时（秒）</p>
                <input class="input" type="number" min="1" max="30" placeholder="2（留空用全局默认）" v-model.number="form.asr_silence_timeout" />
                <p class="form-tip">用户说完话后静默多久进入 LLM，留空则用服务器全局配置</p>
              </div>
              <div class="block">
                <p class="block-label">最大并发数</p>
                <input class="input" type="number" min="1" max="500" placeholder="100（留空用全局默认）" v-model.number="form.asr_max_concurrency" />
                <p class="form-tip">ASR 同时处理的最大会话数，留空则用服务器全局配置</p>
              </div>
              <div class="block">
                <div class="toggle-row">
                  <div class="toggle-label">
                    <p class="toggle-title">启用连接池</p>
                    <p class="toggle-sub">复用 ASR WebSocket 连接，降低首字延迟</p>
                  </div>
                  <button class="ios-toggle" :class="{ on: form.asr_enable_pool }" @click="form.asr_enable_pool = !form.asr_enable_pool">
                    <span class="knob"></span>
                  </button>
                </div>
              </div>
              <div class="block">
                <p class="block-label">池最大连接数</p>
                <input class="input" type="number" min="1" max="500" placeholder="100（留空用全局默认）" v-model.number="form.asr_pool_max_size" />
              </div>
              <div class="block">
                <p class="block-label">池最小连接数</p>
                <input class="input" type="number" min="0" max="100" placeholder="2（留空用全局默认）" v-model.number="form.asr_pool_min_size" />
              </div>
              <div class="block">
                <p class="block-label">心跳间隔（秒）</p>
                <input class="input" type="number" min="5" max="300" placeholder="30（留空用全局默认）" v-model.number="form.asr_pool_heartbeat_interval" />
              </div>
              <div class="block">
                <p class="block-label">空闲超时（秒）</p>
                <input class="input" type="number" min="10" max="3600" placeholder="300（留空用全局默认）" v-model.number="form.asr_pool_idle_timeout" />
              </div>
              <div class="block">
                <p class="block-label">连接超时（秒）</p>
                <input class="input" type="number" min="1" max="60" placeholder="15（留空用全局默认）" v-model.number="form.asr_pool_connection_timeout" />
              </div>
              <p class="form-tip">连接池为全局共享，首个连接的设备参数优先生效，留空则用服务器全局配置</p>
            </div>
          </div>
          <template v-if="asrEngine === 'tencent'">
            <div class="block">
              <p class="block-label">App ID</p>
              <input class="input" type="text" placeholder="请输入腾讯云 App ID" v-model="form.tencent_app_id" />
            </div>
            <div class="block">
              <p class="block-label">Secret ID</p>
              <input class="input" type="text" placeholder="请输入腾讯云 Secret ID" v-model="form.tencent_secret_id" />
            </div>
            <div class="block">
              <p class="block-label">Secret Key</p>
              <div class="input-wrap">
                <input class="input input-inner" :type="showKey.tencent ? 'text' : 'password'"
                  placeholder="请输入腾讯云 Secret Key" v-model="form.tencent_secret_key" />
                <button class="eye-btn" @click="showKey.tencent = !showKey.tencent">
                  <span class="eye-icon" :class="{ off: !showKey.tencent }"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/></svg></span>
                </button>
              </div>
            </div>
          </template>
          <!-- 非内置引擎：按插件声明的 config_schema 渲染。
               注意用 v-if 而不是 v-else：上一个兄弟是 tencent 的 v-if，
               v-else 会在"选火山"时也成立，导致表单和内置 UI 重复渲染 -->
          <div v-if="!['volcengine', 'tencent'].includes(asrEngine)">
            <SchemaConfigForm v-model="asrExtra" :fields="asrSchemas[asrEngine] || []" />
            <p v-if="!(asrSchemas[asrEngine] || []).length" class="form-tip">
              该引擎未声明配置项，可直接使用；如需专有参数请升级对应插件。
            </p>
          </div>
        </section>

        <!-- ============ LLM ============ -->
        <section v-else-if="activeTab === 'llm'" key="llm" class="tab-pane">
          <div class="block">
            <p class="block-label">引擎</p>
            <div class="engine-row">
              <button v-for="e in llmEngines" :key="e.id" class="engine-chip"
                :class="{ active: llmEngine === e.id, 'engine-chip-dim': e.installed === false }"
                :title="e.installed === false ? '对应插件未安装，请在插件商店安装' : ''"
                @click="llmEngine = e.id">{{ e.name }}</button>
            </div>
          </div>
          <!-- 内置引擎（DeepSeek）保留专门 UI；其他 LLM 提供商（通用 OpenAI 兼容等）
               完全由插件声明的 config_schema 驱动，新增厂商不用改前端 -->
          <template v-if="llmEngine === 'openai'">
          <div class="block">
            <p class="block-label">API Key</p>
            <div class="input-wrap">
              <input class="input input-inner" :type="showKey.deepseek ? 'text' : 'password'"
                placeholder="请输入 DeepSeek API Key" v-model="form.llm_api_key" />
              <button class="eye-btn" @click="showKey.deepseek = !showKey.deepseek">
                <span class="eye-icon" :class="{ off: !showKey.deepseek }"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/></svg></span>
              </button>
            </div>
          </div>
          <div class="block">
            <p class="block-label">模型</p>
            <div class="model-list">
              <button v-for="m in llmModels" :key="m.type" class="model-card"
                :class="{ active: form.llm_model === m.type }" @click="form.llm_model = m.type">
                <span class="model-name">{{ m.name }}</span>
                <span class="model-desc">{{ m.desc }}</span>
              </button>
            </div>
          </div>
          </template>
          <template v-else>
            <SchemaConfigForm v-model="llmExtra" :fields="llmSchemas[llmEngine] || []" />
            <p v-if="!(llmSchemas[llmEngine] || []).length" class="form-tip">
              该引擎未声明配置项，可直接使用；如需专有参数请升级对应插件。
            </p>
          </template>
          <div class="block">
            <div class="toggle-row">
              <div class="toggle-label">
                <p class="toggle-title">自定义提示词</p>
                <p class="toggle-sub">关闭则使用服务器默认人设</p>
              </div>
              <button class="ios-toggle" :class="{ on: customPrompt }" @click="customPrompt = !customPrompt">
                <span class="knob"></span>
              </button>
            </div>
            <div v-if="customPrompt" class="toggle-body">
              <textarea class="input settings-textarea" placeholder="请输入系统提示词" v-model="form.llm_system_prompt" maxlength="500"></textarea>
              <p class="char-count">{{ (form.llm_system_prompt || '').length }} / 500</p>
            </div>
          </div>
          <div class="block">
            <div class="toggle-row">
              <div class="toggle-label">
                <p class="toggle-title">对话记忆</p>
                <p class="toggle-sub">开启后 AI 能记住上下文</p>
              </div>
              <button class="ios-toggle" :class="{ on: memoryOn }" @click="memoryOn = !memoryOn">
                <span class="knob"></span>
              </button>
            </div>
            <div v-if="memoryOn" class="toggle-body">
              <p class="block-label">最大记忆轮数</p>
              <input class="input" type="number" min="1" max="50" placeholder="20" v-model.number="form.llm_memory_max" />
            </div>
          </div>
          <div class="block">
            <div class="toggle-row">
              <div class="toggle-label">
                <p class="toggle-title">Agent 模式</p>
                <p class="toggle-sub">开启后 AI 自主使用全部工具；做应用、装游戏等耗时任务会派发给对应 Agent 后台执行，完成后主动播报结果</p>
              </div>
              <button class="ios-toggle" :class="{ on: agentModeOn }" @click="toggleAgentMode">
                <span class="knob"></span>
              </button>
            </div>
          </div>
        </section>

        <!-- ============ TTS ============ -->
        <section v-else-if="activeTab === 'tts'" key="tts" class="tab-pane">
          <div class="block">
            <p class="block-label">引擎</p>
            <div class="engine-row">
              <button v-for="e in ttsEngines" :key="e.id" class="engine-chip"
                :class="{ active: ttsEngine === e.id, 'engine-chip-dim': e.installed === false }"
                :title="e.installed === false ? '对应插件未安装，请在插件商店安装' : ''"
                @click="ttsEngine = e.id">{{ e.name }}</button>
            </div>
          </div>
          <!-- 火山专属参数（模型/音色/方言/连接池）只对火山有意义，
               其他 provider 的参数完全由插件声明的 schema 驱动 -->
          <template v-if="ttsEngine === 'volcengine'">
          <div class="block">
            <p class="block-label">API Key</p>
            <div class="input-wrap">
              <input class="input input-inner" :type="showKey.tts ? 'text' : 'password'"
                placeholder="请输入字节跳动 API Key" v-model="form.tts_api_key" />
              <button class="eye-btn" @click="showKey.tts = !showKey.tts">
                <span class="eye-icon" :class="{ off: !showKey.tts }"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/></svg></span>
              </button>
            </div>
          </div>
          <div class="block">
            <p class="block-label">模型</p>
            <div class="model-list">
              <button v-for="m in ttsModels" :key="m.type" class="model-card"
                :class="{ active: ttsModel === m.type }" @click="selectTtsModel(m.type)">
                <span class="model-name">{{ m.name }}</span>
                <span class="model-desc">{{ m.desc }}</span>
              </button>
            </div>
          </div>
          <div class="block">
            <p class="block-label">音色</p>
            <template v-if="ttsModel === 'seed-icl-2.0'">
              <AppSelect v-model="form.voice_type" :options="cloneVoices" placeholder="选择复刻音色" allow-custom />
              <p class="form-tip">声音复刻：从列表选择，或直接输入音色 ID（S_ / icl_ 开头）</p>
              <p v-if="cloneVoiceError" class="form-tip">
                未能自动列出复刻音色（{{ cloneVoiceError }}）。合成复刻音色只需要 TTS API Key，
                下方「火山 OpenAPI 密钥」仅用于拉取复刻音色列表，可以不填。
              </p>
            </template>
            <template v-else>
              <AppSelect v-model="form.voice_type" :options="voiceOptions" placeholder="选择音色" allow-custom />
              <p v-if="ttsModel === 'seed-tts-3.0'" class="form-tip">
                3.0 走 HTTP 单向流式接口，支持 100+ 语种/方言、情感标签，按字符计费（1.5 元/万字）；3.0 音色不能与 1.0/2.0 混用。
                需先在火山引擎控制台开通「语音合成大模型 3.0」并给 API Key 授权，否则会自动回退到 2.0 音色（声音会变）。
              </p>
            </template>
          </div>
          <div class="block">
            <p class="block-label">语速 <span class="value-tag">{{ (form.tts_speed_ratio ?? 1.0).toFixed(2) }}</span></p>
            <input class="input" type="range" min="0.5" max="2.0" step="0.05" v-model.number="form.tts_speed_ratio" />
            <p class="form-tip">0.5 慢速 ~ 2.0 快速，默认 1.0</p>
          </div>
          <div class="block">
            <p class="block-label">音量 <span class="value-tag">{{ (form.tts_volume_ratio ?? 1.0).toFixed(2) }}</span></p>
            <input class="input" type="range" min="0.5" max="2.0" step="0.05" v-model.number="form.tts_volume_ratio" />
            <p class="form-tip">0.5 轻声 ~ 2.0 大声，默认 1.0</p>
          </div>
          <div class="block">
            <p class="block-label">音调 <span class="value-tag">{{ (form.tts_pitch_ratio ?? 1.0).toFixed(2) }}</span></p>
            <input class="input" type="range" min="0.5" max="2.0" step="0.05" v-model.number="form.tts_pitch_ratio" />
            <p class="form-tip">0.5 低沉 ~ 2.0 高亢，默认 1.0</p>
          </div>
          <div class="block">
            <p class="block-label">方言</p>
            <AppSelect v-model="form.tts_explicit_dialect" :options="dialectOptions" placeholder="不设置（默认普通话）" />
            <p class="form-tip">指定方言口音，需配合支持方言的音色。可选：北京话、东北话、河南话、陕西话、上海话、四川话、天津话、粤语</p>
          </div>
          <div class="block">
            <div class="collapse-head" @click="ttsPoolOpen = !ttsPoolOpen">
              <span class="collapse-title">TTS 连接池</span>
              <span class="collapse-arrow" :class="{ open: ttsPoolOpen }">▾</span>
            </div>
            <div v-if="ttsPoolOpen" class="collapse-body">
              <div class="block">
                <div class="toggle-row">
                  <div class="toggle-label">
                    <p class="toggle-title">启用连接池</p>
                    <p class="toggle-sub">复用 TTS WebSocket 连接，降低首字延迟</p>
                  </div>
                  <button class="ios-toggle" :class="{ on: form.tts_enable_pool }" @click="form.tts_enable_pool = !form.tts_enable_pool">
                    <span class="knob"></span>
                  </button>
                </div>
              </div>
              <div class="block">
                <p class="block-label">池最大连接数</p>
                <input class="input" type="number" min="1" max="500" placeholder="100（留空用全局默认）" v-model.number="form.tts_pool_max_size" />
              </div>
              <div class="block">
                <p class="block-label">池最小连接数</p>
                <input class="input" type="number" min="0" max="100" placeholder="2（留空用全局默认）" v-model.number="form.tts_pool_min_size" />
              </div>
              <div class="block">
                <p class="block-label">心跳间隔（秒）</p>
                <input class="input" type="number" min="5" max="300" placeholder="30（留空用全局默认）" v-model.number="form.tts_pool_heartbeat_interval" />
              </div>
              <div class="block">
                <p class="block-label">空闲超时（秒）</p>
                <input class="input" type="number" min="10" max="3600" placeholder="300（留空用全局默认）" v-model.number="form.tts_pool_idle_timeout" />
              </div>
              <div class="block">
                <p class="block-label">连接超时（秒）</p>
                <input class="input" type="number" min="1" max="60" placeholder="15（留空用全局默认）" v-model.number="form.tts_pool_connection_timeout" />
              </div>
              <p class="form-tip">连接池为全局共享，首个连接的设备参数优先生效，留空则用服务器全局配置</p>
            </div>
          </div>
          <div class="block">
            <div class="collapse-head" @click="volcOpen = !volcOpen">
              <span class="collapse-title">火山 OpenAPI 密钥</span>
              <span class="collapse-arrow" :class="{ open: volcOpen }">▾</span>
            </div>
            <div v-if="volcOpen" class="collapse-body">
              <div class="block">
                <p class="block-label">AccessKeyId</p>
                <div class="input-wrap">
                  <input class="input input-inner" :type="showKey.volcAk ? 'text' : 'password'"
                    placeholder="以 AKLT 开头" v-model="form.volc_ak" />
                  <button class="eye-btn" @click="showKey.volcAk = !showKey.volcAk">
                    <span class="eye-icon" :class="{ off: !showKey.volcAk }"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/></svg></span>
                  </button>
                </div>
              </div>
              <div class="block">
                <p class="block-label">SecretAccessKey</p>
                <div class="input-wrap">
                  <input class="input input-inner" :type="showKey.volcSk ? 'text' : 'password'"
                    placeholder="SecretAccessKey" v-model="form.volc_sk" />
                  <button class="eye-btn" @click="showKey.volcSk = !showKey.volcSk">
                    <span class="eye-icon" :class="{ off: !showKey.volcSk }"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/></svg></span>
                  </button>
                </div>
              </div>
              <div class="block">
                <p class="block-label">项目名</p>
                <input class="input" type="text" placeholder="默认 default" v-model="form.volc_project" />
              </div>
              <p class="form-tip">
                仅用于自动拉取「声音复刻」音色列表：不填也能用复刻音色，直接在音色框手填 ID（S_ 开头）即可；
                留空则使用服务器 .env 的环境变量配置
              </p>
            </div>
          </div>
          </template>
          <!-- 非火山引擎：按插件声明的 config_schema 渲染，字段由插件自己决定 -->
          <template v-else>
            <SchemaConfigForm v-model="ttsExtra" :fields="ttsSchemas[ttsEngine] || []" />
            <p v-if="!(ttsSchemas[ttsEngine] || []).length" class="form-tip">
              该引擎未声明配置项，可直接使用；如需专有参数请升级对应插件。
            </p>
          </template>
        </section>

        <!-- ============ Wakeup ============ -->
        <section v-else-if="activeTab === 'wakeup'" key="wakeup" class="tab-pane">
          <div class="block">
            <p class="block-label">唤醒回复文本</p>
            <input class="input" type="text" placeholder="我在呢" v-model="form.wakeup_text" maxlength="20" />
            <p class="form-tip">设备唤醒后播报的文本，留空则用服务器全局配置</p>
          </div>
          <div class="block">
            <div class="toggle-row">
              <div class="toggle-label">
                <p class="toggle-title">启用唤醒音频</p>
                <p class="toggle-sub">唤醒后播放提示音</p>
              </div>
              <button class="ios-toggle" :class="{ on: form.wakeup_enable_audio }" @click="form.wakeup_enable_audio = !form.wakeup_enable_audio">
                <span class="knob"></span>
              </button>
            </div>
          </div>
          <div class="block">
            <div class="toggle-row">
              <div class="toggle-label">
                <p class="toggle-title">缓存唤醒音频</p>
                <p class="toggle-sub">预生成音频避免首次延迟</p>
              </div>
              <button class="ios-toggle" :class="{ on: form.wakeup_cache_enabled }" @click="form.wakeup_cache_enabled = !form.wakeup_cache_enabled">
                <span class="knob"></span>
              </button>
            </div>
          </div>
          <div class="block">
            <div class="toggle-row">
              <div class="toggle-label">
                <p class="toggle-title">播放唤醒音频</p>
                <p class="toggle-sub">关闭后唤醒不发声</p>
              </div>
              <button class="ios-toggle" :class="{ on: form.wakeup_play_enabled }" @click="form.wakeup_play_enabled = !form.wakeup_play_enabled">
                <span class="knob"></span>
              </button>
            </div>
          </div>
          <div class="block">
            <p class="block-label">音频来源</p>
            <div class="engine-row">
              <button class="engine-chip" :class="{ active: form.wakeup_audio_source === 'file' }" @click="form.wakeup_audio_source = 'file'">本地文件</button>
              <button class="engine-chip" :class="{ active: form.wakeup_audio_source === 'tts' }" @click="form.wakeup_audio_source = 'tts'">TTS 合成</button>
            </div>
            <p class="form-tip">本地文件优先播放 dou.mp3，TTS 合成则使用唤醒文本实时生成</p>
          </div>
          <div class="block">
            <div class="toggle-row">
              <div class="toggle-label">
                <p class="toggle-title">下一轮播放</p>
                <p class="toggle-sub">唤醒音频推迟到下一轮对话播放</p>
              </div>
              <button class="ios-toggle" :class="{ on: form.wakeup_play_on_next_round }" @click="form.wakeup_play_on_next_round = !form.wakeup_play_on_next_round">
                <span class="knob"></span>
              </button>
            </div>
          </div>

          <div class="block-divider"></div>

          <div class="block">
            <p class="block-label">唤醒灵敏度</p>
            <div class="input-wrap" style="display:flex;align-items:center;gap:10px;">
              <span class="form-tip" style="margin:0;white-space:nowrap;">迟钝</span>
              <input type="range" min="0.40" max="0.90" step="0.05"
                v-model.number="wakeSensitivity" @change="saveWakeSensitivity" style="flex:1;accent-color:#34d399;" />
              <span class="form-tip" style="margin:0;white-space:nowrap;">灵敏</span>
              <span style="font-size:12px;color:#34d399;font-weight:600;min-width:36px;text-align:right;">{{ sensitivityLabel }}</span>
            </div>
            <p class="form-tip">数值为唤醒判定阈值（0.40~0.90），越低越容易唤醒、误唤醒率也越高。修改立即下发生效，无需重启</p>
          </div>

          <div class="block">
            <div class="toggle-row">
              <div class="toggle-label">
                <p class="toggle-title">实时打断</p>
                <p class="toggle-sub">TTS 播放中直接说话即可打断；关闭后仅唤醒词可打断</p>
              </div>
              <button class="ios-toggle" :class="{ on: vadBargeIn }" @click="toggleVadBargeIn">
                <span class="knob"></span>
              </button>
            </div>
            <p class="form-tip" style="margin-top: 10px;">开启后设备在回复播放中检测到人声会立即停止播放并听你说话（回声消除判定，不会误打断）。修改立即下发生效</p>
          </div>
        </section>

        <!-- ============ 显示 ============ -->
        <section v-else-if="activeTab === 'display'" key="display" class="tab-pane">
          <div class="block">
            <div class="toggle-row">
              <div class="toggle-label">
                <p class="toggle-title">机器人模式</p>
                <p class="toggle-sub">只显示表情 GIF，隐藏所有文字、WiFi、电量、音量图标及横条</p>
              </div>
              <button class="ios-toggle" :class="{ on: robotMode }" @click="toggleRobotMode">
                <span class="knob"></span>
              </button>
            </div>
            <p class="form-tip" style="margin-top: 10px;">开启后设备屏幕仅显示表情，适合纯机器人展示场景</p>
          </div>

          <div class="block-divider"></div>

          <div class="block">
            <div class="toggle-row">
              <div class="toggle-label">
                <p class="toggle-title">省电模式</p>
                <p class="toggle-sub">待机后先变暗，再自动灭屏；唤醒时立即恢复原亮度</p>
              </div>
              <button class="ios-toggle" :class="{ on: powerSaveEnabled }" @click="togglePowerSave">
                <span class="knob"></span>
              </button>
            </div>
          </div>

          <div class="block" v-if="powerSaveEnabled">
            <p class="block-label">变暗延时（秒）</p>
            <div class="input-wrap" style="display:flex;align-items:center;gap:10px;">
              <input class="input" type="number" min="5" max="3600"
                v-model.number="powerSaveDimSec" placeholder="30" style="flex:1;" />
              <span class="form-tip" style="margin:0;white-space:nowrap;">待机 {{ powerSaveDimSec || 30 }} 秒后变暗</span>
            </div>
            <p class="block-label" style="margin-top:12px;">灭屏延时（变暗后再等多少秒）</p>
            <div class="input-wrap" style="display:flex;align-items:center;gap:10px;">
              <input class="input" type="number" min="0" max="3600"
                v-model.number="powerSaveOffSec" placeholder="60" style="flex:1;" />
              <span class="form-tip" style="margin:0;white-space:nowrap;">再等 {{ powerSaveOffSec ?? 60 }} 秒后灭屏（0 = 不灭屏）</span>
            </div>
            <div style="margin-top:10px;">
              <button class="btn-ghost" @click="savePowerSave">应用省电设置</button>
            </div>
          </div>

          <div class="block-divider"></div>

          <!-- 硬件档案：DIY 板因人而异，AI 生成应用时按这份档案适配屏幕/按键 -->
          <div class="block">
            <p class="block-label">硬件档案（AI 做应用时按这份适配）</p>
            <div class="input-wrap" style="margin-top:6px;">
              <input class="input" type="text" placeholder="屏幕，如：240x240 / 2.8寸 240x320"
                v-model="hwScreen" spellcheck="false" />
            </div>
            <div class="input-wrap" style="margin-top:8px;">
              <input class="input" type="text" placeholder="按键，如：A/B/BOOT长按；DIY 5键：上/下/左/右/OK"
                v-model="hwKeys" spellcheck="false" />
            </div>
            <div class="input-wrap" style="margin-top:8px;">
              <textarea class="input" rows="2" placeholder="其他硬件备注（可选）：传感器型号、指示灯、特殊接线等"
                v-model="hwExtra" style="resize:vertical;"></textarea>
            </div>
            <p class="form-tip" style="margin-top:8px;">AI 给这台设备写 Lua 应用时会自动把这份档案注入写法指南；留空则按通用默认（240x240、A/B 两键）处理</p>
            <div style="margin-top:10px;">
              <button class="btn-ghost" :disabled="hwSaving" @click="saveHwProfile">
                {{ hwSaving ? '保存中…' : '保存硬件档案' }}
              </button>
            </div>
          </div>

          <div class="block-divider"></div>

          <div class="block">
            <div class="toggle-row">
              <div class="toggle-label">
                <p class="toggle-title">OTA 升级</p>
                <p class="toggle-sub">关闭后设备不会下载/切换后台固件；重新打开后恢复升级</p>
              </div>
              <button class="ios-toggle" :class="{ on: otaEnabled }" @click="toggleOta">
                <span class="knob"></span>
              </button>
            </div>
          </div>
        </section>

        <!-- ============ 连接 ============ -->
        <section v-else-if="activeTab === 'connection'" key="connection" class="tab-pane">
          <div class="block">
            <p class="block-label">服务器地址</p>
            <input class="input" type="text" placeholder="ws://192.168.1.10:8088"
              v-model="serverUrl" spellcheck="false" />
            <p class="form-tip">
              设备连接的服务器地址，支持 ws:// 或 wss://，例如 ws://192.168.1.10:8088。
              保存后新地址会写入设备，设备将在约 3 秒后自动重启并连接新服务器。
            </p>
          </div>
          <div class="block">
            <button class="btn-ghost" :disabled="serverUrlSaving" @click="saveServerUrl">
              {{ serverUrlSaving ? '下发中…' : '保存并应用' }}
            </button>
            <p class="form-tip" style="margin-top:10px;">
              切换后设备将不再连接当前服务器，请确认新地址可正常访问后再操作。
            </p>
          </div>
        </section>

        </transition>
      </div>

      <div class="settings-foot">
        <button class="btn-ghost" @click="$emit('close')">取消</button>
        <button class="btn-mint" :disabled="loading || saving" @click="save">
          {{ saving ? '保存中…' : '保存配置' }}
        </button>
      </div>
    </div>

    </div>
</template>

<script setup>
import { ref, computed, watch } from 'vue'
import AppSelect from './AppSelect.vue'
import SchemaConfigForm from './SchemaConfigForm.vue'
import { api } from '../api'
import { ttsVoices1, ttsVoices2, ttsVoices3 } from '../data/ttsVoices'

const props = defineProps({ device: Object })
const emit = defineEmits(['close', 'toast'])

const loading = ref(false)
const saving = ref(false)
const volcOpen = ref(false)
const asrPoolOpen = ref(false)
const ttsPoolOpen = ref(false)
const customPrompt = ref(false)
const memoryOn = ref(false)
// Agent 模式（设备级开关）：开启后全量工具自主决策 + 耗时任务后台派发
const agentModeOn = ref(false)
// 设备库里是否已存过显式值（"1"/"0"）。没存过就表示沿用服务端默认，
// 此时保存其他设置不能顺手把 agent_mode 写成 "0"——那会永久覆盖全局开关。
const agentModeSaved = ref(null)
// 用户本次是否真的拨过开关
const agentModeDirty = ref(false)

function toggleAgentMode() {
  agentModeOn.value = !agentModeOn.value
  agentModeDirty.value = true
}
const activeTab = ref('asr')
const showKey = ref({ volcengine: false, tencent: false, deepseek: false, tts: false, volcAk: false, volcSk: false })
const asrEngine = ref('volcengine')
// 当前生效的 TTS 引擎：决定读写 tts_config 里的哪一块（默认火山）
const ttsEngine = ref('volcengine')
// 当前生效的 LLM 引擎：决定读取 llm_config 里的哪一块
const llmEngine = ref('openai')
const ttsModel = ref('seed-tts-2.0')
const cloneVoices = ref([])
const cloneVoiceError = ref('')
const robotMode = ref(false)
// 硬件档案（设备级，DIY 板因人而异，AI 生成应用时注入写法指南）
const hwScreen = ref('')
const hwKeys = ref('')
const hwExtra = ref('')
const hwSaving = ref(false)
const powerSaveEnabled = ref(false)
const powerSaveDimSec = ref(30)
const powerSaveOffSec = ref(60)
const otaEnabled = ref(true)
const wakeSensitivity = ref(0.55)
const vadBargeIn = ref(true)
const serverUrl = ref('')
const serverUrlSaving = ref(false)
const sensitivityLabel = computed(() => {
  const v = wakeSensitivity.value
  if (v <= 0.45) return '很灵敏'
  if (v <= 0.55) return '灵敏'
  if (v <= 0.65) return '标准'
  if (v <= 0.75) return '偏钝'
  return '很迟钝'
})
const form = ref({})

const tabs = [
  { id: 'asr', label: '语音识别' },
  { id: 'llm', label: '大模型' },
  { id: 'tts', label: '语音合成' },
  { id: 'wakeup', label: '唤醒' },
  { id: 'display', label: '显示' },
  { id: 'connection', label: '连接' },
]
// 插件配置不再放在设备设置里：ASR / LLM / TTS 走本页的引擎配置，
// 其余插件各有独立页面（导航「我的插件」），设备设置不再保留通用插件表单。
// ASR 引擎列表由服务端按"插件是否安装"下发，默认只有内置的火山引擎
const asrEngines = ref([
  { id: 'volcengine', name: '字节跳动', installed: true },
])
// TTS 引擎列表同样来自服务端（新插件装上就会出现在这里）
const ttsEngines = ref([
  { id: 'volcengine', name: '字节跳动', installed: true },
])
// provider → 该 provider 要填的配置字段（插件 manifest 声明 / 内置兜底）
const asrSchemas = ref({})
const ttsSchemas = ref({})
const llmSchemas = ref({})
// LLM 引擎列表同样来自服务端：内置 DeepSeek（provider=openai）+ 已安装的 LLM 插件
const llmEngines = ref([
  { id: 'openai', name: 'DeepSeek', installed: true },
])
// 非内置 provider 的配置值：字段名由插件自己决定，前端不预设任何键
const asrExtra = ref({})
const ttsExtra = ref({})
const llmExtra = ref({})
// 设备已保存的完整分块配置：切换引擎时用来回填该引擎自己的字段
const savedAsrBlocks = ref({})
const savedTtsBlocks = ref({})
const savedLlmBlocks = ref({})
const BUILTIN_ASR = ['volcengine', 'tencent']

// 切换引擎时回填该引擎的配置（否则切到另一家会看到上一家的残留值）
watch(asrEngine, (p) => {
  asrExtra.value = BUILTIN_ASR.includes(p) ? {} : { ...(savedAsrBlocks.value[p] || {}) }
})
watch(ttsEngine, (p) => {
  ttsExtra.value = p === 'volcengine' ? {} : { ...(savedTtsBlocks.value[p] || {}) }
})
watch(llmEngine, (p) => {
  if (p === 'openai') {
    // 切回内置 DeepSeek：恢复它自己保存的凭据，别把另一家的 Key 显示在 DeepSeek 表单里
    const blk = savedLlmBlocks.value.openai || {}
    form.value.llm_api_key = blk.api_key || ''
    form.value.llm_model = blk.model || 'deepseek-v4-flash'
    llmExtra.value = {}
  } else {
    llmExtra.value = { ...(savedLlmBlocks.value[p] || {}) }
  }
})

/** 拉取某类服务的可用提供商，以及每个 provider 的配置字段声明（schema） */
async function loadProviders(kind) {
  let list = []
  const res = await api.serviceProviders(kind, props.device?.mac || '')
  if (res.status === 200 && res.data?.code === 0) {
    list = res.data.data?.[kind] || []
  } else {
    // 兼容未升级的服务端（无 /plugins/providers）：内置引擎 + 商店里已安装的插件
    const opt = await api.optionalPlugins()
    const installed = (opt.data?.data || []).filter(p => p.installed && (p.provides?.[kind] || []).length)
    const fallbackProvider = kind === 'llm' ? 'openai' : 'volcengine'
    const fallbackLabel = kind === 'llm' ? 'DeepSeek' : '字节跳动'
    list = [{ provider: fallbackProvider, label: fallbackLabel, installed: true }]
    for (const p of installed) {
      const provider = (p.provides[kind] || [])[0]
      const label = String(p.title || p.name || provider).replace(/\s*(ASR|TTS|LLM)\s*提供商\s*$/, '')
      if (!list.some(e => e.provider === provider)) list.push({ provider, label, installed: true })
    }
  }
  return {
    engines: list.map(p => ({
      id: p.provider,
      name: p.label || p.provider,
      installed: p.installed !== false,
    })),
    // provider → 字段声明；插件没声明时服务端会回落到内置声明
    schemas: Object.fromEntries(list.map(p => [p.provider, p.config_schema || []])),
  }
}

/** 拉取当前设备可用的 ASR 提供商（未安装的插件不会出现在列表里） */
async function loadAsrProviders() {
  const r = await loadProviders('asr')
  if (!r.engines.length) return
  asrEngines.value = r.engines
  asrSchemas.value = r.schemas
}

/** 拉取当前设备可用的 TTS 提供商 */
async function loadTtsProviders() {
  const r = await loadProviders('tts')
  if (!r.engines.length) return
  ttsEngines.value = r.engines
  ttsSchemas.value = r.schemas
}

/** 拉取当前设备可用的 LLM 提供商（内置 DeepSeek + 已安装的 LLM 插件） */
async function loadLlmProviders() {
  const r = await loadProviders('llm')
  if (!r.engines.length) return
  // 内置 provider=openai 在设置页里一直叫 DeepSeek，保持老用户熟悉的叫法
  llmEngines.value = r.engines.map(e => (e.id === 'openai' ? { ...e, name: 'DeepSeek' } : e))
  llmSchemas.value = r.schemas
}

/** 设备已保存的引擎若不在可用列表（插件被卸载），仍保留芯片但标注未安装 */
function ensureEngineChip(provider) {
  if (!provider || asrEngines.value.some(e => e.id === provider)) return
  const label = provider === 'tencent' ? '腾讯云' : provider
  asrEngines.value = [...asrEngines.value, { id: provider, name: `${label}（未安装）`, installed: false }]
}

/** TTS 侧的同上：设备存了某引擎但插件已卸载时，别让它的配置凭空消失 */
function ensureTtsEngineChip(provider) {
  if (!provider || ttsEngines.value.some(e => e.id === provider)) return
  const label = provider === 'tencent' ? '腾讯云' : provider
  ttsEngines.value = [...ttsEngines.value, { id: provider, name: `${label}（未安装）`, installed: false }]
}

/** LLM 侧同上：设备存了某引擎但插件被卸载时，保留芯片并标注未安装 */
function ensureLlmEngineChip(provider) {
  if (!provider || llmEngines.value.some(e => e.id === provider)) return
  llmEngines.value = [...llmEngines.value, { id: provider, name: `${provider}（未安装）`, installed: false }]
}
const llmModels = [
  { name: 'deepseek-v4-flash', type: 'deepseek-v4-flash', desc: '快速响应' },
  { name: 'deepseek-v4-pro', type: 'deepseek-v4-pro', desc: '深度推理' },
]
const ttsModels = [
  { name: 'Seed TTS 1.0', type: 'seed-tts-1.0', desc: '基础模型，支持标准音色' },
  { name: 'Seed TTS 2.0', type: 'seed-tts-2.0', desc: '高级模型，支持更多音色' },
  { name: 'Seed TTS 3.0', type: 'seed-tts-3.0', desc: '最新模型，100+ 语种、情感标签' },
  { name: '声音复刻', type: 'seed-icl-2.0', desc: '复刻音色，自定义音色 ID' },
]

// 3.0 音色命名形如 multi_*_v3_uranus_bigtts，只能用于 3.0 接口
const isVoice3 = (voice) => String(voice || '').toLowerCase().includes('_v3_')

const voiceOptions = computed(() => {
  let list = ttsVoices1
  if (ttsModel.value === 'seed-tts-2.0') list = ttsVoices2
  else if (ttsModel.value === 'seed-tts-3.0') list = ttsVoices3
  return list.map(v => ({ label: v.name, value: v.type, tag: v.tag }))
})
const dialectOptions = [
  { label: '北京话', value: 'beijing' },
  { label: '东北话', value: 'dongbei' },
  { label: '河南话', value: 'henan' },
  { label: '陕西话', value: 'shaanxi' },
  { label: '上海话', value: 'shanghai' },
  { label: '四川话', value: 'sichuan' },
  { label: '天津话', value: 'tianjin' },
  { label: '粤语', value: 'yue' },
]

watch(() => props.device, () => { if (props.device) load() }, { immediate: true })

async function load() {
  if (!props.device?.mac) return
  loading.value = true
  // 引擎列表与配置并行拉取：引擎可见性取决于该设备的插件安装状态
  const [res] = await Promise.all([
    api.getConfig(props.device.mac), loadAsrProviders(), loadTtsProviders(), loadLlmProviders(),
  ])
  if (res.status === 200 && res.data?.code === 0) {
    const cfg = res.data.data || {}
    const asrCfg = cfg.asr_config || {}
    const volcAsr = asrCfg.volcengine || {}
    const tencentCfg = asrCfg.tencent || {}
    // TTS 配置按 provider 分块返回：取设备当前 TTS 引擎那一块（旧扁平数据兜底）
    const ttsType = cfg.tts_type || 'volcengine'
    const ttsAll = cfg.tts_config || {}
    const ttsCfg = ttsAll[ttsType] || ttsAll.volcengine
      || (typeof ttsAll.api_key === 'string' ? ttsAll : {})
    const vo = ttsCfg.volc_openapi || {}
    // LLM 凭据同样按 provider 分块：当前引擎的块优先，旧扁平字段兜底
    const llmType = cfg.llm_type || 'openai'
    const llmBlk = (cfg.llm_config || {})[llmType] || {}
    form.value = {
      asr_api_key: volcAsr.api_key || asrCfg.api_key || '',
      asr_no_speech_timeout: volcAsr.no_speech_timeout ?? null,
      asr_silence_timeout: volcAsr.silence_timeout ?? null,
      asr_max_concurrency: volcAsr.max_concurrency ?? null,
      asr_enable_pool: volcAsr.enable_pool ?? true,
      asr_pool_max_size: volcAsr.pool_max_size ?? null,
      asr_pool_min_size: volcAsr.pool_min_size ?? null,
      asr_pool_heartbeat_interval: volcAsr.pool_heartbeat_interval ?? null,
      asr_pool_idle_timeout: volcAsr.pool_idle_timeout ?? null,
      asr_pool_connection_timeout: volcAsr.pool_connection_timeout ?? null,
      tencent_app_id: tencentCfg.app_id || asrCfg.app_id || '',
      tencent_secret_id: tencentCfg.secret_id || asrCfg.secret_id || '',
      tencent_secret_key: tencentCfg.secret_key || asrCfg.secret_key || '',
      llm_api_key: llmBlk.api_key || cfg.llm?.api_key || '',
      llm_model: llmBlk.model || cfg.llm?.model || 'deepseek-v4-flash',
      llm_system_prompt: cfg.llm?.system_prompt || '',
      llm_memory_max: cfg.llm?.memory_max_messages || 20,
      tts_api_key: ttsCfg.api_key || '',
      volc_ak: vo.access_key_id || '',
      volc_sk: vo.secret_access_key || '',
      volc_project: vo.project_name || 'default',
      voice_type: ttsCfg.voice_type || '',
      tts_speed_ratio: ttsCfg.speed_ratio ?? 1.0,
      tts_volume_ratio: ttsCfg.volume_ratio ?? 1.0,
      tts_pitch_ratio: ttsCfg.pitch_ratio ?? 1.0,
      tts_explicit_dialect: ttsCfg.explicit_dialect || '',
      tts_enable_pool: ttsCfg.enable_pool ?? true,
      tts_pool_max_size: ttsCfg.pool_max_size ?? null,
      tts_pool_min_size: ttsCfg.pool_min_size ?? null,
      tts_pool_heartbeat_interval: ttsCfg.pool_heartbeat_interval ?? null,
      tts_pool_idle_timeout: ttsCfg.pool_idle_timeout ?? null,
      tts_pool_connection_timeout: ttsCfg.pool_connection_timeout ?? null,
      wakeup_text: cfg.wakeup?.text ?? '我在呢',
      wakeup_enable_audio: cfg.wakeup?.enable_audio ?? true,
      wakeup_cache_enabled: cfg.wakeup?.cache_enabled ?? true,
      wakeup_play_enabled: cfg.wakeup?.play_enabled ?? true,
      wakeup_audio_source: cfg.wakeup?.source ?? 'tts',
      wakeup_play_on_next_round: cfg.wakeup?.play_on_next_round ?? false,
    }
    asrEngine.value = cfg.asr_provider === 'tencent' ? 'tencent' : 'volcengine'
    ensureEngineChip(asrEngine.value)
    // 老设备可能只存了音色没存 resource_id：3.0 音色按音色名回推模型
    const savedVoice = ttsCfg.voice_type || ''
    if (ttsCfg.resource_id) {
      ttsModel.value = ttsCfg.resource_id
    } else {
      ttsModel.value = isVoice3(savedVoice) ? 'seed-tts-3.0' : 'seed-tts-2.0'
    }
    ttsEngine.value = ttsType
    // 记住已保存的 LLM 分块后再切引擎，切换 watch 才能回填到对应 provider
    savedLlmBlocks.value = cfg.llm_config || {}
    llmEngine.value = llmType
    ensureTtsEngineChip(ttsEngine.value)
    ensureLlmEngineChip(llmEngine.value)
    // 记住已保存的全量分块，供切换引擎时回填
    savedAsrBlocks.value = asrCfg
    savedTtsBlocks.value = ttsAll
    // Agent 模式：设备级开关（"1"/"0"，未设置视为关）
    agentModeOn.value = cfg.agent_mode === '1'
    agentModeSaved.value = cfg.agent_mode === undefined || cfg.agent_mode === null
      ? null : String(cfg.agent_mode)
    agentModeDirty.value = false
    // 非内置引擎的配置整体交给 schema 表单渲染：字段名由插件自己声明，
    // 前端不认识也不需要认识（腾讯是 app_id/secret_id/secret_key，别家又不同）
    asrExtra.value = (asrEngine.value === 'volcengine' || asrEngine.value === 'tencent')
      ? {}
      : { ...(asrCfg[asrEngine.value] || {}) }
    ttsExtra.value = ttsEngine.value === 'volcengine'
      ? {}
      : { ...(ttsAll[ttsEngine.value] || {}) }
    llmExtra.value = llmEngine.value === 'openai'
      ? {}
      : { ...((cfg.llm_config || {})[llmEngine.value] || {}) }
    customPrompt.value = !!form.value.llm_system_prompt
    memoryOn.value = cfg.llm?.memory_enabled === true || cfg.llm?.memory_enabled === undefined
    robotMode.value = cfg.robot_mode === 'true' || cfg.robot_mode === true
    // 硬件档案
    const hw = cfg.hw_profile || {}
    hwScreen.value = hw.screen || ''
    hwKeys.value = hw.keys || ''
    hwExtra.value = hw.extra || ''
    powerSaveEnabled.value = cfg.power_save_enabled === 'true' || cfg.power_save_enabled === true
    powerSaveDimSec.value = cfg.power_save_dim_sec ? parseInt(cfg.power_save_dim_sec) : 30
    powerSaveOffSec.value = cfg.power_save_off_sec !== undefined && cfg.power_save_off_sec !== null
      ? parseInt(cfg.power_save_off_sec) : 60
    otaEnabled.value = cfg.ota?.enabled === undefined ? true : !!cfg.ota.enabled
    wakeSensitivity.value = cfg.wake_sensitivity !== undefined && cfg.wake_sensitivity !== null
      ? parseFloat(cfg.wake_sensitivity) : 0.55
    vadBargeIn.value = cfg.vad_barge_in_enabled === undefined || cfg.vad_barge_in_enabled === 'true' || cfg.vad_barge_in_enabled === true
    serverUrl.value = cfg.server_url || ''
    loadCloneVoices()
  }
  loading.value = false
}

async function loadCloneVoices() {
  if (!props.device?.mac) return
  cloneVoiceError.value = ''
  try {
    const res = await api.cloneVoices(props.device.mac)
    if (res.status === 200 && res.data?.code === 0) {
      const voices = res.data.data?.voices || []
      cloneVoices.value = voices
        .filter(v => /^(s_|icl_|saturn_|dit_)/i.test(v.speaker_id || v.speaker || ''))
        .map(v => ({ label: v.speaker_name || v.speaker_id, value: v.speaker_id || v.speaker, tag: '复刻' }))
    } else {
      cloneVoices.value = []
      cloneVoiceError.value = res.data?.message || '获取复刻音色列表失败'
    }
  } catch (e) {
    cloneVoices.value = []
    cloneVoiceError.value = e?.message || '获取复刻音色列表失败'
  }
}

function selectTtsModel(type) {
  ttsModel.value = type
  // 模型与音色必须匹配：3.0 音色只能配 3.0，1.0/2.0 音色不能用在 3.0 接口上
  if (type === 'seed-tts-3.0') {
    if (!isVoice3(form.value.voice_type)) {
      form.value.voice_type = ttsVoices3[0]?.type || ''
    }
  } else if (type !== 'seed-icl-2.0') {
    if (isVoice3(form.value.voice_type)) {
      form.value.voice_type = (type === 'seed-tts-2.0' ? ttsVoices2 : ttsVoices1)[0]?.type || ''
    }
  }
  if (type === 'seed-icl-2.0') loadCloneVoices()
}

async function toggleRobotMode() {
  const mac = props.device?.mac
  if (!mac) return
  const enabled = !robotMode.value
  robotMode.value = enabled
  const res = await api.setDisplayConfig(mac, { robot_mode: enabled })
  if (res.status !== 200 || res.data?.code !== 0) {
    robotMode.value = !enabled
    emit('toast', '设置失败: ' + (res.data?.message || res.data?.detail || ''))
  } else {
    emit('toast', enabled ? '机器人模式已开启' : '机器人模式已关闭')
  }
}

async function togglePowerSave() {
  const mac = props.device?.mac
  if (!mac) return
  const enabled = !powerSaveEnabled.value
  powerSaveEnabled.value = enabled
  const res = await api.setDisplayConfig(mac, { power_save_enabled: enabled })
  if (res.status !== 200 || res.data?.code !== 0) {
    powerSaveEnabled.value = !enabled
    emit('toast', '设置失败: ' + (res.data?.message || res.data?.detail || ''))
  } else {
    emit('toast', enabled ? '省电模式已开启' : '省电模式已关闭')
  }
}

async function saveHwProfile() {
  if (!props.device?.mac || hwSaving.value) return
  hwSaving.value = true
  try {
    const profile = {
      screen: hwScreen.value.trim(),
      keys: hwKeys.value.trim(),
      extra: hwExtra.value.trim(),
    }
    const res = await api.saveConfig(props.device.mac, { hw_profile: profile })
    if (res.status === 200 && res.data?.code === 0) {
      emit('toast', '硬件档案已保存，AI 生成应用时自动适配')
    } else {
      emit('toast', res.data?.message || res.data?.detail || '保存失败')
    }
  } catch { emit('toast', '保存失败') }
  hwSaving.value = false
}

async function savePowerSave() {
  const mac = props.device?.mac
  if (!mac) return
  const dim = Math.max(5, Math.min(3600, powerSaveDimSec.value || 30))
  const off = Math.max(0, Math.min(3600, powerSaveOffSec.value ?? 60))
  powerSaveDimSec.value = dim
  powerSaveOffSec.value = off
  const res = await api.setDisplayConfig(mac, {
    power_save_dim_sec: dim,
    power_save_off_sec: off,
  })
  if (res.status !== 200 || res.data?.code !== 0) {
    emit('toast', '设置失败: ' + (res.data?.message || res.data?.detail || ''))
  } else {
    emit('toast', off > 0
      ? `省电已设置：待机 ${dim} 秒变暗，再 ${off} 秒灭屏`
      : `省电已设置：待机 ${dim} 秒变暗，不灭屏`)
  }
}

async function toggleOta() {
  const mac = props.device?.mac
  if (!mac) return
  const enabled = !otaEnabled.value
  otaEnabled.value = enabled
  const res = await api.setOtaConfig(mac, enabled)
  if (res.status !== 200 || res.data?.code !== 0) {
    otaEnabled.value = !enabled
    emit('toast', '设置失败: ' + (res.data?.message || res.data?.detail || ''))
  } else {
    emit('toast', enabled ? 'OTA 升级已开启' : 'OTA 升级已关闭')
  }
}

async function saveWakeSensitivity() {
  const mac = props.device?.mac
  if (!mac) return
  const value = Math.max(0.4, Math.min(0.9, wakeSensitivity.value || 0.55))
  wakeSensitivity.value = value
  const res = await api.setWakeSensitivity(mac, value)
  if (res.status !== 200 || res.data?.code !== 0) {
    emit('toast', '设置失败: ' + (res.data?.message || res.data?.detail || ''))
  } else {
    emit('toast', '唤醒灵敏度已更新（' + sensitivityLabel.value + '）')
  }
}

async function toggleVadBargeIn() {
  const mac = props.device?.mac
  if (!mac) return
  const enabled = !vadBargeIn.value
  vadBargeIn.value = enabled
  const res = await api.setVadBargeIn(mac, enabled)
  if (res.status !== 200 || res.data?.code !== 0) {
    vadBargeIn.value = !enabled
    emit('toast', '设置失败: ' + (res.data?.message || res.data?.detail || ''))
  } else {
    emit('toast', enabled ? '实时打断已开启' : '实时打断已关闭（仅唤醒词打断）')
  }
}

async function saveServerUrl() {
  const mac = props.device?.mac
  if (!mac || serverUrlSaving.value) return
  const url = (serverUrl.value || '').trim()
  if (!url) {
    emit('toast', '请输入服务器地址')
    return
  }
  serverUrlSaving.value = true
  const res = await api.setServerUrl(mac, url)
  serverUrlSaving.value = false
  if (res.status !== 200 || res.data?.code !== 0) {
    emit('toast', '设置失败: ' + (res.data?.message || res.data?.detail || ''))
    return
  }
  const data = res.data.data || {}
  serverUrl.value = data.server_url || url
  if (data.pushed) {
    emit('toast', '已下发，设备将在数秒后重启并连接新地址')
  } else if (data.changed) {
    emit('toast', '已保存，但设备当前离线，请等设备上线后再次点击应用')
  } else {
    emit('toast', '设备当前离线，地址已保存；设备上线后再次点击应用即可下发')
  }
}

async function save() {
  if (!props.device?.mac || saving.value) return
  saving.value = true
  // ASR 配置块：内置引擎用固定字段；已装插件的新引擎（腾讯/千问/讯飞…）
  // 直接把 schema 表单里填的值原样提交，前端不预设字段名
  const asrBlock = asrEngine.value === 'tencent'
    ? {
        app_id: form.value.tencent_app_id,
        secret_id: form.value.tencent_secret_id,
        secret_key: form.value.tencent_secret_key,
        ...asrExtra.value,
      }
    : asrEngine.value === 'volcengine'
      ? {
          api_key: form.value.asr_api_key,
          no_speech_timeout: form.value.asr_no_speech_timeout || null,
          silence_timeout: form.value.asr_silence_timeout || null,
          max_concurrency: form.value.asr_max_concurrency || null,
          enable_pool: form.value.asr_enable_pool,
          pool_max_size: form.value.asr_pool_max_size || null,
          pool_min_size: form.value.asr_pool_min_size || null,
          pool_heartbeat_interval: form.value.asr_pool_heartbeat_interval || null,
          pool_idle_timeout: form.value.asr_pool_idle_timeout || null,
          pool_connection_timeout: form.value.asr_pool_connection_timeout || null,
          ...asrExtra.value,
        }
      : { ...asrExtra.value }
  // TTS 配置块：火山有专门的模型/音色/连接池 UI，其他引擎全部走 schema 表单
  const ttsBlock = ttsEngine.value === 'volcengine'
    ? {
        api_key: form.value.tts_api_key,
        resource_id: ttsModel.value,
        voice_type: form.value.voice_type,
        speed_ratio: form.value.tts_speed_ratio,
        volume_ratio: form.value.tts_volume_ratio,
        pitch_ratio: form.value.tts_pitch_ratio,
        explicit_dialect: form.value.tts_explicit_dialect || '',
        enable_pool: form.value.tts_enable_pool,
        pool_max_size: form.value.tts_pool_max_size || null,
        pool_min_size: form.value.tts_pool_min_size || null,
        pool_heartbeat_interval: form.value.tts_pool_heartbeat_interval || null,
        pool_idle_timeout: form.value.tts_pool_idle_timeout || null,
        pool_connection_timeout: form.value.tts_pool_connection_timeout || null,
        volc_openapi: {
          access_key_id: form.value.volc_ak,
          secret_access_key: form.value.volc_sk,
          project_name: form.value.volc_project,
        },
        ...ttsExtra.value,
      }
    : { ...ttsExtra.value }
  // LLM 配置块：内置 DeepSeek 保留专门 UI（base_url 固定 DeepSeek）；
  // 其他引擎（通用 OpenAI 兼容等）原样提交 schema 表单里的值
  const llmBlock = llmEngine.value === 'openai'
    ? {
        api_key: form.value.llm_api_key,
        base_url: 'https://api.deepseek.com/v1',
        model: form.value.llm_model,
      }
    : { ...llmExtra.value }
  const body = {
    asr_provider: asrEngine.value,
    asr_config: { [asrEngine.value]: asrBlock },
    llm_api_key: llmBlock.api_key || '',
    llm_base_url: llmBlock.base_url || '',
    // LLM 凭据按 provider 分块提交，另一家配置不受影响
    llm_type: llmEngine.value,
    llm_config: { [llmEngine.value]: llmBlock },
    llm_model: llmBlock.model || '',
    llm_system_prompt: customPrompt.value ? form.value.llm_system_prompt : '',
    memory_enabled: memoryOn.value,
    memory_max_messages: form.value.llm_memory_max || 20,
    // TTS 配置按 provider 分块提交：只覆盖当前引擎那一块，另一家的设置不会被抹掉
    tts_type: ttsEngine.value,
    tts_config: { [ttsEngine.value]: ttsBlock },
    wakeup_text: form.value.wakeup_text || '我在呢',
    wakeup_enable_audio: form.value.wakeup_enable_audio,
    wakeup_cache_enabled: form.value.wakeup_cache_enabled,
    wakeup_play_enabled: form.value.wakeup_play_enabled,
    wakeup_audio_source: form.value.wakeup_audio_source || 'tts',
    wakeup_play_on_next_round: form.value.wakeup_play_on_next_round,
  }
  // Agent 模式只在"用户真的拨过开关"或"设备已有显式值"时提交：
  // 否则每次改任何设置都会把 agent_mode 写成 "0"，永久覆盖服务端默认开关。
  // 后端对 None 字段是跳过不写的（_apply_config_update）。
  if (agentModeDirty.value || agentModeSaved.value !== null) {
    body.agent_mode = agentModeOn.value ? '1' : '0'
  }
  const res = await api.saveConfig(props.device.mac, body)
  saving.value = false
  if (res.status === 200 && res.data?.code === 0) {
    emit('toast', '设备配置已保存')
    emit('close')
  } else {
    emit('toast', res.data?.message || res.data?.detail || '保存失败')
  }
}
</script>

<style scoped>
/* 玻璃卡片 */
.glass {
  background: var(--grad-card);
  backdrop-filter: var(--glass-blur);
  -webkit-backdrop-filter: var(--glass-blur);
  border: 1px solid var(--glass-border);
  box-shadow: var(--shadow), var(--glass-hi);
  border-radius: var(--radius-lg);
}

/* 遮罩 */
.settings-mask {
  position: fixed; inset: 0; z-index: 200;
  display: flex; align-items: center; justify-content: center;
  background: rgba(17, 24, 39, 0.45);
  backdrop-filter: blur(8px) saturate(1.2);
  -webkit-backdrop-filter: blur(8px) saturate(1.2);
  animation: maskIn 0.25s var(--ease);
}
@keyframes maskIn { from { opacity: 0; } to { opacity: 1; } }

/* 弹窗 */
.settings-panel {
  width: min(560px, 92vw); max-height: 88vh;
  display: flex; flex-direction: column;
  background: var(--grad-panel);
  backdrop-filter: var(--glass-blur);
  -webkit-backdrop-filter: var(--glass-blur);
  border: 1px solid var(--glass-border);
  border-radius: 20px; overflow: hidden;
  box-shadow: 0 24px 60px rgba(16, 24, 40, 0.22), 0 4px 16px rgba(16, 24, 40, 0.08), var(--glass-hi);
  animation: panelIn 0.3s var(--ease);
}
@keyframes panelIn { from { opacity: 0; transform: translateY(16px) scale(0.97); } to { opacity: 1; transform: none; } }

/* 头部 */
.settings-head { display: flex; align-items: center; justify-content: space-between; padding: 18px 24px; border-bottom: 1px solid var(--glass-border-soft); }
.head-titles { display: flex; align-items: center; gap: 12px; min-width: 0; }
.settings-title { font-size: 17px; font-weight: 800; letter-spacing: -0.2px; }
.settings-device { font-size: 12px; font-weight: 600; color: var(--mint-deep); background: var(--mint-soft); border: 1px solid var(--mint-border); padding: 4px 12px; border-radius: 999px; white-space: nowrap; }
.settings-close { border: none; background: transparent; font-size: 15px; color: var(--text-dim); cursor: pointer; width: 32px; height: 32px; border-radius: 8px; display: flex; align-items: center; justify-content: center; transition: all 0.2s var(--ease); flex-shrink: 0; }
.settings-close:hover { color: var(--text-main); background: var(--glass-bg-strong); }

/* 选项卡 */
.tabs-bar {
  display: flex; gap: 6px; padding: 12px 24px 0;
}
.tab-item {
  border: 1px solid transparent; background: transparent; cursor: pointer;
  padding: 6px 14px; font-size: 12px; font-weight: 600; color: var(--text-sub);
  border-radius: 999px; transition: all 0.25s var(--ease);
}
.tab-item:hover { color: var(--text-main); background: var(--glass-bg-strong); }
.tab-item.active {
  background: var(--mint-soft); color: var(--mint-deep);
  border-color: var(--mint-border);
  animation: tabBreathe 2.8s ease-in-out infinite;
}
@keyframes tabBreathe {
  0%, 100% { box-shadow: 0 0 0 0 rgba(16, 185, 129, 0); }
  50% { box-shadow: 0 0 0 3px rgba(16, 185, 129, 0.1); }
}

/* 主体 */
.settings-body { padding: 18px 24px 20px; overflow-y: auto; flex: 1; }
.settings-body::-webkit-scrollbar { width: 6px; }
.settings-body::-webkit-scrollbar-thumb { background: var(--glass-border); border-radius: 999px; }
.settings-loading { padding: 80px; text-align: center; color: var(--text-sub); }

.tab-pane { display: flex; flex-direction: column; gap: 18px; }

/* 选项卡切换动画：旧页上移淡出，新页下移淡入 */
.tab-slide-enter-active, .tab-slide-leave-active { transition: all 0.28s var(--ease); }
.tab-slide-enter-from { opacity: 0; transform: translateY(12px); }
.tab-slide-leave-to { opacity: 0; transform: translateY(-8px); }
.block { display: flex; flex-direction: column; }
.block-label { font-size: 12px; font-weight: 600; color: var(--text-sub); margin-bottom: 8px; }
.form-tip { margin-top: 6px; font-size: 11px; color: var(--text-dim); }
.value-tag { float: right; font-size: 12px; font-weight: 700; color: var(--mint-deep); }
:deep(.input[type="range"]) { -webkit-appearance: none; appearance: none; height: 6px; border-radius: 3px; background: var(--border); outline: none; cursor: pointer; }
:deep(.input[type="range"]::-webkit-slider-thumb) { -webkit-appearance: none; appearance: none; width: 18px; height: 18px; border-radius: 50%; background: var(--mint); border: 2px solid #fff; box-shadow: 0 1px 4px rgba(0,0,0,0.2); cursor: pointer; }
:deep(.input[type="range"]::-moz-range-thumb) { width: 18px; height: 18px; border-radius: 50%; background: var(--mint); border: 2px solid #fff; box-shadow: 0 1px 4px rgba(0,0,0,0.2); cursor: pointer; }

/* 输入框聚焦光环 */
:deep(.input) { transition: border-color 0.2s var(--ease), box-shadow 0.2s var(--ease); background: rgba(255,255,255,0.55); border-color: var(--glass-border); }
:deep(.input:focus) { border-color: var(--mint); box-shadow: 0 0 0 3px rgba(16, 185, 129, 0.12); outline: none; background: rgba(255,255,255,0.75); }
:deep(textarea.input) { background: rgba(255,255,255,0.55); }
:deep(.input[type="range"]) { -webkit-appearance: none; appearance: none; height: 6px; border-radius: 3px; background: var(--border); outline: none; cursor: pointer; box-shadow: none; }

/* 引擎芯片 */
.engine-row { display: flex; gap: 8px; }
.engine-chip { border: 1px solid var(--glass-border); background: rgba(255,255,255,0.6); color: var(--text-sub); border-radius: 999px; padding: 6px 12px; font-size: 12px; font-weight: 600; cursor: pointer; transition: all 0.2s var(--ease); }
.engine-chip:hover { border-color: var(--mint); }
.engine-chip.active { border-color: var(--mint); background: var(--mint-soft); color: var(--mint-deep); animation: chipBreathe 2.5s ease-in-out infinite; }
/* 对应插件未安装的引擎：仍展示（设备可能已有旧配置），但弱化并提示去商店安装 */
.engine-chip-dim { opacity: 0.55; border-style: dashed; }
@keyframes chipBreathe {
  0%, 100% { box-shadow: 0 0 0 0 rgba(16, 185, 129, 0); }
  50% { box-shadow: 0 0 0 3px rgba(16, 185, 129, 0.1); }
}

/* 模型卡片 */
.model-list { display: flex; flex-direction: row; gap: 8px; flex-wrap: wrap; }
.model-card { display: flex; flex-direction: column; gap: 3px; text-align: left; border: 1px solid var(--glass-border); background: rgba(255,255,255,0.55); border-radius: 12px; padding: 10px 14px; cursor: pointer; transition: all 0.25s var(--ease); flex: 1; min-width: 120px; }
.model-card:hover { border-color: var(--mint); transform: translateY(-1px); box-shadow: 0 4px 12px rgba(16,24,40,0.05); }
.model-card.active { border-color: var(--mint); background: var(--mint-soft); box-shadow: 0 4px 14px rgba(16,185,129,0.12); animation: modelBreathe 2.5s ease-in-out infinite; }
@keyframes modelBreathe {
  0%, 100% { box-shadow: 0 4px 14px rgba(16,185,129,0.12); }
  50% { box-shadow: 0 6px 20px rgba(16,185,129,0.2); }
}
.model-name { font-size: 13px; font-weight: 600; }
.model-desc { font-size: 11px; color: var(--text-dim); }

/* 输入框 + 小眼睛 */
.input-wrap { position: relative; }
.input-inner { padding-right: 44px; }
.eye-btn { position: absolute; right: 6px; top: 50%; transform: translateY(-50%); border: none; background: transparent; cursor: pointer; padding: 6px; font-size: 14px; opacity: 0.45; transition: opacity 0.2s; display: flex; align-items: center; }
.eye-btn:hover { opacity: 0.9; }
.eye-icon.off { opacity: 0.25; }

/* iOS 开关 */
.toggle-row { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.toggle-label { flex: 1; min-width: 0; }
.toggle-title { font-size: 13px; font-weight: 600; color: var(--text-main); }
.toggle-sub { margin-top: 2px; font-size: 11px; color: var(--text-dim); }
.ios-toggle { width: 44px; height: 26px; border-radius: 999px; border: none; cursor: pointer; background: #d1d5db; position: relative; transition: background 0.25s var(--ease); flex-shrink: 0; padding: 0; }
.ios-toggle .knob { position: absolute; top: 2px; left: 2px; width: 22px; height: 22px; border-radius: 50%; background: #fff; box-shadow: 0 2px 5px rgba(0,0,0,0.18); transition: transform 0.25s var(--ease); }
.ios-toggle.on { background: var(--mint); }
.ios-toggle.on .knob { transform: translateX(18px); }
.toggle-body { margin-top: 12px; }

/* 字符计数 */
.char-count { margin-top: 6px; font-size: 11px; color: var(--text-dim); text-align: right; }

/* 折叠 */
.collapse-head { display: flex; align-items: center; justify-content: space-between; cursor: pointer; padding: 6px 0; border-radius: 8px; }
.collapse-head:hover .collapse-title { color: var(--mint-deep); }
.collapse-title { font-size: 13px; font-weight: 600; color: var(--text-sub); transition: color 0.2s var(--ease); }
.collapse-arrow { font-size: 12px; color: var(--text-dim); transition: transform 0.25s var(--ease); }
.collapse-arrow.open { transform: rotate(180deg); }
.collapse-body { margin-top: 8px; display: flex; flex-direction: column; gap: 14px; }

.settings-textarea { min-height: 80px; resize: vertical; }

.block-divider { height: 1px; background: var(--glass-border-soft); margin: 4px 0; }

/* 底部按钮区 */
.settings-foot {
  display: flex; justify-content: flex-end; gap: 12px; padding: 16px 24px;
  border-top: 1px solid rgba(255, 255, 255, 0.6);
  background: var(--grad-card);
  backdrop-filter: var(--glass-blur);
  -webkit-backdrop-filter: var(--glass-blur);
  box-shadow: var(--glass-hi), 0 -4px 20px rgba(16, 24, 40, 0.06);
}
.btn-ghost {
  border: 1px solid var(--glass-border);
  background: var(--grad-card);
  backdrop-filter: var(--glass-blur);
  -webkit-backdrop-filter: var(--glass-blur);
  box-shadow: var(--glass-hi);
  color: var(--text-sub); border-radius: 10px; padding: 7px 16px; font-size: 13px; font-weight: 600; cursor: pointer; transition: all 0.25s var(--ease);
}
.btn-ghost:hover { border-color: var(--mint-border); color: var(--mint-deep); background: var(--mint-softer); }
.btn-mint {
  border: 1px solid var(--mint-border);
  cursor: pointer; border-radius: 10px; padding: 7px 16px; font-size: 13px; font-weight: 700; color: #fff;
  background: linear-gradient(135deg, rgba(52,211,153,0.9), rgba(5,150,105,0.9));
  backdrop-filter: var(--glass-blur);
  -webkit-backdrop-filter: var(--glass-blur);
  box-shadow: var(--shadow-mint), var(--glass-hi);
  transition: all 0.25s var(--ease);
}
.btn-mint:hover:not(:disabled) { transform: translateY(-2px); box-shadow: 0 8px 22px rgba(16,185,129,0.3); }
.btn-mint:disabled { opacity: 0.6; cursor: not-allowed; }
</style>
