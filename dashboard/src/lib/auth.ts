/**
 * 认证流程工具：登出与认证状态探测。
 *
 * 走 authApi 实例（携带 Cookie 但 401 不跳转）——
 * 在这两个场景里 401 / 未认证是正常业务结果，不应触发整页跳转。
 */
import { ApiError, authApi, requireSuccess, type SuccessEnvelope } from '@/lib/http'

export interface SetupStatus {
  token_source?: string
  requires_custom_token?: boolean
  is_first_setup?: boolean
}

export interface AuthStatus extends SetupStatus {
  authenticated: boolean
}

/** 登出成功后跳转到登录页。 */
export async function logout(): Promise<void> {
  const result = await authApi.post<SuccessEnvelope>('/api/webui/auth/logout')
  requireSuccess(result, '登出失败')
  window.location.href = '/auth'
}

/** 检查当前认证状态。 */
export async function checkAuthStatus(signal?: AbortSignal): Promise<boolean> {
  return (await getAuthStatus(signal)).authenticated
}

/**
 * 一次获取认证状态、首次配置状态和 Token 来源。
 * 使用 AbortController 同时处理超时和外部取消，兼容缺少 AbortSignal.any 的浏览器。
 */
export async function getAuthStatus(signal?: AbortSignal): Promise<AuthStatus> {
  const controller = new AbortController()
  const abort = () => controller.abort(signal?.reason)
  if (signal?.aborted) {
    abort()
  } else {
    signal?.addEventListener('abort', abort, { once: true })
  }
  const timeout = setTimeout(() => {
    controller.abort(new DOMException('认证请求超时', 'TimeoutError'))
  }, 10_000)
  try {
    const data = await authApi.get<AuthStatus>('/api/webui/auth/check', {
      cache: 'no-store',
      signal: controller.signal,
    })
    if (typeof data?.authenticated !== 'boolean') {
      throw new Error('认证接口返回了无效的登录状态')
    }
    return data
  } catch (error) {
    // 只有明确的未授权响应才视为未登录，连接失败交给页面显示并重试。
    if (error instanceof ApiError && error.status === 401) {
      return { authenticated: false }
    }
    throw error
  } finally {
    clearTimeout(timeout)
    signal?.removeEventListener('abort', abort)
  }
}
