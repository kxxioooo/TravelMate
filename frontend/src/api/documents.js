import { http } from './http'

/**
 * 文档附件接口(任务书 v0.3.5 §4.7)。
 *
 * 全部复用 `http.js` 的 Cookie 认证;下载走 blob,**不**让浏览器直接访问
 * 未鉴权的静态路径。
 */

/** 某会话下的文档列表(切换会话/刷新历史时用它重建卡片)。 */
export function getDocuments(conversationId) {
  return http
    .get('/documents', { params: { conversation_id: conversationId } })
    .then((response) => response.data)
}

/** 单个文档元数据。 */
export function getDocument(id) {
  return http
    .get(`/documents/${encodeURIComponent(String(id ?? ''))}`)
    .then((response) => response.data)
}

/** 生成任务状态(可选轮询)。 */
export function getJob(id) {
  return http
    .get(`/documents/jobs/${encodeURIComponent(String(id ?? ''))}`)
    .then((response) => response.data)
}

/** 删除文档(仅本人)。 */
export function deleteDocument(id) {
  return http.delete(`/documents/${encodeURIComponent(String(id ?? ''))}`).then((response) => response.data)
}

/**
 * 鉴权下载:拿到 blob 后用临时 `<a download>` 触发,并立刻 revoke。
 *
 * 不用 `window.open('/api/v1/documents/.../download')`:那样错误页会被当成文件下载,
 * 也无法在不支持 Cookie 的场景里给出可读错误。
 */
export async function downloadDocument(id, filenameHint = '') {
  const response = await http.get(
    `/documents/${encodeURIComponent(String(id ?? ''))}/download`,
    { responseType: 'blob' },
  )

  const blob = response.data instanceof Blob ? response.data : new Blob([response.data])
  if (blob.size === 0) {
    throw new Error('empty_document')
  }

  const filename = _filenameFromResponse(response, filenameHint)
  const objectUrl = URL.createObjectURL(blob)
  try {
    const link = document.createElement('a')
    link.href = objectUrl
    link.download = filename
    link.rel = 'noopener'
    document.body.appendChild(link)
    link.click()
    link.remove()
  } finally {
    // 给浏览器一点时间开始下载再释放
    setTimeout(() => URL.revokeObjectURL(objectUrl), 2000)
  }
  return filename
}

/** 从 Content-Disposition 的 filename* 里取真实文件名(RFC 5987)。 */
function _filenameFromResponse(response, fallback) {
  const header = response?.headers?.['content-disposition'] || ''
  const encoded = /filename\*=UTF-8''([^;]+)/i.exec(header)
  if (encoded) {
    try {
      return decodeURIComponent(encoded[1])
    } catch {
      return fallback || 'document'
    }
  }
  const plain = /filename="?([^";]+)"?/i.exec(header)
  return plain?.[1] || fallback || 'document'
}
