import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { createPinia } from 'pinia'
import { flushPromises, mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter, RouterView } from 'vue-router'
import { ElMessage } from 'element-plus'
import dayjs from 'dayjs'
import relativeTime from 'dayjs/plugin/relativeTime'
import ModuleDetailView from '@/views/ModuleDetailView.vue'
import ModulesView from '@/views/ModulesView.vue'
import RunLogDrawer from '@/components/RunLogDrawer.vue'
import { groupsApi, logsApi, modulesApi, streamExecutionLog } from '@/api'

vi.mock('@/api', async (original) => ({
  ...await original(),
  groupsApi: { list: vi.fn() },
  modulesApi: { get: vi.fn(), run: vi.fn(), update: vi.fn(), list: vi.fn() },
  logsApi: { get: vi.fn(), list: vi.fn() },
  systemApi: { meta: vi.fn() },
  streamExecutionLog: vi.fn(),
}))

const detail = (id, extra = {}) => ({
  id: Number(id), key: 'm' + id, name: '模块' + id, enabled: true,
  param_schema: [{ key: 'name', label: '参数', type: 'text' }], params: { name: '已保存' + id },
  accounts: ['甲', '乙'].map((label) => ({ id: label, label, params: { name: label } })),
  start_time: '08:00', end_time: '10:00', repeat_cycle: 'daily', schedule_status: 'running',
  ...extra,
})
const log = (id, status = 'running') => ({
  id: id * 10, module_id: id, module_key: 'm' + id, module_name: '模块' + id, status,
})
const list = (id, status) => ({ items: [log(id, status)], total: 1 })
let router
let wrapper
const drawer = () => wrapper.getComponent(RunLogDrawer)
const field = () => wrapper.get('.params-form input')
const times = () => wrapper.findAll('.time-input input')
const rows = () => wrapper.get('.logs-table').text()
const finish = () => streamExecutionLog.mock.calls.at(-1)[1].onDone({ status: 'success' })

async function visit(id) {
  await router.push('/modules/' + id)
  await flushPromises()
}

async function openPage(extra = {}) {
  modulesApi.get.mockImplementation(async (id) => detail(id, extra))
  await visit(1)
  wrapper = mount(RouterView, {
    global: {
      plugins: [router, createPinia()],
      stubs: {
        ElTabs: { template: '<div><slot/></div>' }, ElTabPane: { template: '<div><slot/></div>' },
        ElTable: { props: ['data'], template: '<div>{{ data.map(x => x.module_name + x.status).join() }}</div>' },
        ElDrawer: { template: '<div><slot/></div>' },
        ElDropdown: true, ElSelect: true, ModuleIcon: true, ModuleChromeSync: true,
        Clock: true, WarningFilled: true, Calendar: true,
      },
    },
  })
  await flushPromises()
}

async function start() {
  await wrapper.get('.run-button').trigger('click')
  await flushPromises()
}

beforeEach(() => {
  vi.resetAllMocks()
  vi.spyOn(ElMessage, 'info').mockImplementation(() => {})
  vi.spyOn(ElMessage, 'success').mockImplementation(() => {})
  modulesApi.run.mockImplementation(async (id) => ({ log_id: id * 10 }))
  logsApi.get.mockImplementation(async (id) => log(id / 10))
  logsApi.list.mockImplementation(async ({ module_id }) => list(module_id))
  router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/modules/:id', component: ModuleDetailView },
      { path: '/:pathMatch(.*)*', component: { template: '<div />' } },
    ],
  })
})

afterEach(() => {
  wrapper?.unmount()
  vi.restoreAllMocks()
})

it.each([false, true])('执行结束保留参数、账号顺序和时间草稿，更新摘要与列表，多账号 %s', async (multi) => {
  await openPage({ multi_account: multi })
  if (multi) {
    await wrapper.get('.account-field input').setValue('甲的草稿')
    await wrapper.get('button[title="下移"]').trigger('click')
  } else {
    await field().setValue('修改中')
  }
  await times()[0].setValue('11:15')
  await times()[1].setValue('14:35')
  await start()
  expect(modulesApi.run).toHaveBeenCalledExactlyOnceWith(1)
  modulesApi.get.mockResolvedValueOnce(detail(1, {
    multi_account: multi, schedule_status: 'executed', last_status: 'success',
  }))
  logsApi.list.mockResolvedValueOnce(list(1, 'success'))
  finish()
  await flushPromises()
  expect(wrapper.get('.schedule-pill').text()).toBe('已执行')
  expect(rows()).toBe('模块1success')
  expect(times().map((input) => input.element.value)).toEqual(['11:15', '14:35'])
  if (multi) {
    expect(wrapper.findAll('.account-title strong').map((item) => item.text())).toEqual(['乙', '甲'])
    expect(wrapper.findAll('.account-field input')[1].element.value).toBe('甲的草稿')
  } else {
    expect(field().element.value).toBe('修改中')
  }
  expect(modulesApi.update).not.toHaveBeenCalled()
})

it('立即执行在首次详情返回前已结束时也刷新一次摘要，不覆盖表单', async () => {
  await openPage()
  await field().setValue('草稿')
  logsApi.get.mockResolvedValueOnce(log(1, 'success'))
  modulesApi.get.mockResolvedValueOnce(detail(1, { schedule_status: 'executed' }))
  await start()
  expect(modulesApi.get).toHaveBeenCalledTimes(2)
  expect(streamExecutionLog).not.toHaveBeenCalled()
  expect(wrapper.get('.schedule-pill').text()).toBe('已执行')
  expect(field().element.value).toBe('草稿')
})

it('旧的执行启动响应不能在另一个模块页打开抽屉', async () => {
  await openPage()
  const old = Promise.withResolvers()
  modulesApi.run.mockReturnValueOnce(old.promise)
  await start()
  await visit(2)
  old.resolve({ log_id: 10 })
  await flushPromises()
  expect(drawer().props('modelValue')).toBe(false)
  expect(logsApi.get).not.toHaveBeenCalled()
  expect(rows()).toBe('模块2running')
})

it('在完成刷新期间切换模块再返回，拒绝上次访问的摘要和列表', async () => {
  await openPage()
  await start()
  const oldDetail = Promise.withResolvers()
  const oldList = Promise.withResolvers()
  modulesApi.get.mockReturnValueOnce(oldDetail.promise)
  logsApi.list.mockReturnValueOnce(oldList.promise)
  finish()
  await visit(2)
  expect(drawer().props('modelValue')).toBe(false)
  await visit(1)
  await field().setValue('新的草稿')
  oldDetail.resolve(detail(1, { schedule_status: 'missed' }))
  oldList.resolve(list(1, 'failed'))
  await flushPromises()
  expect(wrapper.get('.schedule-pill').text()).toBe('执行中')
  expect(rows()).toBe('模块1running')
  expect(field().element.value).toBe('新的草稿')
})

it('忽略其他模块的结束通知、不同执行编号的通知和不匹配的详情', async () => {
  await openPage()
  await start()
  const requests = logsApi.list.mock.calls.length
  drawer().vm.$emit('finished', { ...log(2, 'success'), id: 10 })
  drawer().vm.$emit('finished', { ...log(1, 'success'), id: 99 })
  expect(logsApi.list).toHaveBeenCalledTimes(requests)
  modulesApi.get.mockResolvedValueOnce(detail(2, { schedule_status: 'executed' }))
  finish()
  await flushPromises()
  expect(wrapper.get('h1').text()).toBe('模块1')
  expect(wrapper.get('.schedule-pill').text()).toBe('执行中')
})

it('完成刷新先于启动时的列表返回，迟到的 running 不能覆盖 success', async () => {
  await openPage()
  const oldList = Promise.withResolvers()
  logsApi.list.mockReturnValueOnce(oldList.promise)
  await start()
  logsApi.list.mockResolvedValueOnce(list(1, 'success'))
  finish()
  await flushPromises()
  oldList.resolve(list(1))
  await flushPromises()
  expect(rows()).toBe('模块1success')
})

it('明确还原和保存操作仍可重新填充表单', async () => {
  await openPage()
  await field().setValue('草稿')
  const actions = wrapper.findAll('.save-actions button')
  await actions[0].trigger('click')
  await flushPromises()
  expect(field().element.value).toBe('已保存1')
  await field().setValue('确定保存')
  modulesApi.update.mockResolvedValueOnce(detail(1, { params: { name: '保存后的值' } }))
  await actions[1].trigger('click')
  await flushPromises()
  expect(modulesApi.update).toHaveBeenCalledWith(1, expect.objectContaining({ params: { name: '确定保存' } }))
  expect(field().element.value).toBe('保存后的值')
})


it('从模块列表立即执行，首次详情已结束时解除执行中状态', async () => {
  dayjs.extend(relativeTime)
  groupsApi.list.mockResolvedValue([])
  modulesApi.list.mockResolvedValueOnce([detail(1)]).mockResolvedValueOnce([detail(1, { last_status: 'success' })])
  logsApi.get.mockResolvedValueOnce(log(1, 'success'))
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
  const run = wrapper.findAll('.card-action').find((button) => button.text().includes('立即执行'))
  await run.trigger('click')
  await flushPromises()
  expect(modulesApi.list).toHaveBeenCalledTimes(2)
  expect(wrapper.get('.last-run-value').text()).toBe('成功')
  expect(run.element.disabled).toBe(false)
})

it('模块详情或日志列表返回了其他模块的数据时，不替换当前内容', async () => {
  await openPage()
  await start()
  modulesApi.get.mockResolvedValueOnce(detail(1, { key: 'replacement', schedule_status: 'executed' }))
  logsApi.list.mockResolvedValueOnce(list(2, 'success'))
  finish()
  await flushPromises()
  expect(rows()).toBe('模块1running')
  expect(wrapper.get('.schedule-pill').text()).toBe('执行中')
})
