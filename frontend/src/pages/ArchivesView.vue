<template>
  <div class="archive-page">
    <PageHeader title="归档管理" show-border />
    <main class="archive-content" aria-label="归档条目与清理设置">
      <section class="archive-list" aria-label="已归档条目">
        <div class="archive-filters">
          <a-input-search
            v-model:value="searchInput"
            class="archive-search"
            placeholder="搜索归档标题"
            aria-label="搜索归档标题"
            :maxlength="255"
            :disabled="busy"
            allow-clear
            @search="applySearch"
          />
          <div class="archive-selects">
            <a-select :value="kind" aria-label="内容类型" :disabled="busy" :options="kindOptions" @select="selectKind" />
            <a-dropdown
              v-model:open="scopeMenuOpen"
              :trigger="['click']"
              :disabled="busy"
              placement="bottomRight"
            >
              <a-button
                class="archive-scope-trigger"
                aria-label="所属项目"
                aria-haspopup="menu"
                :aria-expanded="scopeMenuOpen"
                :disabled="busy"
              >
                <component :is="scopeKind ? kindIcons[scopeKind] : Folder" :size="15" aria-hidden="true" />
                <span class="archive-scope-label" :title="scopeLabel">{{ scopeLabel }}</span>
                <ChevronDown :size="14" aria-hidden="true" />
              </a-button>
              <template #overlay>
                <a-menu
                  class="archive-scope-menu"
                  :selected-keys="[scope]"
                  selectable
                  @click="selectScope"
                >
                  <a-menu-item key="all">
                    <span class="archive-scope-option">
                      <span>所有项目</span>
                      <Check v-if="scope === 'all'" :size="16" aria-hidden="true" />
                    </span>
                  </a-menu-item>
                  <a-menu-divider v-if="projectOptions.length" />
                  <a-menu-item v-for="project in projectOptions" :key="project.key" :title="project.label">
                    <template #icon><Folder :size="16" aria-hidden="true" /></template>
                    <span class="archive-scope-option">
                      <span>{{ project.label }}</span>
                      <Check v-if="scope === project.key" :size="16" aria-hidden="true" />
                    </span>
                  </a-menu-item>
                  <a-menu-divider />
                  <a-menu-item v-for="shortcut in scopeShortcuts" :key="shortcut">
                    <template #icon><component :is="kindIcons[shortcut]" :size="16" aria-hidden="true" /></template>
                    <span class="archive-scope-option">
                      <span>{{ kindLabels[shortcut] }}</span>
                      <Check v-if="scope === shortcut" :size="16" aria-hidden="true" />
                    </span>
                  </a-menu-item>
                </a-menu>
              </template>
            </a-dropdown>
          </div>
        </div>

        <a-alert v-if="listError" type="error" :message="listError" show-icon>
          <template #action><a-button size="small" @click="loadEntries()">重试</a-button></template>
        </a-alert>
        <div v-else-if="loading" class="archive-loading" role="status"><a-spin /> 正在加载归档</div>
        <ResourceEmptyState
          v-else-if="!items.length"
          :icon="Archive"
          size="compact"
          :title="hasFilters ? '没有匹配的归档' : '暂无归档条目'"
          :description="hasFilters ? '可以调整搜索词或筛选条件。' : '归档的对话、定时任务和我的成果会显示在这里。'"
        />
        <template v-else>
          <div class="archive-list-header">
            <a-checkbox
              :checked="allSelected"
              :indeterminate="selected.size > 0 && !allSelected"
              :disabled="busy"
              @change="toggleAll"
            >全选<span class="sr-only">筛选结果</span></a-checkbox>
            <span class="archive-count">{{ selected.size ? `已选 ${selected.size} 项` : `共 ${items.length} 项` }}</span>
            <div v-if="selected.size" class="archive-batch-actions">
              <a-button size="small" :disabled="busy" @click="changeEntries('restore', selectedEntries)">批量取消归档</a-button>
              <a-button size="small" danger :disabled="busy" @click="confirmDelete(selectedEntries)">批量删除</a-button>
            </div>
          </div>
          <ul class="archive-entries">
            <li v-for="item in visibleItems" :key="entryKey(item)" class="archive-entry">
              <a-checkbox
                :checked="selected.has(entryKey(item))"
                :aria-label="`选择 ${item.title}`"
                :disabled="busy"
                @change="toggleEntry(item, $event.target.checked)"
              />
              <span class="archive-entry-icon" aria-hidden="true"><component :is="kindIcons[item.kind]" :size="17" /></span>
              <div class="archive-entry-summary">
                <span class="archive-entry-title" :title="item.title">{{ item.title }}</span>
                <span class="archive-entry-meta">
                  {{ kindLabels[item.kind] }} · {{ item.project_name || '无项目' }}{{ item.project_deleted ? '（已删除）' : '' }}
                  · <time :datetime="item.created_at">{{ item.created_at ? formatDateTime(item.created_at) : '创建时间未知' }}</time>
                </span>
              </div>
              <div class="archive-entry-actions">
                <a-button
                  size="small"
                  type="text"
                  :aria-label="`取消归档 ${item.title}`"
                  :disabled="busy"
                  @click="changeEntries('restore', [item])"
                >取消归档</a-button>
                <a-button
                  size="small"
                  type="text"
                  danger
                  :aria-label="`删除 ${item.title}`"
                  :disabled="busy"
                  @click="confirmDelete([item])"
                >删除</a-button>
              </div>
            </li>
          </ul>
          <a-pagination
            v-if="items.length > pageSize"
            v-model:current="page"
            class="archive-pagination"
            :page-size="pageSize"
            :total="items.length"
            :show-size-changer="false"
            :disabled="busy"
          />
        </template>
        <a-alert v-if="actionError" class="archive-action-error" type="warning" :message="actionError" show-icon />
      </section>

      <section class="archive-policy" aria-labelledby="policy-title">
        <div class="archive-policy-heading">
          <h2 id="policy-title">自动清理周期</h2>
          <p>按归档时间计算，到期后自动删除。</p>
        </div>
        <a-alert v-if="policyError" type="error" :message="policyError" show-icon>
          <template #action><a-button size="small" @click="loadRetention">重试</a-button></template>
        </a-alert>
        <div v-else class="archive-policy-actions">
          <a-select
            v-model:value="retentionChoice"
            aria-label="自动清理周期"
            :options="retentionOptions"
            :loading="policyLoading"
            :disabled="policyLoading || savingPolicy"
          />
          <a-input-number
            v-if="retentionChoice === 'custom'"
            v-model:value="customDays"
            aria-label="自定义清理天数"
            placeholder="输入天数"
            :min="1"
            :max="36500"
            :precision="0"
            :disabled="savingPolicy"
          />
          <a-button type="primary" :loading="savingPolicy" :disabled="!canSaveRetention" @click="saveRetention">保存</a-button>
        </div>
      </section>
    </main>
  </div>
</template>

<script setup>
import { computed, onMounted, ref } from 'vue'
import { message, Modal } from 'ant-design-vue'
import { Archive, Check, ChevronDown, Clock3, Files, Folder, MessageSquare } from '@lucide/vue'
import { archivesApi } from '@/apis/archives_api'
import { useChatThreadsStore } from '@/modules/session'
import { formatDateTime } from '@/shared/lib/time'
import PageHeader from '@/shared/ui/PageHeader.vue'
import ResourceEmptyState from '@/shared/ui/ResourceEmptyState.vue'

const kindLabels = { thread: '对话', schedule: '定时任务', deliverable: '我的成果' }
const kindIcons = { thread: MessageSquare, schedule: Clock3, deliverable: Files }
const kindOptions = [
  { value: 'all', label: '全部类型' },
  { value: 'thread', label: kindLabels.thread },
  { value: 'deliverable', label: kindLabels.deliverable }
]
const scopeShortcuts = ['thread', 'schedule']
const presets = [3, 7, 30, 90]
const retentionOptions = [
  ...presets.map((days) => ({ value: days, label: `${days} 天` })),
  { value: 'forever', label: '永久保留' },
  { value: 'custom', label: '自定义天数' }
]
const pageSize = 20
const searchInput = ref('')
const query = ref('')
const scope = ref('all')
const scopeMenuOpen = ref(false)
const kind = ref('all')
const page = ref(1)
const projects = ref([])
const items = ref([])
const selected = ref(new Set())
const loading = ref(true)
const busy = ref(false)
const listError = ref('')
const actionError = ref('')
let listRequest = 0

const policyLoading = ref(true)
const savingPolicy = ref(false)
const policyError = ref('')
const savedDays = ref(null)
const retentionChoice = ref('forever')
const customDays = ref(null)

const chatThreads = useChatThreadsStore()
const hasFilters = computed(() => query.value || scope.value !== 'all' || kind.value !== 'all')
const projectOptions = computed(() => projects.value.map(({ id, name, deleted }) => ({
  key: `project:${id}`,
  label: deleted ? `${name}（已删除）` : name
})))
const projectId = computed(() => scope.value.startsWith('project:') ? scope.value.slice('project:'.length) : '')
const scopeKind = computed(() => scopeShortcuts.includes(scope.value) ? scope.value : null)
const scopeLabel = computed(() => scopeKind.value
  ? kindLabels[scopeKind.value]
  : projectOptions.value.find(({ key }) => key === scope.value)?.label ?? '所有项目')
const entryKey = ({ kind, id }) => `${kind}:${id}`
const visibleItems = computed(() => items.value.slice((page.value - 1) * pageSize, page.value * pageSize))
const selectedEntries = computed(() => items.value.filter((item) => selected.value.has(entryKey(item))))
const allSelected = computed(() => items.value.length > 0 && selected.value.size === items.value.length)
const chosenDays = computed(() => retentionChoice.value === 'custom' ? customDays.value : retentionChoice.value)
const canSaveRetention = computed(() => {
  if (policyLoading.value) return false
  if (chosenDays.value === 'forever') return savedDays.value !== null
  return Number.isInteger(chosenDays.value) && chosenDays.value >= 1 &&
    chosenDays.value <= 36500 && chosenDays.value !== savedDays.value
})

async function loadEntries({ preservePage = false } = {}) {
  const request = ++listRequest
  loading.value = true
  listError.value = ''
  if (!preservePage) {
    page.value = 1
    selected.value.clear()
    actionError.value = ''
  }
  try {
    const result = await archivesApi.list({ kind: scopeKind.value ?? kind.value, projectId: projectId.value, query: query.value })
    if (request !== listRequest) return
    projects.value = result.projects
    if (projectId.value && !result.projects.some(({ id }) => id === projectId.value)) {
      scope.value = 'all'
      return loadEntries()
    }
    items.value = result.items
    selected.value = new Set(result.items.map(entryKey).filter((key) => selected.value.has(key)))
    page.value = Math.min(page.value, Math.max(1, Math.ceil(items.value.length / pageSize)))
  } catch (error) {
    if (request === listRequest) listError.value = error.message || '加载归档列表失败'
  } finally {
    if (request === listRequest) loading.value = false
  }
}

function selectKind(value) {
  if (scopeKind.value) scope.value = 'all'
  kind.value = value
  void loadEntries()
}

function selectScope({ key }) {
  scope.value = key
  scopeMenuOpen.value = false
  if (scopeKind.value) kind.value = 'all'
  void loadEntries()
}

function applySearch() {
  query.value = searchInput.value.trim()
  void loadEntries()
}

function toggleAll(event) {
  selected.value = new Set(event.target.checked ? items.value.map(entryKey) : [])
}

function toggleEntry(item, checked) {
  if (checked) selected.value.add(entryKey(item))
  else selected.value.delete(entryKey(item))
}

function confirmDelete(entries) {
  const containsThreads = entries.some(({ kind }) => kind === 'thread')
  Modal.confirm({
    title: entries.length === 1 ? '删除这条归档？' : `删除选中的 ${entries.length} 条归档？`,
    content: containsThreads ? '删除后无法恢复。对话的协作子对话也会一并删除。' : '删除后无法恢复。',
    okText: '删除',
    cancelText: '取消',
    okType: 'danger',
    onOk: () => changeEntries('delete', entries)
  })
}

async function changeEntries(operation, entries) {
  if (busy.value) return
  const targets = entries.map(({ kind, id, archived_at }) => ({ kind, id, archived_at }))
  busy.value = true
  actionError.value = ''
  let changed = 0
  const failures = []
  try {
    for (let start = 0; start < targets.length; start += 100) {
      const result = await archivesApi.change(operation, targets.slice(start, start + 100))
      changed += result.changed
      failures.push(...result.failures)
    }
  } catch (error) {
    actionError.value = error.message || '归档操作未完成，请刷新后重试'
  } finally {
    if (failures.length && !actionError.value) actionError.value = `${failures.length} 项未处理。${failures[0].message}`
    if (changed) message.success(operation === 'restore' ? `已取消归档 ${changed} 项` : `已删除 ${changed} 项`)
    await loadEntries({ preservePage: true })
    if (changed && targets.some(({ kind }) => kind === 'thread')) void chatThreads.loadThreads().catch(() => {})
    busy.value = false
  }
}

async function loadRetention() {
  policyLoading.value = true
  policyError.value = ''
  try {
    const { days } = await archivesApi.getRetention()
    savedDays.value = days
    retentionChoice.value = days === null ? 'forever' : presets.includes(days) ? days : 'custom'
    customDays.value = presets.includes(days) ? null : days
  } catch (error) {
    policyError.value = error.message || '加载清理周期失败'
  } finally {
    policyLoading.value = false
  }
}

async function saveRetention() {
  if (!canSaveRetention.value || savingPolicy.value) return
  savingPolicy.value = true
  try {
    const { days } = await archivesApi.saveRetention(chosenDays.value === 'forever' ? null : chosenDays.value)
    savedDays.value = days
    message.success('已保存清理周期')
  } catch (error) {
    message.error(error.message || '保存清理周期失败')
  } finally {
    savingPolicy.value = false
  }
}

onMounted(() => {
  void loadEntries()
  void loadRetention()
})
</script>

<style scoped lang="less">
.archive-page { display: flex; flex-direction: column; height: 100%; min-width: 0; }
.archive-content {
  display: grid;
  align-content: start;
  gap: 16px;
  flex: 1;
  min-height: 0;
  overflow: auto;
  width: 100%;
  max-width: 1128px;
  margin-inline: auto;
  padding: 28px var(--page-padding) 40px;
}
.archive-list, .archive-policy {
  min-width: 0;
  border: 1px solid var(--border-surface);
  border-radius: 12px;
  background: var(--gray-0);
}
.archive-filters { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; padding: 16px; }
.archive-search { flex: 1 1 225px; min-width: 0; }
.archive-selects { display: flex; gap: 8px; margin-left: auto; }
.archive-selects > :first-child { width: 124px; }
.archive-scope-trigger { display: flex; align-items: center; gap: 8px; width: 164px; }
.archive-scope-trigger svg, .archive-scope-option svg { flex: none; }
.archive-scope-label { flex: 1; min-width: 0; text-align: left; }
.archive-scope-label, .archive-scope-option > span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.archive-scope-menu { width: 244px; max-height: min(55vh, 420px); overflow-y: auto; }
.archive-scope-menu :deep(.ant-dropdown-menu-item-divider) { margin: 4px 8px; background: var(--border-surface); }
.archive-scope-menu :deep(.ant-dropdown-menu-title-content) { min-width: 0; }
.archive-scope-option { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.archive-list-header {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px;
  min-height: 46px;
  padding: 8px 16px;
  background: var(--gray-25);
  border-block: 1px solid var(--border-surface);
}
.archive-count, .archive-entry-meta, .archive-policy-heading p { color: var(--color-text-secondary); font-size: 12px; }
.archive-batch-actions { display: flex; gap: 6px; margin-left: auto; }
.archive-entries { margin: 0; padding: 0; list-style: none; }
.archive-entry {
  display: grid;
  grid-template-columns: auto auto minmax(0, 1fr) auto;
  align-items: center;
  gap: 12px;
  min-height: 64px;
  padding: 10px 16px;
}
.archive-entry + .archive-entry { border-top: 1px solid var(--border-surface); }
.archive-entry:hover { background: var(--gray-10); }
.archive-entry-icon {
  display: grid;
  place-items: center;
  width: 32px;
  height: 32px;
  border: 1px solid var(--border-surface);
  border-radius: 8px;
  color: var(--color-text-secondary);
}
.archive-entry-summary { display: grid; gap: 3px; min-width: 0; }
.archive-entry-title, .archive-entry-meta { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.archive-entry-title { font-size: 14px; font-weight: 550; color: var(--color-text); }
.archive-entry-actions, .archive-policy-actions { display: flex; align-items: center; gap: 6px; white-space: nowrap; }
.archive-pagination { padding: 12px 16px; border-top: 1px solid var(--border-surface); text-align: right; }
.archive-loading { display: flex; justify-content: center; align-items: center; gap: 12px; min-height: 220px; color: var(--color-text-secondary); }
.archive-action-error, .archive-list > :deep(.ant-alert) { margin: 12px 16px; }
.archive-policy { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px; padding: 16px; }
.archive-policy-heading h2 { margin: 0 0 4px; font-size: 15px; font-weight: 600; color: var(--color-text); }
.archive-policy-heading p { margin: 0; }
.archive-policy-actions > :first-child { width: 132px; }
.archive-policy-actions :deep(.ant-input-number) { width: 94px; }
.sr-only { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0, 0, 0, 0); white-space: nowrap; }
</style>
