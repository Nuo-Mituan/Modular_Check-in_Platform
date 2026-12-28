import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter, RouterView } from 'vue-router'
import { createPinia } from 'pinia'
import { ElMessage } from 'element-plus'
import ModulesView from '@/views/ModulesView.vue'
import ModuleDetailView from '@/views/ModuleDetailView.vue'
import { groupsApi, logsApi, modulesApi } from '@/api'

vi.mock('@/api', () => ({
  groupsApi: { list: vi.fn() },
  modulesApi: { list: vi.fn(), get: vi.fn(), toggle: vi.fn(), run: vi.fn() },
  logsApi: { list: vi.fn() },
  systemApi: { meta: vi.fn() },
}))

let wrapper

async function visit(path, overrides = {}) {
  const module = {
    id: 7, key: 'public', name: '测试模块', enabled: true,
    load_error: 'config.json 不是合法 JSON', param_schema: [],
    start_time: '08:00', end_time: '10:00', repeat_cycle: 'daily',
    ...overrides,
  }
  modulesApi.get.mockResolvedValue(module)
  modulesApi.list.mockResolvedValue([module])
  modulesApi.toggle.mockImplementation(async (id, enabled) => ({ id, enabled, load_error: module.load_error }))
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/modules', component: ModulesView },
      { path: '/modules/:id', component: ModuleDetailView },
      { path: '/:pathMatch(.*)*', component: { template: '<div />' } },
    ],
  })
  await router.push(path)
  wrapper = mount(RouterView, {
    global: {
      plugins: [router, createPinia()],
      stubs: {
        ModuleIcon: true, RandomScheduleField: true, StatusTag: true, RunLogDrawer: true,
        ModuleChromeSync: true, ElDialog: true, ElDropdown: true, ElTable: true,
      },
    },
  })
  await flushPromises()
}

beforeEach(() => {
  vi.resetAllMocks()
  vi.spyOn(ElMessage, 'success').mockImplementation(() => {})
  groupsApi.list.mockResolvedValue([])
  logsApi.list.mockResolvedValue({ items: [], total: 0 })
})

afterEach(() => {
  wrapper?.unmount()
  vi.restoreAllMocks()
})

describe.each([
  ['列表', '/modules', '.switch-holder'],
  ['详情', '/modules/7', '.toggle-block'],
])('模块%s的启停开关', (_, path, holder) => {
  const control = () => wrapper.get(holder + ' .el-switch')
  const disabled = () => control().get('input').element.disabled
  async function toggle() {
    await control().trigger('click')
    await flushPromises()
  }

  it('加载失败仍能暂停，暂停后无法重新启用或立即执行', async () => {
    await visit(path)
    expect(disabled()).toBe(false)
    await toggle()
    expect(modulesApi.toggle).toHaveBeenCalledWith(7, false)
    expect(disabled()).toBe(true)
    expect(control().classes()).not.toContain('is-checked')
    await toggle()
    expect(modulesApi.toggle).toHaveBeenCalledTimes(1)
    const run = wrapper.findAll('button').find((button) => button.text().includes('立即执行'))
    expect(run.element.disabled).toBe(true)
    expect(modulesApi.run).not.toHaveBeenCalled()
  })

  it('暂停失败仍保留启用状态，可以重试', async () => {
    await visit(path)
    modulesApi.toggle.mockRejectedValueOnce(new Error('save failed'))
    await toggle()
    expect(control().classes()).toContain('is-checked')
    expect(disabled()).toBe(false)
    await toggle()
    expect(modulesApi.toggle).toHaveBeenCalledTimes(2)
    expect(disabled()).toBe(true)
  })

  it('修复并重新加载后允许开启正常模块', async () => {
    await visit(path, { load_error: null, enabled: false })
    await toggle()
    expect(modulesApi.toggle).toHaveBeenCalledWith(7, true)
    expect(control().classes()).toContain('is-checked')
  })
})
