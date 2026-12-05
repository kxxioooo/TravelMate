<template>
  <div ref="listRef" class="tm-message-list" @scroll="onScroll">
    <p v-if="!messages.length" class="tm-message-list-empty">
      {{ t('chat.no_messages') }}
    </p>

    <!-- 历史消息的 content 原样渲染:切换语言不翻译、不覆盖(规格 §8.2) -->
    <ChatMessage
      v-for="message in messages"
      :key="message.id"
      :message="message"
      :citations="citationsFor(message)"
      :artifacts="artifactsFor(message)"
      @retry="$emit('retry', $event.content)"
    />

    <!-- 活动列表作为消息滚动区内的普通内容,不再独立挤压正文 -->
    <AgentActivity
      v-if="activities.length"
      :activities="activities"
      :processing="processing"
    />
  </div>
</template>

<script setup>
import { nextTick, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'

import { useChatStore } from '../../stores/chat'
import AgentActivity from './AgentActivity.vue'
import ChatMessage from './ChatMessage.vue'

const props = defineProps({
  messages: { type: Array, default: () => [] },
  activities: { type: Array, default: () => [] },
  processing: { type: Boolean, default: false },
})

defineEmits(['retry'])

const { t } = useI18n()
const chatStore = useChatStore()

const listRef = ref(null)

/** 只有 assistant 的正式回答才展示引用;pening/failed 一律不展示。 */
function artifactsFor(message) {
  // 只取该 assistant 消息的附件;没有就是空数组
  if (!message || message.role !== 'assistant') return []
  return chatStore.artifactsFor?.(message.id) || []
}

function citationsFor(message) {
  if (!message || message.role !== 'assistant' || message.pending || message.failed) {
    return []
  }
  return chatStore.citationsByMessageId[message.id] ?? []
}

/**
 * 历史消息没有内嵌 citations(任务书《RAG》§11.4):
 * 进入列表时懒加载一次。RAG 未启用则完全跳过,不打无谓请求。
 */
watch(
  () => props.messages,
  async (items) => {
    if (!Array.isArray(items) || !items.length) {
      return
    }
    const enabled = await chatStore.ensureRagStatus()
    if (!enabled) {
      return
    }
    for (const message of items) {
      if (message.role === 'assistant' && !message.pending && !message.failed) {
        chatStore.ensureCitations(message.id)
      }
    }
  },
  { immediate: true },
)

/** §25.2 消息数量 / 增量文本 / 活动数量变化后滚到底部;用户上翻时不被强拉回底部。 */
function isNearBottom(element, threshold = 72) {
  if (!element) return false
  return element.scrollHeight - element.scrollTop - element.clientHeight <= threshold
}

let shouldStickToBottom = true
function onScroll() {
  shouldStickToBottom = isNearBottom(listRef.value)
}

function scrollToBottom() {
  if (!shouldStickToBottom) return
  nextTick(() => {
    const container = listRef.value
    if (container) container.scrollTop = container.scrollHeight
  })
}

// 只监听"最后一条消息的正文长度",避免对全部消息做深度 watch;
// 流式增量追加时消息条数不变,但最后一条内容长度会变,仍能触发滚动。
watch(
  () => [
    props.messages.length,
    props.messages.at(-1)?.content?.length ?? 0,
    props.activities.length,
  ],
  scrollToBottom,
  { flush: 'post' },
)
</script>

<style scoped>
.tm-message-list {
  display: flex;
  flex: 1;
  flex-direction: column;
  gap: 12px;
  min-height: 0;
  padding: 4px 2px 8px;
  overflow-y: auto;
  overscroll-behavior: contain;
  scrollbar-gutter: stable;
}

.tm-message-list-empty {
  margin: auto 0;
  font-size: 13px;
  color: var(--tm-muted);
  text-align: center;
}
</style>
