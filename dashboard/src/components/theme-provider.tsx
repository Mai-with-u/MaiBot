import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import { useHostRuntime } from '@/host/state'

import { DashboardStylePreviewContext, ThemeProviderContext } from '@/lib/theme-context'
import { getSetting } from '@/lib/settings-manager'
import { getCommonSettings, saveWebUIStyle } from '@/host/api'
import { buildFutureRetroTexture } from '@/lib/theme/future-retro'
import { DEFAULT_DASHBOARD_STYLE, DEFAULT_FUTURE_RETRO_STYLE_CONFIG } from '@/lib/theme/tokens'
import type { DashboardStyle, UserThemeConfig } from '@/lib/theme/tokens'
import {
  THEME_STORAGE_KEYS,
  loadThemeConfig,
  resetThemeToDefault,
  saveThemePartial,
} from '@/lib/theme/storage'
import { applyThemePipeline, removeCustomCSS } from '@/lib/theme/pipeline'
import { cleanupUnusedBackgroundAssets } from './asset-provider'
import {
  applyMillenniumFonts,
  loadMillenniumCjkFont,
  loadMillenniumFont,
} from '@/lib/theme/millennium-font'

type Theme = 'dark' | 'light' | 'system'

type ThemeProviderProps = {
  children: ReactNode
  defaultTheme?: Theme
}

type WebUIStyleConfigValue = 0 | 1 | 2

// 宿主公共配置的 webui.webui_style 用整数保存界面风格：0 原版、1 未来复古、2 千禧。
const DASHBOARD_STYLE_CONFIG_VALUES: Record<DashboardStyle, WebUIStyleConfigValue> = {
  modern: 0,
  'future-retro': 1,
  millennium: 2,
}

function dashboardStyleToConfigValue(style: DashboardStyle): WebUIStyleConfigValue {
  return DASHBOARD_STYLE_CONFIG_VALUES[style]
}

function configValueToDashboardStyle(value: unknown): DashboardStyle {
  const configValue = Number(value)
  if (configValue === 2) return 'millennium'
  return configValue === 1 ? 'future-retro' : 'modern'
}

function shouldSyncRemoteWebUIStyle(): boolean {
  return !window.location.pathname.startsWith('/auth')
}

export function ThemeProvider({ children, defaultTheme = 'system' }: ThemeProviderProps) {
  const { host, authenticated } = useHostRuntime()
  const settingsAvailable = host && authenticated
  const styleSaveChainRef = useRef<Promise<unknown>>(Promise.resolve())
  const [themeMode, setThemeMode] = useState<Theme>(() => {
    const saved = localStorage.getItem(THEME_STORAGE_KEYS.MODE) as Theme | null
    return saved || defaultTheme
  })
  const [themeConfig, setThemeConfig] = useState<UserThemeConfig>(() =>
    loadThemeConfig(console.error)
  )
  const [dashboardStylePreview, setDashboardStylePreview] = useState<DashboardStyle | null>(null)
  const displayedThemeConfig = useMemo(
    () =>
      dashboardStylePreview === null || dashboardStylePreview === themeConfig.dashboardStyle
        ? themeConfig
        : { ...themeConfig, dashboardStyle: dashboardStylePreview },
    [themeConfig, dashboardStylePreview]
  )
  const [systemThemeTick, setSystemThemeTick] = useState(0)
  const inFlightSavesRef = useRef(0)
  const themeConfigRef = useRef(themeConfig)
  const lastAppliedPipelineRef = useRef<{ isDark: boolean; config: UserThemeConfig } | null>(null)

  useEffect(() => {
    themeConfigRef.current = themeConfig
  }, [themeConfig])

  const resolvedTheme = useMemo<'dark' | 'light'>(() => {
    void systemThemeTick
    if (themeMode !== 'system') return themeMode
    return window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'
  }, [themeMode, systemThemeTick])

  useEffect(() => {
    const syncSetting = (event: Event) => {
      const { key } = (event as CustomEvent<{ key: string }>).detail
      if (key === 'theme') setThemeMode(getSetting('theme'))
      if (key === 'accentColor') {
        const accentColor = getSetting('accentColor')
        setThemeConfig((prev) => ({ ...prev, accentColor }))
      }
    }
    window.addEventListener('maibot-settings-change', syncSetting)
    return () => window.removeEventListener('maibot-settings-change', syncSetting)
  }, [])

  useEffect(() => {
    const mediaQuery = window.matchMedia('(prefers-color-scheme: dark)')
    const handleChange = () => {
      if (themeMode === 'system') {
        setSystemThemeTick((prev) => prev + 1)
      }
    }
    mediaQuery.addEventListener('change', handleChange)
    return () => mediaQuery.removeEventListener('change', handleChange)
  }, [themeMode])

  useLayoutEffect(() => {
    const isDark = resolvedTheme === 'dark'
    if (
      lastAppliedPipelineRef.current?.isDark === isDark &&
      lastAppliedPipelineRef.current?.config === displayedThemeConfig
    ) {
      return
    }
    lastAppliedPipelineRef.current = { isDark, config: displayedThemeConfig }

    const root = document.documentElement
    root.classList.remove('light', 'dark')
    root.classList.add(resolvedTheme)

    const dashboardStyle = displayedThemeConfig.dashboardStyle ?? DEFAULT_DASHBOARD_STYLE

    root.dataset.dashboardStyle = dashboardStyle
    if (dashboardStyle === 'millennium') {
      root.dataset.colorfulIcons = String(
        displayedThemeConfig.styleConfig?.millennium?.colorfulIcons === true
      )
      applyMillenniumFonts(loadMillenniumFont(), loadMillenniumCjkFont())
    } else {
      delete root.dataset.colorfulIcons
    }

    if (dashboardStyle === 'future-retro') {
      const futureRetroConfig = {
        ...DEFAULT_FUTURE_RETRO_STYLE_CONFIG,
        ...displayedThemeConfig.styleConfig?.futureRetro,
      }
      root.dataset.retroTextureStyle = futureRetroConfig.textureStyle
      root.style.setProperty('--retro-paper-warmth', `${futureRetroConfig.paperWarmth}%`)
      root.style.setProperty('--retro-panel-depth', String(futureRetroConfig.panelDepth / 100))
      root.style.setProperty(
        '--retro-configured-paper-texture',
        buildFutureRetroTexture(
          futureRetroConfig.textureStyle,
          futureRetroConfig.textureIntensity,
          isDark
        )
      )
      const textureSize = {
        fine: '220px 220px',
        coarse: '260px 260px',
        'dot-grid': '24px 24px',
        ruled: '40px 28px',
        none: 'auto',
      }[futureRetroConfig.textureStyle]
      root.style.setProperty('--retro-paper-texture-size', textureSize)
    } else {
      delete root.dataset.retroTextureStyle
      root.style.removeProperty('--retro-paper-warmth')
      root.style.removeProperty('--retro-panel-depth')
      root.style.removeProperty('--retro-configured-paper-texture')
      root.style.removeProperty('--retro-paper-texture-size')
    }

    applyThemePipeline(displayedThemeConfig, isDark)
  }, [resolvedTheme, displayedThemeConfig])

  const applyRemoteWebUIStyle = useCallback((styleValue: unknown) => {
    const nextDashboardStyle = configValueToDashboardStyle(styleValue)

    setThemeConfig((prev) => {
      if (prev.dashboardStyle === nextDashboardStyle) {
        return prev
      }

      saveThemePartial({ dashboardStyle: nextDashboardStyle })
      return { ...prev, dashboardStyle: nextDashboardStyle }
    })
  }, [])

  const loadRemoteWebUIStyle = useCallback(async () => {
    if (
      !settingsAvailable ||
      !shouldSyncRemoteWebUIStyle() ||
      inFlightSavesRef.current !== 0
    ) {
      return
    }

    try {
      const result = await getCommonSettings()
      if (inFlightSavesRef.current === 0) applyRemoteWebUIStyle(result.webui.webui_style)
    } catch (error) {
      console.debug('同步 WebUI 风格配置失败:', error)
    }
  }, [applyRemoteWebUIStyle, settingsAvailable])

  const persistRemoteWebUIStyle = useCallback(
    async (style: DashboardStyle) => {
      if (!settingsAvailable || !shouldSyncRemoteWebUIStyle()) {
        return
      }

      const webuiStyle = dashboardStyleToConfigValue(style)
      inFlightSavesRef.current += 1

      try {
        const request = styleSaveChainRef.current
          .catch(() => undefined)
          .then(() => saveWebUIStyle(webuiStyle))
        styleSaveChainRef.current = request
        await request
      } catch (error) {
        console.warn('保存 WebUI 风格配置失败:', error)
      } finally {
        inFlightSavesRef.current -= 1
      }
    },
    [settingsAvailable]
  )

  const remoteStyleRequestRef = useRef<Promise<void> | null>(null)
  const requestRemoteWebUIStyle = useCallback(() => {
    if (remoteStyleRequestRef.current) return remoteStyleRequestRef.current
    const request = loadRemoteWebUIStyle().finally(() => {
      if (remoteStyleRequestRef.current === request) remoteStyleRequestRef.current = null
    })
    remoteStyleRequestRef.current = request
    return request
  }, [loadRemoteWebUIStyle])

  useEffect(() => {
    void requestRemoteWebUIStyle()

    const handleVisibilityChange = () => {
      if (!document.hidden) void requestRemoteWebUIStyle()
    }

    document.addEventListener('visibilitychange', handleVisibilityChange)

    return () => {
      document.removeEventListener('visibilitychange', handleVisibilityChange)
    }
  }, [requestRemoteWebUIStyle])

  const setTheme = useCallback((mode: Theme) => {
    localStorage.setItem(THEME_STORAGE_KEYS.MODE, mode)
    setThemeMode(mode)
  }, [])

  const updateThemeConfig = useCallback(
    (partial: Partial<UserThemeConfig>) => {
      saveThemePartial(partial)
      setThemeConfig((prev) => {
        const hasChange = (Object.keys(partial) as Array<keyof UserThemeConfig>).some(
          (key) => !Object.is(prev[key], partial[key])
        )
        return hasChange ? { ...prev, ...partial } : prev
      })

      if (partial.dashboardStyle) {
        void persistRemoteWebUIStyle(partial.dashboardStyle)
      }
    },
    [persistRemoteWebUIStyle]
  )

  const resetTheme = useCallback(() => {
    const previousBackgrounds = themeConfigRef.current.styleBackgroundConfig
    resetThemeToDefault()
    removeCustomCSS()
    setThemeMode(defaultTheme)
    const defaultThemeConfig = loadThemeConfig()
    setThemeConfig(defaultThemeConfig)
    void persistRemoteWebUIStyle(defaultThemeConfig.dashboardStyle)
    cleanupUnusedBackgroundAssets(previousBackgrounds, defaultThemeConfig.styleBackgroundConfig)
  }, [defaultTheme, persistRemoteWebUIStyle])

  const value = useMemo(
    () => ({
      theme: themeMode,
      resolvedTheme,
      setTheme,
      themeConfig: displayedThemeConfig,
      updateThemeConfig,
      resetTheme,
    }),
    [themeMode, resolvedTheme, setTheme, displayedThemeConfig, updateThemeConfig, resetTheme]
  )

  return (
    <ThemeProviderContext value={value}>
      <DashboardStylePreviewContext value={setDashboardStylePreview}>
        {children}
      </DashboardStylePreviewContext>
    </ThemeProviderContext>
  )
}
