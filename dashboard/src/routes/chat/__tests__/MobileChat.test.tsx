import { act, cleanup, render, screen } from '@testing-library/react'
import { memo, useState } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { LlmRuntimeNotice, SessionInfo, StageStatusInfo } from '@/routes/monitor/use-maisaka-monitor'

const mocks = vi.hoisted(() => ({
  isMobile: false,
  messageListCalls: 0,
  lastMessageListProps: null as Record<string, unknown> | null,
  resolvedAvatarCalls: [] as Array<unknown[]>,
  getStoredUserNameSpy: vi.fn(() => '主人'),
  overviewListeners: new Set<() => void>(),
  overviewState: {
    sessions: new Map<string, SessionInfo>(),
    stageStatuses: new Map<string, StageStatusInfo>(),
    latestMessages: new Map(),
    llmNotices: new Map<string, LlmRuntimeNotice>(),
    setSelectedSession: vi.fn(),
  },
}))

vi.mock('@/lib/avatar-url', () => ({
  uploadWebuiUserAvatar: vi.fn(),
  useResolvedAvatarUrl: (...args: unknown[]) => {
    mocks.resolvedAvatarCalls.push(args)
    return undefined
  },
}))

vi.mock('@/lib/chat-ws-client', () => ({
  chatWsClient: {
    onSessionMessage: (id: string, listener: (event: object) => void) => {
      listener({ type: 'session_info', session_id: id })
      return () => {}
    },
    openSession: async () => {},
    releaseSession: () => {},
    onConnectionChange: () => () => {},
    sendMessage: vi.fn(),
  },
}))

vi.mock('@/hooks/use-toast', () => ({ toast: vi.fn(), useToast: () => ({ toast: vi.fn() }) }))
vi.mock('@/hooks/use-feature-flags', () => ({
  useFeatureFlags: () => ({ flags: { files: false, agent: false } }),
}))
vi.mock('@/lib/chat-management-api', () => ({
  getAllChatStreams: async () => [],
}))
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key, i18n: { language: 'zh-CN', resolvedLanguage: 'zh-CN' } }),
}))
vi.mock('@tanstack/react-router', () => ({
  useNavigate: () => vi.fn(),
  useRouterState: () => false,
}))
vi.mock('@tanstack/react-query', () => ({
  useQuery: () => ({ data: [], isError: false }),
  useQueryClient: () => ({ invalidateQueries: vi.fn() }),
}))
vi.mock('@/components/tour/use-tour', () => ({ useTour: () => ({ startTour: vi.fn() }) }))
vi.mock('@/components/layout/mobile-nav-context', () => ({ useHideMobileTabBar: () => {} }))
vi.mock('@/routes/monitor/maisaka-monitor', () => ({ MaisakaMonitor: () => null }))
vi.mock('@/routes/agent', () => ({ AgentPage: () => null }))
vi.mock('@/components/chat-stream-settings-dialog', () => ({
  ChatStreamSettingsDialog: () => null,
}))
vi.mock('../ChatConversationHeader', () => ({ ChatConversationHeader: () => null }))
vi.mock('../ChatComposer', () => ({ ChatComposer: () => null }))
vi.mock('../ChatWorkspaceSidebar', () => ({ ChatWorkspaceSidebar: () => null }))
vi.mock('../MessageList', () => ({
  MessageList: memo(function MockMessageList(props: Record<string, unknown>) {
    mocks.messageListCalls += 1
    mocks.lastMessageListProps = props
    return <div data-testid="mock-message-list" />
  }),
}))

vi.mock('@/routes/monitor/use-maisaka-monitor', async () => {
  const { useSyncExternalStore } = await import('react')
  return {
    useMaisakaMonitorOverview: () =>
      useSyncExternalStore(
        (listener) => {
          mocks.overviewListeners.add(listener)
          return () => mocks.overviewListeners.delete(listener)
        },
        () => mocks.overviewState
      ),
  }
})

vi.mock('../utils', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../utils')>()
  return {
    ...actual,
    getStoredUserName: () => mocks.getStoredUserNameSpy(),
    getStoredUserAvatarVersion: () => 42,
  }
})

import { ChatPage } from '../index'
import { MobileChatList, MobileChatRoomBar } from '../MobileChat'

describe('ChatPage & MobileChat 性能与头像平台回归', () => {
  beforeEach(() => {
    mocks.isMobile = false
    mocks.messageListCalls = 0
    mocks.lastMessageListProps = null
    mocks.resolvedAvatarCalls = []
    mocks.getStoredUserNameSpy.mockClear()
    mocks.overviewListeners.clear()
    mocks.overviewState = {
      sessions: new Map(),
      stageStatuses: new Map(),
      latestMessages: new Map(),
      llmNotices: new Map(),
      setSelectedSession: vi.fn(),
    }

    vi.stubGlobal(
      'matchMedia',
      vi.fn((query: string) => ({
        matches: query.includes('max-width: 767') ? mocks.isMobile : !mocks.isMobile,
        media: query,
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
      }))
    )
  })

  afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  it('桌面端门控不挂载 MobileChatList，移动端才挂载', () => {
    mocks.isMobile = false
    const desktopView = render(<ChatPage />)
    expect(desktopView.container.querySelector('[data-mobile-chat-list]')).toBeNull()
    desktopView.unmount()

    mocks.isMobile = true
    const mobileView = render(<ChatPage />)
    expect(mobileView.container.querySelector('[data-mobile-chat-list]')).not.toBeNull()
  })

  it('主人本地头像在 ChatPage 与 MobileChatRoomBar 均使用 internal 平台标识', () => {
    render(<ChatPage />)
    expect(mocks.lastMessageListProps?.userAvatarPlatform).toBe('internal')

    mocks.resolvedAvatarCalls = []
    render(
      <MobileChatRoomBar
        title="MaiBot"
        subtitle="在线"
        online
        avatar={<div />}
        onBack={vi.fn()}
        userAvatar={{
          userId: 'owner',
          userName: '主人',
          userAvatarVersion: 42,
          isUploading: false,
          onUpdate: vi.fn(),
        }}
      />
    )
    expect(mocks.resolvedAvatarCalls).toContainEqual(['internal', 'owner', 'user', 42])
  })

  it('ChatPage 使用惰性初始化读取昵称，且其他群监控更新不触发 MessageList 重渲染', () => {
    function Wrapper() {
      const [, setTick] = useState(0)
      return (
        <>
          <button type="button" onClick={() => setTick((n) => n + 1)}>
            rerender
          </button>
          <ChatPage />
        </>
      )
    }

    render(<Wrapper />)
    expect(mocks.getStoredUserNameSpy).toHaveBeenCalledTimes(1)

    screen.getByRole('button', { name: 'rerender' }).click()
    expect(mocks.getStoredUserNameSpy).toHaveBeenCalledTimes(1)

    const callsBeforeOtherGroup = mocks.messageListCalls
    const runtimeBefore = mocks.lastMessageListProps?.runtimeStatus

    act(() => {
      const nextStageStatuses = new Map(mocks.overviewState.stageStatuses)
      nextStageStatuses.set('other-group-session', {
        sessionId: 'other-group-session',
        stage: '思考中',
        detail: '',
        roundText: '',
        agentState: 'running',
        stageStartedAt: 100,
        updatedAt: 100,
      })
      const nextNotices = new Map(mocks.overviewState.llmNotices)
      nextNotices.set('other-group-session', {
        sessionId: 'other-group-session',
        groupId: 'group-999',
        userId: null,
        platform: 'qq',
        kind: 'retry',
        detail: 'retry',
        attempt: 1,
        maxAttempts: 3,
        taskName: 'planner',
        requestType: 'chat',
        timestamp: Date.now() / 1000,
        replayed: false,
      })
      mocks.overviewState = {
        ...mocks.overviewState,
        stageStatuses: nextStageStatuses,
        llmNotices: nextNotices,
      }
      mocks.overviewListeners.forEach((listener) => listener())
    })

    expect(mocks.messageListCalls).toBe(callsBeforeOtherGroup)
    expect(mocks.lastMessageListProps?.runtimeStatus).toBe(runtimeBefore)
  })

  it('MobileChatList 缓存 Intl 实例，多行与重渲染不重复构造格式化器', () => {
    const OriginalDateTimeFormat = Intl.DateTimeFormat
    const OriginalRelativeTimeFormat = Intl.RelativeTimeFormat
    let dtfConstructs = 0
    let rtfConstructs = 0

    vi.spyOn(Intl, 'DateTimeFormat').mockImplementation(function (
      this: Intl.DateTimeFormat,
      locales?: Intl.LocalesArgument,
      options?: Intl.DateTimeFormatOptions
    ) {
      dtfConstructs += 1
      return new OriginalDateTimeFormat(locales, options)
    } as unknown as typeof Intl.DateTimeFormat)

    vi.spyOn(Intl, 'RelativeTimeFormat').mockImplementation(function (
      this: Intl.RelativeTimeFormat,
      locales?: Intl.LocalesArgument,
      options?: Intl.RelativeTimeFormatOptions
    ) {
      rtfConstructs += 1
      return new OriginalRelativeTimeFormat(locales, options)
    } as unknown as typeof Intl.RelativeTimeFormat)

    const nowSec = Math.floor(Date.now() / 1000)
    const sessions = new Map<string, SessionInfo>([
      [
        's-today',
        {
          sessionId: 's-today',
          sessionName: '今日群',
          platform: 'qq',
          lastActivity: nowSec,
          eventCount: 1,
        },
      ],
      [
        's-yesterday',
        {
          sessionId: 's-yesterday',
          sessionName: '昨日群',
          platform: 'qq',
          lastActivity: nowSec - 86_400,
          eventCount: 1,
        },
      ],
      [
        's-older',
        {
          sessionId: 's-older',
          sessionName: '更早群',
          platform: 'qq',
          lastActivity: nowSec - 86_400 * 5,
          eventCount: 1,
        },
      ],
      [
        's-today-2',
        {
          sessionId: 's-today-2',
          sessionName: '今日群2',
          platform: 'qq',
          lastActivity: nowSec - 60,
          eventCount: 1,
        },
      ],
    ])

    const view = render(
      <MobileChatList
        tabs={[]}
        observedSessions={sessions}
        observedStageStatuses={new Map()}
        observedLatestMessages={new Map()}
        onOpenTab={vi.fn()}
        onOpenObserved={vi.fn()}
        onOpenObservedSettings={vi.fn()}
        onClose={vi.fn()}
      />
    )

    const firstDtfCount = dtfConstructs
    const firstRtfCount = rtfConstructs
    // 共 4 行且覆盖今天/昨天/更早，每种格式只各构造 1 个实例（共 <= 2 个 DateTimeFormat + 1 个 RelativeTimeFormat）
    expect(firstDtfCount).toBeLessThanOrEqual(2)
    expect(firstRtfCount).toBeLessThanOrEqual(1)

    view.rerender(
      <MobileChatList
        tabs={[]}
        observedSessions={new Map(sessions)}
        observedStageStatuses={new Map()}
        observedLatestMessages={new Map()}
        onOpenTab={vi.fn()}
        onOpenObserved={vi.fn()}
        onOpenObservedSettings={vi.fn()}
        onClose={vi.fn()}
      />
    )
    expect(dtfConstructs).toBe(firstDtfCount)
    expect(rtfConstructs).toBe(firstRtfCount)
  })
})
