import { computed, onBeforeUnmount, ref } from 'vue'

export function useLogPage(fetchPage, pageSize, filters) {
  const logs = ref([])
  const total = ref(0)
  const page = ref(1)
  const loading = ref(false)
  const query = computed(() => ({ page: page.value, page_size: pageSize, ...filters() }))
  let latest = 0
  let inFlight = null

  function pollLogs() {
    if (inFlight !== query.value) return loadLogs()
  }
  let active = true

  async function loadLogs() {
    if (!active) return
    const params = query.value
    inFlight = params
    const request = ++latest
    // A filter may already have changed before the control emits its change event.
    const current = () => active && request === latest && params === query.value
    loading.value = true
    try {
      const data = await fetchPage(params)
      if (!current()) return
      const lastPage = Math.max(1, data.pages ?? Math.ceil(data.total / pageSize))
      if (params.page > lastPage) {
        page.value = lastPage
        return loadLogs()
      }
      logs.value = data.items
      total.value = data.total
    } catch {
      // The HTTP layer reports errors. Leave the last successful page visible.
    } finally {
      if (active && request === latest) {
        inFlight = null
        loading.value = false
      }
    }
  }

  function reload() {
    page.value = 1
    return loadLogs()
  }

  onBeforeUnmount(() => { active = false })
  return { logs, total, page, loading, loadLogs, pollLogs, reload, isActive: () => active }
}
