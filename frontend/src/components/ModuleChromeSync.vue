<template>
  <div class="chrome-sync" :class="{ disabled: !supported }">
    <div class="chrome-sync-copy">
      <strong>同步全局 Chrome 版本</strong>
      <span v-if="supported">开启后，全局版本变更会自动写入本模块并保存。</span>
      <span v-else>该模块不支持自定义 Chrome 版本。</span>
    </div>
    <el-tooltip
      :disabled="supported"
      content="该模块不支持自定义 Chrome 版本"
      placement="top"
    >
      <span>
        <el-switch
          :model-value="enabled"
          :disabled="!supported || loading"
          :loading="loading"
          @change="handleChange"
        />
      </span>
    </el-tooltip>
  </div>
</template>

<script setup>
import { onMounted, ref, watch } from 'vue'
import { useChromeStore } from '@/stores/chrome'
import { modulesApi } from '@/api'

const props = defineProps({
  moduleId: { type: Number, required: true },
  supported: { type: Boolean, default: false },
})
const emit = defineEmits(['version', 'update:enabled', 'sync-error'])
const chrome = useChromeStore()
const enabled = ref(false)
const loading = ref(false)
let requestId = 0

async function syncSwitch(moduleId, value) {
  const request = ++requestId
  const initialVersion = chrome.chromeMajorVersion
  loading.value = true
  try {
    const data = value === undefined
      ? await modulesApi.getChromeSync(moduleId)
      : await modulesApi.updateChromeSync(moduleId, { enabled: value })
    if (request !== requestId) return
    enabled.value = Boolean(data.enabled)
    emit('update:enabled', enabled.value)
    if (data.chrome_version != null) emit('version', Number(data.chrome_version))
  } catch {
    // Keep the last confirmed switch value. The HTTP layer reports the error.
  } finally {
    if (request === requestId) {
      loading.value = false
      if (initialVersion !== chrome.chromeMajorVersion) verifyVersion()
    }
  }
}

function handleChange(value) {
  if (!props.supported || loading.value) return
  return syncSwitch(props.moduleId, Boolean(value))
}

async function verifyVersion() {
  if (!enabled.value || loading.value) return
  const request = ++requestId
  const moduleId = props.moduleId
  try {
    const detail = await modulesApi.get(moduleId)
    if (request !== requestId) return
    const value = detail?.params?.chrome_version
    if (value == null) return
    emit('version', Number(value))
    if (Number(value) !== chrome.chromeMajorVersion) {
      emit('sync-error', {
        moduleId,
        code: 'VERSION_MISMATCH',
        message: '模块 Chrome 版本与全局值不一致，请检查同步状态',
      })
    }
  } catch {
    if (request !== requestId) return
    emit('sync-error', {
      moduleId,
      code: 'READ_FAILED',
      message: '读取 Chrome 同步状态失败，请重试',
    })
  }
}

watch(() => chrome.chromeMajorVersion, verifyVersion)
watch(() => props.moduleId, (moduleId, _, onCleanup) => {
  onCleanup(() => { requestId++ })
  enabled.value = false
  emit('update:enabled', false)
  syncSwitch(moduleId)
}, { immediate: true })

onMounted(async () => {
  await chrome.load().catch(() => {})
})
</script>

<style scoped>
.chrome-sync {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  padding: 10px 12px;
  margin-bottom: 12px;
  border: 1px solid rgba(120, 130, 160, 0.18);
  border-radius: 10px;
  background: rgba(250, 251, 255, 0.7);
}
.chrome-sync-copy { display: flex; flex-direction: column; gap: 3px; }
.chrome-sync-copy strong { font-size: 13px; }
.chrome-sync-copy span { color: #7a8194; font-size: 12px; }
.chrome-sync.disabled { opacity: 0.72; }
</style>
