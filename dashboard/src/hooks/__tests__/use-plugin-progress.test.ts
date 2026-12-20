import { act, renderHook, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { PluginLoadProgress } from '@/lib/plugin-api/types'
import { usePluginProgress } from '../use-plugin-progress'

const { subscribeMock, cleanupMock, listenerHolder } = vi.hoisted(() => ({
  subscribeMock: vi.fn(),
  cleanupMock: vi.fn(),
  listenerHolder: { current: null as null | ((progress: PluginLoadProgress) => void) },
}))

vi.mock('@/lib/plugin-progress-client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/plugin-progress-client')>()
  return {
    matchesProgressFilter: actual.matchesProgressFilter,
    pluginProgressClient: {
      subscribe: subscribeMock,
    },
  }
})

function makeProgress(overrides: Partial<PluginLoadProgress> = {}): PluginLoadProgress {
  return {
    operation: 'update',
    stage: 'loading',
    progress: 50,
    message: '更新中',
    plugin_id: 'plugin.a',
    total_plugins: 1,
    loaded_plugins: 0,
    ...overrides,
  }
}

describe('usePluginProgress', () => {
  beforeEach(() => {
    listenerHolder.current = null
    cleanupMock.mockResolvedValue(undefined)
    subscribeMock.mockImplementation(async (listener: (progress: PluginLoadProgress) => void) => {
      listenerHolder.current = listener
      return cleanupMock
    })
  })

  afterEach(() => {
    vi.clearAllMocks()
  })

  it('过滤条件变化时不拆建底层订阅，并按最新 ref 条件过滤进度', async () => {
    const onProgress = vi.fn()
    const { rerender, unmount } = renderHook(
      ({
        pluginId,
        operations,
      }: {
        pluginId?: string
        operations?: ReadonlyArray<PluginLoadProgress['operation']>
      }) => usePluginProgress(onProgress, { pluginId, operations }),
      { initialProps: { pluginId: 'plugin.a', operations: ['update'] } }
    )

    await waitFor(() => expect(subscribeMock).toHaveBeenCalledTimes(1))

    rerender({ pluginId: 'plugin.b', operations: ['uninstall'] })
    expect(subscribeMock).toHaveBeenCalledTimes(1)
    expect(cleanupMock).not.toHaveBeenCalled()

    act(() => {
      listenerHolder.current?.(makeProgress({ plugin_id: 'plugin.a', operation: 'update' }))
      listenerHolder.current?.(makeProgress({ plugin_id: 'plugin.b', operation: 'update' }))
      listenerHolder.current?.(makeProgress({ plugin_id: 'plugin.b', operation: 'uninstall' }))
    })

    expect(onProgress).toHaveBeenCalledTimes(1)
    expect(onProgress).toHaveBeenCalledWith(
      expect.objectContaining({ plugin_id: 'plugin.b', operation: 'uninstall' })
    )

    unmount()
    expect(cleanupMock).toHaveBeenCalledTimes(1)
  })

  it('退订失败时记录日志而不抛出未捕获 Promise 异常', async () => {
    const consoleErrorSpy = vi.spyOn(console, 'error').mockImplementation(() => {})
    cleanupMock.mockRejectedValueOnce(new Error('退订失败'))
    const { unmount } = renderHook(() => usePluginProgress(vi.fn()))

    await waitFor(() => expect(subscribeMock).toHaveBeenCalledTimes(1))
    unmount()

    await waitFor(() =>
      expect(consoleErrorSpy).toHaveBeenCalledWith('取消插件进度订阅失败:', expect.any(Error))
    )
    consoleErrorSpy.mockRestore()
  })
})
