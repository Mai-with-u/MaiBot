import { Card } from '@/components/ui/card'
import { useState, useMemo, useRef, useCallback, useEffect } from 'react'
import { useTranslation } from 'react-i18next'
import {
  AlertTriangle,
  Download,
  Monitor,
  Moon,
  RotateCcw,
  Sun,
  Trash2,
  Upload,
} from 'lucide-react'

import { useAnimation } from '@/hooks/use-animation'
import { DashboardStylePicker } from '@/components/dashboard-style-picker'
import {
  cleanupUnusedBackgroundAssets,
  collectBackgroundAssetIds,
} from '@/components/asset-provider'
import { useTheme } from '@/components/use-theme'
import { useToast } from '@/hooks/use-toast'
import { cn } from '@/lib/utils'
import { buildFutureRetroTexture } from '@/lib/theme/future-retro'
import { Button } from '@/components/ui/button'
import { Label } from '@/components/ui/label'
import { Input } from '@/components/ui/input'
import { Switch, SwitchField } from '@/components/ui/switch'
import { Slider } from '@/components/ui/slider'
import { applyThemePipeline, getComputedTokens } from '@/lib/theme/pipeline'
import { DEFAULT_ACCENT_COLOR_HEX, DEFAULT_ACCENT_COLOR_HSL, hexToHSL } from '@/lib/theme/palette'
import {
  DEFAULT_FUTURE_RETRO_STYLE_CONFIG,
  defaultBackgroundConfig,
  defaultBackgroundEffects,
  defaultLightTokens,
} from '@/lib/theme/tokens'
import { exportThemeJSON, importThemeJSON } from '@/lib/theme/storage'
import {
  loadMillenniumCjkFont,
  loadMillenniumFont,
  saveMillenniumCjkFont,
  saveMillenniumFont,
} from '@/lib/theme/millennium-font'
import type { MillenniumCjkFont, MillenniumFont } from '@/lib/theme/millennium-font'
import type {
  BackgroundConfigMap,
  BackgroundEffects,
  FutureRetroStyleConfig,
  FutureRetroTextureStyle,
  ThemeTokens,
  TypographyTokens,
  UserThemeConfig,
} from '@/lib/theme/tokens'
import {
  Accordion,
  AccordionContent,
  AccordionItem,
  AccordionTrigger,
} from '@/components/ui/accordion'
import { CodeEditor } from '@/components/CodeEditor'
import { BackgroundEffectsControls } from '@/components/background-effects-controls'
import { BackgroundUploader } from '@/components/background-uploader'
import { ComponentCSSEditor } from '@/components/component-css-editor'
import { sanitizeCSS } from '@/lib/theme/sanitizer'
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
  AlertDialogTrigger,
} from '@/components/ui/alert-dialog'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { OptionCard, SegmentedControl } from '@/components/ui/management'
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs'

import { hslToHex } from './types'

type ThemeMode = 'light' | 'dark' | 'system'

const millenniumFontOptions: Array<{
  value: MillenniumFont
  label: string
  description: string
  fontFamily: string
  sample: string
}> = [
  {
    value: 'departure',
    label: 'Departure Mono',
    description: '默认，等宽，笔画结实',
    fontFamily: "'Departure Mono', sans-serif",
    sample: '0123456789 1,284 72.5%',
  },
  {
    value: 'jersey',
    label: 'Jersey 20',
    description: '比例像素字，数字清楚、笔画粗',
    fontFamily: "'Jersey 20', sans-serif",
    sample: '0123456789 1,284 72.5%',
  },
]

const millenniumCjkFontOptions: Array<{
  value: MillenniumCjkFont
  label: string
  description: string
  fontFamily: string
  sample: string
}> = [
  {
    value: 'default',
    label: '默认字体',
    description: '系统黑体，清晰易读',
    fontFamily: "'Noto Sans SC', 'Microsoft YaHei UI', sans-serif",
    sample: '麦麦控制台 运行时长',
  },
  {
    value: 'ark',
    label: 'Ark Pixel 12px',
    description: '方舟像素，12px 点阵中文',
    fontFamily: "'Ark Pixel 12px SC', sans-serif",
    sample: '麦麦控制台 运行时长',
  },
]

function MillenniumFontCard({
  option,
  selected,
  onSelect,
}: {
  option: { label: string; description: string; fontFamily: string; sample: string }
  selected: boolean
  onSelect: () => void
}) {
  return (
    <OptionCard
      selected={selected}
      onSelect={onSelect}
      title={option.label}
      description={option.description}
    >
      <span className="block pt-1 text-2xl leading-tight" style={{ fontFamily: option.fontFamily }}>
        {option.sample}
      </span>
    </OptionCard>
  )
}

const themeModeOptions: Array<{
  value: ThemeMode
  labelKey: string
  descriptionKey: string
  icon: typeof Monitor
}> = [
  {
    value: 'light',
    labelKey: 'settings.appearance.light',
    descriptionKey: 'settings.appearance.lightDesc',
    icon: Sun,
  },
  {
    value: 'dark',
    labelKey: 'settings.appearance.dark',
    descriptionKey: 'settings.appearance.darkDesc',
    icon: Moon,
  },
  {
    value: 'system',
    labelKey: 'settings.appearance.system',
    descriptionKey: 'settings.appearance.systemDesc',
    icon: Monitor,
  },
]

const futureRetroTextureOptions: Array<{
  value: FutureRetroTextureStyle
  labelKey: string
}> = [
  { value: 'fine', labelKey: 'settings.appearance.retroTextureFine' },
  { value: 'coarse', labelKey: 'settings.appearance.retroTextureCoarse' },
  { value: 'dot-grid', labelKey: 'settings.appearance.retroTextureDots' },
  { value: 'ruled', labelKey: 'settings.appearance.retroTextureRuled' },
  { value: 'none', labelKey: 'settings.appearance.retroTextureNone' },
]

/**
 * 安全访问当前风格 token 覆盖中的子属性值
 * @param overrides - Partial<ThemeTokens>
 * @param section - 如 'typography', 'visual', 'layout', 'animation'
 * @param key - token 键名，如 'font-family-base'
 * @param defaultValue - 默认值
 */
function getTokenValue<T>(
  overrides: Partial<ThemeTokens> | undefined,
  section: keyof ThemeTokens,
  key: string,
  defaultValue: T
): T {
  if (!overrides || !overrides[section]) return defaultValue
  const sectionTokens = overrides[section] as Record<string, unknown> | undefined
  if (!sectionTokens || !(key in sectionTokens)) return defaultValue
  return (sectionTokens[key] ?? defaultValue) as T
}

function buildFontSizeTokens(
  basePx: number
): Pick<
  TypographyTokens,
  | 'font-size-xs'
  | 'font-size-sm'
  | 'font-size-base'
  | 'font-size-lg'
  | 'font-size-xl'
  | 'font-size-2xl'
> {
  const toRem = (px: number) => `${Number((px / 16).toFixed(4))}rem`

  return {
    'font-size-xs': toRem(basePx * 0.75),
    'font-size-sm': toRem(basePx * 0.875),
    'font-size-base': toRem(basePx),
    'font-size-lg': toRem(basePx * 1.125),
    'font-size-xl': toRem(basePx * 1.25),
    'font-size-2xl': toRem(basePx * 1.5),
  }
}
export function AppearanceTab() {
  const { theme, setTheme, themeConfig, updateThemeConfig, resolvedTheme, resetTheme } = useTheme()
  const { enableAnimations, setEnableAnimations } = useAnimation()
  const { toast } = useToast()
  const { t } = useTranslation()
  const dashboardStyle = themeConfig.dashboardStyle
  const activeCustomCSS = themeConfig.styleCustomCSS?.[dashboardStyle] ?? ''
  const activeBackgroundConfig = useMemo(
    () => themeConfig.styleBackgroundConfig?.[dashboardStyle] ?? {},
    [dashboardStyle, themeConfig.styleBackgroundConfig]
  )

  const [millenniumFont, setMillenniumFont] = useState(loadMillenniumFont)
  const [millenniumCjkFont, setMillenniumCjkFont] = useState(loadMillenniumCjkFont)
  const [localCSS, setLocalCSS] = useState(activeCustomCSS)
  const [accentInputValue, setAccentInputValue] = useState(() => {
    if (themeConfig.accentColor) {
      return hslToHex(themeConfig.accentColor)
    }

    return DEFAULT_ACCENT_COLOR_HEX
  })
  const [accentPreviewHex, setAccentPreviewHex] = useState(() => {
    if (themeConfig.accentColor) {
      return hslToHex(themeConfig.accentColor)
    }

    return DEFAULT_ACCENT_COLOR_HEX
  })
  const [bgDraftConfig, setBgDraftConfig] = useState<BackgroundConfigMap>(activeBackgroundConfig)
  const [cssWarnings, setCssWarnings] = useState<string[]>([])
  const accentDebounceRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const cssDebounceRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const bgDebounceRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const reloadTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const fileInputRef = useRef<HTMLInputElement>(null)
  const candidateObsoleteAssetIdsRef = useRef(new Set<string>())
  const unpersistedDraftAssetIdsRef = useRef(new Set<string>())
  const dirtyPreviewRef = useRef(false)
  const lastAppliedPreviewRef = useRef<{ config: UserThemeConfig; isDark: boolean } | null>(null)
  const lastAppliedAccentColorRef = useRef(themeConfig.accentColor)
  const latestThemeConfigRef = useRef(themeConfig)
  const latestResolvedThemeRef = useRef(resolvedTheme)

  useEffect(() => {
    latestThemeConfigRef.current = themeConfig
    latestResolvedThemeRef.current = resolvedTheme
  }, [themeConfig, resolvedTheme])

  const cancelPendingDebounces = useCallback(() => {
    if (accentDebounceRef.current) {
      clearTimeout(accentDebounceRef.current)
      accentDebounceRef.current = null
    }
    if (cssDebounceRef.current) {
      clearTimeout(cssDebounceRef.current)
      cssDebounceRef.current = null
    }
    if (bgDebounceRef.current) {
      clearTimeout(bgDebounceRef.current)
      bgDebounceRef.current = null
    }
  }, [])

  const futureRetroConfig = useMemo<FutureRetroStyleConfig>(
    () => ({
      ...DEFAULT_FUTURE_RETRO_STYLE_CONFIG,
      ...themeConfig.styleConfig?.futureRetro,
    }),
    [themeConfig.styleConfig?.futureRetro]
  )
  const defaultSidebarWidthRem = themeConfig.dashboardStyle === 'future-retro' ? 11 : 13
  const activeTokenOverrides = useMemo(
    () => themeConfig.styleTokenOverrides?.[themeConfig.dashboardStyle] ?? {},
    [themeConfig.dashboardStyle, themeConfig.styleTokenOverrides]
  )

  const updateFutureRetroConfig = useCallback(
    (partial: Partial<FutureRetroStyleConfig>) => {
      updateThemeConfig({
        styleConfig: {
          ...themeConfig.styleConfig,
          futureRetro: {
            ...DEFAULT_FUTURE_RETRO_STYLE_CONFIG,
            ...themeConfig.styleConfig?.futureRetro,
            ...partial,
          },
        },
      })
    },
    [themeConfig.styleConfig, updateThemeConfig]
  )

  const isValidHexColor = useCallback((value: string) => /^#[0-9A-F]{6}$/i.test(value), [])

  const persistAccentColor = useCallback(
    (hex: string) => {
      if (accentDebounceRef.current) clearTimeout(accentDebounceRef.current)

      accentDebounceRef.current = setTimeout(() => {
        updateThemeConfig({ accentColor: hexToHSL(hex) })
      }, 160)
    },
    [updateThemeConfig]
  )

  const updateTokenSection = useCallback(
    <K extends keyof ThemeTokens>(section: K, partial: Partial<ThemeTokens[K]>) => {
      const nextStyleOverrides = {
        ...activeTokenOverrides,
        [section]: {
          ...activeTokenOverrides[section],
          ...partial,
        } as ThemeTokens[K],
      }

      updateThemeConfig({
        styleTokenOverrides: {
          ...themeConfig.styleTokenOverrides,
          [themeConfig.dashboardStyle]: nextStyleOverrides,
        },
      })
    },
    [
      activeTokenOverrides,
      themeConfig.dashboardStyle,
      themeConfig.styleTokenOverrides,
      updateThemeConfig,
    ]
  )

  const resetTokenSection = useCallback(
    (section: keyof ThemeTokens) => {
      const newOverrides: Partial<ThemeTokens> = { ...activeTokenOverrides }
      delete newOverrides[section]
      updateThemeConfig({
        styleTokenOverrides: {
          ...themeConfig.styleTokenOverrides,
          [themeConfig.dashboardStyle]: newOverrides,
        },
      })
    },
    [
      activeTokenOverrides,
      themeConfig.dashboardStyle,
      themeConfig.styleTokenOverrides,
      updateThemeConfig,
    ]
  )

  const handleCSSChange = useCallback(
    (val: string) => {
      setLocalCSS(val)
      const result = sanitizeCSS(val)
      setCssWarnings(result.warnings)

      if (cssDebounceRef.current) clearTimeout(cssDebounceRef.current)
      cssDebounceRef.current = setTimeout(() => {
        updateThemeConfig({
          styleCustomCSS: {
            ...themeConfig.styleCustomCSS,
            [dashboardStyle]: val,
          },
        })
      }, 500)
    },
    [dashboardStyle, themeConfig.styleCustomCSS, updateThemeConfig]
  )

  const persistedHex = useMemo(
    () =>
      themeConfig.accentColor
        ? hslToHex(themeConfig.accentColor)
        : DEFAULT_ACCENT_COLOR_HEX,
    [themeConfig.accentColor]
  )

  const hasPendingAccentPreview =
    isValidHexColor(accentPreviewHex) &&
    accentPreviewHex.toUpperCase() !== persistedHex.toUpperCase()

  const previewAccentHSL = useMemo(() => {
    if (isValidHexColor(accentPreviewHex)) {
      return hexToHSL(accentPreviewHex)
    }

    return themeConfig.accentColor || DEFAULT_ACCENT_COLOR_HSL
  }, [accentPreviewHex, isValidHexColor, themeConfig.accentColor])

  const previewThemeConfig = useMemo(() => {
    if (!hasPendingAccentPreview) return themeConfig
    return {
      ...themeConfig,
      accentColor: previewAccentHSL,
    }
  }, [hasPendingAccentPreview, previewAccentHSL, themeConfig])

  useEffect(() => {
    setAccentInputValue(persistedHex)
    setAccentPreviewHex(persistedHex)
  }, [persistedHex])

  useEffect(() => {
    setBgDraftConfig(activeBackgroundConfig)
  }, [activeBackgroundConfig])

  useEffect(() => {
    setLocalCSS(activeCustomCSS)
    setCssWarnings(sanitizeCSS(activeCustomCSS).warnings)
  }, [activeCustomCSS])

  useEffect(() => {
    const isDark = resolvedTheme === 'dark'
    if (!hasPendingAccentPreview) {
      if (
        dirtyPreviewRef.current &&
        themeConfig.accentColor === lastAppliedAccentColorRef.current
      ) {
        applyThemePipeline(themeConfig, isDark)
      }
      dirtyPreviewRef.current = false
      lastAppliedPreviewRef.current = null
      lastAppliedAccentColorRef.current = themeConfig.accentColor
      return
    }
    if (
      lastAppliedPreviewRef.current?.config === previewThemeConfig &&
      lastAppliedPreviewRef.current?.isDark === isDark
    ) {
      return
    }
    dirtyPreviewRef.current = true
    lastAppliedPreviewRef.current = { config: previewThemeConfig, isDark }
    lastAppliedAccentColorRef.current = themeConfig.accentColor
    applyThemePipeline(previewThemeConfig, isDark)
  }, [hasPendingAccentPreview, previewThemeConfig, resolvedTheme, themeConfig])

  useEffect(() => {
    const unpersistedDraftIds = unpersistedDraftAssetIdsRef.current
    const candidateObsoleteIds = candidateObsoleteAssetIdsRef.current
    return () => {
      cancelPendingDebounces()
      if (reloadTimerRef.current) {
        clearTimeout(reloadTimerRef.current)
        reloadTimerRef.current = null
      }
      if (dirtyPreviewRef.current) {
        applyThemePipeline(
          latestThemeConfigRef.current,
          latestResolvedThemeRef.current === 'dark'
        )
        dirtyPreviewRef.current = false
      }
      if (unpersistedDraftIds.size > 0) {
        cleanupUnusedBackgroundAssets(
          undefined,
          latestThemeConfigRef.current.styleBackgroundConfig,
          unpersistedDraftIds
        )
        unpersistedDraftIds.clear()
      }
      candidateObsoleteIds.clear()
    }
  }, [cancelPendingDebounces])

  const handleAccentColorChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    const hex = e.target.value
    setAccentInputValue(hex)
    setAccentPreviewHex(hex)
    persistAccentColor(hex)
  }

  const handleAccentTextChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    const value = e.target.value.toUpperCase()
    setAccentInputValue(value)

    if (!isValidHexColor(value)) {
      return
    }

    setAccentPreviewHex(value)
    persistAccentColor(value)
  }

  const handleResetAccent = () => {
    if (accentDebounceRef.current) {
      clearTimeout(accentDebounceRef.current)
      accentDebounceRef.current = null
    }

    setAccentInputValue(DEFAULT_ACCENT_COLOR_HEX)
    setAccentPreviewHex(DEFAULT_ACCENT_COLOR_HEX)
    if (themeConfig.accentColor !== DEFAULT_ACCENT_COLOR_HSL) {
      updateThemeConfig({ accentColor: DEFAULT_ACCENT_COLOR_HSL })
    }
  }

  const handleExport = () => {
    let json: string
    try {
      json = exportThemeJSON()
    } catch (error) {
      toast({
        title: t('settings.other.exportFailed'),
        description: error instanceof Error ? error.message : String(error),
        variant: 'destructive',
      })
      return
    }
    const blob = new Blob([json], { type: 'application/json' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `maibot-theme-${Date.now()}.json`
    a.click()
    URL.revokeObjectURL(url)
  }

  const handleImport = (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0]
    if (!file) return
    const reader = new FileReader()
    reader.onload = (ev) => {
      const json = ev.target?.result as string
      const result = importThemeJSON(json)
      if (result.success) {
        cancelPendingDebounces()
        // 导入成功后需要刷新页面使配置生效（因为 ThemeProvider 需要重新读取 localStorage）
        toast({
          title: t('settings.appearance.importSuccess'),
          description: t('settings.appearance.importSuccessDesc'),
        })
        if (reloadTimerRef.current) clearTimeout(reloadTimerRef.current)
        reloadTimerRef.current = setTimeout(() => window.location.reload(), 1000)
      } else {
        toast({
          title: t('settings.appearance.importFailed'),
          description: result.errors.join('; '),
          variant: 'destructive',
        })
      }
    }
    reader.readAsText(file)
    // 重置 input，允许重复选择同一文件
    e.target.value = ''
  }

  const handleResetTheme = () => {
    cancelPendingDebounces()
    dirtyPreviewRef.current = false
    if (unpersistedDraftAssetIdsRef.current.size > 0) {
      cleanupUnusedBackgroundAssets(undefined, undefined, unpersistedDraftAssetIdsRef.current)
      unpersistedDraftAssetIdsRef.current.clear()
    }
    candidateObsoleteAssetIdsRef.current.clear()
    resetTheme()
    setLocalCSS('')
    setCssWarnings([])
    toast({
      title: t('settings.appearance.resetSuccess'),
      description: t('settings.appearance.resetSuccessDesc'),
    })
  }

  const computedTokens = useMemo(() => {
    return getComputedTokens(previewThemeConfig, resolvedTheme === 'dark')
  }, [previewThemeConfig, resolvedTheme])
  const baseFontSizePx =
    parseFloat(
      getTokenValue(
        activeTokenOverrides,
        'typography',
        'font-size-base',
        computedTokens.typography['font-size-base']
      )
    ) * 16

  const previewTokens = computedTokens.color

  const bgConfig: BackgroundConfigMap = bgDraftConfig

  const scheduleBackgroundConfigPersist = useCallback(
    (nextConfig: BackgroundConfigMap) => {
      if (bgDebounceRef.current) clearTimeout(bgDebounceRef.current)
      bgDebounceRef.current = setTimeout(() => {
        bgDebounceRef.current = null
        const previousStyleBackgroundConfig = latestThemeConfigRef.current.styleBackgroundConfig
        const nextStyleBackgroundConfig = {
          ...previousStyleBackgroundConfig,
          [dashboardStyle]: nextConfig,
        }
        updateThemeConfig({
          styleBackgroundConfig: nextStyleBackgroundConfig,
        })
        const extraCandidates = Array.from(candidateObsoleteAssetIdsRef.current)
        candidateObsoleteAssetIdsRef.current.clear()
        cleanupUnusedBackgroundAssets(
          previousStyleBackgroundConfig,
          nextStyleBackgroundConfig,
          extraCandidates
        )
        for (const retainedId of collectBackgroundAssetIds(nextStyleBackgroundConfig)) {
          unpersistedDraftAssetIdsRef.current.delete(retainedId)
        }
      }, 180)
    },
    [dashboardStyle, updateThemeConfig]
  )

  const handleBgAssetChange = (layerId: keyof BackgroundConfigMap, assetId: string | undefined) => {
    const current = bgConfig[layerId] ?? defaultBackgroundConfig
    const previousDraftAssetId = current.assetId
    if (previousDraftAssetId && previousDraftAssetId !== assetId) {
      candidateObsoleteAssetIdsRef.current.add(previousDraftAssetId)
    }
    if (assetId) {
      candidateObsoleteAssetIdsRef.current.delete(assetId)
      unpersistedDraftAssetIdsRef.current.add(assetId)
    }
    const newMap: BackgroundConfigMap = {
      ...bgConfig,
      [layerId]: { ...current, assetId, type: assetId ? 'image' : 'none' },
    }
    setBgDraftConfig(newMap)
    scheduleBackgroundConfigPersist(newMap)
  }

  const handleBgEffectsChange = (
    layerId: keyof BackgroundConfigMap,
    effects: BackgroundEffects
  ) => {
    const current = bgConfig[layerId] ?? defaultBackgroundConfig
    const newMap: BackgroundConfigMap = { ...bgConfig, [layerId]: { ...current, effects } }
    setBgDraftConfig(newMap)
    scheduleBackgroundConfigPersist(newMap)
  }

  const handleBgCSSChange = (layerId: keyof BackgroundConfigMap, css: string) => {
    const current = bgConfig[layerId] ?? defaultBackgroundConfig
    const newMap: BackgroundConfigMap = { ...bgConfig, [layerId]: { ...current, customCSS: css } }
    setBgDraftConfig(newMap)
    scheduleBackgroundConfigPersist(newMap)
  }

  const handleBgInheritChange = (layerId: keyof BackgroundConfigMap, inherit: boolean) => {
    const current = bgConfig[layerId] ?? defaultBackgroundConfig
    const newMap: BackgroundConfigMap = { ...bgConfig, [layerId]: { ...current, inherit } }
    setBgDraftConfig(newMap)
    scheduleBackgroundConfigPersist(newMap)
  }

  return (
    <div className="space-y-6 sm:space-y-8">
      {/* 主题模式 */}
      <div>
        <h3 className="mb-3 text-base font-semibold sm:mb-4 sm:text-lg">
          {t('settings.appearance.themeMode')}
        </h3>
        <SegmentedControl
          aria-label={t('settings.appearance.themeMode')}
          value={theme}
          onValueChange={(value) => {
            const option = themeModeOptions.find((item) => item.value === value)
            if (option) setTheme(option.value)
          }}
          options={themeModeOptions.map((option) => {
            const Icon = option.icon
            return {
              value: option.value,
              label: (
                <span className="inline-flex items-center gap-2" title={t(option.descriptionKey)}>
                  <Icon />
                  {t(option.labelKey)}
                </span>
              ),
            }
          })}
        />
      </div>

      {/* 界面风格 */}
      <div>
        <h3 className="mb-3 text-base font-semibold sm:mb-4 sm:text-lg">
          {t('settings.appearance.dashboardStyle')}
        </h3>
        <DashboardStylePicker
          value={dashboardStyle}
          onChange={(style) => updateThemeConfig({ dashboardStyle: style })}
          className="grid grid-cols-1 gap-3 sm:grid-cols-2 sm:gap-4 xl:grid-cols-3"
        />
      </div>

      {themeConfig.dashboardStyle === 'millennium' && (
        <div className="space-y-6">
          <SwitchField
            label="使用多彩图标"
            checked={themeConfig.styleConfig?.millennium?.colorfulIcons === true}
            onCheckedChange={(colorfulIcons) =>
              updateThemeConfig({
                styleConfig: { ...themeConfig.styleConfig, millennium: { colorfulIcons } },
              })
            }
          />
          <div>
            <h3 className="mb-3 text-base font-semibold sm:mb-4 sm:text-lg">
              像素字体（英文与数字）
            </h3>
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 sm:gap-4">
              {millenniumFontOptions.map((option) => (
                <MillenniumFontCard
                  key={option.value}
                  option={option}
                  selected={millenniumFont === option.value}
                  onSelect={() => {
                    setMillenniumFont(option.value)
                    saveMillenniumFont(option.value)
                  }}
                />
              ))}
            </div>
          </div>
          <div>
            <h3 className="mb-3 text-base font-semibold sm:mb-4 sm:text-lg">像素字体（中文）</h3>
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 sm:gap-4">
              {millenniumCjkFontOptions.map((option) => (
                <MillenniumFontCard
                  key={option.value}
                  option={option}
                  selected={millenniumCjkFont === option.value}
                  onSelect={() => {
                    setMillenniumCjkFont(option.value)
                    saveMillenniumCjkFont(option.value)
                  }}
                />
              ))}
            </div>
          </div>
        </div>
      )}

      {themeConfig.dashboardStyle === 'modern' && (
        <>
          {/* 主题色配置 */}
          <div>
            <div className="mb-3 flex items-center justify-between sm:mb-4">
              <h3 className="text-base font-semibold sm:text-lg">
                {t('settings.appearance.accentColor')}
              </h3>
              <Button
                variant="outline"
                size="sm"
                onClick={handleResetAccent}
                disabled={themeConfig.accentColor === DEFAULT_ACCENT_COLOR_HSL}
                className="h-8"
              >
                <RotateCcw className="mr-2 h-3.5 w-3.5" />
                {t('settings.appearance.resetDefault')}
              </Button>
            </div>

            <div className="space-y-6">
              {/* 颜色选择器 */}
              <Card className="flex flex-col items-start gap-4 p-4 sm:flex-row sm:items-center">
                <div className="flex items-center gap-3">
                  <div className="border-border relative h-10 w-10 overflow-hidden rounded-full border-2 shadow-sm">
                    <input
                      type="color"
                      value={accentPreviewHex}
                      onChange={handleAccentColorChange}
                      className="absolute inset-0 -top-1/4 -left-1/4 h-[150%] w-[150%] cursor-pointer border-0 p-0"
                    />
                  </div>
                  <div className="space-y-1">
                    <Label htmlFor="accent-color-input" className="font-medium">
                      {t('settings.appearance.accentPrimary')}
                    </Label>
                    <p className="text-muted-foreground text-xs">
                      {t('settings.appearance.accentHint')}
                    </p>
                  </div>
                </div>

                <div className="flex w-full flex-1 items-center gap-2 sm:w-auto">
                  <Input
                    id="accent-color-input"
                    type="text"
                    value={accentInputValue}
                    onChange={handleAccentTextChange}
                    className="w-32 font-mono uppercase"
                    maxLength={7}
                  />
                </div>
              </Card>

              {/* 实时色板预览 */}
              <div className="space-y-3">
                <h4 className="text-muted-foreground text-sm font-medium">
                  {t('settings.appearance.colorPreview')}
                </h4>
                <div className="grid grid-cols-2 gap-3 sm:grid-cols-4 md:grid-cols-8">
                  <ColorTokenPreview
                    name="primary"
                    value={previewTokens.primary}
                    foreground={previewTokens['primary-foreground']}
                  />
                  <ColorTokenPreview
                    name="secondary"
                    value={previewTokens.secondary}
                    foreground={previewTokens['secondary-foreground']}
                  />
                  <ColorTokenPreview
                    name="muted"
                    value={previewTokens.muted}
                    foreground={previewTokens['muted-foreground']}
                  />
                  <ColorTokenPreview
                    name="accent"
                    value={previewTokens.accent}
                    foreground={previewTokens['accent-foreground']}
                  />
                  <ColorTokenPreview
                    name="destructive"
                    value={previewTokens.destructive}
                    foreground={previewTokens['destructive-foreground']}
                  />
                  <ColorTokenPreview
                    name="background"
                    value={previewTokens.background}
                    foreground={previewTokens.foreground}
                    border
                  />
                  <ColorTokenPreview
                    name="card"
                    value={previewTokens.card}
                    foreground={previewTokens['card-foreground']}
                    border
                  />
                  <ColorTokenPreview name="border" value={previewTokens.border} />
                </div>
              </div>
            </div>
          </div>

          {/* 样式微调 */}
          <div>
            <h3 className="mb-3 text-base font-semibold sm:mb-4 sm:text-lg">
              {t('settings.appearance.styleTweaks')}
            </h3>

            <Accordion type="single" collapsible className="w-full">
              {/* 1. 字体排版 (Typography) */}
              <AccordionItem value="typography">
                <AccordionTrigger>{t('settings.appearance.typographyGroup')}</AccordionTrigger>
                <AccordionContent>
                  <div className="space-y-4 pt-2">
                    <div className="flex justify-end">
                      <Button
                        variant="ghost"
                        size="sm"
                        onClick={() => resetTokenSection('typography')}
                        disabled={!activeTokenOverrides?.typography}
                        className="h-8 text-xs"
                      >
                        <RotateCcw className="mr-2 h-3.5 w-3.5" />
                        {t('settings.appearance.resetDefault')}
                      </Button>
                    </div>

                    <div className="space-y-2">
                      <Label>{t('settings.appearance.fontFamilyLabel')}</Label>
                      <Select
                        value={(() => {
                          const fontFamily = getTokenValue(
                            activeTokenOverrides,
                            'typography',
                            'font-family-base',
                            computedTokens.typography['font-family-base']
                          )
                          if (fontFamily.includes('ui-serif')) return 'serif'
                          if (fontFamily.includes('ui-monospace')) return 'mono'
                          if (fontFamily) return 'sans'
                          return 'system'
                        })()}
                        onValueChange={(val) => {
                          let fontVal = defaultLightTokens.typography['font-family-base']
                          if (val === 'serif')
                            fontVal = 'ui-serif, Georgia, Cambria, "Times New Roman", Times, serif'
                          else if (val === 'mono')
                            fontVal =
                              'ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", "Courier New", monospace'
                          else if (val === 'sans')
                            fontVal =
                              'ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif'

                          updateTokenSection('typography', {
                            'font-family-base': fontVal,
                          })
                        }}
                      >
                        <SelectTrigger>
                          <SelectValue
                            placeholder={t('settings.appearance.fontFamilyPlaceholder')}
                          />
                        </SelectTrigger>
                        <SelectContent>
                          <SelectItem value="system">
                            {t('settings.appearance.fontFamilySystem')}
                          </SelectItem>
                          <SelectItem value="sans">
                            {t('settings.appearance.fontFamilySans')}
                          </SelectItem>
                          <SelectItem value="serif">
                            {t('settings.appearance.fontFamilySerif')}
                          </SelectItem>
                          <SelectItem value="mono">
                            {t('settings.appearance.fontFamilyMono')}
                          </SelectItem>
                        </SelectContent>
                      </Select>
                    </div>

                    <div className="space-y-4">
                      <div className="flex justify-between">
                        <Label>{t('settings.appearance.baseFontSize')}</Label>
                        <span className="text-muted-foreground text-sm">{baseFontSizePx}px</span>
                      </div>
                      <Slider
                        defaultValue={[16]}
                        value={[baseFontSizePx]}
                        min={12}
                        max={20}
                        step={1}
                        onValueChange={(vals) => {
                          updateTokenSection('typography', {
                            ...buildFontSizeTokens(vals[0]),
                          })
                        }}
                      />
                    </div>

                    <div className="space-y-2">
                      <Label>{t('settings.appearance.lineHeight')}</Label>
                      <Select
                        value={String(
                          getTokenValue(
                            activeTokenOverrides,
                            'typography',
                            'line-height-normal',
                            computedTokens.typography['line-height-normal']
                          )
                        )}
                        onValueChange={(val) => {
                          updateTokenSection('typography', {
                            'line-height-normal': parseFloat(val),
                          })
                        }}
                      >
                        <SelectTrigger>
                          <SelectValue
                            placeholder={t('settings.appearance.lineHeightPlaceholder')}
                          />
                        </SelectTrigger>
                        <SelectContent>
                          <SelectItem value="1.2">
                            {t('settings.appearance.lineHeightCompact')}
                          </SelectItem>
                          <SelectItem value="1.5">
                            {t('settings.appearance.lineHeightNormal')}
                          </SelectItem>
                          <SelectItem value="1.75">
                            {t('settings.appearance.lineHeightLoose')}
                          </SelectItem>
                        </SelectContent>
                      </Select>
                    </div>
                  </div>
                </AccordionContent>
              </AccordionItem>

              {/* 2. 视觉效果 (Visual) */}
              <AccordionItem value="visual">
                <AccordionTrigger>{t('settings.appearance.visualGroup')}</AccordionTrigger>
                <AccordionContent>
                  <div className="space-y-4 pt-2">
                    <div className="flex justify-end">
                      <Button
                        variant="ghost"
                        size="sm"
                        onClick={() => resetTokenSection('visual')}
                        disabled={!activeTokenOverrides?.visual}
                        className="h-8 text-xs"
                      >
                        <RotateCcw className="mr-2 h-3.5 w-3.5" />
                        {t('settings.appearance.resetDefault')}
                      </Button>
                    </div>

                    <div className="space-y-4">
                      <div className="flex justify-between">
                        <Label>{t('settings.appearance.borderRadiusLabel')}</Label>
                        <span className="text-muted-foreground text-sm">
                          {Math.round(
                            parseFloat(
                              getTokenValue(
                                activeTokenOverrides,
                                'visual',
                                'radius-md',
                                computedTokens.visual['radius-md']
                              )
                            ) * 16
                          )}
                          px
                        </span>
                      </div>
                      <Slider
                        defaultValue={[6]}
                        value={[
                          Math.round(
                            parseFloat(
                              getTokenValue(
                                activeTokenOverrides,
                                'visual',
                                'radius-md',
                                computedTokens.visual['radius-md']
                              )
                            ) * 16
                          ),
                        ]}
                        min={0}
                        max={24}
                        step={1}
                        onValueChange={(vals) => {
                          updateTokenSection('visual', {
                            'radius-md': `${vals[0] / 16}rem`,
                          })
                        }}
                      />
                    </div>

                    <div className="space-y-2">
                      <Label>{t('settings.appearance.shadowLabel')}</Label>
                      <Select
                        value={(() => {
                          const shadowMd = String(
                            getTokenValue(
                              activeTokenOverrides,
                              'visual',
                              'shadow-md',
                              computedTokens.visual['shadow-md']
                            )
                          )
                          if (shadowMd === 'none') return 'none'
                          if (shadowMd === defaultLightTokens.visual['shadow-sm']) return 'sm'
                          if (shadowMd === defaultLightTokens.visual['shadow-lg']) return 'lg'
                          if (shadowMd === defaultLightTokens.visual['shadow-xl']) return 'xl'
                          return 'md'
                        })()}
                        onValueChange={(val) => {
                          let shadowVal = defaultLightTokens.visual['shadow-md']
                          if (val === 'none') shadowVal = 'none'
                          else if (val === 'sm') shadowVal = defaultLightTokens.visual['shadow-sm']
                          else if (val === 'lg') shadowVal = defaultLightTokens.visual['shadow-lg']
                          else if (val === 'xl') shadowVal = defaultLightTokens.visual['shadow-xl']

                          updateTokenSection('visual', {
                            'shadow-md': shadowVal,
                          })
                        }}
                      >
                        <SelectTrigger>
                          <SelectValue placeholder={t('settings.appearance.shadowPlaceholder')} />
                        </SelectTrigger>
                        <SelectContent>
                          <SelectItem value="none">
                            {t('settings.appearance.shadowNone')}
                          </SelectItem>
                          <SelectItem value="sm">{t('settings.appearance.shadowSm')}</SelectItem>
                          <SelectItem value="md">{t('settings.appearance.shadowMd')}</SelectItem>
                          <SelectItem value="lg">{t('settings.appearance.shadowLg')}</SelectItem>
                          <SelectItem value="xl">{t('settings.appearance.shadowXl')}</SelectItem>
                        </SelectContent>
                      </Select>
                    </div>

                    <div className="flex items-center justify-between">
                      <Label htmlFor="blur-switch">{t('settings.appearance.blurLabel')}</Label>
                      <Switch
                        id="blur-switch"
                        checked={
                          getTokenValue(
                            activeTokenOverrides,
                            'visual',
                            'blur-md',
                            computedTokens.visual['blur-md']
                          ) !== '0px'
                        }
                        onCheckedChange={(checked) => {
                          updateTokenSection('visual', {
                            'blur-md': checked ? defaultLightTokens.visual['blur-md'] : '0px',
                          })
                        }}
                      />
                    </div>
                  </div>
                </AccordionContent>
              </AccordionItem>

              {/* 3. 布局 (Layout) */}
              <AccordionItem value="layout">
                <AccordionTrigger>{t('settings.appearance.layoutGroup')}</AccordionTrigger>
                <AccordionContent>
                  <div className="space-y-4 pt-2">
                    <div className="flex justify-end">
                      <Button
                        variant="ghost"
                        size="sm"
                        onClick={() => resetTokenSection('layout')}
                        disabled={!activeTokenOverrides?.layout}
                        className="h-8 text-xs"
                      >
                        <RotateCcw className="mr-2 h-3.5 w-3.5" />
                        {t('settings.appearance.resetDefault')}
                      </Button>
                    </div>

                    <div className="space-y-4">
                      <div className="flex justify-between">
                        <Label>{t('settings.appearance.sidebarWidthLabel')}</Label>
                        <span className="text-muted-foreground text-sm">
                          {getTokenValue(
                            activeTokenOverrides,
                            'layout',
                            'sidebar-width',
                            computedTokens.layout['sidebar-width']
                          )}
                        </span>
                      </div>
                      <Slider
                        defaultValue={[defaultSidebarWidthRem]}
                        value={[
                          parseFloat(
                            getTokenValue(
                              activeTokenOverrides,
                              'layout',
                              'sidebar-width',
                              computedTokens.layout['sidebar-width']
                            )
                          ),
                        ]}
                        min={8}
                        max={24}
                        step={0.5}
                        onValueChange={(vals) => {
                          updateTokenSection('layout', {
                            'sidebar-width': `${vals[0]}rem`,
                          })
                        }}
                      />
                    </div>
                  </div>
                </AccordionContent>
              </AccordionItem>

              {/* 4. 动画 (Animation) */}
              <AccordionItem value="animation">
                <AccordionTrigger>{t('settings.appearance.animationGroup')}</AccordionTrigger>
                <AccordionContent>
                  <div className="space-y-4 pt-2">
                    <div className="flex justify-end">
                      <Button
                        variant="ghost"
                        size="sm"
                        onClick={() => resetTokenSection('animation')}
                        disabled={!activeTokenOverrides?.animation}
                        className="h-8 text-xs"
                      >
                        <RotateCcw className="mr-2 h-3.5 w-3.5" />
                        {t('settings.appearance.resetDefault')}
                      </Button>
                    </div>

                    <div className="space-y-2">
                      <Label>{t('settings.appearance.animationSpeedLabel')}</Label>
                      <Select
                        value={(() => {
                          const duration = String(
                            getTokenValue(
                              activeTokenOverrides,
                              'animation',
                              'anim-duration-normal',
                              computedTokens.animation['anim-duration-normal']
                            )
                          )
                          if (duration === '100ms') return 'fast'
                          if (duration === '500ms') return 'slow'
                          if (duration === '0ms') return 'off'
                          return 'normal'
                        })()}
                        onValueChange={(val) => {
                          let duration = '300ms'
                          if (val === 'fast') duration = '100ms'
                          else if (val === 'slow') duration = '500ms'
                          else if (val === 'off') duration = '0ms'

                          // 如果用户选了关闭，我们也应该同步更新 enableAnimations 开关
                          if (val === 'off' && enableAnimations) {
                            setEnableAnimations(false)
                          } else if (val !== 'off' && !enableAnimations) {
                            setEnableAnimations(true)
                          }

                          updateTokenSection('animation', {
                            'anim-duration-normal': duration,
                          })
                        }}
                      >
                        <SelectTrigger>
                          <SelectValue
                            placeholder={t('settings.appearance.animationSpeedPlaceholder')}
                          />
                        </SelectTrigger>
                        <SelectContent>
                          <SelectItem value="fast">
                            {t('settings.appearance.animationFast')}
                          </SelectItem>
                          <SelectItem value="normal">
                            {t('settings.appearance.animationNormal')}
                          </SelectItem>
                          <SelectItem value="slow">
                            {t('settings.appearance.animationSlow')}
                          </SelectItem>
                          <SelectItem value="off">
                            {t('settings.appearance.animationOff')}
                          </SelectItem>
                        </SelectContent>
                      </Select>
                    </div>
                  </div>
                </AccordionContent>
              </AccordionItem>

              {/* 5. 背景设置 (Backgrounds) */}
              <AccordionItem value="backgrounds">
                <AccordionTrigger>{t('settings.appearance.backgroundGroup')}</AccordionTrigger>
                <AccordionContent>
                  <div className="pt-2">
                    <Tabs defaultValue="page">
                      <TabsList className="grid w-full grid-cols-5">
                        <TabsTrigger value="page">{t('settings.appearance.bgPage')}</TabsTrigger>
                        <TabsTrigger value="sidebar">
                          {t('settings.appearance.bgSidebar')}
                        </TabsTrigger>
                        <TabsTrigger value="header">Header</TabsTrigger>
                        <TabsTrigger value="card">Card</TabsTrigger>
                        <TabsTrigger value="dialog">Dialog</TabsTrigger>
                      </TabsList>

                      {(['page', 'sidebar', 'header', 'card', 'dialog'] as const).map((layerId) => (
                        <TabsContent key={layerId} value={layerId} className="mt-4 space-y-4">
                          {(() => {
                            const isInheritedLayer =
                              (layerId === 'sidebar' || layerId === 'header') &&
                              (bgConfig[layerId]?.inherit ?? false)

                            return (
                              <>
                                {layerId !== 'page' && (
                                  <div className="bg-muted/30 flex items-center justify-between rounded-lg border px-4 py-3">
                                    <div className="space-y-0.5">
                                      <Label className="text-sm font-medium">
                                        {t('settings.appearance.inheritParentBg')}
                                      </Label>
                                      <p className="text-muted-foreground text-xs">
                                        {t('settings.appearance.inheritParentBgDesc')}
                                      </p>
                                    </div>
                                    <Switch
                                      checked={bgConfig[layerId]?.inherit ?? false}
                                      onCheckedChange={(v) => handleBgInheritChange(layerId, v)}
                                    />
                                  </div>
                                )}
                                {isInheritedLayer && (
                                  <div className="bg-muted/30 text-muted-foreground rounded-lg border px-4 py-3 text-sm">
                                    该层当前直接继承界面背景，下面的资源、效果和 CSS 调节已禁用。
                                  </div>
                                )}
                                <BackgroundUploader
                                  assetId={bgConfig[layerId]?.assetId}
                                  onAssetSelect={(id) => handleBgAssetChange(layerId, id)}
                                  disabled={isInheritedLayer}
                                />
                                <BackgroundEffectsControls
                                  effects={bgConfig[layerId]?.effects ?? defaultBackgroundEffects}
                                  onChange={(effects) => handleBgEffectsChange(layerId, effects)}
                                  disabled={isInheritedLayer}
                                />
                                <ComponentCSSEditor
                                  componentId={layerId}
                                  value={bgConfig[layerId]?.customCSS ?? ''}
                                  onChange={(css) => handleBgCSSChange(layerId, css)}
                                  disabled={isInheritedLayer}
                                />
                              </>
                            )
                          })()}
                        </TabsContent>
                      ))}
                    </Tabs>
                  </div>
                </AccordionContent>
              </AccordionItem>
            </Accordion>
          </div>
        </>
      )}

      {themeConfig.dashboardStyle === 'future-retro' && (
        <div>
          <div className="mb-3 flex items-center justify-between gap-3 sm:mb-4">
            <div>
              <h3 className="text-base font-semibold sm:text-lg">
                {t('settings.appearance.retroConfig')}
              </h3>
              <p className="text-muted-foreground mt-1 text-sm">
                {t('settings.appearance.retroConfigDesc')}
              </p>
            </div>
            <Button
              variant="outline"
              size="sm"
              onClick={() => {
                resetTokenSection('typography')
                updateFutureRetroConfig(DEFAULT_FUTURE_RETRO_STYLE_CONFIG)
              }}
              className="h-8"
            >
              <RotateCcw className="mr-2 h-3.5 w-3.5" />
              {t('settings.appearance.resetDefault')}
            </Button>
          </div>
          <div className="grid gap-3 lg:grid-cols-2">
            <Card className="p-3 sm:p-4">
              <div className="mb-3 flex items-center justify-between">
                <Label>{t('settings.appearance.baseFontSize')}</Label>
                <span className="text-muted-foreground text-sm">{baseFontSizePx}px</span>
              </div>
              <Slider
                aria-label={t('settings.appearance.baseFontSize')}
                value={[baseFontSizePx]}
                min={12}
                max={20}
                step={1}
                onValueChange={(vals) => {
                  updateTokenSection('typography', {
                    ...buildFontSizeTokens(vals[0]),
                  })
                }}
              />
            </Card>

            <Card className="p-3 sm:p-4">
              <div className="mb-3 flex items-center justify-between">
                <div>
                  <Label>{t('settings.appearance.retroPaperWarmth')}</Label>
                  <p className="text-muted-foreground mt-0.5 text-xs">
                    {t('settings.appearance.retroPaperWarmthDesc')}
                  </p>
                </div>
                <span className="text-muted-foreground text-sm">
                  {futureRetroConfig.paperWarmth}%
                </span>
              </div>
              <Slider
                aria-label={t('settings.appearance.retroPaperWarmth')}
                value={[futureRetroConfig.paperWarmth]}
                min={0}
                max={100}
                step={1}
                onValueChange={([paperWarmth]) => updateFutureRetroConfig({ paperWarmth })}
              />
              <div className="text-muted-foreground mt-2 flex justify-between text-xs">
                <span>{t('settings.appearance.retroPaperWhite')}</span>
                <span>{t('settings.appearance.retroPaperWarm')}</span>
              </div>
            </Card>
          </div>

          <Card className="mt-3 p-3 sm:p-4">
            <div>
              <Label>{t('settings.appearance.retroTexture')}</Label>
              <p className="text-muted-foreground mt-0.5 text-xs">
                {t('settings.appearance.retroTextureDesc')}
              </p>
            </div>
            <div className="mt-3 grid grid-cols-2 gap-2 sm:grid-cols-5">
              {futureRetroTextureOptions.map((option) => {
                const selected = futureRetroConfig.textureStyle === option.value
                return (
                  <button
                    key={option.value}
                    type="button"
                    aria-pressed={selected}
                    data-retro-texture-option="true"
                    data-selected={selected ? 'true' : 'false'}
                    className={cn(
                      'focus-visible:ring-ring overflow-hidden rounded-md border text-left transition-colors focus-visible:ring-2 focus-visible:outline-none',
                      selected
                        ? 'border-primary ring-primary/25 ring-2'
                        : 'border-border hover:border-primary/50'
                    )}
                    onClick={() => updateFutureRetroConfig({ textureStyle: option.value })}
                  >
                    <span
                      aria-hidden
                      className="block h-12 border-b"
                      style={{
                        backgroundColor: resolvedTheme === 'dark' ? '#110906' : '#f3e3cc',
                        backgroundImage:
                          option.value === 'none'
                            ? 'none'
                            : buildFutureRetroTexture(
                                option.value,
                                futureRetroConfig.textureIntensity,
                                resolvedTheme === 'dark'
                              ),
                      }}
                    />
                    <span className="block px-2 py-1.5 text-xs font-medium">
                      {t(option.labelKey)}
                    </span>
                  </button>
                )
              })}
            </div>

            <div className="mt-4">
              <div className="mb-3 flex items-center justify-between">
                <Label>{t('settings.appearance.retroTextureIntensity')}</Label>
                <span className="text-muted-foreground text-sm">
                  {futureRetroConfig.textureIntensity}%
                </span>
              </div>
              <Slider
                aria-label={t('settings.appearance.retroTextureIntensity')}
                disabled={futureRetroConfig.textureStyle === 'none'}
                value={[futureRetroConfig.textureIntensity]}
                min={10}
                max={100}
                step={1}
                onValueChange={([textureIntensity]) =>
                  updateFutureRetroConfig({ textureIntensity })
                }
              />
            </div>
          </Card>

          <Card className="mt-3 p-3 sm:p-4">
            <div className="mb-3 flex items-center justify-between">
              <div>
                <Label>{t('settings.appearance.retroPanelDepth')}</Label>
                <p className="text-muted-foreground mt-0.5 text-xs">
                  {t('settings.appearance.retroPanelDepthDesc')}
                </p>
              </div>
              <span className="text-muted-foreground text-sm">{futureRetroConfig.panelDepth}%</span>
            </div>
            <Slider
              aria-label={t('settings.appearance.retroPanelDepth')}
              value={[futureRetroConfig.panelDepth]}
              min={0}
              max={100}
              step={1}
              onValueChange={([panelDepth]) => updateFutureRetroConfig({ panelDepth })}
            />
          </Card>
        </div>
      )}

      {dashboardStyle === 'modern' && (
        <div>
          <div className="mb-3 flex items-center justify-between sm:mb-4">
            <div>
              <h3 className="text-base font-semibold sm:text-lg">
                {t('settings.appearance.customCss')}
              </h3>
              <p className="text-muted-foreground mt-1 text-sm">
                {t('settings.appearance.cssDescription')}
              </p>
            </div>
            <Button
              variant="outline"
              size="sm"
              onClick={() => {
                if (cssDebounceRef.current) {
                  clearTimeout(cssDebounceRef.current)
                  cssDebounceRef.current = null
                }
                setLocalCSS('')
                updateThemeConfig({
                  styleCustomCSS: {
                    ...themeConfig.styleCustomCSS,
                    [dashboardStyle]: '',
                  },
                })
                setCssWarnings([])
              }}
              disabled={!activeCustomCSS}
            >
              <Trash2 className="mr-1 h-4 w-4" />
              {t('settings.appearance.clearCss')}
            </Button>
          </div>

          <Card className="space-y-3 p-3 sm:p-4">
            <CodeEditor
              value={localCSS}
              language="css"
              height="250px"
              placeholder={t('settings.appearance.cssPlaceholder')}
              onChange={handleCSSChange}
            />

            {cssWarnings.length > 0 && (
              <div className="rounded-md border border-yellow-200 bg-yellow-50 p-3 dark:border-yellow-800 dark:bg-yellow-950/30">
                <div className="mb-1 flex items-center gap-2 text-sm font-medium text-yellow-800 dark:text-yellow-200">
                  <AlertTriangle className="h-4 w-4" />
                  {t('settings.appearance.cssWarningTitle')}
                </div>
                <ul className="ml-6 list-disc space-y-0.5 text-xs text-yellow-700 dark:text-yellow-300">
                  {cssWarnings.map((w, i) => (
                    <li key={i}>{w}</li>
                  ))}
                </ul>
              </div>
            )}
          </Card>
        </div>
      )}

      {/* 动效设置 */}
      <div>
        <h3 className="mb-3 text-base font-semibold sm:mb-4 sm:text-lg">
          {t('settings.appearance.animationEffect')}
        </h3>
        <div className="space-y-2 sm:space-y-3">
          {/* 全局动画开关 */}
          <Card className="p-3 sm:p-4">
            <div className="flex items-center justify-between">
              <div className="flex-1 space-y-0.5">
                <Label htmlFor="animations" className="cursor-pointer text-base font-medium">
                  {t('settings.appearance.enableAnimations')}
                </Label>
                <p className="text-muted-foreground text-sm">
                  {t('settings.appearance.enableAnimationsDesc')}
                </p>
              </div>
              <Switch
                id="animations"
                checked={enableAnimations}
                onCheckedChange={setEnableAnimations}
              />
            </div>
          </Card>
        </div>
      </div>

      {/* 主题导入/导出 */}
      {dashboardStyle === 'modern' && (
        <div>
          <h3 className="mb-3 text-base font-semibold sm:mb-4 sm:text-lg">
            {t('settings.appearance.importExportTheme')}
          </h3>
          <Card className="space-y-3 p-3 sm:p-4">
            <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
              {/* 导出按钮 */}
              <Button onClick={handleExport} variant="outline" className="gap-2">
                <Download className="h-4 w-4" />
                {t('settings.appearance.exportTheme')}
              </Button>

              {/* 导入按钮 */}
              <Button
                onClick={() => fileInputRef.current?.click()}
                variant="outline"
                className="gap-2"
              >
                <Upload className="h-4 w-4" />
                {t('settings.appearance.importTheme')}
              </Button>

              {/* 重置按钮 */}
              <AlertDialog>
                <AlertDialogTrigger asChild>
                  <Button variant="outline" className="gap-2">
                    <RotateCcw className="h-4 w-4" />
                    {t('settings.appearance.resetTheme')}
                  </Button>
                </AlertDialogTrigger>
                <AlertDialogContent>
                  <AlertDialogHeader>
                    <AlertDialogTitle>
                      {t('settings.appearance.confirmResetTheme')}
                    </AlertDialogTitle>
                    <AlertDialogDescription>
                      {t('settings.appearance.confirmResetThemeDesc')}
                    </AlertDialogDescription>
                  </AlertDialogHeader>
                  <AlertDialogFooter>
                    <AlertDialogCancel>{t('common.cancel')}</AlertDialogCancel>
                    <AlertDialogAction onClick={handleResetTheme}>
                      {t('settings.appearance.confirmResetAction')}
                    </AlertDialogAction>
                  </AlertDialogFooter>
                </AlertDialogContent>
              </AlertDialog>
            </div>

            {/* 隐藏的文件输入 */}
            <input
              ref={fileInputRef}
              type="file"
              accept=".json"
              onChange={handleImport}
              className="hidden"
            />

            <p className="text-muted-foreground text-xs">{t('settings.appearance.exportDesc')}</p>
          </Card>
        </div>
      )}
    </div>
  )
}

function ColorTokenPreview({
  name,
  value,
  foreground,
  border,
}: {
  name: string
  value: string
  foreground?: string
  border?: boolean
}) {
  return (
    <div className="flex flex-col gap-1.5">
      <div
        className={cn(
          'flex h-16 items-center justify-center rounded-md text-xs font-medium shadow-sm',
          border && 'border-border border'
        )}
        style={{
          backgroundColor: `hsl(${value})`,
          color: foreground ? `hsl(${foreground})` : undefined,
        }}
      >
        Aa
      </div>
      <div className="text-muted-foreground truncate text-center text-xs" title={name}>
        {name}
      </div>
    </div>
  )
}
