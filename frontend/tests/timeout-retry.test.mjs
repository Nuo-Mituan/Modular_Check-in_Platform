import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { triggerLabel } from '../src/utils/format.js'

test('execution history labels and filters timeout retries separately', () => {
  const view = readFileSync(new URL('../src/views/LogsView.vue', import.meta.url), 'utf8')
  assert.equal(triggerLabel('retry'), '超时重试')
  assert.match(view, /label="超时重试" value="retry"/)
})
