<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import {
  ControlOutlined,
  ReloadOutlined,
  ThunderboltOutlined,
} from '@ant-design/icons-vue'
import { BasicInfoBlock, NotifyBlock, ScriptHooksBlock } from '@auto-mas/blocks'
import { SectionCard } from '@auto-mas/ui'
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
const { working, error, report } = feedback
const disabled = computed(() => panel.locked.value || panel.busy.value || working.value)
const config = panel.values as unknown as { value: Record<string, any> }
const scriptId = computed(() => String(panel.target.scriptId ?? ''))
const locale = computed(() => String(panel.locale.value || 'zh-CN'))

const probe = ref<ProbeResult | null>(null)
const probing = ref(false)
let probeSequence = 0

async function refreshProbe(silent = false) {
  const id = scriptId.value
  const sequence = ++probeSequence
  if (!id) {
    probe.value = { ok: false, message: t('probeMissingScript') }
    probing.value = false
    return
  }
  if (!silent) probing.value = true
  try {
    // 每次探测/刷新都带新 nonce，避免宿主 fetch 命中旧任务列表的 HTTP 缓存。
    const query = new URLSearchParams({
      scriptId: id,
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
  [scriptId, locale, () => panel.configRevision.value],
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
  return `${t('resolvedDir')}${current.root ?? ''}`
})
const lastResult = computed(() => String(config.value.info?.last_result || '').trim() || t('noLastResult'))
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
  <div class="okm-page">
    <a-alert v-if="error" type="error" show-icon closable :message="error" @close="error = ''" />

    <BasicInfoBlock :panel="panel">
      <a-alert
        v-if="probe && !probe.ok"
        type="warning"
        show-icon
        :message="probe.message || t('probeFailed')"
      />
      <template v-else-if="probe?.ok">
        <a-row :gutter="24">
          <a-col :xs="24" :md="12">
            <a-form-item :label="t('accountQueueMode')">
              <a-input :value="t('accountQueueModeValue')" size="large" readonly :disabled="true" />
            </a-form-item>
          </a-col>
          <a-col :xs="24" :md="12">
            <a-form-item :label="t('lastResultLabel')">
              <a-input :value="lastResult" size="large" readonly :disabled="true" />
            </a-form-item>
          </a-col>
        </a-row>
      </template>
    </BasicInfoBlock>

    <a-spin :spinning="probing">
      <a-form layout="vertical" class="okm-panel">
        <SectionCard :title="t('okManagerStatus')" :icon="ControlOutlined">
          <a-alert v-if="!probe" type="info" show-icon :message="t('probing')" />
          <a-alert
            v-else
            :type="
              !probe.ok
                ? 'warning'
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
          <div v-if="probe?.ok && installedProjects.length" class="okm-status-tags">
            <a-tag
              v-for="project in installedProjects"
              :key="project.id"
              :color="project.queued ? 'blue' : undefined"
            >
              {{ project.name }}{{ project.queued ? ` · ${t('queuedTag')}` : '' }}
            </a-tag>
          </div>
          <div class="okm-actions">
            <a-button :loading="probing" :disabled="disabled" @click="refreshProbe()">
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

        <SectionCard :title="t('accountRunTitle')" :icon="ThunderboltOutlined">
          <a-alert type="info" show-icon :message="t('accountRunAlert')" />
          <ul class="okm-info-list">
            <li>{{ t('accountRunStep1') }}</li>
            <li>{{ t('accountRunStep2') }}</li>
            <li>{{ t('accountRunStep3') }}</li>
          </ul>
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
          <span class="okm-control-hint">{{ t('logsHint') }}</span>
        </SectionCard>
      </a-form>
    </a-spin>

    <ScriptHooksBlock :panel="panel" />
    <NotifyBlock :panel="panel" />
  </div>
</template>
