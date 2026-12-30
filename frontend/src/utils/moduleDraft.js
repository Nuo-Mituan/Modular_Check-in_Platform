import { createAccount, fillAccountParams } from './accounts'

function singleParams(detail) {
  const params = {}
  for (const spec of detail.param_schema || []) {
    const value = detail.params?.[spec.key]
    if (spec.type === 'switch') {
      params[spec.key] = Boolean(value ?? spec.default)
    } else if (value == null || value === '') {
      params[spec.key] = spec.default ?? (spec.type === 'number' ? undefined : '')
    } else {
      params[spec.key] = value
    }
  }
  return params
}

export function draftFromDetail(detail) {
  const schema = detail.param_schema || []
  const accounts = detail.multi_account ? (detail.accounts || []).map(account => ({
    id: account.id,
    label: account.label || '',
    params: fillAccountParams(schema, account.params || {}),
  })) : []
  if (detail.multi_account && !accounts.length) accounts.push(createAccount(schema))
  return {
    start_time: detail.start_time || '08:00',
    end_time: detail.end_time || '10:00',
    repeat_cycle: detail.repeat_cycle || 'daily',
    repeat_sub_value: detail.repeat_sub_value || detail.default_repeat_sub_value || '',
    execution_timeout_seconds: detail.execution_timeout_seconds ?? 300,
    push_independent: Boolean(detail.push_independent),
    push_unified: Boolean(detail.push_unified),
    ...(detail.multi_account ? { accounts } : { params: singleParams(detail) }),
  }
}

// Parameter controls emit scalar values. Keep changed values, including false, zero and clears.
function mergeFields(saved, submitted, current) {
  return Object.fromEntries(Object.entries(saved).map(([key, value]) => [
    key, Object.is(current[key], submitted[key]) ? value : current[key],
  ]))
}

export function mergeSavedDraft(saved, submitted, current) {
  const { accounts, params, ...settings } = saved
  const next = mergeFields(settings, submitted, current)
  // The sub-option is only meaningful for its selected cycle.
  if (current.repeat_cycle !== submitted.repeat_cycle) next.repeat_sub_value = current.repeat_sub_value
  if (params && submitted.params) {
    next.params = mergeFields(params, submitted.params, current.params)
  } else if (accounts && submitted.accounts) {
    const original = new Map(submitted.accounts.map(account => [account.id, account]))
    const confirmed = new Map(accounts.map(account => [account.id, account]))
    // The live list owns membership and order. The response supplies normalized values by ID.
    next.accounts = current.accounts.map(account => {
      const before = original.get(account.id)
      const after = confirmed.get(account.id)
      if (!before || !after) return account
      return {
        id: account.id,
        label: account.label === before.label ? after.label : account.label,
        params: mergeFields(after.params, before.params, account.params),
      }
    })
  } else {
    // The server changed the form type. Old fields have no corresponding controls.
    return saved
  }
  return next
}
