<template>
  <el-drawer
    :model-value="modelValue"
    :size="drawerSize"
    :show-close="false"
    direction="rtl"
    class="run-log-drawer"
    @update:model-value="(value) => emit('update:modelValue', value)"
  >
    <template #header>
      <div class="drawer-header">
        <div class="drawer-heading">
          <span class="eyebrow">EXECUTION LOG</span>
          <div class="drawer-title-row">
            <h3 class="drawer-title">{{ displayTitle }}</h3>
            <StatusTag
              v-if="log"
              :status="log.status"
              :label="streaming ? '实时输出中' : undefined"
            />
          </div>
        </div>
        <button type="button" class="close-btn" aria-label="关闭" @click="closeDrawer">
          <el-icon><Close /></el-icon>
        </button>
      </div>
    </template>

    <div v-loading="loading" class="drawer-body">
      <template v-if="log">
        <div class="log-meta-grid">
          <div class="meta-cell">
            <span class="meta-label">模块</span>
            <span class="meta-value">{{ log.module_name }}</span>
          </div>
          <div class="meta-cell">
            <span class="meta-label">触发方式</span>
            <span class="meta-value">{{ triggerLabel(log.trigger) }}</span>
          </div>
          <div class="meta-cell">
            <span class="meta-label">开始时间</span>
            <span class="meta-value">{{ formatDateTime(log.started_at) }}</span>
          </div>
          <div class="meta-cell">
            <span class="meta-label">{{ running ? '已运行' : '耗时' }}</span>
            <span class="meta-value mono-value">{{ elapsedLabel }}</span>
          </div>
        </div>

        <el-alert
          v-if="log.message"
          :type="log.status === 'success' ? 'success' : log.status === 'failed' ? 'error' : 'info'"
          :closable="false"
          show-icon
          class="log-message"
          :title="log.message"
        />
        <el-alert
          v-if="streamError"
          type="warning"
          :closable="false"
          show-icon
          class="log-message"
          :title="streamError"
        />

        <div class="terminal-shell">
          <div class="terminal-bar">
            <div class="terminal-dots" aria-hidden="true">
              <i></i><i></i><i></i>
            </div>
            <span class="terminal-title">stdout / stderr</span>
            <span class="terminal-state" :class="{ live: streaming }">
              <i></i>{{ streaming ? 'LIVE' : running ? 'DISCONNECTED' : 'FINISHED' }}
            </span>
            <div class="terminal-actions">
              <button type="button" class="term-btn" title="复制日志" @click="copyOutput">
                <el-icon><CopyDocument /></el-icon>
              </button>
              <button type="button" class="term-btn" title="下载日志" @click="downloadOutput">
                <el-icon><Download /></el-icon>
              </button>
            </div>
          </div>
          <div ref="terminal" class="terminal">
            <pre v-if="output">{{ output }}</pre>
            <div v-else class="terminal-placeholder">
              <el-icon v-if="running" class="is-loading"><Loading /></el-icon>
              <span>{{ running ? '等待模块输出…' : '本次执行没有输出内容' }}</span>
            </div>
          </div>
        </div>

        <div class="drawer-footer">
          <button
            v-if="streamError && log.status === 'running'"
            type="button"
            class="ghost-btn"
            @click="reconnect"
          >
            <el-icon><RefreshRight /></el-icon>
            从断点重新连接
          </button>
          <button type="button" class="close-btn-text" @click="closeDrawer">关闭</button>
        </div>
      </template>

      <div v-else-if="!loading" class="empty-state">
        <div class="empty-state__icon">
          <el-icon><Document /></el-icon>
        </div>
        <div class="empty-state__title">无法加载执行记录</div>
        <div class="empty-state__desc">{{ streamError || '执行记录可能已被清理' }}</div>
        <button v-if="canReload" type="button" class="ghost-btn" @click="reconnect">
          <el-icon><RefreshRight /></el-icon>
          重新加载
        </button>
      </div>
    </div>
  </el-drawer>
</template>

<script setup>
import {
  computed,
  nextTick,
  onBeforeUnmount,
  onMounted,
  ref,
  watch,
} from 'vue'
import { ElMessage } from 'element-plus'
import { Close, CopyDocument, Document, Download, Loading, RefreshRight } from '@element-plus/icons-vue'
import StatusTag from '@/components/StatusTag.vue'
import { isExecutionFinished, logsApi, streamExecutionLog } from '@/api'
import {
  formatDateTime,
  formatDuration,
  triggerLabel,
} from '@/utils/format'

const props = defineProps({
  modelValue: { type: Boolean, default: false },
  logId: { type: [Number, String], default: null },
  followRun: { type: Boolean, default: false },
  title: { type: String, default: '执行日志' },
})

const emit = defineEmits(['update:modelValue', 'finished'])

const log = ref(null)
const output = ref('')
const loading = ref(false)
const streaming = ref(false)
const streamError = ref('')
const canReload = ref(false)
const terminal = ref(null)
const elapsedSeconds = ref(0)
const viewportWidth = ref(typeof window === 'undefined' ? 1200 : window.innerWidth)

let activeLoad = null
let tickTimer = null
const lastSeq = ref(0)
const running = computed(() => log.value?.status === 'running')

const drawerSize = computed(() => (viewportWidth.value < 760 ? '100%' : '700px'))

const displayTitle = computed(() => props.title || log.value?.module_name || '执行日志')

const elapsedLabel = computed(() => {
  if (log.value?.duration_ms !== null && log.value?.duration_ms !== undefined) {
    return formatDuration(log.value.duration_ms)
  }
  if (running.value) {
    return elapsedSeconds.value < 60
      ? `${elapsedSeconds.value} 秒`
      : `${Math.floor(elapsedSeconds.value / 60)} 分 ${elapsedSeconds.value % 60} 秒`
  }
  return '—'
})

watch(
  [() => props.modelValue, () => props.logId],
  ([open, id], _, onCleanup) => {
    if (!open) return
    const session = { id, controller: null, timer: null, retries: 0 }
    activeLoad = session
    onCleanup(() => {
      activeLoad = null
      session.controller?.abort()
      window.clearTimeout(session.timer)
      stopTick()
      streaming.value = false
      loading.value = false
    })
    load(session)
  },
  { immediate: true },
)

function onResize() {
  viewportWidth.value = window.innerWidth
}

function isCurrent(session) {
  return activeLoad === session && props.modelValue && props.logId === session.id
}

function beginRequest(session) {
  window.clearTimeout(session.timer)
  session.timer = null
  session.controller?.abort()
  session.controller = new AbortController()
  return session.controller.signal
}

function scheduleRetry(session, retry) {
  if (session.retries >= 3) return false
  session.retries += 1
  const timer = window.setTimeout(() => {
    if (isCurrent(session) && session.timer === timer) retry(session)
  }, 1000 * session.retries)
  session.timer = timer
  return true
}

async function load(session) {
  log.value = null
  output.value = ''
  streamError.value = ''
  canReload.value = false
  lastSeq.value = 0
  if (!session.id && session.id !== 0) {
    streamError.value = '缺少执行记录 ID'
    return
  }
  loading.value = true
  const signal = beginRequest(session)
  try {
    const data = await logsApi.get(session.id, { signal })
    if (!isCurrent(session) || signal.aborted) return
    if (String(data.id) !== String(session.id)) throw new Error('执行记录 ID 不匹配')
    session.retries = 0
    log.value = data
    output.value = data.output || ''
    lastSeq.value = Number(data.last_seq) || 0
    if (running.value) {
      startTick()
      startStream(session)
    } else {
      // A short run can finish before its first GET. Viewing history is passive.
      if (props.followRun && isExecutionFinished(data.status)) emit('finished', log.value)
      scrollToBottom(true)
    }
  } catch (error) {
    if (isCurrent(session) && !signal.aborted) {
      streamError.value = error.message || '加载执行记录失败'
      if (error.status === 503) {
        canReload.value = true
        if (scheduleRetry(session, load)) streamError.value = '执行日志暂时无法读取，正在重试…'
      }
    }
  } finally {
    if (isCurrent(session)) loading.value = false
  }
}

function finish(session, result) {
  if (!isCurrent(session) || !running.value || !isExecutionFinished(result.status)) return
  streaming.value = false
  streamError.value = ''
  stopTick()
  log.value = {
    ...log.value,
    status: result.status,
    message: result.message ?? log.value.message,
    duration_ms: result.duration_ms ?? log.value.duration_ms,
    finished_at: result.finished_at ?? new Date().toISOString(),
    last_seq: lastSeq.value,
    output: output.value,
  }
  emit('finished', log.value)
  scrollToBottom(true)
}

async function confirmResult(session) {
  const signal = beginRequest(session)
  streamError.value = '实时日志连接中断，正在核对执行结果…'
  try {
    const detail = await logsApi.get(session.id, { signal })
    if (!isCurrent(session) || signal.aborted) return
    if (detail.id !== log.value.id || detail.module_id !== log.value.module_id) {
      throw new Error('执行记录不匹配')
    }
    if (detail.last_seq > lastSeq.value && typeof detail.output === 'string') {
      output.value = detail.output
      lastSeq.value = detail.last_seq
    }
    if (isExecutionFinished(detail.status)) {
      finish(session, detail)
    } else {
      streamError.value = '任务仍在执行，实时日志连接已中断'
    }
  } catch (error) {
    if (isCurrent(session) && !signal.aborted) {
      streamError.value = error.message || '暂时无法确认执行结果'
    }
  }
}

function startStream(session) {
  if (!isCurrent(session) || !running.value) return
  const signal = beginRequest(session)
  const active = () => isCurrent(session) && !signal.aborted && running.value
  streaming.value = true
  streamError.value = ''

  function disconnected() {
    if (!active()) return
    session.controller.abort()
    streaming.value = false
    if (!scheduleRetry(session, startStream)) {
      confirmResult(session)
      return
    }
    streamError.value = `连接中断，正在从日志序号 ${lastSeq.value} 补读…`
  }

  streamExecutionLog(session.id, {
    signal,
    lastSeq: lastSeq.value,
    onChunk(text, seq) {
      if (!active() || (seq && seq <= lastSeq.value)) return
      output.value += text
      if (seq) {
        lastSeq.value = seq
        session.retries = 0
      }
      scrollToBottom()
    },
    onDone(payload) {
      if (!active()) return
      if (!isExecutionFinished(payload?.status)) return disconnected()
      finish(session, payload)
    },
    onError: disconnected,
  })
}

function reconnect() {
  if (!activeLoad) return
  activeLoad.retries = 0
  if (log.value) startStream(activeLoad)
  else load(activeLoad)
}

function startTick() {
  stopTick()
  const update = () => {
    if (!log.value?.started_at) {
      elapsedSeconds.value = 0
      return
    }
    const started = new Date(log.value.started_at).getTime()
    elapsedSeconds.value = Number.isFinite(started)
      ? Math.max(0, Math.floor((Date.now() - started) / 1000))
      : 0
  }
  update()
  tickTimer = window.setInterval(update, 1000)
}

function stopTick() {
  if (tickTimer) {
    window.clearInterval(tickTimer)
    tickTimer = null
  }
}

function scrollToBottom(force = false) {
  const session = activeLoad
  nextTick(() => {
    if (session !== activeLoad) return
    const element = terminal.value
    if (!element) return
    const distance = element.scrollHeight - element.scrollTop - element.clientHeight
    if (force || distance < 90) {
      element.scrollTop = element.scrollHeight
    }
  })
}

async function copyOutput() {
  const text = output.value || ''
  if (!text) {
    ElMessage.info('当前没有可复制的日志')
    return
  }
  try {
    await navigator.clipboard.writeText(text)
    ElMessage.success('日志已复制到剪贴板')
  } catch {
    const textarea = document.createElement('textarea')
    textarea.value = text
    textarea.style.position = 'fixed'
    textarea.style.opacity = '0'
    document.body.appendChild(textarea)
    textarea.select()
    try {
      document.execCommand('copy')
      ElMessage.success('日志已复制到剪贴板')
    } catch {
      ElMessage.error('浏览器不允许访问剪贴板')
    } finally {
      document.body.removeChild(textarea)
    }
  }
}

function downloadOutput() {
  const text = output.value || ''
  if (!text) {
    ElMessage.info('当前没有可下载的日志')
    return
  }
  const blob = new Blob([text], { type: 'text/plain;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = `checkin-log-${props.logId || 'unknown'}.txt`
  document.body.appendChild(anchor)
  anchor.click()
  document.body.removeChild(anchor)
  URL.revokeObjectURL(url)
}

function closeDrawer() {
  emit('update:modelValue', false)
}

onMounted(() => {
  window.addEventListener('resize', onResize)
})

onBeforeUnmount(() => {
  window.removeEventListener('resize', onResize)
})
</script>

<style scoped>
.drawer-header {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
  width: 100%;
  padding: 2px 0;
}

.drawer-heading {
  min-width: 0;
}

.drawer-title-row {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-top: 3px;
}

.drawer-title {
  overflow: hidden;
  font-size: 19px;
  font-weight: 740;
  letter-spacing: -0.02em;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.close-btn {
  display: grid;
  width: 34px;
  height: 34px;
  flex: none;
  place-items: center;
  color: #7f899e;
  background: #f5f7fb;
  border: 1px solid var(--line);
  border-radius: 10px;
  font-size: 16px;
  cursor: pointer;
  transition: all 0.16s ease;
}

.close-btn:hover {
  color: var(--ink);
  background: #eef1f7;
}

.drawer-body {
  display: flex;
  flex-direction: column;
  min-height: calc(100vh - 92px);
  padding: 20px 24px;
  background: #f7f9fd;
}

.log-meta-grid {
  display: grid;
  grid-template-columns: repeat(4, 1fr);
  gap: 1px;
  overflow: hidden;
  background: var(--line);
  border: 1px solid var(--line);
  border-radius: 13px;
}

.meta-cell {
  display: flex;
  flex-direction: column;
  gap: 3px;
  padding: 11px 14px;
  background: #fff;
}

.meta-label {
  color: #98a1b4;
  font-size: 10.5px;
  font-weight: 650;
  letter-spacing: 0.04em;
}

.meta-value {
  overflow: hidden;
  color: var(--ink-soft);
  font-size: 12px;
  font-weight: 600;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.mono-value {
  font-family: var(--font-mono);
}

.log-message {
  margin-top: 14px;
}

.terminal-shell {
  display: flex;
  flex: 1;
  flex-direction: column;
  min-height: 280px;
  margin-top: 16px;
  overflow: hidden;
  background: #0b1220;
  border: 1px solid #1b2740;
  border-radius: 15px;
  box-shadow: 0 16px 40px rgba(7, 13, 28, 0.18);
}

.terminal-bar {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 10px 14px;
  background: #0f182b;
  border-bottom: 1px solid #19243a;
}

.terminal-dots {
  display: flex;
  gap: 5px;
}

.terminal-dots i {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: #374561;
}

.terminal-dots i:first-child {
  background: #f87171;
}

.terminal-dots i:nth-child(2) {
  background: #fbbf24;
}

.terminal-dots i:last-child {
  background: #34d399;
}

.terminal-title {
  color: #697896;
  font-family: var(--font-mono);
  font-size: 10.5px;
  letter-spacing: 0.06em;
}

.terminal-state {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  margin-left: auto;
  color: #64748b;
  font-family: var(--font-mono);
  font-size: 9.5px;
  font-weight: 700;
  letter-spacing: 0.1em;
}

.terminal-state i {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: #64748b;
}

.terminal-state.live {
  color: #5eead4;
}

.terminal-state.live i {
  background: #2dd4bf;
  box-shadow: 0 0 8px rgba(45, 212, 191, 0.8);
  animation: pulse-dot 1.2s infinite;
}

.terminal-actions {
  display: flex;
  gap: 3px;
  margin-left: 8px;
}

.term-btn {
  display: grid;
  width: 27px;
  height: 27px;
  place-items: center;
  color: #8ea0be;
  background: transparent;
  border: 0;
  border-radius: 6px;
  font-size: 13px;
  cursor: pointer;
}

.term-btn:hover {
  color: #dbe7ff;
  background: #1b2740;
}

.terminal {
  flex: 1;
  max-height: calc(100vh - 430px);
  min-height: 260px;
  padding: 16px 18px 22px;
  overflow: auto;
  color: #c8d5ea;
  font-family: var(--font-mono);
  font-size: 12px;
  line-height: 1.75;
  scrollbar-color: #2b3a55 transparent;
}

.terminal pre {
  margin: 0;
  color: inherit;
  font-family: inherit;
  font-size: inherit;
  line-height: inherit;
  white-space: pre-wrap;
  word-break: break-word;
}

.terminal-placeholder {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  height: 220px;
  color: #52627f;
  font-family: var(--font-ui);
  font-size: 12.5px;
}

.drawer-footer {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 10px;
  padding-top: 18px;
}

.ghost-btn,
.close-btn-text {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 36px;
  padding: 0 15px;
  border-radius: 9px;
  font-size: 12.5px;
  font-weight: 600;
  cursor: pointer;
}

.ghost-btn {
  color: var(--brand-strong);
  background: #fff;
  border: 1px solid #dedffb;
}

.ghost-btn:hover {
  background: var(--brand-soft);
}

.close-btn-text {
  color: #fff;
  background: #17203a;
  border: 1px solid #17203a;
}

.close-btn-text:hover {
  background: #263149;
}

@media (max-width: 760px) {
  .drawer-body {
    padding: 16px;
  }

  .log-meta-grid {
    grid-template-columns: repeat(2, 1fr);
  }

  .terminal {
    max-height: calc(100vh - 470px);
  }

}
</style>


<style>
.run-log-drawer .el-drawer__header {
  padding: 22px 24px 18px !important;
  margin: 0 !important;
  border-bottom: 1px solid var(--line);
}

.run-log-drawer .el-drawer__body {
  padding: 0 !important;
  overflow: hidden;
}
</style>
