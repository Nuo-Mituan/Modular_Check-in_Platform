import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia } from 'pinia'
import { flushPromises, mount } from '@vue/test-utils'
import ModuleChromeSync from '@/components/ModuleChromeSync.vue'
import { useChromeStore } from '@/stores/chrome'
import { modulesApi, systemApi } from '@/api'

vi.mock('@/api', () => ({
  modulesApi: { getChromeSync: vi.fn(), updateChromeSync: vi.fn(), get: vi.fn() },
  systemApi: { getChromeSettings: vi.fn() },
}))

const state = (enabled, version) => ({ supported: true, enabled, chrome_version: version })
let wrapper
let store
const toggle = () => wrapper.get('[role="switch"]')

async function openSwitch() {
  const pinia = createPinia()
  store = useChromeStore(pinia)
  wrapper = mount(ModuleChromeSync, {
    props: { moduleId: 1, supported: true },
    global: { plugins: [pinia] },
  })
  await flushPromises()
}

beforeEach(() => {
  vi.resetAllMocks()
  systemApi.getChromeSettings.mockResolvedValue({ chrome_major_version: 156 })
  modulesApi.getChromeSync.mockResolvedValue(state(false, 155))
})

afterEach(() => wrapper?.unmount())

describe('模块 Chrome 同步开关', () => {
  it('首次开启、关闭、再开启都按保存响应更新开关和父表单', async () => {
    await openSwitch()
    for (const [enabled, version] of [[true, 156], [false, 156], [true, 160]]) {
      modulesApi.updateChromeSync.mockResolvedValueOnce(state(enabled, version))
      await toggle().trigger('click')
      await flushPromises()
      expect(modulesApi.updateChromeSync).toHaveBeenLastCalledWith(1, { enabled })
      expect(toggle().attributes('aria-checked')).toBe(String(enabled))
      expect(wrapper.emitted('update:enabled').at(-1)).toEqual([enabled])
      expect(wrapper.emitted('version').at(-1)).toEqual([version])
    }
  })

  it('只展示服务端已确认的状态，保存失败后允许重试', async () => {
    const saving = Promise.withResolvers()
    modulesApi.updateChromeSync.mockReturnValueOnce(saving.promise)
    await openSwitch()
    await toggle().trigger('click')
    await flushPromises()
    expect(toggle().element.disabled).toBe(true)
    expect(toggle().attributes('aria-checked')).toBe('false')
    saving.reject(new Error('保存失败'))
    await flushPromises()
    expect(toggle().element.disabled).toBe(false)
    expect(wrapper.emitted('update:enabled').at(-1)).toEqual([false])
    expect(wrapper.emitted('version').at(-1)).toEqual([155])
    modulesApi.updateChromeSync.mockResolvedValueOnce(state(true, 160))
    await toggle().trigger('click')
    await flushPromises()
    expect(toggle().attributes('aria-checked')).toBe('true')
  })

  it.each(['读取', '保存'])('忽略上个模块晚到的%s响应', async (op) => {
    const old = Promise.withResolvers()
    if (op === '读取') modulesApi.getChromeSync.mockReturnValueOnce(old.promise)
    else modulesApi.updateChromeSync.mockReturnValueOnce(old.promise)
    await openSwitch()
    if (op === '保存') await toggle().trigger('click')
    modulesApi.getChromeSync.mockResolvedValueOnce(state(false, 163))
    await wrapper.setProps({ moduleId: 2 })
    await flushPromises()
    expect(toggle().element.disabled).toBe(false)
    old.resolve(state(true, 156))
    await flushPromises()
    expect(toggle().attributes('aria-checked')).toBe('false')
    expect(wrapper.emitted('update:enabled').at(-1)).toEqual([false])
    expect(wrapper.emitted('version').at(-1)).toEqual([163])
  })

  it('全局版本连续变更，只采用最后一次模块校验结果', async () => {
    const old = Promise.withResolvers()
    modulesApi.getChromeSync.mockResolvedValueOnce(state(true, 156))
    modulesApi.get.mockReturnValueOnce(old.promise).mockResolvedValueOnce({ params: { chrome_version: 160 } })
    await openSwitch()
    store.chromeMajorVersion = 158
    await flushPromises()
    store.chromeMajorVersion = 160
    await flushPromises()
    old.resolve({ params: { chrome_version: 158 } })
    await flushPromises()
    expect(wrapper.emitted('version').at(-1)).toEqual([160])
    expect(wrapper.emitted('sync-error')).toBeUndefined()
  })

  it('关闭后忽略尚未结束的校验失败', async () => {
    const old = Promise.withResolvers()
    modulesApi.getChromeSync.mockResolvedValueOnce(state(true, 156))
    modulesApi.get.mockReturnValueOnce(old.promise)
    modulesApi.updateChromeSync.mockResolvedValueOnce(state(false, 160))
    await openSwitch()
    store.chromeMajorVersion = 160
    await flushPromises()
    await toggle().trigger('click')
    await flushPromises()
    old.reject(new Error('读取失败'))
    await flushPromises()
    expect(wrapper.emitted('sync-error')).toBeUndefined()
    expect(wrapper.emitted('update:enabled').at(-1)).toEqual([false])
  })

  it('开启时全局值发生变化，保存返回后重新核对模块版本', async () => {
    const saving = Promise.withResolvers()
    modulesApi.updateChromeSync.mockReturnValueOnce(saving.promise)
    modulesApi.get.mockResolvedValueOnce({ params: { chrome_version: 162 } })
    await openSwitch()
    await toggle().trigger('click')
    store.chromeMajorVersion = 162
    await flushPromises()
    expect(modulesApi.get).not.toHaveBeenCalled()
    saving.resolve(state(true, 156))
    await flushPromises()
    expect(modulesApi.get).toHaveBeenCalledWith(1)
    expect(wrapper.emitted('version').at(-1)).toEqual([162])
    expect(wrapper.emitted('sync-error')).toBeUndefined()
  })

  it('有效请求仍上报版本不一致，错误中指明当前模块', async () => {
    modulesApi.getChromeSync.mockResolvedValueOnce(state(true, 156))
    modulesApi.get.mockResolvedValueOnce({ params: { chrome_version: 156 } })
    await openSwitch()
    store.chromeMajorVersion = 160
    await flushPromises()
    expect(wrapper.emitted('sync-error')[0][0]).toMatchObject({ moduleId: 1, code: 'VERSION_MISMATCH' })
  })
})
