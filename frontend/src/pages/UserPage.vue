<script setup lang="ts">
import UserPanel from '../features/user/UserPanel.vue'
import { usePanel, type PluginPanelContext } from '@auto-mas/host'

const props = defineProps<{ panel: PluginPanelContext }>()
const panel = usePanel(props.panel)
</script>

<template>
  <div class="okm-page">
    <UserPanel :panel="panel" />
  </div>
</template>
