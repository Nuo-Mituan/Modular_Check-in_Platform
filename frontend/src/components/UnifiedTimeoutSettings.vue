<template>
  <section class="panel timeout-panel">
    <div class="panel-head">
      <div>
        <div class="panel-title">超时推送兜底</div>
        <div class="panel-desc">
          参与统一推送的模块将在此时间停止网络超时重试。
        </div>
      </div>
      <el-switch
        v-model="enabledModel"
        :loading="saving"
        :disabled="disabled || saving"
        active-text="开启兜底"
        inactive-text="不兜底"
        @change="save"
      />
    </div>
    <div class="panel-body timeout-body">
      <span class="timeout-label">重试截止时间</span>
      <el-time-picker
        v-model="timeModel"
        format="HH:mm"
        value-format="HH:mm"
        :clearable="false"
        :disabled="disabled || saving"
        placeholder="23:30"
        @change="save"
      />
      <p class="timeout-note">
        开启兜底后，主触发未成功时会在同一时间尝试发送。关闭兜底发送时，重试截止时间仍然生效。
      </p>
    </div>
  </section>
</template>

<script setup>
import { ref, watch } from 'vue'

const props = defineProps({
  enabled: { type: Boolean, default: false },
  time: { type: String, default: '23:30' },
  saving: { type: Boolean, default: false },
  disabled: { type: Boolean, default: false },
})
const emit = defineEmits(['update:enabled', 'update:time', 'save'])

const enabledModel = ref(props.enabled)
const timeModel = ref(props.time)
watch(() => props.enabled, (value) => { enabledModel.value = value })
watch(() => props.time, (value) => { timeModel.value = value })

function save() {
  if (props.disabled || props.saving) return
  timeModel.value ||= '23:30'
  emit('update:enabled', enabledModel.value)
  emit('update:time', timeModel.value)
  emit('save', { enabled: enabledModel.value, time: timeModel.value })
}
</script>

<style scoped>
.timeout-body {
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
  align-items: center;
}

.timeout-label {
  color: #56607a;
  font-weight: 600;
}

.timeout-note {
  flex-basis: 100%;
  margin: 0;
  color: #8a6d3b;
  line-height: 1.7;
}
</style>
