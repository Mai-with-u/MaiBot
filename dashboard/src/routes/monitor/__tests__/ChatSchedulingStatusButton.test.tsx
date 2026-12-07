import type { ReactNode } from 'react'

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it, vi } from 'vitest'

import type { ChatSchedulingStatus } from '@/lib/chat-management-api'
import { getChatSchedulingStatus } from '@/lib/chat-management-api'

import { ChatSchedulingStatusButton } from '../ChatSchedulingStatusButton'

vi.mock('@/lib/chat-management-api', () => ({
  getChatSchedulingStatus: vi.fn(),
}))

afterEach(() => {
  cleanup()
})

const groupStatus: ChatSchedulingStatus = {
  mode: 'group',
  configured_frequency: 0.5,
  effective_frequency: 0.5,
  adjustment: 1,
  paused: false,
  group_status: {
    view_probability: 0.25,
    completed_rounds: 0,
    round_limit: 8,
    round_debt: 0,
    silence: 'unscheduled',
  },
}

function renderButton() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  )
  return render(<ChatSchedulingStatusButton sessionId="session-group" />, { wrapper })
}

describe('ChatSchedulingStatusButton', () => {
  it('按钮显示查看概率，展开详情后显示查看频率设置', async () => {
    vi.mocked(getChatSchedulingStatus).mockResolvedValue(groupStatus)
    const user = userEvent.setup()
    renderButton()

    await user.click(await screen.findByRole('button', { name: '查看概率 25.0%，查看回复详情' }))

    expect(screen.getByText('查看频率设置')).toBeInTheDocument()
    expect(screen.getByText('0.5')).toBeInTheDocument()
    expect(screen.queryByText(/查看消息概率/)).not.toBeInTheDocument()
  })
})
