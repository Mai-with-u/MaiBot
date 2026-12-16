import { useEffect, useLayoutEffect, useRef } from 'react'

import type { PluginLoadProgress } from '@/lib/plugin-api/types'
import {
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
  const operationsKey = operations ? operations.join(',') : ''
  const onProgressRef = useRef(onProgress)
  const onErrorRef = useRef(onError)

  useLayoutEffect(() => {
    onProgressRef.current = onProgress
    onErrorRef.current = onError
  })

  useEffect(() => {
    let disposed = false
    let unsubscribe: (() => Promise<void>) | null = null
    const filterOptions: PluginProgressSubscribeOptions | undefined =
      pluginId !== undefined || operations !== undefined
        ? {
            ...(pluginId !== undefined ? { pluginId } : {}),
            ...(operations !== undefined ? { operations } : {}),
          }
        : undefined

    void pluginProgressClient
      .subscribe((progress) => {
        if (disposed) return
        onProgressRef.current(progress)
      }, filterOptions)
      .then((cleanup) => {
        if (disposed) {
          void cleanup()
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
        void unsubscribe()
      }
    }
    // operations 按值 key 稳定依赖，避免调用方传入内联数组字面量反复重订。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pluginId, operationsKey])
}
