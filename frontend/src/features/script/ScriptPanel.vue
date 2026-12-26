<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import {
  AppstoreOutlined,
  ControlOutlined,
  ReloadOutlined,
  ThunderboltOutlined,
} from '@ant-design/icons-vue'
import { FieldLabelWithHint, PathPickerField, SectionCard } from '@auto-mas/ui'
import { usePanel, type PluginPanelContext } from '@auto-mas/host'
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

interface QuickStatus {
  running: boolean
  state: string
  run_id?: string
  started_at?: string
  finished_at?: string | null
  outcome?: string | null
  message?: string
  log_tail?: string[]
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
  quick?: QuickStatus
}

const props = defineProps<{ panel: PluginPanelContext }>()
const panel = usePanel(props.panel)
const t = (key: string, params?: Record<string, string | number>) =>
  translatePanelLabel(panel, key, params)
const feedback = createOperationFeedback(panel.notify)
const { working, error, run, report } = feedback
const disabled = computed(() => panel.locked.value || panel.busy.value || working.value)
const config = panel.values as unknown as { value: Record<string, any> }
const isSetup = computed(() => panel.target.kind === 'setup')
const fieldError = (group: string, field: string) => panel.fieldErrors.value[`${group}.${field}`]
const runFields = computed<Record<string, any>>(
  () => (config.value.Run ?? config.value.run ?? {}) as Record<string, any>
)
const name = ref('')
const scriptId = computed(() => String(panel.target.scriptId ?? ''))
const locale = computed(() => String(panel.locale.value || 'zh-CN'))
const rootPath = computed(() => String(runFields.value.ok_manager_dir ?? ''))
const exeName = computed(() => String(runFields.value.exe_name ?? 'ScriptManager.App.exe'))
const timeoutMinutes = ref(240)
const pollSeconds = ref(2)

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
    timeoutMinutes.value = Number(fields.run_timeout_minutes ?? 240)
    pollSeconds.value = Number(fields.poll_interval_seconds ?? 2)
  },
  { immediate: true, deep: true }
)

async function saveField(group: string, field: string, value: unknown) {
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
  const value = Number(timeoutMinutes.value)
  if (!Number.isFinite(value)) return
  const rounded = Math.min(1440, Math.max(1, Math.round(value)))
  timeoutMinutes.value = rounded
  if (rounded === Number(runFields.value.run_timeout_minutes ?? 240)) return
  void run(() => saveField('Run', 'run_timeout_minutes', rounded))
}

function commitPoll() {
  const value = Number(pollSeconds.value)
  if (!Number.isFinite(value)) return
  const clamped = Math.min(30, Math.max(0.5, Math.round(value * 10) / 10))
  pollSeconds.value = clamped
  if (clamped === Number(runFields.value.poll_interval_seconds ?? 2)) return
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
const quick = computed<QuickStatus | null>(() => (probe.value?.ok ? probe.value.quick ?? null : null))
const quickRunning = computed(() => Boolean(quick.value?.running))
const quickBusy = ref(false)
const quickMessage = computed(() => {
  const current = quick.value
  if (!current || current.state === 'idle') return ''
  return current.message || t(current.running ? 'quickRunning' : 'quickIdle')
})
const quickAlertType = computed<'info' | 'success' | 'warning' | 'error'>(() => {
  const current = quick.value
  if (!current) return 'info'
  if (current.running) return 'info'
  if (current.state === 'succeeded') return 'success'
  if (current.state === 'cancelled') return 'warning'
  return 'error'
})
const quickDescription = computed(() => {
  const current = quick.value
  if (!current || current.state === 'idle') return ''
  const parts: string[] = []
  if (current.run_id) parts.push(t('quickRunId', { id: current.run_id }))
  if (current.started_at) parts.push(t('quickStartedAt', { time: current.started_at }))
  return parts.join(' · ')
})
let pollTimer: number | undefined
function syncPolling() {
  if (quickRunning.value) {
    if (!pollTimer) pollTimer = window.setInterval(() => void refreshProbe(true), 1500)
  } else if (pollTimer) {
    window.clearInterval(pollTimer)
    pollTimer = undefined
  }
}
watch(quickRunning, syncPolling)
onBeforeUnmount(() => {
  if (pollTimer) window.clearInterval(pollTimer)
})

async function controlQuick(action: 'start_queue' | 'stop_queue') {
  if (!scriptId.value) {
    report(new Error(t('probeMissingScript')))
    return
  }
  const confirmed = await panel.confirm({
    message: t(action === 'start_queue' ? 'controlStartConfirm' : 'controlStopConfirm'),
    danger: action === 'stop_queue',
  })
  if (!confirmed.confirmed) return
  quickBusy.value = true
  try {
    const result = await panel.request<{ ok: boolean; message?: string; detail?: string; quick?: QuickStatus }>(
      'POST',
      '/control',
      { action, scriptId: scriptId.value }
    )
    if (!result.ok || !result.data || result.data.ok !== true) {
      throw new Error(result.data?.message || result.data?.detail || t('controlFailed'))
    }
    if (result.data.quick && probe.value?.ok) {
      probe.value = { ...probe.value, quick: result.data.quick }
    }
    panel.notify('success', t(action === 'start_queue' ? 'controlStarted' : 'controlStopping'))
    await refreshProbe(true)
  } catch (cause) {
    report(cause)
  } finally {
    quickBusy.value = false
  }
}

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
    </SectionCard>

    <ProjectModules
      v-if="probe?.ok"
      :panel="panel"
      :modules="probe.modules ?? []"
      :disabled="disabled || Boolean(probe.running)"
      :running="Boolean(probe.running)"
      @changed="refreshProbe(true)"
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
