import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import type { ReactNode } from 'react'

import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { TimelineEntry } from '../use-maisaka-monitor'

const mocks = vi.hoisted(() => ({
  navigate: vi.fn(),
  toast: vi.fn(),
  messageBubbleRenders: 0,
  scrollToIndex: vi.fn(),
  sessionListeners: new Set<() => void>(),
  sessionState: {
    historyLoading: false,
    historyError: undefined as string | undefined,
    hasMoreHistory: false,
    loadOlderHistory: vi.fn(),
    timeline: [] as TimelineEntry[],
    selectedSession: 'session-a' as string | null,
    selectedStageStatus: undefined,
    subagentTasks: [],
    clearTimeline: vi.fn(),
  },
}))

vi.mock('@tanstack/react-router', () => ({
  useNavigate: () => mocks.navigate,
}))
vi.mock('@/hooks/use-toast', () => ({
  useToast: () => ({ toast: mocks.toast }),
}))
vi.mock('@/lib/motion', () => ({
  useMotion: () => ({
    enabled: false,
    profile: { distances: { overlayY: 4 } },
    transitions: { overlay: { duration: 0 }, exit: { duration: 0 } },
  }),
}))
vi.mock('@/components/ui/conversation', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/components/ui/conversation')>()
  return {
    ...actual,
    MessageBubble: (props: Parameters<typeof actual.MessageBubble>[0]) => {
      mocks.messageBubbleRenders += 1
      return actual.MessageBubble(props)
    },
  }
})
vi.mock('@tanstack/react-virtual', () => ({
  elementScroll: vi.fn(),
  useVirtualizer: ({ count }: { count: number }) => ({
    elementsCache: new Map(),
    measurementsCache: [],
    getTotalSize: () => count * 100,
    getVirtualItems: () =>
      Array.from({ length: count }, (_, index) => ({
        index,
        key: index,
        start: index * 100,
      })),
    measureElement: vi.fn(),
    scrollToIndex: mocks.scrollToIndex,
    getVirtualItemForOffset: () => ({ index: 0 }),
  }),
}))
vi.mock('@/lib/use-virtualizer-unmount-guard', () => ({
  useVirtualizerUnmountGuard: () => {},
}))
vi.mock('@/components/ui/scroll-area', () => ({
  ScrollArea: ({ children }: { children: ReactNode }) => (
    <div data-radix-scroll-area-viewport="true">{children}</div>
  ),
}))
vi.mock('@/components/ui/surface', () => ({
  DataPanel: ({ children }: { children: ReactNode }) => <div>{children}</div>,
}))
vi.mock('@/components/image-gallery', () => ({
  ImageGalleryProvider: ({ children }: { children: ReactNode }) => <>{children}</>,
}))
vi.mock('../TimelineScrollPosition', () => ({
  TimelineScrollPosition: ({ children }: { children: ReactNode }) => <>{children}</>,
}))
vi.mock('../inspector-panel', () => ({
  InspectorPanel: () => null,
  InspectorToggleButton: () => null,
}))
vi.mock('@/components/chat-stream-settings-dialog', () => ({
  ChatStreamSettingsDialog: () => null,
}))
vi.mock('../ChatSchedulingStatusButton', () => ({
  ChatSchedulingStatusButton: () => null,
}))
vi.mock('../use-maisaka-monitor', async () => {
  const { useSyncExternalStore } = await import('react')
  return {
    useMaisakaMonitorSession: () =>
      useSyncExternalStore(
        (listener) => {
          mocks.sessionListeners.add(listener)
          return () => mocks.sessionListeners.delete(listener)
        },
        () => mocks.sessionState
      ),
  }
})

import { MaisakaMonitor } from '../maisaka-monitor'

function setSessionState(partial: Partial<typeof mocks.sessionState>) {
  act(() => {
    mocks.sessionState = { ...mocks.sessionState, ...partial }
    mocks.sessionListeners.forEach((listener) => listener())
  })
}

function makePlannerEntry(id: string, cycleId: number, sessionId = 'session-a'): TimelineEntry {
  return {
    id,
    eventId: cycleId,
    type: 'planner.finalized',
    timestamp: 100 + cycleId,
    sessionId,
    data: {
      session_id: sessionId,
      cycle_id: cycleId,
      timestamp: 100 + cycleId,
      timing_gate: null,
      request: null,
      planner: {
        content: `plan-${id}`,
        reasoning: '',
        model_name: 'model-a',
        tool_calls: [],
        prompt_tokens: 10,
        completion_tokens: 5,
        total_tokens: 15,
        duration_ms: 10,
      },
      tools: [],
      final_state: { time_records: {}, agent_state: 'idle', end_detail: `done-${id}` },
    },
  }
}

function renderMonitor() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  return render(
    <QueryClientProvider client={client}>
      <MaisakaMonitor />
    </QueryClientProvider>
  )
}

describe('MaisakaMonitor roundExpansion 清理与非消息事件稳定性', () => {
  beforeEach(() => {
    mocks.messageBubbleRenders = 0
    mocks.scrollToIndex.mockClear()
    mocks.sessionListeners.clear()
    mocks.sessionState = {
      historyLoading: false,
      historyError: undefined,
      hasMoreHistory: false,
      loadOlderHistory: vi.fn(),
      timeline: [],
      selectedSession: 'session-a',
      selectedStageStatus: undefined,
      subagentTasks: [],
      clearTimeline: vi.fn(),
    }
  })

  afterEach(() => {
    cleanup()
  })

  it('切会话后重置 roundExpansion，不沿用上一会话的折叠状态', () => {
    const entryA = makePlannerEntry('evt_shared', 1, 'session-a')
    mocks.sessionState.timeline = [entryA]

    renderMonitor()

    const triggerA = screen.getByText('第 1 轮').closest('button')!
    expect(triggerA).toHaveAttribute('aria-expanded', 'true')
    fireEvent.click(triggerA)
    expect(triggerA).toHaveAttribute('aria-expanded', 'false')

    setSessionState({
      selectedSession: 'session-b',
      timeline: [makePlannerEntry('evt_b1', 1, 'session-b')],
    })

    const triggerB = screen.getByText('第 1 轮').closest('button')!
    expect(triggerB).toHaveAttribute('aria-expanded', 'true')

    // 切回原会话时先前折叠状态已被清理，重新按默认展开展示
    setSessionState({
      selectedSession: 'session-a',
      timeline: [entryA],
    })
    expect(screen.getByText('第 1 轮').closest('button')).toHaveAttribute('aria-expanded', 'true')
  })

  it('切会话后保留全局全部收起/展开偏好，仅清理单条折叠覆盖', () => {
    const entryA = makePlannerEntry('evt_pref_a', 1, 'session-a')
    mocks.sessionState.timeline = [entryA]

    renderMonitor()

    fireEvent.click(screen.getByRole('button', { name: '全部收起' }))
    expect(screen.getByText('第 1 轮').closest('button')).toHaveAttribute('aria-expanded', 'false')

    setSessionState({
      selectedSession: 'session-b',
      timeline: [makePlannerEntry('evt_pref_b', 1, 'session-b')],
    })
    expect(screen.getByText('第 1 轮').closest('button')).toHaveAttribute('aria-expanded', 'false')
    expect(screen.getByRole('button', { name: '全部展开' })).toBeInTheDocument()
  })

  it('非消息事件追加不重建 handleJumpToMessage 与 monitorMessages，不击穿已有消息节点 memo', () => {
    const msgEntry: TimelineEntry = {
      id: 'evt_msg_1',
      eventId: 1,
      type: 'message.ingested',
      timestamp: 100,
      sessionId: 'session-a',
      data: {
        event_id: 1,
        session_id: 'session-a',
        speaker_name: '张三',
        content: '你好麦麦',
        message_id: 'msg-1',
        reply_to: { message_id: 'msg-1', sender_name: '张三', content: '你好麦麦' },
        timestamp: 100,
      },
    }
    mocks.sessionState.timeline = [msgEntry]

    renderMonitor()
    expect(mocks.messageBubbleRenders).toBe(1)

    // 追加非消息事件，已挂载的 msgEntry 不应触发重渲染
    setSessionState({
      timeline: [msgEntry, makePlannerEntry('evt_plan_2', 2, 'session-a')],
    })
    expect(mocks.messageBubbleRenders).toBe(1)

    // 即使在索引变动后，稳定回调仍通过 ref 正确跳转
    setSessionState({
      timeline: [
        makePlannerEntry('evt_plan_0', 0, 'session-a'),
        msgEntry,
        makePlannerEntry('evt_plan_2', 2, 'session-a'),
      ],
    })
    fireEvent.click(screen.getByRole('button', { name: /张三.*你好麦麦/ }))
    expect(mocks.scrollToIndex).toHaveBeenCalledWith(1, { align: 'center', behavior: 'auto' })
  })

  it('同会话时间线裁剪掉旧条目时同步修剪 roundExpansion.entries', () => {
    const oldEntry = makePlannerEntry('evt_old', 1, 'session-a')
    const keepEntry = makePlannerEntry('evt_keep', 2, 'session-a')
    mocks.sessionState.timeline = [oldEntry, keepEntry]

    renderMonitor()
    const triggers = screen.getAllByText(/第 \d+ 轮/).map((el) => el.closest('button')!)
    fireEvent.click(triggers[0])
    expect(triggers[0]).toHaveAttribute('aria-expanded', 'false')

    // oldEntry 从时间线淘汰
    setSessionState({ timeline: [keepEntry] })
    // 即使同 id 再次出现，也不应残留旧折叠态
    setSessionState({ timeline: [oldEntry, keepEntry] })
    const refreshedTriggers = screen.getAllByText(/第 \d+ 轮/).map((el) => el.closest('button')!)
    expect(refreshedTriggers[0]).toHaveAttribute('aria-expanded', 'true')
  })
})
