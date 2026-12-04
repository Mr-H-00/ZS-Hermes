<template>
  <a-tooltip placement="top" :trigger="['hover', 'focus']">
    <template #title>
      <template v-if="phase === 'recording'">
        <strong>停止录音</strong><br />
        <span>正在录音</span>
      </template>
      <template v-else>{{ label }}</template>
    </template>
    <button
      type="button"
      class="dictation-control"
      :data-phase="phase"
      :aria-label="label"
      :aria-description="phase === 'starting' ? '可停止听写' : undefined"
      :aria-disabled="buttonDisabled || undefined"
      :aria-busy="waiting || undefined"
      @click="toggle"
    >
      <template v-if="phase !== 'idle'">
        <span v-if="phase === 'recording'" class="dictation-wave" aria-hidden="true">
          <span
            v-for="(height, index) in waveHeights"
            :key="index"
            :style="{ '--bar-height': height + 'px', '--bar-delay': -index * 0.09 + 's' }"
          ></span>
        </span>
        <span v-else class="dictation-wave dictation-wave--waiting" aria-hidden="true"></span>
        <span v-if="phase !== 'starting'" class="dictation-seconds" aria-hidden="true">{{ seconds }} 秒</span>
      </template>
      <span class="dictation-icon" aria-hidden="true">
        <Mic v-if="phase === 'idle'" :size="16" />
        <Square v-else-if="phase === 'recording'" :size="18" />
        <LoaderCircle v-else class="dictation-spinner" :size="19" />
      </span>
    </button>
  </a-tooltip>
</template>

<script setup>
import { computed } from 'vue'
import { LoaderCircle, Mic, Square } from '@lucide/vue'

const props = defineProps({
  phase: { type: String, default: 'idle' },
  seconds: { type: Number, default: 0 },
  disabled: { type: Boolean, default: false },
  idleLabel: { type: String, default: '开始听写' }
})
const emit = defineEmits(['toggle'])

const waveHeights = [17, 17, 16, 16, 15, 16, 15, 13, 12, 11, 11, 10, 9, 8, 7]
const phaseLabels = { starting: '正在启动听写', recording: '停止录音', stopping: '正在转写' }
const label = computed(() => phaseLabels[props.phase] ?? props.idleLabel)
const waiting = computed(() => props.phase === 'starting' || props.phase === 'stopping')
const buttonDisabled = computed(() => props.disabled || props.phase === 'stopping')

function toggle() {
  if (!buttonDisabled.value) emit('toggle')
}
</script>

<style scoped lang="less">
.dictation-control {
  --dictation-accent: var(--color-success-700);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 7px;
  flex: none;
  min-width: 30px;
  min-height: 30px;
  padding: 0;
  border: 1px solid transparent;
  border-radius: 999px;
  background: transparent;
  color: var(--color-text-secondary);
  font: inherit;
  cursor: pointer;
}

.dictation-control[data-phase='idle']:not([aria-disabled]):hover {
  background: var(--gray-100);
  color: var(--color-text);
}

.dictation-control[data-phase='idle'][aria-disabled] { opacity: 0.55; }

.dictation-control:not([data-phase='idle']) {
  justify-content: flex-end;
  padding: 2px 2px 2px 11px;
  border-color: var(--gray-200);
  background: var(--gray-0);
  color: var(--dictation-accent);
}

.dictation-control[data-phase='stopping'] { cursor: wait; }
.dictation-control[aria-disabled]:not([aria-busy]) { cursor: default; }
.dictation-control:focus-visible { outline: 2px solid var(--main-color); outline-offset: 2px; }

.dictation-icon {
  display: grid;
  width: 28px;
  height: 28px;
  flex: none;
  place-items: center;
  border-radius: 50%;
}

.dictation-control:not([data-phase='idle']) .dictation-icon { background: var(--gray-50); }
.dictation-control[data-phase='recording']:not([aria-disabled]):hover .dictation-icon { background: var(--gray-100); }

.dictation-wave {
  display: flex;
  width: 68px;
  height: 20px;
  align-items: center;
  justify-content: space-between;
}

.dictation-wave > span {
  width: 2px;
  height: var(--bar-height);
  border-radius: 999px;
  background: currentColor;
  animation: dictation-wave 0.75s ease-in-out var(--bar-delay) infinite alternate;
}

.dictation-wave--waiting::before {
  width: 100%;
  border-top: 1px dashed currentColor;
  content: '';
}

.dictation-seconds {
  color: var(--color-text-secondary);
  font-size: 12px;
  line-height: 1;
  white-space: nowrap;
  font-variant-numeric: tabular-nums;
}

.dictation-spinner { animation: dictation-spin 0.8s linear infinite; }

@keyframes dictation-wave { from { transform: scaleY(0.45); } to { transform: scaleY(1); } }
@keyframes dictation-spin { to { transform: rotate(360deg); } }

@media (prefers-reduced-motion: reduce) {
  .dictation-wave > span, .dictation-spinner { animation: none; }
}
</style>
