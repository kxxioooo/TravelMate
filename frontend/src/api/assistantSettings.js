import { http } from './http'

/**
 * 助手开关接口(任务书 v0.3.5 §6.6)。
 *
 * 请求体里**没有 user_id**:身份只来自 HttpOnly Cookie。
 * 响应同时给 `*_enabled`(用户选择)与 `*_effective`(本次是否真的生效),
 * 界面必须据此显示"已开启但不可用",不能把保存成功显示成已联网。
 */

export function getAssistantSettings() {
  return http.get('/assistant/settings').then((response) => response.data)
}

export function patchAssistantSettings(patch) {
  return http.patch('/assistant/settings', patch).then((response) => response.data)
}
