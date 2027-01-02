import { queryOptions } from '@tanstack/react-query'

import { getHostRuntime } from '@/host/state'
import { backendApi } from '@/lib/http'

const API_BASE = '/api/webui/annual-report'

export const DEFAULT_ANNUAL_REPORT_YEAR = 2026

/** 计算年度总结的目标年份：12 月总结当年，1–11 月总结刚结束的上一年，且不早于 2026。 */
export function getPreferredAnnualReportYear(now: Date = new Date()): number {
  const targetYear = now.getMonth() === 11 ? now.getFullYear() : now.getFullYear() - 1
  return Math.max(DEFAULT_ANNUAL_REPORT_YEAR, targetYear)
}

export type ReportTier = 'empty' | 'starter' | 'light' | 'full'
export type ModuleStatus = 'ok' | 'empty' | 'disabled' | 'error'

export interface AnnualReportBotProfile {
  nickname: string
  avatar_url: string | null
  platforms: string[]
}

export interface AnnualReportYearSummary {
  year: number
  tier: ReportTier
  real_messages: number
  local_messages: number
}

export interface AnnualReportMetaResponse {
  available_years: number[]
  default_year: number
  cached_years: number[]
  bot_profile: AnnualReportBotProfile
  year_summaries: AnnualReportYearSummary[]
}

export interface AnnualReportDataCoverage {
  messages_start: string | null
  messages_end: string | null
  excluded_local_messages: number
  has_real_messages: boolean
  has_cost_config: boolean
  jargon_records_since: string | null
  cache_metrics_since: string | null
  tool_records_since: string | null
}

export interface AnnualReportDailyPoint {
  date: string
  count: number
}

export interface AnnualReportMilestoneMessage {
  timestamp: string
  session_name: string
  snippet: string
  is_bot: boolean
}

export interface AnnualReportOverview {
  total_messages: number
  bot_replies: number
  user_messages: number
  bot_chars: number
  active_days: number
  max_streak_days: number
  max_streak_start: string | null
  max_streak_end: string | null
  online_hours: number
  monthly_counts: number[]
  daily_heatmap: AnnualReportDailyPoint[]
  peak_month: number | null
  peak_month_count: number
  busiest_day: string | null
  busiest_day_count: number
  first_message: AnnualReportMilestoneMessage | null
  last_message: AnnualReportMilestoneMessage | null
}

export interface AnnualReportMidnightMoment {
  time_str: string
  date_str: string
  session_name: string
  person_name: string | null
}

export interface AnnualReportRhythm {
  hourly_distribution: number[]
  weekday_distribution: number[]
  peak_hour: number
  peak_weekday: number
  weekend_delta_pct: number
  midnight_count: number
  latest_midnight_moment: AnnualReportMidnightMoment | null
}

export interface AnnualReportChatRankItem {
  name: string
  platform: string
  message_count: number
  bot_reply_count: number
}

export interface AnnualReportFriendRankItem {
  name: string
  platforms: string[]
  interaction_count: number
}

export interface AnnualReportNicknameChanger {
  name: string
  alias_count: number
}

export interface AnnualReportSocial {
  total_groups: number
  total_private_chats: number
  active_platforms: string[]
  new_friends_count: number
  top_groups: AnnualReportChatRankItem[]
  top_private_chats: AnnualReportChatRankItem[]
  top_friends: AnnualReportFriendRankItem[]
  top_nickname_changer: AnnualReportNicknameChanger | null
}

export interface AnnualReportEmojiItem {
  image_id: number
  description: string
  count: number
  image_url: string
}

export interface AnnualReportEmojisModule {
  status: ModuleStatus
  error_detail: string | null
  seen_images_count: number
  library_total: number
  top_emojis: AnnualReportEmojiItem[]
}

export interface AnnualReportJargonItem {
  word: string
  count: number
  meaning: string
}

export interface AnnualReportJargonsModule {
  status: ModuleStatus
  error_detail: string | null
  total_active: number
  top_jargon_group: { name: string; count: number } | null
  top_jargons: AnnualReportJargonItem[]
  coverage_note: string | null
}

export interface AnnualReportExpressionItem {
  situation: string
  style: string
  count: number
}

export interface AnnualReportExpressionsModule {
  status: ModuleStatus
  error_detail: string | null
  total_active: number
  top_expressions: AnnualReportExpressionItem[]
  recent_review_egg: { blocked: number; rescued: number } | null
}

export interface AnnualReportMemoryMoment {
  date: string
  title: string
  summary: string
}

export interface AnnualReportMemoryBond {
  label: string
  score: number
}

export interface AnnualReportMemoriesModule {
  status: ModuleStatus
  error_detail: string | null
  episodes_count: number
  relations_count: number
  seasonal_moments: AnnualReportMemoryMoment[]
  top_bonds: AnnualReportMemoryBond[]
}

export interface AnnualReportSoul {
  emojis: AnnualReportEmojisModule
  jargons: AnnualReportJargonsModule
  expressions: AnnualReportExpressionsModule
  memories: AnnualReportMemoriesModule
}

export interface AnnualReportModelShare {
  name: string
  tokens: number
  pct: number
}

export interface AnnualReportToolItem {
  name: string
  count: number
  pct: number
}

export interface AnnualReportEcoModule {
  status: ModuleStatus
  error_detail?: string | null
  total_calls: number
  success_rate: number | null
  top_tools: AnnualReportToolItem[]
  schedules_count: number
  pet_skin: string | null
  pet_explorations: number
  pet_screen_peeks: number
  coverage_note: string | null
}

export interface AnnualReportCompute {
  status: ModuleStatus
  error_detail: string | null
  total_tokens: number
  prompt_tokens: number
  completion_tokens: number
  cache_saved_tokens: number
  cache_hit_rate: number | null
  estimated_cost: number | null
  models: AnnualReportModelShare[]
  eco: AnnualReportEcoModule
}

export type PersonaScoreKey = 'chatty' | 'night_owl' | 'meme' | 'bond'

export interface AnnualReportPersonaScore {
  key: PersonaScoreKey
  label: string
  value: number
}

export interface AnnualReportPersona {
  title: string
  badge: string
  portrait: string
  book_equivalence: string
  cache_equivalence: string
  scores: AnnualReportPersonaScore[]
  letter_concise: string
  letter_concise_masked: string
  letter_warm: string
  letter_warm_masked: string
}

export interface AnnualReportResponse {
  year: number
  generated_at: string
  from_cache: boolean
  include_local: boolean
  tier: ReportTier
  bot_name: string
  bot_avatar_url: string | null
  data_coverage: AnnualReportDataCoverage
  overview: AnnualReportOverview
  rhythm: AnnualReportRhythm
  social: AnnualReportSocial
  soul: AnnualReportSoul
  compute: AnnualReportCompute
  persona: AnnualReportPersona
}

export interface AnnualOwnerMessageResponse {
  year: number
  bot_name: string
  content: string
  model_name: string
  personality_hint: string
  generated_at: string
}

export interface GenerateAnnualOwnerMessageOptions {
  locale?: string
  vow?: string
  signal?: AbortSignal
}

export interface FetchAnnualReportOptions {
  includeLocal?: boolean
  refresh?: boolean
  signal?: AbortSignal
}

export interface AnnualReportQueryConfig {
  includeLocal?: boolean
  botId?: string | null
  enabled?: boolean
}

export const annualReportKeys = {
  all: ['annual-report'] as const,
  meta: (botId: string | null = getHostRuntime().selected_bot_id) =>
    ['annual-report', 'meta', botId ?? 'standalone'] as const,
  detail: (
    year: number,
    includeLocal = false,
    botId: string | null = getHostRuntime().selected_bot_id
  ) => ['annual-report', 'detail', botId ?? 'standalone', year, includeLocal] as const,
}

export function fetchAnnualReportMeta(signal?: AbortSignal): Promise<AnnualReportMetaResponse> {
  return backendApi.get<AnnualReportMetaResponse>(`${API_BASE}/meta`, {
    signal,
    errorMessage: '获取年度总结元信息失败',
  })
}

export function fetchAnnualReport(
  year: number,
  opts: FetchAnnualReportOptions = {}
): Promise<AnnualReportResponse> {
  const { includeLocal = false, refresh = false, signal } = opts
  return backendApi.get<AnnualReportResponse>(`${API_BASE}/${encodeURIComponent(year)}`, {
    query: {
      include_local: includeLocal,
      refresh,
    },
    cache: refresh ? 'no-store' : undefined,
    signal,
    errorMessage: `获取 ${year} 年度总结失败`,
  })
}

export function generateAnnualOwnerMessage(
  year: number,
  opts: GenerateAnnualOwnerMessageOptions = {}
): Promise<AnnualOwnerMessageResponse> {
  return backendApi.post<AnnualOwnerMessageResponse>(
    `${API_BASE}/${encodeURIComponent(year)}/owner-message`,
    {
      body: {
        locale: opts.locale ?? 'zh-CN',
        vow: opts.vow,
      },
      signal: opts.signal,
      errorMessage: '生成麦麦年度寄语失败',
    }
  )
}

export function annualReportMetaQueryOptions(
  botId: string | null = getHostRuntime().selected_bot_id
) {
  return queryOptions({
    queryKey: annualReportKeys.meta(botId),
    queryFn: ({ signal }) => fetchAnnualReportMeta(signal),
    staleTime: 60_000,
  })
}

export function annualReportQueryOptions(year: number, opts: AnnualReportQueryConfig = {}) {
  const includeLocal = opts.includeLocal ?? false
  const botId = opts.botId !== undefined ? opts.botId : getHostRuntime().selected_bot_id
  return queryOptions({
    queryKey: annualReportKeys.detail(year, includeLocal, botId),
    queryFn: ({ signal }) => fetchAnnualReport(year, { includeLocal, signal }),
    enabled: (opts.enabled ?? true) && Number.isInteger(year) && year >= 2000,
    staleTime: 5 * 60_000,
  })
}
