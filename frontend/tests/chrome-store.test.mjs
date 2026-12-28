import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { flushPromises, mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import { ElMessage } from 'element-plus'

const mocks = vi.hoisted(() => ({
  getChromeSettings: vi.fn(),
  updateChromeSettings: vi.fn(),
  getLogSettings: vi.fn(async () => ({})),
}))

vi.mock('@/api', () => ({ systemApi: mocks, authApi: {}, pushApi: { getConfig: async () => ({}) } }))

import { useChromeStore } from '@/stores/chrome'
import SettingsView from '@/views/SettingsView.vue'

beforeEach(() => {
  setActivePinia(createPinia())
  mocks.getChromeSettings.mockReset()
  mocks.updateChromeSettings.mockReset()
})

describe('chrome store', () => {
  it('force reload refreshes version and degraded', async () => {
    const store = useChromeStore()
    mocks.getChromeSettings.mockResolvedValue({ chrome_major_version: 120, degraded: false })
    await store.load()
    mocks.getChromeSettings.mockResolvedValue({ chrome_major_version: 121, degraded: true })
    await store.load(true)
    expect(store.chromeMajorVersion).toBe(121)
    expect(store.degraded).toBe(true)
  })

  it('clears degraded after a successful save', async () => {
    const store = useChromeStore()
    store.degraded = true
    mocks.updateChromeSettings.mockResolvedValue({ chrome_major_version: 120, degraded: false })
    await store.update(120)
    expect(store.chromeMajorVersion).toBe(120)
    expect(store.degraded).toBe(false)
    expect(store.loaded).toBe(true)
    expect(await store.load()).toBe(120)
    expect(mocks.getChromeSettings).not.toHaveBeenCalled()
  })

  it.each(['before', 'during'])('ignores a GET started %s a successful save', async (when) => {
    const store = useChromeStore()
    const read = Promise.withResolvers()
    const write = Promise.withResolvers()
    mocks.getChromeSettings.mockReturnValueOnce(read.promise)
    mocks.updateChromeSettings.mockReturnValueOnce(write.promise)
    let load
    if (when === 'before') load = store.load(true)
    const update = store.update(160)
    if (when === 'during') load = store.load(true)
    write.resolve({ chrome_major_version: 160, degraded: false, failed_module_ids: [5] })
    expect((await update).failed_module_ids).toEqual([5])
    read.resolve({ chrome_major_version: 155, degraded: true })
    expect(await load).toBe(160)
    expect(store.chromeMajorVersion).toBe(160)
    expect(store.degraded).toBe(false)
    expect(store.loaded).toBe(true)
  })

  it('only accepts the latest of two overlapping forced reads', async () => {
    const store = useChromeStore()
    const old = Promise.withResolvers()
    mocks.getChromeSettings.mockReturnValueOnce(old.promise)
      .mockResolvedValueOnce({ chrome_major_version: 162, degraded: true })
    const first = store.load(true)
    expect(await store.load(true)).toBe(162)
    old.resolve({ chrome_major_version: 155, degraded: false })
    expect(await first).toBe(162)
    expect(store.degraded).toBe(true)
  })

  it('a failed save does not invalidate a pending read or mark the cache loaded', async () => {
    const store = useChromeStore()
    const read = Promise.withResolvers()
    mocks.getChromeSettings.mockReturnValueOnce(read.promise)
    const pending = store.load()
    mocks.updateChromeSettings.mockRejectedValueOnce(new Error('save failed'))
    await expect(store.update(160)).rejects.toThrow('save failed')
    expect(store.saving).toBe(false)
    expect(store.loaded).toBe(false)
    read.resolve({ chrome_major_version: 155, degraded: true })
    expect(await pending).toBe(155)
    expect(store.degraded).toBe(true)
  })

  it('keeps the newest successful save and tracks all in-flight writes', async () => {
    const store = useChromeStore()
    const old = Promise.withResolvers()
    mocks.updateChromeSettings.mockReturnValueOnce(old.promise)
      .mockResolvedValueOnce({ chrome_major_version: 160, degraded: false })
    const first = store.update(155)
    await store.update(160)
    expect(store.saving).toBe(true)
    old.resolve({ chrome_major_version: 155, degraded: true })
    await first
    expect(store.saving).toBe(false)
    expect(store.chromeMajorVersion).toBe(160)
    expect(store.degraded).toBe(false)
    mocks.getChromeSettings.mockResolvedValueOnce({ chrome_major_version: 163, degraded: false })
    expect(await store.load(true)).toBe(163)
  })
})

describe('Chrome settings form', () => {
  afterEach(() => vi.restoreAllMocks())

  it('keeps 160 in the input and cache after the initial GET returns 155', async () => {
    const pinia = createPinia()
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/:pathMatch(.*)*', component: SettingsView }],
    })
    const read = Promise.withResolvers()
    mocks.getChromeSettings.mockReturnValueOnce(read.promise)
    mocks.updateChromeSettings.mockResolvedValueOnce({ chrome_major_version: 160, degraded: false })
    vi.spyOn(ElMessage, 'success').mockImplementation(() => {})
    vi.spyOn(ElMessage, 'warning').mockImplementation(() => {})
    const wrapper = mount(SettingsView, { global: { plugins: [pinia, router] } })
    try {
      await flushPromises()
      expect(mocks.getChromeSettings).toHaveBeenCalledOnce()
      const input = wrapper.get('#chrome-major-version')
      await input.setValue('160')
      await input.trigger('change')
      await wrapper.get('.chrome-settings-card button.el-button').trigger('click')
      await flushPromises()
      expect(mocks.updateChromeSettings).toHaveBeenCalledWith({ chrome_major_version: 160 })
      read.resolve({ chrome_major_version: 155, degraded: true })
      await flushPromises()
      expect(input.element.value).toBe('160')
      expect(useChromeStore(pinia).chromeMajorVersion).toBe(160)
      expect(ElMessage.warning).not.toHaveBeenCalled()
    } finally {
      wrapper.unmount()
    }
  })
})
