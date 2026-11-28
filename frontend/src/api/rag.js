import { http } from './http'

/**
 * RAG 相关接口(任务书《RAG》§11.4)。
 *
 * 为什么常规聊天**不需要**前端再调一次 search:
 * 服务端在处理 POST /messages 时已经自动检索并把证据喂给模型了,
 * 前端只需要拿返回的 `citations` 展示。这里的 search 只给调试/显式触发用。
 */

/** 公开状态:是否启用、索引是否就绪、联网是否真的可用(不含任何密钥)。 */
export async function getRagStatus() {
  const { data } = await http.get('/rag/status')
  return data
}

/**
 * 显式检索(调试页 / 用户主动"查资料")。
 * `options`: { cityName, latest, topK, locale }
 */
export async function searchTravelKnowledge(query, options = {}) {
  const payload = {
    query: String(query ?? '').trim(),
  }

  if (options.cityName) {
    payload.city_name = String(options.cityName)
  }
  if (options.latest !== undefined) {
    payload.latest = Boolean(options.latest)
  }
  if (options.topK !== undefined) {
    payload.top_k = Number(options.topK)
  }
  if (options.locale) {
    payload.locale = String(options.locale)
  }

  const { data } = await http.post('/rag/search', payload)
  return data
}

/**
 * 刷新历史消息时读取某条 assistant 消息保存的引用。
 * 老数据/未检索过的消息返回空数组,前端展示"无来源"而不是伪造。
 */
export async function getMessageCitations(messageId) {
  const { data } = await http.get(`/rag/citations/${messageId}`)
  return Array.isArray(data?.citations) ? data.citations : []
}
