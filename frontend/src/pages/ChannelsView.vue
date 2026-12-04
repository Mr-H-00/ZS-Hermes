<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRoute } from 'vue-router'
import { message } from 'ant-design-vue'
import { FileText, MessagesSquare, Pencil, Plus, RefreshCw, Trash2 } from '@lucide/vue'
import { channelApi } from '@/apis/channel_api'
import { resolveApiErrorMessage } from '@/apis/base'
import { useAgentStore } from '@/modules/agents'
import { channelPlatforms, channelStatuses } from '@/modules/channels'
import ChannelEditor from '@/modules/channels/ui/ChannelEditor.vue'
import ChannelLogs from '@/modules/channels/ui/ChannelLogs.vue'
import { useProjectsStore } from '@/modules/projects'
import ResourceEmptyState from '@/shared/ui/ResourceEmptyState.vue'

const route = useRoute()
const agentStore = useAgentStore()
const projectStore = useProjectsStore()
const channels = ref([])
const loading = ref(true)
const listError = ref('')
const actionError = ref('')
const editor = ref(null)
const logChannel = ref(null)
const removal = ref(null)
const pendingActions = ref([])
let listPending = false
let listVersion = 0
let timer

const platform = computed(() =>
  channelPlatforms.find((item) => item.key === route.query.tab) || channelPlatforms[0]
)
const items = computed(() => channels.value.filter((item) => item.platform === platform.value.key))
const agents = computed(() => agentStore.agents.filter((agent) => agent.can_run).map((agent) => ({
  label: agent.name || agent.agent_id,
  value: agent.agent_id
})))
const projects = computed(() => projectStore.projects.map((project) => ({
  label: project.name || project.id,
  value: project.id
})))
const agentNames = computed(() => new Map(agents.value.map((agent) => [agent.value, agent.label])))
const projectNames = computed(() => new Map(projects.value.map((project) => [project.value, project.label])))

async function loadChannels({ silent = false } = {}) {
  if (listPending) return
  listPending = true
  const version = listVersion
  if (!silent) loading.value = true
  try {
    const result = await channelApi.list()
    if (listVersion === version) {
      channels.value = result
      listError.value = ''
    }
  } catch (error) {
    if (listVersion === version) {
      listError.value = resolveApiErrorMessage(error, '无法读取频道列表')
    }
  } finally {
    listPending = false
    loading.value = false
  }
}

function applyChannel(item) {
  listVersion++
  const exists = channels.value.some((channel) => channel.id === item.id)
  channels.value = exists
    ? channels.value.map((channel) => channel.id === item.id ? item : channel)
    : [...channels.value, item]
}

async function perform(item, action) {
  pendingActions.value = [...pendingActions.value, item.id]
  actionError.value = ''
  try {
    await action()
  } catch (error) {
    actionError.value = resolveApiErrorMessage(error, '频道操作失败')
  } finally {
    pendingActions.value = pendingActions.value.filter((id) => id !== item.id)
  }
}

function openEditor(channel = null) {
  actionError.value = ''
  editor.value = { channel, platform: platform.value }
}

function toggleChannel(channel, enabled) {
  if (enabled && !channel.agent_id) {
    actionError.value = '请先为频道绑定智能体。'
    return
  }
  return perform(channel, async () => applyChannel(await channelApi.update(channel.id, { enabled })))
}

function reconnect(channel) {
  return perform(channel, async () => applyChannel(await channelApi.reconnect(channel.id)))
}

function removeChannel() {
  const channel = removal.value
  return perform(channel, async () => {
    await channelApi.remove(channel.id)
    listVersion++
    channels.value = channels.value.filter((item) => item.id !== channel.id)
    removal.value = null
    message.success('频道已删除')
  })
}

onMounted(() => {
  void loadChannels()
  timer = setInterval(() => {
    if (!document.hidden) void loadChannels({ silent: true })
  }, 5000)
})
onBeforeUnmount(() => clearInterval(timer))
</script>

<template>
  <div class="channels-view">
    <aside class="channel-platforms">
      <h1>频道</h1>
      <nav class="channel-platform-nav" aria-label="频道平台切换">
        <RouterLink
          v-for="item in channelPlatforms"
          :key="item.key"
          :to="{ name: 'ChannelsComp', query: item.key === 'feishu' ? {} : { tab: item.key } }"
          custom
          v-slot="{ href, navigate }"
        >
          <a
            class="channel-platform-link"
            :href="href"
            :aria-current="item.key === platform.key ? 'page' : undefined"
            @click="navigate"
          >
            <img class="channel-platform-icon" :src="item.icon" width="20" height="20" alt="" />
            <span>{{ item.label }}</span>
          </a>
        </RouterLink>
      </nav>
    </aside>

    <div class="channels-main">
      <section class="channel-section" aria-labelledby="channel-platform-title">
        <div class="channel-section-head">
          <div class="channel-heading">
            <img class="channel-platform-icon" :src="platform.icon" width="28" height="28" alt="" />
            <div>
              <h2 id="channel-platform-title">{{ platform.label }}</h2>
              <p>{{ platform.description }}</p>
            </div>
          </div>
          <div class="channel-actions">
            <a-tooltip title="刷新">
              <a-button class="yuxi-refresh-button" aria-label="刷新频道" :disabled="loading" @click="loadChannels()">
                <template #icon><RefreshCw :size="16" aria-hidden="true" /></template>
              </a-button>
            </a-tooltip>
            <a-button type="primary" :disabled="loading || !!listError" @click="openEditor()">
              <template #icon><Plus :size="16" aria-hidden="true" /></template>
              添加频道
            </a-button>
          </div>
        </div>

        <a-alert v-if="listError" class="channel-alert" type="error" show-icon :message="listError" />
        <a-alert v-if="actionError" class="channel-alert" type="error" show-icon :message="actionError" closable @close="actionError = ''" />
        <a-spin :spinning="loading">
          <ResourceEmptyState
            v-if="!items.length && !loading && !listError"
            :title="`暂无${platform.label}频道`"
            description="添加频道并绑定智能体后，即可在获准的会话中使用它。"
            :icon="MessagesSquare"
            size="compact"
          />
          <ul v-else-if="items.length" class="channel-list" :aria-label="`${platform.label}频道列表`">
            <li v-for="channel in items" :key="channel.id" class="channel-row">
              <div class="channel-identity">
                <div class="channel-name">
                  <strong>{{ channel.name }}</strong>
                  <a-tag :color="channelStatuses[channel.status]?.color">
                    {{ channelStatuses[channel.status]?.label ?? '状态未知' }}
                  </a-tag>
                </div>
                <div class="channel-meta">
                  <span>{{ agentNames.get(channel.agent_id) || (channel.agent_id ? '智能体不可用' : '未绑定智能体') }}</span>
                  <span v-if="channel.project_id">{{ projectNames.get(channel.project_id) || '工作目录不可用' }}</span>
                  <span
                    v-if="channel.enabled && !channel.settings?.allowed_chat_ids?.length && !channel.settings?.allowed_user_ids?.length"
                  >
                    仅响应 ID 查询
                  </span>
                </div>
                <p v-if="channel.last_error && channel.status === 'error'" class="connection-error">
                  {{ channel.last_error }}
                </p>
              </div>

              <div class="channel-row-actions">
                <a-tooltip v-if="channel.enabled && channel.status === 'error'" title="重新连接">
                  <a-button class="yuxi-table-action" type="text" size="small" aria-label="重新连接" :disabled="pendingActions.includes(channel.id)" @click="reconnect(channel)">
                    <template #icon><RefreshCw :size="16" aria-hidden="true" /></template>
                  </a-button>
                </a-tooltip>
                <a-tooltip title="连接日志">
                  <a-button class="yuxi-table-action" type="text" size="small" aria-label="连接日志" @click="logChannel = channel">
                    <template #icon><FileText :size="16" aria-hidden="true" /></template>
                  </a-button>
                </a-tooltip>
                <a-tooltip title="编辑">
                  <a-button class="yuxi-table-action" type="text" size="small" aria-label="编辑频道" :disabled="pendingActions.includes(channel.id)" @click="openEditor(channel)">
                    <template #icon><Pencil :size="16" aria-hidden="true" /></template>
                  </a-button>
                </a-tooltip>
                <a-tooltip title="删除">
                  <a-button class="yuxi-table-action" type="text" size="small" danger aria-label="删除频道" :disabled="pendingActions.includes(channel.id)" @click="actionError = ''; removal = channel">
                    <template #icon><Trash2 :size="16" aria-hidden="true" /></template>
                  </a-button>
                </a-tooltip>
                <a-switch
                  size="small"
                  :checked="channel.enabled"
                  :loading="pendingActions.includes(channel.id)"
                  :aria-label="`启用${channel.name}`"
                  @change="(checked) => toggleChannel(channel, checked)"
                />
              </div>
            </li>
          </ul>
        </a-spin>
      </section>
    </div>

    <ChannelEditor
      v-if="editor"
      :channel="editor.channel"
      :platform="editor.platform"
      :agents="agents"
      :projects="projects"
      @close="editor = null"
      @saved="applyChannel"
    />
    <ChannelLogs v-if="logChannel" :channel="logChannel" @close="logChannel = null" />
    <a-modal
      v-if="removal"
      :open="true"
      title="删除频道"
      ok-text="删除"
      ok-type="danger"
      cancel-text="取消"
      :confirm-loading="pendingActions.includes(removal.id)"
      :cancel-button-props="{ disabled: pendingActions.includes(removal.id) }"
      :closable="!pendingActions.includes(removal.id)"
      :keyboard="!pendingActions.includes(removal.id)"
      :mask-closable="false"
      @ok="removeChannel"
      @cancel="removal = null"
    >
      <p>删除“{{ removal.name }}”后，将停止接收新消息并移除已保存的频道配置。</p>
      <a-alert v-if="actionError" type="error" show-icon :message="actionError" />
    </a-modal>
  </div>
</template>

<style scoped lang="less">
.channels-view {
  display: grid;
  grid-template-columns: clamp(132px, 17vw, 220px) minmax(0, 1fr);
  min-height: 100%;
  background: var(--bg-page);
}

.channel-platforms {
  min-width: 0;
  padding: 20px 12px;
  border-inline-end: 1px solid var(--border-surface);

  h1 {
    margin: 0 8px 16px;
    color: var(--color-text);
    font-size: 20px;
    font-weight: 600;
  }
}

.channel-platform-nav {
  display: grid;
  gap: 4px;
}

.channel-platform-link {
  display: flex;
  align-items: center;
  gap: 8px;
  min-height: 40px;
  padding: 8px;
  border-radius: 8px;
  color: var(--color-text);
  font-size: 14px;
  text-decoration: none;

  &:hover {
    color: var(--color-text);
    background: var(--gray-50);
  }

  &[aria-current='page'] {
    color: var(--color-text);
    background: var(--gray-100);
    font-weight: 600;
  }

  &:focus-visible {
    outline: 2px solid var(--main-color);
    outline-offset: -2px;
  }
}

.channel-platform-icon {
  flex: none;
  object-fit: contain;
}

.channels-main {
  width: 100%;
  min-width: 0;
  max-width: 1120px;
  margin-inline: auto;
  padding: var(--page-padding);
}

.channel-section {
  min-width: 0;
  border: 1px solid var(--border-surface);
  border-radius: 8px;
  background: var(--gray-0);
}

.channel-section-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 12px;
  padding: 18px;
  border-bottom: 1px solid var(--gray-100);
}

.channel-heading {
  display: flex;
  min-width: 0;
  flex: 1 1 300px;
  align-items: center;
  gap: 12px;

  > img {
    border-radius: 6px;
  }

  h2 {
    margin: 0;
    color: var(--color-text);
    font-size: 18px;
    font-weight: 600;
  }

  p {
    margin: 4px 0 0;
    color: var(--color-text-secondary);
    font-size: 13px;
    line-height: 1.55;
  }
}

.channel-actions,
.channel-row-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.channel-alert {
  margin: 12px 18px;
}

.channel-list {
  margin: 0;
  padding: 0;
  list-style: none;
}

.channel-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px 16px;
  padding: 13px 18px;

  &:not(:last-child) {
    border-bottom: 1px solid var(--gray-100);
  }
}

.channel-identity {
  min-width: 0;
  flex: 1 1 220px;
  overflow-wrap: anywhere;
}

.channel-name,
.channel-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 5px 8px;
}

.channel-name strong {
  color: var(--color-text);
  font-weight: 600;
}

.channel-meta,
.connection-error {
  margin: 3px 0 0;
  color: var(--color-text-secondary);
  font-size: 12px;
}

.connection-error {
  color: var(--color-error-700);
}

.channel-row-actions {
  margin-inline-start: auto;
}
</style>
