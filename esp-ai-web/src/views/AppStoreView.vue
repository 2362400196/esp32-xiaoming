<template>
  <div class="app-store-view">
    <!-- 工具栏 -->
    <div class="store-toolbar glass card-in">
      <div class="cat-tabs">
        <button v-for="c in categories" :key="c.key" class="cat-tab"
          :class="{ active: category === c.key }" @click="category = c.key">
          {{ c.label }}
          <span class="cat-count">{{ countByCategory(c.key) }}</span>
        </button>
      </div>
      <div v-if="isAdminUser" class="admin-actions">
        <input ref="fileInput" type="file" accept=".zip,application/zip" class="file-input" @change="onFileChange" />
        <button class="btn-mint btn-sm" :disabled="uploading" @click="fileInput?.click()">
          {{ uploading ? '上传中…' : '上传 APP（zip）' }}
        </button>
        <button class="btn-ghost btn-sm" @click="loadApps">刷新</button>
      </div>
    </div>

    <div v-if="loading" class="loading-state glass">
      <div class="spinner"></div>
      <p>正在加载应用…</p>
    </div>

    <div v-else-if="filteredApps.length === 0" class="empty-state glass">
      <div class="empty-icon">
        <svg width="48" height="48" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1" stroke-linecap="round">
          <rect x="3" y="3" width="7" height="7" rx="1.5"/>
          <rect x="14" y="3" width="7" height="7" rx="1.5"/>
          <rect x="3" y="14" width="7" height="7" rx="1.5"/>
          <rect x="14" y="14" width="7" height="7" rx="1.5"/>
        </svg>
      </div>
      <p v-if="apps.length === 0">应用商店暂时还没有应用</p>
      <p v-else>该分类下暂无应用</p>
    </div>

    <div v-else class="app-grid">
      <div v-for="(a, i) in filteredApps" :key="a.id" class="app-card glass card-in"
        :style="{ animationDelay: i * 0.04 + 's' }" @click="openDetail(a)">
        <div class="app-card-header">
          <div class="app-icon">
            <img v-if="a.icon_url" class="app-icon-img" :src="a.icon_url" alt="" @error="a.icon_url = ''" />
            <span v-else>{{ (a.title || a.id).charAt(0).toUpperCase() }}</span>
          </div>
          <div class="app-info">
            <div class="app-title-row">
              <p class="app-name">{{ a.title }}</p>
              <span v-if="installedMap[a.id]" class="badge installed">已安装</span>
              <span v-if="a.featured" class="badge featured">推荐</span>
              <span v-if="a.kind === 'script'" class="badge kind-script" title="无界面能力脚本：执行动作，可被 Agent 调用">能力</span>
              <span v-if="isAdminUser && a.store_meta && !a.store_meta.published" class="badge unpublished">未上架</span>
            </div>
            <p class="app-desc">{{ a.desc || '暂无简介' }}</p>
          </div>
        </div>
        <div class="app-meta-row">
          <span class="meta-item">v{{ a.version }}</span>
          <span class="meta-sep">·</span>
          <span class="meta-item">{{ categoryLabel(a.category) }}</span>
          <span class="meta-sep">·</span>
          <span class="meta-item">{{ formatSize(a.size) }}</span>
        </div>
        <div v-if="isAdminUser" class="admin-row" @click.stop>
          <button v-if="installedMap[a.id]" class="row-btn danger" :disabled="a._busy"
            @click="askRemote(a, 'uninstall')">卸载</button>
          <button v-else-if="!a.featured" class="row-btn" :disabled="a._busy"
            @click="askRemote(a, 'install')">安装</button>
          <button class="row-btn" :disabled="a._busy"
            @click="togglePublished(a)">
            {{ a.store_meta?.published ? '下架' : '上架' }}
          </button>
          <button class="row-btn danger" :disabled="a._busy" @click="askDelete(a)">删除</button>
        </div>
      </div>
    </div>

    <!-- 详情弹窗 -->
    <transition name="pop">
      <div v-if="detailApp" class="detail-mask" @click.self="detailApp = null">
        <div class="detail-panel glass">
          <button class="detail-close" @click="detailApp = null">
            <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round">
              <line x1="18" y1="6" x2="6" y2="18"/>
              <line x1="6" y1="6" x2="18" y2="18"/>
            </svg>
          </button>

          <div class="detail-header">
            <div class="detail-icon">
              <img v-if="detailApp.icon_url" class="detail-icon-img" :src="detailApp.icon_url" alt="" @error="detailApp.icon_url = ''" />
              <span v-else>{{ (detailApp.title || detailApp.id).charAt(0).toUpperCase() }}</span>
            </div>
            <div class="detail-title-area">
              <h3 class="detail-name">{{ detailApp.title }}</h3>
              <p class="detail-author">by {{ detailApp.author || '未知作者' }}</p>
            </div>
          </div>

          <div class="detail-stats">
            <div class="stat-item"><span class="stat-text">版本 v{{ detailApp.version }}</span></div>
            <div class="stat-item"><span class="stat-text">{{ categoryLabel(detailApp.category) }}</span></div>
            <div class="stat-item"><span class="stat-text">{{ formatSize(manifestInfo?.size ?? detailApp.size) }}</span></div>
          </div>

          <div class="detail-section">
            <p class="detail-desc">{{ detailApp.desc || '暂无简介' }}</p>
          </div>

          <div v-if="manifestInfo" class="detail-section">
            <h4 class="detail-sub">权限</h4>
            <div v-if="permissions.length" class="chips">
              <span v-for="p in permissions" :key="p" class="chip">{{ p }}</span>
            </div>
            <div v-else class="detail-empty">无特殊权限</div>
          </div>

          <div v-if="manifestInfo" class="detail-section">
            <h4 class="detail-sub">清单文件（{{ manifestInfo.files.length }} 个）</h4>
            <div class="file-list">
              <div v-for="f in manifestInfo.files" :key="f.name" class="file-row">
                <span class="file-name">{{ f.name }}</span>
                <span class="file-size">{{ formatSize(f.size) }}</span>
              </div>
            </div>
          </div>
          <div v-else-if="detailLoading" class="detail-empty">正在读取清单…</div>
        </div>
      </div>
    </transition>

    <!-- 删除确认 -->
    <transition name="pop">
      <div v-if="confirmDelete" class="detail-mask" @click.self="confirmDelete = null">
        <div class="confirm-panel glass">
          <div class="confirm-icon">
            <svg width="40" height="40" viewBox="0 0 24 24" fill="none" stroke="var(--danger)" stroke-width="1.5" stroke-linecap="round">
              <circle cx="12" cy="12" r="10"/>
              <line x1="12" y1="8" x2="12" y2="13"/>
              <line x1="12" y1="16" x2="12.01" y2="16"/>
            </svg>
          </div>
          <h3 class="confirm-title">确认删除「{{ confirmDelete.title }}」？</h3>
          <p class="confirm-desc">将永久删除该 APP 的全部文件和上架信息，此操作不可撤销。</p>
          <div class="confirm-actions">
            <button class="btn btn-cancel" @click="confirmDelete = null">取消</button>
            <button class="btn btn-danger" @click="doDelete(confirmDelete)">确认删除</button>
          </div>
        </div>
      </div>
    </transition>

    <!-- 设备选择弹窗（安装/卸载应用到目标设备） -->
    <DevicePicker
      v-model:open="devicePickerOpen"
      :devices="props.devices"
      :loading="pickerLoading"
      :title="pickerMode === 'install' ? '选择安装设备' : '选择卸载设备'"
      :subtitle="pickerMode === 'install'
        ? `勾选要安装「${pickerApp?.title || ''}」的设备（可多选）`
        : `勾选要从「${pickerApp?.title || ''}」卸载的设备（可多选）`"
      :confirm-text="pickerMode === 'install' ? '确认安装' : '确认卸载'"
      @confirm="onDeviceConfirm"
    />
  </div>
</template>

<script setup>
import { ref, computed, onMounted, watch } from 'vue'
import { api, getUser } from '../api'
import DevicePicker from '../components/DevicePicker.vue'

const props = defineProps({
  currentDevice: { type: Object, default: null },
  devices: { type: Array, default: () => [] },
})

const emit = defineEmits(['toast'])

const isAdminUser = computed(() => getUser()?.role === 'admin')

const categories = [
  { key: '', label: '全部' },
  { key: 'game', label: '游戏' },
  { key: 'tool', label: '工具' },
  { key: 'reader', label: '阅读' },
  // 「能力」不是 manifest.category，而是脚本形态（kind=script）：
  // 无界面、只执行动作的脚本。单独一栏，避免和图形应用混在一起。
  { key: 'capability', label: '能力' },
  { key: 'other', label: '其他' },
]

const apps = ref([])
const loading = ref(false)
const category = ref('')
const uploading = ref(false)
const fileInput = ref(null)

const detailApp = ref(null)
const manifestInfo = ref(null)
const detailLoading = ref(false)
const permissions = computed(() => {
  const p = manifestInfo.value?.permissions
  return Array.isArray(p) ? p : []
})

const confirmDelete = ref(null)

// ===== 设备选择弹窗 =====
const devicePickerOpen = ref(false)
const pickerMode = ref('') // 'install' | 'uninstall'
const pickerApp = ref(null)
const pickerLoading = ref(false)

function openDevicePicker(mode, app) {
  pickerMode.value = mode
  pickerApp.value = app
  devicePickerOpen.value = true
}

async function onDeviceConfirm(deviceIds) {
  const app = pickerApp.value
  if (!app) { devicePickerOpen.value = false; return }
  devicePickerOpen.value = false
  pickerLoading.value = true
  app._busy = true

  if (pickerMode.value === 'install') {
    await installToDevices(app, deviceIds)
  } else {
    await uninstallFromDevices(app, deviceIds)
  }

  app._busy = false
  pickerLoading.value = false
  pickerApp.value = null
  pickerMode.value = ''
}

/** 向多台设备批量安装应用 */
async function installToDevices(app, deviceIds) {
  if (deviceIds.length === 0) {
    emit('toast', '请至少选择一台设备')
    return
  }
  let okCount = 0
  let failCount = 0
  for (const devId of deviceIds) {
    const res = await api.appInstall(devId, app.id)
    if (res.status === 200 && res.data?.code === 0) {
      okCount++
    } else {
      failCount++
      console.warn(`[应用商店] 向设备 ${devId} 安装「${app.title}」失败:`, res.data)
    }
  }
  if (okCount > 0) {
    installedMap.value = { ...installedMap.value, [app.id]: true }
  }
  if (failCount > 0 && okCount > 0) {
    emit('toast', `「${app.title}」已向 ${okCount} 台设备下发安装指令，${failCount} 台失败`)
  } else if (okCount > 0) {
    emit('toast', `已向 ${okCount} 台设备下发「${app.title}」安装指令`)
  } else {
    emit('toast', `「${app.title}」安装下发失败，请检查设备状态`)
  }
}

/** 从多台设备批量卸载应用 */
async function uninstallFromDevices(app, deviceIds) {
  if (deviceIds.length === 0) {
    emit('toast', '请至少选择一台设备')
    return
  }
  let okCount = 0
  let failCount = 0
  for (const devId of deviceIds) {
    const res = await api.appUninstall(devId, app.id)
    if (res.status === 200 && res.data?.code === 0) {
      okCount++
    } else {
      failCount++
      console.warn(`[应用商店] 从设备 ${devId} 卸载「${app.title}」失败:`, res.data)
    }
  }
  if (okCount > 0) {
    const map = { ...installedMap.value }
    delete map[app.id]
    installedMap.value = map
  }
  if (failCount > 0 && okCount > 0) {
    emit('toast', `「${app.title}」已从 ${okCount} 台设备下发卸载指令，${failCount} 台失败`)
  } else if (okCount > 0) {
    emit('toast', `已从 ${okCount} 台设备下发「${app.title}」卸载指令`)
  } else {
    emit('toast', `「${app.title}」卸载下发失败，请检查设备状态`)
  }
}

function askRemote(a, mode) {
  openDevicePicker(mode, a)
}

/* ===== 设备已装应用（固件开机同步时上报的快照） ===== */
const installedMap = ref({})       // app_id → true
const installedReported = ref(false)
const deviceKey = computed(() => {
  const d = props.currentDevice
  return d?.device_id || d?.id || d?.mac || ''
})
const currentDeviceName = computed(() =>
  props.currentDevice?.name || props.currentDevice?.device_name || deviceKey.value || '当前设备'
)

async function loadInstalled() {
  installedMap.value = {}
  installedReported.value = false
  if (!deviceKey.value || !isAdminUser.value) return
  const res = await api.appInstalled(deviceKey.value)
  if (res.status === 200 && res.data?.code === 0) {
    installedReported.value = !!res.data.data?.reported
    const ids = res.data.data?.apps || []
    const map = {}
    for (const id of ids) map[id] = true
    installedMap.value = map
  }
}

watch(deviceKey, () => { loadInstalled() })

const filteredApps = computed(() => {
  if (category.value === 'capability') return apps.value.filter(a => a.kind === 'script')
  return category.value ? apps.value.filter(a => a.category === category.value) : apps.value
})

function countByCategory(key) {
  if (key === 'capability') return apps.value.filter(a => a.kind === 'script').length
  return key ? apps.value.filter(a => a.category === key).length : apps.value.length
}

function categoryLabel(key) {
  const c = categories.find(x => x.key === key)
  return c && c.key ? c.label : '其他'
}

function formatSize(n) {
  if (!n) return '0 B'
  if (n < 1024) return n + ' B'
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + ' KB'
  return (n / 1024 / 1024).toFixed(1) + ' MB'
}

function errMsg(data) {
  return data?.message || data?.detail || '操作失败'
}

async function loadApps() {
  loading.value = true
  const res = isAdminUser.value ? await api.adminApps() : await api.appsStore()
  if (res.status === 200) {
    const items = res.data?.items || []
    apps.value = items.map(a => ({ ...a, _busy: false }))
  } else {
    apps.value = []
    emit('toast', errMsg(res.data))
  }
  loading.value = false
}

async function openDetail(a) {
  detailApp.value = { ...a }
  manifestInfo.value = null
  detailLoading.value = true
  const res = await api.appManifest(a.id)
  detailLoading.value = false
  if (detailApp.value?.id !== a.id) return
  if (res.status === 200 && res.data) manifestInfo.value = res.data
}

async function togglePublished(a) {
  const next = !a.store_meta?.published
  a._busy = true
  const res = await api.adminUpdateApp(a.id, { published: next })
  a._busy = false
  if (res.status === 200) {
    if (a.store_meta) a.store_meta.published = next
    emit('toast', next ? `「${a.title}」已上架` : `「${a.title}」已下架`)
    await loadApps()
  } else {
    emit('toast', errMsg(res.data))
  }
}

function askDelete(a) {
  confirmDelete.value = a
}

async function doDelete(a) {
  confirmDelete.value = null
  const res = await api.adminDeleteApp(a.id)
  if (res.status === 200) {
    emit('toast', `「${a.title}」已删除`)
    await loadApps()
  } else {
    emit('toast', errMsg(res.data))
  }
}

function askRemote(a, mode) {
  openDevicePicker(mode, a)
}

async function onFileChange(e) {
  const file = e.target.files?.[0]
  e.target.value = ''
  if (!file) return
  const fd = new FormData()
  fd.append('file', file)
  uploading.value = true
  const res = await api.adminUploadApp(fd)
  uploading.value = false
  if (res.status === 200) {
    emit('toast', `「${file.name}」上传成功，已进入未上架状态`)
    await loadApps()
  } else {
    emit('toast', errMsg(res.data))
  }
}

onMounted(() => {
  loadApps()
  loadInstalled()
})
</script>

<style scoped>
.app-store-view { padding: 28px 0 56px; display: flex; flex-direction: column; gap: 16px; }

.glass {
  background: var(--grad-card);
  backdrop-filter: var(--glass-blur);
  -webkit-backdrop-filter: var(--glass-blur);
  border: 1px solid var(--glass-border);
  box-shadow: var(--shadow), var(--glass-hi);
  border-radius: var(--radius-lg);
}

/* ===== 工具栏 / 分类 ===== */
.store-toolbar {
  display: flex; align-items: center; justify-content: space-between;
  gap: 12px; padding: 12px 16px; flex-wrap: wrap;
}
.cat-tabs { display: flex; flex-wrap: wrap; gap: 8px; }
.cat-tab {
  display: inline-flex; align-items: center; gap: 6px;
  padding: 6px 14px; border-radius: var(--radius-sm);
  border: 1px solid var(--glass-border);
  background: var(--glass-bg-soft);
  color: var(--text-sub); font-size: 13px;
  cursor: pointer; transition: all 0.2s var(--ease);
}
.cat-tab:hover { border-color: var(--mint-border); color: var(--mint-deep); transform: translateY(-1px); }
.cat-tab.active {
  background: var(--mint-soft); border-color: var(--mint-border);
  color: var(--mint-deep); font-weight: 600;
}
.cat-count { font-size: 11px; opacity: 0.65; }
.cat-tab.active .cat-count { opacity: 0.85; }
.admin-actions { display: flex; gap: 8px; align-items: center; }
.file-input { display: none; }

/* ===== 加载 / 空状态 ===== */
.loading-state, .empty-state {
  display: flex; flex-direction: column; align-items: center;
  justify-content: center; padding: 60px 20px; gap: 12px;
}
.spinner {
  width: 32px; height: 32px; border: 3px solid rgba(16,185,129,0.15);
  border-top-color: var(--mint); border-radius: 50%;
  animation: spin 0.8s linear infinite;
}
@keyframes spin { to { transform: rotate(360deg); } }
.empty-icon {
  width: 80px; height: 80px; border-radius: 50%;
  background: var(--mint-soft); border: 1px solid var(--mint-border);
  display: flex; align-items: center; justify-content: center;
  color: var(--text-dim); margin-bottom: 8px;
}

/* ===== 应用网格 ===== */
.app-grid {
  display: grid; grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
  gap: 14px;
}
.app-card {
  display: flex; flex-direction: column; padding: 20px;
  cursor: pointer; transition: all 0.3s var(--ease);
}
.app-card:hover {
  box-shadow: var(--shadow-hover), var(--glass-hi);
  transform: translateY(-4px); border-color: var(--mint-border);
}
.app-card-header { display: flex; gap: 12px; margin-bottom: 12px; }
.app-icon {
  width: 48px; height: 48px; border-radius: var(--radius-md);
  display: flex; align-items: center; justify-content: center;
  font-size: 20px; font-weight: 700; color: var(--mint);
  background: var(--mint-soft); border: 1px solid var(--mint-border);
  flex-shrink: 0; overflow: hidden; transition: all 0.3s var(--ease);
}
.app-icon-img { width: 100%; height: 100%; object-fit: cover; display: block; }
.app-card:hover .app-icon { background: var(--grad-mint); color: #fff; border-color: transparent; transform: scale(1.06); }
.app-info { flex: 1; min-width: 0; }
.app-title-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.app-name { font-size: 16px; font-weight: 700; margin: 0; }
.badge {
  font-size: 10px; padding: 2px 8px; border-radius: 999px; font-weight: 600;
}
.badge.featured { background: var(--mint-soft); color: var(--mint); }
.badge.kind-script { background: rgba(14, 165, 233, 0.14); color: #0284c7; }
.badge.installed { background: rgba(56, 189, 248, 0.14); color: var(--sky); }
.badge.unpublished { background: var(--glass-bg-strong); color: var(--text-sub); border: 1px solid var(--glass-border); }
.app-desc {
  font-size: 13px; color: var(--text-sub); margin: 4px 0 0 0;
  display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical;
  overflow: hidden; line-height: 1.5;
}
.app-meta-row {
  display: flex; align-items: center; gap: 6px;
  font-size: 12px; color: var(--text-dim); margin-bottom: 8px;
}
.meta-item { display: flex; align-items: center; gap: 4px; }
.meta-sep { color: var(--glass-border-soft); }
.admin-row { display: flex; gap: 8px; justify-content: flex-end; margin-top: auto; padding-top: 10px; border-top: 1px solid var(--glass-border-soft); }
.row-btn {
  padding: 3px 10px; border-radius: var(--radius-sm); font-size: 12px; font-weight: 600;
  border: 1px solid var(--mint-border); background: var(--mint-soft);
  color: var(--mint-deep); cursor: pointer; transition: all 0.2s var(--ease);
}
.row-btn:hover { filter: brightness(1.05); }
.row-btn:disabled { opacity: 0.6; cursor: not-allowed; }
.row-btn.danger { border-color: var(--danger-border); background: var(--danger-soft); color: var(--danger); }
.row-btn.danger:hover { background: var(--danger); color: #fff; }

/* ===== 详情弹窗 ===== */
.detail-mask {
  position: fixed; inset: 0; z-index: 220;
  display: flex; align-items: center; justify-content: center;
  background: rgba(15, 23, 42, 0.45); backdrop-filter: blur(12px) saturate(140%);
  -webkit-backdrop-filter: blur(12px) saturate(140%);
}
.detail-panel {
  width: min(560px, 94vw); max-height: 90vh; overflow-y: auto;
  padding: min(32px, 5vw); border-radius: var(--radius-xl);
  box-shadow: var(--shadow-hover), var(--glass-hi); position: relative;
}
.detail-close {
  position: absolute; top: 16px; right: 16px;
  width: 32px; height: 32px; border-radius: 50%; border: none;
  background: var(--glass-bg-strong); color: var(--text-sub); cursor: pointer;
  display: flex; align-items: center; justify-content: center;
  backdrop-filter: var(--glass-blur-sm); transition: all 0.2s var(--ease);
}
.detail-close:hover { background: var(--danger-soft); color: var(--danger); }
.detail-header { display: flex; gap: 16px; margin-bottom: 20px; }
.detail-icon {
  width: 64px; height: 64px; border-radius: var(--radius-md);
  display: flex; align-items: center; justify-content: center;
  font-size: 28px; font-weight: 700; color: var(--mint);
  background: var(--mint-soft); border: 1px solid var(--mint-border); flex-shrink: 0; overflow: hidden;
}
.detail-icon-img { width: 100%; height: 100%; object-fit: cover; display: block; }
.detail-title-area { flex: 1; }
.detail-name { font-size: 22px; font-weight: 700; margin: 0; }
.detail-author { font-size: 13px; color: var(--text-sub); margin: 4px 0 0 0; }
.detail-stats {
  display: flex; gap: 20px; padding: 14px 16px; margin-bottom: 20px;
  border-radius: var(--radius-md);
  background: var(--glass-bg-strong); border: 1px solid var(--glass-border);
}
.stat-item { display: flex; align-items: center; gap: 8px; }
.stat-text { font-size: 13px; color: var(--text-sub); }
.detail-section { margin-bottom: 20px; }
.detail-desc { font-size: 14px; line-height: 1.7; color: var(--text-main); margin: 0; }
.detail-sub { font-size: 14px; font-weight: 700; margin: 0 0 12px 0; }
.detail-empty { padding: 16px; text-align: center; color: var(--text-dim); font-size: 13px; }
.chips { display: flex; flex-wrap: wrap; gap: 8px; }
.chip {
  padding: 4px 12px; border-radius: 999px; font-size: 12px;
  background: var(--mint-soft); color: var(--mint-deep);
  border: 1px solid var(--mint-border);
}
.file-list { display: flex; flex-direction: column; gap: 6px; }
.file-row {
  display: flex; align-items: center; justify-content: space-between; gap: 12px;
  padding: 8px 12px; border-radius: var(--radius-sm); font-size: 13px;
  background: var(--glass-bg-strong); border: 1px solid var(--glass-border);
}
.file-name { color: var(--text-main); word-break: break-all; }
.file-size { color: var(--text-dim); flex-shrink: 0; }

.pop-enter-active, .pop-leave-active { transition: all 0.3s var(--ease); }
.pop-enter-from, .pop-leave-to { opacity: 0; transform: scale(0.95) translateY(10px); }

/* ===== 删除确认 ===== */
.confirm-panel {
  position: fixed; top: 50%; left: 50%; transform: translate(-50%, -50%);
  width: min(360px, 88vw); padding: 32px 28px 24px; border-radius: 16px;
  z-index: 2000; text-align: center;
  background: var(--grad-panel);
  backdrop-filter: var(--glass-blur);
  -webkit-backdrop-filter: var(--glass-blur);
  border: 1px solid var(--glass-border);
  box-shadow: var(--shadow-hover), var(--glass-hi);
}
.confirm-icon { margin-bottom: 16px; }
.confirm-title { font-size: 16px; font-weight: 600; margin: 0 0 8px; }
.confirm-desc { font-size: 13px; color: var(--text-secondary); margin: 0 0 24px; line-height: 1.5; }
.confirm-actions { display: flex; gap: 12px; justify-content: center; }
.confirm-actions .btn {
  min-width: 100px; padding: 8px 20px; border-radius: 8px; border: none;
  font-size: 14px; cursor: pointer; transition: all .2s;
}
.btn-cancel { background: rgba(255,255,255,0.6); color: var(--text-sub); border: 1px solid var(--glass-border); }
.btn-cancel:hover { border-color: var(--mint-border); background: var(--mint-softer); color: var(--mint-deep); }
.btn-danger { background: var(--danger); color: #fff; }
.btn-danger:hover { opacity: .85; }

@media (max-width: 640px) {
  .store-toolbar { flex-direction: column; align-items: stretch; }
  .app-grid { grid-template-columns: 1fr; }
  .detail-panel { width: min(480px, 96vw); padding: 20px; }
  .confirm-panel { width: min(320px, 92vw); }
}
</style>
