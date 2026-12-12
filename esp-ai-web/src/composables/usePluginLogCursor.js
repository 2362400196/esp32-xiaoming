// ============ 插件日志「本次窗口」游标 ============
// 问题：插件日志是服务端常驻缓冲 + 文件持久化，编辑器右侧栏每次刷新都会把
//       历史上所有运行（甚至上次重启前）的日志全刷出来，噪声极大。
// 做法：给每条日志一个全局单调递增的 seq。前端第一次拉某个插件的日志时，
//       不带 since_seq —— 服务端把当前游标（seq）一并返回，我们只把它记成基线，
//       历史条目直接丢弃；之后每次只拉 seq > 基线 的新日志。
// 关键：基线只放在内存里（模块级 Map），不写 localStorage / sessionStorage。
//       所以刷新页面、关掉窗口再打开，基线就没了 → 重新取基线 → 日志自然归零。
import { api } from '../api'

const baselines = new Map()

export function hasBaseline(plugin) {
  return baselines.has(plugin)
}

export function getBaseline(plugin) {
  return baselines.has(plugin) ? baselines.get(plugin) : null
}

export function setBaseline(plugin, seq) {
  if (typeof seq === 'number' && Number.isFinite(seq)) baselines.set(plugin, seq)
}

export function resetBaseline(plugin) {
  if (plugin) baselines.delete(plugin)
  else baselines.clear()
}

/**
 * 拉取「本次窗口」的插件日志。
 *
 * 首次调用（该插件本次页面生命周期内还没拉过）：
 *   不传 since_seq → 服务端返回历史 + 当前游标。历史全部丢弃，只记游标做基线。
 * 之后调用：
 *   传基线 → 只返回基线之后的新日志。
 *
 * 服务端不支持 seq（老版本）时自动退回「全量」行为，不会白屏。
 *
 * @param {string} plugin 插件 ID
 * @param {{limit?: number, level?: string|null}} opts
 * @returns {Promise<{ok: boolean, entries: Array, first: boolean, error?: string}>}
 *          entries 已按「最新在最后」排好（终端风格）
 */
export async function loadSessionLogs(plugin, opts = {}) {
  const limit = opts.limit || 100
  const level = opts.level || null
  if (!plugin) return { ok: true, entries: [], first: false }

  const first = !hasBaseline(plugin)
  const since = first ? null : getBaseline(plugin)

  let res
  try {
    res = await api.pluginLogs(plugin, limit, level, since)
  } catch (e) {
    return { ok: false, entries: [], first, error: String(e) }
  }
  if (!(res.status === 200 && res.data?.code === 0)) {
    return { ok: false, entries: [], first, error: res.data?.message || '获取日志失败' }
  }

  const cursor = res.data?.seq
  const raw = res.data?.data || []

  if (typeof cursor === 'number' && Number.isFinite(cursor)) {
    if (first) {
      // 首次：只记基线，历史不显示
      setBaseline(plugin, cursor)
      return { ok: true, entries: [], first: true }
    }
    // 基线之后：只保留真正晚于基线的条目（防御性过滤，历史 seq=0 不会混进来）
    const base = getBaseline(plugin) ?? 0
    const fresh = raw.filter(e => typeof e.seq === 'number' && e.seq > base)
    return { ok: true, entries: fresh.slice().reverse(), first: false }
  }

  // 老服务端没有 seq：退回全量
  return { ok: true, entries: raw.slice().reverse(), first }
}

/** 清空服务端日志，并把基线一起丢掉（下次拉取会以新游标重新起算）。 */
export async function clearSessionLogs(plugin) {
  resetBaseline(plugin)
  const res = await api.clearPluginLogs(plugin)
  return res.status === 200 && res.data?.code === 0
}
