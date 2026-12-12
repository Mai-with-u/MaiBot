/**
 * 主题配置的 localStorage 存储管理模块。
 */

import { normalizeAccentColor } from './palette'
import {
  DASHBOARD_STYLES,
  DEFAULT_DASHBOARD_STYLE,
  DEFAULT_FUTURE_RETRO_STYLE_CONFIG,
} from './tokens'
import type {
  BackgroundConfigMap,
  DashboardStyle,
  DashboardStyleConfig,
  StyleBackgroundConfigMap,
  StyleCustomCSS,
  StyleTokenOverrides,
  UserThemeConfig,
} from './tokens'

export const THEME_STORAGE_KEYS = {
  MODE: 'maibot-theme-mode',
  PRESET: 'maibot-theme-preset',
  ACCENT: 'maibot-theme-accent',
  STYLE_OVERRIDES: 'maibot-theme-style-overrides',
  STYLE_CUSTOM_CSS: 'maibot-theme-style-custom-css',
  STYLE_BACKGROUND_CONFIG: 'maibot-theme-style-background',
  DASHBOARD_STYLE: 'maibot-theme-dashboard-style',
  STYLE_CONFIG: 'maibot-theme-style-config',
} as const

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value)

type ImportThemeConfigRecord = Record<string, unknown> &
  Pick<UserThemeConfig, 'selectedPreset' | 'accentColor'>

function validateImportTheme(
  config: Record<string, unknown>,
  errors: string[]
): config is ImportThemeConfigRecord {
  if (typeof config.selectedPreset !== 'string') {
    errors.push('selectedPreset must be a string')
  }
  if (typeof config.accentColor !== 'string') {
    errors.push('accentColor must be a string')
  }
  for (const key of [
    'styleTokenOverrides',
    'styleCustomCSS',
    'styleBackgroundConfig',
    'styleConfig',
  ]) {
    if (config[key] !== undefined && !isRecord(config[key])) {
      errors.push(`${key} must be an object`)
    }
  }
  if (config.dashboardStyle !== undefined && typeof config.dashboardStyle !== 'string') {
    errors.push('dashboardStyle must be a string')
  }
  return errors.length === 0
}

function normalizeDashboardStyle(value: unknown): DashboardStyle {
  if (DASHBOARD_STYLES.includes(value as DashboardStyle)) {
    return value as DashboardStyle
  }

  return DEFAULT_DASHBOARD_STYLE
}

function normalizeStyleTokenOverrides(value: unknown): StyleTokenOverrides {
  if (!isRecord(value)) {
    return {}
  }

  const nextOverrides: StyleTokenOverrides = {}
  for (const style of DASHBOARD_STYLES) {
    if (isRecord(value[style])) {
      nextOverrides[style] = value[style] as StyleTokenOverrides[typeof style]
    }
  }

  return nextOverrides
}

function normalizeStyleCustomCSS(value: unknown): StyleCustomCSS {
  if (!isRecord(value)) {
    return {}
  }

  const nextCustomCSS: StyleCustomCSS = {}
  if (typeof value.modern === 'string') {
    nextCustomCSS.modern = value.modern
  }

  return nextCustomCSS
}

function normalizeStyleBackgroundConfig(value: unknown): StyleBackgroundConfigMap {
  if (!isRecord(value)) {
    return {}
  }

  const nextBackgroundConfig: StyleBackgroundConfigMap = {}
  for (const style of DASHBOARD_STYLES) {
    if (isRecord(value[style])) {
      nextBackgroundConfig[style] = value[style] as BackgroundConfigMap
    }
  }

  return nextBackgroundConfig
}

function normalizeStyleConfig(value: unknown): DashboardStyleConfig {
  const config = isRecord(value) ? value : {}
  const futureRetro = isRecord(config.futureRetro) ? config.futureRetro : {}
  const textureStyles = new Set(['fine', 'coarse', 'dot-grid', 'ruled', 'none'])
  const clampPercent = (candidate: unknown, fallback: number) =>
    typeof candidate === 'number' && Number.isFinite(candidate)
      ? Math.max(0, Math.min(100, candidate))
      : fallback
  const legacyTextureStyle =
    futureRetro.paperTexture === false ? 'none' : DEFAULT_FUTURE_RETRO_STYLE_CONFIG.textureStyle

  return {
    millennium: {
      colorfulIcons: isRecord(config.millennium) && config.millennium.colorfulIcons === true,
    },
    futureRetro: {
      paperWarmth: clampPercent(
        futureRetro.paperWarmth,
        DEFAULT_FUTURE_RETRO_STYLE_CONFIG.paperWarmth
      ),
      textureStyle:
        typeof futureRetro.textureStyle === 'string' && textureStyles.has(futureRetro.textureStyle)
          ? (futureRetro.textureStyle as DashboardStyleConfig['futureRetro']['textureStyle'])
          : legacyTextureStyle,
      textureIntensity: clampPercent(
        futureRetro.textureIntensity,
        DEFAULT_FUTURE_RETRO_STYLE_CONFIG.textureIntensity
      ),
      panelDepth: clampPercent(
        futureRetro.panelDepth,
        DEFAULT_FUTURE_RETRO_STYLE_CONFIG.panelDepth
      ),
    },
  }
}

export function loadThemeConfig(onError?: (error: Error) => void): UserThemeConfig {
  // 页面可报告损坏的样式项并继续渲染其他项，导出时则必须读取完整配置。
  function readStyle(key: string) {
    const value = localStorage.getItem(key)
    if (value === null) return
    try {
      const data: unknown = JSON.parse(value)
      if (!isRecord(data)) throw new TypeError('主题样式必须是对象')
      return data
    } catch (cause) {
      const error = new Error(`无法解析本地主题配置 ${key}`, { cause })
      if (!onError) throw error
      onError(error)
    }
  }

  return {
    selectedPreset: localStorage.getItem(THEME_STORAGE_KEYS.PRESET) || 'light',
    accentColor: normalizeAccentColor(localStorage.getItem(THEME_STORAGE_KEYS.ACCENT)),
    styleTokenOverrides: normalizeStyleTokenOverrides(
      readStyle(THEME_STORAGE_KEYS.STYLE_OVERRIDES)
    ),
    styleCustomCSS: normalizeStyleCustomCSS(readStyle(THEME_STORAGE_KEYS.STYLE_CUSTOM_CSS)),
    styleBackgroundConfig: normalizeStyleBackgroundConfig(
      readStyle(THEME_STORAGE_KEYS.STYLE_BACKGROUND_CONFIG)
    ),
    dashboardStyle: normalizeDashboardStyle(
      localStorage.getItem(THEME_STORAGE_KEYS.DASHBOARD_STYLE)
    ),
    styleConfig: normalizeStyleConfig(readStyle(THEME_STORAGE_KEYS.STYLE_CONFIG)),
  }
}

export function saveThemeConfig(config: UserThemeConfig): void {
  saveThemePartial({ ...config, styleBackgroundConfig: config.styleBackgroundConfig ?? {} })
}

export function saveThemePartial(config: Partial<UserThemeConfig>): void {
  const keys = THEME_STORAGE_KEYS
  if (config.selectedPreset !== undefined) localStorage.setItem(keys.PRESET, config.selectedPreset)
  if (config.accentColor !== undefined) {
    localStorage.setItem(keys.ACCENT, normalizeAccentColor(config.accentColor))
  }
  if (config.dashboardStyle !== undefined) {
    localStorage.setItem(keys.DASHBOARD_STYLE, normalizeDashboardStyle(config.dashboardStyle))
  }
  if (config.styleTokenOverrides !== undefined) {
    localStorage.setItem(
      keys.STYLE_OVERRIDES,
      JSON.stringify(normalizeStyleTokenOverrides(config.styleTokenOverrides))
    )
  }
  if (config.styleCustomCSS !== undefined) {
    localStorage.setItem(
      keys.STYLE_CUSTOM_CSS,
      JSON.stringify(normalizeStyleCustomCSS(config.styleCustomCSS))
    )
  }
  if (config.styleBackgroundConfig !== undefined) {
    localStorage.setItem(
      keys.STYLE_BACKGROUND_CONFIG,
      JSON.stringify(normalizeStyleBackgroundConfig(config.styleBackgroundConfig))
    )
  }
  if (config.styleConfig !== undefined) {
    localStorage.setItem(
      keys.STYLE_CONFIG,
      JSON.stringify(normalizeStyleConfig(config.styleConfig))
    )
  }
}

export function exportThemeJSON(): string {
  const config = loadThemeConfig()
  return JSON.stringify(config, null, 2)
}

export function importThemeJSON(json: string): { success: boolean; errors: string[] } {
  const errors: string[] = []

  let config: unknown
  try {
    config = JSON.parse(json)
  } catch (error) {
    return {
      success: false,
      errors: [`Invalid JSON format: ${error instanceof Error ? error.message : 'Unknown error'}`],
    }
  }

  if (!isRecord(config)) {
    return {
      success: false,
      errors: ['Configuration must be a JSON object'],
    }
  }

  if (!validateImportTheme(config, errors)) {
    return { success: false, errors }
  }

  saveThemeConfig({
    selectedPreset: config.selectedPreset,
    accentColor: config.accentColor,
    styleTokenOverrides: normalizeStyleTokenOverrides(config.styleTokenOverrides),
    styleCustomCSS: normalizeStyleCustomCSS(config.styleCustomCSS),
    styleBackgroundConfig: normalizeStyleBackgroundConfig(config.styleBackgroundConfig),
    dashboardStyle: normalizeDashboardStyle(config.dashboardStyle),
    styleConfig: normalizeStyleConfig(config.styleConfig),
  })

  return { success: true, errors: [] }
}

export function resetThemeToDefault(): void {
  Object.values(THEME_STORAGE_KEYS).forEach((key) => {
    localStorage.removeItem(key)
  })
}
