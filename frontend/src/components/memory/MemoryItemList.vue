<template>
  <div class="tm-memory-item-list">
    <p v-if="!items.length" class="tm-memory-empty">{{ t('memory.items_empty') }}</p>

    <ul v-else class="tm-memory-items">
      <li v-for="item in items" :key="item.id" class="tm-memory-item" :data-key="item.key">
        <div class="tm-memory-item-main">
          <span class="tm-memory-item-key">{{ t(`memory.keys.${item.key}`) }}</span>
          <span class="tm-memory-item-value">{{ formatValue(item) }}</span>
        </div>

        <span class="tm-memory-item-status" :class="`tm-memory-item-status--${item.status}`">
          {{ t(`memory.status_${item.status}`) }}
        </span>

        <div class="tm-memory-item-actions">
          <el-button
            v-if="item.status === 'pending'"
            type="primary"
            link
            class="tm-memory-confirm"
            @click="emit('confirm', item)"
          >
            {{ t('memory.confirm') }}
          </el-button>
          <el-button link class="tm-memory-edit" @click="emit('edit', item)">
            {{ t('memory.edit') }}
          </el-button>
          <el-button
            v-if="item.status !== 'suppressed'"
            link
            type="danger"
            class="tm-memory-delete"
            @click="emit('delete', item)"
          >
            {{ t('memory.delete') }}
          </el-button>
        </div>
      </li>
    </ul>
  </div>
</template>

<script setup>
import { useI18n } from 'vue-i18n'

defineProps({
  items: { type: Array, default: () => [] },
})

const emit = defineEmits(['confirm', 'edit', 'delete'])

const { t, locale } = useI18n()

/** 值展示:预算显示币种/周期,节奏与枚举走 i18n,数组用顿号连接。 */
function formatValue(item) {
  const value = item?.value
  if (value === null || value === undefined) {
    return t('memory.value_removed')
  }

  if (item.key === 'budget.daily_cny' && typeof value === 'object') {
    const currency = value.currency || 'CNY'
    const period = value.period || 'day'
    return `${value.amount} ${currency}/${period}`
  }

  if (item.key === 'pace.style') {
    const key = `memory.pace.${value}`
    return t(key) === key ? String(value) : t(key)
  }

  if (Array.isArray(value)) {
    return value.join('、')
  }

  return String(value)
}

// locale 仅用于让模板在切换语言时重新渲染(值本身不翻译)
void locale
</script>

<style scoped>
.tm-memory-item-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.tm-memory-empty {
  margin: 0;
  font-size: 13px;
  color: var(--tm-muted);
}

.tm-memory-items {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 0;
  margin: 0;
  list-style: none;
}

.tm-memory-item {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
  padding: 8px 10px;
  background: var(--tm-page-bg);
  border: 1px solid var(--tm-border);
  border-radius: 10px;
}

.tm-memory-item-main {
  display: flex;
  flex: 1;
  flex-wrap: wrap;
  gap: 8px;
  align-items: baseline;
  min-width: 0;
}

.tm-memory-item-key {
  font-size: 12.5px;
  font-weight: 600;
  color: var(--tm-ink);
}

.tm-memory-item-value {
  font-size: 13px;
  color: var(--tm-muted);
  overflow-wrap: anywhere;
}

.tm-memory-item-status {
  padding: 1px 8px;
  font-size: 11.5px;
  border-radius: 999px;
}

.tm-memory-item-status--active {
  color: var(--tm-primary-dark);
  background: var(--tm-primary-soft);
}

.tm-memory-item-status--pending {
  color: #a06417;
  background: #fdf3e3;
}

.tm-memory-item-status--suppressed {
  color: var(--tm-muted);
  background: var(--tm-page-bg);
}

.tm-memory-item-actions {
  display: flex;
  gap: 2px;
  align-items: center;
}
</style>
