import { act, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { setHostRuntime } from '@/host/state'
import { BOT_CONFIG_UPDATED_EVENT, getBotConfigCached } from '@/lib/config-api'
import { useFeatureFlags } from '../use-feature-flags'

vi.mock('@/lib/config-api', () => ({
  BOT_CONFIG_UPDATED_EVENT: 'maibot-bot-config-updated',
  getBotConfigCached: vi.fn(),
}))

const getBotConfigCachedMock = vi.mocked(getBotConfigCached)

describe('useFeatureFlags', () => {
  beforeEach(() => {
    setHostRuntime({
      host: false,
      authenticated: true,
      selected_bot_id: null,
      selected_bot_running: true,
      bots: [],
    })
    getBotConfigCachedMock.mockReset()
  })

  afterEach(() => {
    vi.clearAllMocks()
  })

  it('窗口聚焦与配置更新事件下若标志值未变则短路 publish，不触发重渲染', async () => {
    getBotConfigCachedMock.mockResolvedValue({
      agent: { enabled: true },
      capabilities: { files: false },
      desktop_pet: { enabled: true },
    })

    let renders = 0
    const { result, unmount } = renderHook(() => {
      renders += 1
      return useFeatureFlags()
    })

    await act(async () => {
      await Promise.resolve()
    })

    expect(result.current).toEqual({
      flags: { agent: true, files: false, desktopPet: true },
      error: '',
    })
    const snapshotAfterLoad = result.current
    const rendersAfterLoad = renders

    getBotConfigCachedMock.mockResolvedValue({
      agent: { enabled: true },
      capabilities: { files: false },
      desktop_pet: { enabled: true },
    })
    await act(async () => {
      window.dispatchEvent(new Event('focus'))
      await Promise.resolve()
    })
    expect(result.current).toBe(snapshotAfterLoad)
    expect(renders).toBe(rendersAfterLoad)

    await act(async () => {
      window.dispatchEvent(new Event(BOT_CONFIG_UPDATED_EVENT))
      await Promise.resolve()
    })
    expect(result.current).toBe(snapshotAfterLoad)
    expect(renders).toBe(rendersAfterLoad)

    getBotConfigCachedMock.mockResolvedValue({
      agent: { enabled: true },
      capabilities: { files: true },
      desktop_pet: { enabled: true },
    })
    await act(async () => {
      window.dispatchEvent(new Event(BOT_CONFIG_UPDATED_EVENT))
      await Promise.resolve()
    })
    expect(result.current).toEqual({
      flags: { agent: true, files: true, desktopPet: true },
      error: '',
    })
    expect(renders).toBeGreaterThan(rendersAfterLoad)
    unmount()
  })
})
