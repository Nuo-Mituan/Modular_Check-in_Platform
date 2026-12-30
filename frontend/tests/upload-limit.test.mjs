import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { createPinia } from 'pinia'
import { flushPromises, mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import ModulesView from '@/views/ModulesView.vue'
import { useAppStore } from '@/stores/app'
import { modulesApi, systemApi } from '@/api'

vi.mock('@/api', () => ({
  groupsApi: { list: async () => [] },
  modulesApi: { list: async () => [], upload: vi.fn() },
  systemApi: { meta: vi.fn() },
}))

let wrapper
let store
const clearFiles = vi.fn()
const choose = (size) => {
  const raw = new File([], 'module.zip')
  Object.defineProperty(raw, 'size', { value: size })
  wrapper.getComponent({ name: 'ElUpload' }).props('onChange')({ raw })
}
const click = async (label) => {
  await wrapper.findAll('button').find((item) => item.text().trim() === label).trigger('click')
  await flushPromises()
}

beforeEach(async () => {
  vi.resetAllMocks()
  vi.spyOn(ElMessage, 'error').mockImplementation(() => {})
  vi.spyOn(ElMessage, 'success').mockImplementation(() => {})
  modulesApi.upload.mockResolvedValue({ message: 'ok' })
  systemApi.meta.mockResolvedValue({})
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/:all(.*)', component: ModulesView }] })
  const pinia = createPinia()
  store = useAppStore(pinia)
  wrapper = mount(ModulesView, {
    global: {
      plugins: [router, pinia],
      stubs: {
        ElDialog: { props: ['modelValue'], template: '<section v-if="modelValue"><slot/><slot name="footer"/></section>' },
        ElUpload: { name: 'ElUpload', props: ['onChange'], methods: { clearFiles }, template: '<div><slot name="tip"/></div>' },
        RandomScheduleField: true, RunLogDrawer: true, ElInput: true, ElSwitch: true,
      },
    },
  })
  await flushPromises()
  await click('上传模块')
})

afterEach(() => {
  wrapper?.unmount()
  vi.restoreAllMocks()
})

it.each([5, 20])('ZIP 按系统公布的 %i MB 提示并校验精确字节上限', async (limit) => {
  store.meta = { upload_max_mb: limit }
  await flushPromises()
  expect(wrapper.get('.el-upload__tip').text()).toContain('最大 ' + limit + ' MB')
  choose(limit * 1024 * 1024 + 1)
  expect(clearFiles).toHaveBeenCalledOnce()
  expect(ElMessage.error).toHaveBeenCalledWith(expect.stringContaining(limit + ' MB'))
  choose(limit * 1024 * 1024)
  await click('上传并安装')
  expect(modulesApi.upload).toHaveBeenCalledOnce()
})

it.each([null, {}, { upload_max_mb: 0 }])('没有有效上限时交由服务端校验 %j', async (meta) => {
  store.meta = meta
  await flushPromises()
  expect(wrapper.get('.el-upload__tip').text()).not.toContain('10 MB')
  choose(20 * 1024 * 1024)
  await click('上传并安装')
  expect(modulesApi.upload).toHaveBeenCalledOnce()
  expect(ElMessage.error).not.toHaveBeenCalled()
})

it('选择文件以后才收到元数据，提交前仍校验最新限制', async () => {
  choose(6 * 1024 * 1024)
  store.meta = { upload_max_mb: 5 }
  await click('上传并安装')
  expect(modulesApi.upload).not.toHaveBeenCalled()
  expect(ElMessage.error).toHaveBeenCalledWith(expect.stringContaining('5 MB'))
})


it('同一页面重新打开时更新服务端 ZIP 上限，接受原先超限的文件', async () => {
  await click('取消')
  systemApi.meta.mockResolvedValueOnce({ upload_max_mb: 5 })
  await click('上传模块')
  expect(wrapper.get('.el-upload__tip').text()).toContain('最大 5 MB')
  await click('取消')
  systemApi.meta.mockResolvedValueOnce({ upload_max_mb: 20 })
  await click('上传模块')
  expect(wrapper.get('.el-upload__tip').text()).toContain('最大 20 MB')
  choose(10 * 1024 * 1024)
  await click('上传并安装')
  expect(modulesApi.upload).toHaveBeenCalledOnce()
  expect(ElMessage.error).not.toHaveBeenCalled()
})

it.each(['pending', 'failed'])('刷新状态为 %s 时旧上限不拦截上传，其他元数据仍可显示', async (state) => {
  await click('取消')
  systemApi.meta.mockResolvedValueOnce({ upload_max_mb: 5, app_name: '平台' })
  await store.fetchMeta(true)
  const refresh = Promise.withResolvers()
  systemApi.meta.mockReturnValueOnce(refresh.promise)
  await click('上传模块')
  if (state === 'failed') {
    refresh.reject(new Error('offline'))
    await flushPromises()
  }
  expect(store.meta.app_name).toBe('平台')
  expect(store.metaLoaded).toBe(false)
  expect(wrapper.get('.el-upload__tip').text()).toContain('大小由服务端校验')
  choose(10 * 1024 * 1024)
  await click('上传并安装')
  expect(modulesApi.upload).toHaveBeenCalledOnce()
  expect(ElMessage.error).not.toHaveBeenCalled()
  if (state === 'pending') refresh.resolve({ upload_max_mb: 20 })
})

it.each(['resolve', 'reject'])('更早的元数据请求最后 %s 不影响新窗口限制', async (outcome) => {
  const older = Promise.withResolvers()
  systemApi.meta.mockReturnValueOnce(older.promise).mockResolvedValueOnce({ upload_max_mb: 20 })
  const request = store.fetchMeta(true)
  await click('取消')
  await click('上传模块')
  older[outcome](outcome === 'resolve' ? { upload_max_mb: 5 } : new Error('offline'))
  await request
  expect(store.metaLoaded).toBe(true)
  expect(store.meta.upload_max_mb).toBe(20)
  expect(wrapper.get('.el-upload__tip').text()).toContain('最大 20 MB')
  await store.fetchMeta()
  expect(systemApi.meta).toHaveBeenCalledTimes(3)
})
