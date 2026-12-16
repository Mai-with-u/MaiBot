import { act, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'

import { STORAGE_KEYS, setSetting } from '@/lib/settings-manager'

import { useAnimation } from '../use-animation'

describe('useAnimation', () => {
  beforeEach(() => {
    localStorage.clear()
  })

  afterEach(() => {
    localStorage.clear()
  })

  it('无需 Provider 即可通过 useSyncExternalStore 读取并切换动画开关', () => {
    const { result } = renderHook(() => useAnimation())

    expect(result.current.enableAnimations).toBe(true)

    act(() => {
      result.current.setEnableAnimations(false)
    })
    expect(result.current.enableAnimations).toBe(false)
    expect(localStorage.getItem(STORAGE_KEYS.ENABLE_ANIMATIONS)).toBe('false')

    act(() => {
      setSetting('enableAnimations', true)
    })
    expect(result.current.enableAnimations).toBe(true)
  })
})
