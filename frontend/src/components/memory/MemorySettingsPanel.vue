<template>
  <div class="tm-memory-panel">
    <p class="tm-memory-intro">{{ t('memory.intro') }}</p>

    <!-- 1. 两个授权开关(默认关闭,首次授权不是默认勾选) -->
    <section class="tm-memory-section">
      <h4 class="tm-memory-section-title">{{ t('memory.consent_title') }}</h4>

      <label class="tm-memory-switch">
        <el-switch
          :model-value="memoryStore.settings.history_enabled"
          class="tm-memory-history-switch"
          :loading="memoryStore.isSaving"
          @update:model-value="(value) => toggle('history_enabled', value)"
        />
        <span class="tm-memory-switch-text">
          <strong>{{ t('memory.history_toggle') }}</strong>
          <small>{{ t('memory.history_hint') }}</small>
        </span>
      </label>

      <label class="tm-memory-switch">
        <el-switch
          :model-value="memoryStore.settings.profile_learning_enabled"
          class="tm-memory-learning-switch"
          :loading="memoryStore.isSaving"
          @update:model-value="(value) => toggle('profile_learning_enabled', value)"
        />
        <span class="tm-memory-switch-text">
          <strong>{{ t('memory.learning_toggle') }}</strong>
          <small>{{ t('memory.learning_hint') }}</small>
        </span>
      </label>
    </section>

    <!-- 2. 画像预览(派生摘要,不是可编辑事实源) -->
    <section class="tm-memory-section">
      <h4 class="tm-memory-section-title">{{ t('memory.profile_title') }}</h4>
      <p v-if="memoryStore.profile.summary" class="tm-memory-profile">
        {{ memoryStore.profile.summary }}
      </p>
      <p v-else class="tm-memory-profile tm-memory-profile--empty">
        {{ t('memory.profile_empty') }}
      </p>
      <p class="tm-memory-section-hint">{{ t('memory.profile_hint') }}</p>
    </section>

    <!-- 3. 记忆条目(pending 需确认才生效) -->
    <section class="tm-memory-section">
      <header class="tm-memory-section-header">
        <h4 class="tm-memory-section-title">{{ t('memory.items_title') }}</h4>
        <el-button size="small" class="tm-memory-add" @click="openEditor(null)">
          + {{ t('memory.add') }}
        </el-button>
      </header>

      <MemoryItemList
        :items="memoryStore.items"
        @confirm="handleConfirm"
        @edit="openEditor"
        @delete="handleDelete"
      />

      <p class="tm-memory-section-hint">{{ t('memory.items_hint') }}</p>
    </section>

    <!-- 4. 历史来源(可逐条排除) -->
    <section class="tm-memory-section">
      <h4 class="tm-memory-section-title">{{ t('memory.sources_title') }}</h4>
      <p v-if="!memoryStore.sources.length" class="tm-memory-empty">
        {{ t('memory.sources_empty') }}
      </p>
      <ul v-else class="tm-memory-sources">
        <li
          v-for="source in memoryStore.sources.slice(0, 20)"
          :key="source.message_id"
          class="tm-memory-source"
          :class="{ 'tm-memory-source--excluded': source.excluded }"
        >
          <span class="tm-memory-source-text">{{ source.preview }}</span>
          <span v-if="source.excluded" class="tm-memory-source-flag">
            {{ t('memory.source_excluded') }}
          </span>
          <el-button
            v-else
            link
            type="danger"
            class="tm-memory-exclude-source"
            @click="handleExcludeSource(source)"
          >
            {{ t('memory.exclude_source') }}
          </el-button>
        </li>
      </ul>
      <p class="tm-memory-section-hint">{{ t('memory.sources_hint') }}</p>
    </section>

    <!-- 5. 清除操作 -->
    <section class="tm-memory-section tm-memory-danger">
      <h4 class="tm-memory-section-title">{{ t('memory.clear_title') }}</h4>

      <div class="tm-memory-danger-actions">
        <el-button class="tm-memory-clear-learned" @click="handleClearLearned">
          {{ t('memory.clear_learned') }}
        </el-button>
        <el-button class="tm-memory-clear-history" @click="handleClearHistory">
          {{ t('memory.clear_history') }}
        </el-button>
      </div>

      <p class="tm-memory-section-hint">{{ t('memory.clear_hint') }}</p>
    </section>

    <MemoryEditDialog
      v-model="editorVisible"
      :item="editingItem"
      :is-saving="memoryStore.isSaving"
      @save="handleSave"
    />
  </div>
</template>

<script setup>
import { onMounted, ref } from 'vue'
import { ElMessageBox } from 'element-plus'
import { useI18n } from 'vue-i18n'

import { useMemoryStore } from '../../stores/memory'
import MemoryEditDialog from './MemoryEditDialog.vue'
import MemoryItemList from './MemoryItemList.vue'

const { t } = useI18n()

const memoryStore = useMemoryStore()

const editorVisible = ref(false)
const editingItem = ref(null)

onMounted(() => {
  memoryStore.loadMemory()
})

/** 切换某个授权开关。 */
async function toggle(field, value) {
  await memoryStore.setConsent({ [field]: Boolean(value) })
}

function openEditor(item) {
  editingItem.value = item
  editorVisible.value = true
}

async function handleSave(payload) {
  const ok = await memoryStore.saveItem(payload)
  if (ok) {
    editorVisible.value = false
  }
}

async function handleConfirm(item) {
  await memoryStore.confirm(item.id)
}

async function handleDelete(item) {
  try {
    await ElMessageBox.confirm(t('memory.delete_confirm'), t('memory.delete'), {
      confirmButtonText: t('memory.delete'),
      cancelButtonText: t('common.cancel'),
      type: 'warning',
    })
  } catch {
    return
  }
  await memoryStore.removeItem(item.id)
}

async function handleExcludeSource(source) {
  try {
    await ElMessageBox.confirm(t('memory.exclude_confirm'), t('memory.exclude_source'), {
      confirmButtonText: t('memory.exclude_source'),
      cancelButtonText: t('common.cancel'),
      type: 'warning',
    })
  } catch {
    return
  }
  await memoryStore.removeSource(source.message_id)
}

async function handleClearLearned() {
  try {
    await ElMessageBox.confirm(t('memory.clear_learned_confirm'), t('memory.clear_learned'), {
      confirmButtonText: t('memory.clear_learned'),
      cancelButtonText: t('common.cancel'),
      type: 'warning',
    })
  } catch {
    return
  }
  await memoryStore.clearLearned()
}

async function handleClearHistory() {
  try {
    await ElMessageBox.confirm(t('memory.clear_history_confirm'), t('memory.clear_history'), {
      confirmButtonText: t('memory.clear_history'),
      cancelButtonText: t('common.cancel'),
      type: 'warning',
    })
  } catch {
    return
  }
  await memoryStore.clearHistory()
}
</script>

<style scoped>
.tm-memory-panel {
  display: flex;
  flex-direction: column;
  gap: 18px;
  max-height: 66vh;
  padding-right: 4px;
  overflow-y: auto;
}

.tm-memory-intro {
  margin: 0;
  font-size: 13px;
  line-height: 1.7;
  color: var(--tm-muted);
}

.tm-memory-section {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding-top: 12px;
  border-top: 1px solid var(--tm-border);
}

.tm-memory-section-header {
  display: flex;
  gap: 8px;
  align-items: center;
  justify-content: space-between;
}

.tm-memory-section-title {
  margin: 0;
  font-size: 13.5px;
  font-weight: 600;
  color: var(--tm-ink);
}

.tm-memory-section-hint {
  margin: 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--tm-muted);
}

.tm-memory-switch {
  display: flex;
  gap: 10px;
  align-items: flex-start;
  cursor: pointer;
}

.tm-memory-switch-text {
  display: flex;
  flex-direction: column;
  gap: 2px;
  font-size: 13px;
  color: var(--tm-ink);
}

.tm-memory-switch-text small {
  font-size: 12px;
  line-height: 1.5;
  color: var(--tm-muted);
}

.tm-memory-profile {
  padding: 10px 12px;
  margin: 0;
  font-size: 13px;
  line-height: 1.7;
  color: var(--tm-ink);
  background: var(--tm-page-bg);
  border: 1px solid var(--tm-border);
  border-radius: 10px;
}

.tm-memory-profile--empty {
  color: var(--tm-muted);
}

.tm-memory-empty {
  margin: 0;
  font-size: 13px;
  color: var(--tm-muted);
}

.tm-memory-sources {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 0;
  margin: 0;
  list-style: none;
}

.tm-memory-source {
  display: flex;
  gap: 8px;
  align-items: center;
  justify-content: space-between;
  padding: 6px 10px;
  font-size: 12.5px;
  color: var(--tm-muted);
  background: var(--tm-page-bg);
  border: 1px solid var(--tm-border);
  border-radius: 10px;
}

.tm-memory-source--excluded {
  opacity: 0.6;
}

.tm-memory-source-text {
  min-width: 0;
  overflow-wrap: anywhere;
}

.tm-memory-source-flag {
  flex: none;
  font-size: 11.5px;
}

.tm-memory-danger-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
</style>
