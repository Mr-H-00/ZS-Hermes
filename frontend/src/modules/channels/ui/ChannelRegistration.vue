<script setup>
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { channelApi } from '@/apis/channel_api'
import { resolveApiErrorMessage } from '@/apis/base'
import { registrationStatuses } from '../config'

const props = defineProps({
  channelId: { type: [Number, String], required: true },
  platformLabel: { type: String, required: true }
})
const emit = defineEmits(['close', 'confirmed'])
const code = ref('')
const status = ref('')
const errorMessage = ref('')
let timer
let active = true
let cancellable = false
let requestId

function cancel() {
  if (cancellable && requestId) return channelApi.cancelRegistration(props.channelId, requestId)
}

async function applyStatus(result) {
  cancellable = ['pending', 'scanned'].includes(result.status)
  requestId = result.request_id || requestId
  if (!active) {
    await cancel()
    return
  }
  status.value = result.status
  if (result.status === 'confirmed') {
    code.value = ''
    emit('confirmed')
  } else if (cancellable) {
    if (result.qr_url && !code.value) {
      const { default: createQrCode } = await import('qrcode-generator')
      const qr = createQrCode(0, 'M')
      qr.addData(result.qr_url)
      qr.make()
      code.value = qr.createDataURL(4, 16)
    }
    if (active) timer = setTimeout(poll, 1600)
  } else {
    code.value = ''
  }
}

async function poll() {
  try {
    await applyStatus(await channelApi.registrationStatus(props.channelId, requestId))
  } catch (error) {
    if (!active) return
    status.value = 'error'
    errorMessage.value = resolveApiErrorMessage(error, '无法获取扫码状态')
    code.value = ''
  }
}

async function start() {
  code.value = ''
  errorMessage.value = ''
  status.value = 'starting'
  try {
    await cancel()
    requestId = undefined
    await applyStatus(await channelApi.startRegistration(props.channelId))
  } catch (error) {
    if (!active) return
    status.value = 'error'
    errorMessage.value = resolveApiErrorMessage(error, '无法获取二维码')
  }
}

onMounted(start)
onBeforeUnmount(() => {
  active = false
  clearTimeout(timer)
  void cancel()?.catch(() => {})
})
</script>

<template>
  <a-modal
    :open="true"
    :title="`${platformLabel}扫码绑定`"
    :width="380"
    :mask-closable="false"
    @cancel="emit('close')"
  >
    <div class="registration-body">
      <a-spin v-if="status === 'starting' || (status === 'pending' && !code)" />
      <img v-if="code" :src="code" alt="频道绑定二维码" width="236" height="236" />
      <p role="status">
        {{ status === 'starting' ? '正在获取二维码…' : registrationStatuses[status] }}
      </p>
      <a-alert v-if="errorMessage" type="error" show-icon :message="errorMessage" />
    </div>
    <template #footer>
      <a-button @click="emit('close')">{{ status === 'confirmed' ? '完成' : '关闭' }}</a-button>
      <a-button
        v-if="['error', 'expired', 'cancelled'].includes(status)"
        type="primary"
        @click="start"
      >
        重新扫码
      </a-button>
    </template>
  </a-modal>
</template>

<style scoped lang="less">
.registration-body {
  display: grid;
  min-height: 120px;
  place-items: center;
  align-content: center;
  gap: 12px;
  padding: 12px 0;
  text-align: center;

  img {
    max-width: 100%;
    height: auto;
    border-radius: 8px;
    image-rendering: pixelated;
  }

  p {
    margin: 0;
    color: var(--color-text-secondary);
  }
}
</style>
