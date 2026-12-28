<template>
  <div v-loading="loading" class="page-shell group-detail-page">
    <header class="page-header">
      <div class="group-heading">
        <router-link :to="{ name: 'modules' }" class="back-link">
          <el-icon><ArrowLeft /></el-icon>
          返回模块目录
        </router-link>
        <div class="group-title-row">
          <ModuleIcon
            v-if="group.icon_module"
            :icon="group.icon_module.icon"
            :source="group.icon_module.icon_source"
            :icon-data="group.icon_module.icon_data"
            :module-key="group.icon_module.key"
            :module-id="group.icon_module.id"
            :size="46"
            :tone="group.id"
          />
          <div v-else class="group-fallback-icon"><el-icon><Folder /></el-icon></div>
          <div>
            <span class="eyebrow">{{ group.type === 'execution' ? 'EXECUTION GROUP' : 'MODULE GROUP' }}</span>
            <h1 class="page-title">{{ group.name || '分组' }}</h1>
            <p class="page-subtitle">{{ group.description || (group.type === 'execution' ? '按顺序执行组内模块，任一模块失败后停止后续模块。' : '普通分组，自由整理与查看模块。') }}</p>
            <p v-if="group.type === 'execution'" class="schedule-line">
              <el-icon><Calendar /></el-icon>
              {{ describeSchedule(group.start_time, group.end_time, group.repeat_cycle, group.repeat_sub_value) }}
              <strong v-if="group.next_scheduled_at">· 本期执行时间 {{ formatDateTime(group.next_scheduled_at) }}</strong>
              <span v-else-if="group.executed_today">· 本期已执行</span>
              <span v-else>· 本期执行时间尚未生成</span>
            </p>
          </div>
        </div>
      </div>
      <div class="header-actions">
        <el-button :disabled="!canWrite" @click="openSettings"><el-icon><Setting /></el-icon>分组设置</el-button>
        <el-button v-if="group.type === 'execution'" type="primary" :disabled="!canWrite" :loading="action === 'run' || !!progress" @click="runGroup">
          <el-icon><VideoPlay /></el-icon>立即执行
        </el-button>
        <el-button type="danger" plain :disabled="!canWrite" @click="deleteGroup"><el-icon><Delete /></el-icon>删除分组</el-button>
      </div>
    </header>

    <p v-if="progress" role="status" class="schedule-line">
      后台执行中，已完成 {{ progress.success + progress.failed }}/{{ progress.total }} 个模块
      <span v-if="reconnecting">，进度读取中断，正在重试</span>
    </p>

    <section class="stats-grid group-stats">
      <StatCard label="组内模块" :value="group.module_count || members.length" tone="violet">
        <template #icon><el-icon><Grid /></el-icon></template>
      </StatCard>
      <StatCard label="最近成功" :value="group.success_count || 0" tone="mint">
        <template #icon><el-icon><CircleCheck /></el-icon></template>
      </StatCard>
      <StatCard label="最近失败" :value="group.failed_count || 0" tone="amber">
        <template #icon><el-icon><Warning /></el-icon></template>
      </StatCard>
      <StatCard label="下次执行" :value="nextExecutionValue" tone="sky">
        <template #icon><el-icon><Timer /></el-icon></template>
      </StatCard>
    </section>

    <div class="toolbar">
      <div>
        <h2 class="section-title">组内模块</h2>
        <span class="result-note">{{ group.type === 'execution' ? '顺序执行，失败后停止后续模块；可上下调整顺序' : '可自由添加或移除模块' }}</span>
      </div>
      <el-button type="primary" :disabled="!canWrite" @click="openAdd"><el-icon><Plus /></el-icon>添加模块</el-button>
    </div>

    <div v-if="members.length" class="module-grid">
      <article v-for="(module, index) in members" :key="module.id" class="module-card" :class="{ 'is-disabled': !module.enabled }">
        <div class="card-top">
          <ModuleIcon :icon="module.icon" :source="module.icon_source" :icon-data="module.icon_data" :module-key="module.key || module.directory_name" :module-id="module.id" :size="48" :tone="index + module.id" />
          <div class="card-heading">
            <div class="card-title-line">
              <h2 :title="module.name">{{ module.name }}</h2>
              <span class="version-badge">v{{ module.version }}</span>
            </div>
            <div class="card-key-line"><span class="key-hash">#</span><span class="mono">{{ module.key }}</span></div>
          </div>
          <span v-if="group.type === 'execution'" class="order-badge">{{ index + 1 }}</span>
        </div>
        <p class="card-description">{{ module.description || '这个模块还没有填写描述。' }}</p>
        <div class="card-meta">
          <div class="meta-row">
            <span class="meta-label"><el-icon><Timer /></el-icon>时间窗</span>
            <span class="meta-value"><code>{{ module.start_time }}–{{ module.end_time }}</code></span>
          </div>
          <div class="meta-row">
            <span class="meta-label"><el-icon><Clock /></el-icon>最近</span>
            <span class="meta-value last-run-value">
              <template v-if="module.last_status"><StatusTag :status="module.last_status" /><em v-if="module.last_run_at">{{ timeFromNow(module.last_run_at) }}</em></template>
              <span v-else class="meta-idle">尚未执行</span>
            </span>
          </div>
        </div>
        <div class="card-footer">
          <button type="button" class="card-action" @click="goModule(module)"><el-icon><Setting /></el-icon>配置</button>
          <template v-if="group.type === 'execution'">
            <button type="button" class="card-action" :disabled="!canWrite || index === 0" @click="move(index, -1)"><el-icon><ArrowUp /></el-icon>上移</button>
            <button type="button" class="card-action" :disabled="!canWrite || index === members.length - 1" @click="move(index, 1)"><el-icon><ArrowDown /></el-icon>下移</button>
          </template>
          <span class="footer-spacer"></span>
          <button type="button" class="icon-action" title="移除出分组" :disabled="!canWrite" @click="removeMember(module)"><el-icon><Close /></el-icon></button>
        </div>
      </article>
    </div>
    <div v-else-if="group.id" class="panel empty-group">
      <div class="empty-state">
        <div class="empty-state__icon"><el-icon><Folder /></el-icon></div>
        <div class="empty-state__title">分组内还没有模块</div>
        <div class="empty-state__desc">点击“添加模块”将模块加入该分组。</div>
        <el-button type="primary" :disabled="!canWrite" @click="openAdd"><el-icon><Plus /></el-icon>添加模块</el-button>
      </div>
    </div>
    <div v-else-if="!loading" class="panel empty-group">
      分组加载失败。<el-button v-if="routeGroupId" @click="load()">重试</el-button>
    </div>

    <el-dialog v-if="group.id" v-model="addOpen" title="添加模块" width="560px">
      <el-select v-model="selectedToAdd" :disabled="!canWrite" multiple filterable placeholder="选择要加入分组的模块" style="width: 100%">
        <el-option v-for="module in availableModules" :key="module.id" :label="`${module.name} (${module.key})`" :value="module.id" />
      </el-select>
      <template #footer>
        <el-button @click="addOpen = false">取消</el-button>
        <el-button type="primary" :loading="action === 'add'" :disabled="!canWrite || !selectedToAdd.length" @click="addMembers">添加</el-button>
      </template>
    </el-dialog>

    <el-dialog v-if="group.id" v-model="settingsOpen" title="分组设置" width="480px">
      <el-form label-width="86px">
        <el-form-item label="分组名称"><el-input v-model="settingsForm.name" maxlength="120" /></el-form-item>
        <el-form-item label="分组简介">
          <el-input v-model="settingsForm.description" type="textarea" :rows="2" maxlength="1000" show-word-limit placeholder="可自定义分组简介" />
        </el-form-item>
        <el-form-item label="分组图标">
          <el-select v-model="settingsForm.iconId" clearable placeholder="选择组内模块图标" style="width: 100%">
            <el-option v-for="module in members" :key="module.id" :label="module.name" :value="module.id" />
          </el-select>
        </el-form-item>
        <template v-if="group.type === 'execution'">
          <el-form-item label="执行时间">
            <RandomScheduleField
              v-model:start-time="settingsForm.startTime"
              v-model:end-time="settingsForm.endTime"
              v-model:repeat-cycle="settingsForm.repeatCycle"
              v-model:repeat-sub-value="settingsForm.repeatSubValue"
            />
          </el-form-item>
          <el-form-item label="本期执行时间">
            <div class="current-schedule-row">
              <strong>{{ group.next_scheduled_at ? formatDateTime(group.next_scheduled_at) : group.executed_today ? '已执行' : '尚未生成' }}</strong>
              <el-button size="small" :disabled="!canWrite" :loading="action === 'regenerate'" @click="regenerateSchedule">
                <el-icon><Refresh /></el-icon>重新生成
              </el-button>
            </div>
          </el-form-item>
          <el-form-item label="组级推送">
            <el-checkbox v-model="settingsForm.pushUnified">统一推送</el-checkbox>
            <el-checkbox v-model="settingsForm.pushIndependent">独立推送</el-checkbox>
          </el-form-item>
        </template>
      </el-form>
      <template #footer>
        <el-button @click="settingsOpen = false">取消</el-button>
        <el-button type="primary" :disabled="!canWrite" :loading="action === 'save'" @click="saveSettings">保存</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import { computed, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { ArrowDown, ArrowLeft, ArrowUp, Calendar, CircleCheck, Clock, Close, Delete, Folder, Grid, Plus, Refresh, Setting, Timer, VideoPlay, Warning } from '@element-plus/icons-vue'
import ModuleIcon from '@/components/ModuleIcon.vue'
import RandomScheduleField from '@/components/RandomScheduleField.vue'
import StatCard from '@/components/StatCard.vue'
import StatusTag from '@/components/StatusTag.vue'
import { groupsApi, modulesApi } from '@/api'
import { formatDateTime, formatShortDateTime, timeFromNow } from '@/utils/format'
import { describeSchedule } from '@/utils/schedule'
import { groupNextExecutionValue } from '@/utils/groupSchedule'

const route = useRoute()
const router = useRouter()
const loading = ref(false)
const action = ref('')
const progress = ref(null)
const reconnecting = ref(false)
const group = ref({})
const allModules = ref([])
const addOpen = ref(false)
const settingsOpen = ref(false)
const selectedToAdd = ref([])
const settingsForm = ref({})
let currentPage = null

const routeGroupId = computed(() => {
  const raw = route.params.id
  if (!/^[0-9]+$/.test(raw)) return null
  const id = Number(raw)
  return Number.isSafeInteger(id) && id > 0 ? id : null
})
const canWrite = computed(() =>
  !loading.value && !action.value && !progress.value && group.value.id === routeGroupId.value,
)

const members = computed(() => group.value.modules || [])
const nextExecutionValue = computed(() =>
  groupNextExecutionValue(group.value, formatShortDateTime),
)
const availableModules = computed(() => allModules.value.filter((item) => !members.value.some((m) => m.id === item.id)))

// Returning to the same id starts a new visit. Old confirmations and requests
// must not update that visit, even if the numeric group id matches again.
function isCurrent(page) {
  return page === currentPage && page.id === routeGroupId.value
}

function applyDetail(page, detail) {
  if (!isCurrent(page) || detail?.id !== page.id) return false
  group.value = detail
  if (detail.active_run?.group_id === page.id && detail.active_run.status === 'running') {
    followRun(page, detail.active_run)
  }
  return true
}

async function load(page = currentPage) {
  if (!page?.id || !isCurrent(page) || loading.value) return
  loading.value = true
  try {
    const [detail, modules] = await Promise.all([
      groupsApi.get(page.id),
      modulesApi.list(),
    ])
    if (applyDetail(page, detail)) allModules.value = modules
  } catch {
    // HTTP interceptor shows the error.
  } finally {
    if (isCurrent(page)) loading.value = false
  }
}

watch(routeGroupId, (id, _, onCleanup) => {
  const page = { id, confirming: false, controller: new AbortController() }
  currentPage = page
  onCleanup(() => {
    currentPage = null
    clearTimeout(page.pollTimer)
    page.controller.abort()
    if (page.confirming) ElMessageBox.close()
  })
  loading.value = false
  action.value = ''
  progress.value = null
  reconnecting.value = false
  group.value = {}
  allModules.value = []
  selectedToAdd.value = []
  addOpen.value = false
  settingsOpen.value = false
  settingsForm.value = {}
  load(page)
}, { immediate: true })

async function withGroup(name, operation) {
  if (!canWrite.value || !currentPage) return
  const page = currentPage
  action.value = name
  try {
    await operation(page)
  } catch {
    // The user cancelled the confirmation or the HTTP layer reported an error.
  } finally {
    if (isCurrent(page)) action.value = ''
  }
}

async function confirmRemoval(page, message, title, confirmButtonText) {
  page.confirming = true
  try {
    await ElMessageBox.confirm(message, title, { confirmButtonText, cancelButtonText: '取消', type: 'warning' })
  } finally {
    page.confirming = false
  }
}

function goModule(module) {
  router.push({ name: 'module-detail', params: { id: module.id } })
}

function openAdd() {
  if (!canWrite.value) return
  selectedToAdd.value = []
  addOpen.value = true
}

function addMembers() {
  if (!addOpen.value || !selectedToAdd.value.length) return
  return withGroup('add', async (page) => {
    for (const moduleId of [...selectedToAdd.value]) {
      const detail = await groupsApi.addModule(page.id, moduleId)
      if (!applyDetail(page, detail)) return
      selectedToAdd.value = selectedToAdd.value.filter((id) => id !== moduleId)
    }
    addOpen.value = false
    ElMessage.success('模块已加入分组')
  })
}

function removeMember(module) {
  return withGroup('remove', async (page) => {
    const message = `仅将「${module.name}」移出分组，不会删除模块本身。`
    await confirmRemoval(page, message, '移除模块', '移除')
    if (!isCurrent(page)) return
    const detail = await groupsApi.removeModule(page.id, module.id)
    if (applyDetail(page, detail)) ElMessage.success('已移出分组')
  })
}

function move(index, delta) {
  const target = index + delta
  if (target < 0 || target >= members.value.length) return
  const ids = members.value.map((item) => item.id)
  ;[ids[index], ids[target]] = [ids[target], ids[index]]
  return withGroup('move', async (page) => {
    applyDetail(page, await groupsApi.reorder(page.id, ids))
  })
}

function openSettings() {
  if (!canWrite.value) return
  const detail = group.value
  settingsForm.value = {
    name: detail.name || '',
    description: detail.description || '',
    iconId: detail.icon_module_id || null,
    startTime: detail.start_time || '08:00',
    endTime: detail.end_time || '09:00',
    repeatCycle: detail.repeat_cycle || 'daily',
    repeatSubValue: detail.repeat_sub_value || '',
    pushUnified: Boolean(detail.push_unified),
    pushIndependent: Boolean(detail.push_independent),
  }
  settingsOpen.value = true
}

function saveSettings() {
  if (!settingsOpen.value || !canWrite.value) return
  const form = settingsForm.value
  if (!form.name.trim()) {
    ElMessage.warning('请填写分组名称')
    return
  }
  return withGroup('save', async (page) => {
    const execution = group.value.type === 'execution'
    const detail = await groupsApi.update(page.id, {
      name: form.name.trim(),
      description: form.description,
      icon_module_id: form.iconId || null,
      clear_icon: !form.iconId,
      start_time: execution ? form.startTime : null,
      end_time: execution ? form.endTime : null,
      repeat_cycle: execution ? form.repeatCycle : null,
      repeat_sub_value: execution ? form.repeatSubValue : null,
      push_unified: execution && form.pushUnified,
      push_independent: execution && form.pushIndependent,
    })
    if (!applyDetail(page, detail)) return
    settingsOpen.value = false
    ElMessage.success('分组设置已保存')
  })
}

function regenerateSchedule() {
  if (!settingsOpen.value || group.value.type !== 'execution') return
  return withGroup('regenerate', async (page) => {
    const result = await groupsApi.regenerateSchedule(page.id)
    if (!isCurrent(page)) return
    ElMessage.success(result.message || '本期执行时间已重新生成')
    await load(page)
  })
}

function followRun(page, run) {
  if (!isCurrent(page) || run.group_id !== page.id || !run.run_id) return
  progress.value = run
  clearTimeout(page.pollTimer)
  page.pollTimer = setTimeout(() => pollRun(page, run.run_id), reconnecting.value ? 5000 : 2000)
}

async function pollRun(page, runId) {
  if (!isCurrent(page) || progress.value?.run_id !== runId) return
  let result
  try {
    result = await groupsApi.runProgress(page.id, runId, page.controller.signal)
  } catch (error) {
    if (!isCurrent(page) || progress.value?.run_id !== runId) return
    if (!error.status || error.status >= 500 || error.status === 429) {
      reconnecting.value = true
      followRun(page, progress.value)
      return
    }
  }
  if (!isCurrent(page) || progress.value?.run_id !== runId) return
  reconnecting.value = false
  if (result?.run_id !== runId || result.group_id !== page.id) {
    result = null
  } else if (result.status === 'running') {
    followRun(page, result)
    return
  }
  progress.value = null
  await finishRun(page, result)
}

async function finishRun(page, result) {
  if (result?.status === 'completed') {
    group.value.success_count = result.success
    group.value.failed_count = result.failed
    ElMessage.success(`执行完成：成功 ${result.success}，失败 ${result.failed}`)
  } else if (result?.status === 'cancelled') ElMessage.warning('分组执行已取消')
  else if (result?.status === 'failed') ElMessage.warning('分组执行异常中断，请核对执行日志')
  else ElMessage.warning('未能确认分组执行结果，请核对执行日志')
  await load(page)
}

function runGroup() {
  if (group.value.type !== 'execution') return
  return withGroup('run', async (page) => {
    let result
    try {
      result = await groupsApi.startRun(page.id)
    } catch {
      // The worker might already be running when the start response is lost.
      if (isCurrent(page)) await load(page)
      return
    }
    if (!isCurrent(page)) return
    if (result.status === 'running') followRun(page, result)
    else if (!result.run_id && Number.isInteger(result.success) && Number.isInteger(result.failed)) {
      // An older server may ignore the background option and respond synchronously.
      await finishRun(page, { ...result, status: 'completed' })
    } else await finishRun(page, result.group_id === page.id ? result : null)
  })
}

function deleteGroup() {
  return withGroup('delete', async (page) => {
    const message = `删除分组「${group.value.name}」只删除分组本身，不会删除组内模块。`
    await confirmRemoval(page, message, '删除分组', '删除')
    if (!isCurrent(page)) return
    await groupsApi.remove(page.id)
    if (!isCurrent(page)) return
    ElMessage.success('分组已删除')
    await router.push({ name: 'modules' })
  })
}
</script>

<style scoped>
.group-detail-page { padding-top: 30px; }
.group-heading { display: flex; flex-direction: column; gap: 12px; }
.back-link { display: inline-flex; align-items: center; gap: 5px; color: #6b7280; text-decoration: none; font-size: 13px; }
.group-title-row { display: flex; align-items: center; gap: 14px; }
.schedule-line { display: flex; align-items: center; flex-wrap: wrap; gap: 5px; margin: 6px 0 0; color: #6b7280; font-size: 13px; }
.schedule-line strong { color: #374151; font-weight: 600; }
.current-schedule-row { display: flex; align-items: center; justify-content: space-between; width: 100%; gap: 10px; color: #374151; }
.group-fallback-icon { display: grid; width: 46px; height: 46px; place-items: center; color: #7c6ee6; background: linear-gradient(145deg, #f4f0ff, #e8e1ff); border-radius: 14px; font-size: 22px; }
.group-stats { margin: 20px 0; }
.toolbar { display: flex; align-items: center; justify-content: space-between; margin: 24px 0 14px; }
.section-title { margin: 0; font-size: 18px; }
.module-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(320px, 1fr)); gap: 18px; }
.module-card { position: relative; display: flex; flex-direction: column; gap: 14px; padding: 20px; background: #fff; border: 1px solid #e8ebf4; border-radius: 18px; box-shadow: 0 8px 24px rgba(30, 41, 59, .05); }
.module-card.is-disabled { opacity: .68; }
.card-top { display: flex; align-items: flex-start; gap: 13px; }
.card-heading { flex: 1; min-width: 0; }
.card-title-line { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.card-title-line h2 { margin: 0; font-size: 16px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 190px; }
.version-badge { padding: 2px 7px; font-size: 11px; color: #6b7280; background: #f3f4f6; border-radius: 999px; }
.card-key-line { display: flex; align-items: center; gap: 4px; margin-top: 5px; color: #6b7280; font-size: 12px; overflow: hidden; }
.card-description { margin: 0; color: #6b7280; font-size: 13px; line-height: 1.6; min-height: 42px; }
.card-meta { display: flex; flex-direction: column; gap: 9px; padding-top: 12px; border-top: 1px dashed #e5e7eb; }
.meta-row { display: flex; align-items: center; justify-content: space-between; gap: 10px; font-size: 13px; }
.meta-label { display: inline-flex; align-items: center; gap: 5px; color: #6b7280; }
.meta-value { display: inline-flex; align-items: center; gap: 6px; color: #374151; }
.card-footer { display: flex; align-items: center; gap: 8px; padding-top: 12px; border-top: 1px solid #f0f2f8; }
.card-action { display: inline-flex; align-items: center; gap: 4px; padding: 5px 8px; color: #4b5563; background: transparent; border: 0; border-radius: 8px; cursor: pointer; font-size: 12px; }
.card-action:hover:not(:disabled) { color: #4f46e5; background: #f5f3ff; }
.card-action:disabled { opacity: .35; cursor: not-allowed; }
.footer-spacer { flex: 1; }
.icon-action { display: grid; width: 28px; height: 28px; place-items: center; color: #6b7280; background: transparent; border: 0; border-radius: 8px; cursor: pointer; }
.icon-action:hover { color: #dc2626; background: #fef2f2; }
.order-badge { display: grid; width: 24px; height: 24px; place-items: center; color: #4f46e5; background: #eef2ff; border-radius: 8px; font-size: 12px; font-weight: 700; }
.empty-group { padding: 44px 20px; }
</style>
