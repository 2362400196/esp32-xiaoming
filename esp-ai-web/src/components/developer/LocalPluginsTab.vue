<template>
  <div class="pd-dev">
    <!-- 三栏主体：左=插件目录 / 中=编辑器 / 右=运行日志 -->
    <div class="pd-main">
      <!-- 左侧：插件目录 -->
      <aside class="pd-side glass card-in">
        <div class="pd-side-head">
          <span>我的插件</span>
          <span class="pd-side-head-actions">
            <button class="pd-new" title="新建插件" @click="startNew">＋</button>
            <button class="pd-refresh" title="刷新" @click="loadLocalInstalled">⟳</button>
          </span>
        </div>
        <div class="pd-side-list">
          <button v-for="p in customLocalPlugins" :key="p.name" class="pd-item"
                  :class="{ active: codeEditor.show && codeEditor.slug === p.name }" @click="select(p)">
            <span class="pd-item-icon">
              <svg width="18" height="18" viewBox="0 0 24 24" fill="none">
                <path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"
                      fill="#fbbf24" stroke="#d97706" stroke-width="1.6" stroke-linejoin="round"/>
              </svg>
            </span>
            <span class="pd-item-info">
              <span class="pd-item-name">{{ p.title || p.name }}</span>
              <span class="pd-item-id">{{ p.name }}<template v-if="p.version"> · v{{ p.version }}</template></span>
            </span>
            <span class="pd-dot" :class="{ on: isPublished(p.name) }"
                  :title="isPublished(p.name) ? '已上架插件商店' : '未上架'"></span>
          </button>
          <div v-if="!customLocalPlugins.length" class="pd-side-empty">
            还没有本地插件<br>
            <button class="pd-btn" style="margin-top:10px" @click="$emit('go-upload')">上传插件</button>
          </div>
        </div>
      </aside>

      <!-- 中间：编辑器 -->
      <section class="pd-editor glass card-in">
        <template v-if="codeEditor.show">
          <div class="pd-toolbar">
            <input v-model="codeEditor.name" class="pd-input pd-name" placeholder="插件名称" />
            <span class="pd-mode" :class="codeEditor.mode">{{ modeText }}</span>
            <span class="pd-pub" :class="{ on: codeEditor.mode === 'local-edit' && isPublished(codeEditor.slug) }">
              {{ codeEditor.mode === 'local-edit' && isPublished(codeEditor.slug) ? '已上架' : '未上架' }}
            </span>

            <div class="pd-toolbar-actions">
              <!-- 目标设备选择：与 Lua 脚本页同款，运行插件工具下发到哪台设备 -->
              <select v-if="deviceOptions.length" v-model="targetDeviceId"
                      class="pd-input pd-dev-select" title="运行目标设备">
                <option v-for="d in deviceOptions" :key="d.id" :value="d.id"
                        :disabled="!d.online">
                  {{ d.online ? '●' : '○' }} {{ d.name }}（{{ d.mac.slice(-4) }}）{{ d.online ? '' : ' 离线' }}
                </option>
              </select>
              <span v-else class="pd-nodev">未选择设备</span>
              <div class="pd-theme-switch">
                <button v-for="t in editorThemes" :key="t.id" class="pd-theme-btn"
                        :class="{ active: editorTheme === t.id }" :title="t.label"
                        @click="setTheme(t.id)">{{ t.icon }}</button>
              </div>
              <button class="pd-btn" :disabled="saving" @click="save">保存</button>
              <button v-if="codeEditor.mode !== 'create'" class="pd-btn pd-btn-run" :class="{ active: testOpen }"
                      :disabled="codeEditor.loading" @click="runClick">▶ 运行</button>
              <button class="pd-btn" title="插件信息与权限：设置版本号、更新说明，并声明本插件要用哪些 SDK 能力（网络/设备控制/记忆/大模型/TTS 等）——未声明的能力调用会被拒绝"
                      @click="settingsOpen = true">⚙ 设置</button>
              <button v-if="codeEditor.mode === 'local-edit'" class="pd-btn" :disabled="hasDirty()"
                      :title="hasDirty() ? '先保存再发布' : ''" @click="publishSelected">
                {{ publishing === codeEditor.slug ? '发布中…' : '发布' }}
              </button>
              <button v-if="codeEditor.mode === 'local-edit'" class="pd-btn pd-btn-danger" @click="removeSelected">删除</button>
            </div>
          </div>

          <!-- 运行测试面板（内嵌，不弹窗）：点「▶ 运行」自动跑第一个工具；
               仅当工具存在"必填且无默认值"的参数时展开面板填写 -->
          <div v-if="testOpen" class="pd-test">
            <div class="pd-test-row">
              <select v-if="tools.length > 1" v-model="selectedTool" class="pd-input pd-test-tool" :disabled="toolsLoading">
                <option v-for="t in tools" :key="t.name" :value="t.name">{{ t.name }}</option>
              </select>
              <span v-else-if="selectedTool" class="pd-test-toolname">{{ selectedTool }}</span>
              <div v-for="f in neededParamFields" :key="f.name" class="pd-test-param">
                <label>{{ f.name }}<span class="req">*</span><i>{{ f.type }}</i></label>
                <select v-if="f.type === 'boolean'" v-model="argsDraft[f.name]" class="pd-input">
                  <option :value="true">true</option>
                  <option :value="false">false</option>
                </select>
                <input v-else-if="f.type === 'number' || f.type === 'integer'" v-model="argsDraft[f.name]"
                  type="number" class="pd-input" placeholder="必填" />
                <textarea v-else-if="f.type === 'object' || f.type === 'array'" v-model="argsDraft[f.name]"
                  rows="1" class="pd-input pd-test-json" placeholder='JSON，如 {"key": "value"}' />
                <input v-else v-model="argsDraft[f.name]" class="pd-input" placeholder="必填" />
              </div>
              <button class="pd-btn pd-btn-run" :disabled="testRunning" @click="runTest">
                {{ testRunning ? '运行中…' : '▶ 运行' }}
              </button>
              <button class="pd-btn pd-test-close" title="收起测试面板" @click="testOpen = false">✕</button>
            </div>
            <p v-if="currentTool" class="pd-test-desc">{{ currentTool.description }}</p>
          </div>

        <!-- 文件标签（多文件插件） -->
          <div class="pd-tabs">
            <div v-for="f in editableFiles" :key="f.name" class="pd-tab"
                 :class="{ active: codeEditor.activeFile === f.name }" @click="openFile(f.name)">
              <span class="pd-tab-icon" :class="fileIcon(f.name).cls">{{ fileIcon(f.name).label }}</span>
              <span class="pd-tab-name">{{ f.name }}</span>
              <span v-if="isDirty(f.name)" class="pd-tab-dirty" title="未保存"></span>
            </div>
            <button class="pd-tab-add" title="新建文件" @click="openNewFileDialog('file')">＋</button>
          </div>

          <div class="pd-editor-wrap">
            <div v-if="codeEditor.loading" class="pd-loading">
              <div class="pd-spinner"></div>
              <p>正在加载源码…</p>
            </div>
            <CodeEditor v-else-if="activeFileEntry" :key="codeEditor.activeFile"
              v-model="activeFileEntry.content"
              :language="codeEditor.activeFile.endsWith('.json') ? 'json' : fileLang(codeEditor.activeFile)"
              height="100%" :theme="editorTheme" />
            <div v-else class="pd-nofile">选择上方文件标签开始编辑</div>
          </div>
        </template>

        <template v-else>
          <div class="pd-placeholder">
            <p>从左侧选择一个插件开始编辑，或点左上角「＋」新建插件</p>
          </div>
        </template>
      </section>

      <!-- 右侧：运行日志（外栏保持玻璃浅色，仅日志输出区为黑色终端） -->
      <aside class="pd-console glass card-in">
        <div class="pd-console-head">
          <span>运行日志<em class="pd-console-sub">本次窗口</em></span>
          <span class="pd-console-head-right">
            <span v-if="codeEditor.show && codeEditor.slug" class="pd-log-chip">{{ codeEditor.slug }}</span>
            <button class="pd-btn" style="padding:3px 10px;font-size:12px" @click="loadLogs">刷新</button>
            <button class="pd-btn" style="padding:3px 10px;font-size:12px" :disabled="!canClearLogs"
                    title="清空服务端日志与本栏显示" @click="clearLogs">清空</button>
          </span>
        </div>
        <div ref="consoleBody" class="pd-console-body">
          <div v-if="!codeEditor.show || !codeEditor.slug" class="pd-console-empty">选择插件后，运行日志会显示在这里</div>
          <div v-else-if="!displayLogs.length" class="pd-console-empty">
            本次窗口暂无日志。<br>
            只显示打开此窗口之后产生的日志；插件运行时的错误与 plugin_log() 输出会实时出现。
          </div>
          <div v-else>
            <div v-for="(e, i) in displayLogs" :key="i" class="pd-log-line" :class="'log-' + e.level">
              <span class="pd-log-time">{{ fmtTime(e.time) }}</span>
              <span class="pd-log-msg">{{ e.message }}</span>
            </div>
          </div>
        </div>
      </aside>
    </div>

    <!-- 插件设置抽屉（ID/版本/权限/图标） -->
    <EditorMetaDrawer :open="settingsOpen" @close="settingsOpen = false" />

    <!-- 新建文件弹窗 -->
    <transition name="pop">
      <div v-if="newFileDialog.show" class="confirm-mask" @click.self="closeNewFileDialog">
        <div class="confirm-panel glass">
          <div class="confirm-title">新建文件</div>
          <p class="confirm-message">输入文件名，支持子目录路径（如 utils/helpers.py、frontend/help.md）</p>
          <input v-model="newFileName" class="new-file-input" placeholder="如 utils/helpers.py" @keyup.enter="confirmNewFile" />
          <div class="confirm-actions">
            <button class="btn-ghost confirm-cancel" @click="closeNewFileDialog">取消</button>
            <button class="confirm-ok" @click="confirmNewFile">创建</button>
          </div>
        </div>
      </div>
    </transition>
  </div>
</template>

<script setup>
import { ref, computed, watch, nextTick, onMounted, onBeforeUnmount } from 'vue'
import CodeEditor from '../CodeEditor.vue'
import { THEMES } from '../../monaco-setup'
import EditorMetaDrawer from './EditorMetaDrawer.vue'
import { request } from '../../api'
import { toast } from '../../composables/useToastBridge'
import { showConfirm } from '../../composables/useConfirm'
import { loadSessionLogs, clearSessionLogs } from '../../composables/usePluginLogCursor'
import {
  customLocalPlugins, isPublished, loadLocalInstalled,
  publishing, uninstallLocal, publishLocalPlugin,
} from '../../composables/useLocalPlugins'
import {
  codeEditor, hasDirty, isDirty, openFile,
  editableFiles, activeFileEntry, fileIcon, fileLang,
  openLocalEditEditor, openCreateEditor,
  saveLocalFromEditor, createLocalFromEditor,
  newFileDialog, newFileName, openNewFileDialog, closeNewFileDialog, confirmNewFile,
} from '../../composables/usePluginEditor'

defineEmits(['go-upload'])

const props = defineProps({
  currentDevice: { type: Object, default: null },
  devices: { type: Array, default: () => [] },
})

const settingsOpen = ref(false)

// ===== 目标设备选择（与 Lua 脚本页同款）：默认跟随右上角全局选中的设备，可切换 =====
const targetDeviceId = ref('')
const deviceOptions = computed(() => {
  const list = (props.devices || []).map(d => ({
    id: d.device_id || d.id || d.mac || '',
    name: d.name || '未命名设备',
    mac: d.mac || d.device_id || d.id || '',
    online: !!d.online,
  }))
  // 确保当前选中项始终在选项里（设备列表未加载完成时也能显示）
  if (targetDeviceId.value && !list.some(d => d.id === targetDeviceId.value)) {
    list.unshift({ id: targetDeviceId.value, name: '当前设备', mac: targetDeviceId.value, online: true })
  }
  return list
})
watch(() => props.currentDevice, (d) => {
  const id = d?.device_id || d?.id || d?.mac || ''
  if (id && (!targetDeviceId.value || !deviceOptions.value.some(x => x.id === targetDeviceId.value))) {
    targetDeviceId.value = id   // 仅在未手动选择或所选设备已不在列表时跟随全局
  }
}, { immediate: true })

// ===== 运行测试（内嵌面板，无弹窗） =====
const testOpen = ref(false)
const tools = ref([])
const toolsLoading = ref(false)
const selectedTool = ref('')
const argsDraft = ref({})
const testRunning = ref(false)

const currentTool = computed(() => tools.value.find(t => t.name === selectedTool.value) || null)

// 根据选中工具的 schema 生成参数表单
const paramFields = computed(() => {
  if (!currentTool.value) return []
  const params = currentTool.value.parameters || {}
  const required = params.required || []
  return Object.entries(params.properties || {}).map(([name, schema]) => ({
    name,
    type: schema.type || 'string',
    required: required.includes(name),
    default: schema.default,
  }))
})

// 仅展示"必填且无默认值"的参数——其余用默认值自动填，不打扰用户
const neededParamFields = computed(() =>
  paramFields.value.filter(f => f.required && f.default === undefined))

async function loadTools() {
  const slug = codeEditor.value.slug
  tools.value = []
  selectedTool.value = ''
  if (codeEditor.value.mode === 'create' || !slug) return
  toolsLoading.value = true
  try {
    const res = await request('/api/v1/plugins/' + encodeURIComponent(slug) + '/tools')
    if (res.status === 200 && res.data?.code === 0) {
      tools.value = res.data.data || []
      // 自动选中第一个工具，点「▶ 运行」无需挑选
      if (tools.value.length) selectedTool.value = tools.value[0].name
    }
  } catch {}
  toolsLoading.value = false
}

// 选中工具 → 初始化参数草稿（用 schema 默认值）
function initArgs() {
  argsDraft.value = {}
  for (const f of paramFields.value) {
    if (f.default !== undefined) argsDraft.value[f.name] = f.default
    else if (f.type === 'boolean') argsDraft.value[f.name] = false
    else argsDraft.value[f.name] = ''
  }
}
watch(selectedTool, initArgs)

function buildArgs() {
  const args = {}
  for (const f of paramFields.value) {
    const v = argsDraft.value[f.name]
    if (v === '' || v === undefined || v === null) {
      if (f.required) throw new Error(`参数 ${f.name} 必填`)
      continue
    }
    if (f.type === 'number' || f.type === 'integer') args[f.name] = Number(v)
    else if (f.type === 'boolean') args[f.name] = Boolean(v)
    else if (f.type === 'object' || f.type === 'array') {
      try { args[f.name] = JSON.parse(v) }
      catch { throw new Error(`参数 ${f.name} 不是合法 JSON`) }
    } else args[f.name] = String(v)
  }
  return args
}

// 运行结果 → 作为一条日志追加到右侧「运行日志」栏（成功 info / 失败 error）
// 放在 localNotes 里：后台 3s 刷新只替换服务端日志，不会把它冲掉
function pushResult(isErr, text) {
  localNotes.value.push({
    time: new Date().toISOString().slice(0, 19),
    level: isErr ? 'error' : 'info',
    message: '▶ 运行结果:\n' + text,
  })
  scrollConsole()
}

function scrollConsole() {
  nextTick(() => {
    const el = consoleBody.value
    if (el) el.scrollTop = el.scrollHeight
  })
}

// 工具栏「▶ 运行」：加载工具 → 自动选第一个 → 无缺省必填参数时直接跑
async function runClick() {
  if (testRunning.value) return
  testOpen.value = true
  await loadTools()
  if (!selectedTool.value) {
    pushResult(true, [
      '没有可运行的工具。常见原因：',
      '1. 插件加载失败——右侧日志里有具体原因（如工具名冲突、语法错误）',
      '2. 插件尚未创建',
      '处理：按日志提示修复后重新保存（自动热重载）；若日志显示"已被占用"，重启服务端后重新保存一次即可自愈',
    ].join('\n'))
    loadLogs()
    return
  }
  initArgs()
  const missing = paramFields.value.filter(f =>
    f.required && (argsDraft.value[f.name] === '' || argsDraft.value[f.name] === undefined || argsDraft.value[f.name] === null))
  if (missing.length) {
    // 需要用户补参数 → 面板保持展开，提示填哪些
    pushResult(true, '工具 ' + selectedTool.value + ' 需要参数：' +
      missing.map(f => f.name).join(', ') + '——已在编辑器上方展开，填写后点「▶ 运行」')
    return
  }
  await runTest()
}

async function runTest() {
  if (!selectedTool.value) return
  let args
  try { args = buildArgs() }
  catch (e) { pushResult(true, e.message); return }

  testRunning.value = true
  try {
    const res = await request('/api/v1/plugins/' + encodeURIComponent(codeEditor.value.slug) +
      '/tool/' + encodeURIComponent(selectedTool.value), 'POST',
      { args, device_id: targetDeviceId.value || undefined })
    const ok = res.status === 200 && res.data?.code === 0
    pushResult(!ok, JSON.stringify(res.data, null, 2))
  } catch (e) {
    pushResult(true, String(e))
  }
  testRunning.value = false
  loadLogs()  // 运行后刷新右侧日志（含本次 plugin_log 输出）
  testOpen.value = false  // 运行完自动收起面板，不占编辑区
}

watch(() => codeEditor.value.slug, () => { if (testOpen.value) loadTools() })

// 编辑器主题：与 Lua 脚本页共用同一个偏好
const editorTheme = ref(localStorage.getItem('espai_editor_theme') || 'dark')
const editorThemes = THEMES
function setTheme(id) {
  editorTheme.value = id
  localStorage.setItem('espai_editor_theme', id)
}

const modeText = computed(() =>
  ({ 'create': '新建', 'local-edit': '本地', 'edit': '已发布' }[codeEditor.value.mode] || ''))

// ===== 选择 / 新建（有未保存修改时先确认） =====
function confirmDiscard(next) {
  showConfirm({
    title: '放弃修改？',
    message: '当前插件有未保存的修改，切换后将丢失。',
    confirmText: '丢弃并切换',
    cancelText: '继续编辑',
    danger: true,
  }).then(ok => { if (ok) next() })
}

function select(p) {
  if (codeEditor.value.show && hasDirty()) { confirmDiscard(() => openLocalEditEditor(p)); return }
  openLocalEditEditor(p)
}

function startNew() {
  if (codeEditor.value.show && hasDirty()) { confirmDiscard(openCreateEditor); return }
  openCreateEditor()
}

// ===== 保存（新建时 ID 留空自动生成） =====
async function save() {
  const ce = codeEditor.value
  if (ce.mode === 'create') {
    if (!ce.name.trim()) { toast('请填写插件名称'); return }
    if (!ce.slug.trim()) ce.slug = 'p' + Math.random().toString(36).slice(2, 8)
    await createLocalFromEditor()
    // 创建成功后编辑器会关闭 → 自动重新打开继续编辑
    if (!ce.show) {
      await loadLocalInstalled()
      const created = customLocalPlugins.value.find(p => p.name === ce.slug)
      if (created) openLocalEditEditor(created)
    }
  } else if (ce.mode === 'local-edit') {
    await saveLocalFromEditor()
  }
}

async function publishSelected() {
  const ce = codeEditor.value
  if (ce.mode !== 'local-edit' || hasDirty()) return
  await publishLocalPlugin({ name: ce.slug, title: ce.name })
}

async function removeSelected() {
  const ce = codeEditor.value
  if (ce.mode !== 'local-edit') return
  await uninstallLocal({ name: ce.slug, title: ce.name })
  if (!customLocalPlugins.value.some(p => p.name === ce.slug)) {
    ce.show = false
  }
}

// ===== Ctrl/Cmd+S 快捷保存 =====
function onSaveShortcut(e) {
  if (!(e.ctrlKey || e.metaKey) || e.key.toLowerCase() !== 's') return
  if (!codeEditor.value.show) return
  e.preventDefault()
  save()
}
onMounted(() => window.addEventListener('keydown', onSaveShortcut))
onBeforeUnmount(() => window.removeEventListener('keydown', onSaveShortcut))

// ===== 右侧运行日志（只显示「本次窗口」的日志） =====
// 服务端日志带全局游标 seq：本次页面生命周期内第一次拉取时只记基线不显示历史，
// 之后只拉基线之后的新日志。基线只存内存 → 关窗口重开即归零（见 usePluginLogCursor）。
const logs = ref([])        // 服务端日志（本次窗口新增）
const localNotes = ref([])  // 本页面里「▶ 运行」的结果，不随后台刷新丢失
// 合并后按时间升序（终端风格：最新在下），本地运行结果不回被埋在最底下
const displayLogs = computed(() =>
  [...logs.value, ...localNotes.value].sort((a, b) => String(a.time).localeCompare(String(b.time))))
const canClearLogs = computed(() => !!(codeEditor.value.show && codeEditor.value.slug))
let logTimer = null

function fmtTime(ts) {
  if (!ts) return ''
  return ts.replace('T', ' ').replace(/\.\d+$/, '')
}

async function loadLogs() {
  const slug = codeEditor.value.show ? codeEditor.value.slug : ''
  if (!slug) { logs.value = []; return }
  const r = await loadSessionLogs(slug, { limit: 100 })
  logs.value = r.entries
  scrollConsole()
}

async function clearLogs() {
  const slug = codeEditor.value.show ? codeEditor.value.slug : ''
  if (!slug) return
  const ok = await clearSessionLogs(slug)
  if (ok) {
    logs.value = []
    localNotes.value = []
    await loadLogs()  // 重新取基线，之后只显示新日志
    toast('日志已清空')
  } else {
    toast('清空失败')
  }
}

watch(() => (codeEditor.value.show ? codeEditor.value.slug : ''), (slug) => {
  localNotes.value = []   // 切换插件：本地运行结果不跨插件保留
  logs.value = []
  if (slug) loadLogs()
}, { immediate: true })

onMounted(() => {
  logTimer = setInterval(loadLogs, 3000)
})
onBeforeUnmount(() => {
  if (logTimer) { clearInterval(logTimer); logTimer = null }
})
</script>

<style scoped>
.pd-dev { display: flex; flex-direction: column; gap: 14px; min-height: 0; }

/* 三栏：插件目录 | 编辑器 | 运行日志（与 Lua 脚本页同款布局）
   固定高度：日志再多也不会把整行撑高，右侧日志栏内部滚动 */
.pd-main {
  display: grid;
  grid-template-columns: 230px minmax(0, 1fr) 300px;
  gap: 14px;
  align-items: stretch;
  height: calc(100vh - 110px);
  min-height: 560px;
}

/* ===== 左侧插件目录 ===== */
.pd-side { padding: 14px; display: flex; flex-direction: column; min-height: 0; }
.pd-side-head { display: flex; justify-content: space-between; align-items: center; font-size: 13px; font-weight: 600; margin-bottom: 10px; flex-shrink: 0; }
.pd-side-head-actions { display: flex; align-items: center; gap: 6px; }
.pd-new {
  border: 1px solid var(--mint, #34d399); background: var(--mint-tint, #ecfdf5); color: var(--mint-deep, #059669);
  width: 22px; height: 22px; border-radius: 7px; cursor: pointer; font-size: 14px; line-height: 1;
  display: flex; align-items: center; justify-content: center; font-weight: 600;
}
.pd-new:hover { background: var(--mint, #34d399); color: #fff; }
.pd-refresh { border: none; background: none; cursor: pointer; font-size: 16px; color: var(--text-sub, #888); }
.pd-side-list { display: flex; flex-direction: column; gap: 6px; flex: 1; overflow-y: auto; min-height: 0; }
.pd-item { display: flex; align-items: center; gap: 10px; padding: 8px 10px; border-radius: 10px; border: 1px solid transparent; background: none; cursor: pointer; text-align: left; width: 100%; }
.pd-item:hover { background: var(--bg-tint, #f5f5f7); }
.pd-item.active { background: var(--mint-tint, #ecfdf5); border-color: var(--mint, #34d399); }
.pd-item-icon { width: 32px; height: 32px; border-radius: 9px; background: #fef3c6; display: flex; align-items: center; justify-content: center; flex-shrink: 0; }
.pd-item-info { display: flex; flex-direction: column; min-width: 0; flex: 1; }
.pd-item-name { font-size: 13px; font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.pd-item-id { font-size: 11px; color: var(--text-sub, #999); font-family: monospace; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.pd-dot { width: 8px; height: 8px; border-radius: 50%; background: var(--border, #d1d5db); flex-shrink: 0; }
.pd-dot.on { background: var(--mint, #10b981); }
.pd-side-empty { text-align: center; color: var(--text-sub, #aaa); font-size: 12.5px; padding: 24px 0; line-height: 1.8; }

/* ===== 中间编辑器 ===== */
.pd-editor { padding: 14px; display: flex; flex-direction: column; gap: 10px; min-height: 0; min-width: 0; }
.pd-toolbar { display: flex; align-items: center; gap: 10px; flex-wrap: nowrap; flex-shrink: 0; }
.pd-toolbar-actions { margin-left: auto; display: flex; gap: 6px; align-items: center; flex-wrap: nowrap; flex-shrink: 0; }
.pd-input { border: 1px solid var(--border, #e5e7eb); border-radius: 8px; padding: 6px 10px; font-size: 13px; background: var(--surface, #fff); color: var(--text, #333); }
.pd-name { width: auto; flex: 1; min-width: 90px; }
.pd-mode { font-size: 11px; font-weight: 600; padding: 3px 10px; border-radius: 999px; background: linear-gradient(135deg, #6366f1, #8b5cf6); color: #fff; flex-shrink: 0; }
.pd-mode.create { background: linear-gradient(135deg, #34d399, #10b981); }
.pd-mode.edit { background: linear-gradient(135deg, #38bdf8, #6366f1); }
.pd-pub { font-size: 11.5px; padding: 3px 10px; border-radius: 99px; background: var(--bg-tint, #f0f0f0); color: var(--text-sub, #888); }
.pd-pub.on { background: var(--mint-tint, #d1fae5); color: #059669; }

.pd-theme-switch { display: flex; gap: 2px; background: var(--bg-tint, #f0f0f0); border-radius: 8px; padding: 2px; }
.pd-theme-btn { border: none; background: none; cursor: pointer; font-size: 13px; padding: 3px 8px; border-radius: 6px; color: var(--text-sub, #888); line-height: 1; }
.pd-theme-btn.active { background: var(--surface, #fff); color: var(--mint, #10b981); box-shadow: 0 1px 3px rgba(0,0,0,0.12); }

.pd-btn { border: 1px solid var(--border, #e5e7eb); background: var(--surface, #fff); color: var(--text, #333); border-radius: 9px; padding: 6px 12px; font-size: 13px; cursor: pointer; white-space: nowrap; }
.pd-btn:disabled { opacity: 0.45; cursor: not-allowed; }
.pd-btn-run { background: var(--mint, #34d399); border-color: var(--mint, #34d399); color: #fff; font-weight: 600; }
.pd-btn-danger { color: #ef4444; border-color: #fecaca; }
.pd-btn-danger:hover { background: #fef2f2; }

/* 文件标签 */
.pd-tabs { display: flex; gap: 4px; flex-wrap: wrap; flex-shrink: 0; align-items: center; }
.pd-tab { display: flex; align-items: center; gap: 6px; padding: 5px 10px; font-size: 12px; font-weight: 500; border: 1px solid var(--border, #e5e7eb); border-radius: 8px; background: var(--surface, #fff); color: var(--text-sub, #5b6b78); cursor: pointer; max-width: 200px; transition: all 0.15s; }
.pd-tab:hover { border-color: var(--mint, #34d399); }
.pd-tab.active { background: var(--mint-tint, #ecfdf5); border-color: var(--mint, #34d399); color: var(--mint-deep, #059669); font-weight: 600; }
.pd-tab-icon { font-size: 10px; font-weight: 700; font-family: monospace; }
.pd-tab-name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.pd-tab-dirty { width: 7px; height: 7px; border-radius: 50%; background: var(--amber, #f59e0b); flex-shrink: 0; }
.pd-tab-add { border: 1px dashed var(--border, #cbd5e1); background: none; border-radius: 8px; width: 28px; height: 28px; cursor: pointer; color: var(--text-sub, #888); font-size: 14px; line-height: 1; }
.pd-tab-add:hover { border-color: var(--mint, #34d399); color: var(--mint-deep, #059669); }

.pd-editor-wrap { flex: 1; min-height: 0; }
.pd-loading { display: flex; flex-direction: column; align-items: center; gap: 12px; height: 100%; color: var(--text-sub, #5b6b78); justify-content: center; }
.pd-spinner { width: 28px; height: 28px; border: 3px solid rgba(16,185,129,0.15); border-top-color: var(--mint, #10b981); border-radius: 50%; animation: pdspin 0.8s linear infinite; }
@keyframes pdspin { to { transform: rotate(360deg); } }
.pd-nofile { display: flex; align-items: center; justify-content: center; height: 100%; color: var(--text-dim, #8fa0ad); font-size: 13px; }
.pd-placeholder { display: flex; align-items: center; justify-content: center; flex: 1; color: var(--text-dim, #8fa0ad); font-size: 13.5px; }

/* ===== 右侧运行日志（外栏浅色玻璃，仅日志输出区黑色终端） ===== */
.pd-console { padding: 14px; display: flex; flex-direction: column; min-height: 0; }
.pd-console-head { display: flex; justify-content: space-between; align-items: center; font-size: 13px; font-weight: 600; margin-bottom: 10px; flex-shrink: 0; }
.pd-console-sub { font-style: normal; font-weight: 400; font-size: 10.5px; margin-left: 6px; padding: 1px 7px; border-radius: 99px; background: var(--bg-tint, #f0f0f0); color: var(--text-sub, #999); }
.pd-console-head-right { display: flex; align-items: center; gap: 6px; font-weight: 400; }
.pd-log-chip { font-size: 11px; font-family: monospace; padding: 2px 8px; border-radius: 99px; background: var(--bg-tint, #f0f0f0); color: var(--text-sub, #888); max-width: 150px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.pd-console-body {
  flex: 1; overflow-y: auto; min-height: 0;
  font-family: 'JetBrains Mono', Consolas, monospace; font-size: 12px;
  line-height: 1.7; color: #e6edf3;
  background: #0d1117;
  border-radius: 10px; padding: 10px 12px;
}
.pd-console-empty { color: #8b949e; font-size: 12px; padding: 10px 4px; }
.pd-log-line { display: flex; margin-bottom: 3px; word-break: break-word; }
.pd-log-line:hover { background: rgba(255,255,255,0.04); }
.pd-log-time { color: #8b949e; margin-right: 8px; font-size: 10.5px; flex-shrink: 0; }
.pd-log-msg { flex: 1; min-width: 0; white-space: pre-wrap; color: #e6edf3; }
.pd-log-line.log-error .pd-log-msg { color: #f85149; }
.pd-log-line.log-warn .pd-log-msg { color: #f2cc60; }
.pd-log-line.log-info .pd-log-msg { color: #79c0ff; }
.pd-log-line.log-debug .pd-log-msg { color: #8b949e; }
.pd-log-line.log-stderr .pd-log-msg { color: #d2a8ff; }

@media (max-width: 1200px) {
  .pd-main { grid-template-columns: 200px minmax(0, 1fr) 260px; }
}
@media (max-width: 960px) {
  .pd-main { grid-template-columns: 1fr; height: auto; min-height: 0; }
  .pd-toolbar { flex-wrap: wrap; }
  .pd-toolbar-actions { flex-wrap: wrap; }
  .pd-side-list { max-height: 200px; }
  .pd-editor-wrap { height: 420px; }
  .pd-console-body { max-height: 220px; }
  .pd-test-row { flex-wrap: wrap; }
}

/* ===== 运行测试面板（内嵌，无弹窗） ===== */
.pd-btn-run.active { outline: 2px solid var(--mint, #10b981); outline-offset: 1px; }
.pd-test {
  flex-shrink: 0;
  display: flex; flex-direction: column; gap: 8px;
  padding: 10px 12px;
  border: 1px solid var(--border, #d6e6dc);
  border-radius: 10px;
  background: var(--bg-tint, #f0f7f2);
}
.pd-test-row { display: flex; align-items: flex-end; gap: 8px; flex-wrap: wrap; }
.pd-test-tool { width: 200px; flex-shrink: 0; }
.pd-test-toolname {
  font-family: monospace; font-size: 12px; font-weight: 600;
  padding: 6px 10px; border-radius: 8px; flex-shrink: 0;
  background: var(--mint-soft, rgba(16,185,129,0.12)); color: var(--mint-deep, #059669);
}
/* 设备下拉：与 Lua 脚本页同款 */
.pd-dev-select { width: auto; max-width: 190px; font-size: 12.5px; padding: 5px 8px; flex-shrink: 1; }
.pd-nodev { font-size: 12px; color: #b45309; background: #fef3c7; border-radius: 8px; padding: 4px 10px; }
.pd-test-param { display: flex; flex-direction: column; gap: 3px; min-width: 130px; }
.pd-test-param label { font-size: 11px; font-weight: 600; color: var(--text-sub, #5b6b78); }
.pd-test-param label .req { color: var(--danger, #ef4444); }
.pd-test-param label i {
  font-style: normal; font-size: 10px; padding: 0 4px; margin-left: 4px;
  border-radius: 4px; background: var(--mint-soft, rgba(16,185,129,0.12)); color: var(--mint-deep, #059669);
}
.pd-test-param .pd-input { padding: 5px 8px; font-size: 12px; width: 100%; box-sizing: border-box; }
.pd-test-json { font-family: 'JetBrains Mono', Consolas, monospace; }
.pd-test-close { padding: 6px 10px; }
.pd-test-desc { margin: 0; font-size: 11.5px; color: var(--text-sub, #888); line-height: 1.6; }
</style>
