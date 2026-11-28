<template>
  <!--
    任务书《RAG》§11.4:来源详情弹窗。
    只展示公开字段(标题/摘要/页码/日期);不展示内部路径、chunk 数据库 ID
    或任何私有用户历史原文。并明确提示"来源不保证即时有效"。
  -->
  <div v-if="citation" class="tm-rag-detail-mask" @click.self="$emit('close')">
    <article class="tm-rag-detail" role="dialog" aria-modal="true">
      <header class="tm-rag-detail-head">
        <div>
          <p class="tm-rag-detail-label">{{ label }}</p>
          <h4 class="tm-rag-detail-title">{{ citation.title || t('rag.untitled_source') }}</h4>
        </div>
        <button type="button" class="tm-rag-detail-close" :aria-label="t('common.close')" @click="$emit('close')">
          ×
        </button>
      </header>

      <dl class="tm-rag-detail-meta">
        <template v-if="citation.published_at">
          <dt>{{ t('rag.published_at') }}</dt>
          <dd>{{ formatDate(citation.published_at) }}</dd>
        </template>
        <template v-if="citation.retrieved_at">
          <dt>{{ t('rag.retrieved_at') }}</dt>
          <dd>{{ formatDate(citation.retrieved_at) }}</dd>
        </template>
        <template v-if="citation.page_number">
          <dt>{{ t('rag.page') }}</dt>
          <dd>{{ citation.page_number }}{{ t('rag.page_suffix') }}</dd>
        </template>
      </dl>

      <p v-if="citation.snippet" class="tm-rag-detail-snippet">{{ citation.snippet }}</p>

      <a
        v-if="safeUrl"
        class="tm-rag-detail-link"
        :href="safeUrl"
        target="_blank"
        rel="noopener noreferrer"
      >
        {{ t('rag.open_link') }}
      </a>

      <p class="tm-rag-detail-note">{{ t('rag.freshness_note') }}</p>
    </article>
  </div>
</template>

<script setup>
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'

const props = defineProps({
  citation: { type: Object, default: null },
})

defineEmits(['close'])

const { t, locale } = useI18n()

const label = computed(() => {
  if (props.citation?.source_type === 'web') {
    return t('rag.web_page')
  }
  if (props.citation?.source_type === 'tool') {
    return t('rag.realtime_fact')
  }
  return t('rag.local_document')
})

/** 只有 https 才渲染成链接,防止外部数据注入危险协议。 */
const safeUrl = computed(() => {
  const url = props.citation?.url
  return typeof url === 'string' && url.startsWith('https://') ? url : ''
})

function formatDate(value) {
  if (!value) {
    return ''
  }
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) {
    return ''
  }
  return date.toLocaleDateString(locale.value === 'en-US' ? 'en-US' : 'zh-CN')
}
</script>

<style scoped>
.tm-rag-detail-mask {
  position: fixed;
  inset: 0;
  z-index: 60;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 20px;
  background: rgb(15 23 42 / 45%);
}

.tm-rag-detail {
  width: min(520px, 100%);
  max-height: 80vh;
  padding: 18px 20px;
  overflow-y: auto;
  background: var(--tm-surface);
  border-radius: var(--tm-radius);
  box-shadow: 0 18px 48px rgb(15 23 42 / 22%);
}

.tm-rag-detail-head {
  display: flex;
  gap: 12px;
  align-items: flex-start;
  justify-content: space-between;
}

.tm-rag-detail-label {
  margin: 0 0 2px;
  font-size: 11px;
  color: var(--tm-muted);
}

.tm-rag-detail-title {
  margin: 0;
  font-size: 15px;
  line-height: 1.5;
}

.tm-rag-detail-close {
  padding: 0 4px;
  font-size: 20px;
  line-height: 1;
  color: var(--tm-muted);
  cursor: pointer;
  background: none;
  border: 0;
}

.tm-rag-detail-meta {
  display: grid;
  grid-template-columns: auto 1fr;
  gap: 4px 10px;
  margin: 12px 0;
  font-size: 12px;
  color: var(--tm-muted);
}

.tm-rag-detail-meta dd {
  margin: 0;
  color: var(--tm-ink);
}

.tm-rag-detail-snippet {
  padding: 10px 12px;
  margin: 0 0 12px;
  font-size: 13px;
  line-height: 1.7;
  color: var(--tm-ink);
  white-space: pre-wrap;
  background: var(--tm-surface-soft, #f7f9fb);
  border-radius: var(--tm-radius);
}

.tm-rag-detail-link {
  display: inline-block;
  margin-bottom: 12px;
  font-size: 12px;
  color: var(--tm-primary);
}

.tm-rag-detail-note {
  margin: 0;
  font-size: 11px;
  line-height: 1.6;
  color: var(--tm-muted);
}
</style>
