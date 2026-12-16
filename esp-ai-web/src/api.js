// ============ API 封装（复用小明同学服务端全部接口） ============
import { ref } from 'vue'

const BASE = ''

let _token = localStorage.getItem('espai_token') || ''
let _user = JSON.parse(localStorage.getItem('espai_user') || 'null')
// 响应式版本号：登录/登出/刷新用户信息后自增，让依赖 getToken/getUser/isLoggedIn
// 的 computed（如 App.vue 的 isAdmin、NavBar/ProfileView 的 loggedIn）重新求值。
// 普通变量不被 Vue 追踪，否则登录页内首次求值后 isAdmin 会永久缓存为 false，
// 管理员登录后看不到 Agent 菜单，必须手动刷新整页才恢复。
const _authVersion = ref(0)

export function getToken() { _authVersion.value; return _token }
export function getUser() { _authVersion.value; return _user }

export function setAuth(token, user) {
  _token = token || ''
  _user = user || null
  if (token) localStorage.setItem('espai_token', token); else localStorage.removeItem('espai_token')
  if (user) localStorage.setItem('espai_user', JSON.stringify(user)); else localStorage.removeItem('espai_user')
  _authVersion.value++
}

export function isLoggedIn() { _authVersion.value; return !!_token }

export async function request(path, method = 'GET', body = null) {  const headers = { 'Content-Type': 'application/json' }
  if (_token) headers['Authorization'] = 'Bearer ' + _token
  try {
    const res = await fetch(BASE + path, {
      method,
      headers,
      body: body ? JSON.stringify(body) : null,
    })
    let data = null
    try { data = await res.json() } catch { data = null }
    if (res.status === 401) setAuth('', null)
    return { status: res.status, data }
  } catch (err) {
    console.error('[API] request 失败:', path, err)
    return { status: 0, data: null, error: String(err) }
  }
}

// multipart 上传：不能带 Content-Type，浏览器要自己加 boundary
export async function uploadFile(path, file, field = 'file') {
  const headers = {}
  if (_token) headers['Authorization'] = 'Bearer ' + _token
  try {
    const fd = new FormData()
    fd.append(field, file)
    const res = await fetch(BASE + path, { method: 'POST', headers, body: fd })
    let data = null
    try { data = await res.json() } catch { data = null }
    if (res.status === 401) setAuth('', null)
    return { status: res.status, data }
  } catch (err) {
    console.error('[API] upload 失败:', path, err)
    return { status: 0, data: null, error: String(err) }
  }
}

export const api = {
  // 认证
  login: (email, password) => request('/api/v1/auth/login', 'POST', { email, password }),
  register: (email, password, nickname) => request('/api/v1/auth/register', 'POST', { email, password, nickname }),
  me: () => request('/api/v1/user/me'),
  // 设备
  devices: () => request('/api/v1/devices'),
  deviceDetail: (id) => request('/api/v1/devices/' + encodeURIComponent(id)),
  deviceWakeup: (id) => request('/api/v1/devices/' + encodeURIComponent(id) + '/wakeup', 'POST'),
  deviceSpeak: (id, text) => request('/api/v1/devices/' + encodeURIComponent(id) + '/speak', 'POST', { text }),
  deviceStop: (id) => request('/api/v1/devices/' + encodeURIComponent(id) + '/stop', 'POST'),
  deviceHistory: (id) => request('/api/v1/devices/' + encodeURIComponent(id) + '/history'),
  deviceUnbind: (id) => request('/api/v1/devices/' + encodeURIComponent(id) + '/unbind', 'POST'),
  // 语音对讲好友（按设备 MAC 维护）
  intercomFriends: (deviceId) =>
    request('/api/v1/intercom/friends?device_id=' + encodeURIComponent(deviceId)),
  intercomCandidates: (deviceId) =>
    request('/api/v1/intercom/candidates?device_id=' + encodeURIComponent(deviceId)),
  intercomAddFriend: (deviceId, friendDeviceId, name = '') =>
    request('/api/v1/intercom/friends', 'POST', { device_id: deviceId, friend_device_id: friendDeviceId, name }),
  intercomRemoveFriend: (deviceId, friendDeviceId) =>
    request('/api/v1/intercom/friends/' + encodeURIComponent(friendDeviceId) + '?device_id=' + encodeURIComponent(deviceId), 'DELETE'),
  intercomRenameFriend: (deviceId, friendDeviceId, name) =>
    request('/api/v1/intercom/friends/' + encodeURIComponent(friendDeviceId), 'PUT', { device_id: deviceId, name }),
  intercomState: (deviceId) =>
    request('/api/v1/intercom/state?device_id=' + encodeURIComponent(deviceId)),
    bindDeviceByCode: (bindCode, name = '') => request('/api/v1/bind', 'POST', { bind_code: bindCode, name }),
  // 插件商店（设备级启用控制）
  plugins: (deviceId) => request('/api/v1/devices/' + encodeURIComponent(deviceId) + '/plugins'),
  installPlugin: (deviceId, plugins) => request('/api/v1/devices/' + encodeURIComponent(deviceId) + '/plugins', 'PUT', { enabled_plugins: plugins }),
  savePluginConfig: (deviceId, plugin, config) =>
    request('/api/v1/devices/' + encodeURIComponent(deviceId) + '/plugins/' + encodeURIComponent(plugin) + '/config', 'PUT', { config }),
  // 已安装插件管理（本地）
  installedPlugins: () => request('/api/v1/plugins/installed'),
  installPluginZip: async (file) => {
    const formData = new FormData()
    formData.append('file', file)
    const headers = {}
    if (_token) headers['Authorization'] = 'Bearer ' + _token
    const res = await fetch(BASE + '/api/v1/plugins/install', { method: 'POST', headers, body: formData })
    let data = null; try { data = await res.json() } catch { data = null }
    return { status: res.status, data }
  },
  uninstallPlugin: (name) => request('/api/v1/plugins/' + encodeURIComponent(name), 'DELETE'),
  updatePlugin: (name) => request('/api/v1/plugins/' + encodeURIComponent(name) + '/update', 'POST'),
  checkPluginUpdates: () => request('/api/v1/plugins/updates'),
  // 云市场
  marketplacePlugins: (params = {}) => {
    const qs = new URLSearchParams({ page: 1, size: 20, ...params }).toString()
    return request('/api/v1/marketplace/plugins?' + qs)
  },
  marketplaceDetail: (slug) => request('/api/v1/marketplace/plugins/' + encodeURIComponent(slug)),
  marketplaceVersions: (slug) => request('/api/v1/marketplace/plugins/' + encodeURIComponent(slug) + '/versions'),
  marketplaceReviews: (slug) => request('/api/v1/marketplace/plugins/' + encodeURIComponent(slug) + '/reviews'),
  marketplaceCategories: () => request('/api/v1/marketplace/categories'),
  // 应用商店（设备 Lua APP）
  appsStore: () => request('/api/v1/apps/store'),
  appManifest: (id) => request('/api/v1/apps/' + encodeURIComponent(id) + '/manifest'),
  adminApps: () => request('/api/v1/admin/apps'),
  adminUploadApp: async (formData) => {
    const headers = {}
    if (_token) headers['Authorization'] = 'Bearer ' + _token
    const res = await fetch(BASE + '/api/v1/admin/apps/upload', { method: 'POST', headers, body: formData })
    let data = null; try { data = await res.json() } catch { data = null }
    if (res.status === 401) setAuth('', null)
    return { status: res.status, data }
  },
  adminUpdateApp: (id, data) => request('/api/v1/admin/apps/' + encodeURIComponent(id), 'PUT', data),
  adminDeleteApp: (id) => request('/api/v1/admin/apps/' + encodeURIComponent(id), 'DELETE'),
  // 设备已装应用（固件开机同步时上报的快照）与远程安装/卸载
  appInstalled: (deviceId) => request('/api/v1/apps/installed/' + encodeURIComponent(deviceId)),
  appInstall: (deviceId, appId) =>
    request('/api/v1/apps/install/' + encodeURIComponent(deviceId) + '/' + encodeURIComponent(appId), 'POST'),
  appUninstall: (deviceId, appId) =>
    request('/api/v1/apps/uninstall/' + encodeURIComponent(deviceId) + '/' + encodeURIComponent(appId), 'POST'),
  ratePlugin: (slug, rating, comment = '') => request('/api/v1/marketplace/plugins/' + encodeURIComponent(slug) + '/reviews', 'POST', { rating, comment }),
  // 开发者（复用用户 JWT，无需单独注册）
  devInfo: () => request('/api/v1/marketplace/developer/info'),
  devEnable: () => request('/api/v1/marketplace/developer/enable', 'POST'),
  devUpdateBio: (bio) => request('/api/v1/marketplace/developer/bio', 'PUT', { bio }),
  devDeletePlugin: (slug) => request('/api/v1/marketplace/plugins/' + encodeURIComponent(slug), 'DELETE'),
  devMyPlugins: () => request('/api/v1/marketplace/developer/plugins'),
  devUpload: async (file) => {
    const formData = new FormData()
    formData.append('file', file)
    const headers = {}
    if (_token) headers['Authorization'] = 'Bearer ' + _token
    const res = await fetch(BASE + '/api/v1/marketplace/plugins/upload', { method: 'POST', headers, body: formData })
    let data = null; try { data = await res.json() } catch { data = null }
    return { status: res.status, data }
  },
// 在线代码编辑
  devGetPluginSource: (slug) => request('/api/v1/marketplace/plugins/' + encodeURIComponent(slug) + '/source'),
  devUpdatePluginSource: (slug, data) => request('/api/v1/marketplace/plugins/' + encodeURIComponent(slug) + '/source', 'PUT', data),
  devCreatePlugin: (data) => request('/api/v1/marketplace/plugins/create', 'POST', data),
  getLocalPluginSource: (name) => request('/api/v1/plugins/' + encodeURIComponent(name) + '/source'),
  updateLocalPluginSource: (name, pluginCode, files) =>
    request('/api/v1/plugins/' + encodeURIComponent(name) + '/source', 'PUT', files ? { files } : { plugin_code: pluginCode }),
  createLocalPlugin: (data) => request('/api/v1/plugins/create-local', 'POST', data),
  // 插件运行日志（开发者调试用）
  // sinceSeq：只拉游标之后的日志（配合 usePluginLogCursor 做「只看本次窗口」）
  pluginLogs: (name, limit = 100, level = null, sinceSeq = null) => {
    const params = new URLSearchParams({ limit: String(limit) })
    if (level) params.set('level', level)
    if (sinceSeq !== null && sinceSeq !== undefined) params.set('since_seq', String(sinceSeq))
    return request('/api/v1/plugins/' + encodeURIComponent(name) + '/logs?' + params)
  },
  clearPluginLogs: (name) => request('/api/v1/plugins/' + encodeURIComponent(name) + '/logs', 'DELETE'),
  // 设备控制
  volume: (mac) => request('/api/v1/devices/' + encodeURIComponent(mac) + '/volume'),
  // UI 层传 0-100 百分比，API 层需 0.0-1.0 浮点（与设备端 cmd_set_volume 契约一致）
  setVolume: (mac, volume) => request('/api/v1/devices/' + encodeURIComponent(mac) + '/volume', 'POST', { volume: volume / 100 }),
  // 屏幕亮度（0-100 整数百分比，设备端 cmd_set_brightness 直接接收此格式）
  brightness: (mac) => request('/api/v1/devices/' + encodeURIComponent(mac) + '/brightness'),
  setBrightness: (mac, brightness) => request('/api/v1/devices/' + encodeURIComponent(mac) + '/brightness', 'POST', { brightness }),
  // 发送情绪表情到设备（WebSocket 推送 {"type":"emotion","data":"快乐"}）
  sendEmotion: (mac, emotion) => request('/api/v1/devices/' + encodeURIComponent(mac) + '/emotion', 'POST', { emotion }),
  // 表情包管理
  emoPacks: () => request('/api/v1/emos/packs/list'),
  emoPackDetail: (name) => request('/api/v1/emos/packs/' + encodeURIComponent(name)),
  createEmoPack: (name) => request('/api/v1/emos/packs/create?name=' + encodeURIComponent(name), 'POST'),
  updateEmoPack: (name, data) => request('/api/v1/emos/packs/' + encodeURIComponent(name), 'PATCH', data),
  deleteEmoPack: (name) => request('/api/v1/emos/packs/' + encodeURIComponent(name), 'DELETE'),
  uploadEmo: (packName, file, gifName, size) => {
    const fd = new FormData()
    fd.append('file', file)
    const q = 'name=' + encodeURIComponent(gifName) + (size ? '&size=' + size : '')
    return fetch('/api/v1/emos/packs/' + encodeURIComponent(packName) + '/upload?' + q, {
      method: 'POST',
      headers: { 'Authorization': 'Bearer ' + _token },
      body: fd,
    }).then(r => r.json()).catch(() => null)
  },
// 壁纸（服务端按设备屏幕裁成 RGB565 下发，前端只管上传/删除/预览）
  wallpapers: () => request('/api/v1/wallpapers'),
  uploadWallpaper: async (file, name = '') => {
    const fd = new FormData()
    fd.append('file', file)
    fd.append('name', name)
    const headers = {}
    if (_token) headers['Authorization'] = 'Bearer ' + _token
    const res = await fetch(BASE + '/api/v1/wallpapers/upload', { method: 'POST', headers, body: fd })
    let data = null; try { data = await res.json() } catch { data = null }
    if (res.status === 401) setAuth('', null)
    return { status: res.status, data }
  },
  deleteWallpaper: (id) => request('/api/v1/wallpapers/' + encodeURIComponent(id), 'DELETE'),
  // 预览接口要带 Authorization，只能取 blob 再转 objectURL
  wallpaperPreview: async (id) => {
    const headers = {}
    if (_token) headers['Authorization'] = 'Bearer ' + _token
    try {
      const res = await fetch(BASE + '/api/v1/wallpapers/' + encodeURIComponent(id) + '/preview', { headers })
      if (!res.ok) return null
      return await res.blob()
    } catch { return null }
  },
  getActiveEmoPack: (deviceId) => request('/api/v1/emos/active/' + encodeURIComponent(deviceId)),
  setActiveEmoPack: (deviceId, pack) => request('/api/v1/emos/active/' + encodeURIComponent(deviceId) + '?pack=' + encodeURIComponent(pack), 'POST'),
  // GIF 制作器（服务端 Pillow 抽帧/合并/裁剪/缩放/压缩）
  emoMakerSources: async (files) => {
    const fd = new FormData()
    files.forEach(f => fd.append('files', f))
    const headers = {}
    if (_token) headers['Authorization'] = 'Bearer ' + _token
    const res = await fetch(BASE + '/api/v1/emos/maker/sources', { method: 'POST', headers, body: fd })
    let data = null; try { data = await res.json() } catch { data = null }
    return { status: res.status, data }
  },
  emoMakerProcess: async (files, params) => {
    const fd = new FormData()
    files.forEach(f => fd.append('files', f))
    fd.append('params', JSON.stringify(params))
    const headers = {}
    if (_token) headers['Authorization'] = 'Bearer ' + _token
    const res = await fetch(BASE + '/api/v1/emos/maker/process', { method: 'POST', headers, body: fd })
    if ((res.headers.get('content-type') || '').includes('image/gif')) {
      const blob = await res.blob()
      return { status: res.status, blob, frames: Number(res.headers.get('x-gif-frames')) || 0 }
    }
    let data = null; try { data = await res.json() } catch { data = null }
    return { status: res.status, data }
  },
  // 技能管理
  skills: (deviceId) => deviceId
    ? request('/api/v1/skills?device_id=' + encodeURIComponent(deviceId))
    : request('/api/v1/skills'),
  skillDetail: (skillId) => request('/api/v1/skills/' + encodeURIComponent(skillId)),
  createSkill: (data) => request('/api/v1/skills', 'POST', data),
  updateSkill: (skillId, data) => request('/api/v1/skills/' + encodeURIComponent(skillId), 'PUT', data),
  deleteSkill: (skillId) => request('/api/v1/skills/' + encodeURIComponent(skillId), 'DELETE'),
  toggleSkill: (skillId, deviceId, disabled) =>
    request('/api/v1/skills/' + encodeURIComponent(skillId) + '/toggle?device_id=' + encodeURIComponent(deviceId) + '&disabled=' + disabled, 'POST'),
  deviceTools: (deviceId) => request('/api/v1/devices/' + encodeURIComponent(deviceId) + '/tools'),
  // 设备配置（ASR/LLM/TTS 等）
  getConfig: (mac) => request('/api/v1/devices/' + encodeURIComponent(mac) + '/config'),
  saveConfig: (mac, config) => request('/api/v1/devices/' + encodeURIComponent(mac) + '/config', 'POST', config),
  cloneVoices: (mac) => request('/api/v1/tts/clone-voices?mac=' + encodeURIComponent(mac)),
  // 快捷指令：真实执行功能（weather/music/alarm/diary/chat）
  deviceAction: (id, action, text = '') =>
    request('/api/v1/devices/' + encodeURIComponent(id) + '/action', 'POST', { action, text }),
  setRobotMode: (mac, enabled) => request('/api/v1/devices/' + encodeURIComponent(mac) + '/robot_mode', 'POST', { enabled }),
  setDisplayConfig: (mac, config) => request('/api/v1/devices/' + encodeURIComponent(mac) + '/display_config', 'POST', config),
  setOtaConfig: (mac, enabled) => request('/api/v1/devices/' + encodeURIComponent(mac) + '/ota_config', 'POST', { enabled }),
  setWakeSensitivity: (mac, value) => request('/api/v1/devices/' + encodeURIComponent(mac) + '/wake_sensitivity', 'POST', { value }),
  setVadBargeIn: (mac, enabled) => request('/api/v1/devices/' + encodeURIComponent(mac) + '/vad_barge_in_enabled', 'POST', { enabled }),
  setServerUrl: (mac, serverUrl) => request('/api/v1/devices/' + encodeURIComponent(mac) + '/server_url', 'POST', { server_url: serverUrl }),
    // 管理员后台
    adminStats: () => request('/api/v1/admin/stats'),
    adminUsers: () => request('/api/v1/admin/users'),
    adminUpdateUser: (userId, data) => request('/api/v1/admin/users/' + encodeURIComponent(userId), 'PUT', data),
    adminDeleteUser: (userId) => request('/api/v1/admin/users/' + encodeURIComponent(userId), 'DELETE'),
    adminDevices: () => request('/api/v1/admin/devices'),
    adminUpdateDevice: (deviceId, data) => request('/api/v1/admin/devices/' + encodeURIComponent(deviceId), 'PUT', data),
    adminUnbindDevice: (deviceId) => request('/api/v1/admin/devices/' + encodeURIComponent(deviceId) + '/unbind', 'POST'),
    adminDeleteDevice: (deviceId) => request('/api/v1/admin/devices/' + encodeURIComponent(deviceId), 'DELETE'),
    adminReloadPlugins: () => request('/api/v1/plugins/reload', 'POST'),
    adminBatchWakeup: () => request('/api/v1/admin/devices/batch/wakeup', 'POST'),
    adminDeviceWakeup: (deviceId) => request('/api/v1/admin/devices/' + encodeURIComponent(deviceId) + '/wakeup', 'POST'),
    adminDeviceDetail: (deviceId) => request('/api/v1/admin/devices/' + encodeURIComponent(deviceId) + '/detail'),
    adminDeviceOtaCheck: (deviceId) => request('/api/v1/admin/devices/' + encodeURIComponent(deviceId) + '/ota-check'),
    adminDeviceOtaForce: (deviceId) => request('/api/v1/admin/devices/' + encodeURIComponent(deviceId) + '/ota-force', 'POST'),
    adminBatchStop: () => request('/api/v1/admin/devices/batch/stop', 'POST'),
    adminBatchSpeak: (text) => request('/api/v1/admin/devices/batch/speak', 'POST', { text }),
    adminUserDevices: (userId) => request('/api/v1/admin/users/' + encodeURIComponent(userId) + '/devices'),
    adminResetPassword: (userId, newPassword) => request('/api/v1/admin/users/' + encodeURIComponent(userId) + '/reset-password', 'POST', { new_password: newPassword }),
    adminAdjustBalance: (userId, delta, reason = '') => request('/api/v1/admin/users/' + encodeURIComponent(userId) + '/balance', 'POST', { delta, reason }),
    adminToggleDeveloper: (userId) => request('/api/v1/admin/users/' + encodeURIComponent(userId) + '/toggle-developer', 'POST'),
    adminSystemInfo: () => request('/api/v1/admin/system/info'),
    adminLogs: (lines = 200) => request('/api/v1/admin/logs?lines=' + lines),
    adminBackup: () => request('/api/v1/admin/backup', 'POST'),
    adminBackups: () => request('/api/v1/admin/backups'),
    adminMarketplacePlugins: () => request('/api/v1/admin/marketplace/plugins'),
    adminUpdateMarketplacePlugin: (slug, data) => request('/api/v1/admin/marketplace/plugins/' + encodeURIComponent(slug), 'PUT', data),
    adminMarketplaceReviews: () => request('/api/v1/admin/marketplace/reviews'),
    adminDeleteMarketplaceReview: (reviewId) => request('/api/v1/admin/marketplace/reviews/' + encodeURIComponent(reviewId), 'DELETE'),
    adminFirmwares: () => request('/api/v1/admin/firmwares'),
    adminFirmwareUpload: (file, binId, version, binIdMode = 'auto') => {
      const token = getToken()
      const formData = new FormData()
      formData.append('file', file)
      formData.append('bin_id', binId || '')
      formData.append('bin_id_mode', binIdMode || 'auto')
      formData.append('version', version || '')
      return fetch('/api/v1/admin/firmwares/upload', {
        method: 'POST',
        headers: { Authorization: 'Bearer ' + token },
        body: formData
      }).then(async r => ({ status: r.status, data: await r.json().catch(() => null) }))
    },
    adminFirmwareSetActive: (filename) => request('/api/v1/admin/firmwares/' + encodeURIComponent(filename) + '/set-active', 'POST'),
    adminFirmwareDelete: (filename) => request('/api/v1/admin/firmwares/' + encodeURIComponent(filename), 'DELETE'),
    adminMetrics: () => request('/api/v1/admin/metrics'),
    adminBanDevice: (deviceId, reason) => request('/api/v1/admin/devices/' + encodeURIComponent(deviceId) + '/ban', 'POST', { reason }),
    adminUnbanDevice: (deviceId) => request('/api/v1/admin/devices/' + encodeURIComponent(deviceId) + '/unban', 'POST'),
    adminLlmConfigs: (params = {}) => {
      const qs = new URLSearchParams(params).toString()
      return request('/api/v1/admin/llm-configs' + (qs ? '?' + qs : ''))
    },
    adminUpdateLlmConfig: (deviceId, data) => request('/api/v1/admin/llm-configs/' + encodeURIComponent(deviceId), 'PUT', data),
    adminConversations: (params = {}) => {
      const qs = new URLSearchParams(params).toString()
      return request('/api/v1/admin/conversations' + (qs ? '?' + qs : ''))
    },
    adminWsStatus: () => request('/api/v1/admin/ws-status'),
    adminHealth: () => request('/api/v1/admin/health'),
    adminOpLogs: (params = {}) => { const qs = new URLSearchParams(params).toString(); return request('/api/v1/admin/operation-logs' + (qs ? '?' + qs : '')) },
    adminEmojis: () => request('/api/v1/admin/emojis'),
  adminCreateEmoji: (name) => request('/api/v1/admin/emojis/create?name=' + encodeURIComponent(name), 'POST'),
  adminUpdateEmoji: (name, data) => request('/api/v1/admin/emojis/' + encodeURIComponent(name), 'PATCH', data),
    adminDeleteEmoji: (name) => request('/api/v1/admin/emojis/' + encodeURIComponent(name), 'DELETE'),
    adminScheduledTasks: () => request('/api/v1/admin/scheduled-tasks'),
    adminCreateScheduledTask: (data) => request('/api/v1/admin/scheduled-tasks', 'POST', data),
    adminDeleteScheduledTask: (taskId) => request('/api/v1/admin/scheduled-tasks/' + encodeURIComponent(taskId), 'DELETE'),
    adminDeleteEmojiFile: (packName, filename) => request('/api/v1/admin/emojis/' + encodeURIComponent(packName) + '/emoji/' + encodeURIComponent(filename), 'DELETE'),
    // Agent 管理（管理后台 · 导航页，仅管理员）
    agents: () => request('/api/v1/agents'),
    agentsCatalog: () => request('/api/v1/agents/catalog'),    // 设备能力（控制台「能力」页）

    agentTasks: (deviceId = '') => request('/api/v1/agents/tasks'
      + (deviceId ? '?device_id=' + encodeURIComponent(deviceId) : '')),
    createAgent: (data) => request('/api/v1/agents', 'POST', data),
    updateAgent: (id, data, deviceIds) => {
      const qs = deviceIds && deviceIds.length
        ? '?device_ids=' + deviceIds.map(encodeURIComponent).join('&')
        : ''
      return request('/api/v1/agents/' + encodeURIComponent(id) + qs, 'PUT', data)
    },
    deleteAgent: (id) => request('/api/v1/agents/' + encodeURIComponent(id), 'DELETE'),
    resetAgents: () => request('/api/v1/agents/reset', 'POST'),
    agentRequiredPlugins: (id) => request('/api/v1/agents/' + encodeURIComponent(id) + '/required-plugins'),
    // 网站设置
    siteSettings: () => request('/api/v1/site/settings'),
    adminSiteSettings: () => request('/api/v1/admin/site-settings'),
    adminSaveSiteSettings: (data) => request('/api/v1/admin/site-settings', 'PUT', data),
    // 后台壁纸：上传走 multipart，不能用 request()（它固定 JSON）
    adminUploadWallpaper: (file) => uploadFile('/api/v1/admin/wallpaper', file),
    adminDeleteWallpaper: (url) => request('/api/v1/admin/wallpaper?url=' + encodeURIComponent(url), 'DELETE'),
    // 用户自己的控制台背景壁纸（每个用户独立，不共享）
    uiSettings: () => request('/api/v1/user/ui-settings'),
    saveUiSettings: (data) => request('/api/v1/user/ui-settings', 'PUT', data),
    uploadUiWallpaper: (file) => uploadFile('/api/v1/user/ui-wallpaper', file),
    deleteUiWallpaper: (url) => request('/api/v1/user/ui-wallpaper?url=' + encodeURIComponent(url), 'DELETE'),
    // 计费系统
    adminBillingConfig: () => request('/api/v1/admin/billing/config'),
    adminSaveBillingConfig: (data) => request('/api/v1/admin/billing/config', 'PUT', data),
    adminBillingRecords: (params = {}) => request('/api/v1/admin/billing/records?' + new URLSearchParams(params)),
    adminBillingStats: (params = {}) => request('/api/v1/admin/billing/stats?' + new URLSearchParams(params)),
    adminBillingDaily: (params = {}) => request('/api/v1/admin/billing/daily?' + new URLSearchParams(params)),
    // 微信绑定
    wechatQrStart: () => request('/api/v1/wechat/qr-start', 'POST'),
    wechatQrStatus: () => request('/api/v1/wechat/qr-status'),
    wechatApplyToken: () => request('/api/v1/wechat/apply-token', 'POST'),
    wechatQrCancel: () => request('/api/v1/wechat/qr-cancel', 'POST'),
    wechatBind: (data) => request('/api/v1/wechat/bind', 'POST', data),
    wechatUnbind: (deviceKey) => request('/api/v1/wechat/unbind', 'POST', { device_key: deviceKey }),
    wechatBindings: () => request('/api/v1/wechat/bindings'),
    wechatRecentGroups: () => request('/api/v1/wechat/recent-groups'),
  // Lua 触发规则（事件/定时器自动执行设备 Lua 脚本）
  luaTriggers: (deviceId = '') =>
    request('/api/v1/lua_trigger/list' + (deviceId ? '?device_id=' + encodeURIComponent(deviceId) : '')),
  luaTriggerSave: (data) => request('/api/v1/lua_trigger/save', 'POST', data),
  luaTriggerRemove: (id) => request('/api/v1/lua_trigger/remove?id=' + encodeURIComponent(id), 'POST'),
  luaTriggerTest: (id) => request('/api/v1/lua_trigger/test?id=' + encodeURIComponent(id), 'POST'),
  luaTriggerRun: (data) => request('/api/v1/lua_trigger/run', 'POST', data),
  luaTriggerStop: (deviceId) => request('/api/v1/lua_trigger/stop?device_id=' + encodeURIComponent(deviceId), 'POST'),
  // Lua 脚本在线开发（开发者页 · 与应用商店共用 data/apps）
  luaDevScripts: () => request('/api/v1/lua/dev/scripts'),
  luaDevScript: (id) => request('/api/v1/lua/dev/scripts/' + encodeURIComponent(id)),
  luaDevCreate: (data) => request('/api/v1/lua/dev/scripts', 'POST', data),
  luaDevUpdate: (id, data) => request('/api/v1/lua/dev/scripts/' + encodeURIComponent(id), 'PUT', data),
  luaDevDelete: (id) => request('/api/v1/lua/dev/scripts/' + encodeURIComponent(id), 'DELETE'),
  // 可选插件（商店安装/卸载）
  optionalPlugins: () => request('/api/v1/plugins/optional'),
  installOptionalPlugin: (name, deviceIds) => {
    const qs = deviceIds && deviceIds.length
      ? '?device_ids=' + deviceIds.map(encodeURIComponent).join('&')
      : ''
    return request('/api/v1/plugins/optional/' + encodeURIComponent(name) + '/install' + qs, 'POST')
  },
  uninstallOptionalPlugin: (name, deviceIds) => {
    const qs = deviceIds && deviceIds.length
      ? '?device_ids=' + deviceIds.map(encodeURIComponent).join('&')
      : ''
    return request('/api/v1/plugins/optional/' + encodeURIComponent(name) + '/uninstall' + qs, 'POST')
  },
  // 可用的服务提供商（asr/llm/tts，按插件安装状态过滤）
  serviceProviders: (kind = '', deviceId = '') => {
    const qs = new URLSearchParams()
    if (kind) qs.set('kind', kind)
    if (deviceId) qs.set('device_id', deviceId)
    const q = qs.toString()
    return request('/api/v1/plugins/providers' + (q ? '?' + q : ''))
  },
  // 插件前端页面
  pluginFrontendPages: () => request('/api/v1/plugins/frontend-pages'),
  // MCP 服务器管理
  mcpServers: (mac) => request('/api/v1/devices/' + encodeURIComponent(mac) + '/mcp'),
  mcpTools: (mac, server) => request('/api/v1/devices/' + encodeURIComponent(mac) + '/mcp/' + encodeURIComponent(server) + '/tools'),
  mcpUpdate: (mac, server, config) => request('/api/v1/devices/' + encodeURIComponent(mac) + '/mcp/' + encodeURIComponent(server), 'PUT', config),
  mcpDelete: (mac, server) => request('/api/v1/devices/' + encodeURIComponent(mac) + '/mcp/' + encodeURIComponent(server), 'DELETE'),
  mcpToggle: (mac, server, disabled) => request('/api/v1/devices/' + encodeURIComponent(mac) + '/mcp/' + encodeURIComponent(server) + '/toggle', 'POST', { disabled }),
  mcpDisabled: (mac) => request('/api/v1/devices/' + encodeURIComponent(mac) + '/mcp/disabled'),
}

export function formatTime(ts) {
  if (!ts) return '—'
  const d = new Date(ts * 1000)
  return `${d.getMonth() + 1}月${d.getDate()}日 ${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`
}
