import http from './http'
export const authApi = {
  login: (payload) => http.post('/auth/login', payload, { silent: true }),
  session: () => http.get('/auth/session', { silent: true }),
  me: () => http.get('/auth/me', { silent: true }),
  logout: () => http.post('/auth/logout', null, { silent: true }),
  logoutAll: () => http.post('/auth/logout-all'),
  changePassword: (payload) => http.post('/auth/change-password', payload),
  updateUsername: (payload) => http.put('/auth/username', payload),
}

export const modulesApi = {
  list: () => http.get('/modules'),
  iconUrl: (key, path = 'icon.ico') => `${apiBase()}/modules/icon?key=${encodeURIComponent(key)}&path=${encodeURIComponent(path)}`,
  get: (id) => http.get(`/modules/${id}`),
  update: (id, payload) => http.put(`/modules/${id}`, payload),
  toggle: (id, enabled) => http.patch(`/modules/${id}/enabled`, { enabled }),
  run: (id) => http.post(`/modules/${id}/run`),
  remove: (id, target) => http.delete(`/modules/${id}`, {
    params: { expected_key: target?.key, expected_created_at: target?.created_at },
  }),
  scan: () => http.post('/modules/scan'),
  upload: (formData, overwrite = false) =>
    http.post('/modules/upload', formData, {
      params: overwrite ? { overwrite: true } : {},
      timeout: 120000,
    }),
  regenerateSchedule: (id) => http.post(`/modules/${id}/schedule/regenerate`),
  getChromeSync: (id) => http.get(`/modules/${id}/chrome-sync`),
  updateChromeSync: (id, payload) => http.put(`/modules/${id}/chrome-sync`, payload),
  revealSensitive: (id, payload) =>
    http.post(`/modules/${id}/reveal-sensitive`, payload),
}

export const groupsApi = {
  list: () => http.get('/groups'),
  get: (id) => http.get(`/groups/${id}`),
  create: (payload) => http.post('/groups', payload),
  update: (id, payload) => http.put(`/groups/${id}`, payload),
  remove: (id) => http.delete(`/groups/${id}`),
  addModule: (id, moduleId) => http.post(`/groups/${id}/modules`, { module_id: moduleId }),
  removeModule: (id, moduleId) => http.delete(`/groups/${id}/modules/${moduleId}`),
  reorder: (id, moduleIds) => http.put(`/groups/${id}/order`, { module_ids: moduleIds }),
  run: (id) => http.post(`/groups/${id}/run`),
  startRun: (id) => http.post(`/groups/${id}/run`, null, { params: { background: true } }),
  runProgress: (id, runId, signal) => http.get(`/groups/${id}/run`, {
    params: { run_id: runId }, signal, silent: true,
  }),
  regenerateSchedule: (id) => http.post(`/groups/${id}/schedule/regenerate`),
}

export const pushApi = {
  getConfig: () => http.get('/push/config'),
  saveConfig: (payload) => http.put('/push/config', payload),
  reveal: (payload) => http.post('/push/reveal', payload),
  test: () => http.post('/push/test'),
  getUnifiedSettings: () => http.get('/push/unified-settings'),
  updateUnifiedSettings: (payload) => http.put('/push/unified-settings', payload),
  listRecords: (params) => http.get('/push/records', { params }),
  listBatches: (params) => http.get('/push/batches', { params }),
  listDrivers: () => http.get('/push/drivers'),
  uploadDriver: (formData) =>
    http.post('/push/drivers/upload', formData, { timeout: 120000 }),
  rollbackDriver: (key, payload = {}) =>
    http.post(`/push/drivers/${key}/rollback`, payload),
  deleteDriver: (key) => http.delete(`/push/drivers/${key}`),
}

export const logsApi = {
  list: (params, { signal, silent } = {}) => http.get('/logs', { params, signal, silent }),
  get: (id, { signal } = {}) => http.get(`/logs/${id}`, { signal, silent: true }),
  clear: (moduleId) =>
    http.delete('/logs', {
      params: moduleId ? { module_id: moduleId } : {},
    }),
}

export const dashboardApi = {
  get: (params) => http.get('/dashboard', { params }),
}

export const systemApi = {
  health: () => http.get('/health', { silent: true }),
  meta: () => http.get('/meta'),
  getVersion: () => http.get('/version', { silent: true }),
  getDeveloperMode: () => http.get('/settings/developer'),
  updateDeveloperMode: (enabled) => http.put('/settings/developer', { enabled }),
  getLogSettings: () => http.get('/settings/logs'),
  updateLogSettings: (payload) => http.put('/settings/logs', payload),
  getChromeSettings: () => http.get('/settings/chrome'),
  updateChromeSettings: (payload) => http.put('/settings/chrome', payload),
  systemLogs: (params) => http.get('/system/logs', { params }),
  metrics: () => http.get('/system/metrics'),
}

export function apiBase() {
  return String(http.defaults.baseURL || '/api').replace(/\/+$/, '')
}

export function isExecutionFinished(status) {
  return status === 'success' || status === 'failed'
}

function parseLogEvent(raw) {
  let event = ''
  const lines = []
  for (const line of raw.split(/\r?\n/)) {
    if (line.startsWith('event:')) event = line.slice(6).trim()
    if (line.startsWith('data:')) lines.push(line.slice(5).trimStart())
  }
  if (event !== 'chunk' && event !== 'done') return null
  // A damaged frame must not be skipped in favour of a later cursor.
  const payload = JSON.parse(lines.join('\n'))
  if (event === 'done' && !isExecutionFinished(payload?.status)) {
    throw new Error('尚未确认执行结果')
  }
  if (event === 'chunk' && (typeof payload?.text !== 'string' || !Number.isSafeInteger(payload.seq) || payload.seq < 0)) {
    throw new Error('日志片段不完整')
  }
  return { event, payload }
}

export async function streamExecutionLog(
  logId,
  { onChunk, onDone, onError, onSeq, lastSeq = 0, signal } = {},
) {
  try {
    const resumeSeq = Math.max(0, Number(lastSeq) || 0)
    const query = resumeSeq ? `?last_seq=${encodeURIComponent(resumeSeq)}` : ''
    const response = await fetch(`${apiBase()}/logs/${logId}/stream${query}`, {
      method: 'GET',
      headers: {
        Accept: 'text/event-stream',
        ...(resumeSeq ? { 'Last-Event-ID': String(resumeSeq) } : {}),
      },
      cache: 'no-store',
      credentials: 'include',
      signal,
    })

    if (!response.ok) {
      let detail = `日志流连接失败（HTTP ${response.status}）`
      try {
        const data = await response.json()
        if (typeof data?.detail === 'string') detail = data.detail
      } catch {
        // keep the default message
      }
      throw new Error(detail)
    }
    if (!response.body) {
      throw new Error('当前浏览器不支持流式日志')
    }

    const reader = response.body.getReader()
    const decoder = new TextDecoder('utf-8')
    let buffer = ''

    try {
      while (!signal?.aborted) {
        const { done, value } = await reader.read()
        if (signal?.aborted) return
        buffer += decoder.decode(value, { stream: !done })
        const blocks = buffer.split(/\r?\n\r?\n/)
        buffer = done ? '' : blocks.pop()
        for (const raw of blocks) {
          if (signal?.aborted) return
          const frame = parseLogEvent(raw)
          if (!frame) continue
          const { event, payload } = frame
          if (event === 'done') {
            onDone?.(payload)
            return
          }
          onChunk?.(payload.text, payload.seq)
          if (payload.seq) onSeq?.(payload.seq)
        }
        if (done) throw new Error('日志流已中断，尚未确认执行结果')
      }
    } finally {
      // A terminal frame may arrive while the HTTP response is still open.
      reader.cancel().catch(() => {})
      reader.releaseLock()
    }
  } catch (error) {
    if (signal?.aborted) return
    onError?.(error)
  }
}
