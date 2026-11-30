<template>
  <!--
    任务书《高德地图导航与路线规划》§5.1 / §6.4:
    只识别**服务端追加**的站内链接 `[TravelMateMap](/navigation?...)`。
    其他任何 URL(模型编造的、外部站点)一律不渲染成地图入口。
  -->
  <a
    v-if="link"
    class="tm-nav-chat-link"
    :href="link"
    @click.prevent="openMap"
  >
    <span class="tm-nav-chat-link-icon" aria-hidden="true">📍</span>
    <span>{{ t('navigation.open_map') }}</span>
  </a>
</template>

<script setup>
import { computed } from 'vue'
import { useRouter } from 'vue-router'
import { useI18n } from 'vue-i18n'

/** 服务端约定的链接文案,前后端必须一致(后端 `NAVIGATION_LINK_LABEL`)。 */
const LINK_LABEL = 'TravelMateMap'
const LINK_PATTERN = /\[TravelMateMap\]\((\/navigation\?[^\s)]*)\)/

const props = defineProps({
  //: 助手消息的原始文本(历史消息里也保存了这个标记,刷新后仍能重绘)
  content: { type: String, default: '' },
})

const router = useRouter()
const { t } = useI18n()

/** 只接受同源、且 pathname 恰好是 /navigation 的站内路径。 */
const link = computed(() => {
  const match = LINK_PATTERN.exec(props.content || '')
  if (!match) return ''

  const raw = match[1]
  try {
    const url = new URL(raw, window.location.origin)
    if (url.origin !== window.location.origin) return ''
    if (url.pathname !== '/navigation') return ''
    return `${url.pathname}${url.search}`
  } catch {
    return ''
  }
})

function openMap() {
  if (!link.value) return
  router.push(link.value)
}
</script>

<style scoped>
.tm-nav-chat-link {
  display: inline-flex;
  gap: 6px;
  align-items: center;
  align-self: flex-start;
  padding: 7px 12px;
  margin-top: 2px;
  font-size: 13px;
  color: var(--tm-primary);
  text-decoration: none;
  cursor: pointer;
  background: var(--tm-surface);
  border: 1px solid var(--tm-primary);
  border-radius: var(--tm-radius);
}

.tm-nav-chat-link:hover {
  background: color-mix(in srgb, var(--tm-primary) 8%, transparent);
}

.tm-nav-chat-link-icon {
  font-size: 14px;
  line-height: 1;
}
</style>
