import { useEffect, useLayoutEffect, useRef } from 'react'

import type { PluginLoadProgress } from '@/lib/plugin-api/types'
import {
  matchesProgressFilter,
  pluginProgressClient,
  type PluginProgressSubscribeOptions,
} from '@/lib/plugin-progress-client'

export interface UsePluginProgressOptions extends PluginProgressSubscribeOptions {
  onError?: (error: Error) => void
}

/**
 * 订阅插件进度推送，统一处理卸载前异步返回、清理与可选过滤。
 */
export function usePluginProgress(
  onProgress: (progress: PluginLoadProgress) => void,
  options: UsePluginProgressOptions = {}
): void {
  const { pluginId, operations, onError } = options
  const onProgressRef = useRef(onProgress)
  const onErrorRef = useRef(onError)
  const filterRef = useRef<PluginProgressSubscribeOptions>({ pluginId, operations })

  useLayoutEffect(() => {
    onProgressRef.current = onProgress
    onErrorRef.current = onError
    filterRef.current = { pluginId, operations }
  })

  useEffect(() => {
    let disposed = false
    let unsubscribe: (() => Promise<void>) | null = null
    const safeCleanup = (cleanup: () => Promise<void>) => {
      void cleanup().catch((error: unknown) => {
        console.error('取消插件进度订阅失败:', error)
      })
    }

    void pluginProgressClient
      .subscribe((progress) => {
        if (disposed || !matchesProgressFilter(progress, filterRef.current)) return
        onProgressRef.current(progress)
      })
      .then((cleanup) => {
        if (disposed) {
          safeCleanup(cleanup)
          return
        }
        unsubscribe = cleanup
      })
      .catch((error: unknown) => {
        if (!disposed) {
          onErrorRef.current?.(error instanceof Error ? error : new Error('插件进度订阅失败'))
        }
      })

    return () => {
      disposed = true
      if (unsubscribe) {
        safeCleanup(unsubscribe)
      }
    }
  }, [])
}
