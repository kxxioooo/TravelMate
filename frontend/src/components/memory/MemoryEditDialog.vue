<template>
  <el-dialog
    :model-value="modelValue"
    :title="isEdit ? t('memory.edit_title') : t('memory.add_title')"
    width="520px"
    class="tm-memory-edit-dialog"
    @update:model-value="handleClose"
  >
    <div class="tm-memory-edit">
      <label class="tm-memory-field">
        <span class="tm-memory-field-label">{{ t('memory.key_label') }}</span>
        <el-select v-model="draftKey" :disabled="isEdit" class="tm-memory-key-select">
          <el-option
            v-for="option in KEY_OPTIONS"
            :key="option"
            :label="t(`memory.keys.${option}`)"
            :value="option"
          />
        </el-select>
      </label>

      <label v-if="isBudgetKey" class="tm-memory-field">
        <span class="tm-memory-field-label">{{ t('memory.value_label') }}</span>
        <el-input-number v-model="draftAmount" :min="10" :max="100000" :step="10" />
        <span class="tm-memory-field-hint">{{ t('memory.budget_hint') }}</span>
      </label>

      <label v-else-if="isPaceKey" class="tm-memory-field">
        <span class="tm-memory-field-label">{{ t('memory.value_label') }}</span>
        <el-select v-model="draftText" class="tm-memory-value-select">
          <el-option
            v-for="option in PACE_OPTIONS"
            :key="option"
            :label="t(`memory.pace.${option}`)"
            :value="option"
          />
        </el-select>
      </label>

      <label v-else class="tm-memory-field">
        <span class="tm-memory-field-label">{{ t('memory.value_label') }}</span>
        <el-input
          v-model="draftText"
          type="textarea"
          :rows="2"
          :maxlength="120"
          show-word-limit
          :placeholder="t('memory.value_placeholder')"
        />
        <span v-if="isListKey" class="tm-memory-field-hint">{{ t('memory.list_hint') }}</span>
      </label>

      <p v-if="errorText" class="tm-memory-error">{{ errorText }}</p>
    </div>

    <template #footer>
      <el-button class="tm-memory-cancel" :disabled="isSaving" @click="handleClose(false)">
        {{ t('common.cancel') }}
      </el-button>
      <el-button
        type="primary"
        class="tm-memory-save"
        :loading="isSaving"
        :disabled="isSaving"
        @click="handleSave"
      >
        {{ t('memory.save') }}
      </el-button>
    </template>
  </el-dialog>
</template>

<script setup>
import { computed, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'

const props = defineProps({
  modelValue: { type: Boolean, default: false },
  /** 非空 = 编辑既有条目;为空 = 新增。 */
  item: { type: Object, default: null },
  isSaving: { type: Boolean, default: false },
})

const emit = defineEmits(['update:modelValue', 'save'])

const { t } = useI18n()

/** 与后端 extraction.ALLOWED_KEYS 保持一致(受控语义键)。 */
const KEY_OPTIONS = [
  'attraction.interests',
  'food.likes',
  'food.avoids',
  'budget.daily_cny',
  'pace.style',
  'transport.preference',
  'trip.habit',
]

const LIST_KEYS = ['attraction.interests', 'food.likes', 'food.avoids']
const PACE_OPTIONS = ['relaxed', 'balanced', 'packed']

const draftKey = ref(KEY_OPTIONS[0])
const draftText = ref('')
const draftAmount = ref(300)
const errorText = ref('')

const isEdit = computed(() => Boolean(props.item?.id))
const isBudgetKey = computed(() => draftKey.value === 'budget.daily_cny')
const isPaceKey = computed(() => draftKey.value === 'pace.style')
const isListKey = computed(() => LIST_KEYS.includes(draftKey.value))

/** 每次打开:按 item 回填,或回到默认空表单。 */
watch(
  () => props.modelValue,
  (visible) => {
    if (!visible) {
      return
    }

    errorText.value = ''

    if (isEdit.value) {
      draftKey.value = props.item.key
      const value = props.item.value

      if (props.item.key === 'budget.daily_cny' && value && typeof value === 'object') {
        draftAmount.value = Number(value.amount) || 300
        draftText.value = ''
      } else if (props.item.key === 'pace.style') {
        draftText.value = typeof value === 'string' ? value : 'relaxed'
      } else {
        draftText.value = Array.isArray(value) ? value.join('、') : String(value ?? '')
      }
      return
    }

    draftKey.value = KEY_OPTIONS[0]
    draftText.value = ''
    draftAmount.value = 300
  },
  { immediate: true },
)

/** 列表类的值允许用中英文逗号/顿号分隔,统一拆成数组。 */
function parseList(text) {
  return String(text ?? '')
    .split(/[,、,]/)
    .map((part) => part.trim())
    .filter(Boolean)
    .slice(0, 12)
}

function handleSave() {
  errorText.value = ''

  let value
  if (isBudgetKey.value) {
    if (!Number.isInteger(draftAmount.value) || draftAmount.value < 10) {
      errorText.value = t('memory.error_budget')
      return
    }
    value = { amount: draftAmount.value, currency: 'CNY', period: 'day' }
  } else if (isPaceKey.value) {
    value = draftText.value
  } else if (isListKey.value) {
    const list = parseList(draftText.value)
    if (!list.length) {
      errorText.value = t('memory.error_empty')
      return
    }
    value = list
  } else {
    const text = String(draftText.value ?? '').trim()
    if (!text) {
      errorText.value = t('memory.error_empty')
      return
    }
    value = text
  }

  emit('save', { itemId: props.item?.id ?? null, key: draftKey.value, value })
}

function handleClose() {
  if (props.isSaving) {
    return
  }
  emit('update:modelValue', false)
}
</script>

<style scoped>
.tm-memory-edit {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.tm-memory-field {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.tm-memory-field-label {
  font-size: 13px;
  font-weight: 600;
  color: var(--tm-ink);
}

.tm-memory-field-hint {
  font-size: 12px;
  color: var(--tm-muted);
}

.tm-memory-key-select,
.tm-memory-value-select {
  width: 100%;
}

.tm-memory-error {
  margin: 0;
  font-size: 12.5px;
  color: #c45656;
}
</style>
