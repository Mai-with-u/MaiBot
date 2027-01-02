import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'

import maimaiStanding from '@/assets/annual-report/maimai-standing.webp'
import { resolveApiPath } from '@/lib/api-base'
import type {
  AnnualOwnerMessageResponse,
  AnnualReportResponse,
  ModuleStatus,
} from '@/lib/annual-report-api'

import { type ChibiPose } from '../chibi-constants'
import { ChibiBuddy } from './ChibiBuddy'
import { OdometerNumber } from './OdometerNumber'
import { SwipeDeck, type SocialDeckCard } from './SwipeDeck'
import {
  POSTER_STYLE_LABELS,
  POSTER_SWATCHES,
  POSTER_VOWS,
  WEEKDAY_NAMES,
  WEEKDAY_SHORT_NAMES,
  formatBotCharsCompact,
  formatChineseMonthDay,
  formatCompactTokens,
  formatMonthDayShort,
  formatTokenOdometer,
  getSocialDisplayLabels,
  pad2,
} from '../poster-renderer'
import {
  createSpring,
  playMicroTick,
  prefersReducedMotion,
  setSpringTarget,
  stopSpring,
  type SpringInstance,
} from '../spring-engine'

export interface StorySlidesProps {
  report: AnnualReportResponse
  slideIdx: number
  privacy: boolean
  onPrivacyChange: (privacy: boolean) => void
  showChibi: boolean
  soundEnabled: boolean
  enterToken: number
  vowIdx: number
  posterStyle: number
  posterSwatch: number
  posterShowArt: boolean
  ownerMessage: AnnualOwnerMessageResponse | null
  ownerMessageLoading: boolean
  ownerMessageError: string | null
  onRegenerateOwnerMessage: () => void
  livePosterUrl: string | null
  livePosterRendering: boolean
  livePosterError: string | null
  onVowChange: (idx: number) => void
  onPosterStyleChange: (idx: number) => void
  onPosterSwatchChange: (idx: number) => void
  onPosterShowArtChange: (show: boolean) => void
  onGoToSlide: (idx: number) => void
  onReplayStory: () => void
  onDownloadPoster: () => void
  onCopyPoster: () => void
  posterToast: string
  posterBusy: boolean
  onPokeChibi: (anchorEl: HTMLButtonElement, message: string) => void
}

function EmojiFallbackGlyph({ index }: { index: number }) {
  const mod = index % 5
  if (mod === 0) {
    return (
      <svg width="24" height="24" viewBox="0 0 28 28" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" aria-hidden="true">
        <circle cx="14" cy="14" r="11" />
        <path d="M9 11h2M17 11h2M10 17c2.5 2 5.5 2 8-1" />
      </svg>
    )
  }
  if (mod === 1) {
    return (
      <svg width="24" height="24" viewBox="0 0 28 28" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" aria-hidden="true">
        <rect x="4" y="6" width="20" height="16" rx="5" />
        <circle cx="10.5" cy="14" r="1.6" fill="currentColor" />
        <circle cx="17.5" cy="14" r="1.6" fill="currentColor" />
      </svg>
    )
  }
  if (mod === 2) {
    return (
      <svg width="24" height="24" viewBox="0 0 28 28" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" aria-hidden="true">
        <path d="M6 19l4-10h8l-4 10H6zM12 19v5M9 24h6M19 6l3-2M21 10h3" />
      </svg>
    )
  }
  if (mod === 3) {
    return (
      <svg width="24" height="24" viewBox="0 0 28 28" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" aria-hidden="true">
        <circle cx="14" cy="13" r="10" />
        <path d="M10 11h2M16 11h2M11 17h6" />
        <circle cx="22" cy="22" r="2" />
      </svg>
    )
  }
  return (
    <svg width="24" height="24" viewBox="0 0 28 28" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" aria-hidden="true">
      <path d="M14 4l2.4 6.6L23 13l-6.6 2.4L14 22l-2.4-6.6L5 13l6.6-2.4z" />
    </svg>
  )
}

function EmojiImageThumb({
  imageUrl,
  alt,
  index,
  privacy,
}: {
  imageUrl: string | null | undefined
  alt: string
  index: number
  privacy: boolean
}) {
  const [asyncResolved, setAsyncResolved] = useState<{ raw: string; url: string } | null>(null)
  const [failedUrl, setFailedUrl] = useState<string | null>(null)

  const needsAsync = Boolean(imageUrl && !privacy && imageUrl.startsWith('/api/'))

  useEffect(() => {
    if (!needsAsync || !imageUrl) {
      return
    }
    let cancelled = false
    resolveApiPath(imageUrl)
      .then((url) => {
        if (!cancelled) setAsyncResolved({ raw: imageUrl, url })
      })
      .catch(() => {
        if (!cancelled) setFailedUrl(imageUrl)
      })
    return () => {
      cancelled = true
    }
  }, [imageUrl, needsAsync])

  const displayUrl =
    !imageUrl || privacy
      ? null
      : needsAsync
        ? asyncResolved?.raw === imageUrl
          ? asyncResolved.url
          : null
        : imageUrl

  if (privacy || !displayUrl || failedUrl === imageUrl) {
    return <EmojiFallbackGlyph index={index} />
  }

  return (
    <img
      src={displayUrl}
      alt={alt}
      className="h-7 w-7 rounded-md object-contain"
      onError={() => setFailedUrl(imageUrl ?? null)}
    />
  )
}

function ModuleStatusNotice({
  status,
  errorDetail,
  dark = false,
}: {
  status: ModuleStatus
  errorDetail?: string | null
  dark?: boolean
}) {
  const { t } = useTranslation()
  const boxCls = dark
    ? 'rounded-2xl border border-white/15 bg-[#151515] p-3.5 text-xs'
    : 'rounded-2xl border border-[#0b0b0b]/25 bg-white p-3.5 text-xs'
  const textCls = dark ? 'text-zinc-200' : 'text-[#0b0b0b]'

  if (status === 'error') {
    return (
      <div className={boxCls}>
        <p className="font-bold text-[#ff5a1f]">
          {t('annualReport.states.moduleError', {
            defaultValue: '读取这部分数据时遇到一点小状况：{{detail}}',
            detail: errorDetail?.trim() || '未知错误',
          })}
        </p>
      </div>
    )
  }

  return (
    <div className={boxCls}>
      <p className={`leading-relaxed font-bold ${textCls}`}>
        {status === 'disabled'
          ? t('annualReport.states.moduleDisabled', {
              defaultValue: '这项功能今年没有开启，所以保留了静默留白。',
            })
          : t('annualReport.states.moduleEmpty', {
              defaultValue: '这一部分今年暂时还是空白，等明年一起写满。',
            })}
      </p>
    </div>
  )
}

function build12MonthMatrixCells(report: AnnualReportResponse): number[][] {
  const buckets: number[][] = Array.from({ length: 12 }, () => Array<number>(6).fill(0))
  let maxBucket = 0

  for (const day of report.overview.daily_heatmap) {
    const match = day.date.match(/(\d{4})[-/](\d{1,2})[-/](\d{1,2})/)
    if (!match) continue
    const monthIdx = Number(match[2]) - 1
    const dom = Number(match[3]) - 1
    if (monthIdx < 0 || monthIdx > 11 || dom < 0) continue
    const rowIdx = Math.min(5, Math.floor(dom / 5))
    buckets[monthIdx][rowIdx] += day.count
    if (buckets[monthIdx][rowIdx] > maxBucket) {
      maxBucket = buckets[monthIdx][rowIdx]
    }
  }

  if (maxBucket === 0) {
    const maxMonth = Math.max(...report.overview.monthly_counts, 0)
    if (maxMonth === 0) return buckets
    return report.overview.monthly_counts.map((val) => {
      const lvl = val <= 0 ? 0 : val / maxMonth >= 0.7 ? 3 : val / maxMonth >= 0.35 ? 2 : 1
      return Array<number>(6).fill(lvl)
    })
  }

  return buckets.map((col) =>
    col.map((v) => {
      if (v <= 0) return 0
      const ratio = v / maxBucket
      return ratio >= 0.65 ? 3 : ratio >= 0.25 ? 2 : 1
    })
  )
}

function formatMemoryDateMask(dateStr: string): string {
  const m = dateStr.match(/(\d{4})[-./](\d{1,2})/)
  return m ? `${m[1]}.${m[2].padStart(2, '0')}` : '2026'
}

export function StorySlides({
  report,
  slideIdx,
  privacy,
  onPrivacyChange,
  showChibi,
  soundEnabled,
  enterToken,
  vowIdx,
  posterStyle,
  posterSwatch,
  posterShowArt,
  ownerMessage,
  ownerMessageLoading,
  ownerMessageError,
  onRegenerateOwnerMessage,
  livePosterUrl,
  livePosterRendering,
  livePosterError,
  onVowChange,
  onPosterStyleChange,
  onPosterSwatchChange,
  onPosterShowArtChange,
  onGoToSlide,
  onReplayStory,
  onDownloadPoster,
  onCopyPoster,
  posterToast,
  posterBusy,
  onPokeChibi,
}: StorySlidesProps) {
  const { t } = useTranslation()

  const [s1Tab, setS1Tab] = useState<'matrix' | 'bookends'>('matrix')
  const [selectedMonth, setSelectedMonth] = useState<number | null>(null)
  const [s2Tab, setS2Tab] = useState<'bricks' | 'months'>('bricks')
  const [s3Tab, setS3Tab] = useState<'hourly' | 'weekly'>('hourly')
  const [scrubHour, setScrubHour] = useState<number>(report.rhythm.peak_hour)
  const [s3Scrubbed, setS3Scrubbed] = useState(false)
  const [savedCount, setSavedCount] = useState(0)
  const [s4HopToken, setS4HopToken] = useState(0)
  const [s4Cheering, setS4Cheering] = useState(false)
  const [s5Tab, setS5Tab] = useState<'jargon' | 'expr' | 'review'>('jargon')
  const [s5EmojiIdx, setS5EmojiIdx] = useState(0)
  const [s5JargonIdx, setS5JargonIdx] = useState(0)
  const [s6Tab, setS6Tab] = useState<'memory' | 'bonds' | 'eco'>('memory')
  const [s6MemIdx, setS6MemIdx] = useState(0)
  const [s8Revealed, setS8Revealed] = useState(false)
  const [stampProgress, setStampProgress] = useState(0)
  const [typeProgress, setTypeProgress] = useState<{ key: string; len: number }>({
    key: '',
    len: 0,
  })
  const [letterSkip, setLetterSkip] = useState(false)
  const [replaySeed, setReplaySeed] = useState(0)

  const reportIdentity = `${report.year}:${report.bot_name}:${report.generated_at}:${report.include_local}`
  const [prevIdentity, setPrevIdentity] = useState(reportIdentity)
  if (reportIdentity !== prevIdentity) {
    setPrevIdentity(reportIdentity)
    setScrubHour(report.rhythm.peak_hour)
    setS3Scrubbed(false)
    setSelectedMonth(null)
    setSavedCount(0)
    setS8Revealed(false)
    setStampProgress(0)
    setS5EmojiIdx(0)
    setS5JargonIdx(0)
    setS6MemIdx(0)
  }

  const s4CheerTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const s3BarsRef = useRef<HTMLDivElement | null>(null)
  const s3ScrubbingRef = useRef(false)
  const holdRafRef = useRef(0)
  const holdingRef = useRef(false)
  const waveRefs = useRef<Array<HTMLSpanElement | null>>([])
  const s8StandingRef = useRef<HTMLImageElement | null>(null)
  const s10SwipeStartX = useRef(0)
  const s10Swiping = useRef(false)
  const s9BuddyRef = useRef<HTMLDivElement | null>(null)

  useEffect(() => {
    return () => {
      if (s4CheerTimerRef.current) clearTimeout(s4CheerTimerRef.current)
      if (holdRafRef.current) cancelAnimationFrame(holdRafRef.current)
    }
  }, [])

  const matrixGrid = useMemo(() => build12MonthMatrixCells(report), [report])
  const activeMonthIdx = useMemo(() => {
    if (selectedMonth !== null) return selectedMonth
    if (report.overview.peak_month !== null) {
      return Math.max(0, Math.min(11, report.overview.peak_month - 1))
    }
    return 0
  }, [selectedMonth, report.overview.peak_month])

  const activeMonthReadout = t('annualReport.chapters.overview.monthCount', {
    defaultValue: '{{month}}月 · {{count}} 条',
    month: activeMonthIdx + 1,
    count: (report.overview.monthly_counts[activeMonthIdx] ?? 0).toLocaleString('en-US'),
  })

  const updateScrubHourFromClientX = useCallback(
    (clientX: number) => {
      const container = s3BarsRef.current
      if (!container) return
      const rect = container.getBoundingClientRect()
      if (rect.width <= 0) return
      const rel = Math.max(0, Math.min(0.999, (clientX - rect.left) / rect.width))
      const hr = Math.floor(rel * 24)
      setS3Scrubbed(true)
      setScrubHour((prev) => {
        if (prev !== hr) playMicroTick(soundEnabled, 440 + hr * 18, 0.02)
        return hr
      })
    },
    [soundEnabled]
  )

  const handleKeepDeckCard = useCallback((_card: SocialDeckCard) => {
    setSavedCount((prev) => prev + 1)
    setS4Cheering(true)
    setS4HopToken((prev) => prev + 1)
    if (s4CheerTimerRef.current) clearTimeout(s4CheerTimerRef.current)
    s4CheerTimerRef.current = setTimeout(() => {
      setS4Cheering(false)
    }, 1200)
  }, [])

  const triggerRevealTitle = useCallback(() => {
    setStampProgress(0)
    setS8Revealed(true)
    playMicroTick(soundEnabled, 840, 0.08)
  }, [soundEnabled])

  useEffect(() => {
    if (!s8Revealed || slideIdx !== 7 || prefersReducedMotion()) {
      return
    }
    const springs: SpringInstance[] = []
    const timers: ReturnType<typeof setTimeout>[] = []

    Array.from(report.persona.title).forEach((_, idx) => {
      const el = waveRefs.current[idx]
      if (!el) return
      const sp = createSpring(-24, 340, 14, (val) => {
        el.style.transform = `translate3d(0, ${val.toFixed(2)}px, 0)`
      })
      sp.onUpdate?.(-24, 0)
      springs.push(sp)
      timers.push(setTimeout(() => setSpringTarget(sp, 0, false), idx * 45))
    })

    if (s8StandingRef.current) {
      const stEl = s8StandingRef.current
      const stSpring = createSpring(38, 220, 20, (val) => {
        stEl.style.transform = `translate3d(${val.toFixed(2)}px, 0, 0)`
      })
      stSpring.onUpdate?.(38, 0)
      springs.push(stSpring)
      setSpringTarget(stSpring, 0, false)
    }

    return () => {
      timers.forEach((tm) => clearTimeout(tm))
      springs.forEach((sp) => stopSpring(sp))
    }
  }, [s8Revealed, slideIdx, report.persona.title])

  const fullLetterText = ownerMessage?.content ?? ''

  const letterAnimKey = `${reportIdentity}:${ownerMessage?.generated_at ?? 'pending'}:${fullLetterText.length}:${replaySeed}`
  const shouldAnimateLetter =
    slideIdx === 8 && Boolean(fullLetterText) && !letterSkip && !prefersReducedMotion()

  useEffect(() => {
    if (!shouldAnimateLetter) {
      return
    }
    const timer = setInterval(() => {
      setTypeProgress((prev) => {
        const curLen = prev.key === letterAnimKey ? prev.len : 0
        const nextLen = curLen + 2
        if (nextLen >= fullLetterText.length) {
          clearInterval(timer)
          return { key: letterAnimKey, len: fullLetterText.length }
        }
        return { key: letterAnimKey, len: nextLen }
      })
    }, 24)
    return () => clearInterval(timer)
  }, [shouldAnimateLetter, letterAnimKey, fullLetterText.length])

  const displayedLetterText = shouldAnimateLetter
    ? fullLetterText.slice(0, typeProgress.key === letterAnimKey ? typeProgress.len : 0)
    : fullLetterText

  const radarNodes = useMemo(() => {
    const moments = report.soul.memories.seasonal_moments.slice(0, 6)
    const angles = [-2.35, -0.78, 0.58, 2.45, -1.57, 1.57]
    const radii = [70, 68, 72, 68, 52, 54]
    return moments.map((m, idx) => {
      const ang = angles[idx] ?? idx * 1.1
      const r = radii[idx] ?? 64
      return {
        moment: m,
        x: Math.round(160 + Math.cos(ang) * r),
        y: Math.round(95 + Math.sin(ang) * (r * 0.72)),
      }
    })
  }, [report.soul.memories.seasonal_moments])

  const canCopyImage =
    typeof window !== 'undefined' &&
    Boolean(window.isSecureContext) &&
    typeof navigator !== 'undefined' &&
    typeof navigator.clipboard?.write === 'function' &&
    typeof ClipboardItem !== 'undefined'

  const tokenOdo = formatTokenOdometer(report.compute.total_tokens)
  const labels = useMemo(
    () =>
      getSocialDisplayLabels(report, privacy, {
        groupFallback1: t('annualReport.privacy.groupFallback', {
          defaultValue: '群聊 {{index}}',
          index: 1,
        }),
        groupFallback2: t('annualReport.privacy.groupFallback', {
          defaultValue: '群聊 {{index}}',
          index: 2,
        }),
        privateFallback1: t('annualReport.privacy.privateFallback', {
          defaultValue: '好友 {{index}} 的私聊',
          index: 1,
        }),
        friendFallback1: t('annualReport.privacy.friendFallback', {
          defaultValue: '好友 {{index}}',
          index: 1,
        }),
      }),
    [report, privacy, t]
  )

  const vows = POSTER_VOWS.map((fallback, idx) =>
    t(`annualReport.chapters.letter.vows.${idx}`, { defaultValue: fallback })
  )

  const posterStyleNames = [
    t('annualReport.chapters.poster.styleBento', { defaultValue: POSTER_STYLE_LABELS[0] }),
    t('annualReport.chapters.poster.styleDarkroom', { defaultValue: POSTER_STYLE_LABELS[1] }),
    t('annualReport.chapters.poster.styleLetter', { defaultValue: POSTER_STYLE_LABELS[2] }),
  ]

  const slide1PeakDayText = report.overview.busiest_day
    ? t('annualReport.chapters.overview.busiestDay', {
        defaultValue: '全年最闹腾：{{date}} · 单日 {{count}} 条',
        date: formatChineseMonthDay(report.overview.busiest_day),
        count: report.overview.busiest_day_count.toLocaleString('en-US'),
      })
    : t('annualReport.states.moduleEmpty', {
        defaultValue: '这一部分今年暂时还是空白，等明年一起写满。',
      })

  const s3Pose: ChibiPose = s3Scrubbed && scrubHour >= 20 ? 'meme' : 'nightowl'
  const s3HourlyMax = Math.max(...report.rhythm.hourly_distribution, 1)
  const s3WeeklyMax = Math.max(...report.rhythm.weekday_distribution, 1)
  const s3Tag =
    scrubHour === report.rhythm.peak_hour
      ? t('annualReport.chapters.rhythm.peakTag', { defaultValue: '活跃峰值' })
      : scrubHour < 5
        ? t('annualReport.chapters.rhythm.nightTag', { defaultValue: '深夜守护时段' })
        : scrubHour < 12
          ? t('annualReport.chapters.rhythm.morningTag', { defaultValue: '早安时段' })
          : scrubHour < 18
            ? t('annualReport.chapters.rhythm.afternoonTag', { defaultValue: '摸鱼闲聊' })
            : t('annualReport.chapters.rhythm.eveningTag', { defaultValue: '晚间黄金档' })

  const maskedSnippetText = t('annualReport.privacy.maskedSnippet', {
    defaultValue: '已开启隐私保护 · 保留 {{year}} 时间坐标',
    year: report.year,
  })
  const peakWeekdayLabel = t(
    `annualReport.chapters.rhythm.weekdays.${report.rhythm.peak_weekday}`,
    {
      defaultValue: WEEKDAY_NAMES[report.rhythm.peak_weekday] ?? '周末',
    }
  )

  return (
    <div id="slides-stage" className="relative w-full flex-1 overflow-hidden" style={{ height: 'calc(100% - 62px)' }}>
      {/* SLIDE 1: 年度总览 */}
      <article
        className={`slide-view theme-obsidian ${slideIdx === 0 ? 'is-active' : ''}`}
        aria-hidden={slideIdx !== 0}
      >
        <div className="flex h-full flex-col gap-2.5">
          <div className="reveal-item d-1 shrink-0 space-y-1.5">
            <p className="font-mono-tech text-xs font-bold tracking-widest text-[#d4ff00] uppercase">
              {t('annualReport.chapters.overview.kicker', { defaultValue: '01 · 全年对话总量' })}
            </p>
            <h1 className="text-2xl leading-tight font-black tracking-tight text-white">
              {report.tier === 'starter'
                ? t('annualReport.states.starterHint', {
                    defaultValue: '这一年才刚刚启程，麦麦先为你珍藏了这些最初的脚印。',
                  })
                : t('annualReport.chapters.overview.headline', {
                    defaultValue: '这一年，麦麦没有错过你的每次呼唤。',
                  })}
            </h1>
          </div>

          <div className="reveal-item d-2 relative flex min-h-0 flex-[0.9] flex-col justify-center py-1">
            <OdometerNumber
              value={report.overview.total_messages}
              animateKey={slideIdx === 0 ? `s1-${enterToken}` : 'idle'}
              className="text-[48px] leading-none font-black text-white sm:text-[54px]"
            />
            <p className="tnum mt-1.5 text-sm font-semibold text-zinc-300">
              {t('annualReport.chapters.overview.repliesSub', {
                defaultValue: '条对话里，麦麦认真回复了 {{count}} 次',
                count: report.overview.bot_replies.toLocaleString('en-US'),
              })}
            </p>

            <div className="mt-2.5 flex items-center justify-between gap-2">
              <div className="sticker-hard inline-block rotate-[-3deg] bg-[#d4ff00] px-3 py-1.5 text-xs font-black text-[#0b0b0b]">
                {t('annualReport.chapters.overview.activeAndChars', {
                  defaultValue: '活跃 {{days}} 天 · 写了 {{chars}} 字',
                  days: report.overview.active_days,
                  chars: formatBotCharsCompact(report.overview.bot_chars),
                })}
              </div>
              <ChibiBuddy
                pose="wave"
                slideIndex={0}
                sizeClassName="w-[78px] h-[78px]"
                soundEnabled={soundEnabled}
                showChibi={showChibi}
                enterToken={slideIdx === 0 ? enterToken : 0}
                onPoke={onPokeChibi}
              />
            </div>
          </div>

          <div className="reveal-item d-3 flex min-h-0 flex-[1.1] flex-col justify-start space-y-2">
            <div className="flex shrink-0 items-center justify-between gap-2">
              <div className="inline-flex shrink-0 rounded-full border border-white/15 bg-white/5 p-0.5">
                <button
                  type="button"
                  onClick={() => {
                    setS1Tab('matrix')
                    playMicroTick(soundEnabled, 580, 0.03)
                  }}
                  className={`btn-press cursor-pointer rounded-full px-2.5 py-1 text-xs ${
                    s1Tab === 'matrix' ? 'bg-[#d4ff00] font-black text-[#0b0b0b]' : 'font-bold text-zinc-300'
                  }`}
                >
                  {t('annualReport.chapters.overview.tabMatrix', { defaultValue: '365天热力' })}
                </button>
                <button
                  type="button"
                  onClick={() => {
                    setS1Tab('bookends')
                    playMicroTick(soundEnabled, 580, 0.03)
                  }}
                  className={`btn-press cursor-pointer rounded-full px-2.5 py-1 text-xs ${
                    s1Tab === 'bookends' ? 'bg-[#d4ff00] font-black text-[#0b0b0b]' : 'font-bold text-zinc-300'
                  }`}
                >
                  {t('annualReport.chapters.overview.tabBookends', { defaultValue: '首尾两句话' })}
                </button>
              </div>
              <span className="font-mono-tech min-w-0 truncate text-xs font-bold text-[#d4ff00]">
                {activeMonthReadout}
              </span>
            </div>

            <div className="min-h-0 flex-1 overflow-y-auto">
              {s1Tab === 'matrix' ? (
              <div className="space-y-1.5">
                <div className="grid grid-cols-12 gap-1 rounded-[16px] border border-white/10 bg-[#141414] p-2.5">
                  {matrixGrid.map((colLevels, mIdx) => {
                    const isPeakMonth = report.overview.peak_month === mIdx + 1
                    const isSelected = activeMonthIdx === mIdx
                    return (
                      <button
                        key={mIdx}
                        type="button"
                        onClick={() => {
                          setSelectedMonth(mIdx)
                          playMicroTick(soundEnabled, 540 + mIdx * 25, 0.03)
                        }}
                        title={`${mIdx + 1}`}
                        aria-label={t('annualReport.chapters.overview.monthCount', {
                          defaultValue: '{{month}}月 · {{count}} 条',
                          month: mIdx + 1,
                          count: (report.overview.monthly_counts[mIdx] ?? 0).toLocaleString('en-US'),
                        })}
                        className={`flex cursor-pointer flex-col gap-1 rounded bg-transparent p-0.5 ${
                          isSelected ? 'ring-1 ring-[#d4ff00]' : ''
                        }`}
                      >
                        {colLevels.map((lvl, rIdx) => {
                          const bg =
                            isPeakMonth && lvl > 0
                              ? '#d4ff00'
                              : lvl >= 3
                                ? '#22c55e'
                                : lvl === 2
                                  ? 'rgba(34,197,94,0.55)'
                                  : lvl === 1
                                    ? 'rgba(34,197,94,0.28)'
                                    : 'rgba(255,255,255,0.12)'
                          return (
                            <span
                              key={rIdx}
                              className="block h-3 w-full rounded-[3px]"
                              style={{ backgroundColor: bg }}
                            />
                          )
                        })}
                      </button>
                    )
                  })}
                </div>
                <p className="font-mono-tech tnum text-right text-xs text-zinc-400">
                  {slide1PeakDayText}
                </p>
              </div>
            ) : (
              <div className="space-y-2">
                <div className="space-y-1 rounded-2xl border border-white/12 bg-[#151515] p-3">
                  <div className="font-mono-tech text-xs font-bold text-[#22c55e]">
                    {t('annualReport.chapters.overview.firstSentence', {
                      defaultValue: '{{year}} 第一句',
                      year: report.year,
                    })}{' '}
                    {report.overview.first_message
                      ? `· ${report.overview.first_message.timestamp.slice(0, 16).replace('T', ' ')} · ${privacy ? labels.topGroup1 : report.overview.first_message.session_name}`
                      : ''}
                  </div>
                  <p className="text-xs font-semibold text-white">
                    {report.overview.first_message
                      ? privacy
                        ? `「${maskedSnippetText}」`
                        : `「${report.overview.first_message.snippet}」`
                      : t('annualReport.states.moduleEmpty', {
                          defaultValue: '这一部分今年暂时还是空白，等明年一起写满。',
                        })}
                  </p>
                </div>
                <div className="space-y-1 rounded-2xl border border-[#d4ff00]/45 bg-[#151515] p-3">
                  <div className="font-mono-tech text-xs font-bold text-[#d4ff00]">
                    {t('annualReport.chapters.overview.lastSentence', {
                      defaultValue: '{{year}} 收官句',
                      year: report.year,
                    })}{' '}
                    {report.overview.last_message
                      ? `· ${report.overview.last_message.timestamp.slice(0, 16).replace('T', ' ')} · ${privacy ? labels.topFriend1 : report.overview.last_message.session_name}`
                      : ''}
                  </div>
                  <p className="text-xs font-semibold text-white">
                    {report.overview.last_message
                      ? privacy
                        ? `「${maskedSnippetText}」`
                        : `「${report.overview.last_message.snippet}」`
                      : t('annualReport.states.moduleEmpty', {
                          defaultValue: '这一部分今年暂时还是空白，等明年一起写满。',
                        })}
                  </p>
                </div>
              </div>
            )}
            </div>
          </div>
        </div>
      </article>

      {/* SLIDE 2: 最长连聊 */}
      <article
        className={`slide-view theme-cobalt ${slideIdx === 1 ? 'is-active' : ''}`}
        aria-hidden={slideIdx !== 1}
      >
        <div className="flex h-full flex-col justify-between gap-3">
          <div className="reveal-item d-1 flex shrink-0 items-start justify-between gap-2">
            <div className="space-y-1.5">
              <p className="font-mono-tech text-xs font-bold tracking-widest text-[#d4ff00] uppercase">
                {t('annualReport.chapters.streak.kicker', { defaultValue: '02 · 默契不断线' })}
              </p>
              <h2 className="text-3xl leading-tight font-black tracking-tight text-white">
                {t('annualReport.chapters.streak.headline', { defaultValue: '你们连续聊了整整' })}
              </h2>
            </div>
            <ChibiBuddy
              pose="cheer"
              slideIndex={1}
              sizeClassName="w-[82px] h-[82px]"
              soundEnabled={soundEnabled}
              showChibi={showChibi}
              enterToken={slideIdx === 1 ? enterToken : 0}
              onPoke={onPokeChibi}
            />
          </div>

          <div className="reveal-item d-2 my-auto space-y-2.5">
            <div className="flex items-baseline gap-2.5">
              <OdometerNumber
                value={report.overview.max_streak_days}
                animateKey={slideIdx === 1 ? `s2-${enterToken}` : 'idle'}
                className="text-[72px] leading-none font-black text-[#d4ff00] sm:text-[80px]"
              />
              <span className="text-2xl font-black text-white">
                {t('annualReport.chapters.streak.unitDays', { defaultValue: '天' })}
              </span>
            </div>
            <p className="text-lg font-black tracking-tight text-white">
              {t('annualReport.chapters.streak.subline', { defaultValue: '一天都没有断更。' })}
            </p>
            <p className="font-mono-tech text-xs font-bold text-[#d4ff00]">
              {report.persona.book_equivalence}
            </p>

            <div className="flex shrink-0 items-center justify-between pt-1">
              <div className="inline-flex rounded-full border border-white/25 bg-black/20 p-0.5">
                <button
                  type="button"
                  onClick={() => {
                    setS2Tab('bricks')
                    playMicroTick(soundEnabled, 580, 0.03)
                  }}
                  className={`btn-press cursor-pointer rounded-full px-2.5 py-1 text-xs ${
                    s2Tab === 'bricks' ? 'bg-[#d4ff00] font-black text-[#0b0b0b]' : 'font-bold text-white'
                  }`}
                >
                  {t('annualReport.chapters.streak.tabBricks', { defaultValue: '连聊砖块' })}
                </button>
                <button
                  type="button"
                  onClick={() => {
                    setS2Tab('months')
                    playMicroTick(soundEnabled, 580, 0.03)
                  }}
                  className={`btn-press cursor-pointer rounded-full px-2.5 py-1 text-xs ${
                    s2Tab === 'months' ? 'bg-[#d4ff00] font-black text-[#0b0b0b]' : 'font-bold text-white'
                  }`}
                >
                  {t('annualReport.chapters.streak.tabMonths', { defaultValue: '12个月趋势' })}
                </button>
              </div>
            </div>

            <div className="h-20 shrink-0">
              {s2Tab === 'bricks' ? (
                <div className="flex items-center gap-1.5 overflow-hidden pt-1">
                  {Array.from({ length: 14 }, (_, idx) => {
                    const litCount = Math.min(14, Math.max(0, report.overview.max_streak_days))
                    const lit = idx < litCount
                    return (
                      <div
                        key={idx}
                        className={`h-6 flex-1 rounded-[5px] border border-[#0b0b0b] ${
                          lit ? 'bg-[#d4ff00]' : 'bg-white/20'
                        }`}
                      />
                    )
                  })}
                </div>
              ) : (
                <div className="flex h-full items-end gap-1.5 px-1 pt-2">
                  {(() => {
                    const maxMonth = Math.max(...report.overview.monthly_counts, 1)
                    return report.overview.monthly_counts.map((val, idx) => (
                      <div
                        key={idx}
                        className="flex h-full flex-1 flex-col items-center justify-end gap-1"
                        title={`${idx + 1}: ${val.toLocaleString('en-US')}`}
                      >
                        <div
                          className="w-full rounded-t-[4px]"
                          style={{
                            height: `${Math.max(10, Math.round((val / maxMonth) * 100))}%`,
                            backgroundColor:
                              report.overview.peak_month === idx + 1 ? '#ff4da6' : '#d4ff00',
                          }}
                        />
                      </div>
                    ))
                  })()}
                </div>
              )}
            </div>
          </div>

          <div className="reveal-item d-3 flex shrink-0 items-end justify-between gap-3">
            <div className="space-y-1">
              <p className="font-mono-tech text-xs font-bold text-white/95 uppercase">
                {report.overview.max_streak_start && report.overview.max_streak_end
                  ? `${formatMonthDayShort(report.overview.max_streak_start)} → ${formatMonthDayShort(report.overview.max_streak_end)}`
                  : `${report.year}`}
              </p>
              <p className="font-mono-tech text-xs text-white/80">
                {t('annualReport.chapters.streak.highlightLabel', {
                  defaultValue: '{{year}} 最长高光连聊',
                  year: report.year,
                })}
              </p>
            </div>

            <div className="sticker-hard-lg shrink-0 rotate-[6deg] bg-[#ff4da6] px-4 py-2.5 text-right text-[#0b0b0b]">
              <div className="font-mono-tech text-xs font-bold uppercase">
                {t('annualReport.chapters.streak.onlineHoursLabel', { defaultValue: '全年在线时长' })}
              </div>
              <div className="tnum mt-0.5 text-xl font-black">
                {report.overview.online_hours > 0
                  ? t('annualReport.chapters.streak.onlineHoursValue', {
                      defaultValue: '{{hours}} 小时',
                      hours: Math.round(report.overview.online_hours).toLocaleString('en-US'),
                    })
                  : '--'}
              </div>
            </div>
          </div>
        </div>
      </article>

      {/* SLIDE 3: 昼夜节律 */}
      <article
        className={`slide-view theme-pink ${slideIdx === 2 ? 'is-active' : ''}`}
        aria-hidden={slideIdx !== 2}
      >
        <div className="pointer-events-none absolute inset-0 overflow-hidden select-none">
          <div className="absolute -top-6 -right-8 -left-8 -rotate-12 opacity-60">
            <div className="outline-watermark text-[46px] leading-none whitespace-nowrap">
              {report.year} MAIBOT WRAPPED
            </div>
            <div className="outline-watermark pl-10 text-[46px] leading-none whitespace-nowrap">
              24H RHYTHM NIGHT OWL
            </div>
          </div>
        </div>

        <div className="relative z-10 flex h-full flex-col justify-between gap-2.5">
          <div className="reveal-item d-1 flex shrink-0 items-start justify-between gap-2">
            <div className="space-y-1">
              <p className="font-mono-tech text-xs font-bold tracking-widest text-[#0b0b0b] uppercase">
                {t('annualReport.chapters.rhythm.kicker', { defaultValue: '03 · 昼夜节律' })}
              </p>
              <h2 className="text-2xl leading-tight font-black tracking-tight text-[#0b0b0b] sm:text-3xl">
                {t('annualReport.chapters.rhythm.headline', {
                  defaultValue: '最热闹在 {{hour}}:00',
                  hour: pad2(report.rhythm.peak_hour),
                })}
              </h2>
            </div>
            <ChibiBuddy
              pose={s3Pose}
              slideIndex={2}
              sizeClassName="w-[78px] h-[78px]"
              soundEnabled={soundEnabled}
              showChibi={showChibi}
              enterToken={slideIdx === 2 ? enterToken : 0}
              onPoke={onPokeChibi}
            />
          </div>

          <div className="reveal-item d-2 my-auto space-y-2">
            <div className="inline-flex shrink-0 rounded-full border-2 border-[#0b0b0b] bg-white/40 p-0.5">
              <button
                type="button"
                onClick={() => {
                  setS3Tab('hourly')
                  playMicroTick(soundEnabled, 580, 0.03)
                }}
                className={`btn-press cursor-pointer rounded-full px-2.5 py-1 text-xs ${
                  s3Tab === 'hourly' ? 'bg-[#0b0b0b] font-black text-[#d4ff00]' : 'font-bold text-[#0b0b0b]'
                }`}
              >
                {t('annualReport.chapters.rhythm.tabHourly', { defaultValue: '24小时节律' })}
              </button>
              <button
                type="button"
                onClick={() => {
                  setS3Tab('weekly')
                  playMicroTick(soundEnabled, 580, 0.03)
                }}
                className={`btn-press cursor-pointer rounded-full px-2.5 py-1 text-xs ${
                  s3Tab === 'weekly' ? 'bg-[#0b0b0b] font-black text-[#d4ff00]' : 'font-bold text-[#0b0b0b]'
                }`}
              >
                {t('annualReport.chapters.rhythm.tabWeekly', { defaultValue: '周内 vs 周末' })}
              </button>
            </div>

            <div className="h-[204px] shrink-0 overflow-hidden">
              {s3Tab === 'hourly' ? (
                <div className="space-y-1.5">
                  <div className="flex items-center justify-between gap-2 rounded-xl bg-[#0b0b0b] px-3.5 py-2 text-white">
                    <span className="font-mono-tech min-w-0 truncate text-xs font-bold text-[#d4ff00]">
                      {pad2(scrubHour)}:00 · {s3Tag}
                    </span>
                    <span className="font-mono-tech tnum shrink-0 whitespace-nowrap text-xs">
                      {t('annualReport.chapters.rhythm.msgCount', {
                        defaultValue: '{{count}} 条',
                        count: (report.rhythm.hourly_distribution[scrubHour] ?? 0).toLocaleString(
                          'en-US'
                        ),
                      })}
                    </span>
                  </div>
                <div
                  ref={s3BarsRef}
                  role="slider"
                  tabIndex={0}
                  aria-label={t('annualReport.chapters.rhythm.tabHourly', {
                    defaultValue: '24小时节律',
                  })}
                  aria-valuemin={0}
                  aria-valuemax={23}
                  aria-valuenow={scrubHour}
                  onKeyDown={(e) => {
                    if (e.key === 'ArrowRight') {
                      e.preventDefault()
                      setS3Scrubbed(true)
                      setScrubHour((h) => Math.min(23, h + 1))
                    } else if (e.key === 'ArrowLeft') {
                      e.preventDefault()
                      setS3Scrubbed(true)
                      setScrubHour((h) => Math.max(0, h - 1))
                    }
                  }}
                  onPointerDown={(e) => {
                    s3ScrubbingRef.current = true
                    updateScrubHourFromClientX(e.clientX)
                    try {
                      e.currentTarget.setPointerCapture(e.pointerId)
                    } catch {
                      // 忽略不支持 pointer capture 的环境
                    }
                  }}
                  onPointerMove={(e) => {
                    if (s3ScrubbingRef.current) {
                      updateScrubHourFromClientX(e.clientX)
                    }
                  }}
                  onPointerUp={() => {
                    s3ScrubbingRef.current = false
                  }}
                  onPointerCancel={() => {
                    s3ScrubbingRef.current = false
                  }}
                  className="flex h-32 cursor-ew-resize touch-none items-end gap-[3px] rounded-xl border-2 border-[#0b0b0b] bg-white/30 px-1 pt-2 pb-1"
                >
                  {report.rhythm.hourly_distribution.slice(0, 24).map((val, hr) => {
                    const pct = Math.max(12, Math.round((val / s3HourlyMax) * 100))
                    const isSel = hr === scrubHour
                    return (
                      <div
                        key={hr}
                        className="flex-1 rounded-t-[3px] transition-transform duration-150"
                        style={{
                          height: `${pct}%`,
                          backgroundColor: isSel ? '#d4ff00' : '#0b0b0b',
                          border: isSel ? '1.5px solid #0b0b0b' : 'none',
                          transform: isSel ? 'scaleY(1.06)' : 'scaleY(1)',
                          transformOrigin: 'bottom',
                        }}
                      />
                    )
                  })}
                </div>
                  <div className="font-mono-tech flex justify-between px-1 text-xs font-bold text-[#0b0b0b]/80">
                    <span>00:00</span>
                    <span>06:00</span>
                    <span>12:00</span>
                    <span>18:00</span>
                    <span>23:00</span>
                  </div>
                </div>
              ) : (
                <div className="space-y-1.5">
                  <div className="flex items-center justify-between gap-2 rounded-xl bg-[#0b0b0b] px-3.5 py-2 text-white">
                    <span className="font-mono-tech min-w-0 truncate text-xs font-bold text-[#d4ff00]">
                      {t('annualReport.chapters.rhythm.weekendVsWeekday', {
                        defaultValue: '周末 vs 工作日',
                      })}
                    </span>
                    <span className="font-mono-tech shrink-0 whitespace-nowrap text-xs font-bold">
                      {peakWeekdayLabel} ·{' '}
                      {t('annualReport.chapters.rhythm.weekendDelta', {
                        defaultValue: '周末 {{delta}}',
                        delta: `${report.rhythm.weekend_delta_pct >= 0 ? '+' : ''}${Math.round(report.rhythm.weekend_delta_pct)}%`,
                      })}
                    </span>
                  </div>
                  <div className="grid h-32 grid-cols-7 items-end gap-2 rounded-xl border-2 border-[#0b0b0b] bg-white/35 p-2.5">
                    {report.rhythm.weekday_distribution.slice(0, 7).map((val, idx) => (
                      <div key={idx} className="flex h-full flex-col items-center justify-end gap-1">
                        <div
                          className="w-full rounded-t-md border border-[#0b0b0b]"
                          style={{
                            height: `${Math.max(14, Math.round((val / s3WeeklyMax) * 76))}%`,
                            backgroundColor: idx >= 5 ? '#d4ff00' : '#0b0b0b',
                          }}
                        />
                        <span className="font-mono-tech text-xs font-black text-[#0b0b0b]">
                          {t(`annualReport.chapters.rhythm.weekdays.${idx}`, {
                            defaultValue: WEEKDAY_SHORT_NAMES[idx],
                          })}
                        </span>
                      </div>
                    ))}
                  </div>
                </div>
              )}
            </div>
          </div>

          <div className="reveal-item d-3 flex shrink-0 items-end justify-between gap-3">
            <div className="space-y-1">
              <p className="text-xs font-black tracking-wider text-[#0b0b0b] uppercase">
                {t('annualReport.chapters.rhythm.latestTitle', { defaultValue: '全年最晚一次陪伴' })}
              </p>
              <p className="text-sm leading-snug font-bold text-[#0b0b0b]">
                {report.rhythm.latest_midnight_moment
                  ? privacy
                    ? `${report.rhythm.latest_midnight_moment.date_str} · ${labels.topFriend1}`
                    : `${report.rhythm.latest_midnight_moment.date_str} · ${report.rhythm.latest_midnight_moment.person_name || report.rhythm.latest_midnight_moment.session_name}`
                  : t('annualReport.chapters.rhythm.latestEmpty', {
                      defaultValue: '这一年作息很规律，还没有熬到凌晨的记录',
                    })}
              </p>
            </div>
            <div className="sticker-hard-lg shrink-0 rotate-[-5deg] bg-[#ff5a1f] px-4 py-2.5 text-[#0b0b0b]">
              <div className="font-mono-tech text-xs font-bold">
                {t('annualReport.chapters.rhythm.latestBadge', { defaultValue: 'LATE NIGHT' })}
              </div>
              <div className="tnum text-2xl font-black">
                {report.rhythm.latest_midnight_moment?.time_str ?? '--:--'}
              </div>
            </div>
          </div>
        </div>
      </article>

      {/* SLIDE 4: 主场与挚友圈 */}
      <article
        className={`slide-view theme-darkroom ${slideIdx === 3 ? 'is-active' : ''}`}
        aria-hidden={slideIdx !== 3}
      >
        <div className="flex h-full flex-col justify-between gap-2">
          <div className="reveal-item d-1 flex items-center justify-between gap-2">
            <div className="min-w-0">
              <h2 className="text-2xl font-black tracking-tight text-white">
                {t('annualReport.chapters.social.title', { defaultValue: '麦麦去过的主场' })}
              </h2>
            </div>
            <div className="flex shrink-0 items-center gap-2">
              <span className="font-mono-tech rounded-full bg-[#d4ff00] px-2.5 py-1 text-xs font-bold text-[#0b0b0b]">
                {t('annualReport.chapters.social.savedBadge', {
                  defaultValue: '留念 {{count}}',
                  count: savedCount,
                })}
              </span>
              <ChibiBuddy
                pose={s4Cheering ? 'cheer' : 'hugfish'}
                slideIndex={3}
                sizeClassName="w-[74px] h-[74px]"
                soundEnabled={soundEnabled}
                showChibi={showChibi}
                hopToken={s4HopToken}
                enterToken={slideIdx === 3 ? enterToken : 0}
                onPoke={onPokeChibi}
              />
            </div>
          </div>

          <SwipeDeck
            social={report.social}
            privacy={privacy}
            soundEnabled={soundEnabled}
            isActive={slideIdx === 3}
            onKeep={handleKeepDeckCard}
          />
        </div>
      </article>

      {/* SLIDE 5: 表情、黑话与口癖 */}
      <article
        className={`slide-view theme-paper ${slideIdx === 4 ? 'is-active' : ''}`}
        aria-hidden={slideIdx !== 4}
      >
        <div className="flex h-full flex-col gap-2.5">
          <div className="reveal-item d-1 flex shrink-0 items-start justify-between gap-2">
            <div className="space-y-1">
              <h2 className="text-2xl font-black tracking-tight text-[#0b0b0b]">
                {t('annualReport.chapters.soul.title', { defaultValue: '这些梗与表情，只有你们懂' })}
              </h2>
              {report.soul.emojis.status === 'ok' && (
                <p className="tnum text-xs font-semibold text-zinc-600">
                  {t('annualReport.chapters.soul.seenImages', {
                    defaultValue: '这一年一起看懂了 {{count}} 张图片与截屏',
                    count: report.soul.emojis.seen_images_count.toLocaleString('en-US'),
                  })}
                </p>
              )}
              <p className="font-mono-tech text-xs font-bold text-[#2233ff]">
                {t('annualReport.chapters.soul.libraryTotal', {
                  defaultValue: '表情库现存 {{count}} 张常用表情',
                  count: report.soul.emojis.library_total.toLocaleString('en-US'),
                })}
              </p>
            </div>
            <ChibiBuddy
              pose="meme"
              slideIndex={4}
              sizeClassName="w-[78px] h-[78px]"
              soundEnabled={soundEnabled}
              showChibi={showChibi}
              enterToken={slideIdx === 4 ? enterToken : 0}
              onPoke={onPokeChibi}
            />
          </div>

          <div className="reveal-item d-2 shrink-0 space-y-1.5">
            <div className="flex items-center justify-between">
              <span className="font-mono-tech text-xs font-bold text-zinc-600 uppercase">
                {t('annualReport.chapters.soul.topEmojisTitle', {
                  defaultValue: '最常主动发的表情 TOP 5',
                })}
              </span>
              <span className="font-mono-tech text-xs text-zinc-500">
                {t('annualReport.chapters.soul.emojiClickHint', { defaultValue: '点击看详情' })}
              </span>
            </div>
            {report.soul.emojis.status === 'ok' && report.soul.emojis.top_emojis.length > 0 ? (
              <>
                <div className="grid grid-cols-5 gap-1.5">
                  {report.soul.emojis.top_emojis.slice(0, 5).map((em, idx) => {
                    const active = idx === s5EmojiIdx
                    const label = privacy ? `#${idx + 1}` : em.description || `#${idx + 1}`
                    return (
                      <button
                        key={em.image_id}
                        type="button"
                        onClick={() => {
                          setS5EmojiIdx(idx)
                          playMicroTick(soundEnabled, 660, 0.03)
                        }}
                        className="btn-press flex cursor-pointer flex-col items-center gap-0.5 rounded-2xl border-2 border-[#0b0b0b] p-1.5"
                        style={{
                          backgroundColor: active ? '#d4ff00' : '#ffffff',
                          boxShadow: active ? '3px 3px 0 #0b0b0b' : 'none',
                          transform: idx % 2 === 0 ? 'rotate(-2deg)' : 'rotate(2deg)',
                        }}
                      >
                        <EmojiImageThumb
                          imageUrl={em.image_url}
                          alt={label}
                          index={idx}
                          privacy={privacy}
                        />
                        <span className="max-w-full truncate text-xs font-black">
                          {label.slice(0, 4)}
                        </span>
                        <span className="font-mono-tech text-xs font-bold text-zinc-700">
                          ×{em.count}
                        </span>
                      </button>
                    )
                  })}
                </div>
                {report.soul.emojis.top_emojis[s5EmojiIdx] && (
                  <p className="truncate text-xs font-semibold text-zinc-700">
                    {privacy
                      ? `#${s5EmojiIdx + 1} · ×${report.soul.emojis.top_emojis[s5EmojiIdx].count}`
                      : `${report.soul.emojis.top_emojis[s5EmojiIdx].description || `#${s5EmojiIdx + 1}`} · ×${report.soul.emojis.top_emojis[s5EmojiIdx].count}`}
                  </p>
                )}
              </>
            ) : (
              <ModuleStatusNotice
                status={report.soul.emojis.status}
                errorDetail={report.soul.emojis.error_detail}
              />
            )}
          </div>

          <div className="reveal-item d-3 flex min-h-0 flex-1 flex-col justify-start space-y-2 pt-1">
            <div className="inline-flex shrink-0 flex-wrap gap-0.5 self-start rounded-full border border-[#0b0b0b]/15 bg-[#0b0b0b]/5 p-1">
              <button
                type="button"
                onClick={() => {
                  setS5Tab('jargon')
                  playMicroTick(soundEnabled, 580, 0.03)
                }}
                className={`btn-press cursor-pointer rounded-full px-2.5 py-1 text-xs ${
                  s5Tab === 'jargon' ? 'bg-[#0b0b0b] font-black text-white' : 'font-bold text-zinc-700'
                }`}
              >
                {t('annualReport.chapters.soul.tabJargon', { defaultValue: '学到的群黑话' })}
              </button>
              <button
                type="button"
                onClick={() => {
                  setS5Tab('expr')
                  playMicroTick(soundEnabled, 580, 0.03)
                }}
                className={`btn-press cursor-pointer rounded-full px-2.5 py-1 text-xs ${
                  s5Tab === 'expr' ? 'bg-[#0b0b0b] font-black text-white' : 'font-bold text-zinc-700'
                }`}
              >
                {t('annualReport.chapters.soul.tabExpr', { defaultValue: '说话习惯' })}
              </button>
              <button
                type="button"
                onClick={() => {
                  setS5Tab('review')
                  playMicroTick(soundEnabled, 580, 0.03)
                }}
                className={`btn-press cursor-pointer rounded-full px-2.5 py-1 text-xs ${
                  s5Tab === 'review' ? 'bg-[#0b0b0b] font-black text-white' : 'font-bold text-zinc-700'
                }`}
              >
                {t('annualReport.chapters.soul.tabReview', { defaultValue: '审核彩蛋' })}
              </button>
            </div>

            <div className="min-h-0 flex-1 overflow-y-auto">
              {s5Tab === 'jargon' && (
              <div className="space-y-2">
                {report.soul.jargons.status === 'ok' && report.soul.jargons.top_jargons.length > 0 ? (
                  <>
                    <div className="rounded-lg border border-[#0b0b0b] bg-[#d4ff00] px-3 py-1.5 text-xs font-black text-[#0b0b0b]">
                      {report.soul.jargons.top_jargon_group
                        ? t('annualReport.chapters.soul.jargonCrown', {
                            defaultValue: '年度造梗群：{{name}} · 贡献 {{count}} 个新梗',
                            name: privacy
                              ? labels.topGroup1
                              : report.soul.jargons.top_jargon_group.name,
                            count: report.soul.jargons.top_jargon_group.count,
                          })
                        : `${report.soul.jargons.total_active}`}
                    </div>
                    <div className="flex flex-wrap gap-1.5">
                      {report.soul.jargons.top_jargons.slice(0, 6).map((jg, idx) => {
                        const active = idx === s5JargonIdx
                        return (
                          <button
                            key={jg.word}
                            type="button"
                            onClick={() => {
                              setS5JargonIdx(idx)
                              playMicroTick(soundEnabled, 580, 0.03)
                            }}
                            className="btn-press cursor-pointer rounded-full border-2 border-[#0b0b0b] px-2.5 py-1 text-xs font-black"
                            style={{
                              backgroundColor: active ? '#ff4da6' : '#ffffff',
                              boxShadow: active ? '3px 3px 0 #0b0b0b' : 'none',
                            }}
                          >
                            {t('annualReport.chapters.soul.jargonUsage', {
                              defaultValue: '{{word}} · {{count}}次',
                              word: jg.word,
                              count: jg.count,
                            })}
                          </button>
                        )
                      })}
                    </div>
                    <div className="rounded-xl border border-[#0b0b0b] bg-white p-2.5 text-xs leading-relaxed font-semibold text-[#0b0b0b]">
                      {report.soul.jargons.top_jargons[s5JargonIdx]?.meaning ||
                        report.soul.jargons.top_jargons[s5JargonIdx]?.word}
                    </div>
                    {report.soul.jargons.coverage_note && (
                      <p className="font-mono-tech text-xs text-zinc-500">
                        {report.soul.jargons.coverage_note}
                      </p>
                    )}
                  </>
                ) : (
                  <ModuleStatusNotice
                    status={report.soul.jargons.status}
                    errorDetail={report.soul.jargons.error_detail}
                  />
                )}
              </div>
            )}

            {s5Tab === 'expr' && (
              <div className="space-y-2">
                {report.soul.expressions.status === 'ok' &&
                report.soul.expressions.top_expressions.length > 0 ? (
                  report.soul.expressions.top_expressions.slice(0, 3).map((ex, idx) => (
                    <div
                      key={`${ex.situation}-${idx}`}
                      className="space-y-0.5 rounded-xl border border-[#0b0b0b]/25 bg-white p-2.5"
                    >
                      <div className="font-mono-tech flex items-center justify-between text-xs font-bold text-[#2233ff]">
                        <span>{ex.situation}</span>
                        <span>×{ex.count}</span>
                      </div>
                      <p className="text-xs font-bold text-[#0b0b0b]">→ {ex.style}</p>
                    </div>
                  ))
                ) : (
                  <ModuleStatusNotice
                    status={report.soul.expressions.status}
                    errorDetail={report.soul.expressions.error_detail}
                  />
                )}
              </div>
            )}

            {s5Tab === 'review' && (
              <div className="space-y-2">
                <div className="space-y-2 rounded-2xl border-2 border-[#0b0b0b] bg-white p-3.5">
                  {report.soul.expressions.recent_review_egg ? (
                    <>
                      <div className="flex items-center gap-2">
                        <span className="rounded bg-[#ff5a1f] px-2 py-0.5 text-xs font-black text-[#0b0b0b]">
                          {t('annualReport.chapters.soul.reviewBlocked', {
                            defaultValue: '拦截 {{count}} 条',
                            count: report.soul.expressions.recent_review_egg.blocked,
                          })}
                        </span>
                        <span className="rounded bg-[#22c55e] px-2 py-0.5 text-xs font-black text-[#0b0b0b]">
                          {t('annualReport.chapters.soul.reviewRescued', {
                            defaultValue: '救回 {{count}} 条',
                            count: report.soul.expressions.recent_review_egg.rescued,
                          })}
                        </span>
                      </div>
                      <p className="text-xs leading-relaxed font-semibold text-[#0b0b0b]">
                        {t('annualReport.chapters.soul.reviewSummary', {
                          defaultValue:
                            '最近表达审核共拦截 {{blocked}} 条跑偏表达，主人手动救回 {{rescued}} 条宝藏口癖。',
                          blocked: report.soul.expressions.recent_review_egg.blocked,
                          rescued: report.soul.expressions.recent_review_egg.rescued,
                        })}
                      </p>
                    </>
                  ) : (
                    <p className="text-xs leading-relaxed font-semibold text-[#0b0b0b]">
                      {t('annualReport.states.moduleEmpty', {
                        defaultValue: '这一部分今年暂时还是空白，等明年一起写满。',
                      })}
                    </p>
                  )}
                </div>
              </div>
            )}
            </div>
          </div>
        </div>
      </article>

      {/* SLIDE 6: 记忆星图与生态足迹 */}
      <article
        className={`slide-view theme-obsidian ${slideIdx === 5 ? 'is-active' : ''}`}
        aria-hidden={slideIdx !== 5}
      >
        <div className="flex h-full flex-col gap-2">
          <div className="reveal-item d-1 flex shrink-0 items-start justify-between gap-2">
            <div className="space-y-2">
              <h2 className="text-2xl font-black tracking-tight text-white">
                {t('annualReport.chapters.memory.headline', {
                  defaultValue: '{{count}} 段故事被收进记忆',
                  count: report.soul.memories.episodes_count.toLocaleString('en-US'),
                })}
              </h2>
              <div className="inline-flex items-center gap-1 rounded-full border border-white/15 bg-white/5 p-1">
                <button
                  type="button"
                  onClick={() => {
                    setS6Tab('memory')
                    playMicroTick(soundEnabled, 620, 0.03)
                  }}
                  className={`btn-press cursor-pointer rounded-full px-2.5 py-1 text-xs ${
                    s6Tab === 'memory' ? 'bg-[#d4ff00] font-black text-[#0b0b0b]' : 'font-bold text-zinc-300'
                  }`}
                >
                  {t('annualReport.chapters.memory.tabMemory', { defaultValue: '记忆瞬间' })}
                </button>
                <button
                  type="button"
                  onClick={() => {
                    setS6Tab('bonds')
                    playMicroTick(soundEnabled, 620, 0.03)
                  }}
                  className={`btn-press cursor-pointer rounded-full px-2.5 py-1 text-xs ${
                    s6Tab === 'bonds' ? 'bg-[#d4ff00] font-black text-[#0b0b0b]' : 'font-bold text-zinc-300'
                  }`}
                >
                  {t('annualReport.chapters.memory.tabBonds', { defaultValue: '羁绊变化' })}
                </button>
                <button
                  type="button"
                  onClick={() => {
                    setS6Tab('eco')
                    playMicroTick(soundEnabled, 620, 0.03)
                  }}
                  className={`btn-press cursor-pointer rounded-full px-2.5 py-1 text-xs ${
                    s6Tab === 'eco' ? 'bg-[#d4ff00] font-black text-[#0b0b0b]' : 'font-bold text-zinc-300'
                  }`}
                >
                  {t('annualReport.chapters.memory.tabEco', { defaultValue: '生态足迹' })}
                </button>
              </div>
            </div>
            <ChibiBuddy
              pose="hugfish"
              slideIndex={5}
              sizeClassName="w-[76px] h-[76px]"
              soundEnabled={soundEnabled}
              showChibi={showChibi}
              enterToken={slideIdx === 5 ? enterToken : 0}
              onPoke={onPokeChibi}
            />
          </div>

          {s6Tab === 'memory' && (
            <div className="reveal-item d-2 flex min-h-0 flex-1 flex-col justify-between gap-2 overflow-y-auto">
              {report.soul.memories.status === 'ok' && radarNodes.length > 0 ? (
                <>
                  <div className="relative flex items-center justify-center py-1">
                    <svg
                      viewBox="0 0 320 190"
                      className="radar-svg h-auto w-full max-w-[320px] overflow-visible"
                      role="img"
                      aria-label={t('annualReport.chapters.memory.tabMemory', {
                        defaultValue: '记忆瞬间',
                      })}
                    >
                      <circle
                        cx="160"
                        cy="95"
                        r="78"
                        fill="none"
                        stroke="rgba(255,255,255,0.14)"
                        strokeDasharray="3 5"
                      />
                      <circle
                        cx="160"
                        cy="95"
                        r="48"
                        fill="none"
                        stroke="rgba(212,255,0,0.28)"
                        strokeDasharray="2 4"
                      />
                      <circle cx="160" cy="95" r="20" fill="none" stroke="rgba(34,197,94,0.45)" />
                      <line x1="65" y1="95" x2="255" y2="95" stroke="rgba(255,255,255,0.08)" />
                      <line x1="160" y1="10" x2="160" y2="180" stroke="rgba(255,255,255,0.08)" />
                      <circle cx="160" cy="95" r="7" fill="#d4ff00" />
                      <text
                        x="160"
                        y="117"
                        textAnchor="middle"
                        fill="#9a9a9a"
                        fontSize="12"
                        fontFamily="ui-monospace, monospace"
                      >
                        {report.year} CORE
                      </text>
                      {radarNodes.map((node, idx) => {
                        const active = idx === s6MemIdx
                        return (
                          <g
                            key={`${node.moment.date}-${idx}`}
                            role="button"
                            tabIndex={0}
                            aria-label={node.moment.date}
                            className="cursor-pointer"
                            onClick={() => {
                              setS6MemIdx(idx)
                              playMicroTick(soundEnabled, 700, 0.03)
                            }}
                            onKeyDown={(e) => {
                              if (e.key === 'Enter' || e.key === ' ') {
                                e.preventDefault()
                                setS6MemIdx(idx)
                              }
                            }}
                          >
                            <line
                              x1="160"
                              y1="95"
                              x2={node.x}
                              y2={node.y}
                              stroke={active ? '#d4ff00' : 'rgba(255,255,255,0.22)'}
                              strokeWidth={active ? 2 : 1}
                            />
                            <circle
                              cx={node.x}
                              cy={node.y}
                              r={active ? 13 : 9}
                              fill={active ? '#d4ff00' : '#22c55e'}
                              stroke="#0b0b0b"
                              strokeWidth="2"
                            />
                            <text
                              x={node.x}
                              y={node.y + 26}
                              textAnchor="middle"
                              fill={active ? '#d4ff00' : '#a1a1aa'}
                              fontSize="12"
                              fontWeight="700"
                              fontFamily="ui-monospace, monospace"
                            >
                              {node.moment.date.slice(5, 7) || `${idx + 1}`}
                            </text>
                          </g>
                        )
                      })}
                    </svg>
                  </div>
                  {radarNodes[s6MemIdx] && (
                    <div className="space-y-1 rounded-2xl border border-white/15 bg-[#161616] p-3.5">
                      <div className="font-mono-tech text-xs font-bold text-[#d4ff00]">
                        {privacy
                          ? formatMemoryDateMask(radarNodes[s6MemIdx].moment.date)
                          : `${radarNodes[s6MemIdx].moment.date} · ${radarNodes[s6MemIdx].moment.title}`}
                      </div>
                      <p className="text-sm leading-relaxed font-semibold text-white">
                        {privacy ? maskedSnippetText : radarNodes[s6MemIdx].moment.summary}
                      </p>
                    </div>
                  )}
                </>
              ) : (
                <div className="my-auto">
                  <ModuleStatusNotice
                    dark
                    status={report.soul.memories.status}
                    errorDetail={report.soul.memories.error_detail}
                  />
                </div>
              )}
            </div>
          )}

          {s6Tab === 'bonds' && (
            <div className="reveal-item d-2 flex min-h-0 flex-1 flex-col justify-center gap-4 overflow-y-auto">
              {report.soul.memories.status === 'ok' ? (
                <>
                  <div className="grid grid-cols-2 gap-3">
                    <div className="rounded-2xl border border-white/12 bg-[#151515] p-4">
                      <div className="font-mono-tech text-xs text-zinc-400">
                        {t('annualReport.chapters.memory.episodesCount', {
                          defaultValue: '年度记忆档案',
                        })}
                      </div>
                      <div className="tnum mt-1 text-3xl font-black text-[#d4ff00]">
                        {report.soul.memories.episodes_count}
                      </div>
                    </div>
                    <div className="rounded-2xl border border-white/12 bg-[#151515] p-4">
                      <div className="font-mono-tech text-xs text-zinc-400">
                        {t('annualReport.chapters.memory.relationsCount', {
                          defaultValue: '关系加深次数',
                        })}
                      </div>
                      <div className="tnum mt-1 text-3xl font-black text-[#22c55e]">
                        {report.soul.memories.relations_count}
                      </div>
                    </div>
                  </div>
                  <div className="space-y-3">
                    {report.soul.memories.top_bonds.length > 0 ? (
                      report.soul.memories.top_bonds.slice(0, 4).map((bp, idx) => (
                        <div key={`${bp.label}-${idx}`} className="space-y-1.5">
                          <div className="flex justify-between text-xs font-bold text-white">
                            <span>
                              {privacy
                                ? t('annualReport.privacy.friendFallback', {
                                    defaultValue: '好友 {{index}}',
                                    index: idx + 1,
                                  })
                                : bp.label}
                            </span>
                            <span className="font-mono-tech text-[#d4ff00]">
                              {Math.round(bp.score)}%
                            </span>
                          </div>
                          <div className="h-2.5 overflow-hidden rounded-full bg-white/10">
                            <div
                              className="h-full rounded-full bg-[#22c55e]"
                              style={{ width: `${Math.min(100, Math.max(6, bp.score))}%` }}
                            />
                          </div>
                        </div>
                      ))
                    ) : (
                      <p className="text-xs text-zinc-400">
                        {t('annualReport.states.moduleEmpty', {
                          defaultValue: '这一部分今年暂时还是空白，等明年一起写满。',
                        })}
                      </p>
                    )}
                  </div>
                </>
              ) : (
                <ModuleStatusNotice
                  dark
                  status={report.soul.memories.status}
                  errorDetail={report.soul.memories.error_detail}
                />
              )}
            </div>
          )}

          {s6Tab === 'eco' && (
            <div className="reveal-item d-2 flex min-h-0 flex-1 flex-col justify-center gap-3 overflow-y-auto">
              {report.compute.eco.status === 'ok' ? (
                <>
                  <div className="space-y-3 rounded-2xl border border-white/12 bg-[#151515] p-4">
                    <div className="flex items-center justify-between gap-2">
                      <div>
                        <span className="text-xs font-bold text-zinc-300">
                          {t('annualReport.chapters.memory.ecoTotal', { defaultValue: '全年主动出手' })}
                        </span>
                        <div className="tnum text-2xl font-black text-[#d4ff00]">
                          {t('annualReport.chapters.memory.ecoCalls', {
                            defaultValue: '{{count}} 次',
                            count: report.compute.eco.total_calls.toLocaleString('en-US'),
                          })}
                        </div>
                      </div>
                      {report.compute.eco.success_rate !== null && (
                        <span className="font-mono-tech rounded-full bg-[#22c55e] px-2.5 py-1 text-xs font-black text-[#0b0b0b]">
                          {t('annualReport.chapters.memory.ecoSuccessRate', {
                            defaultValue: '成功率 {{rate}}%',
                            rate: report.compute.eco.success_rate.toFixed(1),
                          })}
                        </span>
                      )}
                    </div>
                    <div className="space-y-2.5 border-t border-white/10 pt-2">
                      {report.compute.eco.top_tools.length > 0 ? (
                        report.compute.eco.top_tools.slice(0, 3).map((tool) => (
                          <div key={tool.name} className="space-y-1">
                            <div className="flex items-center justify-between text-xs font-semibold text-zinc-200">
                              <span>{tool.name}</span>
                              <span className="font-mono-tech font-bold text-[#d4ff00]">
                                {t('annualReport.chapters.memory.ecoCalls', {
                                  defaultValue: '{{count}} 次',
                                  count: tool.count.toLocaleString('en-US'),
                                })}
                              </span>
                            </div>
                            <div className="h-2 overflow-hidden rounded-full bg-white/10">
                              <div
                                className="h-full rounded-full bg-[#d4ff00]"
                                style={{ width: `${Math.min(100, Math.max(4, tool.pct))}%` }}
                              />
                            </div>
                          </div>
                        ))
                      ) : (
                        <p className="text-xs text-zinc-400">
                          {t('annualReport.chapters.memory.ecoSchedules', {
                            defaultValue: '日程提醒 {{count}} 次',
                            count: report.compute.eco.schedules_count,
                          })}
                        </p>
                      )}
                    </div>
                  </div>

                  {(report.compute.eco.pet_explorations > 0 ||
                    report.compute.eco.pet_screen_peeks > 0 ||
                    report.compute.eco.pet_skin) && (
                    <div className="rounded-2xl border border-[#d4ff00]/40 bg-[#182012] p-3 text-xs font-bold text-[#d4ff00]">
                      {t('annualReport.chapters.memory.ecoPet', {
                        defaultValue:
                          '桌宠足迹 · 皮肤 {{skin}} · 探险 {{explorations}} 次 · 看屏 {{peeks}} 次',
                        skin: report.compute.eco.pet_skin ?? '默认',
                        explorations: report.compute.eco.pet_explorations,
                        peeks: report.compute.eco.pet_screen_peeks,
                      })}
                    </div>
                  )}
                  {report.compute.eco.coverage_note && (
                    <p className="font-mono-tech text-xs text-zinc-400">
                      {report.compute.eco.coverage_note}
                    </p>
                  )}
                </>
              ) : (
                <ModuleStatusNotice
                  dark
                  status={report.compute.eco.status}
                  errorDetail={report.compute.eco.error_detail}
                />
              )}
            </div>
          )}
        </div>
      </article>

      {/* SLIDE 7: 年度大脑燃料小票 */}
      <article
        className={`slide-view theme-orange ${slideIdx === 6 ? 'is-active' : ''}`}
        aria-hidden={slideIdx !== 6}
      >
        <div className="flex h-full flex-col justify-between gap-2.5">
          <div className="reveal-item d-1 space-y-1">
            <h2 className="text-2xl font-black tracking-tight text-[#0b0b0b]">
              {t('annualReport.chapters.compute.title', {
                defaultValue: '这一年一共烧了多少脑细胞',
              })}
            </h2>
            <p className="text-xs font-bold text-[#0b0b0b]/80">
              {t('annualReport.chapters.compute.subtitle', {
                defaultValue: '一份只记给主人看的算力小票',
              })}
            </p>
          </div>

          <div className="reveal-item d-2 relative my-auto pt-3">
            <div className="absolute -top-9 right-3 z-20">
              <ChibiBuddy
                pose="compute"
                slideIndex={6}
                sizeClassName="w-[84px] h-[84px]"
                soundEnabled={soundEnabled}
                showChibi={showChibi}
                enterToken={slideIdx === 6 ? enterToken : 0}
                onPoke={onPokeChibi}
              />
            </div>

            {report.compute.status === 'error' ? (
              <ModuleStatusNotice
                status={report.compute.status}
                errorDetail={report.compute.error_detail}
              />
            ) : (
              <div className="receipt-card flex flex-col justify-between gap-2.5 p-4 sm:p-5">
                <div className="flex items-center justify-between border-b border-dashed border-[#0b0b0b]/25 pr-14 pb-2">
                  <span className="font-mono-tech text-xs font-black tracking-wider">
                    {t('annualReport.chapters.compute.billHeader', {
                      defaultValue: 'MAIBOT · {{year}} BILL',
                      year: report.year,
                    })}
                  </span>
                  <span className="font-mono-tech rounded bg-[#0b0b0b] px-2 py-0.5 text-xs font-bold text-[#d4ff00]">
                    {t('annualReport.chapters.compute.billBadge', { defaultValue: 'COMPUTE' })}
                  </span>
                </div>

                <div>
                  <div className="font-mono-tech text-xs text-zinc-600 uppercase">
                    {t('annualReport.chapters.compute.totalLabel', { defaultValue: '总计消耗用量' })}
                  </div>
                  <div className="mt-0.5 flex items-baseline gap-1.5">
                    <OdometerNumber
                      value={tokenOdo.value}
                      animateKey={slideIdx === 6 ? `s7-${enterToken}` : 'idle'}
                      className="text-4xl leading-none font-black text-[#0b0b0b]"
                    />
                    <span className="text-lg font-black text-[#0b0b0b]">{tokenOdo.unit}</span>
                  </div>
                  <p className="font-mono-tech tnum mt-1 text-xs text-zinc-600">
                    {t('annualReport.chapters.compute.splitLabel', {
                      defaultValue: '输入 {{prompt}} · 输出 {{completion}}',
                      prompt: formatCompactTokens(report.compute.prompt_tokens),
                      completion: formatCompactTokens(report.compute.completion_tokens),
                    })}
                  </p>
                </div>

                <div className="space-y-1">
                  <div className="flex items-center justify-between gap-2 rounded-xl border border-[#0b0b0b] bg-[#d4ff00] px-3 py-2">
                    <span className="text-xs font-black text-[#0b0b0b]">
                      {t('annualReport.chapters.compute.cacheLabel', { defaultValue: '缓存省流' })}
                    </span>
                    <span className="font-mono-tech tnum text-xs font-black text-[#0b0b0b]">
                      {report.compute.cache_hit_rate !== null
                        ? t('annualReport.chapters.compute.cacheValue', {
                            defaultValue: '{{rate}}% (省下 {{saved}})',
                            rate: report.compute.cache_hit_rate.toFixed(1),
                            saved: formatCompactTokens(report.compute.cache_saved_tokens),
                          })
                        : '--'}
                    </span>
                  </div>
                  <p className="px-1 text-xs font-bold text-zinc-700">
                    {report.persona.cache_equivalence}
                  </p>
                </div>

                <div className="space-y-1.5">
                  <div className="flex h-3.5 w-full overflow-hidden rounded-full border border-[#0b0b0b]">
                    {report.compute.models.map((m, idx) => {
                      const colors = ['#0b0b0b', '#2233ff', '#ff4da6', '#22c55e', '#f59e0b']
                      return (
                        <div
                          key={m.name}
                          style={{
                            width: `${m.pct}%`,
                            backgroundColor: colors[idx % colors.length],
                          }}
                        />
                      )
                    })}
                  </div>
                  <div className="grid grid-cols-2 gap-x-3 gap-y-1 text-xs">
                    {report.compute.models.slice(0, 4).map((m, idx) => {
                      const colors = ['#0b0b0b', '#2233ff', '#ff4da6', '#22c55e', '#f59e0b']
                      return (
                        <div
                          key={m.name}
                          className="flex items-center gap-1.5 font-semibold text-[#0b0b0b]"
                        >
                          <span
                            className="h-2.5 w-2.5 shrink-0 rounded-xs"
                            style={{ backgroundColor: colors[idx % colors.length] }}
                          />
                          <span className="truncate">
                            {m.name} {Math.round(m.pct)}%
                          </span>
                        </div>
                      )
                    })}
                  </div>
                </div>

                {report.compute.estimated_cost !== null && !privacy && (
                  <div className="flex items-center justify-between border-t border-dashed border-[#0b0b0b]/25 pt-2">
                    <span className="font-mono-tech text-xs font-bold text-zinc-600">
                      {t('annualReport.chapters.compute.costLabel', { defaultValue: '估算参考花费' })}
                    </span>
                    <span className="font-mono-tech tnum text-base font-black text-[#0b0b0b]">
                      ¥{report.compute.estimated_cost.toFixed(2)}
                    </span>
                  </div>
                )}
              </div>
            )}
          </div>

          <p className="font-mono-tech reveal-item d-3 text-xs font-bold text-[#0b0b0b]/80">
            {report.data_coverage.cache_metrics_since ?? ''}
          </p>
        </div>
      </article>

      {/* SLIDE 8: 年度灵魂称号 */}
      <article
        className={`slide-view theme-lime ${slideIdx === 7 ? 'is-active' : ''}`}
        aria-hidden={slideIdx !== 7}
      >
        <div className="relative flex h-full flex-col justify-between gap-2.5">
          <div className="reveal-item d-1 relative z-20 flex items-start justify-between gap-2">
            <div className="space-y-1">
              <p className="font-mono-tech text-xs font-bold tracking-widest text-[#0b0b0b] uppercase">
                {t('annualReport.chapters.persona.kicker', {
                  defaultValue: '08 · {{year}} 灵魂档案',
                  year: report.year,
                })}
              </p>
              <h2 className="text-2xl font-black tracking-tight text-[#0b0b0b]">
                {t('annualReport.chapters.persona.title', {
                  defaultValue: '麦麦给这一年的你贴上标签',
                })}
              </h2>
            </div>
            {s8Revealed && (
              <ChibiBuddy
                pose="cheer"
                slideIndex={7}
                sizeClassName="w-[68px] h-[68px]"
                soundEnabled={soundEnabled}
                showChibi={showChibi}
                onPoke={onPokeChibi}
              />
            )}
          </div>

          {!s8Revealed ? (
            <div className="reveal-item d-2 flex flex-1 flex-col items-center justify-center gap-4">
              <ChibiBuddy
                pose="wave"
                slideIndex={7}
                sizeClassName="w-[92px] h-[92px]"
                soundEnabled={soundEnabled}
                showChibi={showChibi}
                enterToken={slideIdx === 7 ? enterToken : 0}
                onPoke={onPokeChibi}
              />

              <button
                type="button"
                onPointerDown={() => {
                  if (prefersReducedMotion()) {
                    triggerRevealTitle()
                    return
                  }
                  holdingRef.current = true
                  const start = typeof performance !== 'undefined' ? performance.now() : Date.now()
                  const step = (now: number) => {
                    if (!holdingRef.current) return
                    const p = Math.min(1, (now - start) / 480)
                    setStampProgress(p)
                    if (p >= 1) {
                      holdingRef.current = false
                      holdRafRef.current = 0
                      triggerRevealTitle()
                      return
                    }
                    holdRafRef.current = requestAnimationFrame(step)
                  }
                  holdRafRef.current = requestAnimationFrame(step)
                }}
                onPointerUp={() => {
                  if (holdingRef.current) {
                    holdingRef.current = false
                    if (holdRafRef.current) cancelAnimationFrame(holdRafRef.current)
                    holdRafRef.current = 0
                    triggerRevealTitle()
                  }
                }}
                onPointerCancel={() => {
                  holdingRef.current = false
                  if (holdRafRef.current) cancelAnimationFrame(holdRafRef.current)
                  holdRafRef.current = 0
                  setStampProgress(0)
                }}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' || e.key === ' ') {
                    e.preventDefault()
                    triggerRevealTitle()
                  }
                }}
                className="btn-press relative flex h-32 w-32 cursor-pointer flex-col items-center justify-center gap-1 rounded-full border-2 border-[#0b0b0b] bg-[#0b0b0b] text-[#d4ff00] shadow-[6px_6px_0_#ffffff]"
              >
                <svg
                  className="pointer-events-none absolute inset-0 h-full w-full -rotate-90"
                  viewBox="0 0 120 120"
                  aria-hidden="true"
                >
                  <circle
                    cx="60"
                    cy="60"
                    r="54"
                    fill="none"
                    stroke="rgba(212,255,0,0.22)"
                    strokeWidth="5"
                  />
                  <circle
                    cx="60"
                    cy="60"
                    r="54"
                    fill="none"
                    stroke="#d4ff00"
                    strokeWidth="5"
                    strokeDasharray="339.29"
                    strokeDashoffset={339.29 * (1 - stampProgress)}
                    strokeLinecap="round"
                  />
                </svg>
                <span className="text-base font-black tracking-tight">
                  {t('annualReport.chapters.persona.stampTap', { defaultValue: '点击盖章' })}
                </span>
                <span className="font-mono-tech text-xs text-zinc-300">
                  {t('annualReport.chapters.persona.stampHold', { defaultValue: '或长按揭晓' })}
                </span>
              </button>
              <p className="text-xs font-bold text-[#0b0b0b]/80">
                {t('annualReport.chapters.persona.stampHint', {
                  defaultValue: '根据全年对话节律、黑话与羁绊本地生成',
                })}
              </p>
            </div>
          ) : (
            <div className="relative z-20 flex flex-1 flex-col justify-between gap-2.5 py-1">
              <img
                ref={s8StandingRef}
                src={maimaiStanding}
                alt={report.bot_name}
                draggable={false}
                className="standing-art-s8 pointer-events-none absolute -right-4 bottom-8 h-[215px] w-auto object-contain opacity-95 drop-shadow-[4px_6px_0_rgba(11,11,11,0.22)] select-none"
              />

              <div className="relative z-10 space-y-2">
                <div className="sticker-hard font-mono-tech inline-block -rotate-2 bg-[#0b0b0b] px-3 py-1 text-xs font-bold text-[#d4ff00]">
                  {t('annualReport.chapters.persona.certified', {
                    defaultValue: 'PASSED · {{year}} CERTIFIED',
                    year: report.year,
                  })}
                </div>
                <div
                  className="leading-tight font-black tracking-tight whitespace-nowrap text-[#0b0b0b]"
                  style={{ fontSize: 'clamp(26px, 7.6vw, 35px)' }}
                >
                  <span className="sr-only">{report.persona.title}</span>
                  {Array.from(report.persona.title).map((ch, idx) => (
                    <span
                      key={idx}
                      aria-hidden="true"
                      ref={(el) => {
                        waveRefs.current[idx] = el
                      }}
                      className="wave-char"
                    >
                      {ch}
                    </span>
                  ))}
                </div>
                <p className="max-w-[74%] rounded-lg bg-[#d4ff00]/80 pr-2 text-sm leading-relaxed font-bold text-[#0b0b0b]">
                  {report.persona.portrait}
                </p>
              </div>

              <div className="relative z-10 max-w-[66%] space-y-2 rounded-xl bg-[#d4ff00]/85 p-1.5">
                {report.persona.scores.slice(0, 4).map((sc) => (
                  <div key={sc.key} className="space-y-1">
                    <div className="flex justify-between text-xs font-black text-[#0b0b0b]">
                      <span>{sc.label}</span>
                      <span className="font-mono-tech">
                        {t('annualReport.chapters.persona.scoreMax', {
                          defaultValue: '{{value}}/100',
                          value: sc.value,
                        })}
                      </span>
                    </div>
                    <div className="h-2.5 overflow-hidden rounded-full border border-[#0b0b0b] bg-[#0b0b0b]/15">
                      <div
                        className="h-full rounded-full bg-[#0b0b0b] transition-[width] duration-500 ease-out"
                        style={{ width: `${Math.min(100, Math.max(0, sc.value))}%` }}
                      />
                    </div>
                  </div>
                ))}
              </div>

              <div className="relative z-10 flex items-center justify-between pt-1">
                <button
                  type="button"
                  onClick={() => setS8Revealed(false)}
                  className="btn-press font-mono-tech cursor-pointer text-xs font-bold text-[#0b0b0b] underline"
                >
                  {t('annualReport.chapters.persona.restamp', { defaultValue: '↻ 重新盖章' })}
                </button>
                <button
                  type="button"
                  onClick={() => {
                    playMicroTick(soundEnabled, 760, 0.04)
                    onGoToSlide(8)
                  }}
                  className="btn-press cursor-pointer rounded-full bg-[#0b0b0b] px-4 py-2 text-xs font-black text-[#d4ff00]"
                >
                  {t('annualReport.chapters.persona.goLetter', {
                    defaultValue: '拆开麦麦手写信 →',
                  })}
                </button>
              </div>
            </div>
          )}
        </div>
      </article>

      {/* SLIDE 9: 实时人格生成「想对主人说的话」 + 2027 小约定 */}
      <article
        className={`slide-view theme-paper ${slideIdx === 8 ? 'is-active' : ''}`}
        aria-hidden={slideIdx !== 8}
      >
        <div className="relative flex h-full flex-col justify-between gap-2.5">
          <div className="reveal-item d-1 flex items-start justify-between gap-2">
            <div className="min-w-0 space-y-1.5">
              <p className="font-mono-tech text-xs font-bold text-[#2233ff] uppercase">
                {t('annualReport.chapters.letter.ownerKicker', {
                  defaultValue: '09 · {{name}} 想对你说的话',
                  name: report.bot_name,
                })}
              </p>
              <div className="flex flex-wrap items-center gap-1.5">
                <span className="inline-flex items-center rounded-full border border-[#0b0b0b]/25 bg-white px-2.5 py-0.5 text-xs font-bold text-[#0b0b0b]">
                  {ownerMessage?.personality_hint ||
                    t('annualReport.chapters.letter.livePersonaBadge', {
                      defaultValue: '结合人格实时生成',
                    })}
                </span>
                <button
                  type="button"
                  disabled={ownerMessageLoading}
                  onClick={() => {
                    playMicroTick(soundEnabled, 660, 0.04)
                    setLetterSkip(false)
                    setReplaySeed((n) => n + 1)
                    onRegenerateOwnerMessage()
                  }}
                  className="btn-press font-mono-tech cursor-pointer rounded-full bg-[#0b0b0b] px-2.5 py-1 text-xs font-bold text-[#d4ff00] disabled:opacity-50"
                >
                  {ownerMessageLoading
                    ? t('annualReport.chapters.letter.generatingBtn', { defaultValue: '正在构思…' })
                    : t('annualReport.chapters.letter.regenerate', { defaultValue: '↻ 重新写一封' })}
                </button>
              </div>
            </div>
            <div ref={s9BuddyRef}>
              <ChibiBuddy
                pose="hugfish"
                slideIndex={8}
                sizeClassName="w-[72px] h-[72px]"
                soundEnabled={soundEnabled}
                showChibi={showChibi}
                enterToken={slideIdx === 8 ? enterToken : 0}
                onPoke={onPokeChibi}
              />
            </div>
          </div>

          <div className="reveal-item d-2 relative flex min-h-0 flex-1 flex-col justify-between overflow-hidden rounded-2xl border-2 border-[#0b0b0b] bg-white p-4 shadow-[5px_5px_0_#0b0b0b]">
            <img
              src={maimaiStanding}
              alt={report.bot_name}
              draggable={false}
              className="standing-art-s9 pointer-events-none absolute -right-3 -bottom-2 h-[180px] w-auto object-contain opacity-90 select-none"
            />

            <div className="relative z-10 flex min-h-0 flex-1 flex-col overflow-y-auto pr-24">
              <div className="font-mono-tech mb-2 shrink-0 text-xs font-bold text-zinc-500">
                {t('annualReport.chapters.letter.salutation', {
                  defaultValue: 'TO: 我的 {{year}} 伙伴',
                  year: report.year,
                })}
              </div>

              {ownerMessageLoading && (
                <div className="my-auto space-y-2.5 py-2" aria-live="polite">
                  <div className="inline-flex items-center gap-2 rounded-full bg-[#d4ff00] px-2.5 py-0.5 text-xs font-black text-[#0b0b0b]">
                    <span className="h-2 w-2 animate-pulse rounded-full bg-[#0b0b0b]" />
                    <span>
                      {t('annualReport.chapters.letter.generating', {
                        defaultValue: '{{name}} 正在翻看 {{year}} 年的回忆写信给你…',
                        name: report.bot_name,
                        year: report.year,
                      })}
                    </span>
                  </div>
                  <div className="space-y-2 opacity-70">
                    <div className="h-3 w-11/12 animate-pulse rounded-full bg-zinc-200" />
                    <div className="h-3 w-5/6 animate-pulse rounded-full bg-zinc-200" />
                    <div className="h-3 w-4/6 animate-pulse rounded-full bg-zinc-200" />
                  </div>
                </div>
              )}

              {!ownerMessageLoading && ownerMessageError && (
                <div className="my-auto space-y-2.5 rounded-xl border border-red-300 bg-red-50 p-3 text-left">
                  <p className="text-xs font-black text-red-700">
                    {t('annualReport.chapters.letter.errorTitle', {
                      defaultValue: '寄语生成失败',
                    })}
                  </p>
                  <p className="text-xs leading-relaxed break-words text-red-600">
                    {ownerMessageError}
                  </p>
                  <button
                    type="button"
                    onClick={() => {
                      playMicroTick(soundEnabled, 660, 0.04)
                      onRegenerateOwnerMessage()
                    }}
                    className="btn-press cursor-pointer rounded-full bg-[#0b0b0b] px-3 py-1 text-xs font-black text-[#d4ff00]"
                  >
                    {t('annualReport.chapters.letter.retry', { defaultValue: '重新生成' })}
                  </button>
                </div>
              )}

              {!ownerMessageLoading && !ownerMessageError && (
                <p className="min-h-[120px] text-sm leading-relaxed font-semibold whitespace-pre-line text-[#0b0b0b]">
                  {displayedLetterText}
                </p>
              )}
            </div>

            <div className="relative z-10 flex shrink-0 items-center justify-between gap-2 border-t border-dashed border-[#0b0b0b]/20 pt-2">
              <div className="flex items-center gap-3">
                <button
                  type="button"
                  disabled={!ownerMessage || ownerMessageLoading}
                  onClick={() => {
                    setLetterSkip(true)
                  }}
                  className="btn-press font-mono-tech cursor-pointer text-xs font-bold text-[#0b0b0b] underline disabled:opacity-40"
                >
                  {t('annualReport.chapters.letter.finishTyping', { defaultValue: '一键写完' })}
                </button>
                <button
                  type="button"
                  disabled={!ownerMessage || ownerMessageLoading}
                  onClick={() => {
                    playMicroTick(soundEnabled, 640, 0.03)
                    setLetterSkip(false)
                    setReplaySeed((n) => n + 1)
                  }}
                  className="btn-press font-mono-tech cursor-pointer text-xs font-bold text-zinc-600 underline disabled:opacity-40"
                >
                  {t('annualReport.chapters.letter.replayTyping', { defaultValue: '↻ 重读一遍' })}
                </button>
              </div>
              {ownerMessage?.model_name && (
                <span className="font-mono-tech truncate text-[11px] font-semibold text-zinc-400">
                  {ownerMessage.model_name}
                </span>
              )}
            </div>
          </div>

          <div className="reveal-item d-3 space-y-2">
            <div className="flex items-center justify-between">
              <span className="text-xs font-black text-[#0b0b0b]">
                {t('annualReport.chapters.letter.vowPrompt', {
                  defaultValue: '立个 {{nextYear}} 小约定（同步印上结尾海报）',
                  nextYear: report.year + 1,
                })}
              </span>
            </div>
            <div className="flex flex-wrap gap-1.5">
              {vows.map((vow, idx) => {
                const active = idx === vowIdx
                return (
                  <button
                    key={vow}
                    type="button"
                    onClick={() => {
                      onVowChange(idx)
                      playMicroTick(soundEnabled, 720, 0.04)
                      const btn = s9BuddyRef.current?.querySelector('button')
                      if (btn instanceof HTMLButtonElement) {
                        onPokeChibi(btn, vow)
                      }
                    }}
                    className="btn-press cursor-pointer rounded-full border-2 border-[#0b0b0b] px-2.5 py-1.5 text-xs font-black"
                    style={{
                      backgroundColor: active ? '#d4ff00' : '#ffffff',
                      boxShadow: active ? '3px 3px 0 #0b0b0b' : 'none',
                    }}
                  >
                    {vow}
                  </button>
                )
              })}
            </div>
          </div>
        </div>
      </article>

      {/* SLIDE 10: 分享海报工坊（直接内嵌 1080×1920 高清成品大图） */}
      <article
        className={`slide-view theme-obsidian ${slideIdx === 9 ? 'is-active' : ''}`}
        aria-hidden={slideIdx !== 9}
      >
        <div className="flex h-full flex-col justify-between gap-2">
          <div className="reveal-item d-1 flex shrink-0 items-center justify-between gap-2">
            <button
              type="button"
              onClick={() => onGoToSlide(8)}
              className="btn-press font-mono-tech shrink-0 cursor-pointer text-xs font-bold whitespace-nowrap text-zinc-300 hover:text-white"
            >
              {t('annualReport.chapters.poster.back', { defaultValue: '← 返回' })}
            </button>
            <div className="flex flex-wrap items-center justify-end gap-1.5">
              <button
                type="button"
                aria-pressed={privacy}
                onClick={() => {
                  onPrivacyChange(!privacy)
                  playMicroTick(soundEnabled, !privacy ? 760 : 520, 0.04)
                }}
                className="btn-press font-mono-tech inline-flex cursor-pointer items-center gap-1.5 rounded-full border border-white/25 bg-white/10 px-2.5 py-1 text-xs font-bold text-white"
              >
                <span
                  className="h-2 w-2 rounded-full"
                  style={{ backgroundColor: privacy ? '#d4ff00' : '#71717a' }}
                />
                <span>{t('annualReport.meta.privacyMask', { defaultValue: '隐私脱敏' })}</span>
              </button>
              <button
                type="button"
                onClick={() => {
                  onPosterShowArtChange(!posterShowArt)
                  playMicroTick(soundEnabled, 640, 0.03)
                }}
                className="btn-press font-mono-tech cursor-pointer rounded-full border border-white/25 bg-white/10 px-2.5 py-1 text-xs font-bold"
                style={{ color: posterShowArt ? '#d4ff00' : '#a1a1aa' }}
              >
                {posterShowArt
                  ? t('annualReport.chapters.poster.artOn', { defaultValue: '海报形象 ON' })
                  : t('annualReport.chapters.poster.artOff', { defaultValue: '海报形象 OFF' })}
              </button>
              <ChibiBuddy
                pose="cheer"
                slideIndex={9}
                sizeClassName="w-[56px] h-[56px]"
                soundEnabled={soundEnabled}
                showChibi={showChibi}
                enterToken={slideIdx === 9 ? enterToken : 0}
                onPoke={onPokeChibi}
              />
            </div>
          </div>

          <div
            data-poster-carousel="true"
            onPointerDown={(e) => {
              s10Swiping.current = true
              s10SwipeStartX.current = e.clientX
            }}
            onPointerUp={(e) => {
              if (!s10Swiping.current) return
              s10Swiping.current = false
              const dx = e.clientX - s10SwipeStartX.current
              if (dx < -45 && posterStyle < 2) {
                onPosterStyleChange(posterStyle + 1)
                playMicroTick(soundEnabled, 640, 0.03)
              } else if (dx > 45 && posterStyle > 0) {
                onPosterStyleChange(posterStyle - 1)
                playMicroTick(soundEnabled, 600, 0.03)
              }
            }}
            onPointerCancel={() => {
              s10Swiping.current = false
            }}
            className="reveal-item d-2 relative flex min-h-0 flex-1 touch-pan-y items-center justify-center py-0.5"
          >
            {livePosterUrl ? (
              <div className="relative flex h-full w-full items-center justify-center">
                <img
                  src={livePosterUrl}
                  alt={`${report.bot_name} ${t('annualReport.title', { defaultValue: '{{year}} 年度总结', year: report.year })} - ${posterStyleNames[posterStyle] ?? ''}`}
                  className="poster-live-img rounded-[16px] border border-white/20 shadow-[0_14px_38px_rgba(0,0,0,0.65)]"
                  draggable={false}
                />
                {livePosterRendering && (
                  <span className="font-mono-tech absolute bottom-2 rounded-full bg-black/80 px-2.5 py-0.5 text-[11px] font-bold text-[#d4ff00]">
                    {t('annualReport.chapters.poster.updating', { defaultValue: '更新海报…' })}
                  </span>
                )}
              </div>
            ) : livePosterError ? (
              <div className="rounded-2xl border border-red-400/35 bg-red-950/40 px-4 py-3 text-center text-xs text-red-200">
                {livePosterError}
              </div>
            ) : (
              <div className="flex aspect-[9/16] h-full max-h-full items-center justify-center rounded-[16px] border border-white/15 bg-[#141414] px-4 text-center">
                <span className="font-mono-tech text-xs font-bold text-[#d4ff00]">
                  {t('annualReport.chapters.poster.rendering', {
                    defaultValue: '正在绘制 1080×1920 高清海报…',
                  })}
                </span>
              </div>
            )}
          </div>

          <div className="reveal-item d-3 shrink-0 space-y-2">
            <div className="flex items-center justify-center gap-1.5">
              {posterStyleNames.map((lbl, idx) => {
                const active = idx === posterStyle
                return (
                  <button
                    key={lbl}
                    type="button"
                    onClick={() => {
                      onPosterStyleChange(idx)
                      playMicroTick(soundEnabled, 620, 0.03)
                    }}
                    className="btn-press font-mono-tech cursor-pointer rounded-full px-2.5 py-0.5 text-xs font-bold"
                    style={{
                      backgroundColor: active ? '#d4ff00' : 'rgba(255,255,255,0.08)',
                      color: active ? '#0b0b0b' : '#a1a1aa',
                    }}
                  >
                    {lbl}
                  </button>
                )
              })}
            </div>

            <div
              className="flex items-center justify-center gap-2.5"
              role="radiogroup"
              aria-label={t('annualReport.chapters.poster.swatchGroupLabel', {
                defaultValue: '海报配色主题',
              })}
            >
              {POSTER_SWATCHES.map((item, idx) => {
                const active = idx === posterSwatch
                const swatchName = t(`annualReport.chapters.poster.swatches.${item.id}`, {
                  defaultValue: item.name,
                })
                return (
                  <button
                    key={item.id}
                    type="button"
                    title={swatchName}
                    aria-label={swatchName}
                    aria-checked={active}
                    role="radio"
                    onClick={() => {
                      onPosterSwatchChange(idx)
                      playMicroTick(soundEnabled, 720, 0.03)
                    }}
                    className="btn-press h-7 w-7 cursor-pointer rounded-full"
                    style={{
                      backgroundColor: item.accent === '#0b0b0b' ? '#f6f6f2' : item.accent,
                      border: active ? '3px solid #ffffff' : '2px solid rgba(255,255,255,0.28)',
                      transform: active ? 'scale(1.16)' : 'scale(1)',
                    }}
                  />
                )
              })}
            </div>

            <div className="flex items-center gap-1.5 pt-0.5">
              <button
                type="button"
                disabled={posterBusy}
                onClick={onDownloadPoster}
                className="btn-press flex-1 cursor-pointer rounded-full bg-[#d4ff00] px-3 py-2 text-xs font-black tracking-tight text-[#0b0b0b] disabled:opacity-60"
              >
                {t('annualReport.chapters.poster.downloadPng', {
                  defaultValue: '下载高清海报 PNG',
                })}
              </button>
              {canCopyImage && (
                <button
                  type="button"
                  disabled={posterBusy}
                  onClick={onCopyPoster}
                  className="btn-press cursor-pointer rounded-full border border-white/25 bg-white/5 px-3 py-2 text-xs font-bold text-white disabled:opacity-60"
                >
                  {t('annualReport.chapters.poster.copyImage', { defaultValue: '复制图片' })}
                </button>
              )}
            </div>

            {!canCopyImage && (
              <p className="text-center text-xs text-zinc-400">
                {t('annualReport.chapters.poster.copyUnsupported', {
                  defaultValue: '当前非 HTTPS 安全环境，请直接点击保存 PNG',
                })}
              </p>
            )}

            <div className="flex items-center justify-between pt-0.5 text-xs">
              <button
                type="button"
                onClick={onReplayStory}
                className="btn-press font-mono-tech cursor-pointer text-xs text-zinc-400 hover:text-white"
              >
                {t('annualReport.chapters.poster.replayStory', { defaultValue: '↺ 重播故事' })}
              </button>
              <span
                className="font-mono-tech text-xs text-[#d4ff00] transition-opacity duration-200"
                style={{ opacity: posterToast ? 1 : 0 }}
              >
                {posterToast}
              </span>
            </div>
          </div>
        </div>
      </article>
    </div>
  )
}
