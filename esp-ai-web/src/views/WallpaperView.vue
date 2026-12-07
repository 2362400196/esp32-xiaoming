<template>
  <div class="wallpaper-view">
    <!-- 顶部渐变栏 + 首字母水印 -->
    <div class="hero-bar glass">
      <span class="watermark">W</span>
      <div class="hero-text">
        <h2 class="hero-title">壁纸<span class="text-mint">图库</span></h2>
        <p class="hero-sub">上传后自动裁成设备屏幕 · 在设备「设置 → 壁纸」里选用</p>
      </div>
      <span class="hero-badge">{{ items.length }} 张可用</span>
    </div>

    <!-- 控制台背景：每个用户自己的网页背景，不共享、不下发设备 -->
    <div class="section-card glass card-in">
      <div class="section-head">
        <div class="section-title-wrap">
          <span class="section-ico">
            <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="3" width="20" height="14" rx="2"/><line x1="8" y1="21" x2="16" y2="21"/><line x1="12" y1="17" x2="12" y2="21"/></svg>
          </span>
          <span class="section-title">控制台背景</span>
        </div>
        <span class="section-hint">只改你自己看到的这个网页，别人登录看到的还是默认背景</span>
      </div>

      <div class="uiwp-preview" :class="{ empty: !uiWallpaper }"
           :style="uiWallpaper ? { backgroundImage: `url(${uiWallpaper})`, opacity: uiPreviewOpacity } : {}">
        <span v-if="!uiWallpaper">还没有设置背景 · JPG / PNG / WebP，单张 8MB 内</span>
        <span v-else-if="!uiImageOk" class="uiwp-fail">
          背景图加载失败（图片地址打不开，检查 /ui-wallpapers 是否可访问）
        </span>
      </div>

      <div class="uiwp-actions">
        <input ref="uiInput" type="file" accept="image/*" hidden @change="onUiPicked" />
        <button class="btn-sm btn-mint" :disabled="uiUploading" @click="pickUi">
          {{ uiUploading ? '上传中…' : (uiWallpaper ? '更换背景' : '上传背景') }}
        </button>
        <button v-if="uiWallpaper" class="btn-sm btn-ghost" :disabled="uiUploading" @click="clearUi">移除</button>
        <span v-if="uiWallpaper" class="section-hint">已应用，改动滑杆会自动保存</span>
      </div>

      <div v-if="uiWallpaper" class="uiwp-sliders">
        <div class="slider-row">
          <label>显示强度 <b>{{ uiOpacity }}%</b></label>
          <input type="range" min="0" max="100" step="5" v-model.number="uiOpacity" @change="saveUi" />
        </div>
        <div class="slider-row">
          <label>背景模糊 <b>{{ uiBlur }}px</b></label>
          <input type="range" min="0" max="20" step="1" v-model.number="uiBlur" @change="saveUi" />
        </div>
      </div>
      <p class="hint-line">
        强度越大背景越清楚；文字不好认就调小。模糊适合把照片糊成氛围底，不会跟卡片抢注意力。
      </p>
    </div>

    <!-- 上传区 -->
    <div class="section-card glass card-in">
      <div class="section-head">
        <div class="section-title-wrap">
          <span class="section-ico">
            <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="8.5" cy="8.5" r="1.5"/><polyline points="21 15 16 10 5 21"/></svg>
          </span>
          <span class="section-title">上传壁纸</span>
        </div>
        <span class="section-hint">同名再次上传会覆盖原图</span>
      </div>

      <div class="dropzone" :class="{ over: dragOver, busy: uploading }"
        @click="pickFiles"
        @dragover.prevent="dragOver = true"
        @dragleave.prevent="dragOver = false"
        @drop.prevent="onDrop">
        <div class="dz-orb">
          <svg width="26" height="26" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="17 8 12 3 7 8"/><line x1="12" y1="3" x2="12" y2="15"/></svg>
        </div>
        <p class="dz-title">
          {{ uploading ? `上传中 ${doneCount}/${queueTotal}` : (picked.length ? `已选 ${picked.length} 张，点此可重新选择` : '点击选择图片，或直接拖到这里') }}
        </p>
        <p class="dz-sub">JPG / PNG / WebP · 单张 &lt; 15MB · 支持多选</p>
      </div>
      <input ref="fileInput" type="file" accept="image/*" multiple hidden @change="onFileChange" />

      <div v-if="picked.length" class="picked-row">
        <span v-for="(f, i) in picked" :key="f.name + i" class="picked-chip" :title="f.name">{{ f.name }}</span>
      </div>

      <div class="name-row">
        <input v-model="name" class="text-input" :disabled="uploading"
          :placeholder="picked.length > 1 ? '多张上传时直接用各自文件名' : '壁纸名称（留空用文件名）'"
          @keyup.enter="uploadPicked" />
        <button class="btn-sm btn-mint" :disabled="!picked.length || uploading" @click="uploadPicked">
          {{ uploading ? '上传中' : (picked.length ? `上传 ${picked.length} 张` : '上传') }}
        </button>
      </div>

      <p class="hint-line">
        服务端按设备屏幕做等比铺满裁剪（不拉伸、不留黑边），方形图效果最好；
        240×320 的板子会单独裁一份，同一张原图两边互不影响。
      </p>
    </div>

    <!-- 壁纸库 -->
    <div class="section-card glass card-in" style="animation-delay:.06s">
      <div class="section-head">
        <div class="section-title-wrap">
          <span class="section-ico">
            <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/></svg>
          </span>
          <span class="section-title">壁纸库</span>
          <span class="count-chip">{{ items.length }}</span>
        </div>
        <div class="head-actions">
          <div class="ratio-switch">
            <button v-for="r in ratios" :key="r.id" class="ratio-opt"
              :class="{ active: ratio === r.id }" @click="ratio = r.id">{{ r.label }}</button>
          </div>
          <button class="btn-sm btn-ghost" :disabled="loading" @click="load">刷新</button>
        </div>
      </div>

      <div v-if="loading" class="state-line">加载中…</div>
      <div v-else-if="!items.length" class="state-line">还没有壁纸，先上传一张吧</div>
      <div v-else class="wall-grid" :style="{ '--ratio': ratioCss }">
        <div v-for="it in items" :key="it.id" class="wall-card" :class="{ removing: removing[it.id] }">
          <div class="wall-thumb">
            <img v-if="thumbs[it.id]" :src="thumbs[it.id]" :alt="it.name" loading="lazy" />
            <span v-else class="thumb-empty">加载中</span>
          </div>
          <div class="wall-meta">
            <span class="wall-name" :title="it.name">{{ it.name }}</span>
            <span class="wall-sub">{{ it.width || '?' }}×{{ it.height || '?' }} · {{ fmtSize(it.bytes) }}</span>
          </div>
          <div class="wall-ops">
            <button class="btn-sm btn-danger" :disabled="removing[it.id]" @click="remove(it)">
              {{ removing[it.id] ? '删除中' : '删除' }}
            </button>
          </div>
        </div>
      </div>

      <p class="hint-line">缩略图只是原图预览；实际下发尺寸由设备请求决定（240×240 或 240×320）。</p>
    </div>
  </div>
</template>

<script setup>
import { ref, reactive, computed, onMounted, onBeforeUnmount, watch } from 'vue'
import { api } from '../api'

const emit = defineEmits(['toast', 'ui-changed'])

// ===== 控制台背景（每个用户独立，存服务端 user_settings） =====
const uiWallpaper = ref('')
const uiOpacity = ref(35)
const uiBlur = ref(0)
const uiUploading = ref(false)
const uiInput = ref(null)
// 图加载失败要能看见：background-image 失败是静默的，只留一片空白，
// 之前就是静态目录没代理导致"上传成功但全白"，排查很久
const uiImageOk = ref(true)
watch(uiWallpaper, (url) => {
  if (!url) { uiImageOk.value = true; return }
  const probe = new Image()
  probe.onload = () => { uiImageOk.value = true }
  probe.onerror = () => { uiImageOk.value = false }
  probe.src = url
}, { immediate: true })
// 预览框本身要能看清，但又不能完全盖掉底图；直接用强度值当不透明度
const uiPreviewOpacity = computed(() =>
  String(Math.min(100, Math.max(15, Number(uiOpacity.value) || 0)) / 100))

async function loadUi() {
  const res = await api.uiSettings()
  if (res.status === 200 && res.data?.code === 0) {
    const d = res.data.data || {}
    uiWallpaper.value = d.ui_wallpaper || ''
    uiOpacity.value = Number(d.ui_wallpaper_opacity ?? 35)
    uiBlur.value = Number(d.ui_wallpaper_blur ?? 0)
  }
}

function pickUi() { if (!uiUploading.value) uiInput.value?.click() }

async function onUiPicked(ev) {
  const file = ev.target.files?.[0]
  ev.target.value = ''
  if (!file) return
  if (!file.type.startsWith('image/')) { emit('toast', '请选择图片文件'); return }
  uiUploading.value = true
  try {
    const res = await api.uploadUiWallpaper(file)
    if (res.status === 200 && res.data?.code === 0) {
      const old = uiWallpaper.value
      uiWallpaper.value = res.data.data.url
      await saveUi()
      if (old && old !== uiWallpaper.value) api.deleteUiWallpaper(old).catch(() => {})
      emit('toast', '背景已应用')
    } else {
      emit('toast', res.data?.detail || res.data?.message || '上传失败')
    }
  } catch { emit('toast', '上传失败') }
  uiUploading.value = false
}

async function saveUi() {
  const res = await api.saveUiSettings({
    ui_wallpaper: uiWallpaper.value,
    ui_wallpaper_opacity: String(uiOpacity.value),
    ui_wallpaper_blur: String(uiBlur.value),
  })
  if (res.status === 200 && res.data?.code === 0) {
    emit('ui-changed')          // 让 App.vue 重新拉一次，背景立刻变
  } else {
    emit('toast', '保存失败')
  }
}

async function clearUi() {
  const old = uiWallpaper.value
  uiWallpaper.value = ''
  const res = await api.saveUiSettings({ ui_wallpaper: '' })
  if (res.status === 200 && res.data?.code === 0) {
    emit('ui-changed')
    emit('toast', '已恢复默认背景')
    if (old) api.deleteUiWallpaper(old).catch(() => {})
  } else {
    uiWallpaper.value = old
    emit('toast', '清除失败')
  }
}

const items = ref([])
const loading = ref(false)
const thumbs = reactive({})
const removing = reactive({})

const picked = ref([])
const name = ref('')
const uploading = ref(false)
const doneCount = ref(0)
const queueTotal = ref(0)
const dragOver = ref(false)
const fileInput = ref(null)

// 预览比例：只影响缩略图外框，下发尺寸由设备自己带 w/h 决定
const ratios = [
  { id: '240x240', label: '240×240' },
  { id: '240x320', label: '240×320' },
]
const ratio = ref('240x240')
const ratioCss = computed(() => ratio.value.replace('x', ' / '))

function fmtSize(b) {
  if (!b) return '—'
  return b >= 1024 * 1024 ? (b / 1048576).toFixed(1) + ' MB' : Math.round(b / 1024) + ' KB'
}

async function loadThumbs() {
  for (const it of items.value) {
    if (thumbs[it.id]) continue
    const blob = await api.wallpaperPreview(it.id)
    if (blob) thumbs[it.id] = URL.createObjectURL(blob)
  }
}

async function load() {
  loading.value = true
  const res = await api.wallpapers()
  loading.value = false
  if (res.status === 200 && res.data?.code === 0) {
    items.value = res.data.items || []
    loadThumbs()
  } else {
    emit('toast', res.data?.detail || '壁纸列表加载失败')
  }
}

function pickFiles() {
  if (!uploading.value) fileInput.value?.click()
}

function onFileChange(e) {
  const fs = Array.from(e.target.files || [])
  if (fs.length) picked.value = fs
  e.target.value = ''
}

function onDrop(e) {
  dragOver.value = false
  if (uploading.value) return
  const fs = Array.from(e.dataTransfer?.files || []).filter(f => f.type.startsWith('image/'))
  if (fs.length) picked.value = fs
  else emit('toast', '只支持图片文件')
}

async function uploadPicked() {
  if (!picked.value.length || uploading.value) return
  uploading.value = true
  queueTotal.value = picked.value.length
  doneCount.value = 0
  let ok = 0
  let errMsg = ''
  for (const f of picked.value) {
    // 单张时用输入的名字，多张时各自用文件名（id 由名字决定，重名即覆盖）
    const label = picked.value.length === 1 ? name.value.trim() : ''
    const res = await api.uploadWallpaper(f, label)
    if (res.status === 200 && res.data?.code === 0) ok++
    else errMsg = res.data?.detail || '上传失败'
    doneCount.value++
  }
  uploading.value = false
  queueTotal.value = 0
  picked.value = []
  name.value = ''
  if (ok) emit('toast', `已上传 ${ok} 张壁纸，设备重启后会出现在壁纸列表里`)
  if (errMsg) emit('toast', errMsg)
  load()
}

async function remove(it) {
  if (removing[it.id]) return
  if (!confirm(`删除壁纸「${it.name}」？正在用这张的设备会回落到渐变壁纸。`)) return
  removing[it.id] = true
  const res = await api.deleteWallpaper(it.id)
  removing[it.id] = false
  if (res.status === 200 && res.data?.code === 0) {
    if (thumbs[it.id]) {
      URL.revokeObjectURL(thumbs[it.id])
      delete thumbs[it.id]
    }
    items.value = items.value.filter(x => x.id !== it.id)
    emit('toast', '已删除')
  } else {
    emit('toast', res.data?.detail || '删除失败')
  }
}

onMounted(() => { load(); loadUi() })
onBeforeUnmount(() => {
  for (const k of Object.keys(thumbs)) URL.revokeObjectURL(thumbs[k])
})
</script>

<style scoped>
.wallpaper-view { padding: 28px 0 56px; }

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
  margin-bottom: 22px;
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
}

/* ===== 区块卡片 ===== */
.section-card {
  padding: clamp(16px, 3vw, 26px);
  margin-bottom: 18px;
}
.section-head {
  display: flex; align-items: center; justify-content: space-between;
  margin-bottom: 18px; flex-wrap: wrap; gap: 10px;
}
.section-title-wrap { display: flex; align-items: center; gap: 10px; }
.section-ico {
  width: 34px; height: 34px; border-radius: 10px;
  display: flex; align-items: center; justify-content: center;
  background: var(--mint-soft);
  border: 1px solid var(--mint-border);
  color: var(--mint-deep);
}
.section-title { font-size: 15px; font-weight: 700; }
.section-hint { font-size: 12px; color: var(--text-dim); }
.count-chip {
  padding: 1px 9px; border-radius: 999px;
  font-size: 11px; font-weight: 700; color: var(--mint-deep);
  background: var(--mint-soft); border: 1px solid var(--mint-border);
}
.head-actions { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }

/* ===== 上传区 ===== */
.dropzone {
  position: relative;
  display: flex; flex-direction: column; align-items: center; justify-content: center;
  gap: 4px; padding: 30px 18px;
  border: 1.5px dashed var(--mint-border);
  border-radius: var(--radius-md);
  background: var(--mint-softer);
  cursor: pointer;
  transition: all 0.25s var(--ease);
}
.dropzone:hover { border-color: var(--mint); background: var(--mint-soft); }
.dropzone.over {
  border-color: var(--mint);
  background: var(--mint-soft);
  box-shadow: 0 0 0 4px rgba(16, 185, 129, 0.14) inset;
}
.dropzone.busy { cursor: progress; opacity: 0.75; }
.dz-orb {
  width: 46px; height: 46px; margin-bottom: 6px;
  display: flex; align-items: center; justify-content: center;
  border-radius: 50%;
  color: var(--mint-deep);
  background: #fff;
  border: 1px solid var(--mint-border);
  box-shadow: 0 8px 20px rgba(16, 185, 129, 0.16);
}
.dz-title { font-size: 14px; font-weight: 600; color: var(--text-sub); }
.dz-sub { font-size: 12px; color: var(--text-dim); }

.picked-row { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 12px; }
.picked-chip {
  max-width: 220px;
  padding: 4px 10px; border-radius: 999px;
  font-size: 11px; color: var(--text-sub);
  background: var(--glass-bg-strong);
  border: 1px solid var(--glass-border);
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}

.name-row { display: flex; gap: 10px; margin-top: 14px; flex-wrap: wrap; }
.text-input {
  flex: 1; min-width: 180px;
  padding: 9px 14px;
  font-size: 13px;
  color: var(--text-main);
  background: var(--glass-bg-strong);
  border: 1px solid var(--glass-border);
  border-radius: var(--radius-sm);
  outline: none;
  transition: all 0.2s var(--ease);
}
.text-input:focus { border-color: var(--mint); box-shadow: 0 0 0 3px rgba(16, 185, 129, 0.12); }
.text-input:disabled { opacity: 0.5; }

.hint-line { margin-top: 12px; font-size: 12px; line-height: 1.7; color: var(--text-dim); }

/* ===== 控制台背景 ===== */
.uiwp-preview {
  height: 170px;
  border-radius: var(--radius-md);
  border: 1px dashed var(--glass-border);
  background-color: rgba(0, 0, 0, 0.03);
  background-size: cover;
  background-position: center;
  background-repeat: no-repeat;
  display: flex; align-items: center; justify-content: center;
  transition: opacity 0.25s var(--ease);
}
.uiwp-preview.empty span { font-size: 12px; color: var(--text-dim); }
.uiwp-preview .uiwp-fail {
  font-size: 12px; color: var(--danger);
  padding: 6px 14px; border-radius: 999px;
  background: var(--danger-soft);
}
.uiwp-actions {
  display: flex; align-items: center; gap: 10px; flex-wrap: wrap;
  margin-top: 14px;
}
.uiwp-sliders {
  margin-top: 16px;
  display: grid; gap: 10px;
  grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
}
.slider-row { display: flex; flex-direction: column; gap: 6px; }
.slider-row label { font-size: 12px; color: var(--text-sub); }
.slider-row label b { color: var(--mint-deep); font-weight: 700; }
.slider-row input[type="range"] {
  width: 100%; height: 4px; appearance: none; -webkit-appearance: none;
  border-radius: 999px; outline: none; cursor: pointer;
  background: linear-gradient(90deg, var(--mint) 0%, var(--mint) 100%);
  background-color: var(--glass-border);
}
.slider-row input[type="range"]::-webkit-slider-thumb {
  -webkit-appearance: none;
  width: 14px; height: 14px; border-radius: 50%;
  background: #fff; border: 2px solid var(--mint);
  box-shadow: var(--shadow-sm, 0 1px 4px rgba(0, 0, 0, .12));
}

/* ===== 按钮 ===== */
.btn-sm {
  padding: 7px 16px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--glass-border);
  background: var(--glass-bg-strong);
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  transition: all 0.2s var(--ease);
  white-space: nowrap;
}
.btn-sm:hover:not(:disabled) { border-color: var(--mint-border); background: var(--mint-softer); }
.btn-sm:disabled { opacity: 0.4; cursor: not-allowed; }
.btn-mint { background: var(--grad-mint); color: #fff; border: none; box-shadow: var(--shadow-mint); }
.btn-mint:hover:not(:disabled) { filter: brightness(1.08); transform: translateY(-1px); }
.btn-ghost { background: rgba(255, 255, 255, 0.6); color: var(--text-sub); }
.btn-danger { color: var(--danger); border-color: var(--danger-soft); }
.btn-danger:hover:not(:disabled) { background: var(--danger-soft); }

/* ===== 比例切换 ===== */
.ratio-switch {
  display: flex; gap: 2px; padding: 3px;
  background: var(--glass-bg-strong);
  border: 1px solid var(--glass-border);
  border-radius: 999px;
}
.ratio-opt {
  padding: 4px 12px;
  border: none; background: transparent;
  font-size: 11px; font-weight: 600;
  color: var(--text-dim);
  border-radius: 999px;
  cursor: pointer;
  transition: all 0.2s var(--ease);
}
.ratio-opt:hover { color: var(--text-main); }
.ratio-opt.active {
  color: var(--mint-deep);
  background: var(--mint-soft);
  box-shadow: inset 0 0 0 1px var(--mint-border);
}

/* ===== 壁纸网格 ===== */
.state-line { padding: 34px; text-align: center; font-size: 13px; color: var(--text-dim); }

.wall-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(132px, 1fr));
  gap: 14px;
}
.wall-card {
  display: flex; flex-direction: column;
  overflow: hidden;
  border-radius: var(--radius-md);
  border: 1px solid var(--glass-border);
  background: var(--glass-bg-strong);
  box-shadow: var(--shadow-xs), var(--glass-hi);
  transition: all 0.25s var(--ease);
}
.wall-card:hover {
  transform: translateY(-3px);
  border-color: var(--mint-border);
  box-shadow: 0 10px 24px rgba(16, 185, 129, 0.14);
}
.wall-card.removing { opacity: 0.45; pointer-events: none; }
.wall-thumb {
  position: relative;
  width: 100%;
  aspect-ratio: var(--ratio, 1 / 1);
  background: var(--mint-softer);
  overflow: hidden;
}
.wall-thumb img { width: 100%; height: 100%; object-fit: cover; display: block; }
.thumb-empty {
  position: absolute; inset: 0;
  display: flex; align-items: center; justify-content: center;
  font-size: 11px; color: var(--text-dim);
}
.wall-meta { display: flex; flex-direction: column; gap: 2px; padding: 9px 11px 0; }
.wall-name {
  font-size: 12.5px; font-weight: 600; color: var(--text-main);
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}
.wall-sub { font-size: 11px; color: var(--text-dim); }
.wall-ops { padding: 9px 11px 11px; }
.wall-ops .btn-sm { width: 100%; padding: 5px 8px; }

@media (max-width: 720px) {
  .wallpaper-view { padding: 18px 0 40px; }
  .hero-bar { padding: 22px 20px 18px; }
  .hero-title { font-size: 20px; }
  .watermark { font-size: 88px; right: 12px; }
  .hero-badge { position: static; display: inline-flex; margin-top: 10px; }
  .wall-grid { grid-template-columns: repeat(auto-fill, minmax(112px, 1fr)); gap: 10px; }
}
</style>
