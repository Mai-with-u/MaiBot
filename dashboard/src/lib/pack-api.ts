/**
 * 模型配置 Pack API
 *
 * 与 Cloudflare Workers Pack 服务（statsApi 实例，与统计服务同源）
 * 和本地模型配置接口（config-api）交互。
 * 请求样板（认证、解析、错误格式化）由 @/lib/http 的请求客户端承担。
 */
import { getModelConfig, updateModelConfig, type ModelConfigData } from '@/lib/config-api'
import { ApiError, statsApi } from '@/lib/http'

// ============ 类型定义 ============

/**
 * 提供商配置（分享时不含 api_key）
 */
export interface PackProvider {
  name: string
  base_url: string
  client_type: 'openai' | 'openai_responses' | 'gemini'
  max_retry?: number
  timeout?: number
  retry_interval?: number
}

/**
 * 模型配置
 */
export interface PackModel {
  model_identifier: string
  name: string
  api_provider: string
  price_in: number
  price_out: number
  temperature?: number
  max_tokens?: number
  force_stream_mode?: boolean
  extra_params?: Record<string, unknown>
}

/**
 * 单个任务配置
 */
export interface PackTaskConfig {
  model_list: string[]
  temperature?: number
  max_tokens?: number
}

/**
 * 所有任务配置
 */
export interface PackTaskConfigs {
  utils?: PackTaskConfig
  utils_small?: PackTaskConfig
  tool_use?: PackTaskConfig
  replyer?: PackTaskConfig
  learner?: PackTaskConfig
  planner?: PackTaskConfig
  vlm?: PackTaskConfig
  voice?: PackTaskConfig
  embedding?: PackTaskConfig
  lpmm_entity_extract?: PackTaskConfig
  lpmm_rdf_build?: PackTaskConfig
}

/**
 * Pack 列表项
 */
export interface PackListItem {
  id: string
  name: string
  description: string
  author: string
  version: string
  created_at: string
  updated_at: string
  status: 'pending' | 'approved' | 'rejected'
  reject_reason?: string
  downloads: number
  likes: number
  tags?: string[]
  provider_count: number
  model_count: number
  task_count: number
}

/**
 * 完整的 Pack 数据
 */
export interface ModelPack extends Omit<
  PackListItem,
  'provider_count' | 'model_count' | 'task_count'
> {
  providers: PackProvider[]
  models: PackModel[]
  task_config: PackTaskConfigs
}

/**
 * Pack 列表响应
 */
export interface ListPacksResponse {
  packs: PackListItem[]
  total: number
  page: number
  page_size: number
  total_pages: number
}

/**
 * 应用 Pack 时的选项
 */
export interface ApplyPackOptions {
  apply_providers: boolean
  apply_models: boolean
  apply_task_config: boolean
  task_mode: 'replace' | 'append'
  selected_providers?: string[]
  selected_models?: string[]
  selected_tasks?: string[]
}

/**
 * 应用 Pack 时的冲突检测结果
 */
export interface ApplyPackConflicts {
  existing_providers: Array<{
    pack_provider: PackProvider
    local_providers: Array<{
      // 改为数组，支持多个匹配
      name: string
      base_url: string
    }>
  }>
  providers_to_write: Array<{ provider: PackProvider; previous_url?: string }>
  conflicting_models: string[]
}

/**
 * Pack 服务的业务包络：失败时以 error 字段（而非 message）给出原因，
 * 因此不使用 requireSuccess，逐函数手动校验。
 */
interface PackEnvelope {
  success: boolean
  error?: string
}

/** 本地模型配置中的提供商条目（本地配置含 api_key，分享 Pack 时会被剥离） */
type LocalProviderConfig = PackProvider & { api_key?: string }

/** /api/webui/config/model 返回的本地模型配置（仅声明本文件用到的字段） */
interface LocalModelConfig extends ModelConfigData {
  api_providers: LocalProviderConfig[]
  models: PackModel[]
  model_task_config?: Record<string, PackTaskConfig>
}

/** 以检测冲突时读取的配置和版本为准，避免覆盖向导打开期间的修改。 */
export interface PackPreview {
  config: LocalModelConfig
  conflicts: ApplyPackConflicts
}

// ============ API 函数 ============

/**
 * 获取 Pack 列表
 */
export async function listPacks(params?: {
  status?: 'pending' | 'approved' | 'rejected' | 'all'
  page?: number
  page_size?: number
  search?: string
  sort_by?: 'created_at' | 'downloads' | 'likes'
  sort_order?: 'asc' | 'desc'
}): Promise<ListPacksResponse> {
  return statsApi.get<ListPacksResponse>('/pack', {
    query: {
      status: params?.status,
      page: params?.page || undefined,
      page_size: params?.page_size || undefined,
      search: params?.search || undefined,
      sort_by: params?.sort_by,
      sort_order: params?.sort_order,
    },
    errorMessage: '获取 Pack 列表失败',
  })
}

/**
 * 获取单个 Pack 详情
 */
export async function getPack(packId: string): Promise<ModelPack> {
  const data = await statsApi.get<PackEnvelope & { pack: ModelPack }>(`/pack/${packId}`, {
    errorMessage: '获取 Pack 失败',
  })
  if (!data.success) {
    throw new ApiError(data.error || '获取 Pack 失败', { detail: data })
  }
  return data.pack
}

/**
 * 记录 Pack 下载
 */
export async function recordPackDownload(packId: string, userId?: string): Promise<void> {
  await statsApi.post('/pack/download', {
    body: { pack_id: packId, user_id: userId },
    parse: 'response',
    errorMessage: '记录 Pack 下载失败',
  })
}

/**
 * 点赞/取消点赞 Pack
 */
export async function togglePackLike(
  packId: string,
  userId: string
): Promise<{ likes: number; liked: boolean }> {
  const data = await statsApi.post<PackEnvelope & { likes: number; liked: boolean }>('/pack/like', {
    body: { pack_id: packId, user_id: userId },
    errorMessage: '点赞失败',
  })
  if (!data.success) {
    throw new ApiError(data.error || '点赞失败', { detail: data })
  }
  return { likes: data.likes, liked: data.liked }
}

/**
 * 检查是否已点赞
 */
export async function checkPackLike(packId: string, userId: string): Promise<boolean> {
  const data = await statsApi.get<{ liked?: boolean }>('/pack/like/check', {
    query: { pack_id: packId, user_id: userId },
    errorMessage: '查询 Pack 点赞状态失败',
  })
  return data.liked || false
}

// ============ 本地应用 Pack 相关 ============

/**
 * 检测应用 Pack 时的冲突
 */
export async function detectPackConflicts(pack: ModelPack): Promise<PackPreview> {
  const config = (await getModelConfig()) as LocalModelConfig
  const conflicts: ApplyPackConflicts = {
    existing_providers: [],
    providers_to_write: [],
    conflicting_models: [],
  }

  // 优先按 URL 复用提供商，未匹配的条目和保存时一样按名称判断是否覆盖。
  const providerUrls = new Map(config.api_providers.map((p) => [p.name, p.base_url]))
  for (const packProvider of pack.providers) {
    // 按 URL 匹配 - 找出所有匹配的本地提供商
    const packUrl = normalizeUrl(packProvider.base_url)
    const matchedProviders = config.api_providers.filter(
      (p) => normalizeUrl(p.base_url) === packUrl
    )

    if (matchedProviders.length > 0) {
      conflicts.existing_providers.push({
        pack_provider: packProvider,
        local_providers: matchedProviders.map((p) => ({
          name: p.name,
          base_url: p.base_url,
        })),
      })
    } else {
      conflicts.providers_to_write.push({
        provider: packProvider,
        previous_url: providerUrls.get(packProvider.name),
      })
    }
  }

  // 检测模型名称冲突
  const localNames = new Set(config.models.map((model) => model.name))
  for (const packModel of pack.models) {
    if (localNames.has(packModel.name)) {
      conflicts.conflicting_models.push(packModel.name)
    }
  }

  return { config, conflicts }
}

/** 同名条目在原位置替换，新条目追加到末尾。 */
function mergeByName<T extends { name: string }>(local: T[], incoming: T[]): T[] {
  const result = [...local]
  const positions = new Map(local.map((item, index) => [item.name, index]))
  for (const entry of incoming) {
    const index = positions.get(entry.name) ?? result.length
    result[index] = entry
    positions.set(entry.name, index)
  }
  return result
}

/**
 * 应用 Pack 到本地配置
 */
export async function applyPack(
  pack: ModelPack,
  config: LocalModelConfig,
  options: ApplyPackOptions,
  providerMapping: Record<string, string>, // pack_provider_name -> local_provider_name
  newProviderApiKeys: Record<string, string> // provider_name -> api_key
): Promise<void> {
  const changes: Record<string, unknown> = {}
  const { selected_providers, selected_models, selected_tasks } = options

  // 1. 已映射到本地的提供商沿用原配置和密钥。
  if (options.apply_providers) {
    const providers = pack.providers
      .filter(
        (p) =>
          !providerMapping[p.name] && (!selected_providers || selected_providers.includes(p.name))
      )
      .map((p) => ({ ...p, api_key: newProviderApiKeys[p.name] ?? '' }))
    if (providers.length) changes.api_providers = mergeByName(config.api_providers, providers)
  }

  // 2. 映射模型使用的提供商。
  const models = selected_models
    ? pack.models.filter((m) => selected_models.includes(m.name))
    : pack.models
  if (options.apply_models && models.length) {
    changes.models = mergeByName(
      config.models,
      models.map((m) => ({
        ...m,
        api_provider: providerMapping[m.api_provider] || m.api_provider,
      }))
    )
  }

  // 3. 任务按名称合并，仅提交已选中的任务，并移除跳过的模型。
  if (options.apply_task_config) {
    const tasks: Record<string, PackTaskConfig> = {}
    const appliedModelNames = new Set(models.map((model) => model.name))
    for (const taskKey of selected_tasks ?? Object.keys(pack.task_config)) {
      const task = pack.task_config[taskKey as keyof PackTaskConfigs]
      if (!task) continue
      const modelList = task.model_list.filter((name) => appliedModelNames.has(name))
      if (!modelList.length) continue

      const existing = config.model_task_config?.[taskKey]
      // 追加模式仅合并模型列表并去重，其他参数沿用本地值。
      tasks[taskKey] =
        options.task_mode === 'append' && existing
          ? { model_list: [...new Set([...existing.model_list, ...modelList])] }
          : { ...task, model_list: modelList }
    }
    if (Object.keys(tasks).length) {
      changes.model_task_config = tasks
      changes._task_revision = config._task_revision
    }
  }

  if (!Object.keys(changes).length) throw new Error('所选内容没有可应用的配置')
  await updateModelConfig(changes, config._shared_catalog.revision)
}

// ============ 辅助函数 ============

/**
 * 标准化 URL 用于比较
 */
function normalizeUrl(url: string): string {
  try {
    const parsed = new URL(url)
    // 移除末尾斜杠，统一小写
    return `${parsed.protocol}//${parsed.host}${parsed.pathname}`.replace(/\/$/, '').toLowerCase()
  } catch {
    return url.toLowerCase().replace(/\/$/, '')
  }
}

/**
 * 生成用户 ID（用于统计）
 */
export function getPackUserId(): string {
  const storageKey = 'maibot_pack_user_id'
  let userId = localStorage.getItem(storageKey)
  if (!userId) {
    userId = 'pack_user_' + Math.random().toString(36).substring(2, 15)
    localStorage.setItem(storageKey, userId)
  }
  return userId
}
