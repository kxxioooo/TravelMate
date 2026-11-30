<template>
  <!--
    任务书《高德地图导航与路线规划》§6.3:JS API 2.0 地图、标记、真实路线绘制。
    安全要点:
    - 只用**单独的 Web端(JS API)Key**,不用后端 Web 服务 Key;
    - 生产环境通过 `VITE_AMAP_JS_SERVICE_HOST` 走官方安全代理,
      **不得**把安全密钥打进浏览器;本地开发可用 `VITE_AMAP_JS_SECURITY_CODE`;
    - 没有 Key / 加载失败 / 无路线时,显示明确提示,绝不画"两点直线"冒充路线。
  -->
  <div class="tm-amap">
    <div ref="containerRef" class="tm-amap-canvas" :class="{ 'tm-amap-canvas--empty': !ready }"></div>

    <p v-if="statusText" class="tm-amap-status" :class="`tm-amap-status--${statusKind}`">
      {{ statusText }}
    </p>
  </div>
</template>

<script setup>
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import AMapLoader from '@amap/amap-jsapi-loader'
import { useI18n } from 'vue-i18n'

const props = defineProps({
  //: { lng, lat } 或 null
  origin: { type: Object, default: null },
  destination: { type: Object, default: null },
  //: 真实路线折线 [{lng, lat}];空数组表示没有可画的路线
  polyline: { type: Array, default: () => [] },
  //: 起点/终点的中文名(标记 tooltip)
  originName: { type: String, default: '' },
  destinationName: { type: String, default: '' },
})

const emit = defineEmits(['ready', 'error'])

const { t } = useI18n()
const containerRef = ref(null)

const ready = ref(false)
const loading = ref(false)
const errorKey = ref('')
const hasKey = computed(() => Boolean(import.meta.env.VITE_AMAP_JS_KEY))

let map = null
let AMap = null
let markers = []
let polylineOverlay = null

const statusKind = computed(() => {
  if (!hasKey.value) return 'warn'
  if (errorKey.value) return 'warn'
  if (loading.value) return 'info'
  return 'info'
})

const statusText = computed(() => {
  if (!hasKey.value) return t('navigation.map_no_key')
  if (errorKey.value) return t('navigation.map_load_failed')
  if (loading.value) return t('navigation.map_loading')
  if (ready.value && !props.polyline.length) return t('navigation.map_no_route')
  return ''
})

/** 先注入安全配置,再 load —— 顺序错了高德会直接报错。 */
function configureSecurity() {
  const serviceHost = import.meta.env.VITE_AMAP_JS_SERVICE_HOST
  const securityCode = import.meta.env.VITE_AMAP_JS_SECURITY_CODE

  if (serviceHost) {
    window._AMapSecurityConfig = { serviceHost }
    return
  }
  if (securityCode) {
    // 仅限本地开发:生产构建必须用 serviceHost,不能把安全密钥发到浏览器
    window._AMapSecurityConfig = { securityJsCode: securityCode }
  }
}

async function initMap() {
  if (!hasKey.value || !containerRef.value) return
  // 防御:重复初始化时必须先销毁旧实例,否则两个 Map 抢同一个容器、视野 API 会失效
  if (map) {
    try {
      map.destroy()
    } catch {
      // 忽略销毁失败
    }
    map = null
  }
  loading.value = true
  errorKey.value = ''

  try {
    configureSecurity()
    AMap = await AMapLoader.load({
      key: import.meta.env.VITE_AMAP_JS_KEY,
      version: '2.0',
      plugins: ['AMap.Scale', 'AMap.ToolBar'],
    })

    map = new AMap.Map(containerRef.value, {
      zoom: 12,
      resizeEnable: true,
      viewMode: '2D',
    })
    map.addControl(new AMap.Scale())
    map.addControl(new AMap.ToolBar({ position: 'RB' }))

    ready.value = true
    // 调试钩子:供 e2e 断言"地图上真的有 marker / 路线",不影响业务逻辑
    window.__tmAmapDebug = {
      // 供 e2e 直接操作实例定位问题(仅调试用)
      get map() {
        return map
      },
      get AMap() {
        return AMap
      },
      get overlays() {
        const lines = map ? map.getAllOverlays('polyline') : []
        const first = lines[0]
        const path = first?.getPath?.() || []
        const center = map ? map.getCenter() : null
        return {
          markers: map ? map.getAllOverlays('marker').length : 0,
          polylines: lines.length,
          pathPoints: path.length,
          firstPoint: path[0] ? `${path[0].lng},${path[0].lat}` : '',
          zoom: map ? map.getZoom() : 0,
          center: center ? `${center.lng},${center.lat}` : '',
        }
      },
    }
    emit('ready')
    draw()
  } catch (error) {
    errorKey.value = 'load'
    emit('error', error)
  } finally {
    loading.value = false
  }
}

function clearOverlays() {
  if (!map) return
  markers.forEach((marker) => map.remove(marker))
  markers = []
  if (polylineOverlay) {
    map.remove(polylineOverlay)
    polylineOverlay = null
  }
}

/** 先把两个端点摆上,再按真实折线画线。 */
function draw() {
  if (!map || !AMap || !ready.value) return
  clearOverlays()

  const points = []
  if (props.origin) points.push(props.origin)
  if (props.destination) points.push(props.destination)

  points.forEach((point, index) => {
    const isOrigin = index === 0 && props.origin
    const marker = new AMap.Marker({
      position: [point.lng, point.lat],
      title: isOrigin ? props.originName : props.destinationName,
    })
    map.add(marker)
    markers.push(marker)
  })

  // 只有真实折线(≥2 个点)才画;1 个点或空数组不画,避免"直线冒充路线"
  if (props.polyline.length >= 2) {
    polylineOverlay = new AMap.Polyline({
      path: props.polyline.map((point) => [point.lng, point.lat]),
      strokeColor: '#1e6fd9',
      strokeWeight: 6,
      strokeOpacity: 0.85,
      lineJoin: 'round',
      showDir: true,
      zIndex: 120,
    })
    map.add(polylineOverlay)
  }

  fitToContent()
}

/**
 * 把视野对准真实内容。
 *
 * 两个坑都踩过,必须同时避开:
 * 1. `map.setFitView(overlays)` 在图层刚 `add()`、地图还没渲染完时会静默失效;
 * 2. AMap 的 setCenter/setBounds/setZoomAndCenter **默认是动画模式**,
 *    连续调用会互相打断 —— 实测每次只挪动 0.01°,地图一直"爬"却到不了目标。
 *    必须显式传 `immediately = true`。
 */
function fitToContent() {
  if (!map || !AMap) return

  const points =
    props.polyline.length >= 2
      ? props.polyline
      : [props.origin, props.destination].filter(Boolean)
  if (!points.length) return

  if (points.length === 1) {
    map.setZoomAndCenter(15, [points[0].lng, points[0].lat], true)
    return
  }

  try {
    const lngs = points.map((point) => point.lng)
    const lats = points.map((point) => point.lat)
    const bounds = new AMap.Bounds(
      [Math.min(...lngs), Math.min(...lats)],
      [Math.max(...lngs), Math.max(...lats)],
    )
    // 第二个参数 immediately=true:立即设置,不做动画
    map.setBounds(bounds, true, [70, 70, 70, 70])
  } catch (error) {
    console.warn('[tm-nav] setBounds failed', error)
  }
}

onMounted(initMap)
onBeforeUnmount(() => {
  clearOverlays()
  if (map) {
    map.destroy()
    map = null
  }
})

watch(
  () => [props.origin, props.destination, props.polyline],
  () => draw(),
  { deep: true },
)
</script>

<style scoped>
.tm-amap {
  position: relative;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.tm-amap-canvas {
  /* 必须给明确高度:AMap 依赖容器高度决定 canvas 尺寸,只靠 flex 会得到 0x0 */
  height: 420px;
  overflow: hidden;
  background: repeating-linear-gradient(
    45deg,
    #f4f6fa,
    #f4f6fa 10px,
    #eef1f6 10px,
    #eef1f6 20px
  );
  border: 1px solid var(--tm-border);
  border-radius: var(--tm-radius);
}

.tm-amap-canvas--empty {
  display: flex;
  align-items: center;
  justify-content: center;
}

.tm-amap-status {
  margin: 0;
  font-size: 12px;
  line-height: 1.5;
}

.tm-amap-status--info {
  color: var(--tm-muted);
}

.tm-amap-status--warn {
  color: #b25e09;
}
</style>
