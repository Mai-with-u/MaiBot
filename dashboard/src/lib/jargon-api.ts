/**
 * 黑话（俚语）管理 API
 *
 * 请求样板（认证、解析、错误格式化）由 @/lib/http 的请求客户端承担；
 * 本文件只声明 endpoint 与业务错误文案。请求失败时抛出 ApiError（throw 契约）。
 */
import { backendApi } from '@/lib/http'
import type {
  Jargon,
  JargonChatListResponse,
  JargonCreateRequest,
  JargonCreateResponse,
  JargonDeleteResponse,
  JargonDetailResponse,
  JargonExportResponse,
  JargonGroupListResponse,
  JargonImportConflict,
  JargonImportRequest,
  JargonImportResponse,
  JargonListResponse,
  JargonStatsResponse,
  JargonUpdateRequest,
  JargonUpdateResponse,
} from '@/types/jargon'

const API_BASE = '/api/webui/jargon'

export const getJargonVersions = (content: string, includeHistory = true) =>
  backendApi.get<Jargon[]>(`${API_BASE}/library/versions`, {
    query: { content, include_history: includeHistory },
  })

export type JargonScopeAction = 'move' | 'merge' | 'split'
export const changeJargonScope = (body: {
  action: JargonScopeAction
  kind: string
  target: string
  versions: Record<number, number>
  inherit_id: number
}) => backendApi.post<{ id: number | null }>(`${API_BASE}/library/scope`, { body })

export const getJargonEvidence = (id: number, offset: number) =>
  backendApi.get<
    {
      id: number
      source_name: string
      excerpt: string
      recorded_at: string | null
      passages?: { sender: string; time: string; text: string }[][]
      unavailable?: number
      evidence?: string | null
    }[]
  >(`${API_BASE}/library/evidence/${id}`, { query: { offset } })

/** 获取黑话配置中的共享组与已解析的聊天成员。 */
export async function getJargonGroups(): Promise<JargonGroupListResponse> {
  return backendApi.get<JargonGroupListResponse>(`${API_BASE}/groups`, {
    errorMessage: '获取黑话共享组失败',
  })
}

/**
 * 获取聊天列表（有黑话记录的聊天）
 */
export async function getJargonChatList(
  params: { include_empty?: boolean } = {}
): Promise<JargonChatListResponse> {
  return backendApi.get<JargonChatListResponse>(`${API_BASE}/chats`, {
    query: { include_empty: params.include_empty },
    errorMessage: '获取聊天列表失败',
  })
}

/**
 * 获取黑话列表
 */
export async function getJargonList(params: {
  page?: number
  page_size?: number
  search?: string
  session_id?: string
  session_ids?: string[]
  sort_by?: 'time' | 'time_asc' | 'created' | 'created_asc' | 'count'
  grouped?: boolean
  compact?: boolean
  group_id?: string
  jargon_status?: 'confirmed_jargon' | 'confirmed_not_jargon' | 'manual_jargon' | 'pending'
  is_jargon?: boolean | null
  is_complete?: boolean
  is_global?: boolean
}): Promise<JargonListResponse> {
  return backendApi.get<JargonListResponse>(`${API_BASE}/list`, {
    query: {
      page: params.page || undefined,
      page_size: params.page_size || undefined,
      search: params.search || undefined,
      session_id: params.session_id || undefined,
      session_ids: params.session_ids,
      sort_by: params.sort_by,
      grouped: params.grouped,
      compact: params.compact,
      group_id: params.group_id,
      jargon_status: params.jargon_status,
      is_jargon: params.is_jargon,
      is_complete: params.is_complete,
      is_global: params.is_global,
    },
    errorMessage: '获取黑话列表失败',
  })
}

/**
 * 获取黑话详细信息
 */
export async function getJargonDetail(jargonId: number): Promise<JargonDetailResponse> {
  return backendApi.get<JargonDetailResponse>(`${API_BASE}/${jargonId}`, {
    errorMessage: '获取黑话详情失败',
  })
}

/**
 * 导出黑话
 */
export async function exportJargons(params: {
  group_id?: string
  ids?: number[]
  session_ids?: string[]
  include_chat_info?: boolean
}): Promise<JargonExportResponse> {
  return backendApi.post<JargonExportResponse>(`${API_BASE}/export`, {
    body: {
      ids: params.ids,
      group_id: params.group_id,
      session_ids: params.session_ids,
      include_chat_info: params.include_chat_info ?? false,
    },
    errorMessage: '导出黑话失败',
  })
}

export function previewJargonImport(data: JargonImportRequest) {
  return backendApi.post<JargonImportConflict[]>(`${API_BASE}/import/preview`, {
    body: data,
    errorMessage: '检查重复黑话失败',
  })
}

/**
 * 导入黑话
 */
export async function importJargons(data: JargonImportRequest): Promise<JargonImportResponse> {
  return backendApi.post<JargonImportResponse>(`${API_BASE}/import`, {
    body: data,
    errorMessage: '导入黑话失败',
  })
}

/**
 * 创建黑话
 */
export async function createJargon(data: JargonCreateRequest): Promise<JargonCreateResponse> {
  return backendApi.post<JargonCreateResponse>(`${API_BASE}/`, {
    body: data,
    errorMessage: '创建黑话失败',
  })
}

/**
 * 更新黑话（增量更新）
 */
export async function updateJargon(
  jargonId: number,
  data: JargonUpdateRequest
): Promise<JargonUpdateResponse> {
  return backendApi.patch<JargonUpdateResponse>(`${API_BASE}/${jargonId}`, {
    body: data,
    errorMessage: '更新黑话失败',
  })
}

/**
 * 删除黑话
 */
export async function deleteJargon(jargonId: number): Promise<JargonDeleteResponse> {
  return backendApi.delete<JargonDeleteResponse>(`${API_BASE}/${jargonId}`, {
    errorMessage: '删除黑话失败',
  })
}

/**
 * 批量删除黑话
 */
export async function batchDeleteJargons(jargonIds: number[]): Promise<JargonDeleteResponse> {
  return backendApi.post<JargonDeleteResponse>(`${API_BASE}/batch/delete`, {
    body: { ids: jargonIds },
    errorMessage: '批量删除黑话失败',
  })
}

/**
 * 获取黑话统计数据
 */
export const getJargonOverview = () =>
  backendApi.get<{ total: number; confirmed_jargon: number; complete_count: number }>(
    `${API_BASE}/stats/overview`,
    { errorMessage: '获取黑话概览失败' }
  )

export async function getJargonStats(includeChatDistribution = true): Promise<JargonStatsResponse> {
  return backendApi.get<JargonStatsResponse>(`${API_BASE}/stats/summary`, {
    ...(includeChatDistribution ? {} : { query: { include_chat_distribution: false } }),
    errorMessage: '获取黑话统计失败',
  })
}

/**
 * 批量设置黑话状态
 */
export async function batchSetJargonStatus(
  jargonIds: number[],
  isJargon: boolean
): Promise<JargonUpdateResponse> {
  return backendApi.post<JargonUpdateResponse>(`${API_BASE}/batch/set-jargon`, {
    query: { ids: jargonIds, is_jargon: isJargon },
    errorMessage: '批量设置黑话状态失败',
  })
}
