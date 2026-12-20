import { useEffect, useState } from 'react'
import { useNavigate } from '@tanstack/react-router'

import { type AuthStatus, getAuthStatus } from '@/lib/auth'

const AUTH_STATUS_CACHE_MS = 30_000
let accessValidUntil = 0
let authStatusPromise: Promise<AuthStatus> | null = null

/** 首页路由和页面守卫共享检查结果，只缓存允许进入页面的状态。 */
function getEntryStatus(): Promise<AuthStatus> {
  if (authStatusPromise) return authStatusPromise
  accessValidUntil = 0
  authStatusPromise = getAuthStatus()
    .then((status) => {
      if (status.authenticated && !status.requires_custom_token) {
        accessValidUntil = Date.now() + AUTH_STATUS_CACHE_MS
      }
      return status
    })
    .finally(() => {
      authStatusPromise = null
    })
  return authStatusPromise
}

/** 首页路由检查是否已认证。 */
export async function checkAuth(): Promise<boolean> {
  return (await getEntryStatus()).authenticated
}

export function useAuthGuard() {
  const navigate = useNavigate()
  const [checking, setChecking] = useState(() => Date.now() >= accessValidUntil)

  useEffect(() => {
    if (!checking) return
    let cancelled = false

    void getEntryStatus().then(
      (status) => {
        if (cancelled) return
        if (!status.authenticated) {
          navigate({ to: '/auth' })
        } else if (status.requires_custom_token) {
          navigate({ to: '/setup' })
        } else {
          setChecking(false)
        }
      },
      (error: unknown) => {
        // 连接失败交给认证页显示等待状态并自动重试。
        if (cancelled) return
        console.error('检查认证状态失败:', error)
        navigate({ to: '/auth' })
      }
    )

    return () => {
      cancelled = true
    }
  }, [checking, navigate])

  return { checking }
}
