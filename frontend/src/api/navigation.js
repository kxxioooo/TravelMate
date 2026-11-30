import { getCurrentLocale } from '../i18n'
import { http } from './http'

/**
 * 导航与路线规划接口(任务书《高德地图导航与路线规划》§6.1)。
 *
 * 高德 Web 服务 Key 只在后端,前端这里永远不接触 Key;
 * 所有请求都复用 `http.js` 的 Cookie 认证与统一错误处理。
 */

/** 关键词 + 城市 → 真实 POI 候选(后端不替用户选)。 */
export function searchNavigationPlaces(query, city, limit = 5) {
  return http
    .get('/navigation/places', {
      params: { query, city, limit, locale: getCurrentLocale() },
    })
    .then((response) => response.data)
}

/** 按真实 POI ID 取位置(景点"导航"按钮用)。 */
export function getNavigationPlace(poiId) {
  return http
    .get(`/navigation/places/${encodeURIComponent(String(poiId ?? ''))}`)
    .then((response) => response.data)
}

/** 浏览器定位(GCJ-02)→ 名称 / citycode / adcode。 */
export function reverseNavigationPoint(lng, lat) {
  return http
    .get('/navigation/reverse', { params: { lng, lat } })
    .then((response) => response.data)
}

/**
 * 已确认的起终点 → 真实路线。
 *
 * 后端要串行调用高德两次以上,给 30 秒超时(默认 15 秒会被误判为网络失败)。
 */
export function createNavigationRoute(payload) {
  return http
    .post('/navigation/route', payload, { timeout: 30000 })
    .then((response) => response.data)
}
