<template>
  <!--
    任务书《高德地图导航与路线规划》§6.2:两种入口共用的地图页面。
    - 从景点卡片/详情进来:带 `destination_poi` / 坐标,后端校验后定位;
    - 从 AI 对话进来:带 origin/destination 坐标和 mode;
    - 也允许手动搜索并确认起终点、在授权后使用当前定位。
    路线失败、地点歧义、定位失败时都不显示任何假距离/假耗时/假折线。
  -->
  <section class="tm-nav">
    <header class="tm-nav-head">
      <h1 class="tm-nav-title">{{ t('navigation.title') }}</h1>
      <p class="tm-nav-subtitle">{{ t('navigation.subtitle') }}</p>
    </header>

    <!-- 方式切换 -->
    <div class="tm-nav-modes" role="group" :aria-label="t('navigation.mode')">
      <button
        v-for="mode in MODES"
        :key="mode"
        type="button"
        class="tm-nav-mode"
        :class="{ 'tm-nav-mode--active': activeMode === mode }"
        @click="setMode(mode)"
      >
        {{ t(`navigation.modes.${mode}`) }}
      </button>
    </div>

    <!-- 起点 / 终点 -->
    <div class="tm-nav-places">
      <div v-for="side in SIDES" :key="side" class="tm-nav-place">
        <span class="tm-nav-place-label">{{ t(`navigation.${side}`) }}</span>
        <div class="tm-nav-place-body">
          <p class="tm-nav-place-name">
            {{ selected[side]?.name || t('navigation.not_selected') }}
            <span v-if="selected[side]?.address" class="tm-nav-place-addr">
              {{ selected[side].address }}
            </span>
          </p>

          <div class="tm-nav-place-actions">
            <input
              v-model="query[side]"
              class="tm-nav-input"
              type="text"
              :placeholder="t('navigation.search_placeholder')"
              @keyup.enter="search(side)"
            />
            <button type="button" class="tm-nav-btn" :disabled="busy.search" @click="search(side)">
              {{ t('navigation.search') }}
            </button>
            <button
              v-if="side === 'origin'"
              type="button"
              class="tm-nav-btn tm-nav-btn--ghost"
              :disabled="busy.locate"
              @click="useMyLocation"
            >
              {{ t('navigation.use_my_location') }}
            </button>
          </div>

          <ul v-if="candidates[side].length" class="tm-nav-candidates">
            <li v-for="place in candidates[side]" :key="place.poi_id || place.name">
              <button type="button" class="tm-nav-candidate" @click="choose(side, place)">
                <span class="tm-nav-candidate-name">{{ place.name }}</span>
                <span v-if="place.address" class="tm-nav-candidate-addr">{{ place.address }}</span>
              </button>
            </li>
          </ul>
        </div>
      </div>
    </div>

    <p v-if="errorText" class="tm-nav-error">{{ errorText }}</p>

    <button
      type="button"
      class="tm-nav-go"
      :disabled="busy.route || !canPlan"
      @click="planRoute"
    >
      {{ busy.route ? t('navigation.planning') : t('navigation.plan') }}
    </button>

    <!-- 地图放在固定位置:若让它夹在 v-if 兄弟节点之间,Vue 重排会让 AMap 挂到脱离文档的容器上,视野 API 随之失效 -->
    <AMapCanvas
      :origin="selected.origin?.location || null"
      :destination="selected.destination?.location || null"
      :origin-name="selected.origin?.name || ''"
      :destination-name="selected.destination?.name || ''"
      :polyline="polyline"
    />

    <!-- 结果:先给数字,再给地图,最后给分段步骤(步骤可滚动,避免把地图挤出屏幕) -->
    <div v-show="routeResult" class="tm-nav-summary">
      <div class="tm-nav-metrics">
        <div class="tm-nav-metric">
          <span class="tm-nav-metric-label">{{ t('navigation.distance') }}</span>
          <span class="tm-nav-metric-value">{{ formatDistance(routeResult?.options?.[0]?.distance_m) }}</span>
        </div>
        <div class="tm-nav-metric">
          <span class="tm-nav-metric-label">{{ t('navigation.duration') }}</span>
          <span class="tm-nav-metric-value">{{ formatDuration(routeResult?.options?.[0]?.duration_s) }}</span>
        </div>
        <div class="tm-nav-metric">
          <span class="tm-nav-metric-label">{{ t('navigation.options') }}</span>
          <span class="tm-nav-metric-value">{{ routeResult?.options?.length ?? 0 }}</span>
        </div>
      </div>
      <p v-if="routeResult?.note" class="tm-nav-note">{{ routeResult.note }}</p>
      <a
        v-if="routeResult?.amap_uri"
        class="tm-nav-external"
        :href="routeResult?.amap_uri"
        target="_blank"
        rel="noopener noreferrer"
      >
        {{ t('navigation.open_in_amap') }}
      </a>
    </div>


    <div v-show="routeResult" class="tm-nav-steps-box">
      <p class="tm-nav-steps-title">{{ t('navigation.steps') }}</p>
      <ol class="tm-nav-steps">
        <li v-for="(step, index) in steps" :key="index">
          <span class="tm-nav-step-text">{{ step.instruction || '—' }}</span>
          <span class="tm-nav-step-meta">
            {{ formatDistance(step.distance_m) }}
            <template v-if="step.transit_line"> · {{ step.transit_line }}</template>
          </span>
        </li>
      </ol>
    </div>

  </section>
</template>

<script setup>
import { computed, onMounted, reactive, ref } from 'vue'
import { useRoute } from 'vue-router'
import { useI18n } from 'vue-i18n'

import {
  createNavigationRoute,
  getNavigationPlace,
  reverseNavigationPoint,
  searchNavigationPlaces,
} from '../api/navigation'
import AMapCanvas from '../components/navigation/AMapCanvas.vue'

const MODES = ['walking', 'driving', 'transit']
const SIDES = ['origin', 'destination']

const { t } = useI18n()
const currentRoute = useRoute()

const activeMode = ref('walking')
const query = reactive({ origin: '', destination: '' })
const candidates = reactive({ origin: [], destination: [] })
const selected = reactive({ origin: null, destination: null })
const busy = reactive({ search: false, route: false, locate: false })
const errorText = ref('')
const routeResult = ref(null)

const canPlan = computed(() => Boolean(selected.origin?.location && selected.destination?.location))

/** 只画真实折线:公交的折线分散在各段,这里把段拼起来仅用于地图绘制。 */
const polyline = computed(() => {
  const options = routeResult.value?.options
  if (!options?.length) return []
  const primary = options[0]
  if (primary.polyline?.length) return primary.polyline

  const merged = []
  for (const step of primary.steps || []) {
    for (const point of step.polyline || []) merged.push(point)
  }
  return merged
})

const steps = computed(() => routeResult.value?.options?.[0]?.steps || [])

function formatDistance(meters) {
  if (meters === null || meters === undefined) return '—'
  return meters >= 1000 ? `${(meters / 1000).toFixed(1)} km` : `${meters} m`
}

function formatDuration(seconds) {
  if (seconds === null || seconds === undefined) return '—'
  const minutes = Math.round(seconds / 60)
  if (minutes < 60) return `${minutes} ${t('navigation.minutes')}`
  return `${Math.floor(minutes / 60)} ${t('navigation.hours')} ${minutes % 60} ${t('navigation.minutes')}`
}

function errorMessage(error, fallbackKey) {
  return error?.response?.data?.detail || t(fallbackKey)
}

async function search(side) {
  const text = (query[side] || '').trim()
  if (!text) return
  const city = resolveCity()
  if (!city) {
    errorText.value = t('navigation.city_required')
    return
  }
  busy.search = true
  errorText.value = ''
  try {
    const data = await searchNavigationPlaces(text, city)
    candidates[side] = data.candidates || []
    if (!candidates[side].length) errorText.value = t('navigation.no_candidate')
  } catch (error) {
    candidates[side] = []
    errorText.value = errorMessage(error, 'navigation.search_failed')
  } finally {
    busy.search = false
  }
}

function choose(side, place) {
  selected[side] = place
  candidates[side] = []
  query[side] = place.name
  routeResult.value = null
  errorText.value = ''
}

async function useMyLocation() {
  if (!navigator.geolocation) {
    errorText.value = t('navigation.locate_unsupported')
    return
  }
  busy.locate = true
  errorText.value = ''
  try {
    const position = await new Promise((resolve, reject) => {
      navigator.geolocation.getCurrentPosition(resolve, reject, {
        enableHighAccuracy: true,
        timeout: 10000,
      })
    })
    // 浏览器给的是 WGS84,高德要 GCJ-02:这里用后端逆地理 + 坐标纠偏接口拿回真实点
    const data = await reverseNavigationPoint(
      position.coords.longitude,
      position.coords.latitude,
    )
    selected.origin = {
      name: data.name || t('navigation.my_location'),
      location: data.location,
      citycode: data.citycode,
      adcode: data.adcode,
      address: data.address,
    }
    query.origin = selected.origin.name
    routeResult.value = null
  } catch (error) {
    errorText.value = error?.response
      ? errorMessage(error, 'navigation.locate_failed')
      : t('navigation.locate_failed')
  } finally {
    busy.locate = false
  }
}

function setMode(mode) {
  activeMode.value = mode
  routeResult.value = null
}

async function planRoute() {
  if (!canPlan.value) return
  busy.route = true
  errorText.value = ''
  try {
    routeResult.value = await createNavigationRoute({
      mode: activeMode.value,
      origin: selected.origin,
      destination: selected.destination,
    })
  } catch (error) {
    routeResult.value = null
    errorText.value = errorMessage(error, 'navigation.route_failed')
  } finally {
    busy.route = false
  }
}

/**
 * 城市解析顺序:URL 参数 > 已选地点自带的城市名(POI 的 cityname)。
 * 后端 `/navigation/places` 要求 city 必填,空字符串会被 422 拒掉,
 * 所以拿不到城市时不要发请求,直接提示用户。
 */
function resolveCity() {
  const fromQuery = currentRoute.query.city ? String(currentRoute.query.city) : ''
  if (fromQuery) return fromQuery
  return (
    selected.destination?.city ||
    selected.origin?.city ||
    selected.destination?.cityname ||
    selected.origin?.cityname ||
    ''
  )
}

/** 从 URL 预填起终点(景点入口 / AI 对话入口都走这里)。 */
async function hydrateFromQuery() {
  const params = currentRoute.query
  const mode = String(params.mode || 'walking')
  if (MODES.includes(mode)) activeMode.value = mode

  if (params.origin_lng && params.origin_lat) {
    selected.origin = {
      name: String(params.origin_name || t('navigation.origin')),
      location: {
        lng: Number(params.origin_lng),
        lat: Number(params.origin_lat),
      },
    }
    query.origin = selected.origin.name
  }

  if (params.destination_lng && params.destination_lat) {
    selected.destination = {
      name: String(params.destination_name || t('navigation.destination')),
      location: {
        lng: Number(params.destination_lng),
        lat: Number(params.destination_lat),
      },
    }
    query.destination = selected.destination.name
  } else if (params.destination_poi) {
    // 景点入口:用真实 POI ID 让后端取位置,不用前端猜坐标
    try {
      const place = await getNavigationPlace(String(params.destination_poi))
      selected.destination = place
      query.destination = place.name
    } catch (error) {
      errorText.value = errorMessage(error, 'navigation.place_failed')
    }
  }

  if (params.auto === '1' && canPlan.value) {
    await planRoute()
  }
}

onMounted(hydrateFromQuery)
</script>

<style scoped>
.tm-nav {
  display: flex;
  flex-direction: column;
  gap: 16px;
  padding: 20px;
  color: var(--tm-ink);
}

.tm-nav-head {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.tm-nav-title {
  margin: 0;
  font-size: 20px;
  font-weight: 650;
}

.tm-nav-subtitle {
  margin: 0;
  font-size: 13px;
  color: var(--tm-muted);
}

.tm-nav-modes {
  display: flex;
  gap: 8px;
}

.tm-nav-mode {
  padding: 7px 16px;
  font: inherit;
  font-size: 13px;
  color: var(--tm-ink);
  cursor: pointer;
  background: var(--tm-surface);
  border: 1px solid var(--tm-border);
  border-radius: 999px;
}

.tm-nav-mode--active {
  color: #fff;
  background: var(--tm-primary);
  border-color: var(--tm-primary);
}

.tm-nav-places {
  display: grid;
  gap: 12px;
}

.tm-nav-place {
  display: grid;
  grid-template-columns: 64px 1fr;
  gap: 10px;
  align-items: start;
}

.tm-nav-place-label {
  padding-top: 7px;
  font-size: 13px;
  color: var(--tm-muted);
}

.tm-nav-place-body {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.tm-nav-place-name {
  margin: 0;
  font-size: 14px;
  font-weight: 600;
}

.tm-nav-place-addr {
  margin-left: 6px;
  font-size: 12px;
  font-weight: 400;
  color: var(--tm-muted);
}

.tm-nav-place-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.tm-nav-input {
  flex: 1;
  min-width: 160px;
  padding: 7px 10px;
  font: inherit;
  font-size: 13px;
  border: 1px solid var(--tm-border);
  border-radius: var(--tm-radius);
}

.tm-nav-btn {
  padding: 7px 12px;
  font: inherit;
  font-size: 13px;
  color: #fff;
  cursor: pointer;
  background: var(--tm-primary);
  border: 1px solid var(--tm-primary);
  border-radius: var(--tm-radius);
}

.tm-nav-btn--ghost {
  color: var(--tm-primary);
  background: transparent;
}

.tm-nav-btn:disabled,
.tm-nav-go:disabled {
  cursor: not-allowed;
  opacity: 0.55;
}

.tm-nav-candidates {
  padding: 0;
  margin: 0;
  list-style: none;
  border: 1px solid var(--tm-border);
  border-radius: var(--tm-radius);
}

.tm-nav-candidates li + li {
  border-top: 1px solid var(--tm-border);
}

.tm-nav-candidate {
  display: flex;
  flex-direction: column;
  gap: 2px;
  width: 100%;
  padding: 8px 10px;
  font: inherit;
  text-align: left;
  cursor: pointer;
  background: var(--tm-surface);
  border: 0;
}

.tm-nav-candidate:hover {
  background: color-mix(in srgb, var(--tm-primary) 8%, transparent);
}

.tm-nav-candidate-name {
  font-size: 13px;
}

.tm-nav-candidate-addr {
  font-size: 12px;
  color: var(--tm-muted);
}

.tm-nav-error {
  padding: 8px 10px;
  margin: 0;
  font-size: 13px;
  color: #a33;
  background: #fdf1f1;
  border: 1px solid #f3c9c9;
  border-radius: var(--tm-radius);
}

.tm-nav-go {
  align-self: flex-start;
  padding: 9px 20px;
  font: inherit;
  font-size: 14px;
  color: #fff;
  cursor: pointer;
  background: var(--tm-primary);
  border: 0;
  border-radius: var(--tm-radius);
}

.tm-nav-summary {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 14px;
  background: var(--tm-surface);
  border: 1px solid var(--tm-border);
  border-radius: var(--tm-radius);
}

.tm-nav-steps-box {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 14px;
  background: var(--tm-surface);
  border: 1px solid var(--tm-border);
  border-radius: var(--tm-radius);
}

.tm-nav-steps-title {
  margin: 0;
  font-size: 13px;
  font-weight: 600;
}

.tm-nav-steps {
  max-height: 240px;
  overflow-y: auto;
}

.tm-nav-metrics {
  display: flex;
  gap: 24px;
}

.tm-nav-metric {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.tm-nav-metric-label {
  font-size: 12px;
  color: var(--tm-muted);
}

.tm-nav-metric-value {
  font-size: 16px;
  font-weight: 650;
}

.tm-nav-note {
  margin: 0;
  font-size: 12px;
  color: var(--tm-muted);
}

.tm-nav-steps {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding-left: 18px;
  margin: 0;
  font-size: 13px;
}

.tm-nav-step-meta {
  margin-left: 6px;
  font-size: 12px;
  color: var(--tm-muted);
}

.tm-nav-external {
  align-self: flex-start;
  font-size: 13px;
  color: var(--tm-primary);
}
</style>
