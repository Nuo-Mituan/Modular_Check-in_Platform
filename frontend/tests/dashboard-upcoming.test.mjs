import test from 'node:test'
import assert from 'node:assert/strict'

import { buildDashboardUpcoming } from '../src/utils/dashboardUpcoming.js'

const NOW = Date.parse('2026-06-01T10:00:00Z')

function module(id, name, scheduleAt, overrides = {}) {
  return {
    id,
    key: `module-${id}`,
    name,
    enabled: true,
    icon: String(id),
    icon_source: 'emoji',
    icon_data: '',
    start_time: '10:30',
    end_time: '11:00',
    repeat_cycle: 'daily',
    repeat_sub_value: '',
    current_schedule_at: scheduleAt,
    schedule_status: 'pending',
    execution_group_id: null,
    ...overrides,
  }
}

function executionGroup(id, name, moduleIds, nextAt, overrides = {}) {
  return {
    id,
    name,
    type: 'execution',
    start_time: '10:20',
    end_time: '10:40',
    repeat_cycle: 'daily',
    repeat_sub_value: '',
    icon_module: null,
    module_ids: moduleIds,
    next_scheduled_at: nextAt,
    ...overrides,
  }
}

test('execution group replaces its member modules without duplication', () => {
  const a = module(1, 'A', '2026-06-01T10:30:00Z', { execution_group_id: 7 })
  const b = module(2, 'B', '2026-06-01T10:35:00Z', { execution_group_id: 7 })
  const c = module(3, 'C', '2026-06-01T10:40:00Z', { execution_group_id: 7 })
  const d = module(4, 'D', '2026-06-01T10:50:00Z')
  const group = executionGroup(7, 'X', [1, 2, 3], '2026-06-01T10:20:00Z', {
    icon_module: {
      id: 1,
      key: 'module-1',
      name: 'A',
      icon: '1',
      icon_source: 'emoji',
      icon_data: '',
    },
  })

  const result = buildDashboardUpcoming([a, b, c, d], [group], NOW)

  assert.deepEqual(result.map((item) => item.name), ['X', 'D'])
  assert.equal(result[0].kind, 'group')
  assert.equal(result[0].route, '/groups/7')
  assert.equal(result[0].current_schedule_at, '2026-06-01T10:20:00Z')
  assert.equal(result[0].schedule_status, 'pending')
  assert.equal(result[0].iconModule.id, 1)
  assert.equal(result[1].kind, 'module')
  assert.equal(result[1].route, '/modules/4')
  assert.equal(result.filter((item) => item.kind === 'group').length, 1)
})

test('normal groups do not hide modules and never create group entries', () => {
  const a = module(1, 'A', '2026-06-01T10:30:00Z')
  const normal = {
    id: 9,
    name: 'Normal',
    type: 'normal',
    module_ids: [1],
    next_scheduled_at: '2026-06-01T10:20:00Z',
  }
  const result = buildDashboardUpcoming([a], [normal], NOW)
  assert.deepEqual(result.map((item) => item.name), ['A'])
})

test('execution groups need a future schedule and an enabled member', () => {
  const enabled = module(1, 'Enabled', '2026-06-01T10:30:00Z', {
    execution_group_id: 7,
  })
  const disabled = module(2, 'Disabled', '2026-06-01T10:35:00Z', {
    enabled: false,
    execution_group_id: 8,
  })
  const active = executionGroup(7, 'Active', [1], '2026-06-01T10:25:00Z')
  const allDisabled = executionGroup(8, 'AllDisabled', [2], '2026-06-01T10:26:00Z')
  const past = executionGroup(9, 'Past', [1], '2026-06-01T09:59:00Z')
  const empty = executionGroup(10, 'Empty', [], '2026-06-01T10:27:00Z')

  const result = buildDashboardUpcoming(
    [enabled, disabled],
    [active, allDisabled, past, empty],
    NOW,
  )
  assert.deepEqual(result.map((item) => item.name), ['Active'])
})

test('standalone fallback schedules are sorted together with groups', () => {
  const standalone = module(1, 'Standalone', '2026-06-01T10:25:00Z', {
    schedule_status: 'fallback',
  })
  const other = module(2, 'Other', '2026-06-01T10:32:00Z')
  const group = executionGroup(3, 'Group', [2], '2026-06-01T10:20:00Z', {
    icon_module: { id: 2, key: 'module-2', icon: '2', icon_source: 'emoji' },
  })

  const result = buildDashboardUpcoming([standalone, other], [group], NOW)
  assert.deepEqual(result.map((item) => item.name), ['Group', 'Standalone'])
  assert.equal(result[0].iconModule.key, 'module-2')
  assert.equal(result[1].schedule_status, 'fallback')
})
