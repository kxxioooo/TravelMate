<template>
  <!--
    任务书《RAG》§11.4:只展示**实际返回**的来源,不伪造参考文献。
    编号 [n] 与回答正文里的标注严格一致;没有 URL 的本地资料只展示摘要与页码,
    绝不生成假网址。
  -->
  <section v-if="citations.length" class="tm-rag-sources">
    <h3 class="tm-rag-sources-title">
      {{ t('rag.sources') }}
      <span class="tm-rag-sources-count">{{ citations.length }}</span>
    </h3>

    <ul class="tm-rag-sources-list">
      <li v-for="citation in citations" :key="citation.id" class="tm-rag-source">
        <span class="tm-rag-source-ordinal">[{{ citation.id }}]</span>

        <button type="button" class="tm-rag-source-main" @click="openSource(citation)">
          <span class="tm-rag-source-label">{{ formatSourceLabel(citation) }}</span>
          <span class="tm-rag-source-title">{{ citation.title || t('rag.untitled_source') }}</span>
        </button>

        <a
          v-if="safeUrl(citation)"
          class="tm-rag-source-link"
          :href="safeUrl(citation)"
          target="_blank"
          rel="noopener noreferrer"
        >
          {{ t('rag.open_link') }}
        </a>

        <p class="tm-rag-source-meta">
          <span v-if="citation.published_at">
            {{ t('rag.published_at') }} {{ formatDate(citation.published_at) }}
          </span>
          <span v-if="citation.page_number">
            {{ t('rag.page') }} {{ citation.page_number }}{{ t('rag.page_suffix') }}
          </span>
          <span v-if="citation.retrieved_at">
            {{ t('rag.retrieved_at') }} {{ formatDate(citation.retrieved_at) }}
          </span>
        </p>
      </li>
    </ul>

    <RagSourceDetail :citation="activeCitation" @close="activeCitation = null" />
  </section>
</template>

<script setup>
import { ref } from 'vue'
import { useI18n } from 'vue-i18n'

import RagSourceDetail from './RagSourceDetail.vue'

const props = defineProps({
  citations: { type: Array, default: () => [] },
})

const { t, locale } = useI18n()

const activeCitation = ref(null)

/**
 * URL 只允许 https 才可点击。
 * 其他协议(包括 http、javascript:)一律不渲染链接,避免被外部数据注入。
 */
function safeUrl(citation) {
  const url = citation?.url
  if (typeof url !== 'string') {
    return ''
  }
  return url.startsWith('https://') ? url : ''
}

/** 来源类型标签本地化;不重写原始来源标题。 */
function formatSourceLabel(citation) {
  if (citation?.source_type === 'web') {
    return t('rag.web_page')
  }
  if (citation?.source_type === 'tool') {
    return t('rag.realtime_fact')
  }
  return t('rag.local_document')
}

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

function openSource(citation) {
  activeCitation.value = citation
}
</script>

<style scoped>
.tm-rag-sources {
  width: 100%;
  padding: 10px 12px;
  margin-top: 2px;
  background: var(--tm-surface-soft, #f7f9fb);
  border: 1px solid var(--tm-border);
  border-radius: var(--tm-radius);
}

.tm-rag-sources-title {
  display: flex;
  gap: 6px;
  align-items: center;
  margin: 0 0 8px;
  font-size: 12px;
  font-weight: 600;
  color: var(--tm-muted);
}

.tm-rag-sources-count {
  padding: 0 6px;
  font-size: 11px;
  background: var(--tm-border);
  border-radius: 999px;
}

.tm-rag-sources-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 0;
  margin: 0;
  list-style: none;
}

.tm-rag-source {
  display: grid;
  grid-template-columns: auto 1fr auto;
  gap: 2px 8px;
  align-items: baseline;
  font-size: 12px;
}

.tm-rag-source-ordinal {
  font-weight: 600;
  color: var(--tm-primary);
}

.tm-rag-source-main {
  display: flex;
  flex-direction: column;
  gap: 1px;
  padding: 0;
  font: inherit;
  color: inherit;
  text-align: left;
  cursor: pointer;
  background: none;
  border: 0;
}

.tm-rag-source-main:hover .tm-rag-source-title {
  text-decoration: underline;
}

.tm-rag-source-label {
  font-size: 11px;
  color: var(--tm-muted);
}

.tm-rag-source-title {
  color: var(--tm-ink);
}

.tm-rag-source-link {
  font-size: 11px;
  color: var(--tm-primary);
  white-space: nowrap;
}

.tm-rag-source-meta {
  display: flex;
  grid-column: 2 / -1;
  flex-wrap: wrap;
  gap: 10px;
  margin: 0;
  font-size: 11px;
  color: var(--tm-muted);
}
</style>
