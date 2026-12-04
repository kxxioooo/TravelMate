import { http } from './http'

/**
 * Conversation 相关接口(§15)。
 *
 * 所有接口都由后端按当前登录用户过滤(§16.1),前端不持有 user_id,
 * 也不允许任何"跨用户取会话"的调用方式。
 */

/** §15.1 当前用户全部会话,后端已按 updated_at DESC 排序。 */
export function listConversations() {
  return http.get('/conversations').then((response) => response.data)
}

/**
 * §15.2 新建会话。
 *
 * cities 允许为空数组 —— 零城市会话做通用旅行咨询(§4)。
 * memoryConsent 是创建时一次性授权快照,缺省 false。
 */
export function createConversation(cities = [], memoryConsent = {}) {
  return http
    .post('/conversations', {
      cities: Array.isArray(cities) ? cities : [],
      history_sharing_enabled: Boolean(memoryConsent.history_sharing_enabled),
      profile_learning_enabled: Boolean(memoryConsent.profile_learning_enabled),
    })
    .then((response) => response.data)
}

/** §15.3 会话详情;不属于当前用户时后端统一 404。 */
export function getConversation(id) {
  return http
    .get(`/conversations/${encodeURIComponent(String(id ?? ''))}`)
    .then((response) => response.data)
}

/** §15.4 整组替换当前会话的绑定城市。 */
export function updateConversationCities(id, cities = []) {
  return http
    .put(`/conversations/${encodeURIComponent(String(id ?? ''))}/cities`, {
      cities: Array.isArray(cities) ? cities : [],
    })
    .then((response) => response.data)
}
