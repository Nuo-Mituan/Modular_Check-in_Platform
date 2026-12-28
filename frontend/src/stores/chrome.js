import { computed, ref } from 'vue'
import { defineStore } from 'pinia'
import { systemApi } from '@/api'

const DEFAULT_CHROME_VERSION = 156

export const useChromeStore = defineStore('chrome', () => {
  const chromeMajorVersion = ref(DEFAULT_CHROME_VERSION)
  const loaded = ref(false)
  const pendingSaves = ref(0)
  const saving = computed(() => pendingSaves.value > 0)
  const degraded = ref(false)
  let readSequence = 0
  let saveSequence = 0
  let lastSuccessfulSave = 0

  function normalize(value) {
    const number = Number(value)
    if (!Number.isInteger(number) || number < 1 || number > 999) return null
    return number
  }

  function applySettings(data, fallback) {
    chromeMajorVersion.value = normalize(data.chrome_major_version) ?? fallback
    degraded.value = Boolean(data.degraded)
    loaded.value = true
  }

  async function load(force = false) {
    if (loaded.value && !force) return chromeMajorVersion.value
    const request = ++readSequence
    const data = await systemApi.getChromeSettings()
    if (request === readSequence) applySettings(data, DEFAULT_CHROME_VERSION)
    return chromeMajorVersion.value
  }

  async function update(value) {
    const next = normalize(value)
    if (next === null) {
      throw new Error('Chrome 版本必须是 1-999 的整数')
    }
    const request = ++saveSequence
    pendingSaves.value++
    try {
      const data = await systemApi.updateChromeSettings({ chrome_major_version: next })
      if (request > lastSuccessfulSave) {
        lastSuccessfulSave = request
        // Invalidate reads started before or during this successful write.
        readSequence++
        applySettings(data, next)
      }
      return data
    } finally {
      pendingSaves.value--
    }
  }

  return { chromeMajorVersion, degraded, loaded, saving, load, update }
})
