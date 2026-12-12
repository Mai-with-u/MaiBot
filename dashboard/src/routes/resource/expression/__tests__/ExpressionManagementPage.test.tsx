import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, expect, it, vi } from 'vitest'

import { getExpressionList } from '@/lib/expression-api'

import { ExpressionManagementPage } from '../index'

vi.mock('@/lib/expression-api', () => ({
  getExpressionList: vi.fn(),
  getChatList: async () => [],
  getExpressionGroups: async () => [],
  getExpressionStats: async () => ({ total: 0, recent_7days: 0 }),
  getReviewStats: async () => ({ unchecked: 0 }),
}))

afterEach(cleanup)

it('表达列表读取失败时展示错误，重试成功后才能显示空列表', async () => {
  const user = userEvent.setup()
  vi.mocked(getExpressionList)
    .mockRejectedValueOnce(new Error('读取表达失败'))
    .mockResolvedValueOnce({ success: true, page: 1, page_size: 20, total: 0, data: [] })
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(
    <QueryClientProvider client={client}>
      <ExpressionManagementPage />
    </QueryClientProvider>
  )

  expect(await screen.findByRole('alert')).toHaveTextContent('读取表达失败')
  expect(screen.queryByText('暂无数据')).not.toBeInTheDocument()
  await user.click(screen.getByRole('button', { name: '重试' }))
  await screen.findAllByText('暂无数据')
  expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  expect(getExpressionList).toHaveBeenCalledTimes(2)
})
