<template>
  <!--
    Agent Activity:只渲染后端真实返回的活动,默认折叠为一行摘要,
    展开后最多 140px 内部滚动,不再挤压对话正文。
    展示来源是 `code + params`(本地化),`text` 仅作向后兼容兜底;
    DOM 里不出现任何 prompt / 思维链 / tool payload。
  -->
  <section class="tm-agent-activity-box" :aria-label="t('activity.aria_label')">
    <button
      type="button"
      class="tm-agent-activity-toggle"
      :aria-expanded="expanded"
      @click="expanded = !expanded"
    >
      <span>{{ processing ? t('chat.thinking_status') : t('activity.aria_label') }}</span>
      <span class="tm-agent-activity-count">({{ activities.length }})</span>
      <span aria-hidden="true">{{ expanded ? '▴' : '▾' }}</span>
    </button>

    <ul v-if="expanded" class="tm-agent-activity" role="list">
      <li
        v-for="(activity, index) in activities"
        :key="`${activity.type}-${index}`"
        class="tm-activity-item"
        :class="`tm-activity-item--${activity.status}`"
      >
        <span class="tm-activity-icon" aria-hidden="true">{{ activityLabel(activity) }}</span>
        <span class="tm-activity-text">{{ activityText(activity) }}</span>
      </li>
    </ul>
  </section>
</template>

<script setup>
import { ref } from 'vue'
import { useI18n } from 'vue-i18n'

import { displayCityName } from '../../utils/i18nDisplay'

defineProps({
  activities: { type: Array, default: () => [] },
  processing: { type: Boolean, default: false },
})

const { t, te, locale } = useI18n()

const expanded = ref(false)

/**
 * 受控拒绝的具体原因 -> i18n key(任务书 §3.3 的稳定错误码)。
 *
 * 这些都不再是"城市未加入会话",而是"城市没解析出来":
 * 同名多城 / 目录里没有 / 根本没说城市。
 */
const REJECT_REASON_KEYS = {
  CITY_AMBIGUOUS: 'activity.agent.tool_rejected_ambiguous',
  CITY_UNKNOWN: 'activity.agent.tool_rejected_unknown',
  CITY_REQUIRED: 'activity.agent.tool_rejected_required',
}

/** success -> ✓ / running -> ● / error -> ! */
function activityLabel(activity) {
  const status = activity?.status

  if (status === 'running') {
    return '●'
  }

  if (status === 'error') {
    return '!'
  }

  return '✓'
}

/**
 * 活动参数:城市按 `English (中文)` 展示,关键词保持后端原文(不翻译)。
 *
 * params 里只有原始中文 / ID,所以这里只做"城市名双语格式化",
 * 绝不改写 keyword 或 adcode。
 */
function activityParams(activity) {
  const params = activity?.params ?? {}
  const hasCity = Boolean(params.city_name || params.city_adcode)
  const city = hasCity
    ? displayCityName(
        { city_name: params.city_name ?? '', adcode: params.city_adcode ?? '' },
        locale.value,
      )
    : ''

  return {
    city: city || t('common.unknown'),
    keyword: typeof params.keyword === 'string' ? params.keyword : '',
  }
}

/**
 * 活动文案。
 *
 * 有 `code` 就按 `activity.<code>` 本地化(契约 §4),
 * `agent.food_found` 带 keyword 时用"相关餐厅"变体;
 * `agent.tool_rejected` 会再看 `params.error_code`,给出城市歧义/未知/缺失的精确说法;
 * 没有 code(老后端)才退回后端 `text`,绝不凭空造活动。
 */
function activityText(activity) {
  const code = typeof activity?.code === 'string' ? activity.code.trim() : ''

  if (code) {
    const params = activityParams(activity)
    let key = `activity.${code}`

    if (code === 'agent.food_found' && params.keyword) {
      key = 'activity.agent.food_found_keyword'
    } else if (code === 'agent.tool_rejected') {
      const reason = String(activity?.params?.error_code ?? '').trim()
      const variant = REJECT_REASON_KEYS[reason]
      if (variant && te(variant)) {
        key = variant
      }
    }

    if (te(key)) {
      return t(key, params)
    }
  }

  return activity?.text ?? ''
}
</script>

<style scoped>
.tm-agent-activity-box {
  flex: none;
  min-width: 0;
  border: 1px solid var(--tm-border);
  border-radius: 8px;
  background: var(--tm-surface);
}

.tm-agent-activity-toggle {
  display: flex;
  align-items: center;
  gap: 6px;
  width: 100%;
  padding: 8px 10px;
  border: 0;
  background: transparent;
  color: var(--tm-ink);
  cursor: pointer;
  text-align: left;
  font: inherit;
  font-size: 12.5px;
}

.tm-agent-activity-count {
  color: var(--tm-muted);
}

.tm-agent-activity {
  display: flex;
  flex-direction: column;
  gap: 4px;
  margin: 0;
  padding: 8px 10px;
  list-style: none;
  max-height: 140px;
  min-height: 0;
  overflow-y: auto;
  overscroll-behavior: contain;
  border-top: 1px solid var(--tm-border);
}

.tm-activity-item {
  display: flex;
  gap: 8px;
  align-items: baseline;
  font-size: 12.5px;
  color: var(--tm-muted);
}

.tm-activity-icon {
  flex: none;
  width: 12px;
  font-weight: 700;
  text-align: center;
}

.tm-activity-item--success .tm-activity-icon {
  color: var(--tm-primary);
}

.tm-activity-item--running .tm-activity-icon {
  color: var(--tm-accent);
}

.tm-activity-item--error .tm-activity-icon {
  color: #c45656;
}

.tm-activity-text {
  min-width: 0;
  overflow-wrap: anywhere;
}
</style>
