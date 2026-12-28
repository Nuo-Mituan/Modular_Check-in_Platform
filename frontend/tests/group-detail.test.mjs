import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter, RouterView } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import GroupDetailView from '@/views/GroupDetailView.vue'
import { groupsApi, modulesApi } from '@/api'

vi.mock('@/api', () => ({
  groupsApi: {
    get: vi.fn(), update: vi.fn(), remove: vi.fn(), startRun: vi.fn(), runProgress: vi.fn(),
    addModule: vi.fn(), removeModule: vi.fn(), reorder: vi.fn(), regenerateSchedule: vi.fn(),
  },
  modulesApi: { list: vi.fn() },
}))

const moduleInfo = (id) => ({ id, key: 'm' + id, name: '模块' + id, enabled: true })
const detail = (id) => ({
  id: Number(id), name: '分组' + id, type: 'execution',
  modules: [moduleInfo(id * 10), moduleInfo(id * 10 + 1)],
})

let router
let wrapper

async function visit(id) {
  await router.push('/groups/' + id)
  await flushPromises()
}

async function openPage() {
  await visit(1)
  wrapper = mount(RouterView, {
    global: {
      plugins: [router],
      stubs: {
        ModuleIcon: true, StatCard: true, RandomScheduleField: true,
        ElDialog: {
          props: ['modelValue'],
          template: '<section v-if="modelValue" role="dialog"><slot/><slot name="footer"/></section>',
        },
        ElSelect: true,
      },
    },
  })
  await flushPromises()
}

function button(label) {
  const result = wrapper.findAll('button').find((item) => item.text().replace(/\s/g, '') === label)
  expect(result, label).toBeDefined()
  return result
}

async function click(label) {
  await button(label).trigger('click')
  await flushPromises()
}

async function chooseModules(ids) {
  await click('添加模块')
  wrapper.getComponent({ name: 'ElSelect' }).vm.$emit('update:modelValue', ids)
  await flushPromises()
}

beforeEach(() => {
  vi.resetAllMocks()
  router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/groups/:id', name: 'group-detail', component: GroupDetailView },
      { path: '/modules', name: 'modules', component: { template: '<p>模块目录</p>' } },
    ],
  })
  vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm')
  vi.spyOn(ElMessage, 'success').mockImplementation(() => {})
  groupsApi.get.mockImplementation(async (id) => detail(id))
  groupsApi.addModule.mockImplementation(async (id) => detail(id))
  groupsApi.removeModule.mockImplementation(async (id) => detail(id))
  modulesApi.list.mockResolvedValue([moduleInfo(7), moduleInfo(8)])
})

afterEach(() => {
  wrapper?.unmount()
  vi.useRealTimers()
  vi.restoreAllMocks()
})

const progress = { group_id: 1, run_id: 'abc', status: 'running', total: 2, success: 0, failed: 0 }

describe('后台手动执行', () => {
  it('后台启动使用显式参数，旧调用仍走同步接口，查询绑定同一分组和任务', async () => {
    const { groupsApi: api } = await vi.importActual('@/api')
    const { default: http } = await import('@/api/http')
    const post = vi.spyOn(http, 'post').mockResolvedValue(progress)
    const get = vi.spyOn(http, 'get').mockResolvedValue(progress)
    const { signal } = new AbortController()
    await api.run(1)
    await api.startRun(1)
    await api.runProgress(1, 'abc', signal)
    expect(post).toHaveBeenNthCalledWith(1, '/groups/1/run')
    expect(post).toHaveBeenNthCalledWith(2, '/groups/1/run', null, { params: { background: true } })
    expect(get).toHaveBeenCalledWith('/groups/1/run', { params: { run_id: 'abc' }, silent: true, signal })
  })

  it('长任务期间只启动一次，刷新后接续原任务并显示提交后的统计', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    groupsApi.startRun.mockResolvedValue(progress)
    groupsApi.runProgress.mockResolvedValue({ ...progress, success: 1 })
    await openPage()
    await click('立即执行')
    await click('立即执行')
    await vi.advanceTimersByTimeAsync(32000)
    expect(groupsApi.startRun).toHaveBeenCalledOnce()
    expect(button('立即执行').element.disabled).toBe(true)
    expect(wrapper.text()).toContain('已完成 1/2')
    wrapper.unmount()
    groupsApi.get.mockResolvedValueOnce({ ...detail(1), active_run: { ...progress, success: 1 } })
    await openPage()
    expect(button('分组设置').element.disabled).toBe(true)
    groupsApi.runProgress.mockResolvedValue({ ...progress, status: 'completed', success: 1, failed: 1 })
    groupsApi.get.mockResolvedValue({ ...detail(1), success_count: 1, failed_count: 1 })
    await vi.advanceTimersByTimeAsync(3000)
    expect(groupsApi.runProgress).toHaveBeenLastCalledWith(1, 'abc', expect.any(AbortSignal))
    expect(ElMessage.success).toHaveBeenCalledWith('执行完成：成功 1，失败 1')
    const cards = wrapper.findAll('stat-card-stub')
    expect(cards.slice(1, 3).map((card) => card.attributes('value'))).toEqual(['1', '1'])
    expect(button('立即执行').element.disabled).toBe(false)
    expect(groupsApi.startRun).toHaveBeenCalledOnce()
    const polls = groupsApi.runProgress.mock.calls.length
    await vi.advanceTimersByTimeAsync(10000)
    expect(groupsApi.runProgress).toHaveBeenCalledTimes(polls)
  })

  it('丢失启动响应后从详情找回运行中的任务，不重发启动请求', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    await openPage()
    groupsApi.startRun.mockRejectedValueOnce(new Error('offline'))
    groupsApi.get.mockResolvedValueOnce({ ...detail(1), active_run: progress })
    groupsApi.runProgress.mockResolvedValue({ ...progress, status: 'completed', success: 2 })
    await click('立即执行')
    expect(button('立即执行').element.disabled).toBe(true)
    await vi.advanceTimersByTimeAsync(2500)
    expect(groupsApi.startRun).toHaveBeenCalledOnce()
    expect(ElMessage.success).toHaveBeenCalledWith('执行完成：成功 2，失败 0')
  })

  it('进度读取中断可恢复，切换分组后中止在途轮询并丢弃迟到的终态', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const late = Promise.withResolvers()
    groupsApi.get.mockResolvedValueOnce({ ...detail(1), active_run: progress })
    groupsApi.runProgress.mockRejectedValueOnce(new Error('offline')).mockReturnValueOnce(late.promise)
    await openPage()
    await vi.advanceTimersByTimeAsync(12000)
    expect(groupsApi.runProgress).toHaveBeenCalledTimes(2)
    expect(button('立即执行').element.disabled).toBe(true)
    const signal = groupsApi.runProgress.mock.calls[1][2]
    await visit(2)
    expect(signal.aborted).toBe(true)
    late.resolve({ ...progress, status: 'completed', success: 2 })
    await flushPromises()
    expect(ElMessage.success).not.toHaveBeenCalled()
    expect(wrapper.get('h1').text()).toBe('分组2')
    expect(button('立即执行').element.disabled).toBe(false)
  })

  it.each(['failed', 'cancelled', 'expired'])('任务 %s 时重新加载且不误报成功', async (status) => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    vi.spyOn(ElMessage, 'warning').mockImplementation(() => {})
    groupsApi.get.mockResolvedValueOnce({ ...detail(1), active_run: progress })
    if (status === 'expired') groupsApi.runProgress.mockRejectedValue({ status: 404 })
    else groupsApi.runProgress.mockResolvedValue({ ...progress, status })
    await openPage()
    await vi.advanceTimersByTimeAsync(5000)
    expect(groupsApi.get).toHaveBeenCalledTimes(2)
    expect(ElMessage.success).not.toHaveBeenCalled()
    expect(ElMessage.warning).toHaveBeenCalledOnce()
    expect(button('立即执行').element.disabled).toBe(false)
  })
})

describe('分组详情的路由与写操作', () => {
  it('旧详情最后返回，执行、保存、添加和删除仍只操作新分组', async () => {
    const first = Promise.withResolvers()
    groupsApi.get.mockReturnValueOnce(first.promise)
    groupsApi.startRun.mockResolvedValue({ success: 2, failed: 0 })
    groupsApi.update.mockResolvedValue(detail(2))
    groupsApi.addModule.mockResolvedValue(detail(2))
    await openPage()
    await visit(2)
    first.resolve(detail(1))
    await flushPromises()
    expect(wrapper.get('h1').text()).toBe('分组2')
    expect(wrapper.text()).not.toContain('模块10')
    await click('立即执行')
    expect(groupsApi.startRun).toHaveBeenCalledWith(2)
    await click('分组设置')
    await click('保存')
    expect(groupsApi.update).toHaveBeenCalledWith(2, expect.objectContaining({ name: '分组2' }))
    await chooseModules([7])
    await click('添加')
    expect(groupsApi.addModule).toHaveBeenCalledWith(2, 7)
    await click('删除分组')
    expect(groupsApi.remove).toHaveBeenCalledWith(2)
    expect(router.currentRoute.value.name).toBe('modules')
  })

  it('切换时关闭弹窗、清空选择，详情和候选模块均返回前禁止写入', async () => {
    await openPage()
    await chooseModules([7])
    const list = Promise.withResolvers()
    modulesApi.list.mockReturnValueOnce(list.promise)
    await visit(2)
    expect(wrapper.find('[role="dialog"]').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('分组1')
    expect(wrapper.findAll('.module-card')).toHaveLength(0)
    for (const label of ['分组设置', '添加模块', '删除分组']) {
      expect(button(label).element.disabled).toBe(true)
    }
    list.resolve([moduleInfo(7)])
    await flushPromises()
    await click('添加模块')
    expect(button('添加').element.disabled).toBe(true)
    await click('取消')
    await click('分组设置')
    groupsApi.get.mockRejectedValueOnce(new Error('not found'))
    await visit(3)
    expect(wrapper.find('[role="dialog"]').exists()).toBe(false)
    expect(button('删除分组').element.disabled).toBe(true)
    expect(wrapper.text()).not.toContain('分组2')
  })

  it('往返同一编号也忽略第一次访问的响应和加载结束事件', async () => {
    const first = Promise.withResolvers()
    const last = Promise.withResolvers()
    groupsApi.get.mockReturnValueOnce(first.promise)
    await openPage()
    await visit(2)
    groupsApi.get.mockReturnValueOnce(last.promise)
    await visit(1)
    first.resolve({ ...detail(1), name: '过期分组' })
    await flushPromises()
    expect(wrapper.text()).not.toContain('过期分组')
    expect(button('分组设置').element.disabled).toBe(true)
    last.resolve(detail(1))
    await flushPromises()
    expect(wrapper.get('h1').text()).toBe('分组1')
  })

  it('错误编号的详情不能用于写入，重新加载当前分组后才可操作', async () => {
    await openPage()
    groupsApi.get.mockResolvedValueOnce(detail(1))
    await visit(2)
    expect(button('删除分组').element.disabled).toBe(true)
    expect(wrapper.text()).not.toContain('分组1')
    await click('重试')
    expect(wrapper.get('h1').text()).toBe('分组2')
    expect(button('删除分组').element.disabled).toBe(false)
  })

  it('旧请求结束时不能解除新分组的写入限制', async () => {
    const old = Promise.withResolvers()
    const current = Promise.withResolvers()
    groupsApi.startRun.mockReturnValueOnce(old.promise).mockReturnValueOnce(current.promise)
    await openPage()
    await click('立即执行')
    await visit(2)
    await click('立即执行')
    old.resolve({ success: 1, failed: 1 })
    await flushPromises()
    expect(button('立即执行').element.disabled).toBe(true)
    expect(ElMessage.success).not.toHaveBeenCalled()
    current.resolve({ success: 2, failed: 0 })
    await flushPromises()
    expect(button('立即执行').element.disabled).toBe(false)
    expect(groupsApi.get).toHaveBeenCalledTimes(3)
    expect(ElMessage.success).toHaveBeenCalledOnce()
  })

  it('切到其它页面后，旧确认失效且不再请求分组', async () => {
    const confirm = Promise.withResolvers()
    ElMessageBox.confirm.mockReturnValueOnce(confirm.promise)
    await openPage()
    await click('删除分组')
    await router.push({ name: 'modules' })
    await flushPromises()
    confirm.resolve('confirm')
    await flushPromises()
    expect(groupsApi.remove).not.toHaveBeenCalled()
    expect(groupsApi.get).toHaveBeenCalledOnce()
  })

  it.each(['删除分组', '移除成员'])('切换后才确认%s，不发送旧操作', async (action) => {
    const confirm = Promise.withResolvers()
    ElMessageBox.confirm.mockReturnValueOnce(confirm.promise)
    await openPage()
    if (action === '删除分组') await click(action)
    else await wrapper.get('[title="移除出分组"]').trigger('click')
    expect(ElMessageBox.confirm).toHaveBeenCalledOnce()
    await visit(2)
    confirm.resolve('confirm')
    await flushPromises()
    expect(groupsApi.remove).not.toHaveBeenCalled()
    expect(groupsApi.removeModule).not.toHaveBeenCalled()
    expect(wrapper.get('h1').text()).toBe('分组2')
  })

  it('批量添加中切换时停止余下请求，保留新分组正在编辑的选择', async () => {
    const adding = Promise.withResolvers()
    groupsApi.addModule.mockReturnValueOnce(adding.promise)
    await openPage()
    await chooseModules([7, 8])
    await click('添加')
    expect(groupsApi.addModule).toHaveBeenCalledWith(1, 7)
    await visit(2)
    await chooseModules([8])
    adding.resolve(detail(1))
    await flushPromises()
    expect(groupsApi.addModule).toHaveBeenCalledTimes(1)
    expect(button('添加').element.disabled).toBe(false)
    expect(wrapper.get('h1').text()).toBe('分组2')
    expect(ElMessage.success).not.toHaveBeenCalled()
  })

  it.each([
    ['保存', 'update'], ['下移', 'reorder'], ['立即执行', 'startRun'],
    ['重新生成', 'regenerateSchedule'], ['删除分组', 'remove'], ['移除成员', 'removeModule'],
  ])('忽略旧分组的%s结果，不覆盖详情、刷新或跳转', async (label, api) => {
    const request = Promise.withResolvers()
    groupsApi[api].mockReturnValueOnce(request.promise)
    await openPage()
    if (['保存', '重新生成'].includes(label)) await click('分组设置')
    if (label === '移除成员') await wrapper.get('[title="移除出分组"]').trigger('click')
    else await click(label)
    expect(groupsApi[api].mock.calls[0][0]).toBe(1)
    await visit(2)
    await click('分组设置')
    request.resolve({ ...detail(1), success: 2, failed: 0 })
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/groups/2')
    expect(wrapper.get('h1').text()).toBe('分组2')
    expect(wrapper.find('[role="dialog"]').exists()).toBe(true)
    expect(groupsApi.get).toHaveBeenCalledTimes(2)
    expect(ElMessage.success).not.toHaveBeenCalled()
  })
})
