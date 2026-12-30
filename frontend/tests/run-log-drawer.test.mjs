import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import RunLogDrawer from '@/components/RunLogDrawer.vue'
import { logsApi, streamExecutionLog } from '@/api'

vi.mock('@/api', async (original) => ({
  ...await original(),
  logsApi: { get: vi.fn() },
  streamExecutionLog: vi.fn(),
}))

let wrapper
const detail = (id, extra = {}) => ({
  id, module_id: id + 10, module_name: '模块' + id, status: 'running',
  output: '正文' + id, last_seq: id * 10, ...extra,
})
const latest = () => streamExecutionLog.mock.calls.at(-1)[1]
const output = () => wrapper.get('.terminal pre').text()

function mountDrawer(props = {}) {
  wrapper = mount(RunLogDrawer, {
    props: { modelValue: false, logId: 1, ...props },
    global: {
      stubs: {
        ElDrawer: { template: '<div><slot name="header"/><slot/></div>' },
        ElAlert: { props: ['title'], template: '<div>{{ title }}</div>' },
      },
    },
  })
}

async function open() {
  mountDrawer()
  await wrapper.setProps({ modelValue: true })
  await flushPromises()
}

async function exhaustRetries() {
  for (const delay of [1000, 2000, 3000]) {
    latest().onError(new Error('断开'))
    await vi.advanceTimersByTimeAsync(delay)
  }
  latest().onError(new Error('断开'))
  await flushPromises()
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval'] })
  vi.resetAllMocks()
  logsApi.get.mockImplementation(async (id) => detail(id))
})

afterEach(() => {
  wrapper?.unmount()
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

const unavailable = () => Object.assign(new Error('执行日志暂时无法读取，请稍后重试'), { status: 503 })

it('首次读取 503 后重试详情，空流与终态补读中断均从已交付的游标恢复', async () => {
  const api = await vi.importActual('@/api')
  streamExecutionLog.mockImplementation(api.streamExecutionLog)
  logsApi.get.mockRejectedValueOnce(unavailable())
    .mockResolvedValueOnce(detail(1, { output: '', last_seq: 0 }))
  const chunk = 'event: chunk\ndata: {"seq":1,"text":"已保存"}\n\n'
  const done = 'event: done\ndata: {"status":"success","last_seq":1}\n\n'
  vi.stubGlobal('fetch', vi.fn()
    .mockResolvedValueOnce(new Response(''))
    .mockResolvedValueOnce(new Response(chunk))
    .mockResolvedValueOnce(new Response(chunk + done)))
  await open()
  expect(wrapper.text()).toContain('暂时无法读取')
  expect(wrapper.find('.terminal').exists()).toBe(false)
  for (const seq of [0, 0, 1]) {
    expect(wrapper.emitted('finished')).toBeUndefined()
    await vi.advanceTimersByTimeAsync(1000)
    await flushPromises()
    expect(latest().lastSeq).toBe(seq)
  }
  expect(fetch).toHaveBeenLastCalledWith('/api/logs/1/stream?last_seq=1', expect.objectContaining({
    headers: expect.objectContaining({ 'Last-Event-ID': '1' }),
  }))
  expect(output()).toBe('已保存')
  expect(wrapper.emitted('finished')).toHaveLength(1)
  expect(vi.getTimerCount()).toBe(0)
})

it('详情 503 只自动重试三次，手动加载可以恢复已完成的详情', async () => {
  logsApi.get.mockRejectedValue(unavailable())
  await open()
  for (const delay of [1000, 2000, 3000, 5000]) {
    await vi.advanceTimersByTimeAsync(delay)
  }
  expect(logsApi.get).toHaveBeenCalledTimes(4)
  expect(vi.getTimerCount()).toBe(0)
  logsApi.get.mockResolvedValueOnce(detail(1, { status: 'success' }))
  await wrapper.get('.empty-state button').trigger('click')
  await flushPromises()
  expect(output()).toBe('正文1')
  expect(wrapper.emitted('finished')).toBeUndefined()
})

it('切换记录取消待重试的详情，404 不触发重试', async () => {
  logsApi.get.mockRejectedValueOnce(unavailable())
    .mockRejectedValueOnce(Object.assign(new Error('执行记录不存在'), { status: 404 }))
  await open()
  expect(wrapper.text()).toContain('正在重试')
  await wrapper.setProps({ logId: 2 })
  await vi.advanceTimersByTimeAsync(8000)
  expect(logsApi.get).toHaveBeenCalledTimes(2)
  expect(wrapper.text()).toContain('执行记录不存在')
  expect(wrapper.find('.empty-state button').exists()).toBe(false)
  expect(vi.getTimerCount()).toBe(0)
})

it('只收到正文就断流时仍显示执行中，从已显示的游标恢复，去重后只完成一次', async () => {
  const api = await vi.importActual('@/api')
  streamExecutionLog.mockImplementation(api.streamExecutionLog)
  const chunk = 'event: chunk\ndata: {"seq":18,"text":"甲"}\n\n'
  const done = 'event: done\ndata: {"status":"success","last_seq":23,"duration_ms":20}\n\n'
  vi.stubGlobal('fetch', vi.fn()
    .mockResolvedValueOnce(new Response(chunk))
    .mockResolvedValueOnce(new Response(chunk + 'event: chunk\ndata: {"seq":23,"text":"乙"}\n\n' + done + done)))
  await open()
  expect(output()).toBe('正文1甲')
  expect(wrapper.get('.status-pill').text()).toBe('执行中')
  expect(wrapper.get('.terminal-state').text()).not.toBe('FINISHED')
  expect(wrapper.emitted('finished')).toBeUndefined()
  await vi.advanceTimersByTimeAsync(1000)
  await flushPromises()
  expect(latest().lastSeq).toBe(18)
  expect(output()).toBe('正文1甲乙')
  expect(wrapper.emitted('finished')).toEqual([[expect.objectContaining({
    id: 1, status: 'success', duration_ms: 20, last_seq: 23, output: '正文1甲乙',
  })]])
  expect(vi.getTimerCount()).toBe(0)
})

it.each(['unknown', 'running'])('未确认的 done 状态 %s 进入重连，旧连接的回调全部失效', async (status) => {
  await open()
  const first = latest()
  first.onChunk('甲', 21)
  first.onDone({ status })
  expect(wrapper.emitted('finished')).toBeUndefined()
  await vi.advanceTimersByTimeAsync(1000)
  const second = latest()
  expect(second.lastSeq).toBe(21)
  first.onChunk('旧连接', 99)
  first.onSeq?.(99)
  first.onDone({ status: 'failed' })
  first.onError(new Error('旧错误'))
  second.onChunk('乙', 35)
  second.onDone({ status: 'success', last_seq: 35 })
  second.onDone({ status: 'failed' })
  await vi.advanceTimersByTimeAsync(4000)
  expect(output()).toBe('正文1甲乙')
  expect(wrapper.emitted('finished')).toHaveLength(1)
  expect(wrapper.get('.status-pill').text()).toBe('成功')
  expect(streamExecutionLog).toHaveBeenCalledTimes(2)
})

it.each(['success', 'failed'])('重连耗尽时通过详情确认 %s 并补齐正文', async (status) => {
  await open()
  const final = detail(1, { status, message: '已结束', output: '正文1尾部', last_seq: 38 })
  logsApi.get.mockResolvedValueOnce(final)
  await exhaustRetries()
  expect(output()).toBe(final.output)
  expect(wrapper.emitted('finished')).toEqual([[expect.objectContaining(final)]])
  expect(streamExecutionLog).toHaveBeenCalledTimes(4)
  expect(vi.getTimerCount()).toBe(0)
})

it('详情仍在执行时允许手动重连，保留较新的正文和游标', async () => {
  await open()
  latest().onChunk('新内容', 39)
  await exhaustRetries()
  expect(logsApi.get).toHaveBeenCalledTimes(2)
  expect(wrapper.emitted('finished')).toBeUndefined()
  expect(output()).toBe('正文1新内容')
  await wrapper.get('.ghost-btn').trigger('click')
  expect(latest().lastSeq).toBe(39)
  latest().onDone({ status: 'failed', message: '执行失败' })
  await flushPromises()
  expect(wrapper.get('.status-pill').text()).toBe('失败')
  expect(wrapper.emitted('finished')).toHaveLength(1)
})

it('打开与设置 ID 同一次变更只加载一次，忽略切换前迟到的详情', async () => {
  const old = Promise.withResolvers()
  logsApi.get.mockReturnValueOnce(old.promise)
  mountDrawer({ logId: null })
  await wrapper.setProps({ modelValue: true, logId: 1 })
  expect(logsApi.get).toHaveBeenCalledTimes(1)
  const request = logsApi.get.mock.calls[0][1]
  await wrapper.setProps({ logId: 2 })
  expect(request.signal.aborted).toBe(true)
  await flushPromises()
  old.resolve(detail(1, { status: 'failed', last_seq: 77 }))
  await flushPromises()
  expect(output()).toBe('正文2')
  expect(wrapper.get('.status-pill').text()).toBe('实时输出中')
  expect(streamExecutionLog).toHaveBeenCalledExactlyOnceWith(2, expect.objectContaining({ lastSeq: 20 }))
  expect(latest().signal.aborted).toBe(false)
})

it('首次挂载已打开时读取一次已完成的历史，不启动实时连接', async () => {
  logsApi.get.mockResolvedValueOnce(detail(1, { status: 'success' }))
  mountDrawer({ modelValue: true })
  await flushPromises()
  expect(output()).toBe('正文1')
  expect(logsApi.get).toHaveBeenCalledTimes(1)
  expect(streamExecutionLog).not.toHaveBeenCalled()
  expect(wrapper.emitted('finished')).toBeUndefined()
})

it('快速切换 1 → 2 → 1 后，第一次的流和定时器均不可更新新加载', async () => {
  await open()
  const first = latest()
  first.onError(new Error('断开'))
  await wrapper.setProps({ logId: 2 })
  await flushPromises()
  const second = latest()
  await wrapper.setProps({ logId: 1 })
  await flushPromises()
  for (const stale of [first, second]) {
    expect(stale.signal.aborted).toBe(true)
    stale.onSeq?.(90)
    stale.onChunk('错位', 91)
    stale.onDone({ status: 'failed' })
    stale.onError(new Error('过时的错误'))
  }
  await vi.advanceTimersByTimeAsync(5000)
  expect(streamExecutionLog).toHaveBeenCalledTimes(3)
  expect(wrapper.emitted('finished')).toBeUndefined()
  latest().onChunk('正确', 12)
  await flushPromises()
  expect(output()).toBe('正文1正确')
  expect(wrapper.text()).not.toContain('过时的错误')
})

it.each(['close', 'unmount'])('核对终态时 %s 会中止详情，忽略延迟返回并清理定时器', async (action) => {
  const pending = Promise.withResolvers()
  await open()
  logsApi.get.mockReturnValueOnce(pending.promise)
  await exhaustRetries()
  const request = logsApi.get.mock.calls.at(-1)[1]
  const drawer = wrapper
  if (action === 'close') await wrapper.setProps({ modelValue: false })
  else {
    wrapper.unmount()
    wrapper = null
  }
  expect(request.signal.aborted).toBe(true)
  pending.resolve(detail(1, { status: 'success' }))
  await flushPromises()
  expect(drawer.emitted('finished')).toBeUndefined()
  expect(vi.getTimerCount()).toBe(0)
})


it('收到新的正文后重置连续重连次数，重复片段不推进游标', async () => {
  await open()
  for (const seq of [12, 19, 25, 31]) {
    const stream = latest()
    stream.onChunk('进度', seq)
    stream.onChunk('重复', seq)
    stream.onError(new Error('中断'))
    await vi.advanceTimersByTimeAsync(1000)
    expect(latest().lastSeq).toBe(seq)
  }
  expect(output()).toBe('正文1进度进度进度进度')
  expect(logsApi.get).toHaveBeenCalledTimes(1)
  expect(wrapper.emitted('finished')).toBeUndefined()
})

it('手动重连取代尚未返回的详情核对，迟到的终态不会覆盖新连接', async () => {
  await open()
  const pending = Promise.withResolvers()
  logsApi.get.mockReturnValueOnce(pending.promise)
  await exhaustRetries()
  const request = logsApi.get.mock.calls.at(-1)[1]
  await wrapper.get('.ghost-btn').trigger('click')
  expect(request.signal.aborted).toBe(true)
  latest().onChunk('新片段', 19)
  pending.resolve(detail(1, { status: 'failed', last_seq: 90, output: '过时的核对' }))
  await flushPromises()
  expect(output()).toBe('正文1新片段')
  expect(wrapper.emitted('finished')).toBeUndefined()
  latest().onDone({ status: 'success', last_seq: 19 })
  expect(wrapper.emitted('finished')).toHaveLength(1)
})

it('关闭后再打开同一日志时，首次读取的迟到错误不能隐藏当前加载状态', async () => {
  const old = Promise.withResolvers()
  const fresh = Promise.withResolvers()
  logsApi.get.mockReturnValueOnce(old.promise).mockReturnValueOnce(fresh.promise)
  await open()
  await wrapper.setProps({ modelValue: false })
  await wrapper.setProps({ modelValue: true })
  old.reject(new Error('旧请求错误'))
  await flushPromises()
  expect(wrapper.find('.empty-state').exists()).toBe(false)
  fresh.resolve(detail(1, { output: '当前内容', last_seq: 34 }))
  await flushPromises()
  expect(output()).toBe('当前内容')
  expect(latest().lastSeq).toBe(34)
  expect(wrapper.text()).not.toContain('旧请求错误')
})
