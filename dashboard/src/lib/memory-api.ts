import type { PluginConfigSchema } from '@/lib/plugin-api'
import type { VectorSpace, VectorSpaceList } from '@/types/vector-space'

import { scopeBotResourcePath } from '@/host/state'
import { backendApi } from '@/lib/http'
import type { HttpMethod } from '@/lib/http'

const API_BASE = '/api/webui/memory'

type QueryValue = string | number | boolean | null | undefined

/**
 * 记忆 API 统一入口。失败原样抛出 ApiError，不包装、不本地重试。
 * 对象 body 由客户端 JSON 序列化，FormData 原样发送。query 仍写在路径里，不走 options.query。
 */
function requestJson<T>(method: HttpMethod, path: string, body?: unknown): Promise<T> {
  return backendApi.request<T>(method, `${API_BASE}${path}`, { body })
}

function getJson<T>(path: string): Promise<T> { return requestJson<T>('GET', path) }
function postJson<T>(path: string, body?: unknown): Promise<T> { return requestJson<T>('POST', path, body) }
function putJson<T>(path: string, body?: unknown): Promise<T> { return requestJson<T>('PUT', path, body) }
function patchJson<T>(path: string, body?: unknown): Promise<T> { return requestJson<T>('PATCH', path, body) }
function deleteJson<T>(path: string, body?: unknown): Promise<T> { return requestJson<T>('DELETE', path, body) }

/**
 * 按对象插入顺序用 URLSearchParams 序列化。null / undefined 跳过；空字符串默认保留。
 * 布尔值写成 "true" / "false"。这是 form 编码（空格为 +）。
 * 需要 encodeURIComponent（空格为 %20）的参数不要放进这里。
 */
function withQuery(
  path: string,
  params?: Record<string, QueryValue>,
  options?: { omitEmptyString?: boolean }
): string {
  const search = new URLSearchParams()
  if (params) {
    for (const [key, value] of Object.entries(params)) {
      if (value === undefined || value === null) continue
      if (options?.omitEmptyString && value === '') continue
      search.append(key, String(value))
    }
  }
  const query = search.toString()
  return query ? `${path}?${query}` : path
}

/** success / items / count? / error? 相同的分页响应。 */
interface ListPayload<TItem> {
  success: boolean
  items: TItem[]
  count?: number
  error?: string
}

export interface MemoryGraphNodePayload { id: string; name: string; attributes?: Record<string, unknown> }
export interface MemoryGraphEdgePayload {
  source: string; target: string; weight: number; relation_hashes?: string[]; predicates?: string[]
  relation_count?: number; evidence_count?: number; label?: string
}
export interface MemoryGraphPayload {
  success: boolean; nodes: MemoryGraphNodePayload[]; edges: MemoryGraphEdgePayload[]; total_nodes: number
  total_edges: number
}
export interface MemoryGraphSearchItem {
  type: 'entity' | 'relation'; title: string; matched_field: string; matched_value: string; entity_name?: string
  entity_hash?: string; appearance_count?: number; active_evidence_count?: number; subject?: string; predicate?: string
  object?: string; relation_hash?: string; confidence?: number; created_at?: number
}
export interface MemoryGraphSearchPayload {
  success: boolean; query: string; limit: number; count: number; items: MemoryGraphSearchItem[]; error?: string
}
export interface MemoryGraphRelationDetailPayload {
  hash: string; subject: string; predicate: string; object: string; text: string; confidence: number
  paragraph_count: number; paragraph_hashes: string[]; source_paragraph: string
}
export interface MemoryGraphParagraphDetailPayload {
  hash: string; content: string; preview: string; source: string; created_at?: number | null; updated_at?: number | null
  entity_count: number; relation_count: number; entities: string[]; relations: string[]
}
export interface MemoryEvidenceGraphNodePayload {
  id: string; type: 'entity' | 'relation' | 'paragraph'; content: string; metadata?: MemoryEvidenceGraphNodeMetadata
}
export interface MemoryEvidenceGraphEdgePayload {
  source: string; target: string; kind: 'mentions' | 'supports' | 'subject' | 'object'; label: string; weight: number
}
export interface MemoryEvidenceGraphPayload {
  nodes: MemoryEvidenceGraphNodePayload[]; edges: MemoryEvidenceGraphEdgePayload[]; focus_entities: string[]
}
export interface MemoryEvidenceEntityNodeMetadata extends Record<string, unknown> { entity_name?: string }
export interface MemoryEvidenceRelationNodeMetadata extends Record<string, unknown> {
  hash?: string; subject?: string; predicate?: string; object?: string; confidence?: number; paragraph_count?: number
  paragraph_hashes?: string[]; text?: string
}
export interface MemoryEvidenceParagraphNodeMetadata extends Record<string, unknown> {
  hash?: string; source?: string; updated_at?: number | null; entity_count?: number; relation_count?: number
  preview?: string
}
export type MemoryEvidenceGraphNodeMetadata =
  | MemoryEvidenceEntityNodeMetadata
  | MemoryEvidenceRelationNodeMetadata
  | MemoryEvidenceParagraphNodeMetadata
  | Record<string, unknown>
export interface MemoryGraphNodeDetailPayload {
  success: boolean
  node: {
    id: string; type: 'entity'; content: string; hash?: string; appearance_count?: number
    active_evidence_count?: number
  }
  relations: MemoryGraphRelationDetailPayload[]; paragraphs: MemoryGraphParagraphDetailPayload[]
  evidence_graph: MemoryEvidenceGraphPayload
}
export interface MemoryGraphEdgeDetailPayload {
  success: boolean; edge: MemoryGraphEdgePayload; relations: MemoryGraphRelationDetailPayload[]
  paragraphs: MemoryGraphParagraphDetailPayload[]; evidence_graph: MemoryEvidenceGraphPayload
}
export interface MemoryGraphParagraphDetailResponsePayload {
  success: boolean; paragraph: MemoryGraphParagraphDetailPayload; evidence_graph: MemoryEvidenceGraphPayload
}
export type MemoryRecordType = 'paragraph' | 'entity' | 'relation' | 'fact' | 'episode'
export interface MemoryRecordPayload {
  type: MemoryRecordType; id: string; title: string; summary: string; source: string
  /** 来源的可读标签（聊天流名称 / 人物姓名 / 可读的导入来源）；解析不出时为空串 */
  source_label?: string
  status: string; created_at?: number | null; updated_at?: number | null; metadata: Record<string, unknown>
}
export interface MemoryRecordSearchPayload {
  success: boolean; query: string; types: MemoryRecordType[]; include_inactive: boolean; limit: number; count: number
  counts: Partial<Record<MemoryRecordType, number>>; items: MemoryRecordPayload[]
}
export interface MemoryRecordEpisodePayload {
  id: string; title: string; summary: string; source: string; paragraph_count: number; event_time_start?: number | null
  event_time_end?: number | null; updated_at?: number | null
}
export interface MemoryRecordProfilePayload {
  person_id: string; profile_version: number; profile_text: string; updated_at?: number | null; source_note: string
}
export interface MemoryRecordRelatedPayload {
  paragraphs: MemoryRecordPayload[]; entities: MemoryRecordPayload[]; relations: MemoryRecordPayload[]
  facts: MemoryRecordPayload[]; episodes: MemoryRecordEpisodePayload[]; profiles: MemoryRecordProfilePayload[]
}
export interface MemoryRecordFactEvidencePayload extends Record<string, unknown> {
  evidence_type?: string; evidence_id?: string; stance?: string; weight?: number; observed_at?: number | null
  metadata?: Record<string, unknown>
}
export interface MemoryRecordFactTransitionPayload extends Record<string, unknown> {
  transition_id?: string; old_claim_id?: string; new_claim_id?: string; transition_type?: string; reason?: string
  evidence_type?: string; evidence_id?: string; created_at?: number | null
}
export interface MemoryRecordGraphJobPayload extends Record<string, unknown> {
  relation_hash?: string; desired_active?: number | boolean; status?: string; attempt_count?: number
  last_error?: string; updated_at?: number | null
}
export interface MemoryRecordContextPayload {
  success: boolean; record: MemoryRecordPayload; related: MemoryRecordRelatedPayload
  counts: Record<keyof MemoryRecordRelatedPayload, number>; fact_evidence: MemoryRecordFactEvidencePayload[]
  fact_transitions: MemoryRecordFactTransitionPayload[]
  projection: { graph_jobs: MemoryRecordGraphJobPayload[]; graph_pending_count: number }
  available_actions: string[]
}
export interface MemoryFactWritePayload {
  scope_type: 'person' | 'chat'; scope_id: string; fact_key: string; value_text: string
  polarity?: 'positive' | 'negative'; cardinality?: 'single' | 'set'; stability?: 'stable' | 'temporal' | 'uncertain'
  profile_section?: string; authority?: 'manual' | 'direct_user' | 'imported' | 'summary_derived'; confidence?: number
  valid_from?: number | null; valid_to?: number | null; reason?: string; updated_by?: string
}
export interface MemoryFactActionPayload extends Record<string, unknown> {
  success: boolean; claim?: Record<string, unknown>; previous_claim_id?: string; replaced?: boolean
  refresh_queued?: boolean; error?: string
}
export interface MemoryVectorStoreSnapshot {
  available: boolean; dimension: number; num_vectors: number; has_data: boolean
}
export interface MemoryVectorMigrationProgress extends Record<string, unknown> {
  retrying?: boolean; paragraph_failed?: number; entity_failed?: number; relation_failed?: number; total?: number
  processed?: number; percent?: number; elapsed_seconds?: number; estimated_remaining_seconds?: number | null
}
export interface MemoryVectorAutoMigrationStatus {
  task?: 'sync' | 'rebuild'; running?: boolean; attempted?: boolean; success?: boolean; stage?: string
  progress?: MemoryVectorMigrationProgress; last_error?: string; started_at?: number | null; finished_at?: number | null
  updated_at?: number | null
}
export interface MemoryVectorPoolsStatus {
  configured_mode?: string; effective_mode?: string; ready?: boolean; single_pool?: MemoryVectorStoreSnapshot
  paragraph_pool?: MemoryVectorStoreSnapshot; graph_pool?: MemoryVectorStoreSnapshot; ready_manifest?: string
  auto_migration?: MemoryVectorAutoMigrationStatus
}
export interface MemoryRuntimeConfigPayload {
  success: boolean; config: Record<string, unknown>; data_dir: string; embedding_dimension: number
  embedding_fingerprint?: Record<string, unknown>; stored_embedding_fingerprint?: Record<string, unknown>
  embedding_fingerprint_status?: string; fuzzy_modify_candidate_limit?: number; stored_vector_dimension?: number
  vector_rebuild_required?: boolean; vector_rebuild_message?: string; auto_save: boolean
  relation_vectors_enabled: boolean; vector_pools?: MemoryVectorPoolsStatus; vector_pools_ready?: boolean
  vector_pools_effective_mode?: string; memory_enabled?: boolean; runtime_ready: boolean; retrieval_ready?: boolean
  degraded?: boolean; retrieval_mode?: string; available_channels?: string[]; unavailable_channels?: string[]
  vector_health?: MemoryVectorHealth; embedding_degraded: boolean; embedding_degraded_reason: string
  embedding_degraded_since?: number | null; embedding_last_check?: number | null
  paragraph_vector_backfill_pending: number; paragraph_vector_backfill_running: number
  paragraph_vector_backfill_failed: number; paragraph_vector_backfill_done: number
}
export interface MemoryVectorHealth {
  state: string; error_code?: string; reason?: string; trusted_coverage?: number; recovery_stage?: string
  operation_id?: string; copy_progress?: Record<string, unknown>; updated_at?: number | null
}
export interface MemoryRuntimeSelfCheckPayload { success: boolean; report?: Record<string, unknown>; error?: string }
export interface MemoryVectorRebuildPayload {
  success: boolean; dry_run?: boolean; counts?: Record<string, number>
  stats?: Record<string, { done: number; failed: number }>; total?: number; done?: number; failed?: number
  errors?: string[]; elapsed_ms?: number; embedding_degraded?: boolean; embedding_fingerprint?: Record<string, unknown>
  stored_embedding_fingerprint?: Record<string, unknown>; embedding_fingerprint_status?: string
  stored_vector_dimension?: number; embedding_dimension?: number; vector_rebuild_required?: boolean
  vector_rebuild_message?: string; self_check?: Record<string, unknown>; error?: string
}
export interface MemoryConfigPayload { success: boolean; config: Record<string, unknown>; path: string }
export interface MemoryRawConfigPayload {
  success: boolean; config: string; path: string; exists?: boolean; using_default?: boolean
}
export interface MemoryConfigSchemaPayload { success: boolean; schema: PluginConfigSchema; path: string }
export interface MemoryImportGuidePayload {
  success: boolean; content: string; source?: string; path?: string; settings?: MemoryImportSettings
}
export interface MemoryTaskPayload {
  task_id?: string; status?: string; mode?: string; created_at?: number; updated_at?: number; [key: string]: unknown
}
export interface MemoryTaskListPayload {
  success: boolean; items: MemoryTaskPayload[]; count?: number; settings?: Record<string, unknown>
}
export type MemoryImportInputMode = 'text' | 'json'
export type MemoryImportCancelOrigin = 'user_request' | 'runtime_shutdown' | 'parent_cancel'
export type MemoryImportTaskKind = 'upload' | 'paste' | 'raw_scan' | 'lpmm_openie' | 'lpmm_convert' | 'temporal_backfill' | 'maibot_migration'
export interface MemoryImportSettings {
  max_queue_size?: number; max_files_per_task?: number; max_file_size_mb?: number; max_paste_chars?: number
  default_file_concurrency?: number; default_chunk_concurrency?: number; default_narrative_window_size?: number
  default_narrative_overlap?: number; default_factual_target_size?: number; max_chunk_chars?: number
  max_file_concurrency?: number; max_chunk_concurrency?: number; poll_interval_ms?: number
  maibot_source_db_default?: string; maibot_target_data_dir?: string; path_aliases?: Record<string, string>
  llm_retry?: Record<string, number>
}
export interface MemoryImportSettingsPayload { success: boolean; settings: MemoryImportSettings }
export interface MemoryImportPathAliasesPayload { success: boolean; path_aliases: Record<string, string> }
export interface MemoryImportChatTargetPayload {
  chat_id: string; chat_name: string; platform?: string | null; group_id?: string | null; user_id?: string | null
  account_id?: string | null; scope?: string | null; is_group: boolean; last_active_at?: number | null
}
export interface MemoryImportChatTargetsPayload { success: boolean; data: MemoryImportChatTargetPayload[] }
export type MemoryTimelineEventCategory = 'paragraph' | 'episode' | 'profile' | 'feedback' | 'delete' | 'maintenance'
export interface MemoryTimelineJumpTargetPayload {
  tab: 'graph' | 'episodes' | 'profiles' | 'feedback' | 'delete' | 'maintenance' | 'timeline'
  params: Record<string, string | number | boolean | null | undefined>
}
export interface MemoryTimelineEventPayload {
  event_id: string; event_type: string; category: MemoryTimelineEventCategory; occurred_at: number; chat_id: string
  chat_name: string; title: string; summary: string; object_count: number; key_id?: string; source?: string
  attribution?: string; metadata?: Record<string, unknown>; jump_target: MemoryTimelineJumpTargetPayload
}
export interface MemoryTimelinePayload {
  success: boolean
  chat: Pick<
    MemoryImportChatTargetPayload,
    'chat_id' | 'chat_name' | 'platform' | 'group_id' | 'user_id' | 'account_id' | 'is_group'
  >
  range: { time_start?: number | null; time_end?: number | null; min_time?: number | null; max_time?: number | null }
  items: MemoryTimelineEventPayload[]
  summary: { total: number; by_type: Record<string, number> }
}
export interface MemoryImportResolvePathPayload {
  success?: boolean; alias: string; relative_path: string; resolved_path: string; exists: boolean; is_file: boolean
  is_dir: boolean; error?: string
}
export interface MemoryImportChunkPayload {
  chunk_id: string; index: number; chunk_type: string; status: string; step: string; failed_at: string
  retryable: boolean; error: string; progress: number; content_preview: string; updated_at: number
}
export interface MemoryImportFilePayload {
  file_id: string; name: string; source_kind: string; input_mode: MemoryImportInputMode; status: string
  current_step: string; detected_strategy_type: string; total_chunks: number; done_chunks: number; failed_chunks: number
  cancelled_chunks: number; progress: number; error: string; created_at: number; updated_at: number
  source_path?: string; content_hash?: string; retry_chunk_indexes?: number[]; retry_mode?: string
  chunks?: MemoryImportChunkPayload[]
}
export interface MemoryImportRetrySummary {
  chunk_retry_files?: number; chunk_retry_chunks?: number; file_fallback_files?: number; skipped_files?: number
  parent_task_id?: string; skipped_details?: Array<Record<string, string>>
}
export interface MemoryImportTaskPayload extends MemoryTaskPayload {
  task_id: string; source: string; status: string; current_step: string; total_chunks: number; done_chunks: number
  failed_chunks: number; cancelled_chunks: number; progress: number; error: string; file_count: number
  created_at: number; started_at?: number | null; finished_at?: number | null; updated_at: number
  task_kind?: MemoryImportTaskKind | string; schema_detected?: string; artifact_paths?: Record<string, string>
  rollback_info?: Record<string, unknown>; retry_parent_task_id?: string; retry_summary?: MemoryImportRetrySummary
  cancel_requested_at?: number | null; cancel_origin?: MemoryImportCancelOrigin | ''; params?: Record<string, unknown>
  files?: MemoryImportFilePayload[]
}
export interface MemoryImportTaskListPayload {
  success: boolean; items: MemoryImportTaskPayload[]; count?: number; settings?: MemoryImportSettings
}
export interface MemoryImportTaskDetailPayload { success: boolean; task?: MemoryImportTaskPayload; error?: string }
export interface MemoryImportChunkListPayload {
  success: boolean; task_id?: string; file_id?: string; offset?: number; limit?: number; total?: number
  items?: MemoryImportChunkPayload[]; error?: string
}
export interface MemoryImportActionPayload { success: boolean; task?: MemoryImportTaskPayload; error?: string }
export type MemoryBundleContentLevel = 'knowledge' | 'full'
export type MemoryBundleSelectorType = 'all' | 'source' | 'chat' | 'import_task' | 'package' | 'image'
export interface MemoryBundleManifestPayload {
  format: string; format_version: number; created_at: string; content_level: MemoryBundleContentLevel
  content_digest: string
  package: { id: string; version: string; name: string; description?: string; author?: string }
  selector: { type: MemoryBundleSelectorType; values?: string[]; precision?: string }
  counts: Record<string, number>; components: string[]; embedding_fingerprint?: Record<string, unknown> | null
}
export interface MemoryBundleExportPayload {
  preview?: boolean; uncompressed_size?: number; success: boolean; file_name?: string; path?: string
  manifest?: MemoryBundleManifestPayload; counts?: Record<string, number>; size?: number; error?: string
}
export interface MemoryBundleImportPayload {
  images?: {
    assets: number; occurrences: number; content_status: string; retrieval_status: string; retrieval_message?: string
  }
  vectors?: { images_imported?: number }; success: boolean; already_installed?: boolean; installation_id?: string
  package?: MemoryBundleManifestPayload['package']; content_level?: MemoryBundleContentLevel; mode?: 'merge' | 'restore'
  scope_type?: 'global' | 'chat'; chat_id?: string; inserted?: Record<string, number>; mapped_paragraphs?: number
  error?: string
}
export interface MemoryBundleInstallationPayload {
  images?: { assets: number; occurrences: number; ready: number; content_status: string; retrieval_status: string }
  installation_id: string; package_id: string; version: string; name: string; content_level: MemoryBundleContentLevel
  content_digest: string; scope_type: 'global' | 'chat'; scope_key: string; chat_id?: string | null; status: string
  installed_at: number; updated_at: number; paragraph_count: number
}
export interface MemoryBundleListPayload {
  success: boolean; items: MemoryBundleInstallationPayload[]; count: number; error?: string
}
export interface MemoryBundleUninstallPayload {
  success: boolean; installation_id?: string; removed_memories?: boolean; removed?: Record<string, number>
  retained_shared?: Record<string, number>
  removed_vectors?: { paragraphs: number; graph: number }
  message?: string; error?: string
}
export interface MemoryTuningProfilePayload {
  success: boolean; profile?: Record<string, unknown>; runtime_profile?: Record<string, unknown>
  persistable_profile?: Record<string, unknown>; settings?: Record<string, unknown>; toml?: string
}
export interface MemoryDeleteCountsPayload {
  relations?: number; paragraphs?: number; entities?: number; sources?: number; requested_sources?: number
  matched_sources?: number; [key: string]: number | undefined
}
export interface MemoryDeletePreviewItemPayload {
  item_type: string; item_hash: string; item_key?: string; label?: string; preview?: string; source?: string
}
export interface MemoryDeleteRequestPayload {
  mode: string; selector: Record<string, unknown> | string; reason?: string; requested_by?: string
}
export interface MemoryDeletePreviewPayload {
  success: boolean; mode: string; selector: Record<string, unknown> | string; counts: MemoryDeleteCountsPayload
  sources: string[]; items: MemoryDeletePreviewItemPayload[]; item_count: number; dry_run?: boolean
  requested_source_count?: number; matched_source_count?: number; vector_ids?: string[]; error?: string
}
export interface MemoryDeleteExecutePayload {
  success: boolean; mode: string; operation_id: string; counts: MemoryDeleteCountsPayload; sources: string[]
  deleted_count: number; deleted_entity_count: number; deleted_relation_count: number; deleted_paragraph_count: number
  deleted_source_count: number; deleted_vector_count?: number; requested_source_count?: number
  matched_source_count?: number; error?: string; deleted?: boolean | number
}
export interface MemoryDeleteOperationItemPayload {
  item_type: string; item_hash: string; item_key?: string; payload?: Record<string, unknown>; created_at?: number
}
export interface MemoryDeleteOperationPayload {
  operation_id: string; mode: string; selector?: Record<string, unknown> | string; reason?: string | null
  requested_by?: string | null; status?: string; created_at?: number; restored_at?: number | null
  summary?: Record<string, unknown>; items?: MemoryDeleteOperationItemPayload[]
}
export type MemoryDeleteOperationListPayload = ListPayload<MemoryDeleteOperationPayload>
export interface MemoryDeleteOperationDetailPayload {
  success: boolean; operation?: MemoryDeleteOperationPayload | null; error?: string
}
export interface MemoryCorrectionRequestPayload {
  request_text: string; targets?: { type: 'paragraph' | 'relation'; id: string }[]; scope?: string; person_id?: string
  person_keyword?: string; chat_id?: string; limit?: number; requested_by?: string; reason?: string
}
export interface MemoryCorrectionExecuteRequestPayload {
  plan_id: string; confirmed?: boolean; requested_by?: string; reason?: string
}
export interface MemoryCorrectionRollbackRequestPayload { requested_by?: string; reason?: string }
export type MemoryCorrectionScope = 'person_profile' | 'memory' | (string & {})
export type MemoryCorrectionTargetType = 'paragraph' | 'relation' | (string & {})
export type MemoryCorrectionAction =
  | 'mark_superseded'
  | 'ingest_text'
  | 'refresh_person_profile'
  | (string & {})
export type MemoryCorrectionStatus =
  | 'awaiting_confirmation'
  | 'executing'
  | 'executed'
  | 'failed'
  | 'rolled_back'
  | 'rollback_failed'
  | (string & {})
export interface MemoryCorrectionRelationPayload {
  subject: string; predicate: string; object: string; confidence: number
}
export type MemoryCorrectionRelationCascadeAction = 'mark_inactive' | 'mark_stale_evidence' | 'skipped_protected'
export type MemoryCorrectionEntityCascadeAction = 'record_impact_only'
export interface MemoryCorrectionStaleMarkPayload {
  paragraph_hash: string; relation_hash: string; query_tool_id: string; task_id?: number | null; reason: string
  source_type: string; source_id: string; source_operation_id: string; created_at?: number | null
  updated_at?: number | null
}
export interface MemoryCorrectionRelationCascadePayload {
  paragraph_hash: string; relation_hash: string; action: MemoryCorrectionRelationCascadeAction; reason: string
  source_reason?: string; subject: string; predicate: string; object: string; is_pinned?: boolean
  protected_until?: number | null; is_inactive?: boolean; inactive_since?: number | null; preview_only?: boolean
  source_operation_id?: string; previous_metadata?: Record<string, unknown>; updated_metadata?: Record<string, unknown>
  previous_is_inactive?: boolean; previous_inactive_since?: number | null
  written_mark?: MemoryCorrectionStaleMarkPayload | null
}
export interface MemoryCorrectionEntityCascadePayload {
  paragraph_hash: string; entity_hash: string; action: MemoryCorrectionEntityCascadeAction; reason: string; name: string
  type: string; preview_only?: boolean
}
export interface MemoryCorrectionCascadeCountsPayload {
  relations: number; relations_mark_inactive: number; relations_mark_stale_evidence: number
  relations_skipped_protected: number; entities: number
}
export interface MemoryCorrectionCascadePreviewPayload {
  relations: MemoryCorrectionRelationCascadePayload[]; entities: MemoryCorrectionEntityCascadePayload[]
  counts: MemoryCorrectionCascadeCountsPayload
}
export interface MemoryCorrectionStaleMarkSnapshotPayload {
  paragraph_hash: string; relation_hash: string; source_type: string; source_id: string; source_operation_id: string
  previous_mark?: MemoryCorrectionStaleMarkPayload | null; written_mark?: MemoryCorrectionStaleMarkPayload | null
}
export interface MemoryCorrectionTargetCascadePayload {
  relations_marked_inactive: MemoryCorrectionRelationCascadePayload[]
  relations_marked_stale: MemoryCorrectionRelationCascadePayload[]
  relations_skipped: MemoryCorrectionRelationCascadePayload[]; impacted_entities: MemoryCorrectionEntityCascadePayload[]
  stale_mark_snapshots: MemoryCorrectionStaleMarkSnapshotPayload[]
}
export type MemoryCorrectionStaleRollbackAction =
  | 'deleted'
  | 'restored'
  | 'skipped_due_to_source_mismatch'
  | 'already_missing'
  | 'restore_failed'
  | 'invalid_target'
export interface MemoryCorrectionStaleMarkRollbackPayload {
  success: boolean; action: MemoryCorrectionStaleRollbackAction; paragraph_hash: string; relation_hash: string
  before?: MemoryCorrectionStaleMarkPayload; after?: MemoryCorrectionStaleMarkPayload | null
  current?: MemoryCorrectionStaleMarkPayload
  expected_source?: { source_type: string; source_id: string; source_operation_id: string }
  error?: string
}
export interface MemoryCorrectionCandidatePayload {
  candidate_id: string; target_type: MemoryCorrectionTargetType; evidence_type: string; hash: string; content: string
  source: string; metadata: Record<string, unknown>; score?: number | null
}
export interface MemoryCorrectionMarkSupersededOperationPayload {
  action: 'mark_superseded'; candidate_id: string; target_type: MemoryCorrectionTargetType; hash: string; reason: string
  valid_to?: number | null
}
export interface MemoryCorrectionIngestTextOperationPayload {
  action: 'ingest_text'; text: string; source_type: string; chat_id: string; person_ids: string[]
  participants: string[]; tags: string[]; relations: MemoryCorrectionRelationPayload[]; valid_from?: number | null
  reason: string
}
export interface MemoryCorrectionRefreshPersonProfileOperationPayload {
  action: 'refresh_person_profile'; person_id: string
}
export type MemoryCorrectionOperationPayload =
  | MemoryCorrectionMarkSupersededOperationPayload
  | MemoryCorrectionIngestTextOperationPayload
  | MemoryCorrectionRefreshPersonProfileOperationPayload
  | {
      action: MemoryCorrectionAction
      reason?: string
    }
export interface MemoryCorrectionPlanContentPayload {
  scope: MemoryCorrectionScope; request_text: string; person_id: string; chat_id: string; confidence: number
  risk_level: string; reason: string; operations: MemoryCorrectionOperationPayload[]
}
export interface MemoryCorrectionPreviewContentPayload {
  request_text: string; scope: MemoryCorrectionScope; person_id: string; person_keyword: string; chat_id: string
  candidates: MemoryCorrectionCandidatePayload[]; operations: MemoryCorrectionOperationPayload[]
  cascade_preview?: MemoryCorrectionCascadePreviewPayload; requires_confirmation: boolean; confirm_threshold: number
  reason: string
}
export interface MemoryCorrectionAttemptPayload {
  status: string; started_at?: number; finished_at?: number; requested_by?: string; reason?: string
  recovered_from_stale_executing?: boolean
}
export interface MemoryCorrectionIngestResultPayload {
  operation: MemoryCorrectionIngestTextOperationPayload; result: Record<string, unknown>
}
export interface MemoryCorrectionSupersededTargetPayload {
  target_type: MemoryCorrectionTargetType; hash: string; previous_metadata: Record<string, unknown>
  previous_is_inactive?: boolean; previous_inactive_since?: number | null
  cascade?: MemoryCorrectionTargetCascadePayload
}
export interface MemoryCorrectionExecutionPayload {
  success?: boolean; stored_ids?: string[]; ingest_results?: MemoryCorrectionIngestResultPayload[]
  superseded_targets?: MemoryCorrectionSupersededTargetPayload[]; refreshed_profiles?: Array<Record<string, unknown>>
  changed_at?: number; changed_by?: string; reason?: string; attempt?: MemoryCorrectionAttemptPayload
  rollback?: MemoryCorrectionRollbackResultPayload; error?: string
}
export interface MemoryCorrectionRollbackItemPayload { type: string; result: Record<string, unknown> }
export interface MemoryCorrectionRestoredTargetPayload { target_type: MemoryCorrectionTargetType; hash: string }
export interface MemoryCorrectionRestoreFailurePayload {
  target_type: MemoryCorrectionTargetType; hash: string; error: string
}
export interface MemoryCorrectionRollbackResultPayload {
  success: boolean; stored_ids_deleted?: string[]; stored_ids_delete_requested?: string[]
  new_relations_deactivated: string[]; restored_targets: MemoryCorrectionRestoredTargetPayload[]
  restore_failures?: MemoryCorrectionRestoreFailurePayload[]
  stale_marks_deleted?: MemoryCorrectionStaleMarkRollbackPayload[]
  stale_marks_restored?: MemoryCorrectionStaleMarkRollbackPayload[]
  stale_marks_skipped?: MemoryCorrectionStaleMarkRollbackPayload[]; items: MemoryCorrectionRollbackItemPayload[]
  requested_by: string; reason: string; error?: string
}
export interface MemoryCorrectionPlanPayload {
  plan_id: string; request_text: string; scope: MemoryCorrectionScope; target_person_id: string; target_chat_id: string
  status: MemoryCorrectionStatus; confidence: number; plan: MemoryCorrectionPlanContentPayload
  preview: MemoryCorrectionPreviewContentPayload; execution: MemoryCorrectionExecutionPayload; created_at: number
  updated_at: number; executed_at?: number | null; requested_by: string; reason: string
}
export interface MemoryCorrectionPreviewPayload {
  success: boolean; plan_id?: string; plan?: MemoryCorrectionPlanPayload | null
  preview?: MemoryCorrectionPreviewContentPayload; requires_confirmation?: boolean; raw_plan?: Record<string, unknown>
  candidates?: MemoryCorrectionCandidatePayload[]; request_text?: string; error?: string
}
export interface MemoryCorrectionExecutePayload {
  success: boolean; plan?: MemoryCorrectionPlanPayload | null; execution?: MemoryCorrectionExecutionPayload
  requires_confirmation?: boolean; error?: string
}
export type MemoryCorrectionPlanListPayload = ListPayload<MemoryCorrectionPlanPayload>
export interface MemoryCorrectionPlanDetailPayload {
  success: boolean; plan?: MemoryCorrectionPlanPayload | null; error?: string
}
export interface MemoryCorrectionRollbackPayload {
  success: boolean; plan?: MemoryCorrectionPlanPayload | null; rollback?: MemoryCorrectionRollbackResultPayload
  error?: string
}
export interface MemoryFeedbackAffectedCountsPayload {
  relations?: number; stale_paragraphs?: number; episode_sources?: number; profile_person_ids?: number
  correction_paragraphs?: number; corrected_relations?: number
}
export interface MemoryFeedbackActionLogPayload {
  id: number; task_id: number; query_tool_id: string; action_type: string; target_hash: string; reason?: string
  before_payload?: Record<string, unknown>; after_payload?: Record<string, unknown>; created_at?: number
}
export interface MemoryFeedbackCorrectionSummaryPayload {
  task_id: number; query_tool_id: string; session_id: string; query_text: string; query_timestamp?: number
  task_status: string; decision: string; decision_confidence: number; feedback_message_count: number
  rollback_status: string; affected_counts: MemoryFeedbackAffectedCountsPayload; created_at?: number
  updated_at?: number
}
export interface MemoryFeedbackCorrectionDetailTaskPayload extends MemoryFeedbackCorrectionSummaryPayload {
  query_snapshot?: Record<string, unknown>; decision_payload?: Record<string, unknown>
  rollback_plan_summary?: Record<string, unknown>; rollback_result?: Record<string, unknown>; rollback_error?: string
  rollback_requested_by?: string; rollback_reason?: string; rollback_requested_at?: number; rolled_back_at?: number
  action_logs?: MemoryFeedbackActionLogPayload[]
}
export type MemoryFeedbackCorrectionListPayload = ListPayload<MemoryFeedbackCorrectionSummaryPayload>
export interface MemoryFeedbackCorrectionDetailPayload {
  success: boolean; task?: MemoryFeedbackCorrectionDetailTaskPayload | null; error?: string
}
export interface MemoryFeedbackCorrectionRollbackPayload {
  success: boolean; already_rolled_back?: boolean; result?: Record<string, unknown>
  task?: MemoryFeedbackCorrectionDetailTaskPayload | null; error?: string
}
export interface MemorySourceItemPayload {
  source: string; count?: number
  /** 该来源下的段落数；后端由 count 归一化后回填 */
  paragraph_count?: number
  last_updated?: number | null
  /** 来源类型（chat_summary / chat_stream / chat_history / person_fact），由后端按来源前缀解析 */
  source_kind?: string
  /** 来源对应的聊天流 session_id；人物事实等非聊天流来源为空串 */
  chat_id?: string
  /** 来源对应的聊天流实际名称；无法识别时为空串 */
  chat_name?: string
  /** 人物事实来源对应的 person_id；非人物事实来源为空串 */
  person_id?: string
  /** 人物事实来源对应的可读姓名；查不到时为空串 */
  person_name?: string
  episode_rebuild_blocked?: boolean; [key: string]: unknown
}
export interface MemorySourceListPayload { success: boolean; items: MemorySourceItemPayload[]; count: number }
export interface MemoryEpisodeItemPayload extends Record<string, unknown> {
  episode_id?: string; id?: string; title?: string; summary?: string; content?: string; source?: string
  person_id?: string; person_name?: string; time_start?: number | null; time_end?: number | null
  created_at?: number | null; updated_at?: number | null
}
export interface MemoryEpisodeParagraphPayload extends Record<string, unknown> {
  hash?: string; content?: string; preview?: string; source?: string; created_at?: number | null
  updated_at?: number | null
}
export type MemoryEpisodeListPayload = ListPayload<MemoryEpisodeItemPayload>
export interface MemoryEpisodeDetailPayload {
  success: boolean
  episode?: MemoryEpisodeItemPayload & { paragraphs?: MemoryEpisodeParagraphPayload[] }
  error?: string
}
export interface MemoryEpisodeStatusPayload extends Record<string, unknown> {
  success: boolean; counts?: Record<string, number>; running?: Array<Record<string, unknown>>
  failed?: Array<Record<string, unknown>>; error?: string
}
export interface MemoryEpisodeMigrationBackfillPayload {
  success: boolean; error?: string; dry_run: boolean; candidates: number; discarded: number; active_skipped: number
  by_status: Record<string, number>; sample_sources: string[]
}
export interface MemoryEpisodeActionPayload extends Record<string, unknown> {
  success: boolean; error?: string; detail?: string; processed?: number; rebuilt?: number; failed?: number
  unfinished?: number; failures?: Array<{ source?: string; error?: string; reason?: string }>
  unfinished_items?: Array<{ source?: string; error?: string; reason?: string }>
}
export interface MemoryProfileItemPayload extends Record<string, unknown> {
  person_id: string; person_name?: string
  /** 平台侧用户昵称（来自 PersonInfo），用于检索与展示 */
  user_nickname?: string
  /** 群名片列表（来自 PersonInfo），用于检索与展示 */
  group_cardname_list?: string[]
  profile_version?: number; profile_text?: string; updated_at?: number | null; expires_at?: number | null
  source_note?: string; has_manual_override?: boolean; manual_override?: Record<string, unknown> | string | null
}
export type MemoryProfileListPayload = ListPayload<MemoryProfileItemPayload>
export interface MemoryProfileQueryPayload extends Record<string, unknown> {
  success?: boolean; profile?: MemoryProfileItemPayload | Record<string, unknown>; person_id?: string
  profile_text?: string; uncertain_fact_count?: number; evidence?: Array<Record<string, unknown>>; error?: string
}
export interface MemoryProfileEvidenceItemPayload extends Record<string, unknown> {
  evidence_key?: string; evidence_type?: string; hash?: string; content?: string; source?: string; source_type?: string
  metadata?: Record<string, unknown>; score?: number | null; confidence?: number | null; correction_mode?: string
  deletable?: boolean; not_deletable_reason?: string
}
export interface MemoryProfileEvidencePayload extends Record<string, unknown> {
  success: boolean; person_id?: string; uncertain_fact_count?: number; person_name?: string; profile_text?: string
  auto_profile_text?: string; profile_version?: number; updated_at?: number | null; expires_at?: number | null
  profile_source?: string; has_manual_override?: boolean; manual_override_text?: string
  evidence?: MemoryProfileEvidenceItemPayload[]; evidence_count?: number; error?: string
}
export interface MemoryProfileEvidenceCorrectPayload extends Record<string, unknown> {
  success: boolean; person_id?: string; evidence?: MemoryProfileEvidenceItemPayload
  delete_result?: Record<string, unknown>; operation_id?: string; refreshed_profile?: Record<string, unknown>
  refreshed_evidence?: MemoryProfileEvidencePayload; error?: string
}
export interface MemoryProfileOverridePayload extends Record<string, unknown> {
  success: boolean; override?: Record<string, unknown>; deleted?: boolean; person_id?: string; error?: string
}
export interface MemoryProfileAliasesPayload extends Record<string, unknown> {
  success: boolean; person_id?: string; primary_name?: string; derived_aliases?: string[]; suggested_aliases?: string[]
  manual_aliases?: string[]; effective_aliases?: string[]; has_override?: boolean
  override?: Record<string, unknown> | null; refresh_queued?: boolean; deleted?: boolean; error?: string
}
export interface MemoryMaintenanceItemPayload extends Record<string, unknown> {
  hash?: string; relation_hash?: string; subject?: string; predicate?: string; object?: string; text?: string
  deleted_at?: number | null; updated_at?: number | null; source?: string
}
export type MemoryRecycleBinPayload = ListPayload<MemoryMaintenanceItemPayload>
export interface MemoryMaintenanceActionPayload extends Record<string, unknown> {
  success: boolean; detail?: string; error?: string
}
export type MemoryVectorSpace = VectorSpace
export interface MemoryImageStatsPayload {
  storage_bytes?: number; asset_count: number; occurrence_count: number; observation_count: number; link_count: number
  ready_vector_count: number; pending_job_count: number; failed_job_count: number; pending_description_count: number
  failed_description_count: number; pending_unbound_description_count: number
}
export interface MemoryImageAssetPayload {
  asset_id: string; content_hash: string; mime_type: string; byte_size: number; width: number; height: number
  status: string; created_at: number; updated_at: number; occurrence_count: number; latest_occurrence_at?: number | null
}
export interface MemoryImageOccurrencePayload {
  occurrence_id: string; asset_id: string; source_kind: string; scope_type: string; chat_id: string; chat_name?: string
  message_id: string; component_path: string; occurred_at?: number | null; installation_id: string; status: string
}
export interface MemoryImageObservationPayload {
  observation_id: string; occurrence_id: string; text: string; source_kind: string; confirm_status: string
  version: number
}
export interface MemoryImageLinkPayload {
  evidence_json?: string; link_id: string; occurrence_id: string; target_type: string; target_id: string
  link_kind: string
  memory?: { target_type: string; target_id: string; content: string } | null
}
export interface MemoryImageStatusPayload {
  index_progress?: { total: number; ready: number; remaining: number }
  recovery?: { removed_files: number; issues: Array<{ storage_key: string; error: string }> }; success: boolean
  enabled?: boolean; status?: string; message?: string; generation?: number; dimension?: number
  fingerprint?: Record<string, unknown>; stats?: MemoryImageStatsPayload; error?: string
}
export interface MemoryImageListPayload extends MemoryImageStatusPayload { items?: MemoryImageAssetPayload[] }
export interface MemoryImageChatSummaryPayload { chat_id: string; chat_name: string; asset_count: number }
export interface MemoryImageDetailPayload {
  success: boolean; asset?: MemoryImageAssetPayload; occurrences?: MemoryImageOccurrencePayload[]
  observations?: MemoryImageObservationPayload[]; links?: MemoryImageLinkPayload[]; error?: string
}
export interface MemoryImageBackfillPayload {
  counts: Record<string, number>
  items: Array<{
    record_id: number; message_id?: string; component_path?: string; chat_name?: string; category: string
    error?: string
  }>
  upper_id?: number | null; success: boolean; scanned_messages: number; processed_messages: number
  failed_messages: number; next_before_id?: number | null
}
export interface MemoryBundlePreviewPayload {
  success: boolean; error?: string; size: number; counts: Record<string, number>
  images: { vector_compatible: boolean; has_vectors: boolean; runtime_status: string; missing_resources: number }
}
export interface MemoryImageJobPayload {
  kind: string; id: string; asset_id: string; status: string; attempt_count: number; last_error: string
  updated_at: number; lease_until: number
}
export interface ImageWritebackJob {
  session_id: string; message_id: string; chat_name: string; status: string; attempts: number; last_error: string
}
export interface MemoryImageSearchPayload {
  success: boolean; status: string; timings_ms: Record<string, number>; related_memory_count: number
  hits: Array<{
    asset_id: string; similarity: number; match_kind: string; width: number; height: number
    occurrences: MemoryImageOccurrencePayload[]; observations: MemoryImageObservationPayload[]
    related_memories: Array<{ content: string }>
  }>
}

function postImport(path: string, payload: Record<string, unknown>): Promise<MemoryImportActionPayload> { return postJson(path, payload) }
function maintainMemory(
  path: string,
  payload: { target: string; hours?: number }
): Promise<MemoryMaintenanceActionPayload> {
  return postJson(path, payload)
}
export async function searchMemoryRecords(options: {
  query?: string; types?: MemoryRecordType[]; limit?: number; includeInactive?: boolean
} = {}): Promise<MemoryRecordSearchPayload> {
  return getJson(withQuery('/records/search', {
    query: options.query ?? '',
    types: (options.types ?? []).join(','),
    limit: options.limit ?? 80,
    include_inactive: options.includeInactive ?? false,
  }))
}
export async function getMemoryRecordContext(
  recordType: MemoryRecordType,
  recordId: string,
  limit: number = 50
): Promise<MemoryRecordContextPayload> {
  return getJson(withQuery(`/records/${encodeURIComponent(recordType)}/${encodeURIComponent(recordId)}`, { limit }))
}
export async function createMemoryFact(payload: MemoryFactWritePayload): Promise<MemoryFactActionPayload> { return postJson('/facts', payload) }
export async function updateMemoryFact(
  claimId: string,
  payload: MemoryFactWritePayload
): Promise<MemoryFactActionPayload> {
  return patchJson(`/facts/${encodeURIComponent(claimId)}`, {
    fact_key: payload.fact_key, value_text: payload.value_text, polarity: payload.polarity,
    cardinality: payload.cardinality, stability: payload.stability, profile_section: payload.profile_section,
    authority: payload.authority, confidence: payload.confidence, valid_from: payload.valid_from,
    valid_to: payload.valid_to, reason: payload.reason, updated_by: payload.updated_by,
  })
}
export async function retractMemoryFact(claimId: string, reason: string): Promise<MemoryFactActionPayload> {
  return postJson(`/facts/${encodeURIComponent(claimId)}/retract`, { reason, requested_by: 'knowledge_base' })
}
export async function restoreMemoryFact(claimId: string, reason: string): Promise<MemoryFactActionPayload> {
  return postJson(`/facts/${encodeURIComponent(claimId)}/restore`, { reason, requested_by: 'knowledge_base' })
}
export async function getMemoryGraph(limit: number = 120): Promise<MemoryGraphPayload> { return getJson(withQuery('/graph', { limit })) }
export async function getMemoryGraphSearch(query: string, limit: number = 50): Promise<MemoryGraphSearchPayload> {
  return getJson(withQuery('/graph/search', { query, limit }))
}
export async function getMemoryGraphNodeDetail(nodeId: string, options?: {
  relationLimit?: number; paragraphLimit?: number; evidenceNodeLimit?: number
}): Promise<MemoryGraphNodeDetailPayload> {
  return getJson(withQuery('/graph/node-detail', {
    node_id: nodeId,
    relation_limit: options?.relationLimit ?? 20,
    paragraph_limit: options?.paragraphLimit ?? 20,
    evidence_node_limit: options?.evidenceNodeLimit ?? 80,
  }))
}
export async function getMemoryGraphEdgeDetail(
  source: string,
  target: string,
  options?: { paragraphLimit?: number; evidenceNodeLimit?: number }
): Promise<MemoryGraphEdgeDetailPayload> {
  return getJson(withQuery('/graph/edge-detail', {
    source,
    target,
    paragraph_limit: options?.paragraphLimit ?? 20,
    evidence_node_limit: options?.evidenceNodeLimit ?? 80,
  }))
}
export async function getMemoryGraphParagraphDetail(
  paragraphHash: string,
  options?: { evidenceNodeLimit?: number }
): Promise<MemoryGraphParagraphDetailResponsePayload> {
  return getJson(withQuery('/graph/paragraph-detail', {
    paragraph_hash: paragraphHash,
    evidence_node_limit: options?.evidenceNodeLimit ?? 80,
  }))
}
export async function previewMemoryDelete(payload: MemoryDeleteRequestPayload): Promise<MemoryDeletePreviewPayload> { return postJson('/delete/preview', payload) }
export async function executeMemoryDelete(payload: MemoryDeleteRequestPayload): Promise<MemoryDeleteExecutePayload> { return postJson('/delete/execute', payload) }
export async function restoreMemoryDelete(payload: {
  operation_id: string; mode?: string; selector?: Record<string, unknown> | string
  reason?: string; requested_by?: string
}): Promise<Record<string, unknown>> {
  return postJson('/delete/restore', payload)
}
export async function getMemoryDeleteOperations(
  limit: number = 20,
  mode: string = ''
): Promise<MemoryDeleteOperationListPayload> {
  // trim 只决定是否追加；写入的是未 trim 的原值
  return getJson(withQuery('/delete/operations', { limit, mode: mode.trim() ? mode : undefined }))
}
export async function getMemoryDeleteOperation(operationId: string): Promise<MemoryDeleteOperationDetailPayload> {
  return getJson(`/delete/operations/${encodeURIComponent(operationId)}`)
}
export async function previewMemoryCorrection(
  payload: MemoryCorrectionRequestPayload
): Promise<MemoryCorrectionPreviewPayload> {
  const body = { ...payload }
  if (body.limit === undefined) delete body.limit
  return postJson('/corrections/preview', body)
}
export async function executeMemoryCorrection(
  payload: MemoryCorrectionExecuteRequestPayload
): Promise<MemoryCorrectionExecutePayload> {
  return postJson('/corrections/execute', payload)
}
export async function getMemoryCorrectionPlans(options?: {
  limit?: number; status?: string; scope?: string
}): Promise<MemoryCorrectionPlanListPayload> {
  return getJson(withQuery('/corrections/plans', {
    limit: options?.limit ?? 50,
    status: options?.status?.trim() || undefined,
    scope: options?.scope?.trim() || undefined,
  }))
}
export async function getMemoryCorrectionPlan(planId: string): Promise<MemoryCorrectionPlanDetailPayload> {
  return getJson(`/corrections/plans/${encodeURIComponent(planId)}`)
}
export async function rollbackMemoryCorrectionPlan(
  planId: string,
  payload: MemoryCorrectionRollbackRequestPayload
): Promise<MemoryCorrectionRollbackPayload> {
  return postJson(`/corrections/plans/${encodeURIComponent(planId)}/rollback`, payload)
}
export async function getMemoryFeedbackCorrections(options?: {
  limit?: number; status?: string; rollbackStatus?: string; query?: string
}): Promise<MemoryFeedbackCorrectionListPayload> {
  return getJson(withQuery('/feedback-corrections', {
    limit: options?.limit ?? 50,
    status: options?.status?.trim() || undefined,
    rollback_status: options?.rollbackStatus?.trim() || undefined,
    query: options?.query?.trim() || undefined,
  }))
}
export async function getMemoryFeedbackCorrection(taskId: number): Promise<MemoryFeedbackCorrectionDetailPayload> { return getJson(`/feedback-corrections/${taskId}`) }
export async function rollbackMemoryFeedbackCorrection(
  taskId: number,
  payload: { requested_by?: string; reason?: string }
): Promise<MemoryFeedbackCorrectionRollbackPayload> {
  return postJson(`/feedback-corrections/${taskId}/rollback`, payload)
}
export async function getMemorySources(): Promise<MemorySourceListPayload> { return getJson('/sources') }
export async function getMemoryTimeline(options: {
  chatId: string; timeStart?: number; timeEnd?: number; types?: string[]; limit?: number
}): Promise<MemoryTimelinePayload> {
  const cleanTypes = (options.types ?? []).map((item) => item.trim()).filter(Boolean)
  return getJson(withQuery('/timeline', {
    chat_id: options.chatId,
    limit: options.limit ?? 100,
    time_start: options.timeStart,
    time_end: options.timeEnd,
    types: cleanTypes.length > 0 ? cleanTypes.join(',') : undefined,
  }))
}
export async function getMemoryEpisodes(options?: {
  query?: string; limit?: number; source?: string; personId?: string
  platform?: string; userId?: string; timeStart?: number; timeEnd?: number
}): Promise<MemoryEpisodeListPayload> {
  // 文本筛选项缺省时仍写入空字符串；时间只有 !== undefined 才写入（0 要保留）
  return getJson(withQuery('/episodes', {
    query: options?.query ?? '',
    limit: options?.limit ?? 20,
    source: options?.source ?? '',
    person_id: options?.personId ?? '',
    platform: options?.platform ?? '',
    user_id: options?.userId ?? '',
    time_start: options?.timeStart,
    time_end: options?.timeEnd,
  }))
}
export async function getMemoryEpisode(episodeId: string): Promise<MemoryEpisodeDetailPayload> { return getJson(`/episodes/${encodeURIComponent(episodeId)}`) }
export async function rebuildMemoryEpisodes(payload: {
  source?: string; sources?: string[]; all?: boolean
}): Promise<MemoryEpisodeActionPayload> {
  return postJson('/episodes/rebuild', payload)
}
export async function getMemoryEpisodeStatus(limit: number = 20): Promise<MemoryEpisodeStatusPayload> { return getJson(withQuery('/episodes/status', { limit })) }
export async function getMemoryEpisodeMigrationBackfill(): Promise<MemoryEpisodeMigrationBackfillPayload> { return getJson('/episodes/migration-backfill') }
export async function discardMemoryEpisodeMigrationBackfill(): Promise<MemoryEpisodeMigrationBackfillPayload> { return postJson('/episodes/migration-backfill/discard') }
export async function processMemoryEpisodePending(payload: {
  limit?: number; max_retry?: number
}): Promise<MemoryEpisodeActionPayload> {
  return postJson('/episodes/process-pending', payload)
}
export async function getMemoryProfiles(limit: number = 50): Promise<MemoryProfileListPayload> { return getJson(withQuery('/profiles', { limit })) }
export async function searchMemoryProfiles(options: {
  personId?: string; personKeyword?: string; platform?: string; userId?: string; limit?: number
}): Promise<MemoryProfileListPayload> {
  return getJson(withQuery('/profiles/search', {
    person_id: options.personId ?? '',
    person_keyword: options.personKeyword ?? '',
    platform: options.platform ?? '',
    user_id: options.userId ?? '',
    limit: options.limit ?? 50,
  }))
}
export async function queryMemoryProfile(options: {
  personId?: string; personKeyword?: string; platform?: string; userId?: string
  limit?: number; forceRefresh?: boolean
}): Promise<MemoryProfileQueryPayload> {
  return getJson(withQuery('/profiles/query', {
    person_id: options.personId ?? '',
    person_keyword: options.personKeyword ?? '',
    platform: options.platform ?? '',
    user_id: options.userId ?? '',
    limit: options.limit ?? 12,
    force_refresh: options.forceRefresh ? 'true' : 'false',
  }))
}
export async function setMemoryProfileOverride(payload: {
  person_id: string; override_text: string; updated_by?: string; source?: string
}): Promise<MemoryProfileOverridePayload> {
  return postJson('/profiles/override', payload)
}
export async function deleteMemoryProfileOverride(personId: string): Promise<MemoryProfileOverridePayload> {
  return deleteJson(`/profiles/override/${encodeURIComponent(personId)}`)
}
export async function getMemoryProfileAliases(personId: string): Promise<MemoryProfileAliasesPayload> {
  return getJson(`/profiles/${encodeURIComponent(personId)}/aliases`)
}
export async function setMemoryProfileAliases(payload: {
  person_id: string; aliases: string[]; updated_by?: string; source?: string
}): Promise<MemoryProfileAliasesPayload> {
  return putJson(`/profiles/${encodeURIComponent(payload.person_id)}/aliases`, {
    aliases: payload.aliases,
    updated_by: payload.updated_by,
    source: payload.source,
  })
}
export async function deleteMemoryProfileAliases(personId: string): Promise<MemoryProfileAliasesPayload> {
  return deleteJson(`/profiles/${encodeURIComponent(personId)}/aliases`)
}
export async function getMemoryProfileEvidence(options: {
  personId: string; limit?: number; forceRefresh?: boolean
}): Promise<MemoryProfileEvidencePayload> {
  return getJson(withQuery(`/profiles/${encodeURIComponent(options.personId)}/evidence`, {
    limit: options.limit ?? 12,
    force_refresh: options.forceRefresh ? 'true' : 'false',
  }))
}
export async function correctMemoryProfileEvidence(payload: {
  person_id: string; evidence_type: string; hash: string; requested_by?: string
  reason?: string; refresh?: boolean; limit?: number
}): Promise<MemoryProfileEvidenceCorrectPayload> {
  return postJson(`/profiles/${encodeURIComponent(payload.person_id)}/evidence/correct`, {
    evidence_type: payload.evidence_type, hash: payload.hash,
    requested_by: payload.requested_by ?? 'knowledge_base',
    reason: payload.reason ?? 'profile_evidence_correction',
    refresh: payload.refresh ?? true, limit: payload.limit ?? 12,
  })
}
export async function getMemoryRecycleBin(limit: number = 50): Promise<MemoryRecycleBinPayload> { return getJson(withQuery('/maintenance/recycle-bin', { limit })) }
export async function restoreMaintainedMemory(target: string): Promise<MemoryMaintenanceActionPayload> { return maintainMemory('/maintenance/restore', { target }) }
export async function reinforceMemory(target: string): Promise<MemoryMaintenanceActionPayload> { return maintainMemory('/maintenance/reinforce', { target }) }
export async function freezeMemory(target: string): Promise<MemoryMaintenanceActionPayload> { return maintainMemory('/maintenance/freeze', { target }) }
export async function protectMemory(target: string, hours?: number): Promise<MemoryMaintenanceActionPayload> {
  return maintainMemory('/maintenance/protect', hours === undefined ? { target } : { target, hours })
}
export async function getMemoryRuntimeConfig(): Promise<MemoryRuntimeConfigPayload> { return getJson('/runtime/config') }
export async function getMemoryVectorSpaces(): Promise<VectorSpaceList> { return getJson('/runtime/vectors/spaces') }
export async function deleteMemoryVectorSpace(spaceId: string): Promise<{ success: boolean }> {
  return deleteJson(`/runtime/vectors/spaces/${encodeURIComponent(spaceId)}`)
}
export async function refreshMemoryRuntimeSelfCheck(): Promise<MemoryRuntimeSelfCheckPayload> { return postJson('/runtime/self-check/refresh') }
export async function rebuildMemoryRuntimeVectors(payload: {
  dry_run?: boolean; batch_size?: number; include_relations?: boolean | null
} = {}): Promise<MemoryVectorRebuildPayload> {
  return postJson('/runtime/vectors/rebuild', payload)
}
export async function getMemoryConfigSchema(): Promise<MemoryConfigSchemaPayload> { return getJson('/config/schema') }
export async function getMemoryConfig(): Promise<MemoryConfigPayload> { return getJson('/config') }
export async function updateMemoryConfig(config: Record<string, unknown>): Promise<{ success: boolean; message?: string }> {
  return putJson('/config', { config })
}
export async function getMemoryConfigRaw(): Promise<MemoryRawConfigPayload> { return getJson('/config/raw') }
export async function updateMemoryConfigRaw(config: string): Promise<{ success: boolean; message?: string }> {
  return putJson('/config/raw', { config })
}
export async function getMemoryImportGuide(): Promise<MemoryImportGuidePayload> { return getJson('/import/guide') }
export async function getMemoryImportSettings(): Promise<MemoryImportSettingsPayload> { return getJson('/import/settings') }
export async function getMemoryImportPathAliases(): Promise<MemoryImportPathAliasesPayload> { return getJson('/import/path-aliases') }
export async function getMemoryImportChatTargets(): Promise<MemoryImportChatTargetsPayload> { return getJson('/import/chat-targets') }
export async function resolveMemoryImportPath(payload: {
  alias: string; relative_path?: string; must_exist?: boolean
}): Promise<MemoryImportResolvePathPayload> {
  return postJson('/import/resolve-path', payload)
}
export async function getMemoryImportTasks(limit: number = 20): Promise<MemoryImportTaskListPayload> { return getJson(withQuery('/import/tasks', { limit })) }
export async function getMemoryImportTask(
  taskId: string,
  includeChunks: boolean = false
): Promise<MemoryImportTaskDetailPayload> {
  return getJson(withQuery(`/import/tasks/${encodeURIComponent(taskId)}`, {
    include_chunks: includeChunks ? 'true' : 'false',
  }))
}
export async function getMemoryImportTaskChunks(
  taskId: string,
  fileId: string,
  offset: number = 0,
  limit: number = 50
): Promise<MemoryImportChunkListPayload> {
  return getJson(withQuery(`/import/tasks/${encodeURIComponent(taskId)}/chunks/${encodeURIComponent(fileId)}`, {
    offset,
    limit,
  }))
}
export async function createMemoryUploadImport(
  files: File[],
  payload: Record<string, unknown>
): Promise<MemoryImportActionPayload> {
  const formData = new FormData()
  files.forEach((file) => {
    formData.append('files', file)
  })
  formData.append('payload_json', JSON.stringify(payload))
  return postJson('/import/upload', formData)
}
export async function createMemoryPasteImport(payload: Record<string, unknown>): Promise<MemoryImportActionPayload> { return postImport('/import/paste', payload) }
export async function createMemoryRawScanImport(payload: Record<string, unknown>): Promise<MemoryImportActionPayload> { return postImport('/import/raw-scan', payload) }
export async function createMemoryLpmmOpenieImport(payload: Record<string, unknown>): Promise<MemoryImportActionPayload> {
  return postImport('/import/lpmm-openie', payload)
}
export async function createMemoryLpmmConvertImport(payload: Record<string, unknown>): Promise<MemoryImportActionPayload> {
  return postImport('/import/lpmm-convert', payload)
}
export async function createMemoryTemporalBackfillImport(
  payload: Record<string, unknown>
): Promise<MemoryImportActionPayload> {
  return postImport('/import/temporal-backfill', payload)
}
export async function createMemoryMaibotMigrationImport(
  payload: Record<string, unknown>
): Promise<MemoryImportActionPayload> {
  return postImport('/import/maibot-migration', payload)
}
export async function cancelMemoryImportTask(taskId: string): Promise<MemoryImportActionPayload> { return postJson(`/import/tasks/${encodeURIComponent(taskId)}/cancel`) }
export async function retryMemoryImportTask(
  taskId: string,
  payload: { overrides?: Record<string, unknown> } = {}
): Promise<MemoryImportActionPayload> {
  return postJson(`/import/tasks/${encodeURIComponent(taskId)}/retry`, payload)
}
export async function exportMemoryBundle(payload: {
  preview?: boolean; include_image_related?: boolean; content_level: MemoryBundleContentLevel
  selector: Record<string, unknown>; include_vectors?: boolean
  package: { id?: string; version: string; name: string; description?: string; author?: string }
}): Promise<MemoryBundleExportPayload> {
  return postJson('/bundles/export', payload)
}
export async function importMemoryBundle(
  file: File,
  payload: { scope_type: 'global' | 'chat'; chat_id?: string; mode?: 'merge' | 'restore' }
): Promise<MemoryBundleImportPayload> {
  const formData = new FormData()
  formData.append('file', file)
  formData.append('payload_json', JSON.stringify(payload))
  return postJson('/bundles/import', formData)
}
export async function getMemoryBundles(limit: number = 50): Promise<MemoryBundleListPayload> { return getJson(withQuery('/bundles', { limit })) }
export async function uninstallMemoryBundle(installationId: string): Promise<MemoryBundleUninstallPayload> {
  return deleteJson(`/bundles/${encodeURIComponent(installationId)}`)
}
export async function downloadMemoryBundle(fileName: string): Promise<Blob> {
  return backendApi.request<Blob>('GET', `${API_BASE}/bundles/download/${encodeURIComponent(fileName)}`, {
    parse: 'blob',
  })
}
export async function getMemoryTuningProfile(): Promise<MemoryTuningProfilePayload> { return getJson('/retrieval_tuning/profile') }
export async function getMemoryTuningTasks(limit: number = 20): Promise<MemoryTaskListPayload> { return getJson(withQuery('/retrieval_tuning/tasks', { limit })) }
export async function createMemoryTuningTask(payload: Record<string, unknown>): Promise<{
  success: boolean
  task?: MemoryTaskPayload
  error?: string
  message?: string
}> {
  return postJson('/retrieval_tuning/tasks', payload)
}
export async function applyBestMemoryTuningProfile(
  taskId: string,
  payload: { persist?: boolean; validate?: boolean } = {}
): Promise<{
  success: boolean
  error?: string
  message?: string
  persisted?: boolean
  runtime_rebuilt?: boolean
  validation_passed?: boolean
}> {
  return postJson(`/retrieval_tuning/tasks/${encodeURIComponent(taskId)}/apply-best`, payload)
}
export async function getMemoryTuningReport(
  taskId: string,
  format: 'md' | 'json' = 'md'
): Promise<{ success: boolean; content: string; path: string; error?: string }> {
  return getJson(withQuery(`/retrieval_tuning/tasks/${encodeURIComponent(taskId)}/report`, { format }))
}
export async function getMemoryImageStatus(): Promise<MemoryImageStatusPayload> { return getJson('/images/status') }
export async function getMemoryImages(
  limit: number = 50,
  offset: number = 0,
  chatId: string = ''
): Promise<MemoryImageListPayload> {
  const path = withQuery('/images', { limit, offset })
  // chat_id 继续 encodeURIComponent，空格是 %20，不是 URLSearchParams 的 +
  return getJson(chatId ? `${path}&chat_id=${encodeURIComponent(chatId)}` : path)
}
export async function getMemoryImageChats(): Promise<MemoryImageChatSummaryPayload[]> {
  const result = await getJson<{ success?: boolean; items?: MemoryImageChatSummaryPayload[] }>('/images/chats')
  return result.items ?? []
}
export async function getMemoryImage(assetId: string): Promise<MemoryImageDetailPayload> { return getJson(`/images/${encodeURIComponent(assetId)}`) }
export function getMemoryImageContentUrl(assetId: string): string { return scopeBotResourcePath(`${API_BASE}/images/${encodeURIComponent(assetId)}/content`) }
export async function reindexMemoryImages(): Promise<MemoryImageStatusPayload & { claimed?: number; processed?: number }> {
  return postJson('/images/reindex')
}
export async function backfillMemoryImages(
  limit: number = 500,
  beforeId?: number,
  preview = false,
  upperId?: number
): Promise<MemoryImageBackfillPayload> {
  // 旧条件是 truthy：0 不写入；preview 始终在最后
  return postJson(withQuery('/images/backfill', {
    limit,
    before_id: beforeId || undefined,
    upper_id: upperId || undefined,
    preview,
  }))
}
export async function inspectMemoryBundle(file: File): Promise<MemoryBundlePreviewPayload> {
  const formData = new FormData()
  formData.append('file', file)
  formData.append('preview', 'true')
  return postJson('/bundles/import', formData)
}
export async function getImageWritebackJobs(offset = 0): Promise<{
  success: boolean
  items: ImageWritebackJob[]
  total: number
}> {
  return getJson(withQuery('/image-writeback-jobs', { limit: 25, offset, status: 'failed' }))
}
export async function retryImageWritebackJobs(): Promise<{ success: boolean; count: number }> {
  return postJson('/image-writeback-jobs/retry')
}
export async function getMemoryImageJobs(status = '', offset = 0): Promise<{
  success: boolean
  items: MemoryImageJobPayload[]
  total: number
}> {
  const path = withQuery('/image-jobs', { limit: 25, offset })
  // status 始终保留，空串也是 status=；编码用 encodeURIComponent
  return getJson(`${path}&status=${encodeURIComponent(status)}`)
}
export async function retryMemoryImageJobs(): Promise<{ success: boolean; count: number }> {
  return postJson('/image-jobs/retry')
}
export async function searchMemoryImages(assetId: string, threshold: number): Promise<MemoryImageSearchPayload> {
  return postJson(withQuery(`/images/${encodeURIComponent(assetId)}/search`, { threshold }))
}
export async function deleteMemoryImageOccurrence(occurrenceId: string): Promise<{
  success: boolean
  asset_released?: boolean
  error?: string
}> {
  return deleteJson(`/images/occurrences/${encodeURIComponent(occurrenceId)}`)
}
export async function saveMemoryImageObservation(payload: {
  occurrence_id: string; text: string; confirm_status?: string; supersedes_id?: string
}): Promise<{ success: boolean; observation?: MemoryImageObservationPayload; error?: string }> {
  return postJson('/images/observations', payload)
}
export async function deleteMemoryImageLink(linkId: string): Promise<{
  success: boolean
  invalidated?: number
  error?: string
}> {
  return deleteJson(`/images/links/${encodeURIComponent(linkId)}`)
}
