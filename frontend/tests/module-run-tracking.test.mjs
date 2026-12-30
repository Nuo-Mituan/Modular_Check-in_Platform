import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { createPinia } from 'pinia'
import { flushPromises, mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import dayjs from 'dayjs'
import relativeTime from 'dayjs/plugin/relativeTime'
import ModulesView from '@/views/ModulesView.vue'
import RunLogDrawer from '@/components/RunLogDrawer.vue'
import { groupsApi, logsApi, modulesApi, streamExecutionLog } from '@/api'

vi.mock('@/api', async original => ({
  ...await original(),
  groupsApi: { list: vi.fn() },
  modulesApi: { list: vi.fn(), run: vi.fn() },
  logsApi: { list: vi.fn(), get: vi.fn() },
  streamExecutionLog: vi.fn(),
}))

const item = (id, last_status = null) => ({
  id, key: 'm' + id, created_at: '2026-03-01T00:00:00Z', name: '模块' + id,
  enabled: true, start_time: '08:00', end_time: '10:00', repeat_cycle: 'daily', last_status,
})
const log = (id, status) => ({
  id: id * 10, module_id: id, module_key: 'm' + id, module_name: '模块' + id, status,
})
const page = (...items) => ({ items, total: items.length, pages: items.length })
let wrapper
let server
const drawer = () => wrapper.getComponent(RunLogDrawer)
const card = id => wrapper.findAll('.module-card')[id - 1]
const button = id => card(id).findAll('.card-action')[1]
const status = id => card(id).get('.last-run-value').text()
async function run(id) {
  await button(id).trigger('click')
  await flushPromises()
}
async function close() {
  drawer().vm.$emit('update:modelValue', false)
  await flushPromises()
}
async function tick(ms = 2000) {
  await vi.advanceTimersByTimeAsync(ms)
  await flushPromises()
}

beforeEach(async () => {
  vi.resetAllMocks()
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  dayjs.extend(relativeTime)
  server = [item(1), item(2)]
  groupsApi.list.mockResolvedValue([])
  modulesApi.list.mockImplementation(async () => server.map(row => ({ ...row })))
  modulesApi.run.mockImplementation(async id => {
    server[id - 1].last_status = 'running'
    return { log_id: id * 10 }
  })
  logsApi.get.mockImplementation(async id => log(id / 10, 'running'))
  logsApi.list.mockImplementation(async ({ module_id: id }) => page(log(id, server[id - 1].last_status)))
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/modules', component: ModulesView }] })
  await router.push('/modules')
  wrapper = mount(ModulesView, {
    global: {
      plugins: [router, createPinia()],
      stubs: {
        ElDialog: true, ElDropdown: true, ModuleIcon: true, RandomScheduleField: true,
        ElDrawer: { template: '<div><slot/></div>' },
      },
    },
  })
  await flushPromises()
})

afterEach(() => {
  wrapper?.unmount()
  vi.useRealTimers()
  vi.restoreAllMocks()
})

it.each([['success', '成功'], ['failed', '失败']])('关闭抽屉后只轮询摘要，结果 %s 恢复卡片和按钮', async (final, label) => {
  await run(1)
  await tick(5000)
  expect(logsApi.list).not.toHaveBeenCalled()
  const stream = streamExecutionLog.mock.calls[0][1]
  await close()
  expect(stream.signal.aborted).toBe(true)
  await tick()
  expect(logsApi.list).toHaveBeenCalledOnce()
  expect(logsApi.list.mock.calls[0][0]).toMatchObject({ module_id: 1, page_size: 1 })
  expect(button(1).element.disabled).toBe(true)
  server[0].last_status = final
  await tick(5000)
  expect(status(1)).toContain(label)
  expect(button(1).element.disabled).toBe(false)
  await tick(60000)
  expect(logsApi.list).toHaveBeenCalledTimes(2)
  expect(logsApi.get).toHaveBeenCalledOnce()
  expect(modulesApi.list).toHaveBeenCalledTimes(2)
})

it('切换抽屉时前一模块继续跟踪，新模块从 SSE 收到终态后独立刷新', async () => {
  await run(1)
  await run(2)
  expect(drawer().props('logId')).toBe(20)
  server[0].last_status = 'failed'
  await tick()
  expect(status(1)).toContain('失败')
  expect(button(1).element.disabled).toBe(false)
  expect(button(2).element.disabled).toBe(true)
  expect(logsApi.list.mock.calls.map(([p]) => p.module_id)).toEqual([1])
  server[1].last_status = 'success'
  streamExecutionLog.mock.calls[1][1].onDone({ status: 'success' })
  await flushPromises()
  expect(status(2)).toContain('成功')
  expect(button(2).element.disabled).toBe(false)
  await close()
  await tick(30000)
  expect(logsApi.list).toHaveBeenCalledOnce()
})

it('多个后台执行同时结束，较早的列表响应不覆盖后一个完成结果', async () => {
  await run(1)
  await run(2)
  await close()
  const first = Promise.withResolvers()
  modulesApi.list.mockReturnValueOnce(first.promise)
  server[0].last_status = 'success'
  server[1].last_status = 'failed'
  await tick()
  first.resolve([item(1, 'success'), item(2, 'running')])
  await flushPromises()
  expect(status(1)).toContain('成功')
  expect(status(2)).toContain('失败')
  expect(button(1).element.disabled || button(2).element.disabled).toBe(false)
})

it('后台请求在途时不重叠，页面卸载取消请求并停止后续轮询', async () => {
  await run(1)
  const pending = Promise.withResolvers()
  logsApi.list.mockReturnValueOnce(pending.promise)
  await close()
  await tick(60000)
  expect(logsApi.list).toHaveBeenCalledOnce()
  const signal = logsApi.list.mock.calls[0][1].signal
  wrapper.unmount()
  wrapper = null
  expect(signal.aborted).toBe(true)
  pending.resolve(page(log(1, 'success')))
  await tick(60000)
  expect(logsApi.list).toHaveBeenCalledOnce()
  expect(modulesApi.list).toHaveBeenCalledOnce()
})

it('后台读取暂时失败后重试，已清理的记录改用模块已提交的状态', async () => {
  await run(1)
  await close()
  logsApi.list.mockRejectedValueOnce(Object.assign(new Error('retry'), { status: 503 })).mockResolvedValueOnce(page())
  await tick()
  expect(button(1).element.disabled).toBe(true)
  server[0].last_status = 'success'
  await tick(5000)
  expect(status(1)).toContain('成功')
  expect(button(1).element.disabled).toBe(false)
})

it('错误的模块、日志编号或非终态通知不得完成当前任务', async () => {
  await run(1)
  for (const wrong of [log(2, 'success'), log(1, 'running'), { ...log(1, 'success'), id: 88 },
    { ...log(1, 'failed'), module_key: 'replaced' }]) drawer().vm.$emit('finished', wrong)
  await flushPromises()
  expect(modulesApi.list).toHaveBeenCalledOnce()
  await close()
  logsApi.list.mockResolvedValueOnce(page({ ...log(1, 'failed'), module_key: 'replaced' }))
  await tick()
  expect(button(1).element.disabled).toBe(true)
  server[0].last_status = 'success'
  await tick(5000)
  expect(status(1)).toContain('成功')
})

it('同编号模块替换后旧轮询不刷新新卡片', async () => {
  await run(1)
  await close()
  const pending = Promise.withResolvers()
  logsApi.list.mockReturnValueOnce(pending.promise)
  await tick()
  server[0] = { ...item(1, 'success'), created_at: '2026-04-01T00:00:00Z' }
  await wrapper.vm.load(true)
  pending.resolve(page(log(1, 'failed')))
  await tick(60000)
  expect(logsApi.list).toHaveBeenCalledOnce()
  expect(logsApi.list.mock.calls[0][1].signal.aborted).toBe(true)
  expect(status(1)).toContain('成功')
  expect(button(1).element.disabled).toBe(false)
  expect(modulesApi.list).toHaveBeenCalledTimes(2)
})

it('先提交的启动响应迟到时不抢占当前抽屉，仍能刷新自己的卡片', async () => {
  const late = Promise.withResolvers()
  modulesApi.run.mockReturnValueOnce(late.promise)
  await run(1)
  await run(2)
  server[0].last_status = 'success'
  late.resolve({ log_id: 10 })
  await flushPromises()
  expect(drawer().props('logId')).toBe(20)
  await tick()
  expect(status(1)).toContain('成功')
  expect(button(1).element.disabled).toBe(false)
})

it('达到轮询次数上限后只核对一次列表，不把仍在运行的任务标成失败', async () => {
  await run(1)
  await close()
  await tick(24 * 60 * 60 * 1000)
  const count = logsApi.list.mock.calls.length
  expect(count).toBeGreaterThan(1)
  expect(count).toBeLessThanOrEqual(240)
  expect(modulesApi.list).toHaveBeenCalledTimes(2)
  expect(status(1)).toContain('执行中')
  await tick(120000)
  expect(logsApi.list).toHaveBeenCalledTimes(count)
})
