<template>
  <div class="friends-view">
    <!-- 顶部渐变栏 + 首字母水印 -->
    <div class="hero-bar glass">
      <span class="watermark">F</span>
      <div class="hero-text">
        <h2 class="hero-title">好友<span class="text-mint">中心</span></h2>
        <p class="hero-sub">管理对讲好友 · 备注名 · 在线状态</p>
      </div>
      <span class="hero-badge" v-if="currentDevice">
        <span class="hero-dot" :class="{ on: currentDevice.online }"></span>
        {{ currentDevice.online ? '在线' : '离线' }}
      </span>
    </div>

    <!-- 设备选择栏 -->
    <div class="device-bar" v-if="devices.length">
      <button v-for="d in devices" :key="d.device_id || d.id || d.mac"
        class="device-chip" :class="{ selected: isCurrent(d) }"
        @click="emit('select-device', d)">
        <span class="chip-dot" :class="{ on: d.online }"></span>
        <span class="chip-name">{{ d.name || '未命名设备' }}</span>
        <span class="chip-status">{{ d.online ? '在线' : '离线' }}</span>
      </button>
    </div>

    <!-- 未选择设备 -->
    <div v-if="!currentDevice" class="empty-state glass">
      <div class="empty-inner">
        <div class="empty-orb"><svg width="28" height="28" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M23 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/></svg></div>
        <p class="empty-title">未选择设备</p>
        <p class="empty-sub">请在上方选择一台设备后管理好友</p>
      </div>
    </div>

    <template v-else>
      <!-- 好友列表 -->
      <div class="section-card glass card-in">
        <div class="section-head">
          <div class="section-title-wrap">
            <span class="section-ico"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M23 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/></svg></span>
            <span class="section-title">好友列表</span>
            <span class="section-count" v-if="friends.length">{{ friends.length }} 位</span>
          </div>
          <div class="head-actions">
            <span class="section-hint">设备端「好友」页与本列表一致</span>
            <button class="btn-sm btn-ghost" @click="loadFriends" :disabled="friendsLoading">
              {{ friendsLoading ? '加载中' : '刷新' }}
            </button>
          </div>
        </div>

        <div v-if="friendsLoading && !friends.length" class="list-loading">加载中...</div>
        <div v-else-if="!friends.length" class="list-empty">
          还没有好友，从下方「添加好友」开始
        </div>
        <div v-else class="friend-list">
          <div v-for="f in friends" :key="f.device_id" class="friend-row">
            <span class="friend-avatar">{{ avatarChar(f) }}</span>
            <div class="friend-meta">
              <span class="friend-name">{{ f.name || defaultName(f.device_id) }}</span>
              <span class="friend-mac">{{ f.device_id }}</span>
            </div>
            <span class="friend-state" :class="{ on: f.online }">
              <span class="state-dot"></span>{{ f.online ? '在线' : '离线' }}
            </span>
            <div class="friend-ops">
              <button class="btn-sm btn-ghost" @click="startRename(f)">备注</button>
              <button class="btn-sm btn-danger" @click="removeFriend(f)">删除</button>
            </div>
          </div>
        </div>
      </div>

      <!-- 添加好友 -->
      <div class="section-card glass card-in" style="animation-delay:.06s">
        <div class="section-head">
          <div class="section-title-wrap">
            <span class="section-ico"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="9" cy="8" r="4"/><path d="M2 21v-1a6 6 0 0 1 6-6h2a6 6 0 0 1 6 6v1"/><line x1="19" y1="8" x2="19" y2="14"/><line x1="16" y1="11" x2="22" y2="11"/></svg></span>
            <span class="section-title">添加好友</span>
          </div>
          <span class="section-hint">好友关系双向生效，对方列表自动加入本机</span>
        </div>

        <div v-if="candidatesLoading" class="list-loading">加载中...</div>
        <div v-else-if="!candidates.length" class="list-empty">
          没有可添加的设备（后台绑定的其它设备会出现在这里）
        </div>
        <div v-else class="cand-list">
          <div v-for="c in candidates" :key="c.device_id" class="cand-row">
            <span class="cand-avatar">{{ (c.name || c.device_id)[0].toUpperCase() }}</span>
            <div class="friend-meta">
              <span class="friend-name">{{ c.name || '未命名设备' }}</span>
              <span class="friend-mac">{{ c.device_id }}</span>
            </div>
            <span class="friend-state" :class="{ on: c.online }">
              <span class="state-dot"></span>{{ c.online ? '在线' : '离线' }}
            </span>
            <div class="cand-add">
              <input v-model="addNames[c.device_id]" class="cand-input"
                maxlength="32" placeholder="备注名（可空）"
                @keyup.enter="addFriend(c)" />
              <button class="btn-sm btn-mint" @click="addFriend(c)"
                :disabled="adding === c.device_id">
                {{ adding === c.device_id ? '添加中' : (isFriend(c.device_id) ? '已添加' : '添加') }}
              </button>
            </div>
          </div>
        </div>
      </div>
    </template>

    <!-- 备注弹窗 -->
    <transition name="modal-fade">
      <div v-if="renameTarget" class="modal-mask" @click.self="renameTarget = null">
        <div class="modal-card">
          <div class="modal-head">
            <span class="modal-title">修改备注</span>
            <button class="modal-close" @click="renameTarget = null">×</button>
          </div>
          <div class="modal-body">
            <p class="modal-sub">{{ renameTarget.device_id }}</p>
            <input ref="renameInput" v-model="renameName" class="modal-input"
              maxlength="32" placeholder="输入备注名（设备端显示）"
              @keyup.enter="confirmRename" />
          </div>
          <div class="modal-foot">
            <button class="btn-sm btn-ghost" @click="renameTarget = null">取消</button>
            <button class="btn-sm btn-mint" @click="confirmRename">保存</button>
          </div>
        </div>
      </div>
    </transition>
  </div>
</template>

<script setup>
import { ref, watch, onMounted, onBeforeUnmount, nextTick } from 'vue'
import { api } from '../api'

const props = defineProps({
  currentDevice: { type: Object, default: null },
  devices: { type: Array, default: () => [] },
})
const emit = defineEmits(['toast', 'select-device'])

const friends = ref([])
const friendsLoading = ref(false)
const candidates = ref([])
const candidatesLoading = ref(false)
const addNames = ref({})
const adding = ref('')
const renameTarget = ref(null)
const renameName = ref('')
const renameInput = ref(null)
let pollTimer = null

function deviceId(d) { return d?.device_id || d?.id || d?.mac || '' }
function isCurrent(d) { return deviceId(d) && deviceId(d) === deviceId(props.currentDevice) }
function mac() { return deviceId(props.currentDevice) }
function defaultName(id) { return '设备 ' + (id || '').slice(-5) }
function avatarChar(f) {
  const n = f.name || defaultName(f.device_id)
  return (n || '?')[0].toUpperCase()
}
function isFriend(id) { return friends.value.some(f => f.device_id === id) }

async function loadFriends() {
  if (!mac()) return
  friendsLoading.value = true
  try {
    const res = await api.intercomFriends(mac())
    if (res.status === 200 && res.data?.code === 0) {
      friends.value = res.data.data?.friends || []
    } else {
      emit('toast', res.data?.detail || '获取好友列表失败')
    }
  } catch { emit('toast', '获取好友列表失败') }
  friendsLoading.value = false
}

async function loadCandidates() {
  if (!mac()) return
  candidatesLoading.value = true
  try {
    const res = await api.intercomCandidates(mac())
    if (res.status === 200 && res.data?.code === 0) {
      candidates.value = res.data.data?.devices || []
    }
  } catch { /* ignore */ }
  candidatesLoading.value = false
}

async function addFriend(c) {
  if (isFriend(c.device_id)) return
  adding.value = c.device_id
  try {
    const res = await api.intercomAddFriend(mac(), c.device_id, (addNames.value[c.device_id] || '').trim())
    if (res.status === 200 && res.data?.code === 0) {
      emit('toast', `已添加「${c.name || c.device_id}」为好友`)
      addNames.value[c.device_id] = ''
      await loadFriends()
      loadCandidates()
    } else {
      emit('toast', res.data?.detail || '添加失败')
    }
  } catch { emit('toast', '添加失败') }
  adding.value = ''
}

function startRename(f) {
  renameTarget.value = f
  renameName.value = f.name || ''
  nextTick(() => renameInput.value?.focus())
}

async function confirmRename() {
  const t = renameTarget.value
  if (!t) return
  try {
    const res = await api.intercomRenameFriend(mac(), t.device_id, renameName.value.trim())
    if (res.status === 200 && res.data?.code === 0) {
      emit('toast', '备注已保存')
      renameTarget.value = null
      await loadFriends()
    } else {
      emit('toast', res.data?.detail || '保存失败')
    }
  } catch { emit('toast', '保存失败') }
}

async function removeFriend(f) {
  if (!window.confirm(`确定删除好友「${f.name || f.device_id}」？双方列表都会移除。`)) return
  try {
    const res = await api.intercomRemoveFriend(mac(), f.device_id)
    if (res.status === 200 && res.data?.code === 0) {
      emit('toast', '已删除')
      await loadFriends()
      loadCandidates()
    } else {
      emit('toast', res.data?.detail || '删除失败')
    }
  } catch { emit('toast', '删除失败') }
}

function startPolling() {
  stopPolling()
  pollTimer = setInterval(() => {
    if (!mac()) return
    loadFriends()
  }, 10000)
}
function stopPolling() { if (pollTimer) { clearInterval(pollTimer); pollTimer = null } }

watch(() => deviceId(props.currentDevice), (id) => {
  friends.value = []
  candidates.value = []
  if (id) {
    loadFriends()
    loadCandidates()
  }
})

onMounted(() => {
  if (mac()) {
    loadFriends()
    loadCandidates()
  }
  startPolling()
})
onBeforeUnmount(stopPolling)
</script>

<style scoped>
.friends-view { display: flex; flex-direction: column; gap: 16px; }

.hero-bar {
  position: relative;
  overflow: hidden;
  display: flex;
  align-items: center;
  gap: 14px;
  padding: 20px 24px;
  border-radius: 20px;
}
.watermark {
  position: absolute; right: 18px; top: -14px;
  font-size: 110px; font-weight: 800;
  color: rgba(16, 185, 129, 0.08);
  pointer-events: none;
  user-select: none;
}
.hero-text { display: flex; flex-direction: column; gap: 4px; }
.hero-title { margin: 0; font-size: 22px; font-weight: 800; letter-spacing: 0.5px; }
.hero-sub { margin: 0; font-size: 12.5px; color: var(--text-sub); }
.hero-badge {
  margin-left: auto;
  display: inline-flex; align-items: center; gap: 6px;
  font-size: 12px; font-weight: 600;
  padding: 6px 14px;
  border-radius: 999px;
  background: rgba(239, 68, 68, 0.1);
  color: #b91c1c;
}
.hero-badge .hero-dot { width: 8px; height: 8px; border-radius: 50%; background: #ef4444; }
.hero-dot.on { background: #10b981 !important; }
.hero-badge:has(.hero-dot.on) { background: rgba(16, 185, 129, 0.1); color: #047857; }

.device-bar { display: flex; gap: 8px; flex-wrap: wrap; }
.device-chip {
  display: inline-flex; align-items: center; gap: 8px;
  padding: 8px 16px;
  border: 1px solid var(--glass-border);
  border-radius: 999px;
  background: rgba(255, 255, 255, 0.6);
  cursor: pointer;
  font-size: 13px;
  color: var(--text-sub);
  transition: all 0.25s var(--ease);
}
.device-chip:hover { background: rgba(255, 255, 255, 0.85); transform: translateY(-1px); }
.device-chip.selected {
  color: var(--mint-deep);
  font-weight: 600;
  background: var(--mint-soft);
  box-shadow: inset 0 0 0 1px var(--mint-border);
}
.chip-dot { width: 8px; height: 8px; border-radius: 50%; background: #cbd5e1; }
.chip-dot.on { background: #10b981; box-shadow: 0 0 6px rgba(16, 185, 129, 0.6); }
.chip-status { font-size: 11px; opacity: 0.8; }

.section-card {
  border-radius: 20px;
  padding: 18px 22px;
  animation: cardIn 0.4s var(--ease) backwards;
}
@keyframes cardIn {
  from { opacity: 0; transform: translateY(14px); }
  to { opacity: 1; transform: translateY(0); }
}
.section-head {
  display: flex; align-items: center; justify-content: space-between;
  gap: 12px; margin-bottom: 14px; flex-wrap: wrap;
}
.section-title-wrap { display: flex; align-items: center; gap: 8px; }
.section-ico { display: flex; color: var(--mint-deep); }
.section-title { font-size: 15px; font-weight: 700; }
.section-count {
  font-size: 11px; color: var(--mint-deep);
  background: var(--mint-soft);
  padding: 2px 10px; border-radius: 999px;
}
.section-hint { font-size: 12px; color: var(--text-sub); }
.head-actions { display: flex; align-items: center; gap: 10px; }

.list-loading, .list-empty {
  padding: 26px 0;
  text-align: center;
  font-size: 13px;
  color: var(--text-sub);
}

.friend-list, .cand-list { display: flex; flex-direction: column; gap: 10px; }
.friend-row, .cand-row {
  display: flex; align-items: center; gap: 12px;
  padding: 12px 14px;
  border-radius: 14px;
  background: rgba(255, 255, 255, 0.55);
  border: 1px solid var(--glass-border);
  transition: all 0.25s var(--ease);
}
.friend-row:hover, .cand-row:hover { background: rgba(255, 255, 255, 0.8); }

.friend-avatar, .cand-avatar {
  display: inline-flex; align-items: center; justify-content: center;
  width: 40px; height: 40px; border-radius: 50%;
  flex-shrink: 0;
  background: linear-gradient(135deg, #34d399, #059669);
  color: #fff; font-size: 16px; font-weight: 700;
  box-shadow: 0 2px 8px rgba(5, 150, 105, 0.25);
}
.friend-meta { display: flex; flex-direction: column; gap: 2px; min-width: 0; flex: 1; }
.friend-name { font-size: 14px; font-weight: 600; color: var(--text-main); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.friend-mac { font-size: 11px; color: var(--text-sub); font-family: ui-monospace, monospace; }

.friend-state {
  display: inline-flex; align-items: center; gap: 6px;
  font-size: 12px; color: var(--text-sub);
  flex-shrink: 0;
}
.state-dot { width: 7px; height: 7px; border-radius: 50%; background: #cbd5e1; }
.friend-state.on { color: #047857; font-weight: 600; }
.friend-state.on .state-dot { background: #10b981; box-shadow: 0 0 6px rgba(16, 185, 129, 0.6); }

.friend-ops { display: flex; gap: 8px; flex-shrink: 0; }

.cand-add { display: flex; gap: 8px; flex-shrink: 0; }
.cand-input {
  width: 150px;
  padding: 7px 12px;
  font-size: 13px;
  border: 1px solid var(--glass-border);
  border-radius: 10px;
  background: rgba(255, 255, 255, 0.85);
  outline: none;
  transition: border 0.2s var(--ease);
}
.cand-input:focus { border-color: var(--mint-deep); }

/* 弹窗 */
.modal-mask {
  position: fixed; inset: 0; z-index: 250;
  background: rgba(15, 23, 42, 0.35);
  backdrop-filter: blur(4px);
  display: flex; align-items: center; justify-content: center;
}
.modal-card {
  width: min(380px, calc(100vw - 40px));
  background: rgba(255, 255, 255, 0.95);
  border: 1px solid var(--glass-border);
  border-radius: 18px;
  padding: 18px 20px;
  box-shadow: 0 20px 60px rgba(23, 52, 74, 0.25);
}
.modal-head { display: flex; align-items: center; justify-content: space-between; margin-bottom: 12px; }
.modal-title { font-size: 16px; font-weight: 700; }
.modal-close { border: none; background: none; font-size: 20px; color: var(--text-sub); cursor: pointer; line-height: 1; }
.modal-sub { margin: 0 0 8px; font-size: 11px; color: var(--text-sub); font-family: ui-monospace, monospace; }
.modal-input {
  width: 100%;
  padding: 10px 14px;
  font-size: 14px;
  border: 1px solid var(--glass-border);
  border-radius: 12px;
  background: rgba(255, 255, 255, 0.9);
  outline: none;
  box-sizing: border-box;
}
.modal-input:focus { border-color: var(--mint-deep); }
.modal-foot { display: flex; justify-content: flex-end; gap: 10px; margin-top: 16px; }

.modal-fade-enter-active, .modal-fade-leave-active { transition: opacity 0.25s var(--ease); }
.modal-fade-enter-from, .modal-fade-leave-to { opacity: 0; }

@media (max-width: 640px) {
  .friend-row, .cand-row { flex-wrap: wrap; }
  .cand-add { width: 100%; }
  .cand-input { flex: 1; width: auto; }
}
</style>
