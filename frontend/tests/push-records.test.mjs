import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import PushCenterView from '@/views/PushCenterView.vue'
import { pushApi } from '@/api'

vi.mock('@/api', () => ({
  pushApi: {
    listRecords: vi.fn(), listBatches: async () => ({ items: [] }), listDrivers: async () => [],
    getUnifiedSettings: async () => ({}),
  },
}))

const slots = { template: '<div><slot/></div>' }
const records = [
  { kind: 'group_independent', status: 'success' },
  { kind: 'supplement', status: 'pending' },
  { kind: 'future_kind', status: 'other' },
]
let wrapper
async function open() {
  wrapper = mount(PushCenterView, {
    global: {
      stubs: {
        RouterLink: true, ElTabs: slots, ElTabPane: slots, UnifiedTimeoutSettings: true,
        ElTable: { props: ['data'], template: '<div><section v-for="row in data" :key="row.kind + row.status"><slot-row :row="row"><slot/></slot-row></section></div>',
          components: { SlotRow: { props: ['row'], provide() { return { row: this.row } }, ...slots } } },
        ElTableColumn: { props: ['label'], inject: ['row'], template: '<span v-if="label === \'类型\' || label === \'状态\'"><slot :row="row"/></span>' },
        ElSelect: { name: 'ElSelect', props: ['modelValue'], emits: ['change', 'update:modelValue'], ...slots },
        ElOption: { props: ['label', 'value'], template: '<option :value="value">{{ label }}</option>' },
        ElPagination: { name: 'ElPagination', props: ['currentPage'], emits: ['update:currentPage', 'current-change'], template: '<div/>' },
      },
    },
  })
  await flushPromises()
}

beforeEach(() => {
  vi.resetAllMocks()
  pushApi.listRecords.mockResolvedValue({ items: records, total: 50 })
})
afterEach(() => wrapper?.unmount())

it('等待补发、分组独立推送和未知值按原始记录展示，刷新后反映恢复结果', async () => {
  await open()
  const statuses = () => wrapper.findAll('.push-status').map((item) => item.text())
  expect(statuses()).toEqual(['成功', '等待中', 'other'])
  expect(wrapper.find('section section').text()).toContain('分组独立推送')
  expect(wrapper.text()).toContain('future_kind')
  expect(wrapper.get('option[value="group_independent"]').text()).toBe('分组独立推送')
  expect(wrapper.get('option[value="pending"]').text()).toBe('等待中')
  pushApi.listRecords.mockResolvedValue({ items: [{ ...records[1], status: 'success' }], total: 1 })
  await wrapper.find('button').trigger('click')
  await flushPromises()
  expect(statuses()).toEqual(['成功'])
})

it('变更筛选回第一页，旧页结果迟到时不能覆盖新筛选', async () => {
  await open()
  const late = Promise.withResolvers()
  pushApi.listRecords.mockReturnValueOnce(late.promise)
  const pagination = wrapper.getComponent({ name: 'ElPagination' })
  pagination.vm.$emit('update:currentPage', 3)
  pagination.vm.$emit('current-change', 3)
  const [kind, status] = wrapper.findAllComponents({ name: 'ElSelect' })
  for (const [input, value] of [[kind, 'group_independent'], [status, 'success']]) {
    input.vm.$emit('update:modelValue', value)
    input.vm.$emit('change', value)
    await flushPromises()
  }
  expect(pushApi.listRecords).toHaveBeenLastCalledWith({ page: 1, page_size: 15, kind: 'group_independent', status: 'success' })
  late.resolve({ items: [{ kind: 'stale', status: 'failed' }], total: 1 })
  await flushPromises()
  expect(wrapper.text()).not.toContain('stale')
})
