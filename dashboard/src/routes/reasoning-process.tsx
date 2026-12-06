import { useNavigate } from '@tanstack/react-router'
import { Fragment, useEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import {
  AlertTriangle,
  ArrowLeft,
  CheckCircle2,
  ChevronLeft,
  ChevronRight,
  Clock,
  Code2,
  Cpu,
  Download,
  FileCode2,
  FileJson,
  FileText,
  Loader2,
  Play,
  RefreshCw,
  Search,
  Timer,
  Trash2,
  Upload,
} from 'lucide-react'

import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from '@/components/ui/alert-dialog'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { FilterPanel, FilterPanelToggle } from '@/components/ui/filter-panel'
import { CopyButton } from '@/components/ui/stateful-button'
import { StatusLight } from '@/components/ui/status-light'
import { DataPanel } from '@/components/ui/surface'
import '@/styles/data-rows.css'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover'
import { ScrollArea } from '@/components/ui/scroll-area'
import { Switch } from '@/components/ui/switch'
import { ThinkingIllustration } from '@/components/ui/thinking-illustration'
import { MOBILE_GLASS_CLASS } from '@/components/layout/mobile-glass'
import { MobileHeaderActions } from '@/components/layout/MobileHeaderActions'
import { Select, SelectContent, SelectItem, SelectTrigger } from '@/components/ui/select'
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { useToast } from '@/hooks/use-toast'
import { resolveApiPath } from '@/lib/api-base'
import { useAvatarFetchEnabled, useResolvedAvatarUrl } from '@/lib/avatar-url'
import {
  listRelatedReasoningRecords,
  getReasoningPromptFile,
  getReasoningPromptHtmlUrl,
  importReasoningPrompt,
  listReasoningPromptFiles,
  listReasoningPromptStages,
  clearReasoningPromptStage,
  type ReasoningPromptFile,
  type ReasoningPromptSessionInfo,
  type ReasoningPromptStageInfo,
  type ReasoningToolCallRecord,
} from '@/lib/reasoning-process-api'
import { cn } from '@/lib/utils'
import {
  isRecord,
  parseStructuredPrompt,
  type StructuredPromptPayload,
} from './reasoning-process/schema'
import {
  ContextItemTimeline,
  NaturalLanguageText,
  ToolDefinitionsCollapsible,
  buildStructuredPromptCopyText,
  extractBotSelfNames,
  extractReasoningHeaderMeta,
  formatStageName,
  formatPromptPreviewText,
  getReasoningRecordTitle,
  getSessionDisplayName,
  getSessionSubtitle,
  parseMessageTagAttributes,
  type ReasoningPromptMessageAvatarMap,
} from './reasoning-process/context-items'
import { RelatedStepsCard } from './reasoning-process/related-steps-card'
import { GenerationAttemptTimeline } from './reasoning-process/generation-attempts'
import {
  ReasoningReplayPanel,
  ReplayItemEditorColumn,
  createBlankReplayItem,
  createEditableReplayItems,
  type EditableReplayItem,
} from './reasoning-process/replay-editor'

const PAGE_SIZE = 50
const AUTO_SESSION = 'auto'
const ALL_GROUP_SESSIONS = '__all_group_chats__'
const CORE_STAGE_NAMES = ['planner', 'replyer', 'replyer_creative', 'replyer_translation']
const LLM_ERROR_STAGE_NAMES = ['llm_error']
const REMOVED_STAGE_NAMES = ['timing_gate', 'reply_effect_judge']

function SessionAvatar({ sessionInfo }: { sessionInfo?: ReasoningPromptSessionInfo }) {
  const avatarUrl = useResolvedAvatarUrl(
    sessionInfo?.platform,
    sessionInfo?.target_id,
    sessionInfo?.chat_type === 'group' ? 'group' : 'user',
    undefined,
    { accountId: sessionInfo?.account_id }
  )
  const [loadedUrl, setLoadedUrl] = useState<string>()

  if (!avatarUrl) return null

  return (
    <img
      src={avatarUrl}
      alt=""
      className={cn(
        'h-6 w-6 shrink-0 rounded-full object-cover',
        loadedUrl !== avatarUrl && 'hidden'
      )}
      onLoad={() => setLoadedUrl(avatarUrl)}
      onError={() => setLoadedUrl(undefined)}
    />
  )
}

type StageCategoryRow = {
  key: string
  label: string
  items: ReasoningPromptStageInfo[]
  collapsedByDefault?: boolean
}

function getInitialSearchParams(): URLSearchParams {
  if (typeof window === 'undefined') return new URLSearchParams()
  return new URLSearchParams(window.location.search)
}

function getSafeInternalReturnTo(value: string | null): string {
  const normalized = value?.trim() ?? ''
  if (
    !normalized ||
    !normalized.startsWith('/') ||
    normalized.startsWith('//') ||
    typeof window === 'undefined'
  ) {
    return ''
  }

  try {
    const url = new URL(normalized, window.location.origin)
    if (url.origin !== window.location.origin) return ''
    return `${url.pathname}${url.search}${url.hash}`
  } catch {
    return ''
  }
}

const STAGE_TABLE_GRID =
  'grid grid-cols-[28px_minmax(0,1fr)_auto] items-center gap-x-3 px-3 py-2 sm:grid-cols-[28px_minmax(0,1fr)_72px_150px_48px]'

function isLearnerStage(stage: string): boolean {
  return stage.includes('learner') || stage.includes('learning')
}

function buildStageCategoryRows(stageCards: ReasoningPromptStageInfo[]): StageCategoryRow[] {
  const stageInfoByName = new Map(stageCards.map((item) => [item.name, item]))
  const usedStageNames = new Set<string>()
  const takeNamedStages = (stageNames: string[]) =>
    stageNames.flatMap((stageName) => {
      const item = stageInfoByName.get(stageName)
      if (!item) return []
      usedStageNames.add(stageName)
      return [item]
    })
  const takeMatchingStages = (predicate: (stage: string) => boolean) =>
    stageCards.filter((item) => {
      if (usedStageNames.has(item.name) || !predicate(item.name)) return false
      usedStageNames.add(item.name)
      return true
    })

  const coreStages = takeNamedStages(CORE_STAGE_NAMES)
  const learnerStages = takeMatchingStages(isLearnerStage)
  const llmErrorStages = takeNamedStages(LLM_ERROR_STAGE_NAMES)
  const removedStages = takeNamedStages(REMOVED_STAGE_NAMES)
  const importedStages = takeNamedStages(['imported'])
  const otherStages = takeMatchingStages(() => true)

  return [
    { key: 'core', label: '主流程', items: coreStages },
    { key: 'learners', label: '学习器', items: learnerStages },
    { key: 'imported', label: '导入', items: importedStages },
    { key: 'others', label: '其余', items: otherStages },
    { key: 'llm-errors', label: 'LLM 请求', items: llmErrorStages, collapsedByDefault: true },
    { key: 'removed', label: '不再使用', items: removedStages, collapsedByDefault: true },
  ].filter((row) => row.items.length > 0)
}

function formatTime(timestamp: number | null, modifiedAt: number): string {
  const value = timestamp ? timestamp : modifiedAt * 1000
  return new Date(value).toLocaleString('zh-CN', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  })
}

function formatSize(size: number): string {
  if (size < 1024) return `${size} B`
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`
  return `${(size / 1024 / 1024).toFixed(1)} MB`
}

function formatDurationMs(durationMs: number | null): string {
  if (durationMs === null || !Number.isFinite(durationMs)) return ''
  if (durationMs < 1000) return `${durationMs.toFixed(durationMs >= 100 ? 0 : 1)} ms`
  return `${(durationMs / 1000).toFixed(2)} s`
}

function formatTokenUsage(
  promptTokens: number | null | undefined,
  completionTokens: number | null | undefined,
  totalTokens: number | null | undefined
): string {
  if (promptTokens === null || promptTokens === undefined) return ''
  const parts = [`输入 ${promptTokens.toLocaleString('zh-CN')}`]
  if (completionTokens !== null && completionTokens !== undefined) {
    parts.push(`输出 ${completionTokens.toLocaleString('zh-CN')}`)
  }
  if (totalTokens !== null && totalTokens !== undefined) {
    parts.push(`总计 ${totalTokens.toLocaleString('zh-CN')}`)
  }
  return `${parts.join(' / ')} Token`
}

function formatLlmRequestStatus(status?: string): string {
  const labels: Record<string, string> = {
    failed: '本次失败',
    final_failed: '最终失败',
    retrying: '等待重试',
    switching_model: '切换模型',
    succeeded: '请求成功',
    succeeded_after_retry: '重试后成功',
  }
  return labels[status ?? ''] ?? status ?? '状态未知'
}

function getLlmRequestStatusStyle(status?: string): string {
  if (status === 'succeeded' || status === 'succeeded_after_retry') {
    return 'border-emerald-500/30 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300'
  }
  if (status === 'retrying' || status === 'switching_model') {
    return 'border-amber-500/30 bg-amber-500/10 text-amber-700 dark:text-amber-300'
  }
  return 'border-destructive/30 bg-destructive/10 text-destructive'
}

function formatSnapshotTime(value?: string): string {
  if (!value) return ''
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString('zh-CN')
}

function LlmErrorDetails({ prompt }: { prompt: StructuredPromptPayload }) {
  const attempts = prompt.generation_attempts
  const status = prompt.metadata?.status
  const succeeded = status === 'succeeded_after_retry'
  const summaryItems = [
    ['任务', prompt.request?.task_name],
    ['请求类型', prompt.request?.request_type || prompt.request?.kind],
    ['操作', prompt.request?.operation],
    ['客户端', prompt.metadata?.client_type],
    ['模型', prompt.metadata?.model_name],
    ['服务商', prompt.metadata?.provider_name],
    ['请求 ID', prompt.metadata?.request_id],
    ['创建时间', formatSnapshotTime(prompt.metadata?.created_at)],
    ['更新时间', formatSnapshotTime(prompt.metadata?.updated_at)],
  ].filter((item): item is [string, string] => Boolean(item[1]))

  return (
    <section className="space-y-3 rounded-md border p-2.5 sm:p-3" aria-label="LLM 请求异常详情">
      <div className="flex flex-wrap items-center gap-2">
        {succeeded ? (
          <CheckCircle2 className="h-4 w-4 text-emerald-600 dark:text-emerald-400" />
        ) : (
          <AlertTriangle className="text-destructive h-4 w-4" />
        )}
        <h3 className="text-sm font-semibold">请求结果</h3>
        <Badge variant="outline" className={getLlmRequestStatusStyle(status)}>
          {formatLlmRequestStatus(status)}
        </Badge>
        <span className="text-muted-foreground text-xs">{attempts.length} 次尝试</span>
      </div>

      {summaryItems.length > 0 && (
        <dl className="grid gap-x-4 gap-y-2 text-xs sm:grid-cols-2 xl:grid-cols-3">
          {summaryItems.map(([label, value]) => (
            <div key={label} className="min-w-0">
              <dt className="text-muted-foreground">{label}</dt>
              <dd className="mt-0.5 font-medium break-all">{value}</dd>
            </div>
          ))}
        </dl>
      )}

      <GenerationAttemptTimeline attempts={attempts} referenceRequestItems={prompt.request_items} />
    </section>
  )
}

function getReasoningMetadataText(item: ReasoningPromptFile): string {
  const parts: string[] = []
  if (item.model_name) {
    parts.push(`模型：${item.model_name}`)
  }
  const durationText = formatDurationMs(item.duration_ms)
  if (durationText) {
    parts.push(`耗时：${durationText}`)
  }
  const tokenText = formatTokenUsage(item.prompt_tokens, item.completion_tokens, item.total_tokens)
  if (tokenText) {
    parts.push(tokenText)
  }
  return parts.join(' · ')
}

function formatAnonymousUserName(index: number): string {
  let value = index
  let suffix = ''
  do {
    suffix = String.fromCharCode(65 + (value % 26)) + suffix
    value = Math.floor(value / 26) - 1
  } while (value >= 0)
  return `用户${suffix}`
}

function getAnonymousUserName(
  rawName: unknown,
  nameMap: Map<string, string>,
  preferredName?: string
): string {
  const nameKey = String(rawName ?? '')
  const existingName = nameMap.get(nameKey)
  if (existingName) return existingName

  const anonymousName = preferredName ?? formatAnonymousUserName(new Set(nameMap.values()).size)
  nameMap.set(nameKey, anonymousName)
  return anonymousName
}

function collectMessageTagNicknames(text: string, nameMap: Map<string, string>): void {
  const messageTagPattern = /<message\b([^>]*)>/gi
  for (const match of text.matchAll(messageTagPattern)) {
    const attrs = parseMessageTagAttributes(match[1] ?? '')
    const userName = attrs.user ? getAnonymousUserName(attrs.user, nameMap) : undefined
    if (attrs.group_card) {
      getAnonymousUserName(attrs.group_card, nameMap, userName)
    }
  }
}

function collectNicknameCandidates(value: unknown, nameMap: Map<string, string>): void {
  if (Array.isArray(value)) {
    value.forEach((item) => collectNicknameCandidates(item, nameMap))
    return
  }
  if (typeof value === 'string') {
    collectMessageTagNicknames(value, nameMap)
    return
  }
  if (!isRecord(value)) return

  const userName =
    typeof value.user === 'string' ? getAnonymousUserName(value.user, nameMap) : undefined
  for (const [key, item] of Object.entries(value)) {
    if (typeof item === 'string') {
      if (
        key === 'user_name' ||
        key === 'display_name' ||
        key === 'session_display_name' ||
        key === 'user'
      ) {
        getAnonymousUserName(item, nameMap)
      } else if (key === 'group_card') {
        getAnonymousUserName(item, nameMap, userName)
      }
    }
    collectNicknameCandidates(item, nameMap)
  }
}

function escapeRegExp(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
}

interface NicknameEraser {
  pattern: RegExp
  replacements: Map<string, string>
}

const nicknameEraserCache = new WeakMap<Map<string, string>, NicknameEraser | null>()

function nicknameEraserFor(nameMap: Map<string, string>): NicknameEraser | null {
  const cached = nicknameEraserCache.get(nameMap)
  if (cached !== undefined) return cached
  const entries = Array.from(nameMap.entries())
    .filter(([name]) => name.length > 0)
    .sort(
      ([left], [right]) => right.length - left.length || (left < right ? -1 : left > right ? 1 : 0)
    )
  if (entries.length === 0) {
    nicknameEraserCache.set(nameMap, null)
    return null
  }
  const eraser: NicknameEraser = {
    pattern: new RegExp(entries.map(([name]) => escapeRegExp(name)).join('|'), 'g'),
    replacements: new Map(entries),
  }
  nicknameEraserCache.set(nameMap, eraser)
  return eraser
}

function eraseNicknamesFromText(text: string, nameMap: Map<string, string>): string {
  const eraser = nicknameEraserFor(nameMap)
  if (!eraser) return text
  eraser.pattern.lastIndex = 0
  return text.replace(eraser.pattern, (matched) => eraser.replacements.get(matched) ?? matched)
}

function eraseNicknames(value: unknown, nameMap = new Map<string, string>()): unknown {
  if (Array.isArray(value)) {
    return value.map((item) => eraseNicknames(item, nameMap))
  }
  if (typeof value === 'string') {
    return eraseNicknamesFromText(value, nameMap)
  }
  if (!isRecord(value)) return value

  return Object.fromEntries(
    Object.entries(value).map(([key, item]) => [key, eraseNicknames(item, nameMap)])
  )
}

function eraseReasoningNicknames(value: unknown): unknown {
  const nameMap = new Map<string, string>()
  collectNicknameCandidates(value, nameMap)
  return eraseNicknames(value, nameMap)
}

function sanitizeDownloadFilename(value: string): string {
  return (
    value
      .trim()
      .replace(/[\\/:*?"<>|]+/g, '_')
      .replace(/\s+/g, '_')
      .slice(0, 120) || 'reasoning-process'
  )
}

function downloadJsonFile(filename: string, data: unknown): void {
  const blob = new Blob([JSON.stringify(data, null, 2)], {
    type: 'application/json;charset=utf-8',
  })
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = filename
  document.body.appendChild(link)
  link.click()
  link.remove()
  URL.revokeObjectURL(url)
}

function extractJargonInferenceStage(
  payload: StructuredPromptPayload,
  fallbackIndex: number
): string {
  const selectionReason = payload.request?.selection_reason ?? ''
  const stageLine = selectionReason
    .split('\n')
    .map((line) => line.trim())
    .find((line) => line.startsWith('推断阶段:'))
  if (stageLine) {
    return stageLine.split(':', 2)[1]?.trim() || `stage_${fallbackIndex + 1}`
  }
  return `stage_${fallbackIndex + 1}`
}

function combineJargonLearningUpdatePayloads(
  payloads: StructuredPromptPayload[],
  displayTitle: string
): StructuredPromptPayload {
  const jargonLearningCalls = payloads.map((payload, payloadIndex) => ({
    inference_stage: extractJargonInferenceStage(payload, payloadIndex),
    request: payload.request,
    metadata: payload.metadata,
    request_items: payload.request_items,
    output_items: payload.output_items,
    generation_attempts: payload.generation_attempts,
  }))

  return {
    schema_version: 6,
    request: {
      kind: 'jargon_learning_update',
      selection_reason: `词条: ${displayTitle || '未知黑话'}\n包含 ${payloads.length} 次黑话含义推断调用。`,
    },
    metadata: payloads[0]?.metadata ?? {},
    presentation: { output_title: '黑话含义推断结果' },
    request_items: [],
    output_items: [],
    generation_attempts: [],
    tool_definitions: [],
    jargon_learning_calls: jargonLearningCalls,
  }
}

interface ReasoningProcessPageProps {
  embedded?: boolean
  toolbarContainerId?: string
  toolbarVisible?: boolean
  /** 标签行右侧的状态位，类型总览时显示近期活跃的模块数 */
  statusContainerId?: string
  onToolbarContentVisibleChange?: (visible: boolean) => void
}

export function ReasoningProcessPage({
  embedded = false,
  toolbarContainerId,
  toolbarVisible = true,
  statusContainerId,
  onToolbarContentVisibleChange,
}: ReasoningProcessPageProps) {
  const { toast } = useToast()
  const navigate = useNavigate()
  const initialSearchParams = useMemo(getInitialSearchParams, [])
  const initialStage = initialSearchParams.get('stage')?.trim() || 'planner'
  const initialSession = initialSearchParams.get('session')?.trim() || AUTO_SESSION
  const initialTargetStem = initialSearchParams.get('stem')?.trim() || ''
  const returnTo = useMemo(
    () => getSafeInternalReturnTo(initialSearchParams.get('returnTo')),
    [initialSearchParams]
  )
  const [items, setItems] = useState<ReasoningPromptFile[]>([])
  const [stages, setStages] = useState<string[]>([])
  const [stageInfos, setStageInfos] = useState<ReasoningPromptStageInfo[]>([])
  const [sessions, setSessions] = useState<string[]>([])
  const [sessionInfos, setSessionInfos] = useState<ReasoningPromptSessionInfo[]>([])
  const [stage, setStage] = useState(initialStage)
  const [session, setSession] = useState(initialSession)
  const [actionFilter, setActionFilter] = useState('')
  const [search, setSearch] = useState('')
  const [debouncedSearch, setDebouncedSearch] = useState('')
  const [page, setPage] = useState(1)
  const [targetStem, setTargetStem] = useState(initialTargetStem)
  const [refreshKey, setRefreshKey] = useState(0)
  const [total, setTotal] = useState(0)
  const [selected, setSelected] = useState<ReasoningPromptFile | null>(null)
  const [textContent, setTextContent] = useState('')
  const [jsonContent, setJsonContent] = useState('')
  const [messageAvatarMap, setMessageAvatarMap] = useState<ReasoningPromptMessageAvatarMap>({})
  const [activePreview, setActivePreview] = useState<'structured' | 'text' | 'html'>('structured')
  const [htmlPreviewUrl, setHtmlPreviewUrl] = useState('')
  const [loading, setLoading] = useState(false)
  const [contentLoading, setContentLoading] = useState(false)
  const [clearingStage, setClearingStage] = useState<string | null>(null)
  const [pendingClearStage, setPendingClearStage] = useState<ReasoningPromptStageInfo | null>(null)
  const [collapsedStageRows, setCollapsedStageRows] = useState<Set<string>>(
    () => new Set(['llm-errors', 'removed'])
  )
  const [error, setError] = useState<string | null>(null)
  const [browsingStage, setBrowsingStage] = useState(() =>
    Boolean(
      initialSearchParams.get('stage') || initialSearchParams.get('session') || initialTargetStem
    )
  )
  const [toolbarRoot, setToolbarRoot] = useState<HTMLElement | null>(null)
  const [statusRoot, setStatusRoot] = useState<HTMLElement | null>(null)
  const [stageSearch, setStageSearch] = useState('')
  const [stageGroupsOpen, setStageGroupsOpen] = useState(false)
  const [replayPanelOpen, setReplayPanelOpen] = useState(false)
  const [replayItems, setReplayItems] = useState<EditableReplayItem[]>([])
  const [eraseNicknameOnExport, setEraseNicknameOnExport] = useState(true)
  const [relatedRecords, setRelatedRecords] = useState<ReasoningToolCallRecord[]>([])
  const [relatedLoading, setRelatedLoading] = useState(false)
  const [relatedError, setRelatedError] = useState<string | null>(null)
  const importInputRef = useRef<HTMLInputElement>(null)
  const [importing, setImporting] = useState(false)

  const totalPages = Math.max(1, Math.ceil(total / PAGE_SIZE))
  const stageCards = useMemo(() => {
    if (stageInfos.length > 0) return stageInfos
    return stages.map((name) => ({ name, session_count: 0, latest_modified_at: 0 }))
  }, [stageInfos, stages])
  const stageCategoryRows = useMemo(() => buildStageCategoryRows(stageCards), [stageCards])
  const sessionInfoByName = useMemo(() => {
    return new Map(sessionInfos.map((item) => [item.name, item]))
  }, [sessionInfos])
  const structuredPrompt = useMemo(() => parseStructuredPrompt(jsonContent), [jsonContent])
  const avatarFetchEnabled = useAvatarFetchEnabled()
  // 类型总览和会话浏览都有工具行（搜索、筛选、导入、刷新），始终占用日志页的工具位
  const hasToolbarContent = true
  const recentStageNames = useMemo(() => {
    const threshold = Date.now() / 1000 - 3600
    return new Set(
      stageCards.filter((item) => item.latest_modified_at > threshold).map((item) => item.name)
    )
  }, [stageCards])

  useEffect(() => {
    if (!replayPanelOpen) {
      setReplayItems([])
      return
    }

    setReplayItems(createEditableReplayItems(structuredPrompt))
  }, [replayPanelOpen, selected?.session_id, selected?.stage, selected?.stem, structuredPrompt])

  useEffect(() => {
    setToolbarRoot(toolbarContainerId ? document.getElementById(toolbarContainerId) : null)
  }, [toolbarContainerId])

  // 同轮次关联走索引；旧记录仍按已有的精确调用关系定位。
  const selectedSessionId = selected?.session_id
  const selectedStage = selected?.stage
  const selectedStem = selected?.stem
  const selectedJsonPath = selected?.json_path
  useEffect(() => {
    let ignore = false
    setRelatedRecords([])
    setRelatedError(null)
    setRelatedLoading(false)
    if (!selectedSessionId || !selectedStage || !selectedStem || !selectedJsonPath) return
    setRelatedLoading(true)
    listRelatedReasoningRecords({
      session: selectedSessionId,
      stage: selectedStage,
      stem: selectedStem,
    })
      .then((data) => {
        if (!ignore) setRelatedRecords(data.records)
      })
      .catch((err) => {
        if (!ignore) setRelatedError(err instanceof Error ? err.message : '加载关联步骤失败')
      })
      .finally(() => {
        if (!ignore) setRelatedLoading(false)
      })
    return () => {
      ignore = true
    }
  }, [selectedSessionId, selectedStage, selectedStem, selectedJsonPath, refreshKey])

  useEffect(() => {
    setStatusRoot(statusContainerId ? document.getElementById(statusContainerId) : null)
  }, [statusContainerId])

  useEffect(() => {
    onToolbarContentVisibleChange?.(hasToolbarContent)
  }, [hasToolbarContent, onToolbarContentVisibleChange])

  useEffect(() => {
    if (!browsingStage || !selected) {
      setReplayPanelOpen(false)
    }
  }, [browsingStage, selected])

  useEffect(() => {
    let ignore = false

    async function loadStages() {
      setLoading(true)
      setError(null)
      try {
        const data = await listReasoningPromptStages()
        if (ignore) return
        setStages(data.stages)
        setStageInfos(data.stage_infos ?? [])
      } catch (err) {
        if (!ignore) setError(err instanceof Error ? err.message : '加载推理过程类型失败')
      } finally {
        if (!ignore) setLoading(false)
      }
    }

    if (!browsingStage) {
      void loadStages()
    }

    return () => {
      ignore = true
    }
  }, [browsingStage, refreshKey])

  useEffect(() => {
    const timer = window.setTimeout(() => setDebouncedSearch(search), 280)
    return () => window.clearTimeout(timer)
  }, [search])

  useEffect(() => {
    const controller = new AbortController()
    let ignore = false

    async function loadFiles() {
      if (!browsingStage) return
      setLoading(true)
      setError(null)
      try {
        const data = await listReasoningPromptFiles({
          stage,
          session,
          action: actionFilter,
          search: debouncedSearch,
          targetStem,
          page,
          pageSize: PAGE_SIZE,
          signal: controller.signal,
        })
        if (ignore || controller.signal.aborted) return
        const targetItem = targetStem
          ? (data.items.find(
              (item) =>
                item.stage === stage &&
                item.session_id === data.selected_session &&
                item.stem === targetStem
            ) ?? data.items.find((item) => item.stem === targetStem))
          : undefined
        setItems(data.items)
        setStages(data.stages)
        setStageInfos(data.stage_infos ?? [])
        setSessions(data.sessions)
        setSessionInfos(data.session_infos ?? [])
        if (data.selected_session && data.selected_session !== session) {
          setSession(data.selected_session)
        }
        if (data.page !== page) {
          setPage(data.page)
        }
        setTotal(data.total)
        setSelected((current) => {
          if (targetItem) {
            return targetItem
          }
          if (
            current &&
            data.items.some(
              (item) =>
                item.stem === current.stem &&
                item.stage === current.stage &&
                item.session_id === current.session_id
            )
          ) {
            return current
          }
          return null
        })
        if (targetItem) {
          setTargetStem('')
        }
      } catch (err) {
        if (ignore || controller.signal.aborted) return
        setError(err instanceof Error ? err.message : '加载推理过程失败')
      } finally {
        if (!ignore && !controller.signal.aborted) setLoading(false)
      }
    }

    void loadFiles()
    return () => {
      ignore = true
      controller.abort()
    }
  }, [actionFilter, browsingStage, debouncedSearch, page, refreshKey, session, stage, targetStem])

  useEffect(() => {
    let ignore = false

    async function loadContent() {
      setMessageAvatarMap({})
      if (!selected?.text_path) {
        setTextContent('')
      } else {
        setContentLoading(true)
        try {
          const data = await getReasoningPromptFile(selected.text_path)
          if (!ignore) setTextContent(data.content)
        } catch (err) {
          if (!ignore) {
            setTextContent(err instanceof Error ? err.message : '读取文本失败')
          }
        } finally {
          if (!ignore) setContentLoading(false)
        }
      }

      const jsonPaths = selected?.related_json_paths?.length
        ? selected.related_json_paths
        : selected?.json_path
          ? [selected.json_path]
          : []

      if (jsonPaths.length === 0) {
        setJsonContent('')
        setMessageAvatarMap({})
        return
      }

      setJsonContent('')
      setMessageAvatarMap({})
      setContentLoading(true)
      try {
        const loadedJsonFiles = await Promise.all(
          jsonPaths.map((path) => getReasoningPromptFile(path))
        )
        const data = loadedJsonFiles[0]
        const avatarEntries = avatarFetchEnabled
          ? await Promise.all(
              loadedJsonFiles.flatMap((file) =>
                Object.entries(file.message_avatars ?? {}).map(
                  async ([messageId, avatar]) =>
                    [
                      messageId,
                      {
                        ...avatar,
                        avatar_url: avatar.avatar_url
                          ? await resolveApiPath(avatar.avatar_url)
                          : null,
                      },
                    ] as const
                )
              )
            )
          : []
        const loadedPayloads = loadedJsonFiles
          .map((file) => parseStructuredPrompt(file.content))
          .filter((payload): payload is StructuredPromptPayload => Boolean(payload))
        const combinedContent =
          selected?.stage === 'jargon_learning_update' && loadedPayloads.length > 1
            ? JSON.stringify(
                combineJargonLearningUpdatePayloads(
                  loadedPayloads,
                  selected?.display_title || selected?.action_preview || ''
                ),
                null,
                2
              )
            : data.content
        if (!ignore) {
          setJsonContent(combinedContent)
          setMessageAvatarMap(Object.fromEntries(avatarEntries))
        }
      } catch (err) {
        if (!ignore) {
          setJsonContent('')
          setMessageAvatarMap({})
          setTextContent(
            (current) => current || (err instanceof Error ? err.message : '读取结构化内容失败')
          )
        }
      } finally {
        if (!ignore) setContentLoading(false)
      }
    }

    async function loadHtmlPreviewUrl() {
      if (!selected?.html_path) {
        setHtmlPreviewUrl('')
        return
      }
      const url = await getReasoningPromptHtmlUrl(selected.html_path)
      if (!ignore) setHtmlPreviewUrl(url)
    }

    if (selected?.json_path) {
      setActivePreview('structured')
    } else if (selected?.html_path && !selected.text_path) {
      setActivePreview('html')
    } else {
      setActivePreview('text')
    }
    loadContent()
    loadHtmlPreviewUrl()
    return () => {
      ignore = true
    }
  }, [avatarFetchEnabled, selected])

  function resetToFirstPage(nextAction: () => void) {
    nextAction()
    setTargetStem('')
    setPage(1)
  }

  function enterStage(nextStage: string) {
    resetToFirstPage(() => {
      setStage(nextStage)
      setSession(AUTO_SESSION)
      setActionFilter('')
      setSearch('')
      setItems([])
      setSessions([])
      setSessionInfos([])
      setTotal(0)
      setSelected(null)
      setBrowsingStage(true)
    })
  }

  function openReasoningRecord(target: ReasoningToolCallRecord) {
    setStage(target.stage)
    setSession(target.session)
    setActionFilter('')
    setSearch('')
    setItems([])
    setTotal(0)
    setSelected(null)
    setPage(1)
    setTargetStem(target.stem)
    setBrowsingStage(true)
  }

  async function handleConfirmClearStage() {
    if (!pendingClearStage) return
    const stageName = pendingClearStage.name
    const label = formatStageName(stageName)

    setClearingStage(stageName)
    try {
      const result = await clearReasoningPromptStage(stageName)
      toast({
        title: '已清空推理过程',
        description: `${label}：删除 ${result.deleted_files} 个文件`,
      })
      setStageInfos((current) => current.filter((item) => item.name !== stageName))
      setStages((current) => current.filter((item) => item !== stageName))
      if (stage === stageName) {
        setItems([])
        setSessions([])
        setSessionInfos([])
        setTotal(0)
        setSelected(null)
        setBrowsingStage(false)
      }
      setRefreshKey((current) => current + 1)
      setPendingClearStage(null)
    } catch (err) {
      toast({
        title: '清空失败',
        description: err instanceof Error ? err.message : '请稍后再试',
        variant: 'destructive',
      })
    } finally {
      setClearingStage(null)
    }
  }

  async function handleCopyPrompt(): Promise<boolean> {
    const copyContent =
      textContent || buildStructuredPromptCopyText(structuredPrompt) || jsonContent
    if (!copyContent || contentLoading) {
      toast({
        title: '暂无可复制内容',
        description: '请先选择一条包含 prompt 内容的记录',
        variant: 'destructive',
      })
      return false
    }

    try {
      await navigator.clipboard.writeText(copyContent)
      toast({
        title: '已复制完整 Prompt',
        description: selected ? getReasoningRecordTitle(selected, selectedSessionInfo) : undefined,
      })
      return true
    } catch (err) {
      toast({
        title: '复制失败',
        description: err instanceof Error ? err.message : '请手动选择文本复制',
        variant: 'destructive',
      })
      return false
    }
  }

  function handleDownloadReasoningJson() {
    if (!jsonContent.trim() || contentLoading) {
      toast({
        title: '暂无可导出内容',
        description: '请先选择一条包含 JSON 的推理过程记录',
        variant: 'destructive',
      })
      return
    }

    try {
      const parsedContent = structuredPrompt ?? (JSON.parse(jsonContent) as unknown)
      const exportContent = eraseNicknameOnExport
        ? eraseReasoningNicknames(parsedContent)
        : parsedContent
      const filenameParts = [
        'reasoning',
        selected?.stage,
        selected?.session_display_name || selectedSessionInfo?.display_name || selected?.session_id,
        selected?.display_title || selected?.stem,
        eraseNicknameOnExport ? '匿名' : '',
      ].filter(Boolean)
      const filename = `${sanitizeDownloadFilename(filenameParts.join('-'))}.json`
      downloadJsonFile(filename, exportContent)
      toast({
        title: '已导出推理过程',
        description: eraseNicknameOnExport
          ? '已将昵称抹去为用户A、用户B等占位名'
          : '已保留原始昵称',
      })
    } catch (err) {
      toast({
        title: '导出失败',
        description: err instanceof Error ? err.message : '当前内容不是有效 JSON',
        variant: 'destructive',
      })
    }
  }

  async function handleImportReasoning(file: File | undefined) {
    if (!file) return
    setImporting(true)
    try {
      const payload: unknown = JSON.parse(await file.text())
      if (!isRecord(payload)) throw new Error('文件不是有效的推理记录 JSON')
      const result = await importReasoningPrompt(payload)
      setStage(result.stage)
      setSession(result.session)
      setActionFilter('')
      setSearch('')
      setPage(1)
      setSelected(null)
      setTargetStem(result.stem)
      setBrowsingStage(true)
      setRefreshKey((current) => current + 1)
      toast({ title: '已导入推理记录' })
    } catch (err) {
      toast({
        title: '导入失败',
        description: err instanceof Error ? err.message : '请检查 JSON 文件',
        variant: 'destructive',
      })
    } finally {
      setImporting(false)
      if (importInputRef.current) importInputRef.current.value = ''
    }
  }

  const renderImportButton = () => (
    <Button
      variant="outline"
      size="sm"
      disabled={importing}
      onClick={() => importInputRef.current?.click()}
    >
      {importing ? <Loader2 className="h-4 w-4 animate-spin" /> : <Upload className="h-4 w-4" />}
      导入推理
    </Button>
  )

  const updateReplayItem = (id: string, patch: Partial<EditableReplayItem>) => {
    setReplayItems((current) =>
      current.map((item) => (item.id === id ? { ...item, ...patch } : item))
    )
  }

  const addReplayItem = () => {
    setReplayItems((current) => [...current, createBlankReplayItem()])
  }

  const deleteReplayItem = (id: string) => {
    setReplayItems((current) => current.filter((item) => item.id !== id))
  }

  const selectedSessionInfo = selected ? sessionInfoByName.get(selected.session_id) : undefined
  const selectedTitle = selected
    ? getReasoningRecordTitle(selected, selectedSessionInfo)
    : '未选择记录'
  const botSelfNames = useMemo(() => extractBotSelfNames(structuredPrompt), [structuredPrompt])
  const previewTabMode = selected?.json_path
    ? 'structured'
    : selected?.text_path
      ? 'text'
      : selected?.html_path
        ? 'html'
        : null
  const headerMeta = useMemo(
    () => extractReasoningHeaderMeta(structuredPrompt?.request?.selection_reason),
    [structuredPrompt]
  )

  const selectedTokenText = selected
    ? formatTokenUsage(selected.prompt_tokens, selected.completion_tokens, selected.total_tokens)
    : ''
  const renderRefreshButton = (variant: 'default' | 'toolbar' = 'default') => (
    <Button
      variant="outline"
      size="sm"
      aria-label="刷新"
      title="刷新"
      onClick={() => setRefreshKey((current) => current + 1)}
      disabled={loading}
      className={cn(
        'shrink-0 p-0',
        variant === 'toolbar' && 'h-8 w-8',
        variant === 'default' && 'h-9 w-9 sm:h-10 sm:w-10'
      )}
    >
      <RefreshCw className={cn('h-4 w-4', loading && 'animate-spin')} />
    </Button>
  )
  const renderReturnButton = (compact = false) =>
    returnTo ? (
      <Button
        variant="outline"
        size="sm"
        className={cn('shrink-0 gap-1.5', compact ? 'h-9' : 'h-9 sm:h-10')}
        onClick={() => navigate({ to: returnTo })}
        title="返回麦麦观察"
      >
        <ArrowLeft className="h-4 w-4" />
        返回观察
      </Button>
    ) : null
  const renderTypeButton = (compact = false) => (
    <Button
      variant="outline"
      size="sm"
      className={cn('shrink-0 justify-start', compact ? 'h-9' : 'h-9 sm:h-10')}
      onClick={() => setBrowsingStage(false)}
    >
      <ArrowLeft className="h-4 w-4" />
      类型
    </Button>
  )
  const renderSessionSelect = (placement: 'toolbar' | 'sidebar' | 'sidebarRow' = 'toolbar') => {
    const inToolbar = placement === 'toolbar'
    const controlClassName = inToolbar ? 'h-8' : 'h-9 sm:h-10'
    const selectedSessionLabel =
      session === AUTO_SESSION
        ? '自动选择最近会话'
        : session === ALL_GROUP_SESSIONS
          ? '全部群聊'
          : getSessionDisplayName(session, sessionInfoByName.get(session))

    return (
      <Select
        value={session}
        onValueChange={(value) => resetToFirstPage(() => setSession(value))}
        disabled={sessions.length === 0 && loading}
      >
        <SelectTrigger
          className={cn(
            controlClassName,
            inToolbar && 'w-full sm:w-[240px]',
            placement === 'sidebarRow' && 'w-full'
          )}
        >
          <div className="flex min-w-0 items-center gap-2">
            <SessionAvatar sessionInfo={sessionInfoByName.get(session)} />
            <span className="truncate">{selectedSessionLabel || '会话'}</span>
          </div>
        </SelectTrigger>
        <SelectContent>
          {session === AUTO_SESSION && (
            <SelectItem value={AUTO_SESSION} textValue="自动选择最近会话">
              自动选择最近会话
            </SelectItem>
          )}
          <SelectItem value={ALL_GROUP_SESSIONS} textValue="全部群聊">
            全部群聊
          </SelectItem>
          {sessions.map((item) => {
            const sessionInfo = sessionInfoByName.get(item)
            const sessionSubtitle = getSessionSubtitle(sessionInfo)
            const sessionDisplayName = getSessionDisplayName(item, sessionInfo)
            return (
              <SelectItem key={item} value={item} textValue={sessionDisplayName}>
                <div className="flex min-w-0 items-center gap-2">
                  <SessionAvatar sessionInfo={sessionInfo} />
                  <div className="min-w-0">
                    <div className="truncate">{sessionDisplayName}</div>
                    {sessionSubtitle && (
                      <div className="text-muted-foreground truncate text-xs">
                        {sessionSubtitle}
                      </div>
                    )}
                  </div>
                </div>
              </SelectItem>
            )
          })}
        </SelectContent>
      </Select>
    )
  }

  const renderBrowsingFilters = (placement: 'toolbar' | 'sidebar' = 'toolbar') => {
    const inToolbar = placement === 'toolbar'
    const controlClassName = inToolbar ? 'h-8' : 'h-9 sm:h-10'

    return (
      <>
        <div className={cn('relative', inToolbar ? 'w-full sm:w-[140px]' : 'w-24 shrink-0')}>
          <Input
            value={actionFilter}
            onChange={(event) => resetToFirstPage(() => setActionFilter(event.target.value))}
            className={controlClassName}
            placeholder="动作过滤"
          />
        </div>

        <div
          className={cn(
            'relative',
            inToolbar
              ? 'min-w-0 flex-[1_1_220px] sm:max-w-[520px] sm:min-w-[260px]'
              : 'min-w-0 flex-1'
          )}
        >
          <Search className="text-muted-foreground pointer-events-none absolute top-1/2 left-3 h-4 w-4 -translate-y-1/2" />
          <Input
            value={search}
            onChange={(event) => resetToFirstPage(() => setSearch(event.target.value))}
            className={cn(controlClassName, 'pl-9')}
            placeholder={inToolbar ? '搜索会话、文件名、模型或记录摘要' : '搜索会话、模型或摘要'}
          />
        </div>
      </>
    )
  }
  const renderBrowsingControls = (inToolbar = false) => (
    <>
      {renderTypeButton(inToolbar)}
      {renderBrowsingFilters('toolbar')}
    </>
  )
  const stageGroupOptions = stageCategoryRows.map((row) => ({
    id: row.key,
    label: row.label,
    count: row.items.length,
  }))
  const selectedStageGroups = new Set(
    stageGroupOptions
      .filter((option) => !collapsedStageRows.has(option.id))
      .map((option) => option.id)
  )
  const normalizedStageSearch = stageSearch.trim().toLowerCase()
  const visibleStageRows = stageCategoryRows
    .filter((row) => !collapsedStageRows.has(row.key))
    .map((row) => ({
      ...row,
      items: normalizedStageSearch
        ? row.items.filter(
            (item) =>
              item.name.toLowerCase().includes(normalizedStageSearch) ||
              formatStageName(item.name).toLowerCase().includes(normalizedStageSearch)
          )
        : row.items,
    }))
    .filter((row) => row.items.length > 0)
  const toggleStageGroup = (key: string) => {
    setCollapsedStageRows((current) => {
      const next = new Set(current)
      if (next.has(key)) next.delete(key)
      else next.add(key)
      return next
    })
  }

  const overviewToolbar = (
    <div className="flex w-full min-w-0 flex-col gap-2">
      <div className="flex w-full min-w-0 flex-wrap items-center gap-1.5">
        <div className="relative w-full min-w-[180px] sm:w-60">
          <Search className="text-muted-foreground pointer-events-none absolute top-1/2 left-2 h-3.5 w-3.5 -translate-y-1/2" />
          <Input
            value={stageSearch}
            onChange={(event) => setStageSearch(event.target.value)}
            className="h-8 pl-8 text-xs sm:text-sm"
            placeholder="筛选模块名"
            aria-label="筛选模块名"
          />
        </div>
        <FilterPanelToggle
          label="分组"
          open={stageGroupsOpen}
          selectedCount={selectedStageGroups.size}
          total={stageGroupOptions.length}
          controls="reasoning-group-panel"
          onOpenChange={setStageGroupsOpen}
        />
        <span className="flex-1" />
        {renderReturnButton(true)}
        {renderImportButton()}
        {renderRefreshButton('toolbar')}
      </div>
      {stageGroupsOpen && (
        <FilterPanel
          id="reasoning-group-panel"
          title="分组"
          options={stageGroupOptions}
          selected={selectedStageGroups}
          onToggle={toggleStageGroup}
          onSelectAll={() => setCollapsedStageRows(new Set())}
          onSelectNone={() =>
            setCollapsedStageRows(new Set(stageGroupOptions.map((option) => option.id)))
          }
        />
      )}
    </div>
  )
  const browsingToolbar = (
    <div className="flex w-full min-w-0 flex-wrap items-center gap-1.5">
      {renderReturnButton(true)}
      {renderBrowsingControls(true)}
      <span className="flex-1" />
      {renderRefreshButton('toolbar')}
    </div>
  )
  const toolbarContent = browsingStage ? browsingToolbar : overviewToolbar
  const toolbarPortal =
    embedded && toolbarVisible && toolbarRoot ? createPortal(toolbarContent, toolbarRoot) : null
  const showToolbarInline = !embedded || !toolbarRoot
  const statusPortal =
    embedded && toolbarVisible && statusRoot && !browsingStage
      ? createPortal(
          <span
            data-reasoning-status="true"
            className="flex items-center gap-2 text-xs whitespace-nowrap"
          >
            <StatusLight status={recentStageNames.size > 0 ? 'on' : 'off'} decorative />
            一小时内有请求
            <span className="text-muted-foreground tabular-nums">
              {recentStageNames.size} / {stageCards.length} 个模块
            </span>
          </span>,
          statusRoot
        )
      : null

  const renderStageTable = () => (
    <DataPanel
      padding="none"
      role="table"
      aria-label="推理过程类型"
      data-reasoning-stage-table="true"
      className="min-h-0 flex-1 overflow-auto text-sm"
    >
      <div role="row" data-rows-head="true" className={STAGE_TABLE_GRID}>
        <span role="columnheader" aria-label="状态" />
        <span role="columnheader">模块</span>
        <span role="columnheader" className="text-right max-sm:hidden">
          会话
        </span>
        <span role="columnheader" className="max-sm:hidden">
          最近一次
        </span>
        <span role="columnheader" className="sr-only">
          操作
        </span>
      </div>
      {visibleStageRows.map((row) => (
        <Fragment key={row.key}>
          <div role="row" data-rows-group="true">
            <span role="cell">
              <span>{row.label}</span>
              <span className="text-muted-foreground ml-2 font-normal tabular-nums">
                {row.items.length} 个模块
              </span>
            </span>
          </div>
          {row.items.map((item) => {
            const recent = recentStageNames.has(item.name)
            const stageLabel = formatStageName(item.name)
            return (
              <div
                key={item.name}
                role="row"
                data-rows-row="true"
                data-reasoning-stage-row="true"
                className={cn(STAGE_TABLE_GRID, 'relative cursor-pointer')}
              >
                <span role="cell">
                  <StatusLight
                    status={recent ? 'on' : 'off'}
                    glow={recent}
                    label={recent ? '一小时内有请求' : '近期无请求'}
                  />
                </span>
                <span role="cell" className="min-w-0">
                  {/* 整行都是这颗键的点击区（伸展到行的伪元素），删除键浮在它上面 */}
                  <button
                    type="button"
                    onClick={() => enterStage(item.name)}
                    className="focus-visible:ring-ring flex max-w-full min-w-0 flex-wrap items-baseline gap-x-3 gap-y-0.5 text-left after:absolute after:inset-0 after:content-[''] focus-visible:ring-2 focus-visible:outline-none"
                  >
                    <span className="text-primary font-mono text-[13px] tracking-wide break-all">
                      {item.name}
                    </span>{' '}
                    {stageLabel !== item.name && (
                      <span className="font-semibold">{stageLabel}</span>
                    )}
                  </button>
                  <span className="text-muted-foreground block text-xs sm:hidden">
                    {item.session_count} 个会话
                  </span>
                </span>
                <span role="cell" className="text-right tabular-nums max-sm:hidden">
                  {item.session_count}
                </span>
                <span
                  role="cell"
                  className="text-muted-foreground text-xs tabular-nums max-sm:hidden"
                >
                  {item.latest_modified_at > 0 ? formatTime(null, item.latest_modified_at) : '—'}
                </span>
                <span role="cell" className="relative z-10 flex justify-end">
                  <Button
                    type="button"
                    variant="destructive"
                    size="icon-xs"
                    title={`清空${stageLabel}`}
                    aria-label={`清空${stageLabel}`}
                    disabled={clearingStage === item.name}
                    onClick={() => setPendingClearStage(item)}
                  >
                    {clearingStage === item.name ? (
                      <Loader2 className="h-3.5 w-3.5 animate-spin" />
                    ) : (
                      <Trash2 className="h-3.5 w-3.5" />
                    )}
                  </Button>
                </span>
              </div>
            )
          })}
        </Fragment>
      ))}
      {!loading && visibleStageRows.length === 0 && (
        <div className="text-muted-foreground px-3 py-10 text-center text-sm">
          {stageCards.length === 0 ? '没有找到推理过程类型' : '没有符合筛选的模块'}
        </div>
      )}
    </DataPanel>
  )

  const pendingClearStageLabel = pendingClearStage ? formatStageName(pendingClearStage.name) : ''
  const pendingClearStageDeleting = pendingClearStage
    ? clearingStage === pendingClearStage.name
    : false

  return (
    <div
      data-reasoning-process="true"
      className={cn(
        'flex h-full min-h-0 flex-col gap-2 overflow-hidden sm:gap-3',
        embedded ? 'p-0' : 'p-1'
      )}
    >
      {/* 手机页头右上角：导出当前推理过程（嵌在日志页时只在推理页签可见时挂上） */}
      {(!embedded || toolbarVisible) && (
        <MobileHeaderActions>
          <button
            type="button"
            aria-label="导出推理过程"
            onClick={handleDownloadReasoningJson}
            data-mobile-header-icon-button="true"
            className={cn(
              'flex h-11 w-11 items-center justify-center rounded-full',
              MOBILE_GLASS_CLASS
            )}
          >
            <Download className="h-5 w-5" strokeWidth={1.7} />
          </button>
        </MobileHeaderActions>
      )}
      {toolbarPortal}
      {statusPortal}
      <input
        ref={importInputRef}
        type="file"
        accept=".json,application/json"
        className="hidden"
        onChange={(event) => void handleImportReasoning(event.target.files?.[0])}
      />
      <AlertDialog
        open={Boolean(pendingClearStage)}
        onOpenChange={(open) => {
          if (!open && !pendingClearStageDeleting) {
            setPendingClearStage(null)
          }
        }}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>清空推理过程记录</AlertDialogTitle>
            <AlertDialogDescription>
              将清空「{pendingClearStageLabel}」下的全部推理过程日志。
              {pendingClearStage?.session_count
                ? ` 当前包含 ${pendingClearStage.session_count} 个会话。`
                : ''}
              此操作不可撤销。
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={pendingClearStageDeleting}>取消</AlertDialogCancel>
            <AlertDialogAction
              variant="destructive"
              disabled={pendingClearStageDeleting}
              onClick={(event) => {
                event.preventDefault()
                void handleConfirmClearStage()
              }}
            >
              {pendingClearStageDeleting ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : null}
              确认清空
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      {!embedded && (
        <div className="flex flex-shrink-0 items-start justify-between gap-3">
          <div>
            <h1 className="text-foreground text-xl font-semibold tracking-normal">推理过程</h1>
            <p className="text-muted-foreground text-sm">
              浏览 logs/maisaka_prompt 下的 prompt 记录
            </p>
          </div>
        </div>
      )}

      {showToolbarInline && <div className="shrink-0">{toolbarContent}</div>}

      {error && (
        <div className="border-destructive/30 bg-destructive/10 text-destructive rounded-md border px-3 py-2 text-sm">
          {error}
        </div>
      )}

      {!browsingStage ? (
        renderStageTable()
      ) : (
        <div
          className={cn(
            // 移动端各面板按内容高度排列且不收缩，避免列表溢出后与详情重叠；桌面端各栏各自滚动
            'flex min-h-0 flex-1 flex-col gap-2 overflow-x-hidden overflow-y-auto transition-[gap,grid-template-columns] duration-300 ease-out lg:grid lg:overflow-visible max-lg:[&>div]:shrink-0',
            replayPanelOpen
              ? 'lg:grid-cols-[320px_minmax(0,1fr)_420px] xl:grid-cols-[360px_minmax(0,1fr)_460px]'
              : 'lg:grid-cols-[340px_minmax(0,1fr)] xl:grid-cols-[380px_minmax(0,1fr)]'
          )}
        >
          <div
            data-reasoning-panel="true"
            className="bg-background flex min-h-0 flex-col overflow-hidden rounded-md border transition-[opacity,transform,border-width] duration-300 ease-out"
          >
            {embedded && browsingStage && (
              <div
                data-reasoning-panel-toolbar="true"
                className="flex flex-shrink-0 flex-col gap-2 border-b p-2"
              >
                <div className="flex items-center gap-2">
                  {renderTypeButton(true)}
                  <div className="min-w-0 flex-1">{renderSessionSelect('sidebarRow')}</div>
                  {renderRefreshButton('toolbar')}
                </div>
                <div className="flex items-center gap-2">{renderBrowsingFilters('sidebar')}</div>
              </div>
            )}
            <ScrollArea
              data-reasoning-screen="true"
              data-reasoning-list="true"
              className="min-h-0 flex-1 max-lg:h-auto max-lg:flex-none max-lg:overflow-visible max-lg:[&>[data-dashboard-scrollbar]]:hidden"
              viewportClassName="max-lg:h-auto max-lg:!overflow-visible max-lg:overscroll-auto"
              scrollbars="vertical"
            >
              <div data-reasoning-list-items="true" className="space-y-1 p-1.5 sm:p-2">
                {items.map((item) => {
                  const active =
                    selected?.stage === item.stage &&
                    selected?.session_id === item.session_id &&
                    selected?.stem === item.stem
                  const durationText = formatDurationMs(item.duration_ms)
                  const metadataText = getReasoningMetadataText(item)
                  const rawPreviewText =
                    item.display_title || item.output_preview || item.action_preview
                  // 规划器没有调用任何工具时，这一轮就是不回复；用次要颜色标出，不和有动作的记录抢视线
                  const noReply = !rawPreviewText && item.stage === 'planner'
                  const previewText = rawPreviewText
                    ? formatPromptPreviewText(rawPreviewText)
                    : noReply
                      ? '不回复'
                      : ''
                  return (
                    <button
                      key={`${item.stage}/${item.session_id}/${item.stem}`}
                      type="button"
                      data-reasoning-list-item="true"
                      data-active={active}
                      onClick={() => setSelected(item)}
                      className={cn(
                        'flex w-full flex-col gap-1.5 rounded-md border px-2.5 py-2 text-left text-sm transition-colors sm:gap-2 sm:px-3',
                        active
                          ? 'border-primary bg-primary/10 text-foreground'
                          : 'hover:border-border hover:bg-muted/60 border-transparent'
                      )}
                    >
                      <div className="flex items-start justify-between gap-2">
                        <div className="min-w-0 flex-1">
                          {previewText && (
                            <div className="flex min-w-0 items-start gap-1.5">
                              {previewText && (
                                <div
                                  className={cn(
                                    'line-clamp-2 min-w-0 text-sm',
                                    noReply
                                      ? 'text-muted-foreground font-normal'
                                      : 'text-foreground font-medium'
                                  )}
                                  title={previewText}
                                >
                                  {previewText}
                                </div>
                              )}
                            </div>
                          )}
                        </div>
                        <span className="text-muted-foreground flex shrink-0 items-center gap-1 text-xs">
                          <Clock className="h-3.5 w-3.5" />
                          {formatTime(item.timestamp, item.modified_at)}
                        </span>
                      </div>
                      {metadataText && (
                        <div
                          className="text-muted-foreground flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1 text-xs"
                          title={metadataText}
                        >
                          {item.model_name && (
                            <span className="inline-flex min-w-0 items-center gap-1">
                              <Cpu className="h-3.5 w-3.5 shrink-0" />
                              <span className="truncate">{item.model_name}</span>
                            </span>
                          )}
                          {durationText && (
                            <span className="inline-flex items-center gap-1">
                              <Timer className="h-3.5 w-3.5 shrink-0" />
                              {durationText}
                            </span>
                          )}
                          {item.prompt_tokens !== null && (
                            <span className="inline-flex items-center gap-1">
                              {formatTokenUsage(
                                item.prompt_tokens,
                                item.completion_tokens,
                                item.total_tokens
                              )}
                            </span>
                          )}
                          <span className="shrink-0">{formatSize(item.size)}</span>
                        </div>
                      )}
                    </button>
                  )
                })}
                {!loading && items.length === 0 && (
                  <div className="text-muted-foreground px-3 py-10 text-center text-sm">
                    没有找到推理过程记录
                  </div>
                )}
              </div>
            </ScrollArea>
            <div
              data-reasoning-panel-footer="true"
              className="flex h-10 flex-shrink-0 items-center justify-between border-t px-2"
            >
              {renderImportButton()}
              <Button
                variant="outline"
                size="sm"
                className="h-8 w-8 p-0"
                aria-label="上一页"
                title="上一页"
                disabled={page <= 1 || loading}
                onClick={() => setPage((current) => Math.max(1, current - 1))}
              >
                <ChevronLeft className="h-4 w-4" />
              </Button>
              {/* 记录数和页码并进翻页栏，列表上方不再单独占一行 */}
              <div
                data-reasoning-panel-count="true"
                className="text-muted-foreground flex min-w-0 flex-1 items-center justify-center gap-3 px-2 text-xs"
              >
                <span className="truncate">{total} 条记录</span>
                <span className="shrink-0">
                  第 {page} / {totalPages} 页
                </span>
              </div>
              <Button
                variant="outline"
                size="sm"
                className="h-8 w-8 p-0"
                aria-label="下一页"
                title="下一页"
                disabled={page >= totalPages || loading}
                onClick={() => setPage((current) => Math.min(totalPages, current + 1))}
              >
                <ChevronRight className="h-4 w-4" />
              </Button>
            </div>
          </div>

          <div
            data-reasoning-panel="true"
            className={cn(
              'bg-background flex min-h-0 flex-col overflow-hidden rounded-md border',
              !selected && 'max-lg:hidden'
            )}
          >
            {replayPanelOpen ? (
              <ReplayItemEditorColumn
                selectedTitle={selectedTitle}
                items={replayItems}
                updateItem={updateReplayItem}
                addItem={addReplayItem}
                deleteItem={deleteReplayItem}
                onClose={() => setReplayPanelOpen(false)}
              />
            ) : (
              <Tabs
                value={activePreview}
                onValueChange={(value) => setActivePreview(value as 'structured' | 'text' | 'html')}
                className="flex min-h-0 flex-1 flex-col max-lg:flex-none"
              >
                <div className="relative min-h-0 flex-1 overflow-hidden max-lg:flex-none">
                  <ScrollArea
                    data-reasoning-screen="true"
                    className="h-full transition-transform duration-300 ease-out max-lg:h-auto max-lg:flex-none max-lg:overflow-visible max-lg:[&>[data-dashboard-scrollbar]]:hidden"
                    scrollbars="vertical"
                    viewportClassName="overscroll-auto max-lg:h-auto max-lg:!overflow-visible lg:overscroll-contain"
                  >
                    <div className="min-h-full min-w-0">
                      <div
                        data-reasoning-panel-header="true"
                        className="flex min-h-10 flex-col gap-1.5 border-b px-3 py-1.5 sm:px-4 sm:py-2 xl:flex-row xl:items-center xl:justify-between"
                      >
                        <div className="min-w-0 flex-1">
                          <div className="truncate text-sm font-medium">{selectedTitle}</div>
                          {(headerMeta.sessionId || headerMeta.callId || selectedTokenText) && (
                            <div className="text-muted-foreground mt-0.5 flex min-w-0 flex-wrap gap-x-3 gap-y-0 text-xs leading-4">
                              {headerMeta.sessionId && (
                                <span className="min-w-0 truncate">
                                  会话ID: {headerMeta.sessionId}
                                </span>
                              )}
                              {headerMeta.callId && (
                                <span className="min-w-0 truncate">
                                  调用ID: {headerMeta.callId}
                                </span>
                              )}
                              {selectedTokenText && <span>{selectedTokenText}</span>}
                            </div>
                          )}
                          {!selected && (
                            <div className="text-muted-foreground truncate text-xs">
                              从记录列表选择一条记录
                            </div>
                          )}
                        </div>
                        {selected && (
                          <div className="text-muted-foreground flex min-w-0 flex-wrap items-center gap-2 text-xs">
                            {/* 只有结构化一种视图时不显示切换键；旧记录带文本或 HTML 时才需要切换 */}
                            {(previewTabMode !== 'structured' || selected.html_path) && (
                              <TabsList className="h-8 rounded-md">
                                {previewTabMode === 'structured' && (
                                  <TabsTrigger
                                    value="structured"
                                    className="h-6 gap-1 px-2 text-xs"
                                  >
                                    <FileJson className="h-3.5 w-3.5" />
                                    结构化
                                  </TabsTrigger>
                                )}
                                {previewTabMode === 'text' && (
                                  <TabsTrigger value="text" className="h-6 gap-1 px-2 text-xs">
                                    <FileText className="h-3.5 w-3.5" />
                                    文本
                                  </TabsTrigger>
                                )}
                                {selected.html_path && (
                                  <TabsTrigger value="html" className="h-6 gap-1 px-2 text-xs">
                                    <Code2 className="h-3.5 w-3.5" />
                                    HTML
                                  </TabsTrigger>
                                )}
                              </TabsList>
                            )}
                            <CopyButton
                              variant="outline"
                              size="sm"
                              className="h-8"
                              onCopy={handleCopyPrompt}
                              label="复制"
                              copiedLabel="已复制"
                              disabled={
                                contentLoading ||
                                !(
                                  textContent ||
                                  buildStructuredPromptCopyText(structuredPrompt) ||
                                  jsonContent
                                )
                              }
                              title="复制完整 Prompt"
                            />
                            <Popover>
                              <PopoverTrigger asChild>
                                <Button
                                  variant="outline"
                                  size="sm"
                                  className="h-8 gap-1.5"
                                  disabled={contentLoading || !jsonContent.trim()}
                                  title="导出当前 JSON"
                                >
                                  <Download className="h-3.5 w-3.5" />
                                  导出
                                </Button>
                              </PopoverTrigger>
                              <PopoverContent align="end" className="w-72">
                                <div className="space-y-3">
                                  <div>
                                    <div className="text-sm font-semibold">导出推理过程</div>
                                    <div className="text-muted-foreground mt-1 text-xs leading-5">
                                      下载当前记录的 JSON。
                                    </div>
                                  </div>
                                  <div className="flex items-center justify-between gap-3 rounded-md border px-3 py-2">
                                    <Label
                                      htmlFor="reasoning-export-erase-nickname"
                                      className="cursor-pointer text-sm font-medium"
                                    >
                                      抹去昵称
                                    </Label>
                                    <Switch
                                      id="reasoning-export-erase-nickname"
                                      checked={eraseNicknameOnExport}
                                      onCheckedChange={setEraseNicknameOnExport}
                                    />
                                  </div>
                                  <Button
                                    className="h-8 w-full gap-1.5"
                                    size="sm"
                                    onClick={handleDownloadReasoningJson}
                                    disabled={contentLoading || !jsonContent.trim()}
                                  >
                                    <Download className="h-3.5 w-3.5" />
                                    下载 JSON
                                  </Button>
                                </div>
                              </PopoverContent>
                            </Popover>
                            <Button
                              variant="outline"
                              size="sm"
                              className="h-8 gap-1.5"
                              onClick={() => setReplayPanelOpen(true)}
                              disabled={
                                contentLoading ||
                                (structuredPrompt?.request_items.length ?? 0) === 0
                              }
                              title="编辑 Items 并重放本次请求"
                            >
                              <Play className="h-3.5 w-3.5" />
                              重放
                            </Button>
                            {selected.text_path && (
                              <span className="inline-flex items-center gap-1">
                                <FileText className="h-3.5 w-3.5" />
                                txt
                              </span>
                            )}
                            {selected.html_path && (
                              <span className="inline-flex items-center gap-1">
                                <FileCode2 className="h-3.5 w-3.5" />
                                html
                              </span>
                            )}
                          </div>
                        )}
                      </div>

                      {selected?.json_path && (
                        <RelatedStepsCard
                          records={relatedRecords}
                          current={selected}
                          loading={relatedLoading}
                          error={relatedError}
                          onSelect={openReasoningRecord}
                        />
                      )}
                      <TabsContent value="structured" className="m-0">
                        {contentLoading ? (
                          <div className="flex min-h-[360px] items-center justify-center p-4">
                            <ThinkingIllustration />
                          </div>
                        ) : structuredPrompt ? (
                          <div className="space-y-2 p-2 sm:space-y-3 sm:p-3">
                            {selected?.stage === 'llm_error' && (
                              <LlmErrorDetails prompt={structuredPrompt} />
                            )}

                            {/* 最终输出放在最上面，用一道粗分割线和下面的请求过程隔开 */}
                            <div data-reasoning-output="true" className="border-b-2 pb-3">
                              <ContextItemTimeline
                                title={structuredPrompt.presentation?.output_title || '输出 Items'}
                                items={structuredPrompt.output_items}
                                avatarMap={messageAvatarMap}
                                botSelfNames={botSelfNames}
                              />
                              {selected?.stage === 'expression_selector' && (
                                <div className="mt-3 space-y-1.5 text-sm">
                                  <div className="font-medium">已选表达</div>
                                  {selected.selected_expressions?.length ? (
                                    selected.selected_expressions.map((expression, index) => (
                                      <div key={index} className="break-words whitespace-pre-wrap">
                                        {expression.situation} → {expression.style}
                                      </div>
                                    ))
                                  ) : (
                                    <div className="text-muted-foreground">
                                      {selected.selected_expressions
                                        ? '未选择表达'
                                        : '无法从记录还原已选表达'}
                                    </div>
                                  )}
                                </div>
                              )}
                            </div>

                            {headerMeta.remainingText && (
                              <div className="rounded-md border p-2.5 sm:p-3">
                                <NaturalLanguageText
                                  text={headerMeta.remainingText}
                                  avatarMap={messageAvatarMap}
                                />
                              </div>
                            )}

                            {structuredPrompt.jargon_learning_calls &&
                              structuredPrompt.jargon_learning_calls.length > 0 && (
                                <div className="space-y-3">
                                  {structuredPrompt.jargon_learning_calls.map(
                                    (llmCall, callIndex) => (
                                      <div
                                        key={`${llmCall.inference_stage}-${callIndex}`}
                                        className="space-y-2 rounded-md border p-2.5 sm:p-3"
                                      >
                                        <div className="flex flex-wrap items-center gap-2">
                                          <Badge variant="secondary">
                                            #{callIndex + 1} {llmCall.inference_stage}
                                          </Badge>
                                          {llmCall.metadata?.model_name && (
                                            <span className="text-muted-foreground inline-flex items-center gap-1 text-xs">
                                              <Cpu className="h-3.5 w-3.5" />
                                              {llmCall.metadata.model_name}
                                            </span>
                                          )}
                                          {typeof llmCall.metadata?.duration_ms === 'number' && (
                                            <span className="text-muted-foreground inline-flex items-center gap-1 text-xs">
                                              <Timer className="h-3.5 w-3.5" />
                                              {formatDurationMs(llmCall.metadata.duration_ms)}
                                            </span>
                                          )}
                                        </div>

                                        <ContextItemTimeline
                                          title="请求 Items"
                                          items={llmCall.request_items}
                                          avatarMap={messageAvatarMap}
                                          botSelfNames={botSelfNames}
                                        />

                                        <GenerationAttemptTimeline
                                          attempts={llmCall.generation_attempts}
                                          referenceRequestItems={llmCall.request_items}
                                        />

                                        <ContextItemTimeline
                                          title="输出 Items"
                                          items={llmCall.output_items}
                                          avatarMap={messageAvatarMap}
                                          botSelfNames={botSelfNames}
                                        />
                                      </div>
                                    )
                                  )}
                                </div>
                              )}

                            <ContextItemTimeline
                              title="请求 Items"
                              items={structuredPrompt.request_items}
                              avatarMap={messageAvatarMap}
                              botSelfNames={botSelfNames}
                            />

                            <GenerationAttemptTimeline
                              attempts={structuredPrompt.generation_attempts}
                              referenceRequestItems={structuredPrompt.request_items}
                            />

                            {structuredPrompt.tool_definitions &&
                              structuredPrompt.tool_definitions.length > 0 && (
                                <ToolDefinitionsCollapsible
                                  toolDefinitions={structuredPrompt.tool_definitions}
                                />
                              )}
                          </div>
                        ) : (
                          <div className="text-muted-foreground flex min-h-[360px] items-center justify-center text-sm">
                            没有结构化内容
                          </div>
                        )}
                      </TabsContent>

                      <TabsContent value="text" className="m-0">
                        {contentLoading ? (
                          <div className="flex min-h-[360px] items-center justify-center p-4">
                            <ThinkingIllustration />
                          </div>
                        ) : (
                          <pre className="text-foreground min-h-[280px] p-3 font-mono text-xs leading-5 break-words whitespace-pre-wrap sm:min-h-[360px] sm:p-4">
                            {textContent || '没有文本内容'}
                          </pre>
                        )}
                      </TabsContent>

                      <TabsContent value="html" className="m-0">
                        {selected?.html_path && htmlPreviewUrl ? (
                          <iframe
                            title="推理过程 HTML 预览"
                            src={htmlPreviewUrl}
                            sandbox=""
                            className="h-[58vh] min-h-[320px] w-full border-0 bg-white sm:h-[70vh] sm:min-h-[420px]"
                          />
                        ) : (
                          <div className="text-muted-foreground flex min-h-[360px] items-center justify-center text-sm">
                            没有 HTML 预览
                          </div>
                        )}
                      </TabsContent>
                    </div>
                  </ScrollArea>
                </div>
              </Tabs>
            )}
          </div>
          <ReasoningReplayPanel
            open={replayPanelOpen}
            onClose={() => setReplayPanelOpen(false)}
            selected={selected}
            selectedTitle={selectedTitle}
            structuredPrompt={structuredPrompt}
            items={replayItems}
          />
        </div>
      )}
    </div>
  )
}
