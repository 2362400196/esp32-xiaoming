<template>
  <div class="lua-dev">
    <!-- 加载失败提示条（替代原顶部横幅，仅在出错时出现） -->
    <div v-if="loadError" class="ld-load-error glass card-in">⚠ {{ loadError }}（点左侧 ⟳ 重试）</div>

    <!-- 三栏主体：左=脚本目录 / 中=编辑器 / 右=运行日志 -->
    <div class="ld-main">
      <!-- 左侧：脚本目录 -->
      <aside class="ld-side glass card-in">
        <div class="ld-side-head">
          <span>我的脚本</span>
          <span class="ld-side-head-actions">
            <button class="ld-new" title="新建脚本" @click="startNew">＋</button>
            <button class="ld-refresh" title="刷新" @click="load">⟳</button>
          </span>
        </div>
        <div class="ld-side-list">
          <button v-for="s in scripts" :key="s.id" class="ld-script-item"
                  :class="{ active: sel === s.id }" @click="select(s.id)">
            <span class="ld-script-icon">
              <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="#0ea5e9" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
                <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/>
                <polyline points="14 2 14 8 20 8"/>
              </svg>
            </span>
            <span class="ld-script-info">
              <span class="ld-script-name">{{ s.name }}</span>
              <span class="ld-script-id">{{ s.id }}</span>
            </span>
            <span v-if="s.kind === 'script'" class="ld-kind-badge" title="能力脚本：无界面，可被 Agent 调用">能力</span>
            <span class="ld-dot" :class="{ on: s.published }" :title="s.published ? '已上架' : '未上架'"></span>
          </button>
          <div v-if="!scripts.length && !loadError" class="ld-side-empty">还没有脚本<br>点左上角「＋」新建</div>
        </div>
      </aside>

      <!-- 中间：编辑器 -->
      <section class="ld-editor glass card-in">
        <div class="ld-toolbar">
          <template v-if="sel || creating">
            <input v-model="form.name" class="ld-input ld-name" placeholder="脚本名称" @input="dirty = true" />
            <select v-if="sel && !creating" v-model="form.category" class="ld-input ld-cat" @change="dirty = true">
              <option value="game">游戏</option>
              <option value="tool">工具</option>
              <option value="reader">阅读</option>
              <option value="other">其他</option>
            </select>
            <select v-model="form.kind" class="ld-input ld-kind" @change="dirty = true"
                    :title="form.kind === 'script'
                      ? '能力脚本：无界面，只执行动作，可被 Agent / 语音调用'
                      : '应用：有界面，装到设备后桌面出图标，点开进入'">
              <option value="app">应用（有界面）</option>
              <option value="script">能力脚本（无界面）</option>
            </select>
            <span v-if="sel && !creating" class="ld-pub" :class="{ on: published }">{{ published ? '已上架' : '未上架' }}</span>
          </template>
          <template v-else>
            <span class="ld-newtip">从左侧选择一个脚本，或点左上角「＋」新建脚本</span>
            <span v-if="scratchDirty" class="ld-scratch-tip">检测到未保存的代码，点「保存」将自动创建为新脚本</span>
          </template>

          <div class="ld-toolbar-actions">
            <!-- 目标设备选择：运行脚本下发到哪台设备 -->
            <select v-if="deviceOptions.length" v-model="targetDeviceId"
                    class="ld-input ld-dev-select" title="运行目标设备">
              <option v-for="d in deviceOptions" :key="d.id" :value="d.id"
                      :disabled="!d.online">
                {{ d.online ? '●' : '○' }} {{ d.name }}（{{ d.mac.slice(-4) }}）{{ d.online ? '' : ' 离线' }}
              </option>
            </select>
            <span v-else-if="!deviceId" class="ld-nodev">未选择设备</span>
            <div class="ld-theme-switch">
              <button v-for="t in editorThemes" :key="t.id" class="ld-theme-btn"
                      :class="{ active: editorTheme === t.id }" :title="t.label"
                      @click="setTheme(t.id)">{{ t.icon }}</button>
            </div>
            <button class="ld-btn" :disabled="!canSave || running" @click="save">保存</button>
            <button class="ld-btn ld-btn-run" :disabled="!canRun || running"
                    :title="!curDeviceFlat ? '多文件设备应用（如电子书）是常驻循环，不支持在线运行，请从商店安装到设备后使用' : ''"
                    @click="run">
              {{ running ? '运行中…' : '▶ 运行' }}
            </button>
            <button v-if="deviceId" class="ld-btn ld-btn-stop" title="停止设备上正在执行的 Lua 脚本，并清理脚本留下的后台资源（如 HTTP 服务器）"
                    @click="stop">
              ■ 停止
            </button>
            <button v-if="sel && !creating" class="ld-btn" :disabled="dirty || running"
                    :title="dirty ? '先保存再发布' : ''" @click="togglePublish">
              {{ published ? '下架' : '发布' }}
            </button>
            <button v-if="sel && !creating" class="ld-btn ld-btn-danger" @click="remove">删除</button>
          </div>
        </div>

        <div v-if="sel && !creating && !curDeviceFlat" class="ld-flat-tip">
          这是多文件设备应用（常驻循环，脚本不会结束），「在线运行」会一直等待到超时。
          请从应用商店把它<b>安装到设备</b>后使用；在线运行适合会结束的代码片段。
        </div>

        <div class="ld-editor-wrap">
          <CodeEditor v-model="code" language="lua" height="100%" :theme="editorTheme" />
        </div>
      </section>

      <!-- 右侧：运行日志（外栏保持玻璃浅色，仅日志输出区为黑色终端） -->
      <aside class="ld-console glass card-in">
        <div class="ld-console-head">
          <span>运行日志</span>
          <span class="ld-console-head-right">
            <span v-if="selectedDevice" class="ld-dev-chip" :class="{ off: !selectedDevice.online }"
                  :title="'运行目标：' + selectedDevice.name + '（' + selectedDevice.mac + '）'">
              → {{ selectedDevice.name }} · {{ selectedDevice.mac }} {{ selectedDevice.online ? '· 在线' : '· 离线' }}
            </span>
            <span v-if="lastRunStatus" class="ld-run-status" :class="lastRunStatus">{{ lastRunStatusText }}</span>
          </span>
        </div>
        <pre class="ld-console-body">{{ output || '点「▶ 运行」把脚本下发到设备\n设备 print 的内容与运行结果会实时显示在这里' }}</pre>
      </aside>
    </div>

    <!-- 应用内确认弹窗 -->
    <Teleport to="body">
      <Transition name="ld-fade">
        <div v-if="confirmState" class="ld-modal-mask" @click.self="confirmCancel">
          <div class="ld-modal">
            <h4 class="ld-modal-title">{{ confirmState.title }}</h4>
            <p class="ld-modal-msg">{{ confirmState.message }}</p>
            <div class="ld-modal-actions">
              <button class="ld-btn" @click="confirmCancel">取消</button>
              <button class="ld-btn ld-modal-ok" :class="{ danger: confirmState.danger }" @click="confirmOk">确定</button>
            </div>
          </div>
        </div>
      </Transition>
    </Teleport>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, watch } from 'vue'
import { api, isLoggedIn } from '../../api'
import CodeEditor from '../CodeEditor.vue'
import { THEMES } from '../../monaco-setup'

const props = defineProps({
  currentDevice: { type: Object, default: null },
  devices: { type: Array, default: () => [] },
})
const emit = defineEmits(['toast'])

const scripts = ref([])
const sel = ref(null)            // 当前脚本 id（null=未选择）
const creating = ref(false)      // 新建模式
const form = ref({ name: '', category: 'other', kind: 'app' })
const code = ref('')
const savedCode = ref('')
const published = ref(false)
const dirty = ref(false)
const curDeviceFlat = ref(true)   // false = 多文件设备应用（常驻循环，不可在线运行）
const running = ref(false)
const output = ref('')
const lastRunStatus = ref('')
const lastRunStatusText = ref('')
const loadError = ref('')   // 列表加载失败原因（显示在顶部，比 toast 更醒目持久）

// 应用内确认弹窗（替代原生 window.confirm）
const confirmState = ref(null) // { title, message, danger, onOk }

// 编辑器主题：与插件编辑器共用同一个偏好（默认深色，和整体界面一致）
const editorTheme = ref(localStorage.getItem('espai_editor_theme') || 'dark')
const editorThemes = THEMES
function setTheme(id) {
  editorTheme.value = id
  localStorage.setItem('espai_editor_theme', id)
}

const deviceId = computed(() => targetDeviceId.value)
// ===== 目标设备选择（多设备）：默认跟随右上角全局选中的设备，可在此切换 =====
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
const selectedDevice = computed(() =>
  deviceOptions.value.find(d => d.id === targetDeviceId.value) || null)
watch(() => props.currentDevice, (d) => {
  const id = d?.device_id || d?.id || d?.mac || ''
  if (id && (!targetDeviceId.value || !deviceOptions.value.some(x => x.id === targetDeviceId.value))) {
    targetDeviceId.value = id   // 仅在未手动选择或所选设备已不在列表时跟随全局
  }
}, { immediate: true })
// 游离草稿：没选中任何脚本、也不在新建模式，但编辑器里有没保存过的代码
const scratchDirty = computed(() =>
  !sel.value && !creating.value && !!code.value.trim() && code.value !== savedCode.value)
const canSave = computed(() =>
  creating.value ? !!form.value.name : (!!sel.value || scratchDirty.value))
const canRun = computed(() => !!deviceId.value && !!code.value.trim() && curDeviceFlat.value)

/** request() 对非 2xx 不抛异常，这里统一把 HTTP 错误变成真正的异常，
 *  并优先取 FastAPI 的 detail 字段（404/403/400/409 都有明确文案）。
 *  做成 async 兼容直接传 Promise 的用法（内部先 await 再解包）。 */
async function unwrap(res) {
  const r = await res
  const data = r?.data ?? r
  if (r?.status && r.status >= 400) {
    throw new Error(data?.detail || data?.message || '请求失败（HTTP ' + r.status + '）')
  }
  return data
}

function askConfirm(title, message, onOk, danger = false) {
  confirmState.value = { title, message, onOk, danger }
}
function confirmCancel() { confirmState.value = null }
function confirmOk() {
  const fn = confirmState.value?.onOk
  confirmState.value = null
  if (typeof fn === 'function') fn()
}

async function load() {
  if (!isLoggedIn()) { loadError.value = '未登录，请先登录'; return }
  try {
    const res = await unwrap(api.luaDevScripts())
    scripts.value = res?.items || []
    loadError.value = ''
  } catch (e) {
    loadError.value = '脚本列表加载失败：' + (e.message || e)
    emit('toast', loadError.value)
  }
}

function doSelect(id) {
  creating.value = false
  api.luaDevScript(id).then(async res => {
    const s = await unwrap(res)
    sel.value = s.id
    form.value = { name: s.name, category: s.category || 'other', kind: s.kind || 'app' }
    code.value = s.code || ''
    savedCode.value = code.value
    published.value = !!s.published
    curDeviceFlat.value = s.device_flat !== false
    dirty.value = false
  }).catch(e => {
    emit('toast', '读取脚本失败：' + (e.message || e))
  })
}

async function select(id) {
  if (dirty.value) {
    askConfirm('放弃修改？', '当前有未保存的修改，切换后将丢失。', () => {
      dirty.value = false
      doSelect(id)
    })
    return
  }
  doSelect(id)
}

function startNew() {
  creating.value = true
  sel.value = null
  form.value = { name: '', category: 'other', kind: 'app' }
  curDeviceFlat.value = true
  code.value = `-- 小明同学 Lua 脚本：代码从上往下直接执行\n-- 文档：/lua/lua-device（设备指令） ｜ /lua/lua-capabilities（模块 API）\n-- 写完点「▶ 运行」看输出，满意后点「发布」上架应用商店\n\nprint("hello 小明")\nprint("屏幕尺寸:", lvgl.disp_hor_res(), "x", lvgl.disp_ver_res())\n`
  savedCode.value = ''
  published.value = false
  dirty.value = false
}

async function save() {
  try {
    if (creating.value) {
      if (!form.value.name) { emit('toast', '请填写脚本名称'); return }
      // ID 留空由服务端自动生成，返回实际 ID
      const created = await unwrap(api.luaDevCreate({
        name: form.value.name,
        desc: '',
        category: form.value.category,
        kind: form.value.kind,
        code: code.value,
      }))
      creating.value = false
      await load()
      await doSelect(created.id)
      emit('toast', '脚本已创建：' + created.id)
    } else if (sel.value) {
      await unwrap(api.luaDevUpdate(sel.value, {
        name: form.value.name,
        category: form.value.category,
        kind: form.value.kind,
        code: code.value,
      }))
      savedCode.value = code.value
      dirty.value = false
      await load()
      emit('toast', '已保存')
    } else if (scratchDirty.value) {
      // 游离草稿：没走「新建脚本」流程直接写了代码 → 一键存为新脚本
      const created = await unwrap(api.luaDevCreate({
        name: '未命名脚本',
        desc: '',
        category: 'other',
        kind: form.value.kind,
        code: code.value,
      }))
      await load()
      await doSelect(created.id)
      emit('toast', '已保存为新脚本：' + created.id + '（可在上方改名）')
    }
  } catch (e) {
    emit('toast', '保存失败：' + (e.message || e))
  }
}

async function run() {
  if (!deviceId.value) { emit('toast', '请先选择一台在线设备'); return }
  running.value = true
  output.value = ''
  lastRunStatus.value = ''
  lastRunStatusText.value = ''
  try {
    const res = await api.luaTriggerRun({
      device_id: deviceId.value,
      code: code.value,
      timeout: 20,
    })
    // 服务端返回 {code, message, data:{status, detail, result}}；request 包装后为 res.data
    // FastAPI 校验/权限错误（404/403）则是顶层 {detail: "..."}
    const payload = res?.data?.data || {}
    const message = res?.data?.message || res?.data?.detail || ''
    lastRunStatus.value = payload.status || (res?.status !== 200 ? 'error' : message || 'error')
    lastRunStatusText.value = {
      ok: '运行成功', offline: '设备未连接',
      timeout: '执行超时（脚本可能仍在设备上运行，需要中断时点 ■ 停止；注意 print 输出是脚本结束时一次性回传的，长时间延时的脚本会看不到日志）',
      error: '运行出错', busy: '设备忙（上一个脚本还没结束，点 ■ 停止 可中断）',
    }[payload.status] || message || '未知状态'
    if (payload.status === 'ok') {
      const r = payload.result
      output.value = typeof r === 'string' ? r : JSON.stringify(r, null, 2)
      if (!output.value || output.value === 'null') output.value = '(运行完成，无输出)'
    } else {
      output.value = payload.detail || res?.data?.detail || message || '设备无返回详情'
    }
  } catch (e) {
    lastRunStatus.value = 'error'
    lastRunStatusText.value = '请求失败'
    output.value = String(e.message || e)
  } finally {
    running.value = false
  }
}

// 停止设备上的 Lua：中断正在执行的脚本 + 清理后台资源（http 服务器等）
async function stop() {
  if (!deviceId.value) return
  try {
    const res = await api.luaTriggerStop(deviceId.value)
    const ok = res.status === 200 && res.data?.code === 0
    const msg = res.data?.message || res.data?.detail || (ok ? '已发送停止指令' : '停止失败')
    output.value += (output.value ? '\n' : '') + '[停止] ' + msg
    lastRunStatus.value = ok ? 'ok' : 'error'
    lastRunStatusText.value = ok ? '已停止' : '停止失败'
  } catch (e) {
    output.value += (output.value ? '\n' : '') + '[停止] 请求失败：' + (e.message || e)
  }
}

async function togglePublish() {
  if (dirty.value) { emit('toast', '有未保存的修改，请先保存'); return }
  try {
    const res = unwrap(await api.luaDevUpdate(sel.value, { published: !published.value }))
    published.value = !!res.published
    await load()
    if (published.value) {
      emit('toast', form.value.kind === 'script'
        ? '已上架：商店「能力」分组可见，也可在 Agent 工具箱里挂载'
        : '已发布到应用商店，其他设备可以安装了')
    } else {
      emit('toast', '已下架')
    }
  } catch (e) {
    emit('toast', (published.value ? '下架' : '发布') + '失败：' + (e.message || e))
  }
}

async function remove() {
  askConfirm('删除脚本', `确定删除脚本「${form.value.name || sel.value}」？此操作不可撤销（已安装到设备的副本不受影响）。`, async () => {
    try {
      await unwrap(api.luaDevDelete(sel.value))
      sel.value = null
      code.value = ''
      await load()
      emit('toast', '已删除')
    } catch (e) {
      emit('toast', '删除失败：' + (e.message || e))
    }
  }, true)
}

onMounted(load)
</script>

<style scoped>
.lua-dev { display: flex; flex-direction: column; gap: 14px; min-height: 0; }
.ld-load-error {
  padding: 10px 16px; font-size: 13px; font-weight: 600;
  color: var(--danger, #e5484d);
}
.ld-side-empty { text-align: center; color: var(--text-sub, #999); font-size: 12px; padding: 24px 8px; line-height: 1.8; }

/* 三栏：脚本目录 | 编辑器 | 运行日志（固定高度：日志再多也不会撑高整行，右侧内部滚动） */
.ld-main {
  display: grid;
  grid-template-columns: 230px minmax(0, 1fr) 300px;
  gap: 14px;
  align-items: stretch;
  height: calc(100vh - 110px);
  min-height: 560px;
}

/* ===== 左侧脚本目录 ===== */
.ld-side { padding: 14px; display: flex; flex-direction: column; min-height: 0; }
.ld-side-head { display: flex; justify-content: space-between; align-items: center; font-size: 13px; font-weight: 600; margin-bottom: 10px; flex-shrink: 0; }
.ld-side-head-actions { display: flex; align-items: center; gap: 6px; }
.ld-new {
  border: 1px solid var(--mint, #34d399); background: var(--mint-tint, #ecfdf5); color: var(--mint-deep, #059669);
  width: 22px; height: 22px; border-radius: 7px; cursor: pointer; font-size: 14px; line-height: 1;
  display: flex; align-items: center; justify-content: center; font-weight: 600;
}
.ld-new:hover { background: var(--mint, #34d399); color: #fff; }
.ld-refresh { border: none; background: none; cursor: pointer; font-size: 16px; color: var(--text-sub, #888); }
.ld-side-list { display: flex; flex-direction: column; gap: 6px; flex: 1; overflow-y: auto; min-height: 0; }
.ld-script-item { display: flex; align-items: center; gap: 10px; padding: 8px 10px; border-radius: 10px; border: 1px solid transparent; background: none; cursor: pointer; text-align: left; width: 100%; }
.ld-script-item:hover { background: var(--bg-tint, #f5f5f7); }
.ld-script-item.active { background: var(--mint-tint, #ecfdf5); border-color: var(--mint, #34d399); }
.ld-script-icon { width: 32px; height: 32px; border-radius: 9px; background: #e0f2fe; display: flex; align-items: center; justify-content: center; flex-shrink: 0; }
.ld-script-info { display: flex; flex-direction: column; min-width: 0; flex: 1; }
.ld-script-name { font-size: 13px; font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.ld-script-id { font-size: 11px; color: var(--text-sub, #999); font-family: monospace; }
.ld-dot { width: 8px; height: 8px; border-radius: 50%; background: var(--border, #d1d5db); flex-shrink: 0; }
.ld-dot.on { background: var(--mint, #10b981); }
.ld-side-empty { text-align: center; color: var(--text-sub, #aaa); font-size: 12.5px; padding: 24px 0; line-height: 1.8; }

/* ===== 中间编辑器 ===== */
.ld-editor { padding: 14px; display: flex; flex-direction: column; gap: 12px; min-height: 0; min-width: 0; }
.ld-toolbar { display: flex; align-items: center; gap: 10px; flex-wrap: nowrap; flex-shrink: 0; }
.ld-toolbar-actions { margin-left: auto; display: flex; gap: 6px; align-items: center; flex-wrap: nowrap; flex-shrink: 0; }
.ld-input { border: 1px solid var(--border, #e5e7eb); border-radius: 8px; padding: 6px 10px; font-size: 13px; background: var(--surface, #fff); color: var(--text, #333); }
.ld-name { width: auto; flex: 1; min-width: 90px; }
.ld-cat { width: 88px; flex-shrink: 0; }
.ld-kind { width: 132px; flex-shrink: 0; }
.ld-kind-badge {
  font-size: 10px; padding: 1px 6px; border-radius: 99px; flex-shrink: 0;
  background: rgba(14, 165, 233, 0.12); color: #0284c7; white-space: nowrap;
}
.ld-newtip { font-size: 13px; color: var(--text-sub, #999); }
.ld-scratch-tip { font-size: 12.5px; color: var(--mint, #10b981); }
.ld-pub { font-size: 11.5px; padding: 3px 10px; border-radius: 99px; background: var(--bg-tint, #f0f0f0); color: var(--text-sub, #888); }
.ld-pub.on { background: var(--mint-tint, #d1fae5); color: #059669; }

.ld-theme-switch { display: flex; gap: 2px; background: var(--bg-tint, #f0f0f0); border-radius: 8px; padding: 2px; }
.ld-theme-btn { border: none; background: none; cursor: pointer; font-size: 13px; padding: 3px 8px; border-radius: 6px; color: var(--text-sub, #888); line-height: 1; }
.ld-theme-btn.active { background: var(--surface, #fff); color: var(--mint, #10b981); box-shadow: 0 1px 3px rgba(0,0,0,0.12); }

.ld-btn { border: 1px solid var(--border, #e5e7eb); background: var(--surface, #fff); color: var(--text, #333); border-radius: 9px; padding: 6px 12px; font-size: 13px; cursor: pointer; white-space: nowrap; }
.ld-btn:disabled { opacity: 0.45; cursor: not-allowed; }
.ld-btn-run { background: var(--mint, #34d399); border-color: var(--mint, #34d399); color: #fff; font-weight: 600; }
.ld-btn-stop { color: #ef4444; border-color: #fecaca; }
.ld-btn-stop:hover { background: #fef2f2; }
.ld-btn-danger { color: #ef4444; border-color: #fecaca; }
.ld-btn-danger:hover { background: #fef2f2; }

.ld-editor-wrap { flex: 1; min-height: 0; }
.ld-flat-tip {
  flex-shrink: 0; font-size: 12.5px; line-height: 1.7; padding: 8px 12px;
  border-radius: 9px; background: var(--bg-tint, #f0f7f2);
  border: 1px solid var(--border, #d6e6dc); color: var(--text-sub, #4b6b58);
}

/* ===== 右侧运行日志（外栏浅色玻璃，仅日志输出区黑色终端，与插件页一致） ===== */
.ld-console { padding: 14px; display: flex; flex-direction: column; min-height: 0; }
.ld-console-head { display: flex; justify-content: space-between; align-items: center; font-size: 13px; font-weight: 600; margin-bottom: 10px; flex-shrink: 0; }
.ld-console-head-right { display: flex; align-items: center; gap: 6px; font-weight: 400; }
.ld-dev-chip { font-size: 11px; font-family: monospace; padding: 2px 8px; border-radius: 99px; background: var(--bg-tint, #f0f0f0); color: var(--text-sub, #888); max-width: 280px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.ld-dev-chip.off { color: #b45309; background: #fef3c7; }
.ld-dev-select { width: auto; max-width: 190px; font-size: 12.5px; padding: 5px 8px; flex-shrink: 1; }
.ld-nodev { font-size: 12px; color: #b45309; background: #fef3c7; border-radius: 8px; padding: 4px 10px; }
.ld-run-status { font-size: 11.5px; font-weight: 600; }
.ld-run-status.ok { color: #10b981; }
.ld-run-status.error, .ld-run-status.timeout, .ld-run-status.offline { color: #ef4444; }
.ld-console-body {
  flex: 1; margin: 0; font-family: 'JetBrains Mono', Consolas, monospace; font-size: 12.5px;
  line-height: 1.7; white-space: pre-wrap; word-break: break-all; overflow-y: auto; min-height: 0;
  color: #e6edf3;
  background: #0d1117;
  border-radius: 10px; padding: 10px 12px;
}

/* ===== 应用内确认弹窗 ===== */
.ld-modal-mask {
  position: fixed; inset: 0; z-index: 2000;
  background: rgba(15, 23, 42, 0.55);
  display: flex; align-items: center; justify-content: center;
}
/* 弹窗 Teleport 到 body，脱离了 .dev-view 作用域（.glass 不生效），
   必须自带完整卡片样式：白底实色 + 边框 + 阴影 */
.ld-modal {
  width: min(380px, 86vw); padding: 22px 24px 18px; border-radius: 14px;
  background: var(--grad-panel, #fff);
  border: 1px solid var(--glass-border, #fff);
  box-shadow: 0 18px 50px rgba(18, 33, 46, 0.28);
}
.ld-modal-title { margin: 0 0 8px; font-size: 15px; color: var(--text-main, #12212e); }
.ld-modal-msg { margin: 0 0 18px; font-size: 13px; line-height: 1.7; color: var(--text-sub, #5b6b78); }
.ld-modal-actions { display: flex; justify-content: flex-end; gap: 10px; }
.ld-modal-ok { background: var(--mint, #10b981); border-color: var(--mint, #10b981); color: #fff; min-width: 72px; }
.ld-modal-ok.danger { background: var(--danger, #ef4444); border-color: var(--danger, #ef4444); }
.ld-fade-enter-active, .ld-fade-leave-active { transition: opacity 0.15s ease; }
.ld-fade-enter-from, .ld-fade-leave-to { opacity: 0; }

@media (max-width: 1200px) {
  .ld-main { grid-template-columns: 200px minmax(0, 1fr) 260px; }
}
@media (max-width: 960px) {
  .ld-main { grid-template-columns: 1fr; height: auto; min-height: 0; }
  .ld-toolbar { flex-wrap: wrap; }
  .ld-side-list { max-height: 200px; }
  .ld-editor-wrap { height: 420px; }
  .ld-console-body { max-height: 220px; }
}
</style>
