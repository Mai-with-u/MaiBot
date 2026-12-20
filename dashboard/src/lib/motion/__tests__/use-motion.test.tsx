import { act, render, screen } from '@testing-library/react'
import { MotionGlobalConfig } from 'motion/react'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'

import { setSetting } from '@/lib/settings-manager'
import { ThemeProviderContext, type ThemeProviderState } from '@/lib/theme-context'
import { DEFAULT_DASHBOARD_STYLE, DEFAULT_DASHBOARD_STYLE_CONFIG } from '@/lib/theme/tokens'
import { useMotion } from '../use-motion'

function makeTheme(dashboardStyle: 'modern' | 'millennium'): ThemeProviderState {
  return {
    theme: 'light',
    resolvedTheme: 'light',
    setTheme: () => {},
    themeConfig: {
      selectedPreset: 'light',
      accentColor: '',
      styleTokenOverrides: {},
      styleCustomCSS: {},
      dashboardStyle,
      styleBackgroundConfig: {},
      styleConfig: DEFAULT_DASHBOARD_STYLE_CONFIG,
    },
    updateThemeConfig: () => {},
    resetTheme: () => {},
  }
}

describe('useMotion without MotionProvider', () => {
  let previousSkipAnimations: boolean | undefined

  beforeEach(() => {
    localStorage.clear()
    previousSkipAnimations = MotionGlobalConfig.skipAnimations
  })

  afterEach(() => {
    localStorage.clear()
    MotionGlobalConfig.skipAnimations = previousSkipAnimations
  })

  it('在 MotionProvider 外返回只读静态默认对象，不响应 ThemeContext 或设置变更重渲染', () => {
    MotionGlobalConfig.skipAnimations = false
    let renderCount = 0
    let latestRuntime: ReturnType<typeof useMotion> | null = null

    function Probe() {
      renderCount += 1
      latestRuntime = useMotion()
      return (
        <span
          data-testid="probe"
          data-style={latestRuntime.style}
          data-enabled={String(latestRuntime.enabled)}
        />
      )
    }

    render(
      <ThemeProviderContext.Provider value={makeTheme('millennium')}>
        <Probe />
      </ThemeProviderContext.Provider>
    )

    expect(screen.getByTestId('probe')).toHaveAttribute('data-style', DEFAULT_DASHBOARD_STYLE)
    expect(screen.getByTestId('probe')).toHaveAttribute('data-enabled', 'true')
    expect(Object.isFrozen(latestRuntime)).toBe(true)

    const initialCount = renderCount
    act(() => {
      setSetting('enableAnimations', false)
    })
    expect(renderCount).toBe(initialCount)
  })

  it('skipAnimations 为 true 时返回只读静态禁用对象', () => {
    MotionGlobalConfig.skipAnimations = true
    let runtime: ReturnType<typeof useMotion> | null = null

    function Probe() {
      runtime = useMotion()
      return <span data-testid="probe" data-enabled={String(runtime.enabled)} />
    }

    render(<Probe />)
    expect(screen.getByTestId('probe')).toHaveAttribute('data-enabled', 'false')
    expect(Object.isFrozen(runtime)).toBe(true)
  })
})
