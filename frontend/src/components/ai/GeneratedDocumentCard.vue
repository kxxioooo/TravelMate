<template>
  <!--
    任务书 v0.3.5 §4.7:真实文件卡片。
    只渲染服务端返回的 artifact 元数据,**不根据回答文本猜文件**;
    过期/删除后不可下载,失败给出可重试提示。
  -->
  <div class="tm-doc-card">
    <div class="tm-doc-card-main">
      <span class="tm-doc-card-icon" aria-hidden="true">{{ icon }}</span>
      <div class="tm-doc-card-text">
        <p class="tm-doc-card-name" :title="artifact.filename">{{ artifact.filename }}</p>
        <p class="tm-doc-card-meta">
          {{ formatLabel }} · {{ formatSize(artifact.size_bytes) }}
          <span v-if="expired"> · {{ t('documents.expired') }}</span>
        </p>
      </div>
    </div>

    <button
      v-if="!expired"
      type="button"
      class="tm-doc-card-button"
      :disabled="loading"
      @click="onDownload"
    >
      {{ loading ? t('documents.downloading') : t('documents.download') }}
    </button>
    <span v-else class="tm-doc-card-expired">{{ t('documents.expired') }}</span>

    <p v-if="errorText" class="tm-doc-card-error">
      {{ errorText }}
      <button type="button" class="tm-doc-card-retry" @click="onDownload">
        {{ t('documents.retry') }}
      </button>
    </p>
  </div>
</template>

<script setup>
import { computed, ref } from 'vue'
import { useI18n } from 'vue-i18n'

import { downloadDocument } from '../../api/documents'

const props = defineProps({
  //: 服务端返回的 artifact:{id, filename, format, size_bytes, expires_at, status}
  artifact: { type: Object, required: true },
})

const { t } = useI18n()
const loading = ref(false)
const errorText = ref('')

const icon = computed(() => (props.artifact?.format === 'pptx' ? '📊' : '📄'))

const formatLabel = computed(() =>
  props.artifact?.format === 'pptx' ? t('documents.format_pptx') : t('documents.format_docx'),
)

const expired = computed(() => {
  const raw = props.artifact?.expires_at
  if (!raw) return false
  const time = Date.parse(raw)
  return Number.isFinite(time) ? time <= Date.now() : false
})

function formatSize(bytes) {
  const size = Number(bytes || 0)
  if (!size) return t('documents.size_unknown')
  if (size < 1024) return `${size} B`
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`
  return `${(size / 1024 / 1024).toFixed(1)} MB`
}

async function onDownload() {
  if (!props.artifact?.id || loading.value) return
  loading.value = true
  errorText.value = ''
  try {
    await downloadDocument(props.artifact.id, props.artifact.filename)
  } catch (error) {
    const status = error?.response?.status
    errorText.value =
      status === 404
        ? t('documents.not_found')
        : status === 410
          ? t('documents.expired')
          : t('documents.download_failed')
  } finally {
    loading.value = false
  }
}
</script>

<style scoped>
.tm-doc-card {
  display: flex;
  flex-direction: column;
  gap: 6px;
  max-width: 360px;
  padding: 10px 12px;
  margin-top: 6px;
  background: var(--tm-surface);
  border: 1px solid var(--tm-border);
  border-radius: var(--tm-radius);
}

.tm-doc-card-main {
  display: flex;
  gap: 8px;
  align-items: center;
}

.tm-doc-card-icon {
  font-size: 18px;
  line-height: 1;
}

.tm-doc-card-text {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}

.tm-doc-card-name {
  margin: 0;
  overflow: hidden;
  font-size: 13px;
  font-weight: 600;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.tm-doc-card-meta {
  margin: 0;
  font-size: 11px;
  color: var(--tm-muted);
}

.tm-doc-card-button {
  align-self: flex-start;
  padding: 5px 12px;
  font: inherit;
  font-size: 12px;
  color: #fff;
  cursor: pointer;
  background: var(--tm-primary);
  border: 0;
  border-radius: var(--tm-radius);
}

.tm-doc-card-button:disabled {
  cursor: progress;
  opacity: 0.6;
}

.tm-doc-card-expired {
  font-size: 11px;
  color: #b25e09;
}

.tm-doc-card-error {
  margin: 0;
  font-size: 11px;
  color: #a33;
}

.tm-doc-card-retry {
  padding: 0;
  font: inherit;
  font-size: 11px;
  color: var(--tm-primary);
  cursor: pointer;
  background: none;
  border: 0;
  text-decoration: underline;
}
</style>
