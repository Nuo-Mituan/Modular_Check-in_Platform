import { onBeforeUnmount, ref, shallowReactive, watch } from 'vue'
import { isExecutionFinished, logsApi, modulesApi } from '@/api'
import { sameModule } from '@/utils/moduleIdentity'

const MAX_POLLS = 240
const FIRST_POLL_MS = 2000
const MAX_POLL_MS = 30000

export function useModuleRuns(modules, refresh) {
  const runs = shallowReactive(new Map())
  const logDrawerOpen = ref(false)
  const selectedLogId = ref(null)
  const activeLogTitle = ref('执行日志')
  let latestStart = 0
  const exhausted = new Map()

  function sameExecution(run, card) {
    return sameModule(run.target, card) && run.startedAt === card.last_run_at
  }

  function current(run) {
    if (runs.get(run.target.id) !== run) return null
    return modules.value.find(item => sameModule(item, run.target))
  }

  function stop(run) {
    window.clearTimeout(run.timer)
    run.controller?.abort()
    if (runs.get(run.target.id) === run) runs.delete(run.target.id)
  }

  function isRunning(module) {
    return runs.has(module.id) || module.last_status === 'running'
  }

  function matches(run, log) {
    return log?.id === run.logId && log.module_id === run.target.id && log.module_key === run.target.key
  }

  function handleRunFinished(log) {
    const run = runs.get(log?.module_id)
    if (!run || !matches(run, log) || !isExecutionFinished(log.status)) return
    const module = current(run)
    if (!module) return
    stop(run)
    // A completed log is authoritative even if the following catalog refresh fails.
    module.last_status = log.status
    module.last_message = log.message
    if (log.started_at) module.last_run_at = log.started_at
    return refresh()
  }

  function visible(run) {
    return logDrawerOpen.value && selectedLogId.value === run.logId
  }

  function schedule(run) {
    if ((!run.logId && !run.adopted) || visible(run) || run.timer || run.controller || !current(run)) return
    if (run.attempts >= MAX_POLLS) {
      exhausted.set(run.target.id, { target: run.target, startedAt: run.startedAt })
      stop(run)
      refresh()
      return
    }
    const delay = Math.min(MAX_POLL_MS, FIRST_POLL_MS * 2 ** run.attempts)
    run.timer = window.setTimeout(() => poll(run), delay)
  }

  async function poll(run) {
    run.timer = null
    if (visible(run) || !current(run)) return
    run.attempts += 1
    const controller = new AbortController()
    run.controller = controller
    try {
      // Only the newest execution header is needed. Never fetch the output in a loop.
      const data = await logsApi.list(
        { module_id: run.target.id, page: 1, page_size: 1 },
        { signal: controller.signal, silent: true },
      )
      if (!current(run) || controller.signal.aborted) return
      const log = data.items[0]
      if (run.adopted && run.logId == null && log?.module_id === run.target.id
        && log.module_key === run.target.key && Number.isSafeInteger(log.id) && log.id > 0
        && (!run.startedAt || log.started_at === run.startedAt)
        && !(Date.parse(log.started_at) < Date.parse(run.target.created_at))) {
        run.logId = log.id
      }
      if (matches(run, log)) {
        run.startedAt ??= log.started_at
        if (isExecutionFinished(log.status)) await handleRunFinished(log)
      } else if (!log || (log.module_id === run.target.id && log.module_key === run.target.key)) {
        // History may have been cleared or superseded. Never borrow another log's status.
        const refreshed = await refresh()
        if (refreshed && isExecutionFinished(current(run)?.last_status)) stop(run)
      }
    } catch {
      // A transient read failure is not an execution result.
    } finally {
      run.controller = null
      schedule(run)
    }
  }

  async function runNow(module) {
    if (isRunning(module)) return
    const start = ++latestStart
    const { id, key, created_at } = module
    exhausted.delete(id)
    const run = { target: { id, key, created_at }, logId: null, attempts: 0 }
    runs.set(id, run)
    try {
      const result = await modulesApi.run(id)
      const card = current(run)
      if (!card) return
      run.logId = result.log_id
      card.last_status = 'running'
      card.last_run_at = new Date().toISOString()
      if (start === latestStart) {
        selectedLogId.value = run.logId
        activeLogTitle.value = card.name
        logDrawerOpen.value = true
      } else {
        schedule(run)
      }
    } catch {
      stop(run)
    }
  }

  watch([logDrawerOpen, selectedLogId], () => {
    for (const run of runs.values()) schedule(run)
  })
  watch(modules, cards => {
    const byId = new Map(cards.map(card => [card.id, card]))
    for (const [id, run] of exhausted) {
      const card = byId.get(id)
      if (!sameModule(run.target, card) || card.last_status !== 'running'
        || (run.startedAt && card.last_run_at && !sameExecution(run, card))) exhausted.delete(id)
    }
    for (const run of runs.values()) {
      const card = byId.get(run.target.id)
      if (sameModule(card, run.target) && (!run.adopted
        || (sameExecution(run, card) && card.last_status === 'running'))) continue
      if (visible(run)) logDrawerOpen.value = false
      stop(run)
    }
    for (const card of cards) {
      const { id, key, created_at } = card
      if (card.last_status !== 'running' || runs.has(id) || exhausted.has(id)) continue
      const run = { target: { id, key, created_at }, startedAt: card.last_run_at,
        adopted: true, logId: null, attempts: 0 }
      runs.set(id, run)
      schedule(run)
    }
  }, { immediate: true, flush: 'sync' })
  onBeforeUnmount(() => {
    for (const run of runs.values()) stop(run)
  })

  return { logDrawerOpen, selectedLogId, activeLogTitle, isRunning, runNow, handleRunFinished }
}
