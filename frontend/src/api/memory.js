import { http } from './http'

/**
 * 记忆 / 画像接口(任务书 §5.4)。
 *
 * 所有接口都靠 HttpOnly Cookie 认证,**前端不持有也不传 user_id**;
 * 越权访问别人的条目/来源时后端统一返回 404。
 */

/** 读取两个授权开关 + revision。 */
export function getMemorySettings() {
  return http.get('/memory/settings').then((response) => response.data)
}

/** 更新授权:只传需要改的字段。 */
export function patchMemorySettings(payload) {
  return http.patch('/memory/settings', payload).then((response) => response.data)
}

/** 读取当前画像(派生摘要 + 结构化数据 + 版本)。 */
export function getMemoryProfile() {
  return http.get('/memory/profile').then((response) => response.data)
}

/** 分页读取记忆条目(status 可为 active / pending / suppressed)。 */
export function listMemoryItems(params = {}) {
  return http.get('/memory/items', { params }).then((response) => response.data)
}

/** 手工新增(或显式恢复)一条记忆;直接生效,优先级高于推断。 */
export function createMemoryItem(key, value) {
  return http.post('/memory/items', { key, value }).then((response) => response.data)
}

/** 修改条目内容(会升级为 manual)。 */
export function updateMemoryItem(itemId, value) {
  return http
    .patch(`/memory/items/${encodeURIComponent(String(itemId ?? ''))}`, { value })
    .then((response) => response.data)
}

/** 确认一条 pending 记忆,使其进入画像。 */
export function confirmMemoryItem(itemId) {
  return http
    .post(`/memory/items/${encodeURIComponent(String(itemId ?? ''))}/confirm`)
    .then((response) => response.data)
}

/** 删除(抑制)一条记忆:清空内容、删来源、来源消息加入排除。 */
export function deleteMemoryItem(itemId) {
  return http
    .delete(`/memory/items/${encodeURIComponent(String(itemId ?? ''))}`)
    .then((response) => response.data)
}

/** 列出可管理的历史来源(仅自己的 user 消息)。 */
export function listMemoryHistorySources(params = {}) {
  return http.get('/memory/history-sources', { params }).then((response) => response.data)
}

/** 排除一条历史来源:不再参与跨会话检索与再抽取。 */
export function excludeMemoryHistorySource(messageId) {
  return http
    .delete(`/memory/history-sources/${encodeURIComponent(String(messageId ?? ''))}`)
    .then((response) => response.data)
}

/** 清除全部历史推断(显式偏好保留)。 */
export function clearLearnedMemory() {
  return http.post('/memory/clear-learned').then((response) => response.data)
}

/** 停止共享既有历史(原始聊天保留)。 */
export function clearHistoryMemory() {
  return http.post('/memory/clear-history').then((response) => response.data)
}
