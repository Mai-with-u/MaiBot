import { act, render, renderHook, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { Component, type ReactNode } from 'react'

import { RestartProvider, useRestart } from '../restart-context'
import { restartMaiBot } from '../system-api'

// 重启 API 由 system-api 单测覆盖，这里只关心它是否被调用/其结果如何驱动状态机
vi.mock('../system-api', () => ({
  restartMaiBot: vi.fn(),
}))

const restartMock = vi.mocked(restartMaiBot)

// 健康检查走原生 fetch（不经过 @/lib/http），用全局桩接管
const fetchMock = vi.fn<typeof fetch>()

const renderRestart = () =>
  renderHook(() => useRestart(), {
    wrapper: ({ children }: { children: ReactNode }) => <RestartProvider>{children}</RestartProvider>,
  })

// 内联错误边界：React 19 下 render 抛错不再同步向外抛，改用边界捕获断言
class Boundary extends Component<{ children: ReactNode }, { message: string | null }> {
  state: { message: string | null } = { message: null }

  static getDerivedStateFromError(error: Error) {
    return { message: error.message }
  }

  render() {
    if (this.state.message) {
      return <div data-testid="boundary-message">{this.state.message}</div>
    }
    return this.props.children
  }
}

beforeEach(() => {
  vi.stubGlobal('fetch', fetchMock)
  restartMock.mockReset()
  fetchMock.mockReset()
  restartMock.mockResolvedValue({ success: true, message: 'ok' })
})

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

describe('useRestart', () => {
  it('在 Provider 外使用时抛出错误', () => {
    vi.spyOn(console, 'error').mockImplementation(() => {})

    const ContextReader = () => {
      useRestart()
      return null
    }
    render(
      <Boundary>
        <ContextReader />
      </Boundary>
    )

    expect(screen.getByTestId('boundary-message')).toHaveTextContent(
      'useRestart must be used within a RestartProvider'
    )
  })

  it('初始状态为 idle 且 context value 引用稳定', () => {
    const { result, rerender } = renderRestart()
    const initialValue = result.current

    expect(result.current.state).toEqual({
      status: 'idle',
      elapsedTime: 0,
      checkAttempts: 0,
      maxAttempts: 60,
    })
    expect(result.current.isRestarting).toBe(false)

    rerender()
    expect(result.current).toBe(initialValue)
  })
})

describe('triggerRestart', () => {
  it('调用重启 API 并进入 restarting 状态，进行中重复触发会被忽略', async () => {
    vi.useFakeTimers()
    const { result } = renderRestart()

    await act(async () => {
      await result.current.triggerRestart()
    })
    await act(async () => {
      await result.current.triggerRestart()
    })

    expect(restartMock).toHaveBeenCalledTimes(1)
    expect(result.current.state.status).toBe('restarting')
    expect(result.current.isRestarting).toBe(true)
  })

  it('计时器按秒累加并在健康检查期间推进状态', async () => {
    vi.useFakeTimers()
    fetchMock.mockRejectedValue(new TypeError('服务尚未恢复'))
    const { result } = renderRestart()

    await act(async () => {
      await result.current.triggerRestart()
    })

    await act(async () => {
      await vi.advanceTimersByTimeAsync(1000)
    })
    expect(result.current.state.elapsedTime).toBe(1)

    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000)
    })
    expect(result.current.state.elapsedTime).toBe(3)
    expect(result.current.state.status).toBe('checking')
    expect(result.current.state.checkAttempts).toBe(1)
  })
})

describe('健康检查', () => {
  it('以 GET + include 凭据检查 /api/webui/system/status，成功后进入 success', async () => {
    vi.useFakeTimers()
    fetchMock.mockResolvedValue({ ok: true } as Response)
    const { result } = renderRestart()

    await act(async () => {
      await result.current.triggerRestart()
    })
    await act(async () => {
      await vi.advanceTimersByTimeAsync(3000)
    })

    expect(fetchMock).toHaveBeenCalledWith(
      '/api/webui/system/status',
      expect.objectContaining({
        method: 'GET',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
      })
    )
    expect(result.current.state.status).toBe('success')
  })

  it('检查持续失败达到上限后置为 failed，并支持 retryHealthCheck 恢复成功', async () => {
    vi.useFakeTimers()
    fetchMock.mockRejectedValue(new TypeError('网络不可达'))
    const { result } = renderRestart()

    await act(async () => {
      await result.current.triggerRestart()
    })

    // 3s 初始等待 + 59 * 2s 间隔完成 60 次检查
    await act(async () => {
      await vi.advanceTimersByTimeAsync(3000 + 59 * 2000)
    })
    expect(result.current.state.status).toBe('failed')
    expect(result.current.state.checkAttempts).toBe(60)
    expect(result.current.state.error).toBe('健康检查超时 (60/60)')

    // 服务恢复后重试：立刻发起检查并成功
    fetchMock.mockResolvedValue({ ok: true } as Response)
    await act(async () => {
      result.current.retryHealthCheck()
      await vi.advanceTimersByTimeAsync(0)
    })
    expect(result.current.state.status).toBe('success')
    expect(result.current.state.error).toBeUndefined()
  })

  it('组件卸载时通过单个 AbortController 取消在途等待与健康检查', async () => {
    vi.useFakeTimers()
    fetchMock.mockResolvedValue({ ok: true } as Response)
    const { result, unmount } = renderRestart()

    await act(async () => {
      await result.current.triggerRestart()
    })
    unmount()

    await act(async () => {
      await vi.advanceTimersByTimeAsync(10000)
    })
    expect(fetchMock).not.toHaveBeenCalled()
  })
})
