<template>
  <div class="agent-view">
    <!-- 顶部渐变栏 + 首字母水印 -->
    <div class="hero-bar glass">
      <span class="watermark">G</span>
      <div class="hero-text">
        <h2 class="hero-title">Agent<span class="text-mint">助手</span></h2>
        <p class="hero-sub">对设备说"做个 XX"这类耗时任务，由 Agent 后台干活，做完主动通知你</p>
      </div>
      <span class="hero-badge">{{ agentList.length }} 个 Agent</span>
      <div class="hero-actions">
        <button class="btn-sm btn-mint" @click="openEditor(null)">＋ 新建 Agent</button>
        <button class="btn-sm btn-ghost" @click="openTasks">
          最近任务<span v-if="runningCount" class="run-badge">{{ runningCount }}</span>
        </button>
        <button class="btn-sm btn-ghost" @click="resetAgents">恢复内置</button>
      </div>
    </div>

    <!-- Agent 卡片网格（商店风格） -->
    <div v-if="agentList.length" class="agent-grid">
      <div v-for="(a, i) in agentList" :key="a.id" class="agent-card glass card-in"
        :style="{ animationDelay: i * 0.04 + 's' }" :class="{ disabled: !a.enabled }">
        <div class="card-header">
          <div class="card-icon">
            <span v-if="a.icon_char">{{ a.icon_char }}</span>
            <svg v-else width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="8" width="16" height="12" rx="2"/><path d="M12 8V4"/><circle cx="12" cy="3" r="1"/><path d="M9 16h.01M15 16h.01"/></svg>
          </div>
          <div class="card-info">
            <div class="title-row">
              <p class="card-name">{{ a.name }}</p>
              <span v-if="a.builtin" class="badge builtin">内置</span>
              <span v-if="!a.enabled" class="badge off">停用</span>
            </div>
            <p class="card-desc">{{ a.description || '暂无能力描述' }}</p>
          </div>
        </div>
        <div class="meta-row">
          <span class="meta-item" :class="{ mint: a.engine === 'general' }">
            {{ a.engine === 'general' ? `通用 · ${(a.tools || []).length} 个工具` : a.engine === 'picture_book' ? '绘本管线' : '生成应用' }}
          </span>
          <span class="meta-sep">·</span>
          <span class="meta-item">{{ a.enabled ? '已启用' : '已停用·回退直调' }}</span>
        </div>
        <div class="action-row">
          <button class="row-btn" @click="openEditor(a)">编辑</button>
          <button class="row-btn" @click="onToggleClick(a)">{{ a.enabled ? '停用' : '启用' }}</button>
          <button class="row-btn danger" @click="removeAgent(a)">删除</button>
        </div>
      </div>
    </div>

    <div v-else-if="!loading" class="empty-state glass card-in">
      <span class="empty-ico">
        <svg width="26" height="26" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="8" width="16" height="12" rx="2"/><path d="M12 8V4"/><circle cx="12" cy="3" r="1"/><path d="M9 16h.01M15 16h.01"/></svg>
      </span>
      <p class="empty-title">还没有 Agent</p>
      <p class="empty-sub">点右上角「恢复内置」补回三个内置 Agent，或自己新建一个</p>
    </div>

    <!-- 最近任务弹窗（按钮 + 弹窗形式）：设备离线/忙时完成通知只会落服务端内存，
         这里是唯一可查入口；任务只存进程内存（重启即丢），刷新后看不到历史是正常的 -->
    <Teleport to="body">
    <transition name="pop">
      <div v-if="tasksOpen" class="detail-mask" @click.self="closeTasks">
        <div class="tasks-panel glass">
          <button class="detail-close" @click="closeTasks">
            <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round">
              <line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/>
            </svg>
          </button>
          <div class="task-head">
            <div>
              <h3 class="detail-name">最近任务</h3>
              <p class="task-sub">后台 Agent 的执行记录（服务端重启后清空；设备不在线/忙时结果只留在这里）。任务进行中每 3 秒自动刷新</p>
            </div>
            <button class="btn-sm btn-ghost" :disabled="tasksLoading" @click="loadTasks">
              {{ tasksLoading ? '刷新中…' : '刷新' }}
            </button>
          </div>
          <p v-if="tasksError" class="task-error">{{ tasksError }}</p>
          <div class="tasks-scroll">
            <div v-if="tasks.length" class="task-list">
              <div v-for="t in tasks" :key="t.task_id" class="task-row">
                <span class="task-status" :class="t.status">{{ statusText(t.status) }}</span>
                <div class="task-main">
                  <p class="task-line">
                    <b>{{ t.agent_name || t.tool_name }}</b>
                    <span class="task-dev">{{ t.device_id || '未知设备' }}</span>
                    <span class="task-time">{{ fmtTime(t.created_at) }}</span>
                  </p>
                  <!-- 执行中：把 Agent 当前阶段写出来（写代码/校验修复/安装），
                       别再让用户对着一个"执行中"猜它在干什么 -->
                  <p v-if="t.status === 'running'" class="task-phase">
                    <span class="phase-dot"></span>
                    <span class="phase-text">{{ t.phase || '正在执行' }}</span>
                    <span class="phase-elapsed">已用时 {{ elapsedText(t) }}</span>
                  </p>
                  <p v-else class="task-sum" :title="t.summary">
                    <span class="phase-text">{{ t.summary || '（无结果描述）' }}</span>
                    <span class="phase-elapsed">共 {{ elapsedText(t) }}</span>
                  </p>
                </div>
              </div>
            </div>
            <p v-else class="task-empty">还没有后台任务记录。对设备说「做个猜数字游戏」试试～</p>
          </div>
        </div>
      </div>
    </transition>
    </Teleport>

    <!-- 新建/编辑弹窗（Teleport 到 body：跳出 .stage 层叠上下文，否则 z-index 被
         stage 的 z-index:1 困住，会被 sticky 导航条 z-index:100 盖住） -->
    <Teleport to="body">
    <transition name="pop">
      <div v-if="editorOpen" class="detail-mask" @click.self="editorOpen = false">
        <div class="editor-panel glass">
          <button class="detail-close" @click="editorOpen = false">
            <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round">
              <line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/>
            </svg>
          </button>

          <div class="editor-header">
            <div class="detail-icon">
              <span v-if="form.icon_char">{{ form.icon_char }}</span>
              <svg v-else width="26" height="26" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="8" width="16" height="12" rx="2"/><path d="M12 8V4"/><circle cx="12" cy="3" r="1"/><path d="M9 16h.01M15 16h.01"/></svg>
            </div>
            <div>
              <h3 class="detail-name">{{ form.id ? '编辑 Agent' : '新建 Agent' }}</h3>
              <p class="editor-sub">改动立即生效，无需重启服务端</p>
            </div>
          </div>

          <div class="form-row">
            <span class="field-label">名称 <b>*</b></span>
            <input v-model="form.name" class="input" placeholder="如：解谜游戏 Agent（派发屏显与完成播报用）" />
          </div>

          <div class="form-row">
            <span class="field-label">引擎</span>
            <div class="type-seg">
              <button type="button" class="seg-btn" :class="{ active: form.engine === 'make_app' }"
                @click="form.engine = 'make_app'">生成应用</button>
              <button type="button" class="seg-btn" :class="{ active: form.engine === 'picture_book' }"
                @click="form.engine = 'picture_book'">绘本</button>
              <button type="button" class="seg-btn" :class="{ active: form.engine === 'general' }"
                @click="form.engine = 'general'">通用 Agent</button>
            </div>
            <span class="field-hint inline">{{ form.engine === 'general' ? '带工具箱自主干活：模型自己决定调哪个工具、调几次' : form.engine === 'picture_book' ? '独立绘本管线：现场编故事、逐页画插画、边播边念，不装桌面应用' : '现场写 Lua 应用装到桌面（固定管线，更快更稳）' }}</span>
          </div>

          <div v-if="form.engine === 'general'" class="form-row">
            <span class="field-label">工具箱</span>
            <div class="toolbox-summary">
              <div class="picked-chips">
                <span v-for="t in selectedToolObjs" :key="t.name" class="tool-chip on" :title="t.desc">
                  <b>{{ t.name }}</b><i>{{ t.desc }}</i>
                  <em class="chip-x" title="移除" @click="toggleTool(t.name)">×</em>
                </span>
                <span v-if="!form.tools.length" class="picked-empty">还没选工具，点右侧「选择工具」挑一批</span>
              </div>
              <button type="button" class="btn-sm btn-mint" @click="openToolPicker">选择工具</button>
            </div>
            <span class="field-hint inline">已选 {{ form.tools.length }} 个工具，Agent 只能调用勾选的工具。<b>收编</b>工具（http/Lua/SD 卡/技能/留言板）勾选后会从设备 AI 的菜单撤下，由该 Agent 专职调用；本 Agent 停用后自动回到直调</span>
          </div>

          <div class="form-row">
            <span class="field-label">能力描述 <b>*</b></span>
            <textarea v-model="form.description" class="input code-area" rows="8"
              placeholder="什么需求该派给它，设备端 AI 靠这句话决定派给谁。如：用户想玩文字解谜、成语接龙类游戏时派给我"></textarea>
          </div>

          <div class="form-row">
            <span class="field-label">专属人设</span>
            <textarea v-model="form.prompt" class="input code-area" rows="6"
              :placeholder="form.engine === 'general'
                ? '可选。任务执行时并入系统提示词。如：你是生活助理，做事稳妥，结果讲重点'
                : '可选。生成内容时并入系统提示词。如：你擅长写文字冒险类游戏，界面简洁、按键操作流畅'"></textarea>
            <span v-if="form.engine !== 'general'" class="field-hint inline">留空则用通用人设。生成应用型后台会<b>自动附带</b>：① ESP32-S3 Lua 开发专家骨架（只输出代码）② 设备写法指南（三个按键 A/B/长按、屏幕 240x240、23 个内置模块、看门狗规则）③ 语法校验+自动修复循环——你的专属人设会追加在这些之后，写专长偏好即可，不用重复设备参数</span>
            <span v-else class="field-hint inline">留空则用通用人设</span>
          </div>

          <div class="form-row inline-row">
            <div class="inline-field">
              <span class="field-label">图标单字</span>
              <input v-model="form.icon_char" class="input narrow" maxlength="1" placeholder="如：谜" />
            </div>
            <div class="inline-field">
              <span class="field-label">状态</span>
              <select v-model="form.enabled" class="input narrow">
                <option :value="true">启用</option>
                <option :value="false">停用</option>
              </select>
            </div>
          </div>

          <div class="editor-actions">
            <button class="btn-ghost" @click="editorOpen = false">取消</button>
            <button class="btn-mint" :disabled="saving || !form.name.trim() || !form.description.trim()" @click="saveAgent">
              {{ saving ? '保存中…' : '保存' }}
            </button>
          </div>
        </div>
      </div>
    </transition>
    </Teleport>

    <!-- 工具箱选择弹窗（叠在编辑弹窗之上，全量工具一目了然） -->
    <Teleport to="body">
    <transition name="pop">
      <div v-if="toolPickerOpen" class="detail-mask picker-mask" @click.self="toolPickerOpen = false">
        <div class="picker-panel glass">
          <button class="detail-close" @click="toolPickerOpen = false">
            <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round">
              <line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/>
            </svg>
          </button>
          <div class="picker-header">
            <h3 class="detail-name">选择工具箱</h3>
            <input v-model="toolSearch" class="input picker-search"
              placeholder="搜工具名或功能，如：天气 / 闹钟 / http / 留言" />
          </div>
          <div class="picker-body">
            <div v-for="(ts, g) in filteredGroups" :key="g" class="tool-group">
              <div class="tool-group-name">{{ g }}<i v-if="ts.some(t => t.consolidated)" class="cons-tag">收编</i></div>
              <div class="tool-grid">
                <button v-for="t in ts" :key="t.name" type="button"
                  class="tool-card" :class="{ on: form.tools.includes(t.name), cons: t.consolidated }"
                  :title="t.consolidated ? t.desc + '（收编工具：勾选后将从一线菜单撤下，由本 Agent 后台调用）' : t.desc"
                  @click="toggleTool(t.name)">
                  <b>{{ t.name }}</b>
                  <i>{{ t.desc }}{{ t.consolidated ? ' · 收编' : '' }}</i>
                </button>
              </div>
            </div>
            <div v-if="!Object.keys(filteredGroups).length" class="picked-empty">没有匹配的工具</div>
          </div>
          <div class="editor-actions picker-actions">
            <span class="picker-count">已选 {{ form.tools.length }} 个工具</span>
            <button class="btn-ghost" v-if="form.tools.length" @click="form.tools = []">清空</button>
            <button class="btn-mint" @click="toolPickerOpen = false">完成</button>
          </div>
        </div>
      </div>
    </transition>
    </Teleport>

    <!-- 删除确认 -->
    <Teleport to="body">
    <transition name="pop">
      <div v-if="confirmDel" class="detail-mask" @click.self="confirmDel = null">
        <div class="confirm-panel glass">
          <div class="confirm-icon">
            <svg width="40" height="40" viewBox="0 0 24 24" fill="none" stroke="var(--danger)" stroke-width="1.5" stroke-linecap="round">
              <circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="13"/><line x1="12" y1="16" x2="12.01" y2="16"/>
            </svg>
          </div>
          <h3 class="confirm-title">确认删除「{{ confirmDel.name }}」？</h3>
          <p class="confirm-desc">删除后设备端不再派发任务给它。内置 Agent 可随时用「恢复内置」补回。</p>
          <div class="confirm-actions">
            <button class="btn-cancel" @click="confirmDel = null">取消</button>
            <button class="btn-danger" @click="doDelete(confirmDel)">确认删除</button>
          </div>
        </div>
      </div>
    </transition>
    </Teleport>

    <!-- 设备选择弹窗（启用 Agent 时安装依赖插件到目标设备） -->
    <DevicePicker
      v-model:open="devicePickerOpen"
      :devices="props.devices"
      :loading="pickerLoading"
      title="选择启用设备"
      :subtitle="`启用「${pickerAgent?.name || ''}」时，将自动把依赖插件安装到所选设备（可多选）`"
      confirm-text="确认启用"
      @confirm="onDeviceConfirm"
    />
  </div>
</template>

<script setup>
import { ref, computed, onMounted, onUnmounted } from 'vue'
import { api } from '../api'
import DevicePicker from '../components/DevicePicker.vue'

const props = defineProps({
  devices: { type: Array, default: () => [] },
})

const emit = defineEmits(['toast'])

const agentList = ref([])
const loading = ref(false)
const editorOpen = ref(false)
const saving = ref(false)
const confirmDel = ref(null)
const form = ref(defaultForm())

// ===== 设备选择弹窗（启用 Agent 时安装依赖插件） =====
const devicePickerOpen = ref(false)
const pickerAgent = ref(null)
const pickerLoading = ref(false)

function openDevicePicker(agent) {
  pickerAgent.value = agent
  devicePickerOpen.value = true
}

async function onDeviceConfirm(deviceIds) {
  const agent = pickerAgent.value
  if (!agent) { devicePickerOpen.value = false; return }
  devicePickerOpen.value = false
  pickerLoading.value = true
  await toggleAgent(agent, deviceIds)
  pickerLoading.value = false
  pickerAgent.value = null
}

/** 点击启用/停用按钮：启用时弹出设备选择器，停用直接执行 */
function onToggleClick(a) {
  if (a.enabled) {
    // 停用：直接执行
    toggleAgent(a)
  } else {
    // 启用：弹出设备选择器（自动安装依赖插件）
    openDevicePicker(a)
  }
}

// 工具箱目录（通用 Agent 可勾选的工具白名单，按插件分组）
const catalog = ref([])
const catalogByGroup = computed(() => {
  const m = {}
  for (const t of catalog.value) (m[t.group] ||= []).push(t)
  return m
})
const catalogGroups = computed(() => Object.keys(catalogByGroup.value))

// 该组里是否含有收编工具（组名旁显示"收编"标记）
function groupHasConsolidated(g) {
  return (catalogByGroup.value[g] || []).some(t => t.consolidated)
}

// ===== 工具箱选择弹窗 =====
const toolPickerOpen = ref(false)
const toolSearch = ref('')

// 搜索过滤后的分组（匹配工具名或描述）
const filteredGroups = computed(() => {
  const q = toolSearch.value.trim().toLowerCase()
  const groups = {}
  for (const t of catalog.value) {
    // 分组名也参与匹配：搜「设备」「音乐」这类词时，整组工具应该一起出现
    if (q && !(t.name.toLowerCase().includes(q)
      || (t.desc || '').toLowerCase().includes(q)
      || (t.group || '').toLowerCase().includes(q))) continue
    ;(groups[t.group] ||= []).push(t)
  }
  return groups
})

// 编辑弹窗里摘要展示的已选工具（对象形式，带 desc）
const selectedToolObjs = computed(() =>
  catalog.value.filter(t => form.value.tools.includes(t.name)))

function openToolPicker() {
  toolSearch.value = ''
  toolPickerOpen.value = true
}

function defaultForm() {
  return { id: '', name: '', description: '', prompt: '', icon_char: '', enabled: true, engine: 'make_app', tools: [] }
}

function body(res) { return res?.data || res }

async function loadAgents() {
  loading.value = true
  try {
    const res = body(await api.agents())
    if (res && res.code === 0) agentList.value = res.data || []
  } catch { /* 静默 */ }
  loading.value = false
}

async function loadCatalog() {
  if (catalog.value.length) return
  try {
    const res = body(await api.agentsCatalog())
    if (res && res.code === 0) catalog.value = res.data?.tools || []
  } catch { /* 静默 */ }
}

// ===== 最近任务（按钮 + 弹窗，进行中每 3 秒自动刷新 + 本地每秒计时）=====
const tasks = ref([])
const tasksLoading = ref(false)
const tasksOpen = ref(false)
const tasksError = ref('')
const nowTs = ref(Math.floor(Date.now() / 1000))
let tasksTimer = null
let clockTimer = null

const runningCount = computed(() => tasks.value.filter(t => t.status === 'running').length)

async function loadTasks() {
  tasksLoading.value = true
  try {
    const res = body(await api.agentTasks())
    if (res && res.code === 0) {
      tasks.value = res.data || []
      tasksError.value = ''
    } else {
      tasksError.value = res?.message || '任务列表加载失败'
    }
  } catch (e) {
    // 以前这里静默吞错：token 过期/非管理员时面板会永远停在旧数据（"已完成还显示执行中"）
    tasksError.value = '刷新失败：' + (e?.message || '请检查登录状态或管理员权限')
  }
  tasksLoading.value = false
}

function elapsedText(t) {
  const end = t.status === 'running' ? nowTs.value : (t.finished_at || nowTs.value)
  const start = t.created_at || end
  const sec = Math.max(0, Math.round(end - start))
  if (sec < 60) return `${sec} 秒`
  const m = Math.floor(sec / 60)
  return `${m} 分 ${String(sec % 60).padStart(2, '0')} 秒`
}

function openTasks() {
  tasksOpen.value = true
  loadTasks()
  tasksError.value = ''
  clearInterval(tasksTimer)
  clearInterval(clockTimer)
  tasksTimer = setInterval(loadTasks, 3000)
  clockTimer = setInterval(() => { nowTs.value = Math.floor(Date.now() / 1000) }, 1000)
}

function closeTasks() {
  tasksOpen.value = false
  clearInterval(tasksTimer)
  clearInterval(clockTimer)
  tasksTimer = null
  clockTimer = null
}

function statusText(s) {
  return s === 'done' ? '已完成' : s === 'failed' ? '失败' : '执行中'
}

function fmtTime(ts) {
  if (!ts) return ''
  const d = new Date(ts * 1000)
  const p = (n) => String(n).padStart(2, '0')
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`
}

function toggleTool(name) {
  const i = form.value.tools.indexOf(name)
  if (i >= 0) form.value.tools.splice(i, 1)
  else form.value.tools.push(name)
}

onMounted(() => { loadAgents(); loadCatalog(); loadTasks() })
onUnmounted(() => { clearInterval(tasksTimer); clearInterval(clockTimer) })

function openEditor(a = null) {
  form.value = a
    ? {
        id: a.id, name: a.name, description: a.description, prompt: a.prompt || '',
        icon_char: a.icon_char || '', enabled: !!a.enabled,
        engine: a.engine || 'make_app', tools: [...(a.tools || [])],
      }
    : defaultForm()
  editorOpen.value = true
}

async function saveAgent() {
  const f = form.value
  if (!f.name.trim()) { emit('toast', '请输入 Agent 名称'); return }
  if (!f.description.trim()) { emit('toast', '请输入能力描述（设备端 AI 靠它决定派给谁）'); return }
  if (f.engine === 'general' && !f.tools.length) { emit('toast', '通用 Agent 至少勾选一个工具'); return }
  saving.value = true
  try {
    const payload = {
      name: f.name.trim(), description: f.description.trim(), prompt: f.prompt.trim(),
      icon_char: f.icon_char.trim(), enabled: !!f.enabled,
      engine: f.engine, tools: f.tools,
    }
    const res = f.id ? body(await api.updateAgent(f.id, payload)) : body(await api.createAgent(payload))
    if (res && res.code === 0) {
      emit('toast', f.id ? 'Agent 已更新，立即生效' : 'Agent 已创建，立即生效')
      editorOpen.value = false
      await loadAgents()
    } else {
      emit('toast', (res && res.message) || '保存失败')
    }
  } catch (e) {
    emit('toast', '保存失败: ' + (e.message || e))
  }
  saving.value = false
}

async function toggleAgent(a, deviceIds = null) {
  try {
    const payload = {
      name: a.name, description: a.description, prompt: a.prompt || '', icon_char: a.icon_char || '',
      enabled: !a.enabled, engine: a.engine || 'make_app', tools: a.tools || [],
    }
    // 启用 Agent 且传入了 device_ids 时，后端会自动安装依赖插件到所选设备
    const res = deviceIds
      ? body(await api.updateAgent(a.id, payload, deviceIds))
      : body(await api.updateAgent(a.id, payload))
    if (res && res.code === 0) {
      a.enabled = !a.enabled
      if (deviceIds && a.enabled) {
        emit('toast', `已启用，依赖插件已安装到 ${deviceIds.length} 台设备`)
      } else {
        emit('toast', a.enabled ? '已启用，立即生效' : '已停用，下一轮会话生效')
      }
    } else {
      emit('toast', (res && res.message) || '操作失败')
    }
  } catch (e) {
    emit('toast', '操作失败: ' + (e.message || e))
  }
}

function removeAgent(a) {
  confirmDel.value = a
}

async function doDelete(a) {
  confirmDel.value = null
  try {
    const res = body(await api.deleteAgent(a.id))
    if (res && res.code === 0) {
      emit('toast', '已删除')
      await loadAgents()
    } else {
      emit('toast', (res && res.message) || '删除失败')
    }
  } catch (e) {
    emit('toast', '删除失败: ' + (e.message || e))
  }
}

async function resetAgents() {
  try {
    const res = body(await api.resetAgents())
    if (res && res.code === 0) {
      const added = res.data?.added || []
      emit('toast', added.length ? `已恢复: ${added.join('、')}` : '内置 Agent 都在，无需恢复')
      await loadAgents()
    } else {
      emit('toast', (res && res.message) || '恢复失败')
    }
  } catch (e) {
    emit('toast', '恢复失败: ' + (e.message || e))
  }
}
</script>

<style scoped>
.agent-view { padding: 28px 0 56px; display: flex; flex-direction: column; gap: 16px; }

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
.hero-actions {
  position: absolute; top: 62px; right: 28px; z-index: 2;
  display: flex; gap: 8px;
}

/* ===== 商店风格网格 ===== */
.agent-grid {
  display: grid; grid-template-columns: repeat(auto-fill, minmax(300px, 1fr));
  gap: 14px;
}
.agent-card {
  display: flex; flex-direction: column; padding: 20px;
  transition: all 0.3s var(--ease);
}
.agent-card:hover {
  box-shadow: var(--shadow-hover), var(--glass-hi);
  transform: translateY(-4px); border-color: var(--mint-border);
}
.agent-card.disabled { opacity: 0.72; }
.card-header { display: flex; gap: 12px; margin-bottom: 12px; }
.card-icon {
  width: 48px; height: 48px; border-radius: var(--radius-md);
  display: flex; align-items: center; justify-content: center;
  font-size: 20px; font-weight: 700; color: var(--mint);
  background: var(--mint-soft); border: 1px solid var(--mint-border);
  flex-shrink: 0; overflow: hidden; transition: all 0.3s var(--ease);
}
.agent-card:hover .card-icon {
  background: var(--grad-mint); color: #fff; border-color: transparent;
  transform: scale(1.06);
}
.card-info { flex: 1; min-width: 0; }
.title-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.card-name { font-size: 16px; font-weight: 700; margin: 0; }
.badge { font-size: 10px; padding: 2px 8px; border-radius: 999px; font-weight: 600; }
.badge.builtin { background: rgba(14, 165, 233, 0.12); color: #0284c7; border: 1px solid rgba(14, 165, 233, 0.3); }
.badge.off { background: var(--glass-bg-strong); color: var(--text-sub); border: 1px solid var(--glass-border); }
.card-desc {
  font-size: 13px; color: var(--text-sub); margin: 4px 0 0 0;
  display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical;
  overflow: hidden; line-height: 1.5;
}
.meta-row {
  display: flex; align-items: center; gap: 6px;
  font-size: 12px; color: var(--text-dim); margin-bottom: 10px;
}
.meta-item.mint { color: var(--mint-deep); }
.meta-sep { color: var(--glass-border-soft); }
.action-row {
  display: flex; gap: 8px; justify-content: flex-end;
  margin-top: auto; padding-top: 10px;
  border-top: 1px solid var(--glass-border-soft);
}
.row-btn {
  padding: 3px 10px; border-radius: var(--radius-sm); font-size: 12px; font-weight: 600;
  border: 1px solid var(--mint-border); background: var(--mint-soft);
  color: var(--mint-deep); cursor: pointer; transition: all 0.2s var(--ease);
}
.row-btn:hover { filter: brightness(1.05); }
.row-btn.danger { border-color: var(--danger-border); background: var(--danger-soft); color: var(--danger); }
.row-btn.danger:hover { background: var(--danger); color: #fff; }

/* ===== 最近任务弹窗 ===== */
.tasks-panel {
  width: min(720px, 94vw); max-height: 82vh;
  display: flex; flex-direction: column;
  padding: 26px 28px 20px; border-radius: var(--radius-xl);
  box-shadow: var(--shadow-hover), var(--glass-hi); position: relative;
}
.tasks-scroll { flex: 1; min-height: 0; overflow-y: auto; margin-top: 14px; }
.run-badge {
  display: inline-flex; align-items: center; justify-content: center;
  min-width: 16px; height: 16px; padding: 0 5px; margin-left: 6px;
  border-radius: 999px; font-size: 10px; font-weight: 700;
  background: var(--grad-mint); color: #fff;
}
.task-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; padding-right: 36px; }
.task-sub { margin: 4px 0 0; font-size: 12px; color: var(--text-dim); line-height: 1.5; }
.task-list { margin-top: 12px; display: flex; flex-direction: column; gap: 8px; }
.task-row {
  display: flex; align-items: flex-start; gap: 10px;
  padding: 9px 12px; border-radius: var(--radius-md);
  background: var(--glass-bg-strong); border: 1px solid var(--glass-border-soft);
}
.task-status {
  flex-shrink: 0; font-size: 11px; font-weight: 700;
  padding: 2px 8px; border-radius: 999px;
  background: var(--mint-soft); color: var(--mint-deep); border: 1px solid var(--mint-border);
}
.task-status.failed { background: var(--danger-soft); color: var(--danger); border-color: var(--danger-border); }
.task-status.running { background: rgba(14, 165, 233, 0.12); color: #0284c7; border-color: rgba(14, 165, 233, 0.3); }
.task-main { flex: 1; min-width: 0; }
.task-line { margin: 0; display: flex; align-items: baseline; gap: 8px; flex-wrap: wrap; font-size: 13px; }
.task-dev { font-size: 11px; color: var(--text-dim); }
.task-time { font-size: 11px; color: var(--text-dim); margin-left: auto; }
.task-sum {
  margin: 3px 0 0; font-size: 12px; color: var(--text-sub);
  display: flex; align-items: baseline; gap: 8px; min-width: 0;
}
.task-sum .phase-text {
  flex: 1; min-width: 0; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}
/* 执行中阶段行：小旋点 + 当前步骤 + 已用时 */
.task-phase {
  margin: 4px 0 0; display: flex; align-items: center; gap: 7px;
  font-size: 12px; color: #0284c7;
}
.task-phase .phase-text {
  flex: 1; min-width: 0;
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}
.phase-dot {
  flex-shrink: 0; width: 7px; height: 7px; border-radius: 50%;
  background: #0284c7; animation: phasePulse 1.2s ease-in-out infinite;
}
.phase-elapsed {
  flex-shrink: 0; margin-left: auto; font-size: 11px; color: var(--text-dim);
  font-variant-numeric: tabular-nums;
}
@keyframes phasePulse {
  0%, 100% { opacity: 1; transform: scale(1); }
  50% { opacity: 0.35; transform: scale(0.75); }
}
@media (prefers-reduced-motion: reduce) {
  .phase-dot { animation: none; opacity: 0.8; }
}
.task-error {
  margin: 8px 0 0; font-size: 12px; color: #d33;
  padding: 6px 10px; border-radius: 8px; background: rgba(220, 38, 38, 0.08);
}
.task-empty { margin: 14px 0 2px; font-size: 13px; color: var(--text-dim); }

/* ===== 空状态 ===== */
.empty-state { text-align: center; padding: 46px 20px; }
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

/* ===== 编辑弹窗 ===== */
.detail-mask {
  position: fixed; inset: 0; z-index: 220;
  display: flex; align-items: center; justify-content: center;
  background: rgba(15, 23, 42, 0.45); backdrop-filter: blur(12px) saturate(140%);
  -webkit-backdrop-filter: blur(12px) saturate(140%);
}
.editor-panel {
  width: min(780px, 94vw); max-height: 90vh; overflow-y: auto;
  padding: min(32px, 5vw); border-radius: var(--radius-xl);
  box-shadow: var(--shadow-hover), var(--glass-hi); position: relative;
}

/* 工具箱选择弹窗（叠在编辑弹窗之上） */
.picker-mask { z-index: 300; }
.picker-panel {
  width: min(920px, 94vw); max-height: 86vh;
  display: flex; flex-direction: column;
  padding: 28px 30px 22px; border-radius: var(--radius-xl);
  box-shadow: var(--shadow-hover), var(--glass-hi); position: relative;
}
.picker-header { display: flex; align-items: center; gap: 16px; margin-bottom: 16px; }
.picker-search { max-width: 360px; }
.picker-body {
  flex: 1; min-height: 0; overflow-y: auto;
  padding: 16px 18px; border: 1px solid var(--glass-border);
  border-radius: var(--radius-sm); background: var(--glass-bg-strong);
  display: flex; flex-direction: column; gap: 14px;
}
.picker-body .tool-grid {
  display: grid; grid-template-columns: repeat(auto-fill, minmax(210px, 1fr)); gap: 8px;
}
.tool-card {
  text-align: left; cursor: pointer; border-radius: 10px;
  border: 1px solid var(--glass-border); background: rgba(255, 255, 255, 0.55);
  padding: 8px 12px; transition: all 0.2s var(--ease); line-height: 1.4;
}
.tool-card b { display: block; font-size: 12.5px; font-weight: 600; color: var(--text-sub); font-family: ui-monospace, Menlo, Consolas, monospace; }
.tool-card i {
  display: block; font-style: normal; font-size: 11px; color: var(--text-dim);
  margin-top: 3px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}
.tool-card:hover { border-color: var(--mint-border); background: var(--mint-softer); transform: translateY(-1px); }
.tool-card.on { border-color: var(--mint-border); background: var(--mint-soft); box-shadow: 0 0 0 2px var(--mint-soft); }
.tool-card.on b { color: var(--mint-deep); }
.tool-card.on i { color: var(--mint-deep); opacity: 0.75; }
.tool-card.cons { border-style: dashed; }
.picker-actions { border-top: 1px solid var(--glass-border-soft); padding-top: 14px; margin-top: 14px; }
.picker-count { flex: 1; text-align: left; font-size: 13px; color: var(--text-dim); }

/* 编辑弹窗里的工具箱摘要行 */
.toolbox-summary {
  flex: 1; min-width: 240px;
  border: 1px solid var(--glass-border); border-radius: var(--radius-sm);
  background: var(--glass-bg-strong); padding: 10px 12px;
  display: flex; align-items: flex-start; gap: 12px;
}
.picked-chips { flex: 1; display: flex; flex-wrap: wrap; gap: 6px; min-height: 28px; align-items: flex-start; }
.picked-chips .tool-chip { align-items: center; }
.chip-x {
  font-style: normal; width: 16px; height: 16px; line-height: 14px; text-align: center;
  border-radius: 50%; background: rgba(0, 0, 0, 0.08); color: var(--text-sub);
  font-size: 12px; cursor: pointer; flex-shrink: 0;
}
.chip-x:hover { background: var(--danger-soft); color: var(--danger); }
.picked-empty { font-size: 12px; color: var(--text-dim); line-height: 28px; }
.detail-close {
  position: absolute; top: 16px; right: 16px;
  width: 32px; height: 32px; border-radius: 50%; border: none;
  background: var(--glass-bg-strong); color: var(--text-sub); cursor: pointer;
  display: flex; align-items: center; justify-content: center;
  backdrop-filter: var(--glass-blur-sm); transition: all 0.2s var(--ease);
}
.detail-close:hover { background: var(--danger-soft); color: var(--danger); }
.editor-header { display: flex; gap: 16px; margin-bottom: 22px; }
.detail-icon {
  width: 56px; height: 56px; border-radius: var(--radius-md);
  display: flex; align-items: center; justify-content: center;
  font-size: 24px; font-weight: 700; color: var(--mint);
  background: var(--mint-soft); border: 1px solid var(--mint-border); flex-shrink: 0; overflow: hidden;
}
.detail-name { font-size: 20px; font-weight: 700; margin: 0; }
.editor-sub { font-size: 12px; color: var(--text-dim); margin: 4px 0 0 0; }

.form-row { display: flex; align-items: flex-start; gap: 12px; flex-wrap: wrap; margin-bottom: 16px; }
.field-label { width: 76px; line-height: 38px; font-size: 13px; font-weight: 600; color: var(--text-sub); flex-shrink: 0; }
.field-label b { color: var(--danger); }
.field-hint.inline { flex-basis: 100%; padding-left: 88px; }

/* 类型选择 */
.type-seg { display: inline-flex; gap: 0; border: 1px solid var(--glass-border); border-radius: var(--radius-sm); overflow: hidden; }
.seg-btn {
  padding: 8px 18px; border: none; background: var(--glass-bg-strong);
  font-size: 13px; font-weight: 600; color: var(--text-sub); cursor: pointer;
  transition: all 0.2s var(--ease);
}
.seg-btn + .seg-btn { border-left: 1px solid var(--glass-border); }
.seg-btn.active { background: var(--grad-mint); color: #fff; box-shadow: var(--shadow-mint); }

/* 工具箱选择器 */
.toolbox {
  flex: 1; min-width: 240px; max-height: 260px; overflow-y: auto;
  padding: 10px 12px; border: 1px solid var(--glass-border);
  border-radius: var(--radius-sm); background: var(--glass-bg-strong);
  display: flex; flex-direction: column; gap: 10px;
}
.tool-group-name { font-size: 11px; font-weight: 700; color: var(--text-dim); letter-spacing: 1px; display: flex; align-items: center; gap: 6px; }
.cons-tag { font-style: normal; font-size: 9px; font-weight: 600; padding: 1px 6px; border-radius: 999px; background: var(--mint-soft); color: var(--mint-deep); letter-spacing: 0; }
.tool-chip.cons { border-style: dashed; }
.tool-chips { display: flex; flex-wrap: wrap; gap: 6px; }
.tool-chip {
  display: inline-flex; align-items: baseline; gap: 6px;
  padding: 4px 10px; border-radius: 999px; cursor: pointer;
  border: 1px solid var(--glass-border); background: rgba(255, 255, 255, 0.55);
  transition: all 0.2s var(--ease);
}
.tool-chip b { font-size: 12px; font-weight: 600; color: var(--text-sub); }
.tool-chip i { font-style: normal; font-size: 10px; color: var(--text-dim); }
.tool-chip:hover { border-color: var(--mint-border); background: var(--mint-softer); }
.tool-chip.on { border-color: var(--mint-border); background: var(--mint-soft); }
.tool-chip.on b { color: var(--mint-deep); }
.tool-chip.on i { color: var(--mint-deep); opacity: 0.75; }
.inline-row { gap: 20px; }
.inline-field { flex: 1; display: flex; align-items: center; gap: 12px; min-width: 200px; }
.inline-field .field-label { width: auto; }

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
.input.narrow { flex: 1; }
.code-area { font-size: 13px; line-height: 1.7; resize: vertical; }
.field-hint { font-size: 12px; color: var(--text-dim); line-height: 1.7; flex-basis: 100%; padding-left: 88px; }

.editor-actions { display: flex; justify-content: flex-end; gap: 12px; margin-top: 6px; }
.btn-mint {
  padding: 9px 20px;
  border-radius: var(--radius-sm);
  border: none;
  background: var(--grad-mint);
  color: #fff;
  font-size: 13px; font-weight: 600;
  cursor: pointer;
  box-shadow: var(--shadow-mint);
  transition: all 0.2s var(--ease);
}
.btn-mint:hover { filter: brightness(1.08); transform: translateY(-1px); }
.btn-mint:disabled { opacity: 0.4; cursor: not-allowed; }
.btn-ghost {
  padding: 9px 20px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--glass-border);
  background: rgba(255, 255, 255, 0.6);
  color: var(--text-sub);
  font-size: 13px; font-weight: 600;
  cursor: pointer;
  transition: all 0.2s var(--ease);
}
.btn-ghost:hover { border-color: var(--mint-border); background: var(--mint-softer); }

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
.btn-sm.btn-mint { background: var(--grad-mint); color: #fff; border: none; box-shadow: var(--shadow-mint); }
.btn-sm.btn-mint:hover { filter: brightness(1.08); transform: translateY(-1px); }
.btn-sm.btn-ghost { background: rgba(255, 255, 255, 0.6); color: var(--text-sub); }

/* ===== 删除确认 ===== */
.confirm-panel {
  width: min(360px, 88vw); padding: 32px 28px 24px; border-radius: 16px;
  text-align: center;
  background: var(--grad-panel);
}
.confirm-icon { margin-bottom: 16px; }
.confirm-title { font-size: 16px; font-weight: 600; margin: 0 0 8px; }
.confirm-desc { font-size: 13px; color: var(--text-secondary); margin: 0 0 24px; line-height: 1.5; }
.confirm-actions { display: flex; gap: 12px; justify-content: center; }
.confirm-actions button {
  min-width: 100px; padding: 8px 20px; border-radius: 8px;
  font-size: 14px; cursor: pointer; transition: all .2s;
}
.btn-cancel { background: rgba(255,255,255,0.6); color: var(--text-sub); border: 1px solid var(--glass-border); }
.btn-cancel:hover { border-color: var(--mint-border); background: var(--mint-softer); color: var(--mint-deep); }
.btn-danger { background: var(--danger); color: #fff; border: none; }
.btn-danger:hover { opacity: .85; }

.pop-enter-active, .pop-leave-active { transition: all 0.3s var(--ease); }
.pop-enter-from, .pop-leave-to { opacity: 0; transform: scale(0.95) translateY(10px); }

@media (max-width: 720px) {
  .agent-view { padding: 16px 0 40px; }
  .hero-bar { padding: 22px 20px 18px; }
  .watermark { font-size: 72px; }
  .hero-badge { position: static; margin-top: 12px; }
  .hero-actions { position: static; margin-top: 10px; justify-content: flex-end; }
  .agent-grid { grid-template-columns: 1fr; }
  .field-label { width: 100%; line-height: 1.5; }
  .field-hint { padding-left: 0; }
  .picker-panel { padding: 20px 16px 16px; }
  .picker-header { flex-direction: column; align-items: stretch; gap: 10px; }
  .picker-search { max-width: none; }
  .toolbox-summary { flex-direction: column; }
}
</style>
