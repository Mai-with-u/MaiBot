import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen } from '@testing-library/react'
import type { ReactNode } from 'react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { TooltipProvider } from '@/components/ui/tooltip'
import i18n from '@/i18n'
import { backendApi } from '@/lib/http'
import { RestartProvider } from '@/lib/restart-context'

import { ObservationHome } from '../ObservationHome'

vi.mock('@tanstack/react-router', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@tanstack/react-router')>()
  return {
    ...actual,
    useNavigate: () => vi.fn(),
    Link: ({ children, to }: { children?: ReactNode; to?: string }) => <a href={to}>{children}</a>,
  }
})

vi.mock('@/lib/http', () => ({
  backendApi: {
    get: vi.fn(),
    post: vi.fn(),
  },
}))

const modelStats = [
  {
    model_name: 'embed-cheap',
    request_count: 500,
    total_cost: 0.05,
    total_tokens: 0,
    input_tokens: 0,
    output_tokens: 0,
    cache_hit_tokens: 0,
    cache_miss_tokens: 0,
    cache_hit_rate: null,
    avg_response_time: 0,
  },
  {
    model_name: 'chat-main',
    request_count: 10,
    total_cost: 4.95,
    total_tokens: 0,
    input_tokens: 0,
    output_tokens: 0,
    cache_hit_tokens: 0,
    cache_miss_tokens: 0,
    cache_hit_rate: null,
    avg_response_time: 0,
  },
]

const dashboardPath = '/api/webui/statistics/dashboard'
const dashboardData = {
  summary: null,
  model_stats: modelStats,
  hourly_data: [],
  daily_data: [],
  recent_activity: [],
}

function renderHome() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  })
  return render(
    <QueryClientProvider client={client}>
      <RestartProvider>
        <TooltipProvider>
          <ObservationHome />
        </TooltipProvider>
      </RestartProvider>
    </QueryClientProvider>
  )
}

describe('ObservationHome 模型花费分布', () => {
  beforeEach(async () => {
    localStorage.setItem('maibot-locale', 'zh')
    localStorage.removeItem('maibot-observation-home-layout')
    await i18n.changeLanguage('zh')
    vi.mocked(backendApi.get).mockImplementation(async (path) => {
      if (path === dashboardPath) return dashboardData
      throw new Error('offline')
    })
    vi.stubGlobal(
      'fetch',
      vi.fn(() => Promise.reject(new Error('offline')))
    )
  })

  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('按 total_cost 降序展示前几名，柱宽与百分比都按花费而不是调用次数', async () => {
    const { container } = renderHome()
    await screen.findByText('chat-main')
    const row0 = container.querySelector('[data-observation-model-row="0"]')
    const row1 = container.querySelector('[data-observation-model-row="1"]')
    const bar0 = container.querySelector('[data-model-index="0"]') as HTMLElement | null
    const bar1 = container.querySelector('[data-model-index="1"]') as HTMLElement | null

    expect(row0).toHaveTextContent('chat-main')
    expect(row0).toHaveTextContent('99.0%')
    expect(row1).toHaveTextContent('embed-cheap')
    expect(row1).toHaveTextContent('1.0%')
    expect(bar0).not.toBeNull()
    expect(bar1).not.toBeNull()
    expect(Number(bar0?.style.flexGrow)).toBeGreaterThan(Number(bar1?.style.flexGrow))
  })

  it('切换时间范围只重拉仪表盘统计', async () => {
    const user = userEvent.setup()
    renderHome()
    await screen.findByText('chat-main')
    const statusCalls = () =>
      vi.mocked(backendApi.get).mock.calls.filter((call) => call[0] === '/api/webui/system/status')
        .length
    const statusCount = statusCalls()

    await user.click(screen.getByRole('radio', { name: '7D' }))
    expect(backendApi.get).toHaveBeenCalledWith(dashboardPath, { query: { hours: 168 } })
    expect(statusCalls()).toBe(statusCount)
  })

  it('30D 请求 720 小时，失败时显示错误并允许原地重试', async () => {
    let attempts = 0
    vi.mocked(backendApi.get).mockImplementation(async (path, options) => {
      if (path !== dashboardPath) throw new Error('offline')
      if (options?.query?.hours === 720 && ++attempts === 1) throw new Error('统计接口暂不可用')
      return dashboardData
    })
    const user = userEvent.setup()
    renderHome()
    await screen.findByText('chat-main')
    await user.click(screen.getByRole('radio', { name: '30D' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('统计接口暂不可用')
    expect(screen.queryByText('chat-main')).toBeNull()
    await user.click(screen.getByRole('button', { name: '重试' }))
    await screen.findByText('chat-main')
    expect(screen.queryByRole('alert')).toBeNull()
    expect(attempts).toBe(2)
  })
})
