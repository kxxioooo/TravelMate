<template>
  <!--
    任务书《会话记忆授权》§2.9 / §3.1:聊天框只保留**联网搜索**与**多智能体讨论**
    两个会话内可开关的选项;跨会话历史共享与长期画像学习已改为"创建会话时
    一次性授权",不再在这里显示。
    - 每个开关都有 ElTooltip(placement=top),说明只在悬停/聚焦时出现;
    - 首次加载显示服务器真实值;
    - 按 `*_effective` 显示"已开启但不可用",不谎报生效。
  -->
  <div class="tm-feature-controls" :aria-label="t('chatFeatures.aria_label')">
    <div class="tm-feature-controls-row">
      <!-- 1) 联网搜索(用户级;服务端未配置时显示不可用) -->
      <span class="tm-feature-item">
        <el-tooltip placement="top" :content="t('chatFeatures.web.tooltip')" :show-after="200">
          <span class="tm-feature-label" tabindex="0">
            {{ t('chatFeatures.web.label') }}
            <span class="tm-feature-help" aria-hidden="true">?</span>
          </span>
        </el-tooltip>
        <el-switch
          :model-value="assistantStore.webSearchEnabled"
          :loading="assistantStore.saving.web"
          :disabled="!assistantStore.webAvailable"
          :aria-label="t('chatFeatures.web.label')"
          @update:model-value="onWebChange"
        />
        <span v-if="!assistantStore.webAvailable" class="tm-feature-note">
          {{ t('chatFeatures.web.unavailable') }}
        </span>
        <span
          v-else-if="assistantStore.webSearchEnabled && !assistantStore.webEffective"
          class="tm-feature-note"
        >
          {{ t('chatFeatures.web.saved_not_effective') }}
        </span>
      </span>

      <!-- 2) 多智能体讨论(默认开,用户可关) -->
      <span class="tm-feature-item">
        <el-tooltip placement="top" :content="t('chatFeatures.debate.tooltip')" :show-after="200">
          <span class="tm-feature-label" tabindex="0">
            {{ t('chatFeatures.debate.label') }}
            <span class="tm-feature-help" aria-hidden="true">?</span>
          </span>
        </el-tooltip>
        <el-switch
          :model-value="assistantStore.debateEnabled"
          :loading="assistantStore.saving.debate"
          :disabled="!assistantStore.debateAvailable"
          :aria-label="t('chatFeatures.debate.label')"
          @update:model-value="onDebateChange"
        />
        <span v-if="!assistantStore.debateAvailable" class="tm-feature-note">
          {{ t('chatFeatures.debate.unavailable') }}
        </span>
      </span>
    </div>

    <p v-if="errorText" class="tm-feature-error">{{ errorText }}</p>
  </div>
</template>

<script setup>
import { computed, onMounted } from 'vue'
import { useI18n } from 'vue-i18n'

import { useAssistantSettingsStore } from '../../stores/assistantSettings'

const { t } = useI18n()
const assistantStore = useAssistantSettingsStore()

const errorText = computed(() => assistantStore.error || '')

onMounted(() => {
  // 按服务器真实值初始化(不预设"已开启")
  if (!assistantStore.loaded) assistantStore.load().catch(() => {})
})

async function onWebChange(value) {
  try {
    await assistantStore.setWebSearch(Boolean(value))
  } catch {
    // store 内部回滚并写 error
  }
}

async function onDebateChange(value) {
  try {
    await assistantStore.setDebate(Boolean(value))
  } catch {
    // store 内部回滚
  }
}
</script>

<style scoped>
.tm-feature-controls {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 8px 10px;
  border: 1px solid var(--tm-border);
  border-radius: var(--tm-radius);
  background: color-mix(in srgb, var(--tm-surface) 92%, transparent);
}

.tm-feature-controls-row {
  display: flex;
  flex-wrap: wrap;
  gap: 18px;
  align-items: center;
}

.tm-feature-item {
  display: inline-flex;
  gap: 6px;
  align-items: center;
  font-size: 12px;
  color: var(--tm-ink);
}

.tm-feature-label {
  display: inline-flex;
  gap: 4px;
  align-items: center;
  cursor: help;
  outline: none;
}

.tm-feature-help {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 14px;
  height: 14px;
  font-size: 10px;
  color: var(--tm-muted);
  border: 1px solid var(--tm-border);
  border-radius: 50%;
}

.tm-feature-note {
  font-size: 11px;
  color: #b25e09;
}

.tm-feature-error {
  margin: 0;
  font-size: 12px;
  color: #a33;
}
</style>
