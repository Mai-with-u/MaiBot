import { fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import type { RestartContextValue, RestartState } from '@/lib/restart-context'

import { RestartOverlay } from '../restart-overlay'

// t 在 vi.mock 工厂内建一次，保持稳定引用；带插值参数时拼接 current/max 便于断言
vi.mock('react-i18next', () => {
  const t = (key: string, opts?: Record<string, unknown>) =>
    opts && 'current' in opts ? `${key} ${String(opts.current)}/${String(opts.max)}` : key
  return {
    useTranslation: () => ({ t, i18n: { language: 'zh-CN' } }),
  }
})

const { useRestartMock } = vi.hoisted(() => ({
  useRestartMock: vi.fn(),
}))

vi.mock('@/lib/restart-context', () => ({
  useRestart: useRestartMock,
}))

const makeState = (overrides: Partial<RestartState> = {}): RestartState => ({
  status: 'restarting',
  elapsedTime: 65,
  checkAttempts: 0,
  maxAttempts: 60,
  ...overrides,
})

const makeContext = (
  state: RestartState,
  overrides: Partial<RestartContextValue> = {}
): RestartContextValue => ({
  state,
  isRestarting: state.status !== 'idle',
  triggerRestart: vi.fn(),
  retryHealthCheck: vi.fn(),
  ...overrides,
})

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

describe('RestartOverlay', () => {
  it('idle 状态不渲染任何内容', () => {
    useRestartMock.mockReturnValue(makeContext(makeState({ status: 'idle' })))

    const { container } = render(<RestartOverlay />)
    expect(container).toBeEmptyDOMElement()
  })

  it('restarting 状态显示标题、描述、提示与已用时间', () => {
    useRestartMock.mockReturnValue(
      makeContext(makeState({ status: 'restarting', elapsedTime: 65 }))
    )

    render(<RestartOverlay />)

    expect(screen.getByText('restart.restarting')).toBeInTheDocument()
    expect(screen.getByText('restart.restartingDesc')).toBeInTheDocument()
    expect(screen.getByText('restart.restartingTip')).toBeInTheDocument()
    // 65 秒格式化为 1:05
    expect(screen.getByText('restart.elapsed 1:05')).toBeInTheDocument()
  })

  it('checking 状态描述包含当前检查次数', () => {
    useRestartMock.mockReturnValue(makeContext(makeState({ status: 'checking', checkAttempts: 3 })))

    render(<RestartOverlay />)

    expect(screen.getByText('restart.checking')).toBeInTheDocument()
    expect(screen.getByText('restart.checkingDesc 3/60')).toBeInTheDocument()
  })

  it('success 状态显示成功文案', () => {
    useRestartMock.mockReturnValue(makeContext(makeState({ status: 'success' })))

    render(<RestartOverlay />)

    expect(screen.getByText('restart.success')).toBeInTheDocument()
    expect(screen.getByText('restart.successTip')).toBeInTheDocument()
  })

  it('failed 状态隐藏已用时间，重试按钮调用 retryHealthCheck', () => {
    const retryHealthCheck = vi.fn()
    useRestartMock.mockReturnValue(
      makeContext(makeState({ status: 'failed', error: '健康检查超时 (60/60)' }), {
        retryHealthCheck,
      })
    )

    render(<RestartOverlay />)

    expect(screen.getByText('restart.failed')).toBeInTheDocument()
    expect(screen.getByText('restart.failedTip')).toBeInTheDocument()
    expect(screen.queryByText(/restart\.elapsed/)).not.toBeInTheDocument()

    expect(screen.getByRole('button', { name: 'restart.refreshPage' })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'restart.retryCheck' }))
    expect(retryHealthCheck).toHaveBeenCalledTimes(1)
  })
})
