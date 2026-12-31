import { expect, it, vi } from 'vitest'
import { flushPromises, shallowMount } from '@vue/test-utils'
import LogsView from '@/views/LogsView.vue'
import SystemLogsView from '@/views/SystemLogsView.vue'
import http from '@/api/http'
import { triggerLabel } from '@/utils/format'

vi.mock('@/api/http', () => ({ default: { get: vi.fn() } }))

it('选择触发方式时向日志接口传入对应的 trigger，重置后省略该参数', async () => {
  http.get.mockImplementation(async (url) => url === '/modules' ? [] : { items: [], total: 0, pages: 0 })
  const wrapper = shallowMount(LogsView, {
    global: {
      stubs: {
        ElSelect: {
          props: ['modelValue'],
          emits: ['update:modelValue', 'change'],
          methods: {
            select(event) {
              this.$emit('update:modelValue', event.target.value)
              this.$emit('change', event.target.value)
            },
          },
          template: '<select :value="modelValue" @change="select"><slot/></select>',
        },
        ElOption: {
          props: ['label', 'value'],
          template: '<option :value="value">{{ label }}</option>',
        },
      },
    },
  })
  try {
    await flushPromises()
    const filter = wrapper.get('select.trigger-filter')
    for (const trigger of ['test', 'manual', 'schedule', 'retry']) {
      expect(filter.get(`option[value="${trigger}"]`).text()).toBe(triggerLabel(trigger))
      await filter.setValue(trigger)
      await flushPromises()
      expect(http.get).toHaveBeenLastCalledWith('/logs', {
        params: expect.objectContaining({ page: 1, trigger }),
      })
    }
    await wrapper.get('.reset-filters').trigger('click')
    await flushPromises()
    expect(http.get.mock.calls.at(-1)[1].params).not.toHaveProperty('trigger')
  } finally {
    wrapper.unmount()
  }
})


const logViews = [
  ['执行日志', LogsView, '/logs', 'statusFilter', 'running', 'failed'],
  ['系统日志', SystemLogsView, '/system/logs', 'level', 'INFO', 'ERROR'],
]

function mountLogs(view, endpoint) {
  const requests = []
  http.get.mockImplementation(async (url, { params } = {}) => {
    if (url !== endpoint) return url === '/modules' ? [] : {}
    const pending = Promise.withResolvers()
    requests.push({ ...pending, params })
    return pending.promise
  })
  const wrapper = shallowMount(view)
  const vm = wrapper.vm
  const filter = async (field, value) => {
    vm[field] = value
    if (view === LogsView) vm.handleFilterChange()
    else vm.reload()
    await flushPromises()
  }
  return { wrapper, vm, filter, requests }
}

const response = (text, total = 150, pages = 3) => ({ items: [{ text }], total, pages })

it.each(logViews)('%s 只接受当前筛选的列表和总数，较早的 finally 不关闭加载提示', async (_, view, endpoint, field, first, last) => {
  const { wrapper, vm, requests, filter } = mountLogs(view, endpoint)
  try {
    await filter(field, first)
    await filter(field, last)
    expect(requests.map(({ params }) => params.status || params.level)).toEqual([undefined, first, last])
    requests[0].resolve(response('初始'))
    await flushPromises()
    expect(vm.loading).toBe(true)
    requests[2].resolve(response('当前', 102))
    await flushPromises()
    requests[1].resolve(response('旧结果', 999))
    await flushPromises()
    expect(vm.logs).toEqual([{ text: '当前' }])
    expect(vm.total).toBe(102)
    expect(vm.loading).toBe(false)
  } finally {
    wrapper.unmount()
  }
})

it.each(logViews)('%s 翻页后旧请求不得改页码，当前页越界才重新查询', async (_, view, endpoint) => {
  const { wrapper, vm, requests } = mountLogs(view, endpoint)
  try {
    vm.page = 3
    vm.loadLogs()
    requests[0].resolve(response('旧第一页', 1, 1))
    await flushPromises()
    expect(vm.page).toBe(3)
    expect(requests).toHaveLength(2)
    requests[1].resolve(response('越界', 60, 2))
    await flushPromises()
    expect(vm.page).toBe(2)
    expect(vm.loading).toBe(true)
    expect(requests[2].params.page).toBe(2)
    requests[2].resolve(response('末页', 60, 2))
    await flushPromises()
    expect(vm.logs).toEqual([{ text: '末页' }])
    expect(vm.loading).toBe(false)
  } finally {
    wrapper.unmount()
  }
})

it.each(logViews)('%s 在筛选条件已变或组件卸载时忽略迟到响应', async (_, view, endpoint, field, first) => {
  const { wrapper, vm, requests } = mountLogs(view, endpoint)
  vm[field] = first
  requests[0].resolve(response('条件已变'))
  await flushPromises()
  vm.loadLogs()
  wrapper.unmount()
  requests[1].resolve(response('已卸载'))
  await flushPromises()
  expect(vm.logs).toEqual([])
  expect(vm.total).toBe(0)
  expect(requests).toHaveLength(2)
})

it('自动刷新、测试执行筛选和换页交错时只更新新页，卸载后停止刷新', async () => {
  vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
  const { wrapper, vm, requests, filter } = mountLogs(LogsView, '/logs')
  try {
    requests[0].resolve(response('初始'))
    vm.autoRefresh = true
    await flushPromises()
    vi.advanceTimersByTime(10000)
    await filter('triggerFilter', 'test')
    vm.page = 2
    vm.loadLogs()
    expect(requests[3].params).toMatchObject({ page: 2, trigger: 'test' })
    requests[3].resolve(response('测试第二页'))
    requests[2].resolve(response('测试第一页', 10, 1))
    requests[1].resolve(response('自动刷新', 10, 1))
    await flushPromises()
    expect(vm.page).toBe(2)
    expect(vm.logs).toEqual([{ text: '测试第二页' }])
  } finally {
    wrapper.unmount()
    vi.advanceTimersByTime(30000)
    vi.useRealTimers()
  }
  expect(requests).toHaveLength(4)
})


it('10 秒轮询遇到 12 秒请求时保留在途结果，完成后继续刷新', async () => {
  vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
  const { wrapper, vm, requests } = mountLogs(LogsView, '/logs')
  try {
    vm.autoRefresh = true
    await flushPromises()
    vi.advanceTimersByTime(12000)
    expect(requests).toHaveLength(1)
    requests[0].resolve(response('慢查询'))
    await flushPromises()
    expect(vm.logs).toEqual([{ text: '慢查询' }])
    expect(vm.loading).toBe(false)
    vi.advanceTimersByTime(20000)
    expect(requests).toHaveLength(2)
    requests[1].resolve(response('下一次刷新'))
    await flushPromises()
    expect(vm.logs).toEqual([{ text: '下一次刷新' }])
    expect(vm.loading).toBe(false)
  } finally {
    wrapper.unmount()
    vi.useRealTimers()
  }
})
