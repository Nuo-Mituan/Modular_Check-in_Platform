import { expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import UnifiedTimeoutSettings from '@/components/UnifiedTimeoutSettings.vue'

it('auto-imports the Element Plus time picker and switch without global registration', async () => {
  const wrapper = mount(UnifiedTimeoutSettings, { props: { time: '21:45' } })
  try {
    expect(wrapper.findComponent({ name: 'ElTimePicker' }).exists()).toBe(true)
    await wrapper.get('[role="switch"]').trigger('click')
    expect(wrapper.emitted('save')).toEqual([[{ enabled: true, time: '21:45' }]])
  } finally {
    wrapper.unmount()
  }
})
