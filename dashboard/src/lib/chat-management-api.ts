import { ApiError, backendApi } from '@/lib/http'

export type ChatStreamType = 'group' | 'private'

export interface ChatSchedulingStatus {
  mode: ChatStreamType | 'focus'
  configured_frequency: number
  effective_frequency: number | null
  adjustment: number | null
  paused: boolean
  group_status: {
    view_probability: number
    completed_rounds: number | null
    round_limit: number | null
    round_debt: number
    silence: 'unscheduled' | 'scheduled' | 'sampled'
  } | null
}

export function getChatSchedulingStatus(sessionId: string) {
  return backendApi.get<ChatSchedulingStatus>(
    `/api/chat/sessions/${encodeURIComponent(sessionId)}/scheduling`
  )
}

export interface ChatStream {
  id: number | null
  session_id: string
  display_name: string
  chat_type: ChatStreamType
  target_id: string
  platform: string
  account_id: string | null
  scope: string | null
  user_id: string | null
  user_nickname: string | null
  user_cardname: string | null
  group_id: string | null
  group_name: string | null
  message_count: number
  expression_count: number
  jargon_count: number
  created_at: number | null
  last_active_at: number | null
  latest_message: string
  latest_message_at: number | null
}

export interface ChatConfigRule {
  platform: string
  item_id: string
  type: ChatStreamType | string
  use?: boolean
  learn?: boolean
  is_default?: boolean
  is_platform_default?: boolean
  is_wildcard?: boolean
}

export interface ChatLearningStatus {
  use: boolean
  learn: boolean
  matched_rule: ChatConfigRule | null
}

export interface ChatTalkFrequencyRule {
  platform: string
  item_id: string
  type: ChatStreamType | string
  time: string
  value: number
  enabled: boolean
  value_label: string
  target_priority: number
  time_priority: number | null
  time_active: boolean
  is_effective: boolean
  is_default_target: boolean
}

export interface ChatTalkFrequencyDetail {
  active_group: string | null
  base_value: number
  base_value_label: string
  effective_value: number
  effective_value_label: string
  current_time: string
  matched_rules: ChatTalkFrequencyRule[]
}

export interface ChatPrivateReplyDetail {
  paused: boolean
  global_paused: boolean
  has_override: boolean
}

export interface ChatPromptDetail {
  base_prompt_type: ChatStreamType | string
  base_prompt_title: string
  base_prompt: string
  chat_prompts: ChatPromptRule[]
  revision: string
}

export interface ChatPromptRule {
  index: number
  platform: string
  item_id: string
  rule_type: ChatStreamType | string
  prompt: string
}

export interface AdapterPolicyStatus {
  allowed: boolean
  configured: boolean
  chat_type: ChatStreamType | string
  target_id: string
  list_type: string
  source: string
  reason: string
  matched_ids: string[]
}

export interface ChatAdapterStatus {
  adapter_id: string
  plugin_id: string
  gateway_name: string
  platform: string
  account_id: string | null
  scope: string | null
  protocol: string
  route_type: string
  send_bound: boolean
  receive_bound: boolean
  routed: boolean
  policy: AdapterPolicyStatus
}

export interface AdapterPolicyDefaults {
  group: 'allow' | 'block'
  private: 'allow' | 'block'
}

export type AdapterHostDefaultAction = 'inherit' | 'allow' | 'block'

export interface AdapterHostPolicySection {
  disabled_ids?: string[]
  default_action: AdapterHostDefaultAction
  allow_ids: string[]
  deny_ids: string[]
}

export interface AdapterHostPolicy {
  group: AdapterHostPolicySection
  private: AdapterHostPolicySection
  policy_groups?: AdapterHostPolicyGroup[]
  active_group?: string
}

export interface AdapterHostPolicyGroup {
  id: string
  name: string
  group: AdapterHostPolicySection
  private: AdapterHostPolicySection
}

/** 聊天流的适配器放行状态：不允许时 reason 说明被阻止的原因 */
export interface SessionAdapterStatus {
  allowed: boolean
  reason: string
}

interface SessionAdapterStatusResponse {
  success: boolean
  statuses?: Record<string, SessionAdapterStatus>
}

/** 适配器当前激活身份（换账号登录后 account_id 实时变化） */
export interface AdapterActiveIdentity {
  adapter_id: string
  plugin_id: string
  gateway_name: string
  platform: string
  account_id: string | null
  scope: string | null
}

/** 同一插件名下某账号的规则条目摘要（旧账号条目换号后不再生效但保留在配置中） */
export interface AdapterAccountEntry {
  adapter_id: string
  account_id: string
  platform: string
  gateway_name: string
  scope: string
  rules: Partial<Record<ChatStreamType, AdapterHostPolicySection>>
}

interface AdapterHostPolicyResponse {
  success: boolean
  plugin_id: string
  global_defaults: AdapterPolicyDefaults
  policy: AdapterHostPolicy
  active_identity?: AdapterActiveIdentity | null
  has_entry?: boolean
  account_entries?: AdapterAccountEntry[]
}

export interface ChatStreamDetail {
  session_id: string
  display_name: string
  chat_type: ChatStreamType
  platform: string
  target_id: string
  group_id: string | null
  user_id: string | null
  expression: ChatLearningStatus
  jargon: ChatLearningStatus
  talk_frequency: ChatTalkFrequencyDetail
  private_reply: ChatPrivateReplyDetail | null
  prompts: ChatPromptDetail
  adapters: ChatAdapterStatus[]
}

interface ChatStreamsResponse {
  success: boolean
  sessions?: ChatStream[]
  total?: number
}

interface ChatStreamDetailResponse {
  success: boolean
  detail?: ChatStreamDetail
}

type ChatTargetResolution = { found: true; session: ChatStream } | { found: false; session: null }

export interface ChatTargetResolveRequest {
  platform: string
  item_id: string
  rule_type: ChatStreamType | string
}

interface ChatTargetsResolveResponse {
  success: boolean
  results: ChatTargetResolution[]
}

export interface ChatStreamDeleteItem {
  key: string
  label: string
  count: number
  unlinked?: number
}

export interface ChatStreamDeleteResult {
  success: boolean
  session_id: string
  deleted_total: number
  jargons?: {
    deleted: number
    unlinked: number
    removed_refs: number
  }
  items: ChatStreamDeleteItem[]
}

interface UpdateTalkFrequencyPayload {
  active_group?: string | null
  enabled?: boolean
  previous_time?: string | null
  time: string
  value: number
}

interface UpdateLearningPayload {
  use: boolean
  learn: boolean
}

interface UpdateChatPromptPayload {
  prompt: string
  revision?: string
}

interface UpdateAdapterPolicyPayload {
  adapter_id: string
  action: 'allow' | 'block' | 'inherit'
}

export async function getChatStreams(limit = 1000): Promise<ChatStream[]> {
  const result = await backendApi.get<ChatStreamsResponse>('/api/chat/sessions', {
    query: { limit },
  })
  return result.sessions ?? []
}

/** 分页读取所有已存在的聊天流，供聊天工作区展示完整列表。 */
export async function getAllChatStreams(): Promise<ChatStream[]> {
  const pageSize = 1000
  const streams: ChatStream[] = []

  for (let offset = 0; ; offset += pageSize) {
    const result = await backendApi.get<ChatStreamsResponse>('/api/chat/sessions', {
      query: { limit: pageSize, offset },
    })
    const page = result.sessions ?? []
    streams.push(...page)
    if (page.length < pageSize) return streams
  }
}

/** 聊天流适配器放行状态的查询键：适配器规则变化后按此前缀失效缓存 */
export const CHAT_ADAPTER_STATUS_QUERY_KEY = 'chat-adapter-status'

/** 批量读取聊天流的适配器放行状态，未返回的聊天流按放行处理 */
export async function getChatSessionsAdapterStatus(
  sessionIds: string[]
): Promise<Record<string, SessionAdapterStatus>> {
  const result = await backendApi.post<SessionAdapterStatusResponse>(
    '/api/chat/sessions/adapter-status',
    {
      body: { session_ids: sessionIds },
      errorMessage: '读取聊天流适配器放行状态失败',
    }
  )
  return result.statuses ?? {}
}

export async function resolveChatTarget(
  platform: string,
  itemId: string,
  ruleType: ChatStreamType | string
): Promise<ChatTargetResolution & { success: boolean }> {
  const [result] = await resolveChatTargets([
    {
      platform,
      item_id: itemId,
      rule_type: ruleType,
    },
  ])
  return { success: true, ...result }
}

export async function resolveChatTargets(
  targets: ChatTargetResolveRequest[]
): Promise<ChatTargetsResolveResponse['results']> {
  const result = await backendApi.post<ChatTargetsResolveResponse>('/api/chat/resolve-targets', {
    body: { targets },
    errorMessage: '解析聊天流失败',
  })
  if (result.results?.length !== targets.length) {
    throw new ApiError('聊天流解析结果数量与请求不一致')
  }
  return result.results
}

export async function getChatStreamDetail(sessionId: string): Promise<ChatStreamDetail> {
  const result = await backendApi.get<ChatStreamDetailResponse>(
    `/api/chat/sessions/${encodeURIComponent(sessionId)}`
  )
  if (!result.detail) {
    throw new Error('聊天流详情为空')
  }
  return result.detail
}

export async function updateChatStreamTalkFrequency(
  sessionId: string,
  payload: UpdateTalkFrequencyPayload
): Promise<ChatStreamDetail> {
  const result = await backendApi.put<ChatStreamDetailResponse>(
    `/api/chat/sessions/${encodeURIComponent(sessionId)}/talk-frequency`,
    {
      body: payload,
      errorMessage: '保存查看频率失败',
    }
  )
  if (!result.detail) {
    throw new Error('聊天流详情为空')
  }
  return result.detail
}

export async function updateChatStreamPrivateReplyPause(
  sessionId: string,
  paused: boolean | null
): Promise<ChatStreamDetail> {
  const result = await backendApi.put<ChatStreamDetailResponse>(
    `/api/chat/sessions/${encodeURIComponent(sessionId)}/private-reply-pause`,
    {
      body: { paused },
      errorMessage: '保存私聊暂停设置失败',
    }
  )
  if (!result.detail) {
    throw new Error('聊天流详情为空')
  }
  return result.detail
}

export async function deleteChatStreamTalkFrequency(
  sessionId: string,
  time: string,
  activeGroup?: string | null
): Promise<ChatStreamDetail> {
  const result = await backendApi.delete<ChatStreamDetailResponse>(
    `/api/chat/sessions/${encodeURIComponent(sessionId)}/talk-frequency`,
    {
      query: { time, active_group: activeGroup ?? undefined },
      errorMessage: '删除查看频率规则失败',
    }
  )
  if (!result.detail) {
    throw new Error('聊天流详情为空')
  }
  return result.detail
}

export async function updateChatStreamLearning(
  sessionId: string,
  kind: 'expression' | 'jargon',
  payload: UpdateLearningPayload
): Promise<ChatStreamDetail> {
  const result = await backendApi.put<ChatStreamDetailResponse>(
    `/api/chat/sessions/${encodeURIComponent(sessionId)}/learning/${kind}`,
    {
      body: payload,
      errorMessage: '保存学习配置失败',
    }
  )
  if (!result.detail) {
    throw new Error('聊天流详情为空')
  }
  return result.detail
}

export async function upsertChatStreamPrompt(
  sessionId: string,
  payload: UpdateChatPromptPayload,
  index?: number
): Promise<ChatStreamDetail> {
  const result = await backendApi.put<ChatStreamDetailResponse>(
    `/api/chat/sessions/${encodeURIComponent(sessionId)}/prompts`,
    {
      body: payload,
      query: index === undefined ? undefined : { index },
      errorMessage: '保存聊天 Prompt 失败',
    }
  )
  if (!result.detail) {
    throw new Error('聊天流详情为空')
  }
  return result.detail
}

export async function deleteChatStreamPrompt(
  sessionId: string,
  index: number,
  revision: string
): Promise<ChatStreamDetail> {
  const result = await backendApi.delete<ChatStreamDetailResponse>(
    `/api/chat/sessions/${encodeURIComponent(sessionId)}/prompts/${index}`,
    {
      query: { revision },
      errorMessage: '删除聊天 Prompt 失败',
    }
  )
  if (!result.detail) {
    throw new Error('聊天流详情为空')
  }
  return result.detail
}

export async function updateChatStreamAdapterPolicy(
  sessionId: string,
  payload: UpdateAdapterPolicyPayload
): Promise<ChatStreamDetail> {
  const result = await backendApi.put<ChatStreamDetailResponse>(
    `/api/chat/sessions/${encodeURIComponent(sessionId)}/adapters/policy`,
    {
      body: payload,
      errorMessage: '保存适配器规则失败',
    }
  )
  if (!result.detail) {
    throw new Error('聊天流详情为空')
  }
  return result.detail
}

export async function getAdapterPolicyDefaults(): Promise<AdapterPolicyDefaults> {
  const result = await backendApi.get<{ success: boolean; defaults: AdapterPolicyDefaults }>(
    '/api/chat/adapters/policy/defaults',
    { errorMessage: '获取适配器默认策略失败' }
  )
  return result.defaults
}

export async function updateAdapterPolicyDefaults(
  defaults: AdapterPolicyDefaults
): Promise<AdapterPolicyDefaults> {
  const result = await backendApi.put<{ success: boolean; defaults: AdapterPolicyDefaults }>(
    '/api/chat/adapters/policy/defaults',
    { body: defaults, errorMessage: '保存适配器默认策略失败' }
  )
  return result.defaults
}

export async function getAdapterHostPolicy(pluginId: string): Promise<AdapterHostPolicyResponse> {
  return backendApi.get<AdapterHostPolicyResponse>(
    `/api/chat/adapters/plugins/${encodeURIComponent(pluginId)}/policy`,
    { errorMessage: '获取主程序放行规则失败' }
  )
}

export async function updateAdapterHostPolicy(
  pluginId: string,
  policy: AdapterHostPolicy
): Promise<AdapterHostPolicyResponse> {
  return backendApi.put<AdapterHostPolicyResponse>(
    `/api/chat/adapters/plugins/${encodeURIComponent(pluginId)}/policy`,
    { body: policy, errorMessage: '保存主程序放行规则失败' }
  )
}

export async function deleteChatStream(sessionId: string): Promise<ChatStreamDeleteResult> {
  return backendApi.delete<ChatStreamDeleteResult>(
    `/api/chat/sessions/${encodeURIComponent(sessionId)}`,
    {
      errorMessage: '删除聊天流失败',
    }
  )
}
