/**
 * 重启管理 Context
 *
 * 提供全局的重启状态管理和触发能力
 * 使用方式：
 *   const { triggerRestart, isRestarting } = useRestart()
 *   triggerRestart() // 触发重启
 */
/* eslint-disable react-refresh/only-export-components -- Provider 与配套 hook 同文件导出 */

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactElement,
  type ReactNode,
} from 'react'
import { restartMaiBot } from './system-api'
import { resolveApiPath } from './api-base'

// ============ 类型定义 ============

export type RestartStatus = 'idle' | 'restarting' | 'checking' | 'success' | 'failed'

export interface RestartState {
  status: RestartStatus
  elapsedTime: number
  checkAttempts: number
  maxAttempts: number
  error?: string
}

export interface RestartContextValue {
  /** 当前重启状态 */
  state: RestartState
  /** 是否正在重启中（任何非 idle 状态） */
  isRestarting: boolean
  /** 触发重启 */
  triggerRestart: () => Promise<void>
  /** 手动开始健康检查（用于重试） */
  retryHealthCheck: () => void
}

// ============ 配置常量 ============

const HEALTH_CHECK_URL = '/api/webui/system/status'

const CONFIG = {
  /** 重启 API 超时（毫秒），超时也视为服务已关闭并继续健康检查 */
  API_TIMEOUT: 5000,
  /** 初始等待时间（毫秒），给后端重启时间 */
  INITIAL_DELAY: 3000,
  /** 健康检查间隔（毫秒） */
  CHECK_INTERVAL: 2000,
  /** 健康检查超时（毫秒） */
  CHECK_TIMEOUT: 3000,
  /** 最大检查次数 */
  MAX_ATTEMPTS: 60,
  /** 成功后跳转延迟（毫秒） */
  SUCCESS_REDIRECT_DELAY: 1500,
} as const

// ============ 异步控制辅助 ============

function abortableDelay(ms: number, signal: AbortSignal): Promise<boolean> {
  if (signal.aborted) return Promise.resolve(false)
  return new Promise((resolve) => {
    const onAbort = () => {
      clearTimeout(timer)
      resolve(false)
    }
    const timer = setTimeout(() => {
      signal.removeEventListener('abort', onAbort)
      resolve(true)
    }, ms)
    signal.addEventListener('abort', onAbort, { once: true })
  })
}

function startElapsedTimer(signal: AbortSignal, onTick: () => void): () => void {
  const intervalId = setInterval(() => {
    if (!signal.aborted) onTick()
  }, 1000)
  const stop = () => {
    clearInterval(intervalId)
    signal.removeEventListener('abort', stop)
  }
  signal.addEventListener('abort', stop, { once: true })
  return stop
}

async function checkHealth(signal: AbortSignal): Promise<boolean> {
  const controller = new AbortController()
  const onParentAbort = () => controller.abort()
  signal.addEventListener('abort', onParentAbort, { once: true })
  const timeoutId = setTimeout(() => controller.abort(), CONFIG.CHECK_TIMEOUT)
  try {
    const response = await fetch(await resolveApiPath(HEALTH_CHECK_URL), {
      method: 'GET',
      headers: { 'Content-Type': 'application/json' },
      credentials: 'include',
      signal: controller.signal,
    })
    return response.ok
  } catch {
    // 网络错误、超时等都视为服务不可用，这是正常的
    return false
  } finally {
    clearTimeout(timeoutId)
    signal.removeEventListener('abort', onParentAbort)
  }
}

// ============ Context ============

const RestartContext = createContext<RestartContextValue | null>(null)

// ============ Provider ============

interface RestartProviderProps {
  children: ReactNode
}

export function RestartProvider({ children }: RestartProviderProps): ReactElement {
  const [state, setState] = useState<RestartState>({
    status: 'idle',
    elapsedTime: 0,
    checkAttempts: 0,
    maxAttempts: CONFIG.MAX_ATTEMPTS,
  })

  const abortControllerRef = useRef<AbortController | null>(null)
  const statusRef = useRef<RestartStatus>('idle')

  const resetController = useCallback(() => {
    abortControllerRef.current?.abort()
    const controller = new AbortController()
    abortControllerRef.current = controller
    return controller
  }, [])

  useEffect(() => {
    return () => {
      abortControllerRef.current?.abort()
      abortControllerRef.current = null
    }
  }, [])

  const runHealthChecks = useCallback(async (signal: AbortSignal, stopElapsed: () => void) => {
    for (let attempt = 1; attempt <= CONFIG.MAX_ATTEMPTS; attempt += 1) {
      if (signal.aborted) return
      statusRef.current = 'checking'
      setState((prev) => ({
        ...prev,
        status: 'checking',
        checkAttempts: attempt,
        error: undefined,
      }))

      const isHealthy = await checkHealth(signal)
      if (signal.aborted) return

      if (isHealthy) {
        stopElapsed()
        statusRef.current = 'success'
        setState((prev) => ({ ...prev, status: 'success' }))
        if (await abortableDelay(CONFIG.SUCCESS_REDIRECT_DELAY, signal)) {
          // 重启后重新加载页面，清空旧连接并检查登录状态。
          window.location.href = '/auth'
        }
        return
      }

      if (attempt >= CONFIG.MAX_ATTEMPTS) {
        stopElapsed()
        statusRef.current = 'failed'
        const error = `健康检查超时 (${attempt}/${CONFIG.MAX_ATTEMPTS})`
        setState((prev) => ({ ...prev, status: 'failed', error }))
        return
      }

      if (!(await abortableDelay(CONFIG.CHECK_INTERVAL, signal))) return
    }
  }, [])

  const retryHealthCheck = useCallback(() => {
    const { signal } = resetController()
    const stopElapsed = startElapsedTimer(signal, () => {
      setState((prev) => ({ ...prev, elapsedTime: prev.elapsedTime + 1 }))
    })
    void runHealthChecks(signal, stopElapsed)
  }, [resetController, runHealthChecks])

  const triggerRestart = useCallback(async () => {
    if (statusRef.current !== 'idle' && statusRef.current !== 'failed') {
      return
    }

    const { signal } = resetController()
    statusRef.current = 'restarting'
    setState({
      status: 'restarting',
      elapsedTime: 0,
      checkAttempts: 0,
      maxAttempts: CONFIG.MAX_ATTEMPTS,
    })

    try {
      // 重启 API 可能不返回响应（服务立即关闭），超时也视为已触发重启
      await Promise.race([restartMaiBot(), abortableDelay(CONFIG.API_TIMEOUT, signal)])
    } catch {
      // API 调用失败也是正常的（服务已关闭），继续健康检查
    }
    if (signal.aborted) return

    const stopElapsed = startElapsedTimer(signal, () => {
      setState((prev) => ({ ...prev, elapsedTime: prev.elapsedTime + 1 }))
    })

    void (async () => {
      if (!(await abortableDelay(CONFIG.INITIAL_DELAY, signal))) return
      await runHealthChecks(signal, stopElapsed)
    })()
  }, [resetController, runHealthChecks])

  const contextValue = useMemo<RestartContextValue>(
    () => ({
      state,
      isRestarting: state.status !== 'idle',
      triggerRestart,
      retryHealthCheck,
    }),
    [state, triggerRestart, retryHealthCheck]
  )

  return <RestartContext value={contextValue}>{children}</RestartContext>
}

// ============ Hook ============

export function useRestart(): RestartContextValue {
  const context = useContext(RestartContext)
  if (!context) {
    throw new Error('useRestart must be used within a RestartProvider')
  }
  return context
}
