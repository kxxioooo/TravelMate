<template>
  <!--
    §25.3 纯展示:0 个业务函数,只有 user / assistant 两种气泡。
    安全文本渲染(不使用 v-html),前端不展示任何内部 payload / 思维链(§43)。
    `message.content` 是历史原文,原样渲染 —— 切换语言不翻译、不覆盖(§8.2)。
  -->
  <article
    class="tm-chat-message"
    :class="message.role === 'user' ? 'tm-chat-message--user' : 'tm-chat-message--assistant'"
  >
    <p class="tm-chat-message-bubble">{{ displayContent }}</p>

    <!-- 任务书《高德地图导航与路线规划》§6.4:只渲染服务端追加的站内导航链接 -->
    <!-- 任务书 v0.3.5 §4.7:真实文档附件卡片 -->
    <GeneratedDocumentCard
      v-for="artifact in documentArtifacts"
      :key="artifact.id"
      :artifact="artifact"
    />

    <NavigationChatLink
      v-if="message.role === 'assistant'"
      :content="message.content || ''"
    />

    <!-- 任务书《RAG》§11.4:只对 assistant 且有真实来源时渲染引用 -->
    <RagCitationList
      v-if="message.role === 'assistant' && citations.length"
      :citations="citations"
    />

    <p v-if="message.pending && message.role === 'user'" class="tm-chat-message-state">
      {{ t('chat.sending_status') }}
    </p>
    <p
      v-else-if="message.pending && message.role === 'assistant' && !message.content"
      class="tm-chat-message-state"
    >
      {{ t('chat.thinking_status') }}
    </p>
    <button
      v-else-if="message.failed"
      type="button"
      class="tm-chat-message-retry"
      @click="$emit('retry', message)"
    >
      {{ t('chat.send_failed_retry') }}
    </button>
  </article>
</template>

<script setup>
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'

import GeneratedDocumentCard from './GeneratedDocumentCard.vue'
import NavigationChatLink from '../navigation/NavigationChatLink.vue'
import RagCitationList from './RagCitationList.vue'

const props = defineProps({
  message: { type: Object, required: true },
  //: 引用来源由容器(MessageList)取好传进来,本组件保持纯展示
  citations: { type: Array, default: () => [] },
  //: 该消息的文档附件(服务端真实生成,store 传入)
  artifacts: { type: Array, default: () => [] },
})

defineEmits(['retry'])

const { t } = useI18n()

/** 只在 assistant 消息上显示附件卡片 */
const documentArtifacts = computed(() =>
  props.message?.role === 'assistant' ? props.artifacts || [] : [],
)

/** 气泡正文去掉 `[TravelMateMap](...)` 标记,标记改由按钮呈现 */
const displayContent = computed(() =>
  String(props.message.content || '')
    .replace(/\n?\[TravelMateMap\]\(\/navigation\?[^\s)]*\)/g, '')
    .trimEnd(),
)
</script>

<style scoped>
.tm-chat-message {
  display: flex;
  flex-direction: column;
  gap: 4px;
  max-width: 92%;
}

.tm-chat-message--user {
  align-self: flex-end;
  align-items: flex-end;
}

.tm-chat-message--assistant {
  align-self: flex-start;
  align-items: flex-start;
}

.tm-chat-message-bubble {
  padding: 10px 13px;
  margin: 0;
  font-size: 14px;
  line-height: 1.65;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  border-radius: var(--tm-radius);
}

.tm-chat-message--user .tm-chat-message-bubble {
  color: #fff;
  background: var(--tm-primary);
  border-bottom-right-radius: 4px;
}

.tm-chat-message--assistant .tm-chat-message-bubble {
  color: var(--tm-ink);
  background: var(--tm-surface);
  border: 1px solid var(--tm-border);
  border-bottom-left-radius: 4px;
}

.tm-chat-message-state {
  margin: 0;
  font-size: 12px;
  color: var(--tm-muted);
}

.tm-chat-message-retry {
  padding: 0;
  font: inherit;
  font-size: 12px;
  color: #c45656;
  cursor: pointer;
  background: none;
  border: 0;
}

.tm-chat-message-retry:hover {
  text-decoration: underline;
}
</style>
