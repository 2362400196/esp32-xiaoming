<template>
  <Teleport to="body">
    <transition name="pop">
      <div v-if="open" class="device-picker-mask" @click.self="close">
        <div class="device-picker-panel">
          <button class="detail-close" @click="close">
            <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round">
              <line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/>
            </svg>
          </button>

          <div class="picker-header">
            <h3 class="detail-name">{{ title }}</h3>
            <p class="picker-sub">{{ subtitle }}</p>
          </div>

          <div class="picker-body">
            <div v-if="devices.length === 0" class="picker-empty">
              暂无可用设备，请先在设备页添加并绑定设备。
            </div>
            <div v-else class="device-list">
              <label v-for="d in devices" :key="deviceKey(d)"
                class="device-row" :class="{ on: selected.includes(deviceKey(d)) }">
                <input type="checkbox" :value="deviceKey(d)"
                  :checked="selected.includes(deviceKey(d))"
                  @change="toggle(deviceKey(d))" />
                <div class="device-info">
                  <div class="device-name-row">
                    <span class="device-name">{{ d.name || deviceKey(d) }}</span>
                    <span v-if="d.online" class="dot online"></span>
                    <span v-else class="dot offline"></span>
                  </div>
                  <span class="device-meta">{{ deviceMeta(d) }}</span>
                </div>
              </label>
            </div>
          </div>

          <div class="picker-footer">
            <span class="picker-count">已选 {{ selected.length }} 台设备</span>
            <button class="btn-ghost" @click="close">取消</button>
            <button class="btn-mint" :disabled="selected.length === 0 || loading" @click="confirm">
              {{ loading ? '处理中…' : confirmText }}
            </button>
          </div>
        </div>
      </div>
    </transition>
  </Teleport>
</template>

<script setup>
import { ref, watch } from 'vue'

const props = defineProps({
  open: { type: Boolean, default: false },
  devices: { type: Array, default: () => [] },
  title: { type: String, default: '选择目标设备' },
  subtitle: { type: String, default: '勾选要安装到的设备（可多选），安装后仅这些设备可用' },
  confirmText: { type: String, default: '确认安装' },
  loading: { type: Boolean, default: false },
})

const emit = defineEmits(['update:open', 'confirm'])

const selected = ref([])

// 弹窗打开时预选当前设备（如果存在）
watch(() => props.open, (v) => {
  if (v) {
    selected.value = []
    // 尝试预选第一台在线设备
    const online = props.devices.find(d => d.online)
    if (online) selected.value = [deviceKey(online)]
  }
})

function deviceKey(d) {
  return d.device_id || d.id || d.mac || d.device_key || ''
}

function deviceMeta(d) {
  const parts = []
  if (d.mac) parts.push(d.mac)
  if (d.firmware) parts.push('固件 ' + d.firmware)
  if (d.online) parts.push('在线')
  else parts.push('离线')
  return parts.join(' · ')
}

function toggle(key) {
  const i = selected.value.indexOf(key)
  if (i >= 0) selected.value.splice(i, 1)
  else selected.value.push(key)
}

function close() {
  emit('update:open', false)
}

function confirm() {
  emit('confirm', [...selected.value])
}
</script>

<style scoped>
.device-picker-mask {
  position: fixed; inset: 0; z-index: 300;
  display: flex; align-items: center; justify-content: center;
  background: rgba(15, 23, 42, 0.55); backdrop-filter: blur(8px) saturate(130%);
  -webkit-backdrop-filter: blur(8px) saturate(130%);
}
.device-picker-panel {
  width: min(520px, 94vw); max-height: 86vh;
  display: flex; flex-direction: column;
  padding: min(28px, 4vw) min(32px, 5vw) 22px; border-radius: var(--radius-xl);
  background: var(--grad-panel);
  box-shadow: var(--shadow-hover), var(--glass-hi); position: relative;
}

.picker-header { margin-bottom: 16px; }
.detail-name { font-size: 18px; font-weight: 700; margin: 0; }
.picker-sub { margin: 4px 0 0; font-size: 12px; color: var(--text-dim); line-height: 1.5; }

.picker-body {
  flex: 1; min-height: 0; overflow-y: auto;
  padding: 12px 14px; border: 1px solid var(--glass-border);
  border-radius: var(--radius-sm); background: var(--glass-bg-strong);
  display: flex; flex-direction: column; gap: 6px;
}
.picker-empty {
  padding: 28px 12px; text-align: center;
  font-size: 13px; color: var(--text-dim);
}

.device-row {
  display: flex; align-items: flex-start; gap: 12px;
  padding: 10px 12px; border-radius: var(--radius-sm);
  border: 1px solid var(--glass-border); background: rgba(255, 255, 255, 0.4);
  cursor: pointer; transition: all 0.2s var(--ease);
}
.device-row:hover { border-color: var(--mint-border); background: var(--mint-softer); }
.device-row.on {
  border-color: var(--mint-border); background: var(--mint-soft);
  box-shadow: 0 0 0 2px var(--mint-soft);
}
.device-row input[type="checkbox"] {
  margin-top: 3px; width: 18px; height: 18px;
  accent-color: var(--mint-deep); cursor: pointer; flex-shrink: 0;
}
.device-info { flex: 1; min-width: 0; }
.device-name-row { display: flex; align-items: center; gap: 8px; }
.device-name { font-size: 14px; font-weight: 600; color: var(--text-main); }
.dot { width: 7px; height: 7px; border-radius: 50%; flex-shrink: 0; }
.dot.online { background: #22c55e; }
.dot.offline { background: #94a3b8; }
.device-meta {
  display: block; margin-top: 3px;
  font-size: 11px; color: var(--text-dim);
}

.picker-footer {
  display: flex; align-items: center; gap: 10px;
  margin-top: 14px; padding-top: 14px;
  border-top: 1px solid var(--glass-border-soft);
}
.picker-count { flex: 1; font-size: 13px; color: var(--text-dim); }
.btn-mint {
  padding: 8px 20px; border-radius: var(--radius-sm); border: none;
  background: var(--grad-mint); color: #fff;
  font-size: 13px; font-weight: 600; cursor: pointer;
  box-shadow: var(--shadow-mint); transition: all 0.2s var(--ease);
}
.btn-mint:hover { filter: brightness(1.08); transform: translateY(-1px); }
.btn-mint:disabled { opacity: 0.4; cursor: not-allowed; }
.btn-ghost {
  padding: 8px 20px; border-radius: var(--radius-sm);
  border: 1px solid var(--glass-border); background: rgba(255, 255, 255, 0.6);
  color: var(--text-sub); font-size: 13px; font-weight: 600;
  cursor: pointer; transition: all 0.2s var(--ease);
}
.btn-ghost:hover { border-color: var(--mint-border); background: var(--mint-softer); }

.detail-close {
  position: absolute; top: 14px; right: 14px;
  width: 32px; height: 32px; border-radius: 50%; border: none;
  background: var(--glass-bg-strong); color: var(--text-sub); cursor: pointer;
  display: flex; align-items: center; justify-content: center;
  backdrop-filter: var(--glass-blur-sm); transition: all 0.2s var(--ease);
}
.detail-close:hover { background: var(--danger-soft); color: var(--danger); }

.pop-enter-active, .pop-leave-active { transition: all 0.3s var(--ease); }
.pop-enter-from, .pop-leave-to { opacity: 0; transform: scale(0.95) translateY(10px); }
</style>
