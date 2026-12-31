import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'
import { ElMessage } from 'element-plus'
import SettingsView from '@/views/SettingsView.vue'
import { pushApi } from '@/api'

vi.mock('@/api', () => ({
  authApi: {},
  pushApi: { getConfig: vi.fn(), saveConfig: vi.fn(), test: vi.fn() },
  systemApi: { getLogSettings: async () => ({}), getChromeSettings: async () => ({ chrome_major_version: 156 }) },
}))

const original = {
  channel: 'custom', config: { label: 'original', key: '***' },
  title_template: 'title', body_template: 'body',
}
let wrapper
let vm
beforeEach(async () => {
  vi.resetAllMocks()
  for (const method of ['warning', 'success', 'error']) vi.spyOn(ElMessage, method).mockImplementation(() => {})
  pushApi.getConfig.mockResolvedValue({
    ...original,
    channels: [
      { channel: 'custom', fields: [{ key: 'label' }, { key: 'key', required: true, secret: true }] },
      { channel: 'other', fields: [{ key: 'other' }] },
    ],
  })
  pushApi.test.mockResolvedValue({ sent: true })
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/', component: SettingsView }] })
  wrapper = mount(SettingsView, { global: { plugins: [createPinia(), router] } })
  await flushPromises()
  vm = wrapper.vm
})
afterEach(() => {
  wrapper?.unmount()
  vi.restoreAllMocks()
})

it('连续发送测试与保存共用一次提交，发送返回前不释放按钮', async () => {
  const saved = Promise.withResolvers()
  const sent = Promise.withResolvers()
  pushApi.saveConfig.mockReturnValue(saved.promise)
  pushApi.test.mockReturnValue(sent.promise)
  const [, test, save] = wrapper.findAll('.push-buttons button')
  await Promise.all([test.trigger('click'), test.trigger('click'), save.trigger('click')])
  expect(pushApi.saveConfig).toHaveBeenCalledExactlyOnceWith(original)
  expect(save.element.disabled).toBe(true)
  saved.resolve(original)
  await flushPromises()
  vm.testPush()
  vm.savePush()
  expect(pushApi.test).toHaveBeenCalledOnce()
  expect(pushApi.saveConfig).toHaveBeenCalledOnce()
  sent.resolve({ sent: true })
  await flushPromises()
  expect(vm.testingPush || vm.savingPush).toBe(false)
  expect(save.element.disabled).toBe(false)
})

it('保存期间编辑的渠道字段、标题和正文都保留，未改凭据使用返回的掩码', async () => {
  const saved = Promise.withResolvers()
  pushApi.saveConfig.mockReturnValueOnce(saved.promise)
  vm.pushForm.config.key = 'new'
  const saving = vm.savePush()
  vm.testPush()
  vm.pushForm.title_template = 'edited title'
  vm.pushForm.body_template = 'edited body'
  vm.pushForm.config.label = ''
  saved.resolve({ ...original, config: { label: 'normalized', key: '***masked' } })
  await saving
  expect(pushApi.saveConfig).toHaveBeenCalledExactlyOnceWith({ ...original, config: { label: 'original', key: 'new' } })
  expect(pushApi.test).not.toHaveBeenCalled()
  expect(vm.pushForm).toMatchObject({
    channel: 'custom', title_template: 'edited title', body_template: 'edited body',
    config: { label: '', key: '***masked' },
  })
})

it('保存后切换到其他渠道时，旧响应不能覆盖新渠道的草稿', async () => {
  const saved = Promise.withResolvers()
  pushApi.saveConfig.mockReturnValueOnce(saved.promise)
  const saving = vm.savePush()
  vm.pushForm.channel = 'other'
  vm.pushForm.config = { other: 'draft' }
  saved.resolve(original)
  await saving
  expect(vm.pushForm).toMatchObject({ channel: 'other', config: { other: 'draft' } })
})

it('校验、保存或测试失败均可重试，保存失败不发送', async () => {
  vm.pushForm.config.key = ''
  await vm.testPush()
  expect(pushApi.saveConfig).not.toHaveBeenCalled()
  vm.pushForm.config.key = 'ok'
  pushApi.saveConfig.mockRejectedValueOnce(new Error('save failed')).mockResolvedValue(original)
  await vm.testPush()
  expect(pushApi.test).not.toHaveBeenCalled()
  pushApi.test.mockRejectedValueOnce(new Error('send failed'))
  await vm.testPush()
  await vm.testPush()
  expect(pushApi.test).toHaveBeenCalledTimes(2)
  expect(vm.savingPush || vm.testingPush).toBe(false)
})
