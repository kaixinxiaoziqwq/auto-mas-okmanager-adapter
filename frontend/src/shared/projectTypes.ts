export interface ProjectTask {
  index: number
  class_name: string
  module: string
  label: string
}

export interface EmulatorTarget {
  key: string
  label: string
  short_label: string
  brand: string
  type: string
  index: string
  name: string
  adb_address: string
  adb_inferred: boolean
  status: string
  available: boolean
  selected: boolean
}

export interface ProjectModule {
  id: string
  name: string
  version: string
  local_directory: string
  queued: boolean
  queue_task: string | null
  run_task: string | null
  default_queue_task: string
  task_label: string
  selected_task: string
  tasks: ProjectTask[]
  task_option_kind: 'okscript' | 'instances' | 'default'
  preferred_session_mode: 'childSession' | 'mainDesktop'
  supports_child_session: boolean
  supports_desktop: boolean
  supports_emulator: boolean
  desktop_target_enabled: boolean
  desktop_target_exclusive: boolean
  emulator_instance_keys: string[]
  emulator_targets: EmulatorTarget[]
  run_target_missing: boolean
  queue_timeout_minutes: number
  auto_update_before_queue: boolean
  can_download: boolean
}
