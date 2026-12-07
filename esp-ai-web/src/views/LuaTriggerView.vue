<template>
  <div class="trigger-view">
    <!-- 顶部渐变栏 + 首字母水印 -->
    <div class="hero-bar glass">
      <span class="watermark">A</span>
      <div class="hero-text">
        <h2 class="hero-title">自动化<span class="text-mint">规则</span></h2>
        <p class="hero-sub">微信消息 · 设备上线 · 定时器 → 自动执行设备 Lua 脚本</p>
      </div>
      <span v-if="deviceId" class="hero-badge">{{ rules.length }} 条规则</span>
    </div>

    <!-- 设备选择 -->
    <div class="section-card glass card-in">
      <div class="section-head">
        <div class="section-title-wrap">
          <span class="section-ico">
            <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="5" y="2" width="14" height="20" rx="3"/><line x1="10" y1="18.5" x2="14" y2="18.5"/></svg>
          </span>
          <span class="section-title">目标设备</span>
        </div>
        <span class="section-hint">规则绑定到设备：事件命中时自动下发 Lua 执行</span>
      </div>
      <div class="device-row">
        <select class="select" :value="deviceId" @change="$emit('select-device', $event.target.value)">
          <option value="" disabled>请选择设备</option>
          <option v-for="d in devices" :key="d.device_id || d.mac" :value="d.device_id || d.mac">
            {{ d.name || d.device_id || d.mac }}{{ d.online ? '' : '（离线）' }}
          </option>
        </select>
        <button class="btn-sm btn-mint" :disabled="!deviceId" @click="openEditor(null)">＋ 新建规则</button>
      </div>
    </div>

    <div v-if="!deviceId" class="empty-state glass card-in">
      <span class="empty-ico">
        <svg width="26" height="26" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M13 2 3 14h7l-1 8 10-12h-7l1-8z"/></svg>
      </span>
      <p class="empty-title">请先选择一台设备</p>
      <p class="empty-sub">在上方选好设备后，这里会列出它的所有自动化规则</p>
    </div>

    <template v-else>
      <!-- 规则列表 -->
      <div v-for="(r, idx) in rules" :key="r.id" class="section-card glass card-in" :style="`animation-delay:.${Math.min(idx, 6) * 0.05}s`">
        <div class="section-head">
          <div class="section-title-wrap">
            <span class="event-badge" :data-event="r.event">{{ eventLabel(r.event) }}</span>
            <span class="section-title">{{ r.note || eventLabel(r.event) }}</span>
          </div>
          <div class="head-actions">
            <span class="fired-hint">上次触发 {{ formatTime(r.last_fired_at) }}</span>
            <label class="switch" :title="r.enabled ? '已启用' : '已停用'">
              <input type="checkbox" :checked="r.enabled" @change="toggleRule(r)" />
              <span class="slider"></span>
            </label>
          </div>
        </div>

        <div class="rule-desc">
          <span v-if="r.event === 'wechat_message' && r.match_text" class="desc-chip">关键词「{{ r.match_text }}」</span>
          <span v-else-if="r.event === 'wechat_message'" class="desc-chip">任意消息</span>
          <span v-if="r.event === 'timer_interval'" class="desc-chip">每 {{ r.interval_seconds }} 秒</span>
          <span v-if="r.event === 'timer_daily'" class="desc-chip">每天 {{ r.daily_time }}</span>
          <span v-if="!r.device_id" class="desc-chip follow">跟随消息发送者的绑定设备</span>
          <span v-if="r.cooldown_seconds" class="desc-chip">防抖 {{ r.cooldown_seconds }}s</span>
          <span class="desc-chip dim">超时 {{ r.timeout }}s</span>
        </div>

        <pre class="rule-code">{{ r.code }}</pre>

        <div v-if="testResult && testingDone === r.id" class="test-result" :class="{ ok: testResult.status === 'ok' }">
          {{ testResult.status === 'ok' ? '✓ 执行成功' : `✗ ${testResult.status}` }}{{ testResult.detail ? '：' + testResult.detail : '' }}{{ testResult.result ? ' → ' + String(testResult.result).slice(0, 200) : '' }}
        </div>

        <div class="rule-actions">
          <button class="btn-sm btn-mint" :disabled="testing === r.id" @click="testRule(r)">
            {{ testing === r.id ? '执行中…' : '▶ 测试' }}
          </button>
          <button class="btn-sm btn-ghost" @click="openEditor(r)">编辑</button>
          <button class="btn-sm btn-danger" @click="removeRule(r)">删除</button>
        </div>
      </div>

      <div v-if="rules.length === 0 && !loading" class="empty-state glass card-in">
        <span class="empty-ico">
          <svg width="26" height="26" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M13 2 3 14h7l-1 8 10-12h-7l1-8z"/></svg>
        </span>
        <p class="empty-title">还没有规则</p>
        <p class="empty-sub">点上方「＋ 新建规则」创建第一条自动化</p>
      </div>

      <!-- 编辑表单 -->
      <div v-if="editing" class="section-card glass card-in editor">
        <div class="section-head">
          <div class="section-title-wrap">
            <span class="section-ico">
              <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4Z"/></svg>
            </span>
            <span class="section-title">{{ editing.id ? '编辑规则' : '新建规则' }}</span>
          </div>
        </div>

        <div class="form-row">
          <span class="field-label">触发事件</span>
          <div class="event-pick">
            <button v-for="e in EVENTS" :key="e.id" type="button" class="event-opt"
              :class="{ active: form.event === e.id }"
              @click="form.event = e.id">{{ e.label }}</button>
          </div>
          <span class="field-hint">{{ currentEventHint }}</span>
        </div>

        <div v-if="form.event === 'wechat_message'" class="form-row">
          <span class="field-label">关键词过滤</span>
          <input v-model="form.match_text" class="input" placeholder="消息包含该文字才触发；留空 = 任意消息" />
        </div>

        <div v-if="form.event === 'timer_interval'" class="form-row">
          <span class="field-label">间隔秒数</span>
          <input v-model.number="form.interval_seconds" class="input narrow" type="number" min="15" step="1" />
          <span class="field-hint">最小 15 秒</span>
        </div>

        <div v-if="form.event === 'timer_daily'" class="form-row">
          <span class="field-label">触发时刻</span>
          <input v-model="form.daily_time" class="input narrow" type="time" />
          <span class="field-hint">错过 10 分钟内仍会补触发一次</span>
        </div>

        <div class="form-row">
          <span class="field-label">Lua 脚本</span>
          <textarea v-model="form.code" class="input code-area" rows="6" spellcheck="false"
            placeholder="如：ai.tts('收到消息: ' .. (__event.text or ''))"></textarea>
          <span class="field-hint">
            wechat_message 触发可用 <code>__event.text</code> 读消息原文；定时触发可用 <code>__event.triggered_at</code>
          </span>
        </div>

        <div class="form-row">
          <span class="field-label">高级参数</span>
          <span class="adv-item">超时 <input v-model.number="form.timeout" class="input tiny" type="number" min="1" max="60" /> s</span>
          <span class="adv-item">防抖 <input v-model.number="form.cooldown_seconds" class="input tiny" type="number" min="0" /> s</span>
          <label class="adv-item switch-inline"><input v-model="form.enabled" type="checkbox" /> 启用</label>
        </div>

        <div class="form-row">
          <span class="field-label">备注</span>
          <input v-model="form.note" class="input" placeholder="规则名称（可选，显示在列表标题）" />
        </div>

        <div class="editor-actions">
          <button class="btn-mint" :disabled="saving || !form.code.trim()" @click="saveRule">
            {{ saving ? '保存中…' : '保存规则' }}
          </button>
          <button class="btn-ghost" @click="editing = null">取消</button>
        </div>
      </div>
    </template>
  </div>
</template>

<script setup>
import { ref, computed, watch, onMounted } from 'vue'
import { api, formatTime } from '../api'

const props = defineProps({
  currentDevice: { type: Object, default: null },
  devices: { type: Array, default: () => [] },
})
const emit = defineEmits(['toast', 'select-device'])

const EVENTS = [
  { id: 'wechat_message', label: '微信消息', hint: 'Bot 收到微信消息时触发' },
  { id: 'device_online', label: '设备上线', hint: '设备连接/重连服务端时触发' },
  { id: 'session_start', label: '语音会话开始', hint: '每次唤醒开始对话时触发' },
  { id: 'timer_interval', label: '定时间隔', hint: '固定间隔循环触发' },
  { id: 'timer_daily', label: '每日定时', hint: '每天指定时刻触发' },
]

const deviceId = computed(() => props.currentDevice?.device_id || props.currentDevice?.mac || '')
const rules = ref([])
const loading = ref(false)
const editing = ref(null)
const saving = ref(false)
const testing = ref('')
const testingDone = ref('')
const testResult = ref(null)

const form = ref(defaultForm())
function defaultForm() {
  return {
    id: '', device_id: '', event: 'wechat_message', match_text: '',
    code: '', interval_seconds: 60, daily_time: '08:00',
    enabled: true, timeout: 8, cooldown_seconds: 0, note: '',
  }
}

const currentEventHint = computed(() => EVENTS.find(e => e.id === form.value.event)?.hint || '')

function eventLabel(ev) { return EVENTS.find(e => e.id === ev)?.label || ev }

function body(res) { return res?.data || res }

async function loadRules() {
  if (!deviceId.value) { rules.value = []; return }
  loading.value = true
  try {
    const res = body(await api.luaTriggers(deviceId.value))
    if (res && res.code === 0) rules.value = res.data || []
  } catch { /* 静默 */ }
  loading.value = false
}
watch(deviceId, loadRules, { immediate: false })
onMounted(loadRules)

function openEditor(rule) {
  if (rule) {
    form.value = { ...rule, timeout: rule.timeout ?? 8 }
  } else {
    form.value = { ...defaultForm(), device_id: deviceId.value }
  }
  editing.value = true
  testResult.value = null
}

async function saveRule() {
  if (!form.value.code.trim()) { emit('toast', '请填写 Lua 脚本'); return }
  saving.value = true
  try {
    const payload = { ...form.value, device_id: form.value.device_id || deviceId.value }
    const res = body(await api.luaTriggerSave(payload))
    if (res && res.code === 0) {
      emit('toast', form.value.id ? '规则已更新' : '规则已创建')
      editing.value = null
      await loadRules()
    } else {
      emit('toast', (res && res.message) || '保存失败')
    }
  } catch (e) {
    emit('toast', '保存失败: ' + (e.message || e))
  }
  saving.value = false
}

async function toggleRule(r) {
  try {
    const res = body(await api.luaTriggerSave({ ...r, enabled: !r.enabled }))
    if (res && res.code === 0) {
      r.enabled = !r.enabled
      emit('toast', r.enabled ? '规则已启用' : '规则已停用')
    } else {
      emit('toast', (res && res.message) || '操作失败')
    }
  } catch (e) {
    emit('toast', '操作失败: ' + (e.message || e))
  }
}

async function removeRule(r) {
  if (!confirm(`确定删除规则「${r.note || eventLabel(r.event)}」？`)) return
  try {
    const res = body(await api.luaTriggerRemove(r.id))
    if (res && res.code === 0) {
      emit('toast', '已删除')
      await loadRules()
    } else {
      emit('toast', (res && res.message) || '删除失败')
    }
  } catch (e) {
    emit('toast', '删除失败: ' + (e.message || e))
  }
}

async function testRule(r) {
  testing.value = r.id
  testResult.value = null
  try {
    const res = body(await api.luaTriggerTest(r.id))
    if (res && res.data) {
      testResult.value = res.data
      testingDone.value = r.id
    } else {
      emit('toast', (res && res.message) || '测试失败')
    }
  } catch (e) {
    emit('toast', '测试失败: ' + (e.message || e))
  }
  testing.value = ''
}
</script>

<style scoped>
/* 根容器不加 max-width：宽度由 App.vue .stage（--page-max，与 NavBar 同构）统一约束，
 * 与表情/壁纸等其他页面保持一致 */
.trigger-view { padding: 28px 0 56px; }

/* ===== 磨砂玻璃卡片（与其他页面同一套） ===== */
.glass {
  background: var(--grad-card);
  backdrop-filter: var(--glass-blur);
  -webkit-backdrop-filter: var(--glass-blur);
  border: 1px solid var(--glass-border);
  box-shadow: var(--shadow), var(--glass-hi);
  border-radius: var(--radius-lg);
}

/* ===== 顶部渐变栏 ===== */
.hero-bar {
  position: relative; overflow: hidden;
  padding: 30px 34px 24px;
  margin-bottom: 20px;
}
.hero-bar::before {
  content: ''; position: absolute; top: 0; left: 0; right: 0; height: 3px;
  background: var(--grad-brand);
}
.hero-bar::after {
  content: ''; position: absolute; inset: 0;
  background: var(--grad-hero);
  pointer-events: none;
}
.watermark {
  position: absolute; right: 24px; top: 50%;
  transform: translateY(-50%);
  font-size: 120px; font-weight: 900; line-height: 1;
  color: var(--mint); opacity: 0.06;
  pointer-events: none; user-select: none;
}
.hero-text { position: relative; z-index: 1; }
.hero-title { font-size: 24px; font-weight: 800; letter-spacing: -0.3px; }
.hero-sub { margin-top: 4px; font-size: 13px; color: var(--text-sub); }
.hero-badge {
  position: absolute; top: 24px; right: 28px; z-index: 2;
  display: inline-flex; align-items: center; gap: 6px;
  padding: 5px 14px; border-radius: 999px;
  font-size: 12px; font-weight: 600; color: var(--text-sub);
  background: rgba(255, 255, 255, 0.55);
  border: 1px solid var(--glass-border);
  backdrop-filter: var(--glass-blur-sm);
  -webkit-backdrop-filter: var(--glass-blur-sm);
}

/* ===== 区块卡片 ===== */
.section-card {
  padding: clamp(16px, 3vw, 26px);
  margin-bottom: 18px;
}
.section-head {
  display: flex; align-items: center; justify-content: space-between;
  margin-bottom: 14px; flex-wrap: wrap; gap: 10px;
}
.rule-card-head { margin-bottom: 10px; }
.section-title-wrap { display: flex; align-items: center; gap: 10px; min-width: 0; }
.section-ico {
  width: 34px; height: 34px; border-radius: 10px;
  display: flex; align-items: center; justify-content: center;
  color: var(--mint-deep);
  background: var(--mint-soft);
  border: 1px solid var(--mint-border);
  flex-shrink: 0;
}
.section-title { font-size: 15px; font-weight: 700; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.section-hint { font-size: 12px; color: var(--text-dim); }
.head-actions { display: flex; align-items: center; gap: 12px; }
.fired-hint { font-size: 12px; color: var(--text-dim); }

/* 设备选择行 */
.device-row { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; }
.select {
  flex: 1; min-width: 180px;
  padding: 10px 14px;
  font-size: 13px;
  border: 1px solid var(--glass-border);
  border-radius: var(--radius-sm);
  background: var(--glass-bg-strong);
  color: var(--text-main);
  outline: none;
  transition: border-color 0.25s var(--ease), box-shadow 0.25s var(--ease);
}
.select:focus { border-color: var(--mint-border); box-shadow: 0 0 0 3px var(--mint-soft); }

/* ===== 事件徽章 ===== */
.event-badge {
  font-size: 11px; font-weight: 700;
  padding: 4px 12px;
  border-radius: 999px;
  background: var(--mint-soft);
  color: var(--mint-deep);
  border: 1px solid var(--mint-border);
  flex-shrink: 0;
}
.event-badge[data-event="timer_interval"],
.event-badge[data-event="timer_daily"] { background: rgba(14, 165, 233, 0.1); color: #0284c7; border-color: rgba(14, 165, 233, 0.3); }
.event-badge[data-event="device_online"],
.event-badge[data-event="session_start"] { background: rgba(168, 85, 247, 0.1); color: #9333ea; border-color: rgba(168, 85, 247, 0.28); }

/* 描述 chips */
.rule-desc { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 12px; }
.desc-chip {
  font-size: 12px; color: var(--text-sub);
  padding: 4px 12px;
  border-radius: 999px;
  background: var(--glass-bg-soft);
  border: 1px solid var(--glass-border-soft);
}
.desc-chip.follow { color: var(--mint-deep); background: var(--mint-softer); border-color: var(--mint-border); }
.desc-chip.dim { opacity: 0.75; }

/* 代码块 */
.rule-code {
  margin: 0 0 14px;
  padding: 12px 16px;
  font-size: 12px;
  line-height: 1.7;
  font-family: ui-monospace, Consolas, monospace;
  background: rgba(18, 33, 46, 0.045);
  border: 1px solid var(--glass-border-soft);
  border-radius: var(--radius-md);
  color: var(--text-main);
  white-space: pre-wrap;
  word-break: break-all;
  max-height: 110px;
  overflow: hidden;
}

/* 测试结果 */
.test-result {
  font-size: 12px;
  padding: 10px 14px;
  margin-bottom: 14px;
  border-radius: var(--radius-sm);
  background: var(--danger-soft);
  color: var(--danger);
  border: 1px solid rgba(239, 68, 68, 0.2);
  word-break: break-all;
}
.test-result.ok { background: rgba(34, 197, 94, 0.09); color: #16a34a; border-color: rgba(34, 197, 94, 0.25); }

.rule-actions { display: flex; gap: 10px; }

/* ===== 启停开关 ===== */
.switch { position: relative; width: 40px; height: 22px; flex-shrink: 0; cursor: pointer; }
.switch input { opacity: 0; width: 0; height: 0; }
.slider {
  position: absolute; inset: 0;
  background: rgba(143, 160, 173, 0.35);
  border-radius: 999px;
  transition: background 0.25s var(--ease);
}
.slider::before {
  content: '';
  position: absolute;
  width: 16px; height: 16px;
  left: 3px; top: 3px;
  background: #fff;
  border-radius: 50%;
  transition: transform 0.25s var(--ease-spring);
  box-shadow: 0 1px 4px rgba(0, 0, 0, 0.2);
}
.switch input:checked + .slider { background: var(--mint); }
.switch input:checked + .slider::before { transform: translateX(18px); }

/* ===== 空状态 ===== */
.empty-state {
  text-align: center;
  padding: 46px 20px;
}
.empty-ico {
  display: inline-flex; align-items: center; justify-content: center;
  width: 56px; height: 56px;
  border-radius: 18px;
  color: var(--mint);
  background: var(--mint-softer);
  border: 1px solid var(--mint-border);
  margin-bottom: 14px;
}
.empty-title { font-size: 16px; font-weight: 700; color: var(--text-sub); margin: 0; }
.empty-sub { margin: 6px 0 0; font-size: 13px; color: var(--text-dim); }

/* ===== 编辑表单 ===== */
.editor { border-color: var(--mint-border); }
.form-row { display: flex; align-items: flex-start; gap: 12px; flex-wrap: wrap; margin-bottom: 16px; }
.form-row:last-of-type { margin-bottom: 0; }
.field-label { width: 76px; line-height: 38px; font-size: 13px; font-weight: 600; color: var(--text-sub); flex-shrink: 0; }

/* 事件选择 pills */
.event-pick { display: flex; gap: 8px; flex-wrap: wrap; flex: 1; }
.event-opt {
  padding: 8px 16px;
  font-size: 13px;
  border-radius: 999px;
  border: 1px solid var(--glass-border);
  background: var(--glass-bg-soft);
  color: var(--text-sub);
  cursor: pointer;
  transition: all 0.25s var(--ease);
}
.event-opt:hover { border-color: var(--mint-border); background: var(--mint-softer); }
.event-opt.active {
  background: var(--mint-soft);
  border-color: var(--mint);
  color: var(--mint-deep);
  font-weight: 600;
  box-shadow: 0 0 0 3px rgba(16, 185, 129, 0.1);
}

.input {
  flex: 1;
  min-width: 160px;
  padding: 10px 14px;
  font-size: 13px;
  border: 1px solid var(--glass-border);
  border-radius: var(--radius-sm);
  background: var(--glass-bg-strong);
  color: var(--text-main);
  outline: none;
  transition: border-color 0.25s var(--ease), box-shadow 0.25s var(--ease);
}
.input:focus { border-color: var(--mint-border); box-shadow: 0 0 0 3px var(--mint-soft); }
.input.narrow { flex: 0 1 160px; }
.input.tiny { flex: 0 0 64px; min-width: 64px; padding: 6px 8px; line-height: 1.5; }
.code-area {
  font-family: ui-monospace, Consolas, monospace;
  font-size: 12px;
  line-height: 1.7;
  resize: vertical;
  white-space: pre;
}
.field-hint { font-size: 12px; color: var(--text-dim); line-height: 1.7; flex-basis: 100%; padding-left: 88px; }
.field-hint code {
  background: rgba(18, 33, 46, 0.05);
  padding: 1px 6px;
  border-radius: 4px;
  font-size: 11px;
  color: var(--mint-deep);
}
.adv-item { display: inline-flex; align-items: center; gap: 6px; font-size: 13px; color: var(--text-sub); line-height: 38px; }
.switch-inline input { accent-color: var(--mint-deep); width: 16px; height: 16px; }
.editor-actions { display: flex; gap: 12px; margin-top: 4px; }

/* ===== 按钮（对齐全局体系） ===== */
.btn-sm {
  padding: 7px 16px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--glass-border);
  background: var(--glass-bg-strong);
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  transition: all 0.2s var(--ease);
}
.btn-sm:hover { border-color: var(--mint-border); background: var(--mint-softer); }
.btn-sm:disabled { opacity: 0.4; cursor: not-allowed; }
.btn-sm.btn-mint { background: var(--grad-mint); color: #fff; border: none; box-shadow: var(--shadow-mint); }
.btn-sm.btn-mint:hover { filter: brightness(1.08); transform: translateY(-1px); }
.btn-sm.btn-ghost { background: rgba(255, 255, 255, 0.6); color: var(--text-sub); }
.btn-sm.btn-danger { color: var(--danger); border-color: var(--danger-soft); background: transparent; }
.btn-sm.btn-danger:hover { background: var(--danger-soft); border-color: rgba(239, 68, 68, 0.4); }

@media (max-width: 720px) {
  .trigger-view { padding: 16px 0 40px; }
  .hero-bar { padding: 22px 20px 18px; }
  .watermark { font-size: 72px; }
  .hero-badge { position: static; margin-top: 12px; }
  .form-row > .field-label { width: 100%; line-height: 1.5; }
  .field-hint { padding-left: 0; }
  .head-actions { width: 100%; justify-content: space-between; }
}
</style>
