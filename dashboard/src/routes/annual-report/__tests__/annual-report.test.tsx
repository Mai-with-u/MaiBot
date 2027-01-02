import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import {
  getPreferredAnnualReportYear,
  type AnnualOwnerMessageResponse,
  type AnnualReportMetaResponse,
  type AnnualReportResponse,
} from '@/lib/annual-report-api'

const mockNavigate = vi.fn()
const mockHistoryBack = vi.fn()
const mockUseSelectedBotId = vi.fn<() => string | null>(() => null)
const mockUseParams = vi.fn<() => { year?: string }>(() => ({}))
const mockFetchAnnualReportMeta = vi.fn<() => Promise<AnnualReportMetaResponse>>()
const mockFetchAnnualReport = vi.fn<
  (
    year: number,
    opts?: { includeLocal?: boolean; refresh?: boolean; signal?: AbortSignal }
  ) => Promise<AnnualReportResponse>
>()
const mockGenerateAnnualOwnerMessage = vi.fn<
  (year: number, opts?: { locale?: string; vow?: string; signal?: AbortSignal }) => Promise<AnnualOwnerMessageResponse>
>()

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (
      key: string,
      defaultValueOrOptions?: string | Record<string, unknown>,
      options?: Record<string, unknown>
    ) => {
      let text =
        typeof defaultValueOrOptions === 'string'
          ? defaultValueOrOptions
          : typeof defaultValueOrOptions?.defaultValue === 'string'
            ? defaultValueOrOptions.defaultValue
            : key
      const vars =
        typeof defaultValueOrOptions === 'object' && defaultValueOrOptions !== null
          ? defaultValueOrOptions
          : options
      if (vars) {
        for (const [k, v] of Object.entries(vars)) {
          if (k === 'defaultValue') continue
          text = text.replaceAll(`{{${k}}}`, String(v))
        }
      }
      return text
    },
  }),
}))

vi.mock('@tanstack/react-router', () => ({
  useNavigate: () => mockNavigate,
  useParams: () => mockUseParams(),
  useRouter: () => ({
    history: {
      length: 2,
      back: mockHistoryBack,
    },
  }),
}))

vi.mock('@/host/state', () => ({
  useSelectedBotId: () => mockUseSelectedBotId(),
  getHostRuntime: () => ({
    host: false,
    authenticated: true,
    selected_bot_id: mockUseSelectedBotId(),
    selected_bot_running: true,
    bots: [],
  }),
}))

vi.mock('@/lib/annual-report-api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/annual-report-api')>()
  return {
    ...actual,
    fetchAnnualReportMeta: () => mockFetchAnnualReportMeta(),
    fetchAnnualReport: (
      year: number,
      opts?: { includeLocal?: boolean; refresh?: boolean; signal?: AbortSignal }
    ) => mockFetchAnnualReport(year, opts),
    generateAnnualOwnerMessage: (
      year: number,
      opts?: { locale?: string; vow?: string; signal?: AbortSignal }
    ) => mockGenerateAnnualOwnerMessage(year, opts),
    annualReportMetaQueryOptions: (botId?: string | null) => ({
      queryKey: ['annual-report', 'meta', botId ?? 'standalone'] as const,
      queryFn: () => mockFetchAnnualReportMeta(),
    }),
    annualReportQueryOptions: (
      year: number,
      opts?: { includeLocal?: boolean; botId?: string | null; enabled?: boolean }
    ) => ({
      queryKey: [
        'annual-report',
        'detail',
        opts?.botId ?? 'standalone',
        year,
        Boolean(opts?.includeLocal),
      ] as const,
      queryFn: ({ signal }: { signal?: AbortSignal }) =>
        mockFetchAnnualReport(year, { includeLocal: opts?.includeLocal, signal }),
      enabled: opts?.enabled ?? true,
    }),
  }
})

import { AnnualReportPage } from '../index'
import * as posterRendererModule from '../poster-renderer'
import { drawPosterToContext, POSTER_VOWS, type PosterImageCache } from '../poster-renderer'

function makeFullReport(overrides?: Partial<AnnualReportResponse>): AnnualReportResponse {
  return {
    year: 2026,
    generated_at: '2026-12-31T23:59:00+08:00',
    from_cache: false,
    include_local: false,
    tier: 'full',
    bot_name: '麦麦',
    bot_avatar_url: null,
    data_coverage: {
      messages_start: '2026-01-01',
      messages_end: '2026-12-31',
      excluded_local_messages: 42,
      has_real_messages: true,
      has_cost_config: true,
      jargon_records_since: '2026-11-29',
      cache_metrics_since: '2026-05-29',
      tool_records_since: '2026-06-15',
    },
    overview: {
      total_messages: 184920,
      bot_replies: 52340,
      user_messages: 132580,
      bot_chars: 1680000,
      active_days: 312,
      max_streak_days: 68,
      max_streak_start: '2026-04-12',
      max_streak_end: '2026-06-18',
      online_hours: 4218,
      monthly_counts: [
        11200, 9400, 13800, 14600, 15900, 17400, 14800, 18900, 18200, 24610, 16900, 15810,
      ],
      daily_heatmap: [
        { date: '2026-01-01', count: 320 },
        { date: '2026-04-12', count: 540 },
        { date: '2026-10-24', count: 2840 },
        { date: '2026-12-31', count: 610 },
      ],
      peak_month: 10,
      peak_month_count: 24610,
      busiest_day: '2026-10-24',
      busiest_day_count: 2840,
      first_message: {
        timestamp: '2026-01-01T00:04:00',
        session_name: '麦麦茶话会',
        snippet: '新年第一句先祝全员暴富！',
        is_bot: false,
      },
      last_message: {
        timestamp: '2026-12-31T23:58:00',
        session_name: '小七',
        snippet: '明年也继续多指教啦 麦麦。',
        is_bot: false,
      },
    },
    rhythm: {
      hourly_distribution: [
        42, 28, 19, 14, 11, 13, 22, 45, 68, 79, 84, 82, 91, 78, 74, 80, 86, 93, 97, 102, 118, 136,
        149, 156,
      ],
      weekday_distribution: [18200, 17400, 19600, 18900, 22400, 28900, 26520],
      peak_hour: 23,
      peak_weekday: 5,
      weekend_delta_pct: 34,
      midnight_count: 1420,
      latest_midnight_moment: {
        time_str: '03:17',
        date_str: '2026.07.18',
        session_name: '麦麦茶话会',
        person_name: '小七',
      },
    },
    social: {
      total_groups: 8,
      total_private_chats: 5,
      active_platforms: ['QQ', 'Discord'],
      new_friends_count: 46,
      top_groups: [
        { name: '麦麦茶话会', platform: 'QQ', message_count: 24180, bot_reply_count: 6420 },
        { name: 'DevOps 摸鱼基地', platform: 'QQ', message_count: 18920, bot_reply_count: 4910 },
      ],
      top_private_chats: [
        { name: '阿哲的私聊', platform: 'QQ', message_count: 6820, bot_reply_count: 2310 },
      ],
      top_friends: [
        { name: '小七', platforms: ['QQ', 'Discord'], interaction_count: 19840 },
      ],
      top_nickname_changer: { name: '小七', alias_count: 11 },
    },
    soul: {
      emojis: {
        status: 'ok',
        error_detail: null,
        seen_images_count: 1842,
        library_total: 412,
        top_emojis: [
          {
            image_id: 1,
            description: '偷笑猫猫',
            count: 418,
            image_url: '/api/webui/emoji/1/thumbnail?original=true',
          },
          {
            image_id: 2,
            description: '暗中观察',
            count: 312,
            image_url: '/api/webui/emoji/2/thumbnail?original=true',
          },
        ],
      },
      jargons: {
        status: 'ok',
        error_detail: null,
        total_active: 37,
        top_jargon_group: { name: '麦麦茶话会', count: 37 },
        top_jargons: [
          { word: '赛博电子榨菜', count: 86, meaning: '饭点必刷下饭群聊梗' },
          { word: '八百个心眼子', count: 64, meaning: '群友互坑名场面暗号' },
        ],
        coverage_note: '黑话热力自 2026 年 11 月末起记录',
      },
      expressions: {
        status: 'ok',
        error_detail: null,
        total_active: 28,
        top_expressions: [
          { situation: '群聊突然冷场时', style: '先甩一句俏皮吐槽点热气氛', count: 42 },
        ],
        recent_review_egg: { blocked: 12, rescued: 3 },
      },
      memories: {
        status: 'ok',
        error_detail: null,
        episodes_count: 386,
        relations_count: 142,
        seasonal_moments: [
          {
            date: '2026.06',
            title: '夏夜守望',
            summary: '记住了小七点外卖一定要去香菜。',
          },
          {
            date: '2026.12',
            title: '零点倒数',
            summary: '在麦麦茶话会一起完成年末倒数。',
          },
        ],
        top_bonds: [{ label: '小七 · 深度默契', score: 94 }],
      },
    },
    compute: {
      status: 'ok',
      error_detail: null,
      total_tokens: 48_600_000,
      prompt_tokens: 36_200_000,
      completion_tokens: 12_400_000,
      cache_saved_tokens: 12_400_000,
      cache_hit_rate: 34.2,
      estimated_cost: 186.4,
      models: [
        { name: '主力对话', tokens: 26_244_000, pct: 54 },
        { name: '思考规划', tokens: 12_636_000, pct: 26 },
      ],
      eco: {
        status: 'ok',
        error_detail: null,
        total_calls: 2840,
        success_rate: 98.4,
        top_tools: [{ name: '记忆翻找', count: 1980, pct: 92 }],
        schedules_count: 93,
        pet_skin: 'orange_sprout',
        pet_explorations: 128,
        pet_screen_peeks: 47,
        coverage_note: '工具协作记录自 2026 年 6 月中旬起统计',
      },
    },
    persona: {
      title: '深夜守夜造梗机',
      badge: 'TOP 陪伴',
      portrait: '既能凌晨陪你兜底长对话，又把群里的黑话和表情包全刻进了灵魂。',
      book_equivalence: '168 万字 ≈ 2.1 部《三体》全集',
      cache_equivalence: '省下的算力够麦麦多陪你聊 13,000 句',
      scores: [
        { key: 'chatty', label: '话痨热情度', value: 84 },
        { key: 'night_owl', label: '夜猫清醒值', value: 91 },
        { key: 'meme', label: '造梗同化力', value: 88 },
        { key: 'bond', label: '记忆羁绊值', value: 79 },
      ],
      letter_concise: '这一年我们在 312 天里聊了 184,920 句，小七总在麦麦茶话会接梗。',
      letter_concise_masked: '这一年我们在 312 天里聊了 184,920 句，挚友 1 总在群聊里接梗。',
      letter_warm: '从元旦麦麦茶话会的第一声招呼到岁末的晚安，小七和大家都陪我写满了这一整年。',
      letter_warm_masked: '从元旦的第一声招呼到岁末的晚安，挚友 1 和大家都陪我写满了这一整年。',
    },
    ...overrides,
  }
}

function makeMetaResponse(overrides?: Partial<AnnualReportMetaResponse>): AnnualReportMetaResponse {
  return {
    available_years: [2026, 2025],
    default_year: 2026,
    cached_years: [2026],
    bot_profile: {
      nickname: '麦麦',
      avatar_url: null,
      platforms: ['QQ', 'Discord'],
    },
    year_summaries: [
      { year: 2026, tier: 'full', real_messages: 184920, local_messages: 42 },
      { year: 2025, tier: 'light', real_messages: 28000, local_messages: 0 },
    ],
    ...overrides,
  }
}

function renderAnnualPage() {
  const client = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
    },
  })
  return render(
    <QueryClientProvider client={client}>
      <AnnualReportPage />
    </QueryClientProvider>
  )
}

function getActiveSlide(container: HTMLElement): HTMLElement {
  const slide = container.querySelector('.slide-view.is-active')
  if (!(slide instanceof HTMLElement)) {
    throw new Error('Expected an active .slide-view element')
  }
  return slide
}

function createCanvasTextRecorder() {
  const texts: string[] = []
  const drawnImages: unknown[] = []
  const ctx = {
    fillStyle: '',
    strokeStyle: '',
    lineWidth: 1,
    font: '',
    textAlign: 'left',
    textBaseline: 'alphabetic',
    beginPath: vi.fn(),
    moveTo: vi.fn(),
    lineTo: vi.fn(),
    arc: vi.fn(),
    arcTo: vi.fn(),
    closePath: vi.fn(),
    clip: vi.fn(),
    fill: vi.fn(),
    stroke: vi.fn(),
    fillRect: vi.fn(),
    save: vi.fn(),
    restore: vi.fn(),
    measureText: (text: string) => ({ width: text.length * 14 }),
    fillText: (text: string) => {
      texts.push(text)
    },
    drawImage: (img: unknown) => {
      drawnImages.push(img)
    },
  } as unknown as CanvasRenderingContext2D
  return { ctx, texts, drawnImages }
}

const FORBIDDEN_DEV_JARGON = [
  'chat_manager',
  'Tier 1',
  'Tier 2',
  'Tier 3',
  'A_memorix',
  'Canvas 2D',
  'SQLite',
  'Prompt Cache',
  'individuals',
]

const origIsSecureContextDesc = Object.getOwnPropertyDescriptor(window, 'isSecureContext')
const origClipboardDesc = Object.getOwnPropertyDescriptor(navigator, 'clipboard')
const origClipboardItemDesc = Object.getOwnPropertyDescriptor(globalThis, 'ClipboardItem')

beforeEach(() => {
  mockUseSelectedBotId.mockReturnValue(null)
  mockUseParams.mockReturnValue({})
  mockFetchAnnualReportMeta.mockResolvedValue(makeMetaResponse())
  mockFetchAnnualReport.mockResolvedValue(makeFullReport())
  mockGenerateAnnualOwnerMessage.mockResolvedValue({
    year: 2026,
    bot_name: '麦麦',
    content: '主人，2026 年一共陪你聊了这么多场，明年也要继续来找我玩呀。',
    model_name: 'deepseek-chat',
    personality_hint: '元气日常版',
    generated_at: '2026-12-31T23:59:10+08:00',
  })
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    writable: true,
    value: (query: string) => ({
      matches: query === '(prefers-reduced-motion: reduce)',
      media: query,
      onchange: null,
      addListener: () => {},
      removeListener: () => {},
      addEventListener: () => {},
      removeEventListener: () => {},
      dispatchEvent: () => false,
    }),
  })
})

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.clearAllMocks()
  if (origIsSecureContextDesc) {
    Object.defineProperty(window, 'isSecureContext', origIsSecureContextDesc)
  }
  if (origClipboardDesc) {
    Object.defineProperty(navigator, 'clipboard', origClipboardDesc)
  }
  if (origClipboardItemDesc) {
    Object.defineProperty(globalThis, 'ClipboardItem', origClipboardItemDesc)
  } else {
    delete (globalThis as unknown as { ClipboardItem?: unknown }).ClipboardItem
  }
})

const fakeImg = { width: 480, height: 800 } as HTMLImageElement

describe('poster-renderer 1080×1920 海报绘制引擎', () => {
  const fakeImages: PosterImageCache = {
    avatar: fakeImg,
    posterSticker: fakeImg,
    standing: fakeImg,
  }

  it.each([0, 1, 2])('样式 %i 完整绘制所有 2026 核心指标且无开发术语泄漏', (styleIndex) => {
    const report = makeFullReport()
    const { ctx, texts, drawnImages } = createCanvasTextRecorder()

    drawPosterToContext(ctx, {
      report,
      styleIndex,
      swatchIndex: 0,
      privacy: false,
      showArt: true,
      vowText: POSTER_VOWS[1],
      letterMode: 'warm',
      images: fakeImages,
    })

    const joined = texts.join('\n')
    expect(joined).toContain('184,920')
    expect(joined).toContain('52,340')
    expect(joined).toContain('168 万字')
    expect(joined).toContain('68')
    expect(joined).toContain('04.12 → 06.18')
    expect(joined).toContain('312')
    expect(joined).toContain('4,218h')
    expect(joined).toContain('23:00')
    expect(joined).toContain('10月24日')
    expect(joined).toContain('386')
    expect(joined).toContain('麦麦茶话会')
    expect(joined).toContain('小七')
    expect(joined).toContain('赛博电子榨菜')
    expect(joined).toContain('48.6M Tokens')
    expect(joined).toContain('¥186.40')
    expect(joined).toContain('深夜守夜造梗机')
    expect(joined).toContain('2027 约定 · 多教麦麦新梗')
    expect(joined).toContain('MaiBot Wrapped · 2026')
    expect(joined).not.toContain('…')
    expect(drawnImages.length).toBeGreaterThan(0)

    for (const term of FORBIDDEN_DEV_JARGON) {
      expect(joined).not.toContain(term)
    }
  })

  it.each([0, 1, 2])('样式 %i 开启隐私脱敏后隐藏真实群名、好友名、私聊名与花费金额', (styleIndex) => {
    const report = makeFullReport()
    const { ctx, texts } = createCanvasTextRecorder()

    drawPosterToContext(ctx, {
      report,
      styleIndex,
      swatchIndex: 1,
      privacy: true,
      showArt: false,
      vowText: POSTER_VOWS[0],
      letterMode: 'warm',
      images: fakeImages,
    })

    const joined = texts.join('\n')
    expect(joined).not.toContain('麦麦茶话会')
    expect(joined).not.toContain('DevOps 摸鱼基地')
    expect(joined).not.toContain('阿哲的私聊')
    expect(joined).not.toContain('小七')
    expect(joined).not.toContain('¥186.40')
    expect(joined).toContain('群聊 1')
    expect(joined).toContain('好友 1')
  })

  it('支持传入本地化 copy 覆盖海报脱敏文案与约定徽章', () => {
    const report = makeFullReport()
    const { ctx, texts } = createCanvasTextRecorder()

    drawPosterToContext(ctx, {
      report,
      styleIndex: 2,
      swatchIndex: 0,
      privacy: true,
      showArt: true,
      vowText: 'Sleep earlier',
      letterMode: 'warm',
      images: fakeImages,
      copy: {
        groupFallback1: 'Group 1',
        groupFallback2: 'Group 2',
        privateFallback1: 'DM with Friend 1',
        friendFallback1: 'Friend 1',
        privacyProtected: 'PRIVACY PROTECTED',
        localArchive: 'CACHED ARCHIVE',
        vowLine: '2027 Vow · Sleep earlier',
        letterSalutation: 'TO: My 2026 Companion',
        soulCertLabel: 'PASSED · 2026 CERTIFIED',
        highlightsLabels: ['DIALOGS', 'STREAK', 'RHYTHM', 'SOCIAL', 'MEMORY', 'COMPUTE'],
      },
    })

    const joined = texts.join('\n')
    expect(joined).toContain('Group 1')
    expect(joined).toContain('Friend 1')
    expect(joined).toContain('2027 Vow · Sleep earlier')
    expect(joined).toContain('PASSED · 2026 CERTIFIED')
  })

  it('未配置单价（estimated_cost === null）时不展示金额行', () => {
    const report = makeFullReport({
      compute: {
        ...makeFullReport().compute,
        estimated_cost: null,
      },
    })
    const { ctx, texts } = createCanvasTextRecorder()

    drawPosterToContext(ctx, {
      report,
      styleIndex: 0,
      swatchIndex: 0,
      privacy: false,
      showArt: true,
      vowText: POSTER_VOWS[0],
      letterMode: 'concise',
      images: fakeImages,
    })

    expect(texts.join('\n')).not.toContain('¥')
    expect(texts.join('\n')).not.toContain('参考花费')
  })

  it('样式 2 在关闭脱敏时写入实时自定义寄语，在开启脱敏时回退脱敏信笺', () => {
    const report = makeFullReport()
    const custom = '主人，2026 年谢谢你一直在，明年也继续一起熬夜接梗吧。'

    const openCtx = createCanvasTextRecorder()
    drawPosterToContext(openCtx.ctx, {
      report,
      styleIndex: 2,
      swatchIndex: 0,
      privacy: false,
      showArt: true,
      vowText: POSTER_VOWS[0],
      letterMode: 'warm',
      customLetter: custom,
      images: fakeImages,
    })
    expect(openCtx.texts.join('\n')).toContain('明年也继续一起熬夜接梗吧')

    const maskedCtx = createCanvasTextRecorder()
    drawPosterToContext(maskedCtx.ctx, {
      report,
      styleIndex: 2,
      swatchIndex: 0,
      privacy: true,
      showArt: true,
      vowText: POSTER_VOWS[0],
      letterMode: 'warm',
      customLetter: custom,
      images: fakeImages,
    })
    expect(maskedCtx.texts.join('\n')).not.toContain('明年也继续一起熬夜接梗吧')
  })
})

describe('AnnualReportPage 交互故事与边界状态', () => {
  it('支持 10 幕切换、minitab 正常点击、第 9 章实时寄语与第 10 章直出高清海报', async () => {
    const user = userEvent.setup()
    Object.defineProperty(window, 'isSecureContext', {
      configurable: true,
      value: false,
    })
    const renderPosterSpy = vi
      .spyOn(posterRendererModule, 'renderPosterDataUrl')
      .mockImplementation(
        async (opts) =>
          `data:image/png;base64,MOCK_S${opts.styleIndex}_P${opts.privacy ? '1' : '0'}_A${opts.showArt ? '1' : '0'}`
      )
    vi.spyOn(posterRendererModule, 'preloadPosterAssets').mockResolvedValue({
      avatar: fakeImg,
      posterSticker: fakeImg,
      standing: fakeImg,
    })

    const { container } = renderAnnualPage()

    await screen.findByText('01 · 全年对话总量')
    expect(within(getActiveSlide(container)).getByText('184,920')).toBeInTheDocument()

    // 进入年度总结后即在后台提前预生成主人寄语，减少进入第 9 章时的等待时间
    await waitFor(() => {
      expect(mockGenerateAnnualOwnerMessage).toHaveBeenCalledTimes(1)
    })

    // 顶栏精简为无调试开关（Q版小人默认常驻开启）
    const header = container.querySelector('header')
    if (!(header instanceof HTMLElement)) {
      throw new Error('Expected header element')
    }
    expect(container.querySelector('.wrapped-root')).toHaveAttribute('data-chibi', 'on')
    expect(within(header).queryByRole('button', { name: '含本地调试' })).not.toBeInTheDocument()
    expect(within(header).queryByRole('button', { name: 'Q版小人' })).not.toBeInTheDocument()
    expect(within(header).queryByRole('button', { name: '隐私脱敏' })).not.toBeInTheDocument()
    expect(within(header).queryByRole('button', { name: '重播开场' })).not.toBeInTheDocument()

    // 第 1 章 minitab 正常点击（确保不会被第 4 章隐藏卡片遮挡）
    await user.click(screen.getByRole('button', { name: '首尾两句话' }))
    expect(screen.getByText(/新年第一句先祝全员暴富/)).toBeInTheDocument()

    // 第 3 章 minitab 正常点击
    const tabs = screen.getAllByRole('tab')
    await user.click(tabs[2])
    await user.click(screen.getByRole('button', { name: '周内 vs 周末' }))
    expect(within(getActiveSlide(container)).getByText('周末 vs 工作日')).toBeInTheDocument()

    // 进入第 4 章主场与挚友圈并留念一张（无文字提示语）
    await user.click(tabs[3])
    const slide4 = getActiveSlide(container)
    expect(within(slide4).getByText('麦麦去过的主场')).toBeInTheDocument()
    expect(within(slide4).queryByText(/拖动卡片甩出/)).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '留念这张 ★' }))
    expect(screen.getByText('留念 1')).toBeInTheDocument()

    // 离开第 4 章后，第 4 章卡片全部停用 pointerEvents
    await user.click(tabs[6])
    slide4.querySelectorAll('.deck-card').forEach((card) => {
      expect((card as HTMLElement).style.pointerEvents).toBe('none')
    })

    // 默认关闭脱敏：第 7 章展示完整参考花费
    expect(screen.getByText('¥186.40')).toBeInTheDocument()

    // 第 8 章盖章揭晓灵魂称号
    await user.click(tabs[7])
    await user.click(screen.getByRole('button', { name: /点击盖章/ }))
    expect(within(getActiveSlide(container)).getByText('深夜守夜造梗机')).toBeInTheDocument()

    // 第 9 章：直接展示进入页面时已预生成的寄语，不再重复请求
    await user.click(tabs[8])
    const slide9 = getActiveSlide(container)
    expect(mockGenerateAnnualOwnerMessage).toHaveBeenCalledTimes(1)
    expect(await within(slide9).findByText(/主人，2026 年一共陪你聊了这么多场/)).toBeInTheDocument()
    expect(within(slide9).getByText('元气日常版')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '明年少熬夜' }))

    // 第 10 章海报工坊：直出高清海报大图（无缩略卡片、无预览大图弹窗按钮）
    await user.click(tabs[9])
    const slide10 = getActiveSlide(container)
    expect(screen.queryByRole('button', { name: '复制图片' })).not.toBeInTheDocument()
    expect(within(slide10).queryByRole('button', { name: '预览大图' })).not.toBeInTheDocument()
    expect(screen.getByText(/当前非 HTTPS 安全环境/)).toBeInTheDocument()

    await waitFor(() => {
      const posterImg = slide10.querySelector('img.poster-live-img') as HTMLImageElement | null
      expect(posterImg).not.toBeNull()
      expect(posterImg?.src).toContain('MOCK_S0_P0_A1')
    })

    const privacyBtn = within(slide10).getByRole('button', { name: '隐私脱敏' })
    expect(privacyBtn).toHaveAttribute('aria-pressed', 'false')
    await user.click(privacyBtn)
    expect(privacyBtn).toHaveAttribute('aria-pressed', 'true')
    await waitFor(() => {
      const posterImg = slide10.querySelector('img.poster-live-img') as HTMLImageElement | null
      expect(posterImg?.src).toContain('MOCK_S0_P1_A1')
      expect(renderPosterSpy).toHaveBeenLastCalledWith(
        expect.objectContaining({
          privacy: true,
          vowText: '明年少熬夜',
        })
      )
    })

    // 切换海报形象 ON/OFF 会直接重绘真实海报大图
    await user.click(screen.getByRole('button', { name: '海报形象 ON' }))
    expect(screen.getByRole('button', { name: '海报形象 OFF' })).toBeInTheDocument()
    await waitFor(() => {
      const posterImg = slide10.querySelector('img.poster-live-img') as HTMLImageElement | null
      expect(posterImg?.src).toContain('MOCK_S0_P1_A0')
    })

    // 舞台暗房/亮底切换
    await user.click(screen.getByRole('button', { name: /暗房/ }))
    expect(container.querySelector('.wrapped-root')).toHaveAttribute('data-stage', 'light')

    // 刷新调用 refresh=true
    await user.click(screen.getByRole('button', { name: '刷新数据' }))
    await waitFor(() => {
      expect(mockFetchAnnualReport).toHaveBeenCalledWith(2026, {
        includeLocal: false,
        refresh: true,
      })
    })

    // 键盘切章回到第 9 章：测试寄语生成失败时显式报错并支持重新生成
    fireEvent.keyDown(window, { key: 'ArrowLeft' })
    const backSlide9 = getActiveSlide(container)
    expect(within(backSlide9).getByText('09 · 麦麦 想对你说的话')).toBeInTheDocument()
    mockGenerateAnnualOwnerMessage.mockRejectedValueOnce(new Error('未配置 replyer 模型'))
    await user.click(within(backSlide9).getByRole('button', { name: '↻ 重新写一封' }))
    expect(await within(backSlide9).findByText('未配置 replyer 模型')).toBeInTheDocument()
    mockGenerateAnnualOwnerMessage.mockResolvedValueOnce({
      year: 2026,
      bot_name: '麦麦',
      content: '重试成功的新寄语！',
      model_name: 'deepseek-chat',
      personality_hint: '元气日常版',
      generated_at: '2026-12-31T23:59:20+08:00',
    })
    await user.click(within(backSlide9).getByRole('button', { name: '重新生成' }))
    expect(await within(backSlide9).findByText('重试成功的新寄语！')).toBeInTheDocument()

    const fullText = container.textContent ?? ''
    for (const term of FORBIDDEN_DEV_JARGON) {
      expect(fullText).not.toContain(term)
    }
  })

  it('安全上下文下展示复制图片按钮，模块非 ok 状态与图片报错优雅降级不崩溃', async () => {
    const user = userEvent.setup()
    vi.spyOn(posterRendererModule, 'renderPosterDataUrl').mockResolvedValue(
      'data:image/png;base64,MOCK_SECURE'
    )
    vi.spyOn(posterRendererModule, 'preloadPosterAssets').mockResolvedValue({
      avatar: fakeImg,
      posterSticker: fakeImg,
      standing: fakeImg,
    })
    Object.defineProperty(window, 'isSecureContext', {
      configurable: true,
      value: true,
    })
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { write: vi.fn().mockResolvedValue(undefined) },
    })
    class MockClipboardItem {
      items: Record<string, Blob | Promise<Blob>>
      constructor(items: Record<string, Blob | Promise<Blob>>) {
        this.items = items
      }
    }
    ;(globalThis as unknown as { ClipboardItem?: unknown }).ClipboardItem = MockClipboardItem

    const partialReport = makeFullReport({
      tier: 'starter',
      soul: {
        emojis: {
          status: 'error',
          error_detail: '表情索引暂不可用',
          seen_images_count: 0,
          library_total: 0,
          top_emojis: [],
        },
        jargons: {
          status: 'disabled',
          error_detail: null,
          total_active: 0,
          top_jargon_group: null,
          top_jargons: [],
          coverage_note: null,
        },
        expressions: {
          status: 'empty',
          error_detail: null,
          total_active: 0,
          top_expressions: [],
          recent_review_egg: null,
        },
        memories: {
          status: 'disabled',
          error_detail: null,
          episodes_count: 0,
          relations_count: 0,
          seasonal_moments: [],
          top_bonds: [],
        },
      },
    })
    mockFetchAnnualReport.mockResolvedValue(partialReport)

    const { container } = renderAnnualPage()
    await screen.findByText('01 · 全年对话总量')

    const tabs = screen.getAllByRole('tab')
    await user.click(tabs[4])
    const slide5 = getActiveSlide(container)
    expect(within(slide5).getByText(/表情索引暂不可用/)).toBeInTheDocument()
    expect(within(slide5).getByText(/这项功能今年没有开启/)).toBeInTheDocument()

    await user.click(tabs[5])
    const slide6 = getActiveSlide(container)
    expect(within(slide6).getByText(/这项功能今年没有开启/)).toBeInTheDocument()

    await user.click(tabs[9])
    expect(screen.getByRole('button', { name: '复制图片' })).toBeInTheDocument()
  })

  it('空档案（tier === empty）展示未启程状态，且不暴露本地调试开关', async () => {
    const emptyReport = makeFullReport({
      tier: 'empty',
      data_coverage: {
        ...makeFullReport().data_coverage,
        excluded_local_messages: 42,
        has_real_messages: false,
      },
      overview: {
        ...makeFullReport().overview,
        total_messages: 0,
        bot_replies: 0,
        active_days: 0,
        max_streak_days: 0,
      },
    })
    mockFetchAnnualReport.mockResolvedValueOnce(emptyReport)

    renderAnnualPage()
    await screen.findByText('2026 尚未启程')
    expect(mockGenerateAnnualOwnerMessage).not.toHaveBeenCalled()
    expect(screen.queryByRole('button', { name: /包含本地调试查看/ })).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: /去本地聊天室聊聊/ })).toBeInTheDocument()
  })

  it('请求失败时显式展示错误详情与重试按钮，绝不静默填 0', async () => {
    const user = userEvent.setup()
    mockFetchAnnualReport
      .mockRejectedValueOnce(new Error('数据库连接异常'))
      .mockResolvedValueOnce(makeFullReport())

    renderAnnualPage()
    await screen.findByText('年度总结加载失败')
    expect(screen.getByText('数据库连接异常')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: '重试' }))
    await screen.findByText('01 · 全年对话总量')
  })

  it('1–11 月默认选中刚结束的上一年，12 月切换到当年且不早于 2026', () => {
    expect(getPreferredAnnualReportYear(new Date(2027, 0, 2))).toBe(2026)
    expect(getPreferredAnnualReportYear(new Date(2026, 11, 20))).toBe(2026)
    expect(getPreferredAnnualReportYear(new Date(2026, 5, 15))).toBe(2026)
    expect(getPreferredAnnualReportYear(new Date(2027, 11, 1))).toBe(2027)
    expect(getPreferredAnnualReportYear(new Date(2028, 0, 2))).toBe(2027)
  })
})
