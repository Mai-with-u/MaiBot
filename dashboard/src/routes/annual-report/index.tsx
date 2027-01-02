import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useNavigate, useParams, useRouter } from '@tanstack/react-router'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'

import maimaiAvatar from '@/assets/annual-report/maimai-avatar.webp'
import maimaiStanding from '@/assets/annual-report/maimai-standing.webp'
import { useSelectedBotId } from '@/host/state'
import {
  annualReportMetaQueryOptions,
  annualReportQueryOptions,
  fetchAnnualReport,
  generateAnnualOwnerMessage,
  getPreferredAnnualReportYear,
  type AnnualOwnerMessageResponse,
  type AnnualReportResponse,
} from '@/lib/annual-report-api'
import { resolveApiPath } from '@/lib/api-base'

import { CHIBI_POSE_SRC } from './chibi-constants'
import { ChibiSpeechBubble, type ChibiSpeechBubbleState } from './components/ChibiBuddy'
import { ConfettiBurst } from './components/ConfettiBurst'
import { StorySlides } from './components/StorySlides'
import {
  POSTER_SWATCHES,
  POSTER_VOWS,
  preloadPosterAssets,
  renderPosterBlob,
  renderPosterDataUrl,
  type PosterCopy,
  type PosterImageCache,
} from './poster-renderer'
import { playMicroTick, prefersReducedMotion } from './spring-engine'
import './annual-report.css'

const SLIDE_CHROME_TONE: readonly ('dark' | 'light')[] = [
  'dark',
  'dark',
  'light',
  'dark',
  'light',
  'dark',
  'light',
  'light',
  'light',
  'dark',
]

const SLIDE_FRAME_BG: readonly string[] = [
  '#0b0b0b',
  '#2233ff',
  '#ff4da6',
  '#121212',
  '#f6f6f2',
  '#0b0b0b',
  '#ff5a1f',
  '#d4ff00',
  '#f6f6f2',
  '#0b0b0b',
]

const TOTAL_SLIDES = 10

function getInitialBubbleState(): ChibiSpeechBubbleState {
  return {
    visible: false,
    text: '',
    topPx: 72,
    alignRight: true,
    offsetPx: 16,
  }
}

function formatErrorText(error: unknown): string {
  if (error instanceof Error && error.message.trim()) {
    return error.message
  }
  return String(error || '未知网络错误')
}

export function AnnualReportPage() {
  const { t, i18n } = useTranslation()

  const selectedBotId = useSelectedBotId()
  const params = useParams({ strict: false }) as { year?: string }
  const navigate = useNavigate()
  const router = useRouter()
  const queryClient = useQueryClient()

  const parsedRouteYear = useMemo(() => {
    if (!params.year) return null
    const num = Number(params.year)
    return Number.isInteger(num) && num >= 2020 && num <= 2100 ? num : null
  }, [params.year])

  const [manualYear, setManualYear] = useState<number | null>(null)
  const [privacy, setPrivacy] = useState(false)
  const [stageTheme, setStageTheme] = useState<'dark' | 'light'>('dark')
  const [soundEnabled, setSoundEnabled] = useState(false)

  const [slideIdx, setSlideIdx] = useState(0)
  const [enterToken, setEnterToken] = useState(1)
  const [confettiToken, setConfettiToken] = useState(0)

  const [introVisible, setIntroVisible] = useState(() => !prefersReducedMotion())
  const [introPct, setIntroPct] = useState(0)
  const [introRunToken, setIntroRunToken] = useState(1)

  const [vowIdx, setVowIdx] = useState(1)
  const [posterStyle, setPosterStyle] = useState(0)
  const [posterSwatch, setPosterSwatch] = useState(0)
  const [posterShowArt, setPosterShowArt] = useState(true)
  const [posterToast, setPosterToast] = useState('')
  const [posterBusy, setPosterBusy] = useState(false)
  const [posterAssetsReady, setPosterAssetsReady] = useState(0)
  const [livePosterUrl, setLivePosterUrl] = useState<string | null>(null)
  const [livePosterRendering, setLivePosterRendering] = useState(false)
  const [livePosterError, setLivePosterError] = useState<string | null>(null)
  const [ownerMessage, setOwnerMessage] = useState<AnnualOwnerMessageResponse | null>(null)
  const [ownerMessageLoading, setOwnerMessageLoading] = useState(false)
  const [ownerMessageError, setOwnerMessageError] = useState<string | null>(null)
  const [isRefreshing, setIsRefreshing] = useState(false)
  const [refreshError, setRefreshError] = useState<string | null>(null)

  const [asyncAvatar, setAsyncAvatar] = useState<{ raw: string; resolved: string } | null>(null)
  const [failedAvatarUrl, setFailedAvatarUrl] = useState<string | null>(null)
  const [bubble, setBubble] = useState<ChibiSpeechBubbleState>(getInitialBubbleState)

  const frameRef = useRef<HTMLElement | null>(null)
  const posterImagesRef = useRef<PosterImageCache | null>(null)
  const speechTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const toastTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const stageSwipeXRef = useRef(0)
  const stageSwipeYRef = useRef(0)
  const stageSwipingRef = useRef(false)
  const ownerAbortRef = useRef<AbortController | null>(null)
  const ownerAutoKeyRef = useRef<string | null>(null)

  // 切换 Bot 时重置页面临时交互状态
  const [prevBotId, setPrevBotId] = useState(selectedBotId)
  if (selectedBotId !== prevBotId) {
    setPrevBotId(selectedBotId)
    setSlideIdx(0)
    setEnterToken((n) => n + 1)
    setRefreshError(null)
    setOwnerMessage(null)
    setOwnerMessageError(null)
    setOwnerMessageLoading(false)
    setLivePosterUrl(null)
    setLivePosterError(null)
    setBubble(getInitialBubbleState())
  }

  const metaQuery = useQuery(annualReportMetaQueryOptions(selectedBotId))

  const metaYears = metaQuery.data?.available_years
  const metaDefaultYear = metaQuery.data?.default_year
  const preferredYear = useMemo(() => getPreferredAnnualReportYear(), [])

  const availableYears = useMemo(() => {
    if (metaYears && metaYears.length > 0) return metaYears
    const fallback = parsedRouteYear ?? manualYear ?? preferredYear
    return [fallback]
  }, [metaYears, parsedRouteYear, manualYear, preferredYear])

  const activeYear = useMemo(() => {
    if (parsedRouteYear !== null) return parsedRouteYear
    if (manualYear !== null) return manualYear
    if (metaDefaultYear) return metaDefaultYear
    return availableYears[0] ?? preferredYear
  }, [parsedRouteYear, manualYear, metaDefaultYear, availableYears, preferredYear])

  const shouldEnableReport =
    !metaQuery.isError && (parsedRouteYear !== null || manualYear !== null || Boolean(metaQuery.data))

  const reportQuery = useQuery(
    annualReportQueryOptions(activeYear, {
      includeLocal: false,
      botId: selectedBotId,
      enabled: shouldEnableReport,
    })
  )

  const report: AnnualReportResponse | undefined = reportQuery.data

  const rawAvatar = report?.bot_avatar_url ?? metaQuery.data?.bot_profile.avatar_url ?? null
  const resolvedAvatarUrl = !rawAvatar
    ? null
    : rawAvatar.startsWith('/api/')
      ? asyncAvatar?.raw === rawAvatar
        ? asyncAvatar.resolved
        : null
      : rawAvatar
  const avatarLoadFailed = Boolean(rawAvatar && failedAvatarUrl === (resolvedAvatarUrl ?? rawAvatar))

  // 解析头像地址并预加载海报图片资源
  useEffect(() => {
    let cancelled = false

    const resolveAndPreload = async () => {
      if (rawAvatar && rawAvatar.startsWith('/api/')) {
        try {
          const resolved = await resolveApiPath(rawAvatar)
          if (!cancelled) setAsyncAvatar({ raw: rawAvatar, resolved })
        } catch {
          if (!cancelled) setFailedAvatarUrl(rawAvatar)
        }
      }

      if (report) {
        const cached = await preloadPosterAssets(report.bot_avatar_url)
        if (!cancelled) {
          posterImagesRef.current = cached
          setPosterAssetsReady((n) => n + 1)
        }
      }
    }

    void resolveAndPreload()
    return () => {
      cancelled = true
    }
  }, [report, rawAvatar])

  // 同步页面标题并在离开独立页时恢复
  useEffect(() => {
    const previousTitle = document.title
    document.title = `${activeYear} ${t('sidebar.menu.annualReport', { defaultValue: '年度总结' })} - MaiBot`
    return () => {
      document.title = previousTitle
    }
  }, [activeYear, t])

  // 清理定时器与在途寄语生成请求
  useEffect(() => {
    return () => {
      if (speechTimerRef.current) clearTimeout(speechTimerRef.current)
      if (toastTimerRef.current) clearTimeout(toastTimerRef.current)
      ownerAbortRef.current?.abort()
    }
  }, [])

  const isDataLoading = metaQuery.isPending || reportQuery.isPending || isRefreshing
  const activeError =
    refreshError ||
    (metaQuery.isError ? formatErrorText(metaQuery.error) : null) ||
    (reportQuery.isError ? formatErrorText(reportQuery.error) : null)

  const showIntroOverlay =
    introVisible && !prefersReducedMotion() && !activeError && report?.tier !== 'empty'

  // Matrix Preloader 进度动画：数据未就绪时在 92% 等待，就绪后冲刺到 100% 自动落幕
  useEffect(() => {
    if (!showIntroOverlay) return

    let finishTimeout: ReturnType<typeof setTimeout> | null = null
    const timer = setInterval(() => {
      setIntroPct((prev) => {
        if (isDataLoading) {
          return Math.min(92, prev + 4)
        }
        const next = Math.min(100, prev + 6)
        if (next >= 100) {
          clearInterval(timer)
          finishTimeout = setTimeout(() => {
            setIntroVisible(false)
            setEnterToken((n) => n + 1)
          }, 260)
        }
        return next
      })
    }, 42)

    return () => {
      clearInterval(timer)
      if (finishTimeout) clearTimeout(finishTimeout)
    }
  }, [showIntroOverlay, introRunToken, isDataLoading])

  const hideSpeech = useCallback(() => {
    setBubble((prev) => (prev.visible ? { ...prev, visible: false } : prev))
  }, [])

  const showToast = useCallback((msg: string) => {
    setPosterToast(msg)
    if (toastTimerRef.current) clearTimeout(toastTimerRef.current)
    toastTimerRef.current = setTimeout(() => {
      setPosterToast('')
    }, 2400)
  }, [])

  const activateSlide = useCallback(
    (nextIdx: number) => {
      const clamped = Math.max(0, Math.min(TOTAL_SLIDES - 1, nextIdx))
      hideSpeech()
      setSlideIdx(clamped)
      setEnterToken((n) => n + 1)
      if (clamped === 9) {
        setConfettiToken((n) => n + 1)
      }
    },
    [hideSpeech]
  )

  // 键盘左右键与空格切章
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (showIntroOverlay || !report || report.tier === 'empty') return
      const target = e.target
      if (
        target instanceof HTMLElement &&
        (target.tagName === 'INPUT' ||
          target.tagName === 'SELECT' ||
          target.tagName === 'TEXTAREA')
      ) {
        return
      }
      if (e.key === 'ArrowRight' || (e.key === ' ' && target === document.body)) {
        if (e.key === ' ') e.preventDefault()
        playMicroTick(soundEnabled, 620, 0.03)
        activateSlide(Math.min(TOTAL_SLIDES - 1, slideIdx + 1))
      } else if (e.key === 'ArrowLeft') {
        playMicroTick(soundEnabled, 500, 0.03)
        activateSlide(Math.max(0, slideIdx - 1))
      }
    }

    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [activateSlide, report, showIntroOverlay, slideIdx, soundEnabled])

  const handlePokeChibi = useCallback(
    (anchorEl: HTMLButtonElement, text: string) => {
      if (!frameRef.current) return
      const fRect = frameRef.current.getBoundingClientRect()
      const aRect = anchorEl.getBoundingClientRect()
      const topPx = Math.max(66, Math.min(fRect.height - 96, aRect.top - fRect.top - 10))
      const alignRight = aRect.left - fRect.left > fRect.width * 0.45
      const offsetPx = alignRight
        ? Math.max(14, fRect.right - aRect.left + 8)
        : Math.max(14, aRect.right - fRect.left + 8)

      setBubble({ visible: true, text, topPx, alignRight, offsetPx })
      if (speechTimerRef.current) clearTimeout(speechTimerRef.current)
      speechTimerRef.current = setTimeout(() => {
        setBubble((prev) => ({ ...prev, visible: false }))
      }, 2300)
    },
    []
  )

  const handleBack = () => {
    playMicroTick(soundEnabled, 520, 0.03)
    if (router.history.length > 1) {
      router.history.back()
    } else {
      void navigate({ to: '/' })
    }
  }

  const handleYearChange = (nextYear: number) => {
    if (nextYear === activeYear) return
    playMicroTick(soundEnabled, 600, 0.03)
    ownerAbortRef.current?.abort()
    ownerAutoKeyRef.current = null
    setManualYear(nextYear)
    setRefreshError(null)
    setOwnerMessage(null)
    setOwnerMessageError(null)
    setOwnerMessageLoading(false)
    setLivePosterUrl(null)
    setLivePosterError(null)
    setSlideIdx(0)
    if (!prefersReducedMotion()) {
      setIntroPct(0)
      setIntroVisible(true)
      setIntroRunToken((n) => n + 1)
    }
    try {
      void navigate({ to: '/annual-report/$year', params: { year: String(nextYear) }, replace: true })
    } catch {
      // 在未挂载路由树的隔离单元测试中退回到本地年份状态
    }
  }

  const handleRefresh = async () => {
    if (isRefreshing) return
    playMicroTick(soundEnabled, 660, 0.04)
    setIsRefreshing(true)
    setRefreshError(null)
    try {
      const fresh = await fetchAnnualReport(activeYear, { includeLocal: false, refresh: true })
      const opts = annualReportQueryOptions(activeYear, {
        includeLocal: false,
        botId: selectedBotId,
      })
      queryClient.setQueryData(opts.queryKey, fresh)
      await queryClient.invalidateQueries({
        queryKey: annualReportMetaQueryOptions(selectedBotId).queryKey,
      })
      setEnterToken((n) => n + 1)
    } catch (err) {
      setRefreshError(formatErrorText(err))
    } finally {
      setIsRefreshing(false)
    }
  }

  const handleRetry = () => {
    setRefreshError(null)
    if (metaQuery.isError) {
      void metaQuery.refetch()
    }
    void reportQuery.refetch()
  }

  const localizedVowText = useMemo(() => {
    const fallback = POSTER_VOWS[vowIdx] ?? POSTER_VOWS[0]
    return t(`annualReport.chapters.letter.vows.${vowIdx}`, { defaultValue: fallback })
  }, [t, vowIdx])

  const posterCopy = useMemo<PosterCopy | undefined>(() => {
    if (!report) return undefined
    return {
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
      privacyProtected: 'PRIVACY PROTECTED',
      localArchive: report.from_cache
        ? t('annualReport.meta.fromCache', { defaultValue: '缓存档案' })
        : t('annualReport.meta.liveCalculated', { defaultValue: '实时统计' }),
      vowLine: t('annualReport.chapters.poster.vowPrefix', {
        defaultValue: '{{nextYear}} 约定 · {{vow}}',
        nextYear: report.year + 1,
        vow: localizedVowText,
      }),
      letterSalutation: t('annualReport.chapters.letter.salutation', {
        defaultValue: 'TO: 我的 {{year}} 伙伴',
        year: report.year,
      }),
      soulCertLabel: t('annualReport.chapters.persona.certified', {
        defaultValue: 'PASSED · {{year}} CERTIFIED',
        year: report.year,
      }),
      highlightsLabels: [
        t('annualReport.chapters.overview.kicker', { defaultValue: '01 · 全年对话总量' }).replace(
          /^\d+\s*·\s*/,
          ''
        ),
        t('annualReport.chapters.streak.kicker', { defaultValue: '02 · 默契不断线' }).replace(
          /^\d+\s*·\s*/,
          ''
        ),
        t('annualReport.chapters.rhythm.kicker', { defaultValue: '03 · 昼夜节律' }).replace(
          /^\d+\s*·\s*/,
          ''
        ),
        t('annualReport.chapters.social.socialMapTag', { defaultValue: '年度社交版图' }),
        t('annualReport.chapters.memory.tabMemory', { defaultValue: '记忆瞬间' }),
        t('annualReport.chapters.compute.billBadge', { defaultValue: 'COMPUTE' }),
      ],
    }
  }, [report, t, localizedVowText])

  const buildPosterOptions = useCallback(() => {
    if (!report) return null
    return {
      report,
      styleIndex: posterStyle,
      swatchIndex: posterSwatch,
      privacy,
      showArt: posterShowArt,
      vowText: localizedVowText,
      letterMode: 'warm' as const,
      customLetter: ownerMessage?.content ?? null,
      images: posterImagesRef.current ?? undefined,
      copy: posterCopy,
    }
  }, [
    report,
    posterStyle,
    posterSwatch,
    privacy,
    posterShowArt,
    localizedVowText,
    ownerMessage,
    posterCopy,
  ])

  const requestLocale = i18n?.language ?? 'zh-CN'

  const handleGenerateOwnerMessage = useCallback(
    async (vowOverride?: string | null) => {
      ownerAbortRef.current?.abort()
      const controller = new AbortController()
      ownerAbortRef.current = controller
      const scopeKey = `${selectedBotId ?? 'standalone'}:${activeYear}`
      ownerAutoKeyRef.current = scopeKey
      const vowToSend = vowOverride === null ? undefined : (vowOverride ?? localizedVowText)
      setOwnerMessageLoading(true)
      setOwnerMessageError(null)
      try {
        const res = await generateAnnualOwnerMessage(activeYear, {
          locale: requestLocale,
          vow: vowToSend,
          signal: controller.signal,
        })
        if (controller.signal.aborted) return
        setOwnerMessage(res)
      } catch (err) {
        if (controller.signal.aborted) return
        setOwnerMessageError(formatErrorText(err))
      } finally {
        if (!controller.signal.aborted) {
          setOwnerMessageLoading(false)
        }
      }
    },
    [activeYear, localizedVowText, requestLocale, selectedBotId]
  )

  // 点进年度总结后即在后台结合 Bot 人格、年度档案与记忆系统预生成寄语，减少进入第 9 章时的等待时间
  useEffect(() => {
    const scopeKey = `${selectedBotId ?? 'standalone'}:${activeYear}`
    if (
      !report ||
      report.tier === 'empty' ||
      ownerMessage !== null ||
      ownerMessageLoading ||
      ownerAutoKeyRef.current === scopeKey
    ) {
      return
    }
    const timer = setTimeout(() => {
      void handleGenerateOwnerMessage(null)
    }, 0)
    return () => clearTimeout(timer)
  }, [activeYear, handleGenerateOwnerMessage, ownerMessage, ownerMessageLoading, report, selectedBotId])

  // 在第 9 / 10 章实时绘制完整 1080×1920 高清海报直接展示，消除缩略图与弹窗二次跳转
  useEffect(() => {
    if ((slideIdx !== 8 && slideIdx !== 9) || !report || report.tier === 'empty') {
      return
    }
    const opts = buildPosterOptions()
    if (!opts) return
    let cancelled = false
    const timer = setTimeout(() => {
      if (cancelled) return
      setLivePosterRendering(true)
      setLivePosterError(null)
      void renderPosterDataUrl(opts)
        .then((dataUrl) => {
          if (!cancelled) {
            setLivePosterUrl(dataUrl)
          }
        })
        .catch((err) => {
          if (!cancelled) {
            setLivePosterError(formatErrorText(err))
          }
        })
        .finally(() => {
          if (!cancelled) {
            setLivePosterRendering(false)
          }
        })
    }, 0)
    return () => {
      cancelled = true
      clearTimeout(timer)
    }
  }, [buildPosterOptions, posterAssetsReady, report, slideIdx])

  const triggerPngDownload = useCallback(
    (dataUrl: string) => {
      if (!report) return
      const sw = POSTER_SWATCHES[posterSwatch] ?? POSTER_SWATCHES[0]
      const link = document.createElement('a')
      link.download = `maibot-${report.year}-${sw.id}.png`
      link.href = dataUrl
      document.body.appendChild(link)
      link.click()
      document.body.removeChild(link)
    },
    [report, posterSwatch]
  )

  const handleDownloadPoster = async () => {
    const opts = buildPosterOptions()
    if (!opts || posterBusy) return
    playMicroTick(soundEnabled, 820, 0.05)
    setPosterBusy(true)
    try {
      const dataUrl = await renderPosterDataUrl(opts)
      triggerPngDownload(dataUrl)
      showToast(
        t('annualReport.chapters.poster.generatedToast', { defaultValue: '已生成 1080×1920 PNG' })
      )
    } catch (err) {
      showToast(
        `${t('annualReport.chapters.poster.copyFailed', { defaultValue: '复制失败，请改为保存 PNG' })} (${formatErrorText(err)})`
      )
    } finally {
      setPosterBusy(false)
    }
  }

  const handleCopyPoster = () => {
    const opts = buildPosterOptions()
    if (!opts || posterBusy) return
    if (
      typeof window === 'undefined' ||
      !window.isSecureContext ||
      !navigator.clipboard?.write ||
      typeof ClipboardItem === 'undefined'
    ) {
      showToast(
        t('annualReport.chapters.poster.copyUnsupported', {
          defaultValue: '当前非 HTTPS 安全环境，请直接点击保存 PNG',
        })
      )
      return
    }
    playMicroTick(soundEnabled, 780, 0.04)
    const blobPromise = renderPosterBlob(opts)
    try {
      const item = new ClipboardItem({ 'image/png': blobPromise })
      void navigator.clipboard
        .write([item])
        .then(() => {
          showToast(
            t('annualReport.chapters.poster.copiedToast', { defaultValue: '海报已复制到剪贴板' })
          )
        })
        .catch(() => {
          showToast(
            t('annualReport.chapters.poster.copyFailed', {
              defaultValue: '复制失败，请改为保存 PNG',
            })
          )
        })
    } catch {
      showToast(
        t('annualReport.chapters.poster.copyFailed', {
          defaultValue: '复制失败，请改为保存 PNG',
        })
      )
    }
  }

  const chromeTone = SLIDE_CHROME_TONE[slideIdx] ?? 'dark'
  const frameBg =
    activeError || !report || report.tier === 'empty'
      ? '#0b0b0b'
      : (SLIDE_FRAME_BG[slideIdx] ?? '#0b0b0b')
  const effectiveChromeTone =
    activeError || !report || report.tier === 'empty' ? 'dark' : chromeTone

  const displayBotName =
    report?.bot_name ?? metaQuery.data?.bot_profile.nickname ?? '麦麦'
  const topAvatarSrc = avatarLoadFailed || !resolvedAvatarUrl ? maimaiAvatar : resolvedAvatarUrl

  const introStatusMessages = useMemo(
    () => [
      t('annualReport.intro.messages.0', {
        defaultValue: '整理 {{year}} 年的每一句认真回复',
        year: activeYear,
      }),
      t('annualReport.intro.messages.1', {
        defaultValue: '清点群聊默契与凌晨陪伴时刻',
      }),
      t('annualReport.intro.messages.2', {
        defaultValue: '翻出最爱用的表情包与群黑话',
      }),
      t('annualReport.intro.messages.3', {
        defaultValue: '装订属于你的麦麦年度档案',
      }),
    ],
    [activeYear, t]
  )

  return (
    <div
      className="wrapped-root flex min-h-dvh w-full flex-col items-center justify-between px-3 py-2 select-none sm:px-6 sm:py-3"
      data-stage={stageTheme}
      data-chibi="on"
    >
      {/* Top Darkroom Control Bar */}
      <header
        className="flex w-full max-w-[1200px] shrink-0 flex-wrap items-center justify-between gap-2 border-b pb-2"
        style={{ borderColor: 'var(--stage-border)' }}
      >
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={handleBack}
            className="btn-press inline-flex cursor-pointer items-center gap-1 rounded-full border px-3 py-1.5 text-xs font-bold"
            style={{
              borderColor: 'var(--stage-border)',
              backgroundColor: 'var(--stage-pill-bg)',
              color: 'var(--stage-ink)',
            }}
          >
            ← {t('annualReport.meta.back', { defaultValue: '返回' })}
          </button>

          <label
            className="inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-xs font-bold"
            style={{
              borderColor: 'var(--stage-border)',
              backgroundColor: 'var(--stage-pill-bg)',
              color: 'var(--stage-ink)',
            }}
          >
            <span className="font-mono-tech text-xs" style={{ color: 'var(--stage-muted)' }}>
              {t('annualReport.meta.yearSelect', { defaultValue: '选择年份' })}
            </span>
            <select
              aria-label={t('annualReport.meta.yearSelect', { defaultValue: '选择年份' })}
              value={activeYear}
              onChange={(e) => handleYearChange(Number(e.target.value))}
              className="font-mono-tech cursor-pointer bg-transparent text-xs font-black focus:outline-none"
              style={{ color: 'var(--stage-ink)' }}
            >
              {availableYears.map((yr) => (
                <option key={yr} value={yr} className="bg-[#141414] text-white">
                  {t('annualReport.meta.yearOption', { defaultValue: '{{year}} 年', year: yr })}
                </option>
              ))}
            </select>
          </label>
        </div>

        <div className="flex flex-wrap items-center gap-1.5">
          <button
            type="button"
            disabled={isRefreshing}
            onClick={() => void handleRefresh()}
            className="btn-press cursor-pointer rounded-full border px-3 py-1.5 text-xs font-semibold disabled:opacity-60"
            style={{
              borderColor: 'var(--stage-border)',
              backgroundColor: 'var(--stage-pill-bg)',
              color: 'var(--stage-ink)',
            }}
          >
            {isRefreshing
              ? t('annualReport.meta.refreshing', { defaultValue: '刷新中…' })
              : t('annualReport.meta.refresh', { defaultValue: '刷新数据' })}
          </button>

          <button
            type="button"
            aria-label={`${t('annualReport.meta.stageDark', { defaultValue: '暗房' })} / ${t('annualReport.meta.stageLight', { defaultValue: '亮底' })}`}
            onClick={() => {
              setStageTheme((prev) => (prev === 'dark' ? 'light' : 'dark'))
              playMicroTick(soundEnabled, 620, 0.03)
            }}
            className="btn-press inline-flex cursor-pointer items-center gap-1.5 rounded-full border px-3 py-1.5 text-xs font-semibold"
            style={{
              borderColor: 'var(--stage-border)',
              backgroundColor: 'var(--stage-pill-bg)',
              color: 'var(--stage-ink)',
            }}
          >
            {stageTheme === 'dark' ? (
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
                <path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z" />
              </svg>
            ) : (
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
                <circle cx="12" cy="12" r="5" />
                <path d="M12 1v2M12 21v2M4.22 4.22l1.42 1.42M18.36 18.36l1.42 1.42M1 12h2M21 12h2M4.22 19.78l1.42-1.42M18.36 5.64l1.42-1.42" />
              </svg>
            )}
            <span>
              {stageTheme === 'dark'
                ? t('annualReport.meta.stageDark', { defaultValue: '暗房' })
                : t('annualReport.meta.stageLight', { defaultValue: '亮底' })}
            </span>
          </button>
        </div>
      </header>

      {/* Center 9:16 Theater Stage + Flanking Nav Buttons */}
      <main className="relative flex min-h-0 w-full flex-1 items-center justify-center gap-3 py-1.5 sm:gap-6 sm:py-2 lg:gap-10">
        <button
          type="button"
          aria-label={t('annualReport.meta.prevSlide', { defaultValue: '上一章' })}
          disabled={!report || report.tier === 'empty' || showIntroOverlay}
          onClick={() => {
            playMicroTick(soundEnabled, 500, 0.03)
            activateSlide(slideIdx - 1)
          }}
          className="btn-press hidden h-11 w-11 shrink-0 cursor-pointer items-center justify-center rounded-full border disabled:opacity-35 sm:inline-flex lg:h-13 lg:w-13"
          style={{
            borderColor: 'var(--stage-border)',
            backgroundColor: 'var(--stage-pill-bg)',
            color: 'var(--stage-ink)',
          }}
        >
          <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
            <path d="M15 18l-6-6 6-6" />
          </svg>
        </button>

        {/* 9:16 Story Frame */}
        <section
          ref={frameRef}
          className="story-frame"
          style={{ backgroundColor: frameBg }}
          aria-label={`${displayBotName} ${t('annualReport.title', { defaultValue: '{{year}} 年度总结', year: activeYear })}`}
          onPointerDown={(e) => {
            if (!report || report.tier === 'empty' || showIntroOverlay) return
            const target = e.target
            if (
              target instanceof HTMLElement &&
              target.closest('.deck-stage, [role="slider"], [data-poster-carousel], button')
            ) {
              return
            }
            stageSwipingRef.current = true
            stageSwipeXRef.current = e.clientX
            stageSwipeYRef.current = e.clientY
          }}
          onPointerUp={(e) => {
            if (!stageSwipingRef.current) return
            stageSwipingRef.current = false
            const dx = e.clientX - stageSwipeXRef.current
            const dy = e.clientY - stageSwipeYRef.current
            if (Math.abs(dx) <= Math.abs(dy) * 1.2) return
            if (dx < -55 && slideIdx < TOTAL_SLIDES - 1) {
              playMicroTick(soundEnabled, 620, 0.03)
              activateSlide(slideIdx + 1)
            } else if (dx > 55 && slideIdx > 0) {
              playMicroTick(soundEnabled, 500, 0.03)
              activateSlide(slideIdx - 1)
            }
          }}
          onPointerCancel={() => {
            stageSwipingRef.current = false
          }}
        >
          <ConfettiBurst triggerKey={confettiToken} frameRef={frameRef} />
          <ChibiSpeechBubble bubble={bubble} showChibi />

          {/* Fixed Top Chrome Inside Card */}
          <div
            className="story-chrome relative z-30 flex flex-col gap-2 px-4 pt-3.5 pb-1.5"
            style={{ color: effectiveChromeTone === 'light' ? '#0b0b0b' : '#ffffff' }}
          >
            {report && report.tier !== 'empty' && !activeError && (
              <div
                className="grid grid-cols-10 gap-1"
                role="tablist"
                aria-label={t('annualReport.meta.chapterProgress', {
                  defaultValue: '年度总结章节进度',
                })}
              >
                {Array.from({ length: TOTAL_SLIDES }, (_, idx) => (
                  <button
                    key={idx}
                    type="button"
                    role="tab"
                    aria-selected={idx === slideIdx}
                    aria-label={t('annualReport.meta.jumpToChapter', {
                      defaultValue: '跳转到第 {{index}} 章',
                      index: idx + 1,
                    })}
                    onClick={() => {
                      playMicroTick(soundEnabled, 560, 0.03)
                      activateSlide(idx)
                    }}
                    className="h-1.5 cursor-pointer rounded-full transition-opacity duration-200 focus:outline-none"
                    style={{
                      backgroundColor: effectiveChromeTone === 'light' ? '#0b0b0b' : '#ffffff',
                      opacity: idx <= slideIdx ? 1 : 0.25,
                    }}
                  />
                ))}
              </div>
            )}

            <div className="flex items-center justify-between gap-2">
              <div className="flex min-w-0 items-center gap-2">
                <img
                  src={topAvatarSrc}
                  alt={displayBotName}
                  onError={() => setFailedAvatarUrl(resolvedAvatarUrl ?? rawAvatar)}
                  className="h-6 w-6 shrink-0 rounded-full border border-[#0b0b0b] bg-[#d4ff00] object-cover"
                />
                <span className="font-mono-tech truncate text-xs font-bold tracking-wider uppercase">
                  {t('annualReport.subtitle', {
                    defaultValue: 'MAIBOT · {{year}}',
                    year: activeYear,
                  })}
                </span>
                <span className="shrink-0 rounded-full bg-white/15 px-2 py-0.5 text-xs font-bold">
                  {displayBotName}
                </span>
              </div>

              <div className="flex shrink-0 items-center gap-1.5">
                <button
                  type="button"
                  onClick={() => {
                    const next = !soundEnabled
                    setSoundEnabled(next)
                    if (next) playMicroTick(true, 880, 0.05)
                  }}
                  className="btn-press font-mono-tech cursor-pointer rounded-full border border-current/30 px-2.5 py-1 text-xs font-semibold"
                >
                  {soundEnabled
                    ? t('annualReport.meta.soundOn', { defaultValue: '音效 ON' })
                    : t('annualReport.meta.soundOff', { defaultValue: '音效 OFF' })}
                </button>
                {report && report.tier !== 'empty' && !activeError && (
                  <button
                    type="button"
                    onClick={() => {
                      playMicroTick(soundEnabled, 620, 0.03)
                      activateSlide((slideIdx + 1) % TOTAL_SLIDES)
                    }}
                    className="btn-press font-mono-tech cursor-pointer rounded-full bg-[#d4ff00] px-2.5 py-1 text-xs font-bold text-[#0b0b0b] sm:hidden"
                  >
                    {t('annualReport.meta.mobileNext', { defaultValue: '下一章' })} →
                  </button>
                )}
              </div>
            </div>
          </div>

          {/* Matrix Preloader Overlay */}
          {showIntroOverlay && (
            <div className="theme-obsidian absolute inset-0 z-40 flex flex-col justify-between p-6">
              <div className="flex items-center justify-between">
                <span className="font-mono-tech text-xs font-bold tracking-widest text-[#d4ff00] uppercase">
                  {t('annualReport.intro.brand', { defaultValue: 'MAIBOT WRAPPED' })}
                </span>
                <span className="font-mono-tech text-xs text-zinc-400">
                  {t('annualReport.intro.archive', {
                    defaultValue: '{{year}} ARCHIVE',
                    year: activeYear,
                  })}
                </span>
              </div>

              <div className="my-auto flex flex-col items-center gap-4">
                <div className="chibi-zone">
                  <img
                    src={introPct >= 88 ? CHIBI_POSE_SRC.wave : CHIBI_POSE_SRC.compute}
                    alt={t('annualReport.meta.chibiToggle', { defaultValue: 'Q版小人' })}
                    className="chibi-sticker chibi-sticker-idle h-[92px] w-[92px]"
                  />
                </div>

                <div className="relative">
                  <div className="grid grid-cols-10 gap-1.5 p-2">
                    {Array.from({ length: 60 }, (_, idx) => {
                      const litCount = Math.floor((introPct / 100) * 60)
                      const lit = idx < litCount
                      const hot = lit && (idx * 7 + Math.floor(introPct / 8)) % 5 === 0
                      return (
                        <div
                          key={idx}
                          className="matrix-cell h-4 w-4"
                          style={{
                            backgroundColor: hot
                              ? '#d4ff00'
                              : lit
                                ? '#22c55e'
                                : 'rgba(39, 39, 42, 0.8)',
                            transform: hot ? 'scale(1.08)' : 'scale(1)',
                          }}
                        />
                      )
                    })}
                  </div>
                  <div className="sticker-hard absolute -top-4 -right-3 rotate-6 bg-[#d4ff00] px-3.5 py-1.5 text-lg font-black tracking-tight text-[#0b0b0b]">
                    {activeYear}
                  </div>
                </div>

                <div className="space-y-1.5 text-center">
                  <p className="font-mono-tech text-xs tracking-widest text-[#d4ff00] uppercase">
                    {t('annualReport.intro.progress', {
                      defaultValue: '正在翻阅 {{year}} · {{pct}}%',
                      year: activeYear,
                      pct: introPct,
                    })}
                  </p>
                  <p className="text-sm font-medium text-zinc-200">
                    {introStatusMessages[Math.min(3, Math.floor(introPct / 26))]}
                  </p>
                </div>
              </div>

              <div className="flex items-center justify-between gap-3">
                <span className="font-mono-tech text-xs text-zinc-400">
                  {isDataLoading
                    ? t('annualReport.states.loading', {
                        defaultValue: '正在整理 {{year}} 年的陪伴档案…',
                        year: activeYear,
                      })
                    : t('annualReport.intro.hint', { defaultValue: '点击或等待自动进入' })}
                </span>
                <button
                  type="button"
                  disabled={isDataLoading}
                  onClick={() => {
                    playMicroTick(soundEnabled, 720, 0.04)
                    setIntroVisible(false)
                    setEnterToken((n) => n + 1)
                  }}
                  className="btn-press cursor-pointer rounded-full bg-[#d4ff00] px-4 py-2 text-xs font-black tracking-tight text-[#0b0b0b] disabled:opacity-50"
                >
                  {t('annualReport.intro.skip', { defaultValue: '立即开启' })} →
                </button>
              </div>
            </div>
          )}

          {/* Error State */}
          {activeError && (
            <div className="theme-obsidian relative z-20 flex flex-1 flex-col items-center justify-center gap-4 p-6 text-center">
              <div className="sticker-hard bg-[#ff5a1f] px-3 py-1 font-mono-tech text-xs font-black text-[#0b0b0b]">
                ARCHIVE ERROR
              </div>
              <h2 className="text-2xl font-black text-white">
                {t('annualReport.states.errorTitle', { defaultValue: '年度总结加载失败' })}
              </h2>
              <p className="max-w-[300px] rounded-2xl border border-white/15 bg-[#151515] p-3.5 text-xs leading-relaxed text-zinc-300">
                {activeError}
              </p>
              <div className="flex items-center gap-3">
                <button
                  type="button"
                  onClick={handleRetry}
                  className="btn-press cursor-pointer rounded-full bg-[#d4ff00] px-5 py-2.5 text-xs font-black text-[#0b0b0b]"
                >
                  {t('annualReport.states.errorRetry', { defaultValue: '重试' })}
                </button>
                <button
                  type="button"
                  onClick={handleBack}
                  className="btn-press cursor-pointer rounded-full border border-white/25 bg-white/5 px-4 py-2.5 text-xs font-bold text-white"
                >
                  {t('annualReport.meta.back', { defaultValue: '返回' })}
                </button>
              </div>
            </div>
          )}

          {/* Empty State (tier === 'empty') */}
          {!activeError && report && report.tier === 'empty' && (
            <div className="theme-obsidian relative z-20 flex flex-1 flex-col justify-between p-6">
              <div className="space-y-2">
                <span className="font-mono-tech text-xs font-bold tracking-widest text-[#d4ff00] uppercase">
                  {report.year} · EMPTY ARCHIVE
                </span>
                <h2 className="text-3xl font-black tracking-tight text-white">
                  {t('annualReport.states.emptyTitle', {
                    defaultValue: '{{year}} 尚未启程',
                    year: report.year,
                  })}
                </h2>
                <p className="text-sm leading-relaxed text-zinc-300">
                  {t('annualReport.states.emptyDesc', {
                    defaultValue:
                      '这一年还没有留下真实聊天足迹，可以先和麦麦打个招呼，或切换其他年份看看。',
                  })}
                </p>
              </div>

              <div className="my-auto flex flex-col items-center gap-4">
                <img
                  src={CHIBI_POSE_SRC.wave}
                  alt={displayBotName}
                  className="chibi-sticker chibi-sticker-idle h-[112px] w-[112px]"
                />
              </div>

              <div className="space-y-2.5">
                {availableYears.length > 1 && (
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="font-mono-tech text-xs text-zinc-400">
                      {t('annualReport.meta.yearSelect', { defaultValue: '选择年份' })}：
                    </span>
                    {availableYears.map((yr) => (
                      <button
                        key={yr}
                        type="button"
                        onClick={() => handleYearChange(yr)}
                        className={`btn-press font-mono-tech cursor-pointer rounded-full px-3 py-1 text-xs font-bold ${
                          yr === activeYear
                            ? 'bg-[#d4ff00] text-[#0b0b0b]'
                            : 'border border-white/20 bg-white/5 text-white'
                        }`}
                      >
                        {yr}
                      </button>
                    ))}
                  </div>
                )}

                <div className="flex items-center gap-2">
                  <button
                    type="button"
                    onClick={() => void navigate({ to: '/chat' })}
                    className="btn-press flex-1 cursor-pointer rounded-full bg-[#d4ff00] px-4 py-2.5 text-xs font-black text-[#0b0b0b]"
                  >
                    {t('annualReport.states.emptyGoChat', { defaultValue: '去本地聊天室聊聊' })} →
                  </button>
                  <button
                    type="button"
                    onClick={handleBack}
                    className="btn-press cursor-pointer rounded-full border border-white/20 bg-white/5 px-4 py-2.5 text-xs font-bold text-white"
                  >
                    {t('annualReport.meta.back', { defaultValue: '返回' })}
                  </button>
                </div>
              </div>
            </div>
          )}

          {/* 10 Interactive Story Chapters */}
          {!activeError && report && report.tier !== 'empty' && (
            <StorySlides
              report={report}
              slideIdx={slideIdx}
              privacy={privacy}
              onPrivacyChange={setPrivacy}
              showChibi
              soundEnabled={soundEnabled}
              enterToken={enterToken}
              vowIdx={vowIdx}
              posterStyle={posterStyle}
              posterSwatch={posterSwatch}
              posterShowArt={posterShowArt}
              ownerMessage={ownerMessage}
              ownerMessageLoading={ownerMessageLoading}
              ownerMessageError={ownerMessageError}
              onRegenerateOwnerMessage={() => void handleGenerateOwnerMessage()}
              livePosterUrl={livePosterUrl}
              livePosterRendering={livePosterRendering}
              livePosterError={livePosterError}
              onVowChange={setVowIdx}
              onPosterStyleChange={setPosterStyle}
              onPosterSwatchChange={setPosterSwatch}
              onPosterShowArtChange={setPosterShowArt}
              onGoToSlide={activateSlide}
              onReplayStory={() => {
                playMicroTick(soundEnabled, 600, 0.04)
                activateSlide(0)
              }}
              onDownloadPoster={() => void handleDownloadPoster()}
              onCopyPoster={handleCopyPoster}
              posterToast={posterToast}
              posterBusy={posterBusy}
              onPokeChibi={handlePokeChibi}
            />
          )}

          {/* Loading Fallback (when reduced-motion skips intro overlay) */}
          {!showIntroOverlay && !activeError && !report && (
            <div className="theme-obsidian relative z-20 flex flex-1 flex-col items-center justify-center gap-3 p-6 text-center">
              <img
                src={maimaiStanding}
                alt={displayBotName}
                className="h-28 w-auto object-contain opacity-90"
              />
              <p className="font-mono-tech text-xs font-bold text-[#d4ff00]">
                {t('annualReport.states.loading', {
                  defaultValue: '正在整理 {{year}} 年的陪伴档案…',
                  year: activeYear,
                })}
              </p>
            </div>
          )}
        </section>

        <button
          type="button"
          aria-label={t('annualReport.meta.nextSlide', { defaultValue: '下一章' })}
          disabled={!report || report.tier === 'empty' || showIntroOverlay}
          onClick={() => {
            playMicroTick(soundEnabled, 620, 0.03)
            activateSlide((slideIdx + 1) % TOTAL_SLIDES)
          }}
          className="btn-press hidden h-11 w-11 shrink-0 cursor-pointer items-center justify-center rounded-full border disabled:opacity-35 sm:inline-flex lg:h-13 lg:w-13"
          style={{
            borderColor: 'var(--stage-border)',
            backgroundColor: 'var(--stage-pill-bg)',
            color: 'var(--stage-ink)',
          }}
        >
          <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
            <path d="M9 18l6-6-6-6" />
          </svg>
        </button>
      </main>

      {/* Footer Gesture Hint */}
      <footer
        className="flex w-full max-w-[1200px] shrink-0 items-center justify-between pt-1 text-xs"
        style={{ color: 'var(--stage-muted)' }}
      >
        <span className="font-mono-tech hidden sm:inline">
          {t('annualReport.meta.footerHint', {
            defaultValue: '← → 切章 · 戳戳麦麦小人互动',
          })}
        </span>
        <div className="flex w-full items-center justify-between gap-3 sm:w-auto sm:justify-end">
          <button
            type="button"
            aria-label={t('annualReport.meta.prevSlide', { defaultValue: '上一章' })}
            disabled={!report || report.tier === 'empty' || showIntroOverlay}
            onClick={() => {
              playMicroTick(soundEnabled, 500, 0.03)
              activateSlide((slideIdx - 1 + TOTAL_SLIDES) % TOTAL_SLIDES)
            }}
            className="btn-press font-mono-tech inline-flex cursor-pointer items-center gap-1 rounded-full border px-2.5 py-0.5 text-xs font-semibold disabled:opacity-35 sm:hidden"
            style={{
              borderColor: 'var(--stage-border)',
              backgroundColor: 'var(--stage-pill-bg)',
              color: 'var(--stage-ink)',
            }}
          >
            ← {t('annualReport.meta.prevSlide', { defaultValue: '上一章' })}
          </button>
          <span className="font-mono-tech font-bold">
            {String(slideIdx + 1).padStart(2, '0')} / {String(TOTAL_SLIDES).padStart(2, '0')}
          </span>
          <button
            type="button"
            aria-label={t('annualReport.meta.nextSlide', { defaultValue: '下一章' })}
            disabled={!report || report.tier === 'empty' || showIntroOverlay}
            onClick={() => {
              playMicroTick(soundEnabled, 620, 0.03)
              activateSlide((slideIdx + 1) % TOTAL_SLIDES)
            }}
            className="btn-press font-mono-tech inline-flex cursor-pointer items-center gap-1 rounded-full border px-2.5 py-0.5 text-xs font-semibold disabled:opacity-35 sm:hidden"
            style={{
              borderColor: 'var(--stage-border)',
              backgroundColor: 'var(--stage-pill-bg)',
              color: 'var(--stage-ink)',
            }}
          >
            {t('annualReport.meta.nextSlide', { defaultValue: '下一章' })} →
          </button>
        </div>
      </footer>
    </div>
  )
}
