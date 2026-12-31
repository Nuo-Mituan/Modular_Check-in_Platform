import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { createPinia } from 'pinia'
import { flushPromises, mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter, createWebHistory, RouterView } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import dayjs from 'dayjs'
import relativeTime from 'dayjs/plugin/relativeTime'
import ModuleDetailView from '@/views/ModuleDetailView.vue'
import ModulesView from '@/views/ModulesView.vue'
import RunLogDrawer from '@/components/RunLogDrawer.vue'
import { groupsApi, logsApi, modulesApi, streamExecutionLog } from '@/api'

vi.mock('@/api', async (original) => ({
  ...await original(),
  groupsApi: { list: vi.fn() },
  modulesApi: {
    get: vi.fn(), run: vi.fn(), update: vi.fn(), list: vi.fn(), remove: vi.fn(),
    toggle: vi.fn(), regenerateSchedule: vi.fn(),
  },
  logsApi: { get: vi.fn(), list: vi.fn(), clear: vi.fn() },
  systemApi: { meta: vi.fn() },
  streamExecutionLog: vi.fn(),
}))

const detail = (id, extra = {}) => ({
  id: Number(id), key: 'm' + id, name: '模块' + id, enabled: true, created_at: '2026-01-01T00:00:00Z',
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

function makeRouter(history) {
  return createRouter({
    history,
    routes: [
      { path: '/modules/:id', component: ModuleDetailView },
      { path: '/:pathMatch(.*)*', component: { template: '<div />' } },
    ],
  })
}

beforeEach(() => {
  vi.resetAllMocks()
  vi.spyOn(ElMessage, 'info').mockImplementation(() => {})
  vi.spyOn(ElMessage, 'success').mockImplementation(() => {})
  modulesApi.run.mockImplementation(async (id) => ({ log_id: id * 10 }))
  logsApi.get.mockImplementation(async (id) => log(id / 10))
  logsApi.list.mockImplementation(async ({ module_id }) => list(module_id))
  modulesApi.remove.mockResolvedValue({ message: '删除成功' })
  logsApi.clear.mockResolvedValue({ message: '清空成功' })
  router = makeRouter(createMemoryHistory())
})

afterEach(() => {
  wrapper?.unmount()
  router.options.history.destroy()
  vi.restoreAllMocks()
})

const destructiveActions = [
  ['删除模块', modulesApi.remove, () => wrapper.getComponent({ name: 'ElDropdown' }).vm.$emit('command', 'delete')],
  ['清空日志', logsApi.clear, () => wrapper.get('.logs-actions .el-button--danger').trigger('click')],
]

it.each(destructiveActions)('%s 时浏览器后退和前进仅关闭当前模块的确认框', async (_, api, open) => {
  router = makeRouter(createWebHistory())
  await visit(2)
  await openPage()
  await open()
  await flushPromises()
  const dialog = document.querySelector('.el-message-box')
  expect(dialog).toBeTruthy()
  const other = ElMessageBox.confirm('另一项操作', '独立确认').catch(() => {})
  await flushPromises()
  const independent = [...document.querySelectorAll('.el-message-box')].at(-1)
  try {
    window.history.back()
    await vi.waitFor(() => expect(wrapper.get('h1').text()).toBe('模块2'))
    await vi.waitFor(() => expect(dialog.isConnected).toBe(false))
    expect(independent.isConnected).toBe(true)
    await open()
    await flushPromises()
    const nextDialog = [...document.querySelectorAll('.el-message-box')].at(-1)
    expect(nextDialog.textContent).toContain('模块2')
    window.history.forward()
    await vi.waitFor(() => expect(wrapper.get('h1').text()).toBe('模块1'))
    await vi.waitFor(() => expect(nextDialog.isConnected).toBe(false))
    expect(independent.isConnected).toBe(true)
    expect(api).not.toHaveBeenCalled()
  } finally {
    for (const button of document.querySelectorAll('.el-message-box__btns button:first-child')) button.click()
    await other
    await flushPromises()
  }
})

it.each(destructiveActions)('%s 的旧确认在切页及返回原模块后均失效', async (_, api, open) => {
  await openPage()
  const confirm = vi.spyOn(ElMessageBox, 'confirm')
  for (const destination of [2, 1]) {
    const pending = Promise.withResolvers()
    confirm.mockReturnValueOnce(pending.promise)
    await open()
    await visit(2)
    if (destination === 1) await visit(1)
    pending.resolve('confirm')
    await flushPromises()
    expect(api).not.toHaveBeenCalled()
    if (destination === 2) await visit(1)
  }
  expect(confirm).toHaveBeenCalledTimes(2)
})

it.each(destructiveActions)('%s 时同编号模块的标识或创建时间发生变化须重新确认', async (_, api, open) => {
  await openPage()
  const confirm = vi.spyOn(ElMessageBox, 'confirm')
  for (const replacement of [{ key: 'other' }, { key: 'other', created_at: '2026-02-01T00:00:00Z' }]) {
    const pending = Promise.withResolvers()
    const reload = Promise.withResolvers()
    modulesApi.get.mockReturnValueOnce(reload.promise)
    await wrapper.findAll('.save-actions button')[0].trigger('click')
    confirm.mockReturnValueOnce(pending.promise)
    await open()
    reload.resolve(detail(1, replacement))
    await flushPromises()
    pending.resolve('confirm')
    await flushPromises()
    expect(api).not.toHaveBeenCalled()
  }
  expect(confirm).toHaveBeenCalledTimes(2)
})

it.each(destructiveActions)('%s 已发出的请求迟到时不刷新新模块或触发跳转', async (_, api, open) => {
  await openPage()
  const response = Promise.withResolvers()
  api.mockReturnValueOnce(response.promise)
  vi.spyOn(ElMessageBox, 'confirm').mockResolvedValueOnce('confirm')
  await open()
  await flushPromises()
  if (api === modulesApi.remove) {
    expect(api).toHaveBeenCalledExactlyOnceWith(1, { key: 'm1', created_at: detail(1).created_at })
  } else expect(api).toHaveBeenCalledExactlyOnceWith(1)
  await visit(2)
  const calls = logsApi.list.mock.calls.length
  response.resolve({ message: '旧操作已完成' })
  await flushPromises()
  expect(router.currentRoute.value.path).toBe('/modules/2')
  expect(logsApi.list).toHaveBeenCalledTimes(calls)
  expect(ElMessage.success).not.toHaveBeenCalled()
})

it.each(destructiveActions)('%s 只在原页面确认时执行一次', async (_, api, open) => {
  await openPage({ directory_name: 'physical' })
  await open()
  await flushPromises()
  document.querySelector('.el-message-box__btns button:first-child').click()
  await vi.waitFor(() => expect(document.querySelector('.el-message-box')).toBeNull())
  expect(api).not.toHaveBeenCalled()
  await open()
  await open()
  await flushPromises()
  expect(document.querySelectorAll('.el-message-box')).toHaveLength(1)
  const dialog = document.querySelector('.el-message-box')
  expect(dialog.textContent).toContain('模块1')
  if (api === modulesApi.remove) expect(dialog.textContent).toContain('modules/physical')
  else expect(dialog.textContent).toMatch(/已完成.*日志正文.*保留运行中的任务/)
  dialog.querySelector('.el-message-box__btns button:last-child').click()
  await vi.waitFor(() => expect(dialog.isConnected).toBe(false))
  await flushPromises()
  if (api === modulesApi.remove) {
    expect(api).toHaveBeenCalledExactlyOnceWith(1, { key: 'm1', created_at: detail(1).created_at })
  } else expect(api).toHaveBeenCalledExactlyOnceWith(1)
  if (api === modulesApi.remove) expect(router.currentRoute.value.path).toBe('/modules')
  else {
    expect(logsApi.list).toHaveBeenCalledTimes(2)
    expect(rows()).toBe('模块1running')
  }
})

it('模块编号为零时禁止发出缺少模块范围的清空请求', async () => {
  await openPage()
  await visit(0)
  const confirm = vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm')
  await wrapper.get('.logs-actions .el-button--danger').trigger('click')
  await flushPromises()
  expect(confirm).not.toHaveBeenCalled()
  expect(logsApi.clear).not.toHaveBeenCalled()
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


const pageActions = [
  ['暂停', modulesApi.toggle, '.toggle-block .el-switch', '已取消',
    (id, extra) => detail(id, { enabled: false, schedule_status: 'cancelled', ...extra })],
  ['重生成', modulesApi.regenerateSchedule, '.regenerate-btn', '待执行',
    (id, extra) => ({ module: detail(id, { schedule_status: 'pending', schedule_note: '新计划', ...extra }) })],
]

it.each(pageActions)('%s 成功后执行结束的旧详情不能回退启停与计划', async (_, api, selector, expected, result) => {
  await openPage()
  await start()
  await field().setValue('待保存')
  const old = Promise.withResolvers()
  modulesApi.get.mockReturnValueOnce(old.promise)
  finish()
  await flushPromises()
  expect(modulesApi.get).toHaveBeenCalledTimes(2)
  api.mockResolvedValueOnce(result(1))
  await wrapper.get(selector).trigger('click')
  await flushPromises()
  expect(wrapper.get('.schedule-pill').text()).toBe(expected)
  old.resolve(detail(1, { enabled: true, schedule_status: 'executed' }))
  await flushPromises()
  expect(wrapper.get('.schedule-pill').text()).toBe(expected)
  if (api === modulesApi.toggle) expect(wrapper.get('.toggle-block').text()).toContain('已暂停')
  else expect(wrapper.get('.schedule-note').text()).toBe('新计划')
  expect(field().element.value).toBe('待保存')
})

it.each(pageActions)('%s 跨模块迟到不会取消新页面操作的加载状态', async (_, api, selector, expected, result) => {
  await openPage()
  const older = Promise.withResolvers()
  const newer = Promise.withResolvers()
  api.mockReturnValueOnce(older.promise).mockReturnValueOnce(newer.promise)
  await wrapper.get(selector).trigger('click')
  await visit(2)
  await wrapper.get(selector).trigger('click')
  await flushPromises()
  expect(api).toHaveBeenCalledTimes(2)
  older.resolve(result(1))
  await flushPromises()
  if (api === modulesApi.toggle) expect(wrapper.get(selector).find('.is-loading').exists()).toBe(true)
  else expect(wrapper.get(selector).element.disabled).toBe(true)
  expect(ElMessage.success).not.toHaveBeenCalled()
  newer.resolve(result(2))
  await flushPromises()
  expect(wrapper.get('.schedule-pill').text()).toBe(expected)
  expect(ElMessage.success).toHaveBeenCalledOnce()
})

it.each(pageActions)('%s 拒绝已经被同编号新模块替换的结果', async (_, api, selector, expected, result) => {
  await openPage()
  const old = Promise.withResolvers()
  api.mockReturnValueOnce(old.promise)
  await wrapper.get(selector).trigger('click')
  modulesApi.get.mockResolvedValueOnce(detail(1, { created_at: '2026-02-01T00:00:00Z' }))
  await wrapper.findAll('.save-actions button')[0].trigger('click')
  await flushPromises()
  old.resolve(result(1))
  await flushPromises()
  expect(wrapper.get('.schedule-pill').text()).toBe('执行中')
  expect(ElMessage.success).not.toHaveBeenCalled()
})


async function saveDraft() {
  await wrapper.findAll('.save-actions button')[1].trigger('click')
  await flushPromises()
  return modulesApi.update.mock.calls.at(-1)?.[1]
}

it('提交 A 后继续输入 B，已保存摘要和下次提交分别使用服务端值与待存草稿', async () => {
  const param_schema = [
    { key: 'name', label: '参数', type: 'text' }, { key: 'other', label: '附加', type: 'text' },
  ]
  await openPage({ param_schema })
  const saved = Promise.withResolvers()
  modulesApi.update.mockReturnValueOnce(saved.promise)
  await field().setValue('A')
  await times()[0].setValue('08:30')
  const submitted = await saveDraft()
  await field().setValue('B')
  await times()[0].setValue('09:15')
  await wrapper.get('.execution-timeout-row input').setValue('600')
  await wrapper.get('.execution-timeout-row input').trigger('change')
  await wrapper.findAll('.push-toggle-row .el-switch')[0].trigger('click')
  const schedule = wrapper.getComponent({ name: 'RandomScheduleField' })
  schedule.vm.$emit('update:repeat-cycle', 'weekly')
  schedule.vm.$emit('update:repeat-sub-value', '2')
  expect(submitted).toMatchObject({ start_time: '08:30', params: { name: 'A' }, push_independent: false })
  saved.resolve(detail(1, { param_schema, params: { name: 'A', other: '回填' }, start_time: '08:30',
    end_time: '10:30', schedule_status: 'pending', push_unified: true }))
  await flushPromises()
  expect(wrapper.get('.schedule-summary code').text()).toContain('08:30–10:30')
  expect(wrapper.get('.schedule-pill').text()).toBe('待执行')
  expect(field().element.value).toBe('B')
  expect(times().map(x => x.element.value)).toEqual(['09:15', '10:30'])
  expect(wrapper.findAll('.params-form input')[1].element.value).toBe('回填')
  modulesApi.update.mockResolvedValueOnce(detail(1, { param_schema, params: { name: 'B', other: '回填' } }))
  expect(await saveDraft()).toMatchObject({
    start_time: '09:15', end_time: '10:30', repeat_cycle: 'weekly', repeat_sub_value: '2',
    execution_timeout_seconds: 600, params: { name: 'B', other: '回填' },
    push_unified: true, push_independent: true, push_enabled: true,
  })
  expect(submitted.params.name).toBe('A')
})

it('保存多账号期间按 ID 合并备注和参数，保留删除、新增及调序', async () => {
  const accounts = ['甲', '乙', '丙'].map(id => ({ id, label: id, params: { name: id } }))
  await openPage({ multi_account: true, accounts })
  const saved = Promise.withResolvers()
  modulesApi.update.mockReturnValueOnce(saved.promise)
  const submitted = await saveDraft()
  expect(submitted.accounts.map(a => a.id)).toEqual(['甲', '乙', '丙'])
  await wrapper.get('.account-field input').setValue('甲的新值')
  await wrapper.findAll('.account-label-field input')[1].setValue('新的乙')
  await wrapper.get('button[title="下移"]').trigger('click')
  await wrapper.findAll('button[title="删除账号"]')[2].trigger('click')
  await wrapper.get('.add-account-dashed').trigger('click')
  await wrapper.findAll('.account-field input')[2].setValue('丁的新值')
  const editor = wrapper.getComponent({ name: 'AccountEditor' })
  const added = editor.props('modelValue')[2].id
  saved.resolve(detail(1, { multi_account: true, accounts: accounts.map(({ id }) => ({
    id, label: id + '已保存', params: { name: id + '回填' },
  })) }))
  await flushPromises()
  const expected = [
    { id: '乙', label: '新的乙', params: { name: '乙回填' } },
    { id: '甲', label: '甲已保存', params: { name: '甲的新值' } },
    { id: added, label: '', params: { name: '丁的新值' } },
  ]
  expect(editor.props('modelValue')).toEqual(expected)
  expect(submitted.accounts[0].params.name).toBe('甲')
  modulesApi.update.mockResolvedValueOnce(detail(1, { multi_account: true, accounts: expected }))
  expect((await saveDraft()).accounts).toEqual(expected)
})

it('配置保存与执行完成读取交错时保留后续输入和已确认的计划', async () => {
  await openPage()
  await start()
  const saved = Promise.withResolvers()
  const older = Promise.withResolvers()
  modulesApi.update.mockReturnValueOnce(saved.promise)
  await field().setValue('A')
  await saveDraft()
  modulesApi.get.mockReturnValueOnce(older.promise)
  finish()
  await flushPromises()
  await field().setValue('B')
  saved.resolve(detail(1, { params: { name: 'A' }, schedule_status: 'pending' }))
  await flushPromises()
  older.resolve(detail(1, { schedule_status: 'executed' }))
  await flushPromises()
  expect(field().element.value).toBe('B')
  expect(wrapper.get('.schedule-pill').text()).toBe('待执行')
})

it('配置保存迟到时不能覆盖随后确认的暂停', async () => {
  await openPage()
  const saved = Promise.withResolvers()
  modulesApi.update.mockReturnValueOnce(saved.promise)
  await field().setValue('A')
  await saveDraft()
  modulesApi.toggle.mockResolvedValueOnce(detail(1, { enabled: false, schedule_status: 'cancelled' }))
  await wrapper.get('.toggle-block .el-switch').trigger('click')
  await flushPromises()
  saved.resolve(detail(1, { params: { name: 'A已保存' }, schedule_status: 'pending' }))
  await flushPromises()
  expect(field().element.value).toBe('A已保存')
  expect(wrapper.get('.toggle-block').text()).toContain('已暂停')
  expect(wrapper.get('.schedule-pill').text()).toBe('已取消')
})

it.each(['切页', '身份变更'])('配置保存返回时遇到%s，保留当前页面输入', async (change) => {
  await openPage()
  const saved = Promise.withResolvers()
  modulesApi.update.mockReturnValueOnce(saved.promise)
  await saveDraft()
  if (change === '切页') await visit(2)
  await field().setValue('当前页面')
  saved.resolve(detail(1, { key: change === '切页' ? 'm1' : 'replacement' }))
  await flushPromises()
  expect(field().element.value).toBe('当前页面')
  expect(ElMessage.success).not.toHaveBeenCalled()
})


it.each(pageActions)('%s 请求未成功时仍采纳此前发出的执行终态读取', async (_, api, selector) => {
  await openPage()
  await start()
  const finished = Promise.withResolvers()
  modulesApi.get.mockReturnValueOnce(finished.promise)
  finish()
  await flushPromises()
  api.mockRejectedValueOnce(new Error('write failed'))
  await wrapper.get(selector).trigger('click')
  await flushPromises()
  finished.resolve(detail(1, { schedule_status: 'executed' }))
  await flushPromises()
  expect(wrapper.get('.schedule-pill').text()).toBe('已执行')
  expect(ElMessage.success).not.toHaveBeenCalled()
})


it.each(['保存', '暂停', '重生成'])('%s 迟到时保留已确认的最新执行终态和后续草稿', async action => {
  const started = '2026-05-10T08:00:00Z'
  await openPage({ last_status: 'running', last_run_at: started })
  await start()
  const saved = Promise.withResolvers()
  const stale = detail(1, {
    last_status: 'running', last_message: '旧摘要', last_run_at: started,
    enabled: action !== '暂停', schedule_status: action === '暂停' ? 'cancelled' : 'pending',
  })
  if (action === '保存') {
    modulesApi.update.mockReturnValueOnce(saved.promise)
    await saveDraft()
  } else {
    const [, api, selector] = pageActions.find(([name]) => name === action)
    api.mockReturnValueOnce(saved.promise)
    await wrapper.get(selector).trigger('click')
  }
  modulesApi.get.mockResolvedValueOnce(detail(1, {
    last_status: 'success', last_message: '已完成', last_run_at: started, schedule_status: 'executed',
  }))
  finish()
  await flushPromises()
  await field().setValue('继续输入')
  saved.resolve(action === '重生成' ? { module: stale } : stale)
  await flushPromises()
  const current = wrapper.getComponent(ModuleDetailView).vm.$.setupState.module
  expect(current).toMatchObject({ last_status: 'success', last_message: '已完成', schedule_status: stale.schedule_status })
  expect(field().element.value).toBe('继续输入')
})

it('终态查询迟到仍合并执行字段，暂停与计划不回退', async () => {
  await openPage({ last_status: 'running' })
  await start()
  const finished = Promise.withResolvers()
  modulesApi.get.mockReturnValueOnce(finished.promise)
  finish()
  await flushPromises()
  modulesApi.toggle.mockResolvedValueOnce(detail(1, { enabled: false, schedule_status: 'cancelled', last_status: 'running' }))
  await wrapper.get('.toggle-block .el-switch').trigger('click')
  await flushPromises()
  finished.resolve(detail(1, { enabled: true, schedule_status: 'executed', last_status: 'success', last_message: 'ok' }))
  await flushPromises()
  expect(wrapper.getComponent(ModuleDetailView).vm.$.setupState.module).toMatchObject({
    enabled: false, schedule_status: 'cancelled', last_status: 'success', last_message: 'ok',
  })
})
