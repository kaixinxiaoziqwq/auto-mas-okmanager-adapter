<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import {
  AppstoreOutlined,
  ControlOutlined,
  ReloadOutlined,
  ThunderboltOutlined,
} from '@ant-design/icons-vue'
import { FieldLabelWithHint, PathPickerField, SectionCard } from '@auto-mas/ui'
import { usePanel, type PluginPanelContext, type PluginPanelValue } from '@auto-mas/host'
import { createOperationFeedback } from '../../shared/operationFeedback'
import { translatePanelLabel } from '../../shared/panelLabels'
import type { ProjectModule } from '../../shared/projectTypes'
import ProjectModules from '../shared/ProjectModules.vue'

interface ProbeProject {
  id: string
  name: string
  installed: boolean
  queued: boolean
}

interface ChildSessionGuard {
  enforced: boolean
  forced_blocked_tasks: string[]
  blocked_tasks: string[]
}

interface ProbeResult {
  ok: boolean
  message?: string
  root?: string
  executable?: string
  history_exists?: boolean
  running?: boolean
  has_projects?: boolean
  projects?: ProbeProject[]
  modules?: ProjectModule[]
  child_session?: ChildSessionGuard
}

const props = defineProps<{ panel: PluginPanelContext }>()
const panel = usePanel(props.panel)
const t = (key: string, params?: Record<string, string | number>) =>
  translatePanelLabel(panel, key, params)
const feedback = createOperationFeedback(panel.notify)
const { error, run } = feedback
// 保存中的单次操作由宿主 useSaveQueue 和字段自身的反馈队列协调；不再用全页布尔锁吞掉紧接着的其他点击。
const disabled = computed(() => panel.locked.value || panel.busy.value)
const config = panel.values as unknown as { value: Record<string, any> }
const isSetup = computed(() => panel.target.kind === 'setup')
const fieldError = (group: string, field: string) => panel.fieldErrors.value[`${group}.${field}`]
const runFields = computed<Record<string, any>>(
  () => (config.value.Run ?? config.value.run ?? {}) as Record<string, any>
)
const name = ref('')
const locale = computed(() => String(panel.locale.value || 'zh-CN'))
const rootPath = computed(() => String(runFields.value.ok_manager_dir ?? ''))
const exeName = computed(() => String(runFields.value.exe_name ?? 'ScriptManager.App.exe'))
const timeoutMinutes = ref<number | null>(240)
const pollSeconds = ref<number | null>(2)

function numericInput(value: unknown, fallback: number): number {
  if (value === null || value === undefined || value === '' || typeof value === 'boolean') return fallback
  const parsed = Number(value)
  return Number.isFinite(parsed) ? parsed : fallback
}

const probe = ref<ProbeResult | null>(null)
const probing = ref(false)
let probeSequence = 0

watch(
  () => config.value.info?.name,
  value => {
    name.value = String(value ?? '')
  },
  { immediate: true }
)

watch(
  runFields,
  fields => {
    timeoutMinutes.value = numericInput(fields.run_timeout_minutes, 240)
    pollSeconds.value = numericInput(fields.poll_interval_seconds, 2)
  },
  { immediate: true, deep: true }
)

async function saveField(group: string, field: string, value: PluginPanelValue) {
  const result = await panel.saveConfig([{ group, field, value }], isSetup.value ? 'draft' : 'commit')
  if (!result.ok) throw new Error(result.message || t('saveFailed'))
}

function commitName() {
  if (name.value === String(config.value.info?.name ?? '')) return
  void run(() => saveField('info', 'name', name.value))
}

function selectRootPath() {
  void run(async () => {
    const picked = await panel.pickPath({ mode: 'folder' })
    if (picked.code || picked.ok === false) throw new Error(t('pickerUnavailable'))
    if (picked.path && picked.path !== rootPath.value) {
      await saveField('Run', 'ok_manager_dir', picked.path)
    }
  })
}

function commitTimeout() {
  const raw: unknown = timeoutMinutes.value
  // 清空 Ant Design 数字框会得到 null；不能走 Number(null) === 0 被静默钳制保存。
  if (raw === null || raw === undefined || raw === '' || typeof raw === 'boolean' || !Number.isFinite(Number(raw))) {
    timeoutMinutes.value = numericInput(runFields.value.run_timeout_minutes, 240)
    panel.notify('error', t('timeoutInvalid'))
    return
  }
  const rounded = Math.min(1440, Math.max(1, Math.round(Number(raw))))
  timeoutMinutes.value = rounded
  if (rounded === numericInput(runFields.value.run_timeout_minutes, 240)) return
  void run(() => saveField('Run', 'run_timeout_minutes', rounded))
}

function commitPoll() {
  const raw: unknown = pollSeconds.value
  if (raw === null || raw === undefined || raw === '' || typeof raw === 'boolean' || !Number.isFinite(Number(raw))) {
    pollSeconds.value = numericInput(runFields.value.poll_interval_seconds, 2)
    panel.notify('error', t('pollInvalid'))
    return
  }
  const clamped = Math.min(30, Math.max(0.5, Math.round(Number(raw) * 10) / 10))
  pollSeconds.value = clamped
  if (clamped === numericInput(runFields.value.poll_interval_seconds, 2)) return
  void run(() => saveField('Run', 'poll_interval_seconds', clamped))
}

async function refreshProbe(silent = false) {
  const path = rootPath.value.trim()
  const sequence = ++probeSequence
  if (!path) {
    probe.value = null
    probing.value = false
    return
  }
  if (!silent) probing.value = true
  try {
    // 每次探测/刷新都带新 nonce：宿主 fetch 默认走 HTTP 缓存，同一 URL 可能拿到旧任务列表。
    const query = new URLSearchParams({
      path,
      exe_name: exeName.value,
      locale: locale.value,
      _ts: `${Date.now()}-${sequence}`,
    })
    const result = await panel.request<ProbeResult>('GET', `/status?${query.toString()}`)
    if (sequence !== probeSequence) return
    const body = result.data
    if (result.ok && body?.ok) probe.value = body
    else probe.value = { ok: false, message: body?.message || body?.detail || t('probeFailed') }
  } catch (cause) {
    if (sequence === probeSequence) {
      probe.value = { ok: false, message: cause instanceof Error ? cause.message : String(cause) }
    }
  } finally {
    if (!silent && sequence === probeSequence) probing.value = false
  }
}

watch(
  [rootPath, exeName, locale, () => panel.configRevision.value],
  () => {
    void refreshProbe()
  },
  { immediate: true }
)

const installedProjects = computed(() =>
  (probe.value?.projects ?? []).filter(project => project.installed || project.queued)
)
const queuedCount = computed(
  () => (probe.value?.projects ?? []).filter(project => project.queued).length
)
const probeMessage = computed(() => {
  const current = probe.value
  if (!current) return t('probing')
  if (!current.ok) return current.message || t('probeFailed')
  if (current.running) return t('statusRunning')
  if (!current.has_projects) return t('statusNoProjects')
  return t('statusReady', { count: installedProjects.value.length, queued: queuedCount.value })
})
const probeDetail = computed(() => {
  const current = probe.value
  if (!current?.ok) return ''
  return `${t('resolvedDir')}${current.root ?? rootPath.value}`
})
// 不论是 MAS 任务运行（含托盘/子会话）还是外部打开 OK 管家，只要后端 running=true 就低频轮询；
// 退出后自动刷新解锁，无需用户手动反复点「重新检测」。当前面板不再暴露快捷开始/停止队列按钮。
const externalRunning = computed(() => Boolean(probe.value?.ok && probe.value.running))
const externalHint = computed(() => (externalRunning.value ? t('runningPollHint') : ''))
let pollTimer: number | undefined
function syncPolling() {
  if (externalRunning.value) {
    if (!pollTimer) pollTimer = window.setInterval(() => void refreshProbe(true), 3000)
  } else if (pollTimer) {
    window.clearInterval(pollTimer)
    pollTimer = undefined
  }
}
watch(externalRunning, syncPolling, { immediate: true })
onBeforeUnmount(() => {
  if (pollTimer) window.clearInterval(pollTimer)
})

const customProjects = computed(() =>
  (probe.value?.projects ?? [])
    .filter(project => project.installed || project.queued)
    .filter(project => !(probe.value?.modules ?? []).some(module => module.id === project.id))
    .map(project => project.name)
)

</script>

<template>
  <a-form layout="vertical" class="okm-panel">
    <a-alert v-if="error" type="error" show-icon closable :message="error" @close="error = ''" />

    <SectionCard :title="t('basicInfo')" :icon="AppstoreOutlined">
      <a-row :gutter="24">
        <a-col :xs="24" :md="12">
          <a-form-item
            :label="t('scriptName')"
            :help="fieldError('info', 'name')"
            :validate-status="fieldError('info', 'name') ? 'error' : undefined"
          >
            <a-input
              v-model:value="name"
              size="large"
              :disabled="disabled"
              :placeholder="t('scriptNamePlaceholder')"
              @blur="commitName"
              @press-enter="commitName"
            />
          </a-form-item>
        </a-col>
        <a-col :xs="24" :md="12">
          <a-form-item
            :help="fieldError('Run', 'ok_manager_dir')"
            :validate-status="fieldError('Run', 'ok_manager_dir') ? 'error' : undefined"
          >
            <template #label>
              <FieldLabelWithHint
                :text="t('installDirectory')"
                :hint="t('installDirectoryHint')"
                variant="form"
              />
            </template>
            <PathPickerField
              :model-value="rootPath"
              mode="folder"
              :placeholder="t('installDirectoryHint')"
              :pick-label="t('pickDirectory')"
              :disabled="disabled"
              @pick="selectRootPath"
            />
            <span v-if="rootPath" class="okm-control-hint" role="status">
              {{ probe?.ok ? probeDetail : probing ? t('probing') : '' }}
            </span>
          </a-form-item>
        </a-col>
      </a-row>
    </SectionCard>

    <SectionCard :title="t('okManagerStatus')" :icon="ControlOutlined">
      <a-spin :spinning="probing">
        <a-alert v-if="!rootPath" type="info" show-icon :message="t('probeUnavailable')" />
        <a-alert
          v-else-if="probe"
          :type="
            !probe.ok
              ? 'error'
              : probe.running
                ? 'warning'
                : probe.has_projects
                  ? 'success'
                  : 'info'
          "
          show-icon
          :message="probeMessage"
          :description="probeDetail"
        />
        <a-alert v-else type="info" show-icon :message="t('probing')" />

        <div v-if="probe?.ok && installedProjects.length" class="okm-status-tags">
          <a-tag
            v-for="project in installedProjects"
            :key="project.id"
            :color="project.queued ? 'blue' : undefined"
          >
            {{ project.name }}{{ project.queued ? ` · ${t('queuedTag')}` : '' }}
          </a-tag>
        </div>
      </a-spin>

      <div class="okm-actions">
        <a-button :loading="probing" :disabled="disabled || !rootPath" @click="refreshProbe()">
          <template #icon><ReloadOutlined /></template>
          {{ t('refreshProbe') }}
        </a-button>
      </div>
      <span class="okm-control-hint">{{ t('probeScopeHint') }}</span>
      <span v-if="probe?.ok && externalHint" class="okm-control-hint" role="status">{{ externalHint }}</span>
    </SectionCard>

    <ProjectModules
      v-if="probe?.ok && !isSetup"
      :panel="panel"
      :modules="probe.modules ?? []"
      :disabled="disabled || Boolean(probe.running)"
      :running="Boolean(probe.running)"
      :expected-root="probe.root ?? ''"
      :custom-projects="customProjects"
      @changed="refreshProbe(true)"
    />
    <a-alert
      v-else-if="probe?.ok && isSetup"
      type="info"
      show-icon
      :message="t('setupDraftReadonly')"
    />

    <SectionCard :title="t('runSettings')" :icon="ThunderboltOutlined">
      <a-row :gutter="24">
        <a-col :xs="24" :md="12">
          <a-form-item
            :help="fieldError('Run', 'run_timeout_minutes')"
            :validate-status="fieldError('Run', 'run_timeout_minutes') ? 'error' : undefined"
          >
            <template #label>
              <FieldLabelWithHint
                :text="t('timeoutLabel')"
                :hint="t('timeoutHint')"
                variant="form"
              />
            </template>
            <a-input-number
              v-model:value="timeoutMinutes"
              :min="1"
              :max="1440"
              :step="1"
              :precision="0"
              :addon-after="t('minutes')"
              style="width: 100%"
              :disabled="disabled"
              @blur="commitTimeout"
              @press-enter="commitTimeout"
            />
          </a-form-item>
        </a-col>
        <a-col :xs="24" :md="12">
          <a-form-item
            :help="fieldError('Run', 'poll_interval_seconds')"
            :validate-status="fieldError('Run', 'poll_interval_seconds') ? 'error' : undefined"
          >
            <template #label>
              <FieldLabelWithHint
                :text="t('pollIntervalLabel')"
                :hint="t('pollIntervalHint')"
                variant="form"
              />
            </template>
            <a-input-number
              v-model:value="pollSeconds"
              :min="0.5"
              :max="30"
              :step="0.1"
              :addon-after="t('seconds')"
              style="width: 100%"
              :disabled="disabled"
              @blur="commitPoll"
              @press-enter="commitPoll"
            />
          </a-form-item>
        </a-col>
      </a-row>
      <a-form-item :label="t('childSessionGuardLabel')">
        <div class="okm-project-switch-row">
          <a-checkbox :checked="true" :disabled="true" :title="'\\AUTO-MAS_AutoStart'">
            AUTO-MAS_AutoStart · {{ t('childSessionGuardChecked') }}
          </a-checkbox>
          <a-tag
            v-if="probe?.ok && probe.child_session && !probe.child_session.enforced"
            color="warning"
          >
            {{ t('childSessionGuardPending') }}
          </a-tag>
        </div>
        <span class="okm-control-hint">{{ t('childSessionGuardHint') }}</span>
      </a-form-item>
      <a-alert type="info" show-icon :message="t('exclusiveTitle')" :description="t('exclusiveHint')" />
      <span class="okm-control-hint">{{ t('logsHint') }}</span>
    </SectionCard>
  </a-form>
</template>
