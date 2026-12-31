import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { ElMessage } from 'element-plus'
import PushCenterView from '@/views/PushCenterView.vue'
import UnifiedTimeoutSettings from '@/components/UnifiedTimeoutSettings.vue'
import { pushApi } from '@/api'

vi.mock('@/api', () => ({
  pushApi: {
    listRecords: vi.fn(), listBatches: vi.fn(), listDrivers: vi.fn(),
    getUnifiedSettings: vi.fn(), updateUnifiedSettings: vi.fn(),
  },
}))

let wrapper
beforeEach(() => {
  vi.clearAllMocks()
  vi.spyOn(ElMessage, 'success').mockImplementation(() => {})
  vi.spyOn(ElMessage, 'warning').mockImplementation(() => {})
  pushApi.listRecords.mockResolvedValue({ items: [], total: 0 })
  pushApi.listBatches.mockResolvedValue({ items: [] })
  pushApi.listDrivers.mockResolvedValue([])
  pushApi.getUnifiedSettings.mockResolvedValue({ timeout_enabled: false, timeout_time: '23:30' })
})

afterEach(() => {
  wrapper?.unmount()
  vi.restoreAllMocks()
})

it.each([true, false])('distinguishes saved settings from a pending refresh (%s)', async (pending) => {
  const slots = { template: '<section><slot /></section>' }
  wrapper = mount(PushCenterView, {
    global: {
      stubs: {
        RouterLink: true, ElTabs: slots, ElTabPane: slots, ElTable: true,
        ElSelect: true, ElPagination: true, UnifiedTimeoutSettings: true,
      },
    },
  })
  await flushPromises()
  const saved = { timeout_enabled: true, timeout_time: '21:15' }
  pushApi.updateUnifiedSettings.mockResolvedValue({ ...saved, plan_refresh_pending: pending })
  pushApi.getUnifiedSettings.mockResolvedValue(saved)
  const control = wrapper.getComponent(UnifiedTimeoutSettings)
  control.vm.$emit('save', { enabled: true, time: '21:15' })
  await flushPromises()
  expect(pushApi.updateUnifiedSettings).toHaveBeenCalledWith(saved)
  expect(control.props()).toMatchObject({ enabled: true, time: '21:15', saving: false })
  expect(pushApi.getUnifiedSettings).toHaveBeenCalledTimes(pending ? 2 : 1)
  if (pending) {
    expect(ElMessage.warning).toHaveBeenCalledWith(expect.stringContaining('设置已保存，但批次计划刷新失败'))
    expect(ElMessage.success).not.toHaveBeenCalled()
  } else {
    expect(ElMessage.success).toHaveBeenCalledOnce()
    expect(ElMessage.warning).not.toHaveBeenCalled()
  }
})


function openPage() {
  const slots = { template: '<section><slot /></section>' }
  wrapper = mount(PushCenterView, {
    global: {
      stubs: {
        RouterLink: true, ElTabs: slots, ElTabPane: slots, ElTable: true,
        ElSelect: true, ElPagination: true, ElTimePicker: true,
      },
    },
  })
  return wrapper.getComponent(UnifiedTimeoutSettings)
}

it('首次载入未完成或失败时不能提交默认时间，重新读取后可编辑', async () => {
  const first = Promise.withResolvers()
  pushApi.getUnifiedSettings.mockReturnValueOnce(first.promise)
  const control = openPage()
  expect(control.getComponent({ name: 'ElSwitch' }).props('disabled')).toBe(true)
  expect(control.getComponent({ name: 'ElTimePicker' }).props('disabled')).toBe(true)
  control.vm.$emit('save', { enabled: true })
  expect(pushApi.updateUnifiedSettings).not.toHaveBeenCalled()
  first.reject(new Error('read error'))
  await flushPromises()
  expect(control.props('disabled')).toBe(true)
  await wrapper.vm.loadAll()
  expect(control.props('disabled')).toBe(false)
})

it('旧查询晚于保存返回，切换标签不会回退新设置', async () => {
  const control = openPage()
  await flushPromises()
  const old = Promise.withResolvers()
  pushApi.getUnifiedSettings.mockReturnValueOnce(old.promise)
  wrapper.vm.handleTab()
  pushApi.updateUnifiedSettings.mockResolvedValueOnce({ timeout_enabled: true, timeout_time: '22:00' })
  control.vm.$emit('save', { enabled: true, time: '22:00' })
  await flushPromises()
  old.resolve({ timeout_enabled: false, timeout_time: '23:30' })
  await flushPromises()
  expect(control.props()).toMatchObject({ enabled: true, time: '22:00', saving: false })
})

it('保存中刷新标签不覆盖写入，重复保存仅提交一次', async () => {
  const control = openPage()
  await flushPromises()
  const saving = Promise.withResolvers()
  pushApi.updateUnifiedSettings.mockReturnValueOnce(saving.promise)
  control.vm.$emit('save', { enabled: true, time: '22:00' })
  control.vm.$emit('save', { enabled: false, time: '23:30' })
  wrapper.vm.handleTab()
  await flushPromises()
  expect(pushApi.updateUnifiedSettings).toHaveBeenCalledOnce()
  expect(pushApi.getUnifiedSettings).toHaveBeenCalledOnce()
  saving.resolve({ timeout_enabled: true, timeout_time: '22:00' })
  await flushPromises()
  expect(control.props()).toMatchObject({ enabled: true, time: '22:00', saving: false })
})
