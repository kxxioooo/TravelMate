import { ElMessage } from 'element-plus'
import { defineStore } from 'pinia'

import {
  clearHistoryMemory,
  clearLearnedMemory,
  confirmMemoryItem,
  createMemoryItem,
  deleteMemoryItem,
  excludeMemoryHistorySource,
  getMemoryProfile,
  getMemorySettings,
  listMemoryHistorySources,
  listMemoryItems,
  patchMemorySettings,
  updateMemoryItem,
} from '../api/memory'
import { toErrorInfo } from '../api/http'
import { formatLocalizedError } from '../utils/i18nDisplay'

/**
 * 记忆 / 画像状态中心(任务书 §5.4 前端部分)。
 *
 * 三条硬约束:
 * 1. **服务端确认才提交状态** —— 不做乐观更新,避免界面显示后端并不认可的内容;
 * 2. 账号切换 / 退出登录必须 `resetMemory()`,绝不留上一个账号的画像;
 * 3. 异步迟到响应按"请求序号"丢弃,防止旧账号/旧面板的数据覆盖当前状态。
 */
function resolveErrorMessage(error, fallbackKey) {
  return formatLocalizedError(toErrorInfo(error), { fallbackKey })
}

export const useMemoryStore = defineStore('memory', {
  state: () => ({
    settings: {
      history_enabled: false,
      profile_learning_enabled: false,
      revision: 0,
    },
    profile: {
      summary: '',
      profile_json: {},
      version: 0,
      updated_at: null,
    },
    items: [],
    sources: [],
    isLoading: false,
    isSaving: false,
    error: null,
    /** 请求序号:只有最新一次加载的结果会被采纳。 */
    requestSeq: 0,
  }),

  getters: {
    activeItems: (state) => state.items.filter((item) => item.status === 'active'),
    pendingItems: (state) => state.items.filter((item) => item.status === 'pending'),
    hasAnyMemory: (state) =>
      Boolean(state.profile.summary) || state.items.some((item) => item.status === 'active'),
  },

  actions: {
    _stale(token) {
      return token !== this.requestSeq
    },

    /** 一次性拉取设置 + 画像 + 条目 + 来源。 */
    async loadMemory() {
      const token = ++this.requestSeq
      this.isLoading = true
      this.error = null

      try {
        const [settings, profile, items, sources] = await Promise.all([
          getMemorySettings(),
          getMemoryProfile(),
          listMemoryItems({ limit: 100 }),
          listMemoryHistorySources({ limit: 50 }),
        ])

        if (this._stale(token)) {
          return false
        }

        this.settings = settings ?? this.settings
        this.profile = profile ?? this.profile
        this.items = Array.isArray(items) ? items : []
        this.sources = Array.isArray(sources) ? sources : []
        return true
      } catch (error) {
        if (this._stale(token)) {
          return false
        }
        this.error = toErrorInfo(error)
        ElMessage.error(resolveErrorMessage(error, 'memory.load_failed'))
        return false
      } finally {
        if (!this._stale(token)) {
          this.isLoading = false
        }
      }
    },

    /** 切换授权开关(服务端返回新 revision 才落地)。 */
    async setConsent(patch) {
      const token = ++this.requestSeq
      this.isSaving = true

      try {
        const settings = await patchMemorySettings(patch)
        if (this._stale(token)) {
          return false
        }
        this.settings = settings ?? this.settings
        // 授权变化会重建画像,这里顺带刷新,避免显示过期摘要
        const profile = await getMemoryProfile()
        if (!this._stale(token) && profile) {
          this.profile = profile
        }
        return true
      } catch (error) {
        if (!this._stale(token)) {
          ElMessage.error(resolveErrorMessage(error, 'memory.save_failed'))
        }
        return false
      } finally {
        if (!this._stale(token)) {
          this.isSaving = false
        }
      }
    },

    /** 新增或修改一条记忆(itemId 为空 = 新增)。 */
    async saveItem({ itemId = null, key, value }) {
      const token = ++this.requestSeq
      this.isSaving = true

      try {
        const item = itemId
          ? await updateMemoryItem(itemId, value)
          : await createMemoryItem(key, value)

        if (this._stale(token) || !item) {
          return false
        }

        this.items = this.items.some((row) => row.id === item.id)
          ? this.items.map((row) => (row.id === item.id ? item : row))
          : [item, ...this.items]

        const profile = await getMemoryProfile()
        if (!this._stale(token) && profile) {
          this.profile = profile
        }
        return true
      } catch (error) {
        if (!this._stale(token)) {
          ElMessage.error(resolveErrorMessage(error, 'memory.save_failed'))
        }
        return false
      } finally {
        if (!this._stale(token)) {
          this.isSaving = false
        }
      }
    },

    /** 确认一条 pending 记忆。 */
    async confirm(itemId) {
      const token = ++this.requestSeq

      try {
        const item = await confirmMemoryItem(itemId)
        if (this._stale(token) || !item) {
          return false
        }
        this.items = this.items.map((row) => (row.id === item.id ? item : row))
        const profile = await getMemoryProfile()
        if (!this._stale(token) && profile) {
          this.profile = profile
        }
        return true
      } catch (error) {
        if (!this._stale(token)) {
          ElMessage.error(resolveErrorMessage(error, 'memory.save_failed'))
        }
        return false
      }
    },

    /** 删除(抑制)一条记忆。 */
    async removeItem(itemId) {
      const token = ++this.requestSeq

      try {
        await deleteMemoryItem(itemId)
        if (this._stale(token)) {
          return false
        }
        this.items = this.items.map((row) =>
          row.id === itemId ? { ...row, status: 'suppressed', value: null, sources: [] } : row,
        )
        const profile = await getMemoryProfile()
        if (!this._stale(token) && profile) {
          this.profile = profile
        }
        return true
      } catch (error) {
        if (!this._stale(token)) {
          ElMessage.error(resolveErrorMessage(error, 'memory.delete_failed'))
        }
        return false
      }
    },

    /** 排除一条历史来源。 */
    async removeSource(messageId) {
      const token = ++this.requestSeq

      try {
        await excludeMemoryHistorySource(messageId)
        if (this._stale(token)) {
          return false
        }
        this.sources = this.sources.map((row) =>
          row.message_id === messageId ? { ...row, excluded: true } : row,
        )
        return true
      } catch (error) {
        if (!this._stale(token)) {
          ElMessage.error(resolveErrorMessage(error, 'memory.delete_failed'))
        }
        return false
      }
    },

    /** 清除全部历史推断(显式偏好保留)。 */
    async clearLearned() {
      return this._runClear(clearLearnedMemory)
    },

    /** 停止共享既有历史(原始聊天保留)。 */
    async clearHistory() {
      return this._runClear(clearHistoryMemory)
    },

    async _runClear(action) {
      const token = ++this.requestSeq
      this.isSaving = true

      try {
        const settings = await action()
        if (this._stale(token)) {
          return false
        }
        if (settings) {
          this.settings = settings
        }
        await this.loadMemory()
        return true
      } catch (error) {
        if (!this._stale(token)) {
          ElMessage.error(resolveErrorMessage(error, 'memory.delete_failed'))
        }
        return false
      } finally {
        if (!this._stale(token)) {
          this.isSaving = false
        }
      }
    },

    /** 退出登录 / 切换账号:完全清空,防止串用户。 */
    resetMemory() {
      this.requestSeq += 1
      this.settings = { history_enabled: false, profile_learning_enabled: false, revision: 0 }
      this.profile = { summary: '', profile_json: {}, version: 0, updated_at: null }
      this.items = []
      this.sources = []
      this.isLoading = false
      this.isSaving = false
      this.error = null
    },
  },
})
