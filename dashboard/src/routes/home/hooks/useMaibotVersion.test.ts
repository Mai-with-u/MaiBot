// @vitest-environment jsdom
import { cleanup, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { getVersionCompatibility } from '@/lib/version-compatibility-api'

import { useMaibotVersion } from './useMaibotVersion'

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}))

vi.mock('@/lib/version-compatibility-api', () => ({
  getVersionCompatibility: vi.fn(),
}))

describe('useMaibotVersion', () => {
  beforeEach(() => {
    localStorage.clear()
    vi.clearAllMocks()
  })

  afterEach(() => {
    cleanup()
  })

  it('不暴露已废弃的 versionCompatibility 且挂载时不主动发版本兼容检查请求', () => {
    const { result } = renderHook(() => useMaibotVersion())

    expect('versionCompatibility' in result.current).toBe(false)
    expect(Object.keys(result.current).sort()).toEqual([
      'fetchHitokoto',
      'hitokoto',
      'hitokotoLoading',
      'hitokotoSettings',
      'saveHitokotoSettings',
    ])
    expect(getVersionCompatibility).not.toHaveBeenCalled()
  })
})
