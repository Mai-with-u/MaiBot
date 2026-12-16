// @vitest-environment jsdom
import { act, cleanup, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { getPluginUsageSeconds, type InstalledPlugin } from '@/lib/plugin-api'
import type { PluginInfo } from '@/types/plugin'

import { usePluginReviewPrompts } from './usePluginReviewPrompts'

vi.mock('@/lib/api-base', () => ({
  getApiBaseUrl: vi.fn(async () => 'http://127.0.0.1:8000'),
}))

vi.mock('@/lib/plugin-api', () => ({
  getPluginUsageSeconds: vi.fn(async () => ({})),
}))

function makeInstalled(overrides: Partial<InstalledPlugin> = {}): InstalledPlugin {
  return {
    id: 'demo-plugin',
    path: '/plugins/demo-plugin',
    load_status: 'success',
    enabled: true,
    disabled: false,
    builtin: false,
    usage_seconds: 100,
    manifest: {
      manifest_version: 1,
      id: 'demo-plugin',
      name: 'Demo Plugin',
      version: '1.0.0',
      description: 'demo',
      author: { name: 'author' },
      license: 'MIT',
      host_application: { min_version: '0.1.0' },
    },
    ...overrides,
  }
}

function makeMarketInfo(id = 'demo-plugin'): PluginInfo {
  return {
    id,
    manifest: {
      manifest_version: 1,
      id,
      name: 'Demo Plugin',
      version: '1.0.0',
      description: 'demo',
      author: { name: 'author' },
      license: 'MIT',
      host_application: { min_version: '0.1.0' },
      keywords: [],
      default_locale: 'zh-CN',
    },
    downloads: 0,
    rating: 0,
    review_count: 0,
    installed: true,
    published_at: '',
    updated_at: '',
  }
}

describe('usePluginReviewPrompts 门控与稳定性', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    localStorage.clear()
    vi.clearAllMocks()
  })

  afterEach(() => {
    vi.useRealTimers()
    cleanup()
  })

  it('非列表视图（enabled=false）或无市场候选插件时不轮询 /usage', async () => {
    const plugins = [makeInstalled()]
    const market = { 'demo-plugin': makeMarketInfo() }

    const disabledHook = renderHook(() => usePluginReviewPrompts(plugins, market, false))
    await act(async () => {
      await Promise.resolve()
      vi.advanceTimersByTime(120_000)
    })
    expect(getPluginUsageSeconds).not.toHaveBeenCalled()
    disabledHook.unmount()

    const noMarketHook = renderHook(() => usePluginReviewPrompts(plugins, {}, true))
    await act(async () => {
      await Promise.resolve()
      vi.advanceTimersByTime(120_000)
    })
    expect(getPluginUsageSeconds).not.toHaveBeenCalled()
    noMarketHook.unmount()
  })

  it('已全部评价后停止轮询；轮询结果未变化时保持 reviewPrompts 引用不变', async () => {
    const plugins = [makeInstalled({ usage_seconds: 1_000_000 })]
    const market = { 'demo-plugin': makeMarketInfo() }
    vi.mocked(getPluginUsageSeconds).mockResolvedValue({ 'demo-plugin': 1_000_000 })

    const { result } = renderHook(() => usePluginReviewPrompts(plugins, market, true))

    await act(async () => {
      await Promise.resolve()
      await Promise.resolve()
    })

    const initialPrompts = result.current.reviewPrompts
    expect(initialPrompts['demo-plugin']).toBeDefined()

    await act(async () => {
      vi.advanceTimersByTime(60_000)
      await Promise.resolve()
      await Promise.resolve()
    })
    expect(getPluginUsageSeconds).toHaveBeenCalledTimes(1)
    expect(result.current.reviewPrompts).toBe(initialPrompts)

    act(() => {
      result.current.markReviewed(initialPrompts['demo-plugin'].storageKey)
    })
    expect(result.current.reviewPrompts).toEqual({})

    await act(async () => {
      vi.advanceTimersByTime(120_000)
      await Promise.resolve()
    })
    expect(getPluginUsageSeconds).toHaveBeenCalledTimes(1)
  })
})
