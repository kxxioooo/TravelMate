import { defineStore } from 'pinia'

import { getAssistantSettings, patchAssistantSettings } from '../api/assistantSettings'

/**
 * 聊天框四个开关的状态(任务书 v0.3.5 §6.1 / §6.6)。
 *
 * 分工:
 * - 跨会话历史共享 / 长期画像学习 → 复用**已有** memory store(`setConsent`),这里只读它的值;
 * - 联网搜索 / 多智能体讨论 → 本 store 调 `/assistant/settings`。
 *
 * 铁律:
 * - 首次加载必须显示**服务器真实值**,不能先用本地默认值假装已开启;
 * - 保存失败要回滚到旧值并抛错(UI 显示受控错误),不做假成功;
 * - `web_effective`/`debate_effective` 才是"本次真的生效",与用户选择分开显示。
 */
export const useAssistantSettingsStore = defineStore('assistantSettings', {
  state: () => ({
    loaded: false,
    loading: false,
    saving: {}, // { web: true, debate: true }
    webSearchEnabled: false,
    debateEnabled: true,
    webAvailable: false,
    debateAvailable: false,
    webEffective: false,
    debateEffective: false,
    webReason: null,
    debateReason: null,
    revision: 0,
    error: '',
  }),

  actions: {
    applyPayload(data) {
      if (!data || typeof data !== 'object') return
      this.webSearchEnabled = Boolean(data.web_search_enabled)
      this.debateEnabled = Boolean(data.multi_agent_debate_enabled)
      this.webAvailable = Boolean(data.web_available)
      this.debateAvailable = Boolean(data.debate_available)
      this.webEffective = Boolean(data.web_effective)
      this.debateEffective = Boolean(data.debate_effective)
      this.webReason = data.web_reason || null
      this.debateReason = data.debate_reason || null
      this.revision = Number(data.revision || 0)
    },

    async load() {
      if (this.loading) return
      this.loading = true
      this.error = ''
      try {
        const data = await getAssistantSettings()
        this.applyPayload(data)
        this.loaded = true
      } catch (error) {
        this.error = error?.response?.data?.detail || ''
        this.loaded = true
      } finally {
        this.loading = false
      }
    },

    /** 保存一个开关;失败回滚。返回服务器最新值。 */
    async save(field, value) {
      const key = field === 'web_search_enabled' ? 'web' : 'debate'
      if (this.saving[key]) return null

      const previous = {
        webSearchEnabled: this.webSearchEnabled,
        debateEnabled: this.debateEnabled,
      }
      this.saving = { ...this.saving, [key]: true }
      this.error = ''

      // 乐观更新,失败回滚
      if (field === 'web_search_enabled') this.webSearchEnabled = Boolean(value)
      else this.debateEnabled = Boolean(value)

      try {
        const data = await patchAssistantSettings({
          [field]: Boolean(value),
          revision: this.revision,
        })
        this.applyPayload(data)
        return data
      } catch (error) {
        this.webSearchEnabled = previous.webSearchEnabled
        this.debateEnabled = previous.debateEnabled
        this.error = error?.response?.data?.detail || ''
        throw error
      } finally {
        this.saving = { ...this.saving, [key]: false }
      }
    },

    setWebSearch(value) {
      return this.save('web_search_enabled', value)
    },

    setDebate(value) {
      return this.save('multi_agent_debate_enabled', value)
    },

    reset() {
      this.$reset()
    },
  },
})
