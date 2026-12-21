import test from 'node:test'
import assert from 'node:assert/strict'

import { groupNextExecutionValue } from '../src/utils/groupSchedule.js'

const format = (value) => `formatted:${value}`

test('group next execution shows scheduled time when a next plan exists', () => {
  assert.equal(
    groupNextExecutionValue(
      { next_scheduled_at: '2026-12-22T00:05:00Z', executed_today: true },
      format,
    ),
    'formatted:2026-12-22T00:05:00Z',
  )
})

test('group next execution shows executed today when no next plan exists', () => {
  assert.equal(
    groupNextExecutionValue(
      { next_scheduled_at: null, executed_today: true },
      format,
    ),
    '已执行',
  )
})

test('group next execution keeps unscheduled label before any execution', () => {
  assert.equal(
    groupNextExecutionValue(
      { next_scheduled_at: null, executed_today: false },
      format,
    ),
    '未安排',
  )
})
