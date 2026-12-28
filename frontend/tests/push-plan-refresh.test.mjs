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
