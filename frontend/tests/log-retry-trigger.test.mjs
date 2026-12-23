import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { triggerLabel } from '../src/utils/format.js'

const view = readFileSync(new URL('../src/views/LogsView.vue', import.meta.url), 'utf8')

test('timeout retries have a label and log filter option', () => {
  assert.equal(triggerLabel('retry'), '超时重试')
  assert.match(view, /label="超时重试" value="retry"/)
})
