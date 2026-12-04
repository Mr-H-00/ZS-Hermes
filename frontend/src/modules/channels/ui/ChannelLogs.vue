<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { message } from 'ant-design-vue'
import { ClipboardCopy, RefreshCw } from '@lucide/vue'
import { channelApi } from '@/apis/channel_api'
import { resolveApiErrorMessage } from '@/apis/base'
import { copyTextToClipboard } from '@/shared/lib/clipboard'

const props = defineProps({ channel: { type: Object, required: true } })
const emit = defineEmits(['close'])
const entries = ref([])
const loading = ref(true)
const error = ref('')
let pending = false
let timer

function formatTimestamp(value) {
  return new Date(value).toLocaleString()
}

const text = computed(() =>
  entries.value.map((entry) =>
    `${formatTimestamp(entry.at)} [${entry.level.toUpperCase()}] ${entry.message}`
  ).join('\n')
)

async function refresh() {
  if (pending) return
  pending = true
  try {
    entries.value = await channelApi.logs(props.channel.id)
    error.value = ''
  } catch (requestError) {
    error.value = resolveApiErrorMessage(requestError, '无法读取连接日志')
  } finally {
    pending = false
    loading.value = false
  }
}

async function copyLogs() {
  try {
    await copyTextToClipboard(text.value)
    message.success('日志已复制')
  } catch {
    message.error('复制日志失败')
  }
}

onMounted(() => {
  void refresh()
  timer = setInterval(refresh, 3000)
})
onBeforeUnmount(() => clearInterval(timer))
</script>

<template>
  <a-modal
    :open="true"
    :title="`${channel.name} · 连接日志`"
    :width="660"
    @cancel="emit('close')"
  >
    <a-alert v-if="error" type="error" show-icon :message="error" />
    <a-spin :spinning="loading">
      <pre v-if="entries.length" class="channel-logs">{{ text }}</pre>
      <a-empty v-else-if="!loading && !error" description="暂无连接日志" />
    </a-spin>
    <template #footer>
      <a-button @click="refresh">
        <template #icon><RefreshCw :size="16" aria-hidden="true" /></template>
        刷新
      </a-button>
      <a-button :disabled="!text" @click="copyLogs">
        <template #icon><ClipboardCopy :size="16" aria-hidden="true" /></template>
        复制日志
      </a-button>
      <a-button type="primary" @click="emit('close')">关闭</a-button>
    </template>
  </a-modal>
</template>

<style scoped lang="less">
.channel-logs {
  min-height: 112px;
  max-height: min(56vh, 420px);
  margin: 8px 0 0;
  padding: 12px;
  overflow-y: auto;
  overflow-wrap: anywhere;
  border: 1px solid var(--gray-150);
  border-radius: 8px;
  background: var(--gray-25);
  color: var(--color-text);
  font-family: ui-monospace, monospace;
  font-size: 12px;
  line-height: 1.65;
  white-space: pre-wrap;
}
</style>
