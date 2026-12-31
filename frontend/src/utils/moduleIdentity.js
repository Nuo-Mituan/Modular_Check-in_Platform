// A database ID can be reused after deleting and reinstalling a module.
export function sameModule(left, right) {
  return left != null && right != null && left.id === right.id
    && left.key === right.key && left.created_at === right.created_at
}


const planFields = [
  'enabled', 'load_error', 'current_schedule_at', 'schedule_period_start',
  'schedule_status', 'schedule_source', 'schedule_fallback_used', 'schedule_note',
]

export function mergePlan(target, source) {
  for (const key of planFields) {
    if (source[key] !== undefined) target[key] = source[key]
  }
}

export function mergeExecution(target, source) {
  const current = Date.parse(target.last_run_at)
  const next = Date.parse(source.last_run_at)
  if (Number.isFinite(current) && (!Number.isFinite(next) || next < current)) return
  const finished = target.last_status === 'success' || target.last_status === 'failed'
  if (finished && !(next > current) && source.last_status === 'running') return
  for (const key of ['last_run_at', 'last_status', 'last_message']) {
    if (source[key] !== undefined) target[key] = source[key]
  }
}
