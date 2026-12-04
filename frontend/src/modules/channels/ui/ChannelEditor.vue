<script setup>
import { computed, reactive, ref } from 'vue'
import { QrCode } from '@lucide/vue'
import { channelApi } from '@/apis/channel_api'
import { resolveApiErrorMessage } from '@/apis/base'
import ChannelRegistration from './ChannelRegistration.vue'

const props = defineProps({
  channel: { type: Object, default: null },
  platform: { type: Object, required: true },
  agents: { type: Array, required: true },
  projects: { type: Array, required: true }
})
const emit = defineEmits(['close', 'saved'])

const saved = ref(props.channel)
const channelName = ref(props.channel?.name ?? props.platform.label)
const agentId = ref(props.channel?.agent_id ?? undefined)
const projectId = ref(props.channel?.project_id ?? undefined)
const approvalMode = ref(props.channel?.approval_mode ?? undefined)
const settings = reactive({})
const secretValues = reactive({})
const clearedSecrets = ref([])
const saving = ref(false)
const showRegistration = ref(false)
const error = ref('')

const listFields = [
  { key: 'allowed_chat_ids', label: '允许的会话 ID' },
  { key: 'allowed_user_ids', label: '允许的用户 ID' }
]
const approvalOptions = [
  { value: 'default', label: '按需审批' },
  { value: 'always_trust', label: '始终信任' }
]
const domainOptions = [
  { value: 'feishu', label: '飞书 · 中国' },
  { value: 'lark', label: 'Lark · 国际' }
]
const configuredSecrets = computed(() => saved.value?.configured_secrets ?? [])
const hasCredentials = computed(() => configuredSecrets.value.length > 0)

function loadPlatformFields(channel) {
  const current = channel?.settings ?? {}
  settings.domain = current.domain ?? 'feishu'
  settings.mention_only = current.mention_only ?? true
  for (const { key, secret } of props.platform.fields) {
    if (secret) secretValues[key] = ''
    else settings[key] = current[key] ?? ''
  }
  for (const { key } of listFields) settings[key] = (current[key] ?? []).join(', ')
  clearedSecrets.value = []
}

loadPlatformFields(props.channel)

function splitIds(value) {
  return [...new Set(value.split(/[,，\n]+/).map((part) => part.trim()).filter(Boolean))]
}

function buildChanges() {
  const nextSettings = {}
  const nextSecrets = {}
  for (const { key, secret } of props.platform.fields) {
    if (!secret) nextSettings[key] = settings[key].trim()
    else if (clearedSecrets.value.includes(key)) nextSecrets[key] = null
    else if (secretValues[key] !== '') nextSecrets[key] = secretValues[key]
  }
  if (props.platform.key === 'feishu') nextSettings.domain = settings.domain
  if (props.platform.mentionOnly) nextSettings.mention_only = settings.mention_only
  for (const { key } of listFields) nextSettings[key] = splitIds(settings[key])

  const changes = {
    name: channelName.value.trim(),
    agent_id: agentId.value || null,
    project_id: projectId.value || null,
    approval_mode: approvalMode.value || null,
    settings: nextSettings
  }
  if (Object.keys(nextSecrets).length) changes.secrets = nextSecrets
  return changes
}

function toggleSecretRemoval(key) {
  if (clearedSecrets.value.includes(key)) {
    clearedSecrets.value = clearedSecrets.value.filter((item) => item !== key)
    return
  }
  secretValues[key] = ''
  clearedSecrets.value = [...clearedSecrets.value, key]
}

async function save({ scan = false } = {}) {
  if (saving.value || showRegistration.value) return
  error.value = ''
  const changes = buildChanges()
  if (!changes.name) {
    error.value = '请输入频道名称。'
    return
  }
  saving.value = true
  try {
    const item = saved.value
      ? await channelApi.update(saved.value.id, changes)
      : await channelApi.create({ platform: props.platform.key, ...changes })
    saved.value = item
    loadPlatformFields(item)
    emit('saved', item)
    if (scan) showRegistration.value = true
    else emit('close')
  } catch (requestError) {
    error.value = resolveApiErrorMessage(requestError, '无法保存频道配置')
  } finally {
    saving.value = false
  }
}

async function refreshRegistration() {
  try {
    const channels = await channelApi.list()
    const item = channels.find((channel) => channel.id === saved.value.id)
    if (!item) {
      emit('close')
      return
    }
    saved.value = item
    loadPlatformFields(item)
    emit('saved', item)
  } catch {
    error.value = '扫码已完成，关闭后刷新列表以获取最新凭证状态。'
  }
}
</script>

<template>
  <a-modal
    :open="true"
    :title="channel ? `编辑${platform.label}频道` : `添加${platform.label}频道`"
    :width="620"
    :mask-closable="false"
    :closable="!saving && !showRegistration"
    :keyboard="!saving && !showRegistration"
    :confirm-loading="saving"
    ok-text="保存配置"
    cancel-text="取消"
    :ok-button-props="{ disabled: showRegistration }"
    :cancel-button-props="{ disabled: saving || showRegistration }"
    @ok="save()"
    @cancel="emit('close')"
  >
    <form class="channel-form" autocomplete="off" @submit.prevent="save()">
      <a-alert v-if="error" type="error" show-icon :message="error" />
      <section class="editor-section">
        <div class="editor-field">
          <label for="channel-name">频道名称</label>
          <a-input id="channel-name" v-model:value="channelName" :maxlength="120" />
        </div>
        <div class="editor-grid">
          <div class="editor-field">
            <label for="channel-agent">绑定智能体</label>
            <a-select
              id="channel-agent"
              v-model:value="agentId"
              :options="agents"
              :filter-option="(value, option) => option.label.toLowerCase().includes(value.toLowerCase())"
              allow-clear
              show-search
              placeholder="选择可运行的智能体"
            />
          </div>
          <div class="editor-field">
            <label for="channel-project">工作目录</label>
            <a-select
              id="channel-project"
              v-model:value="projectId"
              :options="projects"
              :filter-option="(value, option) => option.label.toLowerCase().includes(value.toLowerCase())"
              allow-clear
              show-search
              placeholder="无固定项目"
            />
          </div>
        </div>
        <div class="editor-field">
          <label for="channel-approval">工具审批</label>
          <a-select
            id="channel-approval"
            v-model:value="approvalMode"
            :options="approvalOptions"
            allow-clear
            placeholder="按需审批（系统默认）"
          />
          <small v-if="approvalMode === 'always_trust'" class="trust-hint">
            智能体会自动批准此频道请求触发的工具调用。
          </small>
        </div>
      </section>

      <section class="editor-section">
        <h3>机器人凭证</h3>
        <div v-if="platform.registration" class="registration-row">
          <a-button
            :disabled="saving || showRegistration || !!saved?.enabled"
            @click="save({ scan: true })"
          >
            <template #icon><QrCode :size="16" aria-hidden="true" /></template>
            {{ hasCredentials ? '重新扫码绑定' : '扫码绑定' }}
          </a-button>
          <small v-if="saved?.enabled">停用频道后可重新扫码。</small>
          <small v-else-if="hasCredentials">当前已有凭证。扫码前会保存本次配置。</small>
          <small v-else>扫码前会保存本次配置。</small>
        </div>
        <div class="editor-grid">
          <div v-for="field in platform.fields" :key="field.key" class="editor-field">
            <label :for="`channel-field-${field.key}`">{{ field.label }}</label>
            <template v-if="field.secret">
              <a-input-password
                :id="`channel-field-${field.key}`"
                v-model:value="secretValues[field.key]"
                :placeholder="configuredSecrets.includes(field.key) ? '已配置' : '输入凭证'"
                :disabled="clearedSecrets.includes(field.key)"
                autocomplete="new-password"
              />
              <a-button
                v-if="configuredSecrets.includes(field.key)"
                class="secret-clear"
                type="link"
                size="small"
                :danger="!clearedSecrets.includes(field.key)"
                @click="toggleSecretRemoval(field.key)"
              >
                {{ clearedSecrets.includes(field.key) ? '撤销移除' : '移除已保存凭证' }}
              </a-button>
            </template>
            <a-input
              v-else
              :id="`channel-field-${field.key}`"
              v-model:value="settings[field.key]"
            />
          </div>
          <div v-if="platform.key === 'feishu'" class="editor-field">
            <label for="channel-domain">服务区域</label>
            <a-select id="channel-domain" v-model:value="settings.domain" :options="domainOptions" />
          </div>
        </div>
      </section>

      <section class="editor-section">
        <h3>消息接入</h3>
        <div v-if="platform.mentionOnly" class="mention-rule">
          <a-switch id="channel-mention" v-model:checked="settings.mention_only" />
          <label for="channel-mention">群聊中仅在被 @ 时回复</label>
        </div>
        <div class="editor-grid">
          <div v-for="field in listFields" :key="field.key" class="editor-field">
            <label :for="`channel-field-${field.key}`">{{ field.label }}</label>
            <a-textarea
              :id="`channel-field-${field.key}`"
              v-model:value="settings[field.key]"
              :auto-size="{ minRows: 2, maxRows: 4 }"
              placeholder="使用逗号或换行分隔"
            />
          </div>
        </div>
        <small>
          白名单为空时，启用后仅响应 <code>/whoami</code>，用于查询会话和用户 ID。
          保存允许的 ID 后即可接收该来源的新消息。
        </small>
      </section>
    </form>
  </a-modal>
  <ChannelRegistration
    v-if="showRegistration"
    :channel-id="saved.id"
    :platform-label="platform.label"
    @close="showRegistration = false"
    @confirmed="refreshRegistration"
  />
</template>

<style scoped lang="less">
.channel-form {
  display: grid;
  max-height: min(66vh, 680px);
  gap: 16px;
  overflow-y: auto;
  padding: 4px 2px 8px;
}

.editor-section {
  display: grid;
  gap: 12px;

  & + & {
    border-top: 1px solid var(--gray-100);
    padding-top: 16px;
  }

  h3 {
    margin: 0;
    color: var(--color-text);
    font-size: 14px;
    font-weight: 600;
  }

  small {
    color: var(--color-text-secondary);
    font-size: 12px;
    line-height: 1.55;
  }

  .trust-hint {
    color: var(--color-warning-700);
  }
}

.editor-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(220px, 100%), 1fr));
  gap: 12px;

  &:empty {
    display: none;
  }
}

.editor-field {
  display: flex;
  min-width: 0;
  flex-direction: column;
  align-items: stretch;
  gap: 5px;

  label {
    color: var(--color-text);
    font-size: 13px;
  }
}

.registration-row,
.mention-rule {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.secret-clear {
  align-self: flex-start;
  padding-inline: 0;
  font-size: 12px;
}
</style>
