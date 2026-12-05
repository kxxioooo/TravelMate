import { defineStore } from 'pinia'

import { getDocuments } from '../api/documents'
import { getMessages, sendMessageStream } from '../api/chat'
import { toErrorInfo } from '../api/http'
import { getMessageCitations, getRagStatus } from '../api/rag'
import { buildLocalUserMessage, normalizeActivities } from '../utils/chat'

/**
 * 正在请求引用的 message id(模块级,非响应式):
 * 只用来防止同一个 message 并发发多次请求。挂载即触发一次,不会无限重试。
 */
const pendingCitationIds = new Set()

/**
 * 后端一条 message -> 前端稳定结构。
 *
 * 只保留 role / content / created_at,前端不展示任何内部字段(§43)。
 *
 * v0.3.1 关键约束:历史消息的 `content` **原样保存、原样渲染**。
 * 切换语言绝不翻译、不覆盖、不重新生成(规格 §8.2)。
 */
function normalizeMessage(item, fallbackId) {
  if (!item || typeof item !== 'object') {
    return null
  }

  const content = typeof item.content === 'string' ? item.content : ''
  if (!content) {
    return null
  }

  return {
    id: item.id ?? fallbackId,
    role: item.role === 'assistant' ? 'assistant' : 'user',
    content,
    created_at: item.created_at ?? null,
    pending: false,
    failed: false,
  }
}

/**
 * Chat 状态中心(§24)。
 *
 * `messages` 只属于"当前 active Conversation"。每次切换会话都会整体替换,
 * 并且用数组引用做流标记 —— 会话切换后,旧请求的结果会被直接丢弃,
 * 保证 A 的消息永远不会落到 B(§5.2 / §45)。
 */

/** 只接受白名单字段的 artifact;缺 id/filename 的一律丢弃。 */
export function normalizeArtifact(value) {
  if (!value || typeof value !== 'object') return null
  const id = String(value.id || '')
  const filename = String(value.filename || '')
  const docFormat = String(value.format || '')
  if (!id || !filename || !['docx', 'pptx'].includes(docFormat)) return null
  return {
    id,
    job_id: String(value.job_id || ''),
    filename,
    format: docFormat,
    status: String(value.status || ''),
    mime_type: String(value.mime_type || ''),
    size_bytes: Number(value.size_bytes || 0),
    created_at: value.created_at || null,
    expires_at: value.expires_at || null,
    download_url: String(value.download_url || ''),
    // 历史列表接口带 assistant_message_id(允许为空)
    message_id: value.assistant_message_id ?? value.message_id ?? null,
  }
}

export const useChatStore = defineStore('chat', {
  state: () => ({
    messages: [],
    activities: [],
    draftPrompt: '',
    isSending: false,
    error: null,
    /**
     * 流式阶段(任务书 §4.9 / §4.10):
     * idle | sending | thinking | streaming
     */
    streamPhase: 'idle',
    /** 当前流式请求的 AbortController;切换会话/取消时 abort。 */
    streamAbortController: null,
    /**
     * 当前激活会话 ID(任务书 §3.4)。
     *
     * 迟到响应必须同时满足"序号最新"且"会话仍是当前会话"才允许落地,
     * 光靠清空 messages 不足以防止串会话。
     */
    activeConversationId: null,
    /** 请求序号:每次加载/发送自增,只有最新一次请求的结果会被采纳。 */
    requestSeq: 0,
    /**
     * 每条 assistant 消息的引用来源(任务书《RAG》§11.4)。
     *
     * 发送时直接用响应里的 `citations` 填;历史消息没有内嵌引用,
     * 由 MessageList 懒加载一次。切会话时整体清空,防止"上一会话残影"。
     */
    citationsByMessageId: {},
    /**
     * 每条 assistant 消息的文档附件(任务书 v0.3.5 §4.7)。
     * 只存服务端返回的 artifact 元数据,绝不根据回复文本猜文件。
     */
    artifactsByMessageId: {},
    /** RAG 是否启用(只查一次;未启用时完全不去请求引用)。 */
    ragEnabled: false,
    ragStatusLoaded: false,
  }),

  actions: {
    /**
     * §24.1 拉取某个会话的历史消息。
     *
     * 无论成功失败都先把 messages 置空,再替换 —— 绝不在切换会话时
     * 让上一条会话的消息短暂可见。历史 content 不翻译。
     * 任务书 §3.4:再用请求序号 + 会话 ID 双重校验,丢弃迟到响应。
     */
    /**
     * 历史文档:按 assistant_message_id 分组,防止刷新后卡片消失。
     * 带目标会话与请求代次检查,防止旧会话的迟到列表结果串入新状态(任务书 §4.2)。
     */
    async loadConversationDocuments(conversationId, expectedSeq = this.requestSeq) {
      if (!conversationId) return {}
      const list = await getDocuments(conversationId)
      if (this.activeConversationId !== conversationId || this.requestSeq !== expectedSeq) {
        return {}
      }
      const grouped = {}
      for (const raw of Array.isArray(list) ? list : []) {
        const artifact = normalizeArtifact(raw)
        if (!artifact || artifact.status !== 'ready' || !artifact.message_id) continue
        const key = artifact.message_id
        const items = grouped[key] || []
        if (!items.some((item) => item.id === artifact.id)) items.push(artifact)
        grouped[key] = items
      }
      // 只覆盖本次会话,避免清掉别的会话(实际上切会话已清空)
      this.artifactsByMessageId = { ...this.artifactsByMessageId, ...grouped }
      return grouped
    },

    /** 某条消息的附件(空数组表示没有,绝不编造)。 */
    artifactsFor(messageId) {
      return this.artifactsByMessageId?.[messageId] || []
    },

    async loadMessages(conversationId) {
      const token = ++this.requestSeq

      if (conversationId === null || conversationId === undefined || conversationId === '') {
        this.activeConversationId = null
        this.messages = []
        this.activities = []
        this.error = null
        return []
      }

      this.activeConversationId = conversationId
      this.messages = []
      this.activities = []
      // 任务书《RAG》§11.4:切会话必须同时清空引用,防止上一会话的来源残影
      this.citationsByMessageId = {}
      this.artifactsByMessageId = {}
      this.error = null
      this.isSending = false

      try {
        const data = await getMessages(conversationId)

        if (token !== this.requestSeq || this.activeConversationId !== conversationId) {
          return this.messages
        }

        this.messages = (Array.isArray(data) ? data : [])
          .map((item, index) => normalizeMessage(item, `message-${index}`))
          .filter(Boolean)
        // 刷新历史后重建附件卡片(防止刷新丢卡片),带当次代次防竞态
        this.loadConversationDocuments(conversationId, token).catch(() => {})
        return this.messages
      } catch (error) {
        if (token !== this.requestSeq || this.activeConversationId !== conversationId) {
          return this.messages
        }

        this.messages = []
        this.error = toErrorInfo(error)
        return []
      }
    },

    /**
     * §24.2 发送一条用户消息(SSE 流式,任务书 §4.9)。
     *
     * sending → thinking → streaming → idle;最终回答逐段追加到临时 assistant
     * 气泡,`completed` 后用后端正式 assistant message 替换,保证引用/附件可关联。
     * 失败保留用户输入(失败气泡可重试),绝不伪造 assistant 消息。
     */
    async sendUserMessage(conversationId, content) {
      const text = String(content ?? '').trim()
      if (!text || this.isSending) {
        return null
      }

      if (conversationId === null || conversationId === undefined || conversationId === '') {
        this.error = { status: 0, errorCode: '', key: 'chat.no_conversation_error', detail: '' }
        return null
      }

      if (this.activeConversationId !== null && this.activeConversationId !== conversationId) {
        return null
      }

      this.activeConversationId = conversationId
      const token = ++this.requestSeq
      this.error = null
      this.isSending = true
      this.streamPhase = 'sending'

      this.messages = this.messages.filter((message) => !(message.failed && message.content === text))
      const localMessage = buildLocalUserMessage(text)
      this.messages = [...this.messages, localMessage]
      let streamToken = this.messages

      const isStale = () =>
        token !== this.requestSeq ||
        this.activeConversationId !== conversationId ||
        this.messages !== streamToken

      // 本地"正在理解请求"状态,直到收到第一个 delta 才换成正文
      this.activities = [{ type: 'agent', status: 'running', code: 'agent.thinking', params: null, text: '' }]

      const controller = new AbortController()
      this.streamAbortController = controller

      let tempAssistantId = null
      let streamError = null

      const ensureAssistantBubble = () => {
        if (isStale()) return null
        if (!tempAssistantId) {
          tempAssistantId = `assistant-${Date.now()}`
          this.messages = [
            ...this.messages,
            { id: tempAssistantId, role: 'assistant', content: '', created_at: null, pending: true, failed: false },
          ]
          streamToken = this.messages
        }
        return tempAssistantId
      }

      try {
        await sendMessageStream(conversationId, text, {
          signal: controller.signal,
          onAccepted: (data) => {
            if (isStale()) return
            const officialUser =
              normalizeMessage(data?.user_message, localMessage.id) ?? { ...localMessage, pending: false }
            this.messages = this.messages.map((message) =>
              message.id === localMessage.id
                ? { ...officialUser, pending: false, failed: false }
                : message,
            )
            streamToken = this.messages
            this.streamPhase = 'thinking'
          },
          onStatus: (data) => {
            if (isStale()) return
            // 首个 delta 之后已是 streaming,迟到的 status: thinking 不得倒退回去
            if (this.streamPhase === 'streaming') return
            if (data?.phase === 'streaming') {
              this.streamPhase = 'streaming'
            } else if (data?.phase === 'thinking') {
              this.streamPhase = 'thinking'
            }
          },
          onDelta: (chunk) => {
            if (isStale()) return
            const id = ensureAssistantBubble()
            if (!id) return
            this.messages = this.messages.map((message) =>
              message.id === id ? { ...message, content: message.content + chunk } : message,
            )
            streamToken = this.messages
            this.streamPhase = 'streaming'
          },
          onActivity: (activity) => {
            if (isStale() || !activity) return
            // 流式期间只显示"正在执行工具"的占位,不展示参数/密钥
            this.activities = normalizeActivities([activity]).length
              ? normalizeActivities([activity])
              : this.activities
          },
          onArtifact: () => {
            // artifact 在 completed 里统一按 assistant message id 绑定
          },
          onCompleted: (data) => {
            if (isStale()) return
            const official = normalizeMessage(data?.assistant_message, tempAssistantId || `assistant-${Date.now()}`)
            if (tempAssistantId) {
              this.messages = this.messages.map((message) =>
                message.id === tempAssistantId
                  ? { ...(official || message), pending: false, failed: false }
                  : message,
              )
            } else if (official) {
              this.messages = [...this.messages, { ...official, pending: false }]
            }
            streamToken = this.messages

            const assistantId = official?.id ?? tempAssistantId
            if (assistantId) {
              this.citationsByMessageId = {
                ...this.citationsByMessageId,
                [assistantId]: Array.isArray(data?.citations) ? data.citations : [],
              }
              const artifacts = (Array.isArray(data?.artifacts) ? data.artifacts : [])
                .map(normalizeArtifact)
                .filter((artifact) => artifact && artifact.status === 'ready')
                .filter((artifact, index, all) => all.findIndex((item) => item.id === artifact.id) === index)
              if (artifacts.length) {
                this.artifactsByMessageId = {
                  ...this.artifactsByMessageId,
                  [assistantId]: artifacts,
                }
              }
            }
            this.activities = normalizeActivities(data?.activities)
            this.streamPhase = 'idle'
          },
          onError: (data) => {
            streamError = data
          },
        })
      } catch (error) {
        if (isStale()) return null
        this.error =
          error?.status
            ? { status: error.status, errorCode: '', key: '', detail: streamError?.message || error.message }
            : { status: 0, errorCode: '', key: 'error.network', detail: streamError?.message || '' }
        this.messages = this.messages.map((message) =>
          message.id === localMessage.id ? { ...message, pending: false, failed: true } : message,
        )
        // 丢弃半截 assistant 气泡,绝不留下伪造成功回答
        if (tempAssistantId) {
          this.messages = this.messages.filter((message) => message.id !== tempAssistantId)
        }
        streamToken = this.messages
        this.activities = []
        this.streamPhase = 'idle'
        return null
      } finally {
        if (this.streamAbortController === controller) {
          this.streamAbortController = null
        }
        if (!isStale()) {
          this.isSending = false
          if (this.streamPhase !== 'streaming') this.streamPhase = 'idle'
        }
      }
    },

    /** 取消当前流式请求(切换会话/组件卸载时调用,任务书 §4.9)。 */
    cancelActiveStream() {
      if (this.streamAbortController) {
        this.streamAbortController.abort()
        this.streamAbortController = null
      }
      this.isSending = false
      this.streamPhase = 'idle'
    },

    /** §24.3 Recommended Prompt 点击后填入输入框(不发送)。 */
    setDraftPrompt(prompt) {
      this.draftPrompt = String(prompt ?? '')
    },

    /** §24.4 发送后清空草稿。 */
    clearDraftPrompt() {
      this.draftPrompt = ''
    },

    /** §24.5 新建 / 切换 Conversation 时清空当前会话的聊天状态。 */
    clearChatState() {
      // 取消在途流式请求,旧请求的迟到事件绝不落到新会话
      if (this.streamAbortController) {
        this.streamAbortController.abort()
        this.streamAbortController = null
      }
      // 序号自增 = 让所有在途请求立即失效(任务书 §3.4)
      this.requestSeq += 1
      this.artifactsByMessageId = {}
      this.activeConversationId = null
      this.messages = []
      this.activities = []
      // 引用也要清:否则新会话会短暂显示上一个会话的来源
      this.citationsByMessageId = {}
      this.artifactsByMessageId = {}
      this.error = null
      this.isSending = false
      this.streamPhase = 'idle'
    },

    /**
     * 查一次 RAG 是否启用(任务书《RAG》§11.4)。
     *
     * 未启用时返回 false,调用方就完全不去请求引用 —— 避免每个会话
     * 对每条历史消息都打一次必然 404/空结果 的请求。
     */
    async ensureRagStatus() {
      if (this.ragStatusLoaded) {
        return this.ragEnabled
      }
      this.ragStatusLoaded = true
      try {
        const status = await getRagStatus()
        this.ragEnabled = Boolean(status?.enabled)
      } catch {
        this.ragEnabled = false
      }
      return this.ragEnabled
    },

    /**
     * 取某条消息的引用(带缓存)。历史消息没有内嵌 citations 时才需要。
     *
     * 切换会话后不再落地,防止迟到响应把 A 的引用写到 B。
     */
    async ensureCitations(messageId) {
      if (messageId === null || messageId === undefined) {
        return []
      }
      if (Object.prototype.hasOwnProperty.call(this.citationsByMessageId, messageId)) {
        return this.citationsByMessageId[messageId]
      }
      if (!this.ragEnabled || pendingCitationIds.has(messageId)) {
        return []
      }

      const conversationId = this.activeConversationId
      pendingCitationIds.add(messageId)
      try {
        const citations = await getMessageCitations(messageId)
        if (this.activeConversationId === conversationId) {
          this.citationsByMessageId = {
            ...this.citationsByMessageId,
            [messageId]: Array.isArray(citations) ? citations : [],
          }
        }
        return citations
      } catch {
        return []
      } finally {
        pendingCitationIds.delete(messageId)
      }
    },

    /** §24.6 退出登录时完全清空(包括 draft,防止串到下一个账号)。 */
    resetChat() {
      this.clearChatState()
      this.draftPrompt = ''
    },
  },
})
