import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import type { ReactNode } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { TooltipProvider } from '@/components/ui/tooltip'
import { controlHostBot } from '@/host/api'
import { setHostRuntime, type HostRuntime } from '@/host/state'
import type { ChatStream } from '@/lib/chat-management-api'
import { backendApi } from '@/lib/http'
import i18n from '@/i18n'

import { ObservationConversations } from '../ObservationConversations'
import { ObservationSidebar } from '../ObservationSidebar'

const triggerRestart = vi.hoisted(() => vi.fn())
const chatInfoState = vi.hoisted(() => ({
  current: { bot_name: '小满', bot_qq: '10001' } as { bot_name: string; bot_qq: string | null },
}))

vi.mock('@tanstack/react-router', () => ({
  useNavigate: () => vi.fn(),
  useRouterState: (options?: {
    select?: (state: { location: { pathname: string; searchStr: string } }) => unknown
  }) => {
    const state = { location: { pathname: '/', searchStr: '' } }
    return options?.select ? options.select(state) : state
  },
  Link: ({ children, to }: { children?: ReactNode; to?: string }) => <a href={to}>{children}</a>,
}))

vi.mock('@/lib/http', () => ({
  backendApi: {
    get: vi.fn(),
    post: vi.fn(),
  },
}))

vi.mock('@/lib/restart-context', () => ({
  RestartProvider: ({ children }: { children: ReactNode }) => children,
  useRestart: () => ({
    triggerRestart,
    isRestarting: false,
    state: { status: 'idle', progress: 0, elapsedTime: 0, checkAttempts: 0, maxAttempts: 60 },
    resetState: vi.fn(),
    retryHealthCheck: vi.fn(),
  }),
}))

vi.mock('@/host/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/host/api')>()
  return {
    ...actual,
    controlHostBot: vi.fn(),
    getHostUpdate: async () => ({ local: { version: '1.0.0', commit: 'abc' } }),
    checkHostUpdate: async () => ({
      local: { version: '1.0.0', commit: 'abc' },
      latest_commit: 'abc',
    }),
  }
})

vi.mock('@/routes/monitor/use-maisaka-monitor', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/routes/monitor/use-maisaka-monitor')>()
  return {
    ...actual,
    useMaisakaMonitorOverview: () => ({
      sessions: new Map(),
      stageStatuses: new Map(),
      latestMessages: new Map(),
    }),
  }
})

vi.mock('@/components/ui/virtual-list', () => ({
  VirtualList: ({
    items,
    renderItem,
    getKey,
  }: {
    items: unknown[]
    renderItem: (item: never) => ReactNode
    getKey: (item: never) => string
  }) => (
    <div>
      {items.map((item) => (
        <div key={getKey(item as never)}>{renderItem(item as never)}</div>
      ))}
    </div>
  ),
}))

const observedStream: ChatStream = {
  id: 1,
  session_id: 'sess-night',
  display_name: '夜谈群',
  chat_type: 'group',
  target_id: 'g1',
  platform: 'qq',
  account_id: null,
  scope: null,
  user_id: null,
  user_nickname: null,
  user_cardname: null,
  group_id: 'g1',
  group_name: '夜谈群',
  message_count: 3,
  expression_count: 0,
  jargon_count: 0,
  created_at: 1,
  last_active_at: 2,
  latest_message: '',
  latest_message_at: null,
}

const standaloneHost: HostRuntime = {
  host: false,
  authenticated: false,
  selected_bot_id: null,
  selected_bot_running: false,
  bots: [],
}

function renderWithProviders(node: ReactNode) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  })
  return render(
    <QueryClientProvider client={client}>
      <TooltipProvider>{node}</TooltipProvider>
    </QueryClientProvider>
  )
}

describe('观察侧栏昵称与重启入口', () => {
  beforeEach(async () => {
    localStorage.setItem('maibot-locale', 'zh')
    await i18n.changeLanguage('zh')
    setHostRuntime(standaloneHost)
    vi.mocked(backendApi.get).mockImplementation(async (url: string) => {
      if (url === '/api/chat/info') return chatInfoState.current
      if (url === '/api/chat/sessions') return { sessions: [observedStream] }
      return {}
    })
    vi.mocked(controlHostBot).mockResolvedValue({
      status: 'running',
      bot_id: 'bot-1',
    } as Awaited<ReturnType<typeof controlHostBot>>)
    triggerRestart.mockReset()
  })

  afterEach(() => {
    cleanup()
    setHostRuntime(standaloneHost)
  })

  it('本地条目和分组标题跟随 /api/chat/info 的 bot_name，空白时回退麦麦', async () => {
    chatInfoState.current = { bot_name: '小满', bot_qq: '10001' }
    const { unmount } = renderWithProviders(<ObservationConversations collapsed={false} />)

    expect(await screen.findByText('小满')).toBeInTheDocument()
    expect(screen.getByText('小满的聊天流')).toBeInTheDocument()
    expect(document.body).not.toHaveTextContent('麦麦')

    unmount()
    chatInfoState.current = { bot_name: '', bot_qq: '10001' }
    renderWithProviders(<ObservationConversations collapsed={false} />)

    expect(await screen.findByText('麦麦的聊天流')).toBeInTheDocument()
    expect(screen.getByText('麦麦')).toBeInTheDocument()
  })

  it('非宿主模式确认后调用 triggerRestart，宿主模式确认后重启选中 Bot', async () => {
    const user = userEvent.setup()
    const { unmount } = renderWithProviders(
      <ObservationSidebar
        collapsed={false}
        settingsItems={[]}
        onOpenSearch={vi.fn()}
        onToggleCollapsed={vi.fn()}
      />
    )

    await user.click(screen.getByRole('button', { name: '重启麦麦' }))
    expect(
      await screen.findByText('重启期间会短暂断开连接并重新加载配置，确定现在重启吗？')
    ).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '确认重启' }))
    expect(triggerRestart).toHaveBeenCalledTimes(1)
    expect(controlHostBot).not.toHaveBeenCalled()

    unmount()
    triggerRestart.mockClear()
    vi.mocked(controlHostBot).mockClear()
    setHostRuntime({
      host: true,
      authenticated: true,
      selected_bot_id: 'bot-1',
      selected_bot_running: false,
      bots: [],
    })
    renderWithProviders(
      <ObservationSidebar
        collapsed={false}
        settingsItems={[]}
        onOpenSearch={vi.fn()}
        onToggleCollapsed={vi.fn()}
      />
    )

    await user.click(screen.getByRole('button', { name: '重启麦麦' }))
    await user.click(await screen.findByRole('button', { name: '确认重启' }))
    expect(controlHostBot).toHaveBeenCalledTimes(1)
    expect(controlHostBot).toHaveBeenCalledWith('bot-1', 'restart')
    expect(triggerRestart).not.toHaveBeenCalled()
  })
})
