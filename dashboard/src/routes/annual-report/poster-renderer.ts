import chibiCheer from '@/assets/annual-report/chibi-cheer.webp'
import maimaiAvatar from '@/assets/annual-report/maimai-avatar.webp'
import maimaiStanding from '@/assets/annual-report/maimai-standing.webp'
import { resolveApiPath } from '@/lib/api-base'
import type { AnnualReportResponse } from '@/lib/annual-report-api'

export const POSTER_VOWS: readonly string[] = [
  '明年少熬夜',
  '多教麦麦新梗',
  '聊满 365 天',
  '多带桌宠探险',
]

export const POSTER_STYLE_LABELS: readonly string[] = [
  'BENTO 拼贴',
  'DARKROOM',
  '立绘典藏信笺',
]

export interface PosterSwatch {
  id: 'acid' | 'paper' | 'mint' | 'cobalt' | 'pink'
  name: string
  bg: string
  cardBg: string
  surfaceBg: string
  accent: string
  accent2: string
  accent3: string
  ink: string
  muted: string
}

export const POSTER_SWATCHES: readonly PosterSwatch[] = [
  {
    id: 'acid',
    name: '酸橙黑',
    bg: '#0b0b0b',
    cardBg: '#141414',
    surfaceBg: '#1d1d20',
    accent: '#d4ff00',
    accent2: '#ff4da6',
    accent3: '#2233ff',
    ink: '#ffffff',
    muted: '#a1a1aa',
  },
  {
    id: 'paper',
    name: '纸面印',
    bg: '#f6f6f2',
    cardBg: '#ffffff',
    surfaceBg: '#efefea',
    accent: '#0b0b0b',
    accent2: '#ff5a1f',
    accent3: '#2233ff',
    ink: '#0b0b0b',
    muted: '#52525b',
  },
  {
    id: 'mint',
    name: '薄荷绿',
    bg: '#0b1912',
    cardBg: '#11261b',
    surfaceBg: '#173324',
    accent: '#22c55e',
    accent2: '#d4ff00',
    accent3: '#06b6d4',
    ink: '#f8fafc',
    muted: '#94a3b8',
  },
  {
    id: 'cobalt',
    name: '克莱因蓝',
    bg: '#1825cc',
    cardBg: '#2233ff',
    surfaceBg: '#1a27bd',
    accent: '#d4ff00',
    accent2: '#ff4da6',
    accent3: '#ffffff',
    ink: '#ffffff',
    muted: '#dbeafe',
  },
  {
    id: 'pink',
    name: '霓虹粉',
    bg: '#1a0a14',
    cardBg: '#29101f',
    surfaceBg: '#37172a',
    accent: '#ff4da6',
    accent2: '#d4ff00',
    accent3: '#ff5a1f',
    ink: '#ffffff',
    muted: '#e4e4e7',
  },
]

export const WEEKDAY_NAMES: readonly string[] = [
  '周一',
  '周二',
  '周三',
  '周四',
  '周五',
  '周六',
  '周日',
]

export const WEEKDAY_SHORT_NAMES: readonly string[] = ['一', '二', '三', '四', '五', '六', '日']

export const MODEL_SEGMENT_COLORS: readonly string[] = [
  '#0b0b0b',
  '#2233ff',
  '#ff4da6',
  '#22c55e',
  '#f59e0b',
  '#06b6d4',
]

export interface PosterCopy {
  groupFallback1: string
  groupFallback2: string
  privateFallback1: string
  friendFallback1: string
  privacyProtected: string
  localArchive: string
  vowLine: string
  letterSalutation: string
  soulCertLabel: string
  highlightsLabels: readonly [string, string, string, string, string, string]
}

export function pad2(num: number): string {
  return String(Math.max(0, Math.floor(num))).padStart(2, '0')
}

export function formatBotChars(chars: number): string {
  if (!Number.isFinite(chars) || chars <= 0) {
    return '0 字'
  }
  if (chars >= 10_000) {
    const wan = (chars / 10_000).toFixed(1).replace(/\.0$/, '')
    return `${wan} 万字`
  }
  return `${Math.round(chars).toLocaleString('en-US')} 字`
}

/** 仅返回数字与数量级（不含「字」单位），用于拼接 i18n 模板 `{{chars}}`。 */
export function formatBotCharsCompact(chars: number): string {
  if (!Number.isFinite(chars) || chars <= 0) {
    return '0'
  }
  if (chars >= 10_000) {
    return `${(chars / 10_000).toFixed(1).replace(/\.0$/, '')} 万`
  }
  return Math.round(chars).toLocaleString('en-US')
}

export function formatCompactTokens(tokens: number): string {
  if (!Number.isFinite(tokens) || tokens <= 0) {
    return '0'
  }
  if (tokens >= 1_000_000) {
    return `${(tokens / 1_000_000).toFixed(1).replace(/\.0$/, '')}M`
  }
  if (tokens >= 1_000) {
    return `${(tokens / 1_000).toFixed(1).replace(/\.0$/, '')}K`
  }
  return String(Math.round(tokens))
}

export function formatTokenOdometer(tokens: number): { value: string; unit: string } {
  if (!Number.isFinite(tokens) || tokens <= 0) {
    return { value: '0', unit: 'Tokens' }
  }
  if (tokens >= 100_000) {
    return { value: (tokens / 1_000_000).toFixed(1), unit: 'M Tokens' }
  }
  if (tokens >= 1_000) {
    return { value: (tokens / 1_000).toFixed(1), unit: 'K Tokens' }
  }
  return { value: String(Math.round(tokens)), unit: 'Tokens' }
}

export function formatDateDot(value: string | null | undefined): string {
  if (!value) return ''
  const match = value.match(/(\d{4})[-./](\d{1,2})[-./](\d{1,2})/)
  if (!match) return value.slice(0, 10)
  return `${match[1]}.${match[2].padStart(2, '0')}.${match[3].padStart(2, '0')}`
}

export function formatMonthDayShort(value: string | null | undefined): string {
  if (!value) return '--'
  const match = value.match(/\d{4}[-./](\d{1,2})[-./](\d{1,2})/)
  if (!match) return value.slice(0, 10)
  return `${match[1].padStart(2, '0')}.${match[2].padStart(2, '0')}`
}

export function formatChineseMonthDay(value: string | null | undefined): string {
  if (!value) return '暂无峰值日'
  const match = value.match(/\d{4}[-./](\d{1,2})[-./](\d{1,2})/)
  if (!match) return value
  return `${Number(match[1])}月${Number(match[2])}日`
}

export function formatCoverageRange(report: AnnualReportResponse): string {
  const start = formatDateDot(report.data_coverage.messages_start)
  const end = formatDateDot(report.data_coverage.messages_end)
  if (start && end) {
    return `${start} — ${end}`
  }
  return `${report.year} 全年档案`
}

export interface SocialDisplayLabels {
  topGroup1: string
  topGroup2: string
  topPrivate1: string
  topFriend1: string
  nicknameChanger: string | null
  topJargon1: string
  topJargon2: string
}

/** 统一计算社交与黑话展示文本，确保海报和故事页使用同一套隐私脱敏规则。 */
export function getSocialDisplayLabels(
  report: AnnualReportResponse,
  privacy: boolean,
  fallbacks?: Partial<
    Pick<PosterCopy, 'groupFallback1' | 'groupFallback2' | 'privateFallback1' | 'friendFallback1'>
  >
): SocialDisplayLabels {
  const gFallback1 = fallbacks?.groupFallback1 ?? '群聊 1'
  const gFallback2 = fallbacks?.groupFallback2 ?? '群聊 2'
  const pFallback1 = fallbacks?.privateFallback1 ?? '好友 1 的私聊'
  const fFallback1 = fallbacks?.friendFallback1 ?? '好友 1'

  const g1 = report.social.top_groups[0]
  const g2 = report.social.top_groups[1]
  const p1 = report.social.top_private_chats[0]
  const f1 = report.social.top_friends[0]
  const changer = report.social.top_nickname_changer
  const j1 = report.soul.jargons.top_jargons[0]
  const j2 = report.soul.jargons.top_jargons[1]

  return {
    topGroup1: g1 ? (privacy ? gFallback1 : g1.name) : '暂无常聊群',
    topGroup2: g2 ? (privacy ? gFallback2 : g2.name) : '仅此主场',
    topPrivate1: p1 ? (privacy ? pFallback1 : p1.name) : '暂无私聊记录',
    topFriend1: f1 ? (privacy ? fFallback1 : f1.name) : '等待相遇',
    nicknameChanger: changer
      ? `${privacy ? fFallback1 : changer.name} · 换名 ${changer.alias_count} 次`
      : null,
    topJargon1: j1 ? j1.word : '等待造梗',
    topJargon2: j2 ? j2.word : '暂无第二词',
  }
}

/** 将 daily_heatmap 压缩成 52 列 × 4 行小热力矩阵强度（0..3）。 */
export function buildCompactYearMatrix(
  report: AnnualReportResponse,
  cols = 52,
  rows = 4
): number[][] {
  const totalCells = cols * rows
  const grid: number[][] = Array.from({ length: rows }, () => Array<number>(cols).fill(0))
  const yearStart = Date.UTC(report.year, 0, 1)
  const dayBuckets = new Array<number>(totalCells).fill(0)

  let maxVal = 0
  for (const item of report.overview.daily_heatmap) {
    const match = item.date.match(/(\d{4})[-/](\d{1,2})[-/](\d{1,2})/)
    if (!match) continue
    const utc = Date.UTC(Number(match[1]), Number(match[2]) - 1, Number(match[3]))
    const dayOfYear = Math.floor((utc - yearStart) / 86_400_000)
    if (dayOfYear < 0 || dayOfYear >= 366) continue
    const cellIdx = Math.min(totalCells - 1, Math.floor((dayOfYear / 366) * totalCells))
    dayBuckets[cellIdx] += item.count
    if (dayBuckets[cellIdx] > maxVal) {
      maxVal = dayBuckets[cellIdx]
    }
  }

  if (maxVal === 0) {
    const maxMonth = Math.max(...report.overview.monthly_counts, 0)
    if (maxMonth === 0) return grid
    for (let c = 0; c < cols; c += 1) {
      const mIdx = Math.min(11, Math.floor((c / cols) * 12))
      const ratio = (report.overview.monthly_counts[mIdx] ?? 0) / maxMonth
      for (let r = 0; r < rows; r += 1) {
        grid[r][c] = ratio > 0.72 ? 3 : ratio > 0.35 ? 2 : ratio > 0 ? 1 : 0
      }
    }
    return grid
  }

  for (let i = 0; i < totalCells; i += 1) {
    const val = dayBuckets[i]
    const col = Math.floor(i / rows)
    const row = i % rows
    if (val <= 0) {
      grid[row][col] = 0
    } else {
      const ratio = val / maxVal
      grid[row][col] = ratio >= 0.65 ? 3 : ratio >= 0.25 ? 2 : 1
    }
  }
  return grid
}

export interface PosterImageCache {
  avatar: HTMLImageElement | null
  posterSticker: HTMLImageElement | null
  standing: HTMLImageElement | null
}

function shouldUseCrossOrigin(resolvedUrl: string): boolean {
  if (typeof window === 'undefined' || !/^https?:\/\//i.test(resolvedUrl)) {
    return false
  }
  try {
    return new URL(resolvedUrl).origin !== window.location.origin
  } catch {
    return false
  }
}

export async function loadPosterImage(src: string): Promise<HTMLImageElement | null> {
  if (typeof Image === 'undefined' || !src) {
    return null
  }
  let resolved = src
  if (src.startsWith('/api/')) {
    try {
      resolved = await resolveApiPath(src)
    } catch {
      return null
    }
  }

  return new Promise((resolve) => {
    const img = new Image()
    if (shouldUseCrossOrigin(resolved)) {
      img.crossOrigin = 'anonymous'
    }
    let settled = false
    const finish = (result: HTMLImageElement | null) => {
      if (settled) return
      settled = true
      resolve(result)
    }
    img.onload = async () => {
      try {
        if (typeof img.decode === 'function') {
          await img.decode()
        }
      } catch {
        // 部分浏览器对特定图片格式 decode 抛错但图片已可绘制
      }
      finish(img)
    }
    img.onerror = () => finish(null)
    img.src = resolved
  })
}

export async function preloadPosterAssets(
  botAvatarUrl: string | null
): Promise<PosterImageCache> {
  const [customAvatar, fallbackAvatar, posterSticker, standing] = await Promise.all([
    botAvatarUrl ? loadPosterImage(botAvatarUrl) : Promise.resolve(null),
    loadPosterImage(maimaiAvatar),
    loadPosterImage(chibiCheer),
    loadPosterImage(maimaiStanding),
  ])

  return {
    avatar: customAvatar ?? fallbackAvatar,
    posterSticker,
    standing,
  }
}

function roundRectPath(
  ctx: CanvasRenderingContext2D,
  x: number,
  y: number,
  w: number,
  h: number,
  r: number
): void {
  const rad = Math.min(r, w / 2, h / 2)
  ctx.beginPath()
  ctx.moveTo(x + rad, y)
  ctx.arcTo(x + w, y, x + w, y + h, rad)
  ctx.arcTo(x + w, y + h, x, y + h, rad)
  ctx.arcTo(x, y + h, x, y, rad)
  ctx.arcTo(x, y, x + w, y, rad)
  ctx.closePath()
}

function fitText(ctx: CanvasRenderingContext2D, text: string, maxWidth: number): string {
  if (ctx.measureText(text).width <= maxWidth) {
    return text
  }
  let end = text.length
  while (end > 1 && ctx.measureText(`${text.slice(0, end)}…`).width > maxWidth) {
    end -= 1
  }
  return `${text.slice(0, end)}…`
}

const LINE_BREAK_AFTER = new Set([' ', '·', '，', '。', '、', ',', ';', '；'])

function wrapTextLines(
  ctx: CanvasRenderingContext2D,
  text: string,
  maxWidth: number,
  maxLines: number
): string[] {
  const lines: string[] = []
  let current = ''
  const chars = Array.from(text)
  const minBreakOffset = 0.4

  for (let i = 0; i < chars.length; i += 1) {
    const ch = chars[i]
    if (ch === '\n') {
      lines.push(current.trimEnd())
      current = ''
      if (lines.length >= maxLines) break
      continue
    }
    const candidate = current + ch
    if (ctx.measureText(candidate).width > maxWidth && current.length > 0) {
      if (lines.length + 1 >= maxLines) {
        lines.push(fitText(ctx, `${current}${chars.slice(i).join('')}`, maxWidth))
        return lines
      }
      const minIdx = Math.max(1, Math.floor(current.length * minBreakOffset))
      let splitAt = current.length
      for (let j = current.length - 1; j >= minIdx; j -= 1) {
        if (LINE_BREAK_AFTER.has(current[j])) {
          splitAt = j + 1
          break
        }
      }
      if (splitAt === current.length && /[A-Za-z0-9.,:%+-]/.test(ch)) {
        let wordStart = current.length
        while (wordStart > minIdx && /[A-Za-z0-9.,:%+-]/.test(current[wordStart - 1])) {
          wordStart -= 1
        }
        if (wordStart > minIdx && wordStart < current.length) {
          splitAt = wordStart
        }
      }
      lines.push(current.slice(0, splitAt).trimEnd())
      current = (current.slice(splitAt) + ch).trimStart()
    } else {
      current = candidate
    }
  }
  if (current && lines.length < maxLines) {
    lines.push(current)
  }
  return lines
}

function drawAvatarOrMonogram(
  ctx: CanvasRenderingContext2D,
  img: HTMLImageElement | null,
  showArt: boolean,
  x: number,
  y: number,
  size: number,
  radius: number,
  fillBg: string,
  monogramInk: string,
  botName: string,
  sansFont: string
): void {
  roundRectPath(ctx, x, y, size, size, radius)
  ctx.fillStyle = fillBg
  ctx.fill()

  if (showArt && img) {
    ctx.save()
    roundRectPath(ctx, x, y, size, size, radius)
    ctx.clip()
    ctx.drawImage(img, x, y, size, size)
    ctx.restore()
    return
  }

  ctx.fillStyle = monogramInk
  ctx.font = `900 ${Math.round(size * 0.44)}px ${sansFont}`
  ctx.textAlign = 'center'
  ctx.textBaseline = 'middle'
  ctx.fillText(Array.from(botName)[0] ?? '麦', x + size / 2, y + size / 2 + 2)
  ctx.textAlign = 'left'
  ctx.textBaseline = 'alphabetic'
}

function drawMatrixStrip(
  ctx: CanvasRenderingContext2D,
  matrix: number[][],
  x: number,
  y: number,
  totalWidth: number,
  activeColor: string,
  midColor: string,
  emptyColor: string
): void {
  const rows = matrix.length
  const cols = matrix[0]?.length ?? 52
  const gap = 4
  const cellW = Math.floor((totalWidth - gap * (cols - 1)) / cols)
  const cellH = 14
  for (let r = 0; r < rows; r += 1) {
    for (let c = 0; c < cols; c += 1) {
      const level = matrix[r][c]
      roundRectPath(ctx, x + c * (cellW + gap), y + r * (cellH + gap), cellW, cellH, 3)
      ctx.fillStyle =
        level >= 3
          ? activeColor
          : level === 2
            ? midColor
            : level === 1
              ? 'rgba(34,197,94,0.42)'
              : emptyColor
      ctx.fill()
    }
  }
}

function drawModelSegmentBar(
  ctx: CanvasRenderingContext2D,
  models: AnnualReportResponse['compute']['models'],
  x: number,
  y: number,
  w: number,
  h: number,
  colors: readonly string[]
): void {
  roundRectPath(ctx, x, y, w, h, h / 2)
  ctx.save()
  ctx.clip()
  if (models.length === 0) {
    ctx.fillStyle = 'rgba(128,128,128,0.28)'
    ctx.fillRect(x, y, w, h)
  } else {
    let cursor = x
    models.forEach((m, idx) => {
      const segW = idx === models.length - 1 ? x + w - cursor : Math.max(4, (m.pct / 100) * w)
      ctx.fillStyle = colors[idx % colors.length]
      ctx.fillRect(cursor, y, segW, h)
      cursor += segW
    })
  }
  ctx.restore()
}

export interface RenderPosterOptions {
  report: AnnualReportResponse
  styleIndex: number
  swatchIndex: number
  privacy: boolean
  showArt: boolean
  vowText: string
  letterMode: 'concise' | 'warm'
  customLetter?: string | null
  images: PosterImageCache
  copy?: Partial<PosterCopy>
}

/**
 * 纯同步 1080×1920 高清纪念海报绘制函数（3 种高信息密度风格）。
 */
export function drawPosterToContext(
  ctx: CanvasRenderingContext2D,
  options: RenderPosterOptions
): void {
  const {
    report,
    styleIndex,
    swatchIndex,
    privacy,
    showArt,
    vowText,
    letterMode,
    customLetter,
    images,
    copy,
  } = options
  const sw = POSTER_SWATCHES[swatchIndex] ?? POSTER_SWATCHES[0]
  const sans = '-apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", sans-serif'
  const mono = 'ui-monospace, "SF Mono", Menlo, monospace'

  const labels = getSocialDisplayLabels(report, privacy, copy)
  const coverageText = formatCoverageRange(report)
  const botCharsText = formatBotChars(report.overview.bot_chars)
  const streakRangeText =
    report.overview.max_streak_start && report.overview.max_streak_end
      ? `${formatMonthDayShort(report.overview.max_streak_start)} → ${formatMonthDayShort(report.overview.max_streak_end)}`
      : `${report.year} 连续纪录`
  const onlineHoursText = `${Math.round(report.overview.online_hours).toLocaleString('en-US')}h`
  const peakHourText = `${pad2(report.rhythm.peak_hour)}:00`
  const peakWeekdayText = `${WEEKDAY_NAMES[report.rhythm.peak_weekday] ?? '周末'}最旺`
  const weekendDelta = Math.round(report.rhythm.weekend_delta_pct)
  const weekendDeltaText = `周末 ${weekendDelta >= 0 ? '+' : ''}${weekendDelta}%`
  const midnightText = report.rhythm.latest_midnight_moment?.time_str ?? '--:--'
  const busiestText = report.overview.busiest_day
    ? `${formatChineseMonthDay(report.overview.busiest_day)} (${report.overview.busiest_day_count.toLocaleString('en-US')})`
    : '暂无峰值日'
  const cacheRateText =
    report.compute.cache_hit_rate !== null
      ? `省流 ${report.compute.cache_hit_rate.toFixed(1)}%`
      : '未计缓存'
  const ecoRateText =
    report.compute.eco.success_rate !== null
      ? `成功率 ${report.compute.eco.success_rate.toFixed(1)}%`
      : '暂无调用'
  const estimatedCost = report.compute.estimated_cost
  const costText =
    estimatedCost !== null && !privacy ? `参考花费 ¥${estimatedCost.toFixed(2)}` : null
  const matrix = buildCompactYearMatrix(report, 52, 4)
  const fullVow = copy?.vowLine ?? `${report.year + 1} 约定 · ${vowText}`
  const footerPrivacyLabel = privacy
    ? (copy?.privacyProtected ?? 'PRIVACY PROTECTED')
    : (copy?.localArchive ?? 'LOCAL ARCHIVE')

  const inkOnAccent = sw.id === 'paper' ? '#ffffff' : '#0b0b0b'
  const swatchSegColors = [sw.accent, sw.accent2, sw.accent3, '#22c55e', '#f59e0b', '#06b6d4']

  ctx.textAlign = 'left'
  ctx.textBaseline = 'alphabetic'

  if (styleIndex === 0) {
    // ==================== STYLE 0: BENTO 全景拼贴 (1080×1920) ====================
    ctx.fillStyle = sw.bg
    ctx.fillRect(0, 0, 1080, 1920)

    roundRectPath(ctx, 48, 52, 984, 1816, 40)
    ctx.fillStyle = sw.cardBg
    ctx.fill()
    ctx.lineWidth = 4
    ctx.strokeStyle = sw.accent
    ctx.stroke()

    // 1. Header
    drawAvatarOrMonogram(
      ctx,
      images.avatar,
      showArt,
      88,
      94,
      124,
      28,
      sw.accent,
      inkOnAccent,
      report.bot_name,
      sans
    )
    ctx.fillStyle = sw.ink
    ctx.font = `900 54px ${sans}`
    ctx.fillText(fitText(ctx, `${report.bot_name}的 ${report.year}`, 560), 234, 148)

    roundRectPath(ctx, 234, 170, 168, 38, 19)
    ctx.fillStyle = sw.accent2
    ctx.fill()
    ctx.fillStyle = '#0b0b0b'
    ctx.font = `900 22px ${sans}`
    ctx.fillText(fitText(ctx, report.persona.badge || String(report.year), 148), 252, 197)

    roundRectPath(ctx, 414, 170, 102, 38, 19)
    ctx.fillStyle = sw.accent
    ctx.fill()
    ctx.fillStyle = inkOnAccent
    ctx.font = `900 22px ${mono}`
    ctx.fillText(String(report.year), 434, 197)

    ctx.fillStyle = sw.muted
    ctx.font = `700 22px ${mono}`
    ctx.fillText(fitText(ctx, coverageText, 400), 234, 240)

    if (showArt && images.posterSticker) {
      ctx.drawImage(images.posterSticker, 824, 82, 168, 168)
    }

    // 2. Hero Core Stats
    roundRectPath(ctx, 88, 270, 524, 306, 32)
    ctx.fillStyle = sw.accent
    ctx.fill()
    ctx.fillStyle = inkOnAccent
    ctx.font = `700 21px ${mono}`
    ctx.fillText('TOTAL MESSAGES', 118, 314)
    ctx.font = `900 72px ${sans}`
    ctx.fillText(report.overview.total_messages.toLocaleString('en-US'), 116, 392)
    ctx.font = `700 24px ${sans}`
    ctx.fillText(
      fitText(
        ctx,
        `回复 ${report.overview.bot_replies.toLocaleString('en-US')} 次 · ${botCharsText}`,
        464
      ),
      118,
      432
    )
    ctx.font = `700 20px ${sans}`
    ctx.fillText(fitText(ctx, report.persona.book_equivalence, 464), 118, 466)

    const maxMonthCount = Math.max(...report.overview.monthly_counts, 1)
    for (let m = 0; m < 12; m += 1) {
      const val = report.overview.monthly_counts[m] ?? 0
      const bh = Math.max(12, Math.round((val / maxMonthCount) * 64))
      roundRectPath(ctx, 118 + m * 39, 554 - bh, 28, bh, 5)
      ctx.fillStyle = m + 1 === report.overview.peak_month ? sw.accent2 : inkOnAccent
      ctx.fill()
    }

    roundRectPath(ctx, 632, 270, 360, 306, 32)
    ctx.fillStyle = sw.accent2
    ctx.fill()
    ctx.fillStyle = '#0b0b0b'
    ctx.font = `700 21px ${mono}`
    ctx.fillText('LONGEST STREAK', 662, 314)
    ctx.font = `900 84px ${sans}`
    ctx.fillText(String(report.overview.max_streak_days), 660, 404)
    ctx.font = `900 28px ${sans}`
    ctx.fillText('天不断线', 782, 400)
    ctx.font = `700 21px ${mono}`
    ctx.fillText(fitText(ctx, streakRangeText, 300), 662, 452)
    roundRectPath(ctx, 660, 482, 304, 58, 16)
    ctx.fillStyle = '#0b0b0b'
    ctx.fill()
    ctx.fillStyle = '#d4ff00'
    ctx.font = `800 22px ${sans}`
    ctx.fillText(`活跃 ${report.overview.active_days} 天 · 在线 ${onlineHoursText}`, 680, 519)

    // 3. 3-Col Rhythm & Memory Row
    const row3 = [
      {
        title: 'PEAK RHYTHM',
        val: peakHourText,
        sub1: peakWeekdayText,
        sub2: weekendDeltaText,
        bg: sw.accent3,
        fg: sw.accent3 === '#ffffff' ? '#0b0b0b' : '#ffffff',
      },
      {
        title: 'MIDNIGHT & PEAK',
        val: midnightText,
        sub1: '最晚陪伴时刻',
        sub2: `最闹 ${busiestText}`,
        bg: sw.surfaceBg,
        fg: sw.ink,
      },
      {
        title: 'MEMORY & BONDS',
        val: `${report.soul.memories.episodes_count}段`,
        sub1: '沉淀记忆瞬间',
        sub2: `羁绊加深 ${report.soul.memories.relations_count} 次`,
        bg: '#22c55e',
        fg: '#0b0b0b',
      },
    ]
    row3.forEach((col, idx) => {
      const cx = 88 + idx * 308
      roundRectPath(ctx, cx, 596, 288, 210, 26)
      ctx.fillStyle = col.bg
      ctx.fill()
      ctx.fillStyle = col.fg
      ctx.font = `700 20px ${mono}`
      ctx.fillText(col.title, cx + 22, 636)
      ctx.font = `900 54px ${sans}`
      ctx.fillText(fitText(ctx, col.val, 244), cx + 22, 706)
      ctx.font = `700 22px ${sans}`
      ctx.fillText(fitText(ctx, col.sub1, 244), cx + 22, 748)
      ctx.font = `700 20px ${sans}`
      ctx.fillText(fitText(ctx, col.sub2, 244), cx + 22, 782)
    })

    // 4. 2-Col Social & Soul Grid
    roundRectPath(ctx, 88, 826, 442, 316, 28)
    ctx.fillStyle = sw.surfaceBg
    ctx.fill()
    ctx.fillStyle = sw.accent
    ctx.font = `700 21px ${mono}`
    ctx.fillText('SOCIAL CIRCLE', 116, 868)
    const socialLines = [
      `群聊 #1 · ${labels.topGroup1}`,
      `群聊 #2 · ${labels.topGroup2}`,
      `私聊 #1 · ${labels.topPrivate1}`,
      `跨平台挚友 · ${labels.topFriend1}`,
      labels.nicknameChanger
        ? `新朋友 ${report.social.new_friends_count} 位 · ${labels.nicknameChanger}`
        : `新结识 ${report.social.new_friends_count} 位朋友 · ${report.social.active_platforms.join('/') || '本地'}`,
    ]
    ctx.fillStyle = sw.ink
    ctx.font = `700 23px ${sans}`
    socialLines.forEach((line, idx) => {
      ctx.fillText(fitText(ctx, line, 386), 116, 912 + idx * 46)
    })

    roundRectPath(ctx, 550, 826, 442, 316, 28)
    ctx.fillStyle = sw.surfaceBg
    ctx.fill()
    ctx.fillStyle = sw.accent2
    ctx.font = `700 21px ${mono}`
    ctx.fillText('SOUL & ECO FOOTPRINT', 578, 868)
    const soulLines = [
      `黑话 Top · ${labels.topJargon1} / ${labels.topJargon2}`,
      `看懂世界 · ${report.soul.emojis.seen_images_count.toLocaleString('en-US')} 张图`,
      `主动出手 · ${report.compute.eco.total_calls.toLocaleString('en-US')} 次 (${ecoRateText})`,
      `桌宠探险 · ${report.compute.eco.pet_explorations} 次 · 偷看 ${report.compute.eco.pet_screen_peeks} 次`,
      `贴心日程 · ${report.compute.eco.schedules_count} 项准点陪伴`,
    ]
    ctx.fillStyle = sw.ink
    ctx.font = `700 23px ${sans}`
    soulLines.forEach((line, idx) => {
      ctx.fillText(fitText(ctx, line, 386), 578, 912 + idx * 46)
    })

    // 5. Compute & Model Strip
    roundRectPath(ctx, 88, 1162, 904, 198, 28)
    ctx.fillStyle = sw.surfaceBg
    ctx.fill()
    ctx.fillStyle = sw.muted
    ctx.font = `700 20px ${mono}`
    ctx.fillText('COMPUTE & MODEL SHARE', 116, 1202)
    if (costText) {
      ctx.fillStyle = sw.accent
      ctx.textAlign = 'right'
      ctx.font = `800 24px ${mono}`
      ctx.fillText(costText, 964, 1204)
      ctx.textAlign = 'left'
    }

    ctx.fillStyle = sw.ink
    ctx.font = `900 40px ${sans}`
    ctx.fillText(`${formatCompactTokens(report.compute.total_tokens)} Tokens`, 116, 1252)
    ctx.fillStyle = sw.muted
    ctx.font = `700 22px ${sans}`
    ctx.fillText(
      fitText(
        ctx,
        `输入 ${formatCompactTokens(report.compute.prompt_tokens)} / 输出 ${formatCompactTokens(report.compute.completion_tokens)} · ${cacheRateText}`,
        560
      ),
      374,
      1250
    )

    drawModelSegmentBar(ctx, report.compute.models, 116, 1274, 848, 20, swatchSegColors)
    report.compute.models.slice(0, 4).forEach((m, idx) => {
      const lx = 116 + idx * 214
      ctx.fillStyle = swatchSegColors[idx % swatchSegColors.length]
      ctx.fillRect(lx, 1314, 14, 14)
      ctx.fillStyle = sw.ink
      ctx.font = `700 20px ${sans}`
      ctx.fillText(fitText(ctx, `${m.name} ${Math.round(m.pct)}%`, 186), lx + 22, 1329)
    })

    // 6. Soul & 2027 Footer
    roundRectPath(ctx, 88, 1380, 904, 294, 30)
    ctx.fillStyle = sw.bg
    ctx.fill()
    ctx.lineWidth = 3
    ctx.strokeStyle = sw.accent
    ctx.stroke()

    ctx.fillStyle = sw.accent
    ctx.font = `700 21px ${mono}`
    ctx.fillText(copy?.soulCertLabel ?? `${report.year} 灵魂称号`, 120, 1424)
    ctx.fillStyle = sw.ink
    ctx.font = `900 48px ${sans}`
    ctx.fillText(fitText(ctx, report.persona.title, 470), 120, 1484)

    ctx.fillStyle = sw.muted
    ctx.font = `600 22px ${sans}`
    wrapTextLines(ctx, report.persona.portrait, 470, 2).forEach((line, idx) => {
      ctx.fillText(line, 120, 1528 + idx * 32)
    })

    ctx.fillStyle = sw.accent2
    ctx.font = `800 24px ${sans}`
    ctx.fillText(fitText(ctx, fullVow, 470), 120, 1638)

    report.persona.scores.slice(0, 4).forEach((sc, idx) => {
      const sy = 1422 + idx * 58
      ctx.fillStyle = sw.ink
      ctx.font = `700 20px ${sans}`
      ctx.fillText(fitText(ctx, sc.label, 140), 620, sy + 18)
      ctx.fillStyle = sw.accent
      ctx.textAlign = 'right'
      ctx.font = `800 20px ${mono}`
      ctx.fillText(`${sc.value}`, 960, sy + 18)
      ctx.textAlign = 'left'

      roundRectPath(ctx, 620, sy + 28, 340, 12, 6)
      ctx.fillStyle = 'rgba(128,128,128,0.28)'
      ctx.fill()
      roundRectPath(ctx, 620, sy + 28, Math.max(12, Math.round((sc.value / 100) * 340)), 12, 6)
      ctx.fillStyle = idx % 2 === 0 ? sw.accent : sw.accent2
      ctx.fill()
    })

    drawMatrixStrip(
      ctx,
      matrix,
      88,
      1694,
      904,
      sw.accent,
      '#22c55e',
      'rgba(128,128,128,0.2)'
    )

    ctx.fillStyle = sw.muted
    ctx.font = `700 22px ${mono}`
    ctx.fillText(`MaiBot Wrapped · ${report.year}`, 88, 1824)
    ctx.textAlign = 'right'
    ctx.fillText(footerPrivacyLabel, 992, 1824)
    ctx.textAlign = 'left'
    return
  }

  if (styleIndex === 1) {
    // ==================== STYLE 1: DARKROOM 极客档案 (1080×1920) ====================
    ctx.fillStyle = sw.bg
    ctx.fillRect(0, 0, 1080, 1920)
    const hairline = sw.id === 'paper' ? 'rgba(11,11,11,0.18)' : 'rgba(255,255,255,0.2)'

    // 1. Header
    ctx.fillStyle = sw.accent
    ctx.font = `700 24px ${mono}`
    ctx.fillText(`MAIBOT WRAPPED // ${report.year} ARCHIVE`, 72, 108)
    ctx.fillStyle = sw.muted
    ctx.font = `700 22px ${mono}`
    ctx.fillText(`${report.bot_name} · ${coverageText}`, 72, 146)

    drawAvatarOrMonogram(
      ctx,
      images.avatar,
      showArt,
      888,
      74,
      118,
      59,
      sw.accent,
      inkOnAccent,
      report.bot_name,
      sans
    )
    if (showArt && images.posterSticker) {
      ctx.drawImage(images.posterSticker, 746, 66, 126, 126)
    }

    // 2. Hero Core Stats + 12-month sparkline
    ctx.fillStyle = sw.ink
    ctx.font = `900 100px ${sans}`
    ctx.fillText(report.overview.total_messages.toLocaleString('en-US'), 72, 268)
    ctx.fillStyle = sw.muted
    ctx.font = `700 24px ${sans}`
    ctx.fillText(
      `条总对话 · 回复 ${report.overview.bot_replies.toLocaleString('en-US')} 次 · ${botCharsText} · ${report.persona.book_equivalence}`,
      72,
      316
    )
    ctx.fillStyle = sw.accent2
    ctx.font = `800 24px ${sans}`
    ctx.fillText(
      `最长连聊 ${report.overview.max_streak_days} 天 (${streakRangeText}) · 活跃 ${report.overview.active_days} 天 · 在线 ${onlineHoursText}`,
      72,
      356
    )

    const maxMonth = Math.max(...report.overview.monthly_counts, 1)
    for (let m = 0; m < 12; m += 1) {
      const val = report.overview.monthly_counts[m] ?? 0
      const bh = Math.max(8, Math.round((val / maxMonth) * 56))
      ctx.fillStyle = m + 1 === report.overview.peak_month ? sw.accent : sw.ink
      ctx.fillRect(72 + m * 78, 434 - bh, 58, bh)
    }

    ctx.strokeStyle = hairline
    ctx.lineWidth = 2
    ctx.beginPath()
    ctx.moveTo(72, 456)
    ctx.lineTo(1008, 456)
    ctx.stroke()

    // 3. 24h Rhythm + 3-Col Row (2-line wrapped sublines -> ZERO clipping)
    const maxHourly = Math.max(...report.rhythm.hourly_distribution, 1)
    report.rhythm.hourly_distribution.slice(0, 24).forEach((val, hr) => {
      const bh = Math.max(10, Math.round((val / maxHourly) * 112))
      ctx.fillStyle = hr === report.rhythm.peak_hour ? sw.accent : sw.ink
      ctx.fillRect(72 + hr * 39, 594 - bh, 27, bh)
    })

    const drCols = [
      {
        label: 'PEAK & MIDNIGHT',
        val: `${peakHourText} / ${midnightText}`,
        sub: `${peakWeekdayText} (${weekendDeltaText}) · 最闹 ${busiestText}`,
      },
      {
        label: 'MEMORY & BONDS',
        val: `${report.soul.memories.episodes_count} 段 / ${report.soul.memories.relations_count} 次`,
        sub: '记忆档案沉淀与关系加深',
      },
      {
        label: 'TOOLS & PET',
        val: `${report.compute.eco.total_calls} 次 (${ecoRateText})`,
        sub: `桌宠探险 ${report.compute.eco.pet_explorations} 次 · 偷看 ${report.compute.eco.pet_screen_peeks} 次`,
      },
    ]
    drCols.forEach((col, idx) => {
      const cx = 72 + idx * 316
      ctx.fillStyle = sw.muted
      ctx.font = `700 19px ${mono}`
      ctx.fillText(col.label, cx, 642)
      ctx.fillStyle = idx === 0 ? sw.accent : sw.ink
      ctx.font = `900 28px ${sans}`
      ctx.fillText(fitText(ctx, col.val, 292), cx, 684)
      ctx.fillStyle = sw.muted
      ctx.font = `600 19px ${sans}`
      wrapTextLines(ctx, col.sub, 292, 2).forEach((line, lineIdx) => {
        ctx.fillText(line, cx, 720 + lineIdx * 28)
      })
    })

    ctx.beginPath()
    ctx.moveTo(72, 774)
    ctx.lineTo(1008, 774)
    ctx.stroke()

    // 4. 2-Col Social & Soul Grid
    ctx.fillStyle = sw.accent
    ctx.font = `700 20px ${mono}`
    ctx.fillText('SOCIAL GRAPH', 72, 814)
    const drSocial = [
      `常驻群 #1 · ${labels.topGroup1}`,
      `常驻群 #2 · ${labels.topGroup2}`,
      `深夜私聊 · ${labels.topPrivate1}`,
      `跨平台挚友 · ${labels.topFriend1}`,
      labels.nicknameChanger ?? `新结识 ${report.social.new_friends_count} 位朋友`,
    ]
    ctx.fillStyle = sw.ink
    ctx.font = `700 22px ${sans}`
    drSocial.forEach((line, idx) => {
      ctx.fillText(fitText(ctx, line, 452), 72, 858 + idx * 43)
    })

    ctx.fillStyle = sw.accent2
    ctx.font = `700 20px ${mono}`
    ctx.fillText('SOUL & VISION', 552, 814)
    const drSoul = [
      `热门黑话 #1 · ${labels.topJargon1}`,
      `热门黑话 #2 · ${labels.topJargon2}`,
      `识图足迹 · ${report.soul.emojis.seen_images_count.toLocaleString('en-US')} 张图片`,
      `主动日程 · ${report.compute.eco.schedules_count} 项陪伴`,
      `活跃平台 · ${report.social.active_platforms.join(' / ') || '本地'}`,
    ]
    ctx.fillStyle = sw.ink
    ctx.font = `700 22px ${sans}`
    drSoul.forEach((line, idx) => {
      ctx.fillText(fitText(ctx, line, 456), 552, 858 + idx * 43)
    })

    ctx.beginPath()
    ctx.moveTo(72, 1072)
    ctx.lineTo(1008, 1072)
    ctx.stroke()

    // 5. Compute & Model Strip
    ctx.fillStyle = sw.muted
    ctx.font = `700 20px ${mono}`
    ctx.fillText('COMPUTE TELEMETRY', 72, 1110)
    if (costText) {
      ctx.fillStyle = sw.accent
      ctx.textAlign = 'right'
      ctx.font = `800 24px ${mono}`
      ctx.fillText(costText, 1008, 1112)
      ctx.textAlign = 'left'
    }
    ctx.fillStyle = sw.ink
    ctx.font = `900 38px ${sans}`
    ctx.fillText(`${formatCompactTokens(report.compute.total_tokens)} Tokens`, 72, 1162)
    ctx.fillStyle = sw.muted
    ctx.font = `700 22px ${sans}`
    ctx.fillText(
      fitText(
        ctx,
        `输入 ${formatCompactTokens(report.compute.prompt_tokens)} · 输出 ${formatCompactTokens(report.compute.completion_tokens)} · ${cacheRateText}`,
        620
      ),
      350,
      1160
    )

    drawModelSegmentBar(ctx, report.compute.models, 72, 1184, 936, 18, swatchSegColors)
    report.compute.models.slice(0, 4).forEach((m, idx) => {
      const lx = 72 + idx * 234
      ctx.fillStyle = swatchSegColors[idx % swatchSegColors.length]
      ctx.fillRect(lx, 1222, 14, 14)
      ctx.fillStyle = sw.ink
      ctx.font = `700 20px ${sans}`
      ctx.fillText(fitText(ctx, `${m.name} ${Math.round(m.pct)}%`, 204), lx + 22, 1237)
    })

    // 6. Soul & 2027 Archive Card
    roundRectPath(ctx, 72, 1276, 936, 356, 28)
    ctx.fillStyle = sw.accent
    ctx.fill()

    ctx.fillStyle = inkOnAccent
    ctx.font = `700 22px ${mono}`
    ctx.fillText(`${report.year} SOUL TITLE`, 108, 1324)
    ctx.font = `900 54px ${sans}`
    ctx.fillText(fitText(ctx, report.persona.title, 520), 108, 1392)
    ctx.font = `700 22px ${sans}`
    wrapTextLines(ctx, report.persona.portrait, 520, 2).forEach((line, idx) => {
      ctx.fillText(line, 108, 1438 + idx * 32)
    })
    ctx.font = `900 26px ${sans}`
    ctx.fillText(fitText(ctx, fullVow, 520), 108, 1550)

    report.persona.scores.slice(0, 4).forEach((sc, idx) => {
      const sy = 1320 + idx * 66
      ctx.fillStyle = inkOnAccent
      ctx.font = `800 20px ${sans}`
      ctx.fillText(fitText(ctx, sc.label, 140), 656, sy + 18)
      ctx.textAlign = 'right'
      ctx.font = `800 20px ${mono}`
      ctx.fillText(String(sc.value), 972, sy + 18)
      ctx.textAlign = 'left'

      roundRectPath(ctx, 656, sy + 28, 316, 12, 6)
      ctx.fillStyle = sw.id === 'paper' ? 'rgba(255,255,255,0.28)' : 'rgba(11,11,11,0.2)'
      ctx.fill()
      roundRectPath(ctx, 656, sy + 28, Math.max(12, Math.round((sc.value / 100) * 316)), 12, 6)
      ctx.fillStyle = inkOnAccent
      ctx.fill()
    })

    drawMatrixStrip(
      ctx,
      matrix,
      72,
      1668,
      936,
      sw.accent,
      '#22c55e',
      'rgba(128,128,128,0.2)'
    )

    ctx.fillStyle = sw.muted
    ctx.font = `700 22px ${mono}`
    ctx.fillText(`MaiBot Wrapped · ${report.year}`, 72, 1824)
    ctx.textAlign = 'right'
    ctx.fillText(footerPrivacyLabel, 1008, 1824)
    ctx.textAlign = 'left'
    return
  }

  // ==================== STYLE 2: 立绘典藏信笺 (1080×1920) ====================
  ctx.fillStyle = '#f6f6f2'
  ctx.fillRect(0, 0, 1080, 1920)
  ctx.fillStyle = 'rgba(11,11,11,0.14)'
  for (let gx = 36; gx < 1080; gx += 48) {
    for (let gy = 36; gy < 1920; gy += 48) {
      ctx.beginPath()
      ctx.arc(gx, gy, 2, 0, Math.PI * 2)
      ctx.fill()
    }
  }

  roundRectPath(ctx, 56, 66, 968, 1788, 30)
  ctx.fillStyle = '#ffffff'
  ctx.fill()
  ctx.lineWidth = 4
  ctx.strokeStyle = '#0b0b0b'
  ctx.stroke()

  const letterAccent = sw.accent === '#0b0b0b' ? '#d4ff00' : sw.accent

  // 1. Header
  drawAvatarOrMonogram(
    ctx,
    images.avatar,
    showArt,
    104,
    108,
    96,
    22,
    letterAccent,
    '#0b0b0b',
    report.bot_name,
    sans
  )
  ctx.fillStyle = '#0b0b0b'
  ctx.font = `700 22px ${mono}`
  ctx.fillText(`LETTER FROM ${report.bot_name.toUpperCase()} · ${report.year}`, 220, 146)
  ctx.fillStyle = '#52525b'
  ctx.font = `700 21px ${mono}`
  ctx.fillText(fitText(ctx, coverageText, 500), 220, 186)

  roundRectPath(ctx, 810, 114, 166, 44, 22)
  ctx.fillStyle = letterAccent
  ctx.fill()
  ctx.lineWidth = 2
  ctx.strokeStyle = '#0b0b0b'
  ctx.stroke()
  ctx.fillStyle = '#0b0b0b'
  ctx.font = `900 22px ${sans}`
  ctx.fillText(fitText(ctx, report.persona.badge || String(report.year), 136), 828, 144)

  // 2. Full Personal Letter
  ctx.fillStyle = '#0b0b0b'
  ctx.font = `900 44px ${sans}`
  ctx.fillText(
    copy?.letterSalutation ?? `致陪我走过 ${report.overview.active_days} 天的你：`,
    104,
    280
  )

  const normalizedCustomLetter =
    !privacy && customLetter && customLetter.trim()
      ? customLetter.trim().replace(/\s*\n+\s*/g, ' ')
      : ''
  const letterBody =
    normalizedCustomLetter ||
    (letterMode === 'concise'
      ? privacy
        ? report.persona.letter_concise_masked
        : report.persona.letter_concise
      : privacy
        ? report.persona.letter_warm_masked
        : report.persona.letter_warm)
  ctx.fillStyle = '#18181b'
  ctx.font = `600 29px ${sans}`
  wrapTextLines(ctx, letterBody, 868, 7).forEach((line, idx) => {
    ctx.fillText(line, 104, 346 + idx * 50)
  })

  // 3. Compact 6-Metric Highlight Grid (2-line sub wrapping -> ZERO ellipsis clipping)
  const hLabels = copy?.highlightsLabels ?? [
    '年度对话',
    '最长连聊',
    '昼夜节律',
    '主场与挚友',
    '记忆与黑话',
    '大脑燃料',
  ]
  const highlights = [
    {
      k: hLabels[0],
      v: report.overview.total_messages.toLocaleString('en-US'),
      sub: `回复 ${report.overview.bot_replies.toLocaleString('en-US')} 次 · ${botCharsText}`,
    },
    {
      k: hLabels[1],
      v: `${report.overview.max_streak_days} 天`,
      sub: `${streakRangeText} · 在线 ${onlineHoursText}`,
    },
    {
      k: hLabels[2],
      v: `${peakHourText} 峰值`,
      sub: `最晚 ${midnightText} · 最闹 ${busiestText}`,
    },
    {
      k: hLabels[3],
      v: labels.topGroup1,
      sub: `挚友 ${labels.topFriend1} · 新友 ${report.social.new_friends_count}`,
    },
    {
      k: hLabels[4],
      v: `${report.soul.memories.episodes_count} 段记忆`,
      sub: `黑话 ${labels.topJargon1} · 识图 ${report.soul.emojis.seen_images_count}`,
    },
    {
      k: hLabels[5],
      v: `${formatCompactTokens(report.compute.total_tokens)} Tokens`,
      sub: costText ?? `${cacheRateText} · 主动出手 ${report.compute.eco.total_calls} 次`,
    },
  ]

  highlights.forEach((cell, idx) => {
    const col = idx % 3
    const row = Math.floor(idx / 3)
    const bx = 104 + col * 296
    const by = 746 + row * 172
    roundRectPath(ctx, bx, by, 280, 158, 20)
    ctx.fillStyle = '#f6f6f2'
    ctx.fill()
    ctx.lineWidth = 2
    ctx.strokeStyle = '#0b0b0b'
    ctx.stroke()

    ctx.fillStyle = '#52525b'
    ctx.font = `700 19px ${mono}`
    ctx.fillText(fitText(ctx, cell.k, 244), bx + 18, by + 34)
    ctx.fillStyle = '#0b0b0b'
    ctx.font = `900 28px ${sans}`
    ctx.fillText(fitText(ctx, cell.v, 244), bx + 18, by + 76)
    ctx.fillStyle = '#3f3f46'
    ctx.font = `600 18px ${sans}`
    wrapTextLines(ctx, cell.sub, 244, 2).forEach((line, lineIdx) => {
      ctx.fillText(line, bx + 18, by + 112 + lineIdx * 26)
    })
  })

  // 4. Lower Left Soul Seal + 4-axis scores + 2027 Vow (leaves right side clear for standing art!)
  const sealWidth = showArt && images.standing ? 500 : 872
  roundRectPath(ctx, 104, 1126, sealWidth, 224, 24)
  ctx.fillStyle = letterAccent
  ctx.fill()
  ctx.lineWidth = 3
  ctx.strokeStyle = '#0b0b0b'
  ctx.stroke()
  ctx.fillStyle = '#0b0b0b'
  ctx.font = `700 21px ${mono}`
  ctx.fillText(copy?.soulCertLabel ?? `${report.year} 认证称号`, 132, 1170)
  ctx.font = `900 44px ${sans}`
  ctx.fillText(fitText(ctx, report.persona.title, sealWidth - 56), 132, 1232)
  ctx.font = `600 21px ${sans}`
  wrapTextLines(ctx, report.persona.portrait, sealWidth - 56, 2).forEach((line, idx) => {
    ctx.fillText(line, 132, 1278 + idx * 30)
  })

  report.persona.scores.slice(0, 4).forEach((sc, idx) => {
    const sy = 1384 + idx * 46
    ctx.fillStyle = '#0b0b0b'
    ctx.font = `800 20px ${sans}`
    ctx.fillText(fitText(ctx, sc.label, 140), 104, sy + 16)
    roundRectPath(ctx, 250, sy + 4, sealWidth - 196, 12, 6)
    ctx.fillStyle = 'rgba(11,11,11,0.12)'
    ctx.fill()
    roundRectPath(
      ctx,
      250,
      sy + 4,
      Math.max(10, Math.round((sc.value / 100) * (sealWidth - 196))),
      12,
      6
    )
    ctx.fillStyle = '#0b0b0b'
    ctx.fill()
    ctx.font = `800 20px ${mono}`
    ctx.textAlign = 'right'
    ctx.fillText(String(sc.value), 104 + sealWidth, sy + 16)
    ctx.textAlign = 'left'
  })

  ctx.fillStyle = '#0b0b0b'
  ctx.font = `900 28px ${sans}`
  ctx.fillText(fitText(ctx, fullVow, sealWidth), 104, 1612)

  drawMatrixStrip(
    ctx,
    matrix,
    104,
    1642,
    sealWidth,
    '#0b0b0b',
    '#22c55e',
    'rgba(11,11,11,0.1)'
  )

  if (showArt && images.standing) {
    const stW = 430
    const stH = Math.round(images.standing.height * (stW / images.standing.width))
    ctx.drawImage(images.standing, 578, 1824 - stH, stW, stH)
  }

  ctx.fillStyle = '#52525b'
  ctx.font = `700 22px ${mono}`
  ctx.fillText(`MaiBot Wrapped · ${report.year}`, 104, 1790)
}

export async function generatePosterCanvas(
  options: Omit<RenderPosterOptions, 'images'> & { images?: PosterImageCache }
): Promise<HTMLCanvasElement> {
  if (typeof document !== 'undefined' && document.fonts?.ready) {
    try {
      await document.fonts.ready
    } catch {
      // 忽略测试环境 fonts.ready 异常
    }
  }
  const images = options.images ?? (await preloadPosterAssets(options.report.bot_avatar_url))
  const canvas = document.createElement('canvas')
  canvas.width = 1080
  canvas.height = 1920
  const ctx = canvas.getContext('2d')
  if (!ctx) {
    throw new Error('无法初始化海报绘图上下文')
  }
  drawPosterToContext(ctx, { ...options, images })
  return canvas
}

export async function renderPosterDataUrl(
  options: Omit<RenderPosterOptions, 'images'> & { images?: PosterImageCache }
): Promise<string> {
  const images = options.images ?? (await preloadPosterAssets(options.report.bot_avatar_url))
  const canvas = await generatePosterCanvas({ ...options, images })
  try {
    return canvas.toDataURL('image/png')
  } catch {
    // 若外链头像未配置 CORS 导致画布受污染，自动回退到本地默认头像重绘
    const fallbackAvatar = await loadPosterImage(maimaiAvatar)
    const safeCanvas = await generatePosterCanvas({
      ...options,
      images: { ...images, avatar: fallbackAvatar },
    })
    return safeCanvas.toDataURL('image/png')
  }
}

export async function renderPosterBlob(
  options: Omit<RenderPosterOptions, 'images'> & { images?: PosterImageCache }
): Promise<Blob> {
  const dataUrl = await renderPosterDataUrl(options)
  const commaIdx = dataUrl.indexOf(',')
  const base64 = commaIdx >= 0 ? dataUrl.slice(commaIdx + 1) : dataUrl
  const binary = atob(base64)
  const bytes = new Uint8Array(binary.length)
  for (let i = 0; i < binary.length; i += 1) {
    bytes[i] = binary.charCodeAt(i)
  }
  return new Blob([bytes], { type: 'image/png' })
}
