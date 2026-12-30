import { ref } from 'vue'
import { defineStore } from 'pinia'
import { systemApi } from '@/api'

export const useAppStore = defineStore('app', () => {
  const meta = ref(null)
  const health = ref(null)
  const metaLoaded = ref(false)
  let metaRequest = 0

  async function fetchMeta(force = false) {
    if (metaLoaded.value && !force) return meta.value
    const request = ++metaRequest
    // Keep display metadata while a refresh is pending, but retire the old upload limit.
    metaLoaded.value = false
    try {
      const data = await systemApi.meta()
      if (request !== metaRequest || !data) return null
      meta.value = data
      metaLoaded.value = true
      return data
    } catch {
      return null
    }
  }

  async function fetchHealth() {
    try {
      health.value = await systemApi.health()
    } catch {
      health.value = null
    }
    return health.value
  }

  return { meta, health, metaLoaded, fetchMeta, fetchHealth }
})
