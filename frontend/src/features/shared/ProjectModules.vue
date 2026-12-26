<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { AppstoreOutlined, SettingOutlined } from '@ant-design/icons-vue'
import { SectionCard } from '@auto-mas/ui'
import { usePanel, type PluginPanelContext } from '@auto-mas/host'
import { DEFAULT_DROPDOWN_LIST_HEIGHT, resolvePluginPopupContainer } from '@auto-mas/controls'
import type { EmulatorTarget, ProjectModule, ProjectTask } from '../../shared/projectTypes'
import { translatePanelLabel } from '../../shared/panelLabels'

const props = defineProps<{
  panel: PluginPanelContext
  modules: ProjectModule[]
  disabled: boolean
  running?: boolean
  expectedRoot?: string
  customProjects?: string[]
}>()
const emit = defineEmits<{ (event: 'changed'): void }>()

const runningLocked = computed(() => Boolean(props.running))

function notifyLocked() {
  panel.notify(
    'warning',
    runningLocked.value ? t('runningLockedToast') : t('managedScriptsLocked')
  )
}

const panel = usePanel(props.panel)
const t = (key: string, params?: Record<string, string | number>) =>
  translatePanelLabel(panel, key, params)
const scriptId = computed(() => String(panel.target.scriptId ?? ''))
const savingId = ref('')
const reordering = ref(false)
const enabledCount = computed(() => props.modules.filter(module => module.queued).length)
const modalLocked = computed(() => props.disabled || Boolean(editing.value && savingId.value === editing.value.id))
const modalOpen = ref(false)
const editing = ref<ProjectModule | null>(null)
const editSession = ref<'childSession' | 'mainDesktop'>('childSession')
const editTimeout = ref(60)
const editAutoUpdate = ref(false)
const editSelectedTask = ref('')
const editDesktopTarget = ref(false)
const editEmulatorKeys = ref<string[]>([])
const dragId = ref<string | null>(null)
const dragOverId = ref<string | null>(null)

watch(modalOpen, open => {
  if (!open) editing.value = null
})

function sessionOptions(module: ProjectModule) {
  return [
    { value: 'childSession', label: t('sessionChild'), disabled: !module.supports_child_session },
    { value: 'mainDesktop', label: t('sessionMain') },
  ]
}

async function postControl(payload: Record<string, unknown>): Promise<{ ok: boolean; message?: string; detail?: string }> {
  const result = await panel.request<{ ok: boolean; message?: string; detail?: string }>(
    'POST',
    '/control',
    {
      scriptId: scriptId.value,
      locale: String(panel.locale.value || 'zh-CN'),
      expectedRoot: props.expectedRoot ?? '',
      ...payload,
    }
  )
  if (!result.ok || !result.data || result.data.ok !== true) {
    throw new Error(result.data?.message || result.data?.detail || t('projectSaveFailed'))
  }
  return result.data
}

async function requestSave(
  module: ProjectModule,
  changes: Record<string, unknown>,
  successKey: string,
  successParams: Record<string, string> = {}
): Promise<boolean> {
  if (!scriptId.value) {
    panel.notify('error', t('probeMissingScript'))
    return false
  }
  savingId.value = module.id
  try {
    await postControl({ action: 'set_project', projectId: module.id, changes })
    panel.notify('success', t(successKey, { name: module.name, ...successParams }))
    emit('changed')
    return true
  } catch (cause) {
    panel.notify('error', cause instanceof Error ? cause.message : String(cause))
    // 保存可能因 OK 管家/宿主任务刚开始运行而被拒绝；立即静默刷新状态，让锁定态和表格同步。
    emit('changed')
    return false
  } finally {
    savingId.value = ''
  }
}

function toggleQueued(module: ProjectModule) {
  if (props.disabled || savingId.value || reordering.value) return
  void requestSave(module, { queued: !module.queued }, 'projectQueueSaved')
}

function openSettings(module: ProjectModule) {
  if (props.disabled || !module.queued) return
  editing.value = module
  editSession.value = module.preferred_session_mode
  editTimeout.value = module.queue_timeout_minutes
  editAutoUpdate.value = module.auto_update_before_queue
  editSelectedTask.value = module.selected_task
  editDesktopTarget.value = Boolean(module.desktop_target_enabled)
  editEmulatorKeys.value = (module.emulator_targets ?? []).filter(target => target.selected).map(target => target.key)
  modalOpen.value = true
}

function isTaskSelected(task: ProjectTask): boolean {
  return editSelectedTask.value === task.class_name
}

function taskOptionLabel(module: ProjectModule): string {
  return module.task_option_kind === 'instances' ? t('scriptInstancesLabel') : t('scriptTasksLabel')
}

function taskOptionHint(module: ProjectModule): string {
  return module.task_option_kind === 'instances' ? t('scriptInstancesHint') : t('scriptTasksHint')
}

function taskAriaLabel(module: ProjectModule, task: ProjectTask): string {
  return module.task_option_kind === 'instances'
    ? t('instanceSwitchAria', { instance: task.label })
    : t('taskSwitchAria', { task: task.label })
}

function selectTask(module: ProjectModule, task: ProjectTask) {
  // 齿轮弹窗内的任务/实例切换只改本地草稿，点「保存设置」时与其他项一起提交；点取消即可完整回滚。
  if (props.disabled || editSelectedTask.value === task.class_name || savingId.value === module.id) return
  editSelectedTask.value = task.class_name
}

function isEmulatorSelected(key: string): boolean {
  return editEmulatorKeys.value.includes(key)
}

function toggleDesktopTarget(module: ProjectModule, checked: boolean) {
  if (props.disabled || savingId.value === module.id) return
  editDesktopTarget.value = checked
  // M9A / BAAH 的桌面端沿用项目自己保存的连接，和模拟器实例互斥。
  if (checked && module.desktop_target_exclusive) editEmulatorKeys.value = []
}

function toggleEmulatorTarget(module: ProjectModule, target: EmulatorTarget, checked: boolean) {
  if (props.disabled || savingId.value === module.id) return
  const selected = new Set(editEmulatorKeys.value)
  if (checked) selected.add(target.key)
  else selected.delete(target.key)
  const order = new Map((module.emulator_targets ?? []).map((item, index) => [item.key, index]))
  editEmulatorKeys.value = [...selected].sort((a, b) => (order.get(a) ?? 1e9) - (order.get(b) ?? 1e9))
  if (checked && module.desktop_target_exclusive) editDesktopTarget.value = false
}

function hasEffectiveTarget(module: ProjectModule): boolean {
  if (editDesktopTarget.value) return true
  return (module.emulator_targets ?? []).some(
    target => target.available && editEmulatorKeys.value.includes(target.key)
  )
}

function desktopTargetLabel(module: ProjectModule): string {
  if (module.supports_child_session && editSession.value === 'childSession') return t('desktopTargetChild')
  return t('desktopTargetMain')
}

function emulatorStatusText(status: string): string {
  switch (status) {
    case 'online':
      return t('emulatorStatusOnline')
    case 'starting':
      return t('emulatorStatusStarting')
    case 'offline':
      return t('emulatorStatusOffline')
    case 'unavailable':
      return t('emulatorStatusUnavailable')
    default:
      return t('emulatorStatusUnknown')
  }
}

async function saveSettings() {
  const module = editing.value
  if (!module || props.disabled || savingId.value === module.id) return
  const rawInput: unknown = editTimeout.value
  if (
    rawInput === null ||
    rawInput === undefined ||
    rawInput === '' ||
    typeof rawInput === 'boolean' ||
    !Number.isFinite(Number(rawInput))
  ) {
    panel.notify('error', t('projectTimeoutInvalid'))
    return
  }
  const timeout = Math.min(1440, Math.max(0, Math.round(Number(rawInput))))
  editTimeout.value = timeout
  const changes: Record<string, unknown> = {
    session_mode: editSession.value,
    queue_timeout_minutes: timeout,
    auto_update_before_queue: editAutoUpdate.value,
  }
  if (editSelectedTask.value !== module.selected_task) {
    changes.selected_task = editSelectedTask.value
  }
  if (module.supports_emulator) {
    changes.desktop_target_enabled = editDesktopTarget.value
    changes.emulator_instance_keys = [...editEmulatorKeys.value]
  }
  const ok = await requestSave(module, changes, 'projectSaved')
  if (ok) modalOpen.value = false
}

function canDrag(module: ProjectModule): boolean {
  return !props.disabled && !savingId.value && !reordering.value && Boolean(module.id)
}

function resetDrag() {
  dragId.value = null
  dragOverId.value = null
}

function onDragStart(module: ProjectModule, event: DragEvent) {
  if (!canDrag(module)) {
    event.preventDefault()
    return
  }
  dragId.value = module.id
  if (event.dataTransfer) {
    event.dataTransfer.effectAllowed = 'move'
    event.dataTransfer.setData('text/plain', module.id)
    // 原生拖拽默认只拿拖拽手柄（几个小点）当影子，整张卡片会像消失了一样；
    // 改用整张卡片作为拖拽预览，保持鼠标位置与卡片原位置的相对偏移。
    const target = event.target instanceof Element ? event.target : null
    const card = target?.closest('.okm-cap-card') as HTMLElement | null
    if (card) {
      const rect = card.getBoundingClientRect()
      event.dataTransfer.setDragImage(
        card,
        Math.max(0, Math.min(rect.width, event.clientX - rect.left)),
        Math.max(0, Math.min(rect.height, event.clientY - rect.top))
      )
    }
  }
}

function onDragOver(module: ProjectModule) {
  if (!dragId.value) return
  const dragged = props.modules.find(item => item.id === dragId.value)
  if (!dragged || dragged.id === module.id || dragged.queued !== module.queued) return
  dragOverId.value = module.id
}

function onDragEnd() {
  resetDrag()
}

async function onDrop(module: ProjectModule) {
  const draggedId = dragId.value
  const dragged = props.modules.find(item => item.id === draggedId)
  if (!dragged || !draggedId || draggedId === module.id || dragged.queued !== module.queued) {
    resetDrag()
    return
  }
  const order = props.modules.map(item => item.id)
  const from = order.indexOf(draggedId)
  const to = order.indexOf(module.id)
  resetDrag()
  if (from < 0 || to < 0) return
  order.splice(from, 1)
  order.splice(to, 0, draggedId)
  if (!scriptId.value) {
    panel.notify('error', t('probeMissingScript'))
    return
  }
  reordering.value = true
  try {
    await postControl({ action: 'set_project_order', order })
    panel.notify('success', t('orderSaved'))
    emit('changed')
  } catch (cause) {
    panel.notify('error', cause instanceof Error ? cause.message : String(cause))
    emit('changed')
  } finally {
    reordering.value = false
  }
}
</script>

<template>
  <SectionCard :title="t('managedScriptsTitle')" :icon="AppstoreOutlined">
    <template #actions>
      <a-tag color="default">{{ t('managedScriptsSummary', { enabled: enabledCount, total: modules.length }) }}</a-tag>
    </template>
    <p class="okm-section-desc">{{ t('managedScriptsHint') }}</p>
    <a-alert
      v-if="runningLocked"
      type="warning"
      show-icon
      :message="t('runningLockedTitle')"
      :description="t('runningLockedHint')"
      class="okm-running-lock-alert"
    />
    <a-alert
      v-else-if="disabled"
      type="info"
      show-icon
      :message="t('managedScriptsLocked')"
    />
    <a-alert v-if="!modules.length" type="info" show-icon :message="t('managedScriptsEmpty')" />
    <a-alert
      v-if="customProjects?.length"
      type="info"
      show-icon
      :message="t('customProjectsReadonly', { projects: customProjects.join('、') })"
    />

    <div v-if="modules.length" class="okm-cap-grid-wrap">
      <div class="okm-cap-grid">
      <div
        v-for="module in modules"
        :key="module.id"
        class="okm-cap-card"
        :class="{
          'is-off': !module.queued,
          'is-saving': savingId === module.id || reordering,
          'is-dragging': dragId === module.id,
          'is-drag-over': dragOverId === module.id && dragId !== module.id,
        }"
        @dragover.prevent="onDragOver(module)"
        @drop.prevent="onDrop(module)"
      >
        <span
          class="okm-cap-drag"
          :class="{ 'is-disabled': !canDrag(module) }"
          :title="t('dragSortHint')"
          :aria-label="t('dragSortHint')"
          :draggable="canDrag(module)"
          @dragstart="onDragStart(module, $event)"
          @dragend="onDragEnd"
        >
          <span class="okm-cap-dots" aria-hidden="true"></span>
        </span>
        <span
          class="okm-cap-name"
          :title="`${module.name} · ${module.version}${module.tasks.length ? ` · ${module.task_label}` : ''}`"
        >
          {{ module.name }}
        </span>
        <div v-if="module.queued" class="okm-cap-actions">
          <a-tooltip :title="t('scriptSettingsHint')">
            <button
              type="button"
              class="okm-cap-gear"
              :aria-label="t('scriptSettingsHint')"
              :disabled="disabled || savingId === module.id || reordering"
              @click="openSettings(module)"
            >
              <SettingOutlined />
            </button>
          </a-tooltip>
        </div>
        <button
          type="button"
          class="okm-cap-switch"
          :class="{ 'is-on': module.queued }"
          :aria-pressed="module.queued"
          :aria-label="t('scriptSwitchAria', { name: module.name })"
          :disabled="disabled || savingId === module.id || reordering"
          @click="toggleQueued(module)"
        >
          <span class="okm-cap-dot"></span>
        </button>
      </div>
      </div>
      <div
        v-if="disabled"
        class="okm-lock-overlay"
        role="button"
        tabindex="0"
        :aria-label="runningLocked ? t('runningLockedToast') : t('managedScriptsLocked')"
        @click.stop="notifyLocked"
        @keydown.enter.prevent="notifyLocked"
      ></div>
    </div>

    <span class="okm-control-hint">{{ t('managedScriptsFooter') }}</span>

    <a-modal
      v-model:open="modalOpen"
      :get-container="false"
      :width="760"
      :title="editing ? t('scriptSettingsTitle', { name: editing.name }) : ''"
      :ok-text="t('scriptSettingsSave')"
      :cancel-text="t('cancel')"
      :ok-button-props="{ disabled: modalLocked }"
      :cancel-button-props="{ disabled: Boolean(editing && savingId === editing.id) }"
      :confirm-loading="Boolean(editing && savingId === editing.id)"
      :mask-closable="!savingId"
      :keyboard="!savingId"
      :destroy-on-close="true"
      @ok="saveSettings"
    >
      <a-form v-if="editing" layout="vertical" class="okm-script-settings-form">
        <a-form-item v-if="editing.tasks.length" :label="taskOptionLabel(editing)">
          <span class="okm-control-hint okm-modal-hint">{{ taskOptionHint(editing) }}</span>
          <div class="okm-task-grid">
            <div
              v-for="task in editing.tasks"
              :key="task.class_name || '__default__'"
              class="okm-cap-card"
              :class="{ 'is-off': !isTaskSelected(task), 'is-saving': savingId === editing.id }"
            >
              <span class="okm-cap-name" :title="task.label">{{ task.label }}</span>
              <button
                type="button"
                class="okm-cap-switch"
                :class="{ 'is-on': isTaskSelected(task) }"
                :aria-pressed="isTaskSelected(task)"
                :aria-label="taskAriaLabel(editing, task)"
                :disabled="modalLocked"
                @click="selectTask(editing, task)"
              >
                <span class="okm-cap-dot"></span>
              </button>
            </div>
          </div>
        </a-form-item>
        <a-alert
          v-else
          type="info"
          show-icon
          :message="t('scriptNoSubtasks')"
          class="okm-task-empty-alert"
        />

        <template v-if="editing.supports_emulator">
          <a-form-item :label="t('runTargetLabel')">
            <span class="okm-control-hint okm-modal-hint">
              {{ t(editing.desktop_target_exclusive ? 'runTargetHintExclusive' : 'runTargetHintCombine') }}
            </span>
            <div class="okm-target-list">
              <div v-if="editing.supports_desktop" class="okm-target-row">
                <a-checkbox
                  :checked="editDesktopTarget"
                  :disabled="modalLocked"
                  @change="(event: any) => toggleDesktopTarget(editing!, Boolean(event?.target?.checked))"
                >
                  {{ desktopTargetLabel(editing) }}
                </a-checkbox>
                <span class="okm-control-hint">{{ t('desktopTargetHint') }}</span>
              </div>
              <div class="okm-target-group-title">{{ t('emulatorInstancesLabel') }}</div>
              <template v-if="editing.emulator_targets.length">
                <div v-for="target in editing.emulator_targets" :key="target.key" class="okm-target-row">
                  <a-checkbox
                    :checked="isEmulatorSelected(target.key)"
                    :disabled="modalLocked"
                    @change="(event: any) => toggleEmulatorTarget(editing!, target, Boolean(event?.target?.checked))"
                  >
                    {{ target.label }}
                  </a-checkbox>
                  <span class="okm-control-hint">
                    {{ emulatorStatusText(target.status) }}<template v-if="target.adb_address"> · {{ target.adb_address }}</template
                    ><template v-if="target.adb_inferred"> · {{ t('emulatorAdbInferred') }}</template>
                  </span>
                </div>
              </template>
              <span v-else class="okm-control-hint">{{ t('emulatorEmpty') }}</span>
            </div>
            <a-alert
              v-if="!hasEffectiveTarget(editing)"
              type="warning"
              show-icon
              :message="t('runTargetMissing')"
              class="okm-target-missing-alert"
            />
          </a-form-item>
        </template>

        <a-divider class="okm-modal-divider" />
        <a-row :gutter="16">
          <a-col :xs="24" :md="12">
            <a-form-item :label="editing.supports_emulator ? t('sessionModePcLabel') : t('sessionModeLabel')">
              <a-select
                v-model:value="editSession"
                :options="sessionOptions(editing)"
                style="width: 100%"
                :list-height="DEFAULT_DROPDOWN_LIST_HEIGHT"
                :get-popup-container="resolvePluginPopupContainer"
                :disabled="modalLocked"
              />
            </a-form-item>
          </a-col>
          <a-col :xs="24" :md="12">
            <a-form-item :label="t('projectTimeoutLabel')">
              <a-input-number
                v-model:value="editTimeout"
                :min="0"
                :max="1440"
                :step="10"
                :precision="0"
                :addon-after="t('minutes')"
                style="width: 100%"
                :disabled="modalLocked"
              />
            </a-form-item>
          </a-col>
        </a-row>
        <a-form-item v-if="editing.can_download" :label="t('autoUpdateLabel')">
          <div class="okm-project-switch-row">
            <a-switch v-model:checked="editAutoUpdate" :disabled="modalLocked" />
            <span class="okm-control-hint">{{ t('autoUpdateHint') }}</span>
          </div>
        </a-form-item>
      </a-form>
    </a-modal>
  </SectionCard>
</template>
