import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { ExpressionReviewer } from '../expression-reviewer'
import * as expressionApi from '@/lib/expression-api'
import type { BatchReviewResponse, Expression } from '@/types/expression'

const toastMock = vi.fn()

vi.mock('@/hooks/use-toast', () => ({
  toast: (...args: unknown[]) => toastMock(...args),
  useToast: () => ({ toast: toastMock }),
}))

vi.mock('@/lib/expression-api', () => ({
  getReviewStats: vi.fn(),
  getReviewList: vi.fn(),
  batchReviewExpressions: vi.fn(),
  getChatList: vi.fn(),
}))

function makeExpression(id: number, overrides: Partial<Expression> = {}): Expression {
  return {
    id,
    situation: `场景-${id}`,
    style: `表达方式-${id}`,
    last_active_time: 1_700_000_000 + id,
    chat_id: 'chat-1',
    chat_name: '测试群',
    create_date: 1_700_000_000,
    checked: true,
    modified_by: 'user',
    ...overrides,
  }
}

describe('ExpressionReviewer 快速审核模式', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(expressionApi.getChatList).mockResolvedValue([])
    vi.mocked(expressionApi.getReviewStats).mockResolvedValue({
      total: 150,
      unchecked: 2,
      passed: 120,
      ai_checked: 20,
      user_checked: 100,
    })
    vi.mocked(expressionApi.batchReviewExpressions).mockResolvedValue({
      success: true,
      total: 1,
      succeeded: 1,
      failed: 0,
      results: [{ id: 1, success: true, message: 'ok' }],
    })
  })

  afterEach(() => {
    cleanup()
    vi.useRealTimers()
  })

  it('passed 模式使用递增 page 分页而非 60 条 exclude_ids 滑窗，可连续跳过并浏览第 80 条之后的数据', async () => {
    const passedTotal = 120
    vi.mocked(expressionApi.getReviewList).mockImplementation(async (params) => {
      if (params.filter_type === 'unchecked') {
        return {
          success: true,
          total: 2,
          page: params.page ?? 1,
          page_size: params.page_size ?? 20,
          data: [makeExpression(1, { checked: false }), makeExpression(2, { checked: false })],
        }
      }
      const page = params.page ?? 1
      const pageSize = params.page_size ?? 20
      const startId = 1001 + (page - 1) * pageSize
      const remaining = Math.max(0, passedTotal - (page - 1) * pageSize)
      const count = Math.min(pageSize, remaining)
      return {
        success: true,
        total: passedTotal,
        page,
        page_size: pageSize,
        data: Array.from({ length: count }, (_, idx) => makeExpression(startId + idx)),
      }
    })

    const user = userEvent.setup()
    render(<ExpressionReviewer embedded open mode="quick" />)

    await screen.findByText('表达方式-1')

    await user.click(screen.getByRole('tab', { name: /已通过/ }))
    await screen.findByText('表达方式-1001')

    // 连续按 ArrowDown 跳过前 95 条（跨越第 80 条边界并触发第 2~6 页加载）
    for (let step = 0; step < 95; step += 1) {
      await act(async () => {
        fireEvent.keyDown(window, { key: 'ArrowDown' })
        await Promise.resolve()
      })
    }

    await waitFor(() => {
      expect(screen.getByText('表达方式-1096')).toBeInTheDocument()
      expect(
        vi
          .mocked(expressionApi.getReviewList)
          .mock.calls.filter(([params]) => params.filter_type === 'passed')
      ).toHaveLength(6)
    })

    const passedCalls = vi
      .mocked(expressionApi.getReviewList)
      .mock.calls.map(([params]) => params)
      .filter((params) => params.filter_type === 'passed')

    expect(passedCalls.map((params) => params.page)).toEqual([1, 2, 3, 4, 5, 6])
    for (const params of passedCalls) {
      expect(params.order).toBe('latest')
      expect(params.exclude_ids).toBeUndefined()
    }
    expect(screen.getByText('96 / 120')).toBeInTheDocument()
  })

  it('切换 quickFilterType 时会清理待执行的审核动画定时器，不触发旧条目移除或过时 toast', async () => {
    vi.useFakeTimers()
    vi.mocked(expressionApi.getReviewList).mockImplementation(async (params) => {
      if (params.filter_type === 'passed') {
        return {
          success: true,
          total: 1,
          page: 1,
          page_size: 20,
          data: [makeExpression(2001)],
        }
      }
      return {
        success: true,
        total: 1,
        page: 1,
        page_size: 20,
        data: [makeExpression(1001, { checked: false })],
      }
    })

    let resolveBatch!: (value: BatchReviewResponse) => void
    vi.mocked(expressionApi.batchReviewExpressions).mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveBatch = resolve as typeof resolveBatch
        })
    )

    render(<ExpressionReviewer embedded open mode="quick" />)

    await act(async () => {
      await Promise.resolve()
      await Promise.resolve()
    })
    expect(screen.getByText('表达方式-1001')).toBeInTheDocument()

    // 在 unchecked 发起审核并切到 passed，再让旧请求迟到返回
    await act(async () => {
      fireEvent.keyDown(window, { key: 'ArrowRight' })
    })

    const passedTab = screen.getByRole('tab', { name: /已通过/ })
    await act(async () => {
      fireEvent.mouseDown(passedTab)
      fireEvent.click(passedTab)
      await Promise.resolve()
      await Promise.resolve()
    })
    expect(screen.getByText('表达方式-2001')).toBeInTheDocument()

    await act(async () => {
      resolveBatch({
        success: true,
        total: 1,
        succeeded: 1,
        failed: 0,
        results: [{ id: 1001, success: true, message: 'ok' }],
      })
      vi.advanceTimersByTime(500)
      await Promise.resolve()
    })

    expect(toastMock).not.toHaveBeenCalled()
    expect(screen.getByText('表达方式-2001')).toBeInTheDocument()
  })
})
