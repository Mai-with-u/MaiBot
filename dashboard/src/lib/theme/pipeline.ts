import type { ThemeTokens, UserThemeConfig } from './tokens'

import {
  generatePalette,
  getModernChartCompanions,
  getReadableForeground,
  isDefaultAccentColor,
} from './palette'
import { getPresetById } from './presets'
import { sanitizeCSS } from './sanitizer'
import {
  DEFAULT_DASHBOARD_STYLE,
  defaultDarkTokens,
  defaultLightTokens,
  futureRetroDarkTokens,
  futureRetroLightTokens,
  millenniumDarkTokens,
  millenniumLightTokens,
  tokenToCSSVarName,
} from './tokens'

const CUSTOM_CSS_ID = 'maibot-custom-css'
const COMPONENT_CSS_ID_PREFIX = 'maibot-bg-css-'
const COMPONENT_IDS = ['page', 'sidebar', 'header', 'card', 'dialog'] as const
const DEFAULT_PRIMARY_COLOR_HSL = defaultLightTokens.color.primary

const mergeTokens = (base: ThemeTokens, overrides: Partial<ThemeTokens>): ThemeTokens => {
  return {
    color: {
      ...base.color,
      ...(overrides.color ?? {}),
    },
    typography: {
      ...base.typography,
      ...(overrides.typography ?? {}),
    },
    visual: {
      ...base.visual,
      ...(overrides.visual ?? {}),
    },
    layout: {
      ...base.layout,
      ...(overrides.layout ?? {}),
    },
    animation: {
      ...base.animation,
      ...(overrides.animation ?? {}),
    },
  }
}

const buildTokens = (config: UserThemeConfig, isDark: boolean): ThemeTokens => {
  const baseTokens = isDark ? defaultDarkTokens : defaultLightTokens
  let mergedTokens = mergeTokens(baseTokens, {
    color: generatePalette(DEFAULT_PRIMARY_COLOR_HSL, isDark),
  })

  if (config.accentColor) {
    if (isDefaultAccentColor(config.accentColor)) {
      mergedTokens = mergeTokens(mergedTokens, {
        color: {
          ...mergedTokens.color,
          accent: config.accentColor,
          'accent-foreground': getReadableForeground(config.accentColor),
        },
      })
    } else {
      mergedTokens = mergeTokens(mergedTokens, {
        color: generatePalette(config.accentColor, isDark),
      })
    }
  }

  if (
    config.selectedPreset &&
    config.selectedPreset !== 'light' &&
    config.selectedPreset !== 'dark'
  ) {
    const preset = getPresetById(config.selectedPreset)
    if (preset?.tokens) {
      mergedTokens = mergeTokens(mergedTokens, preset.tokens)
    }
  }

  const dashboardStyle = config.dashboardStyle ?? DEFAULT_DASHBOARD_STYLE

  if (dashboardStyle === 'future-retro') {
    mergedTokens = mergeTokens(
      mergedTokens,
      isDark ? futureRetroDarkTokens : futureRetroLightTokens
    )
  } else if (dashboardStyle === 'millennium') {
    mergedTokens = mergeTokens(mergedTokens, isDark ? millenniumDarkTokens : millenniumLightTokens)
  }

  const styleTokenOverrides = config.styleTokenOverrides?.[dashboardStyle]

  if (styleTokenOverrides) {
    mergedTokens = mergeTokens(mergedTokens, styleTokenOverrides)
  }

  return mergedTokens
}

export function getComputedTokens(config: UserThemeConfig, isDark: boolean): ThemeTokens {
  return buildTokens(config, isDark)
}

export function injectTokensAsCSS(tokens: ThemeTokens, target: HTMLElement): void {
  Object.entries(tokens.color).forEach(([key, value]) => {
    target.style.setProperty(tokenToCSSVarName('color', key), String(value))
  })

  Object.entries(tokens.typography).forEach(([key, value]) => {
    target.style.setProperty(tokenToCSSVarName('typography', key), String(value))
  })

  Object.entries(tokens.visual).forEach(([key, value]) => {
    target.style.setProperty(tokenToCSSVarName('visual', key), String(value))
  })

  Object.entries(tokens.layout).forEach(([key, value]) => {
    target.style.setProperty(tokenToCSSVarName('layout', key), String(value))
  })

  Object.entries(tokens.animation).forEach(([key, value]) => {
    target.style.setProperty(tokenToCSSVarName('animation', key), String(value))
  })
}

export function injectCustomCSS(css: string): void {
  if (css.trim().length === 0) {
    removeCustomCSS()
    return
  }

  const existing = document.getElementById(CUSTOM_CSS_ID)
  if (existing) {
    existing.textContent = css
    return
  }

  const style = document.createElement('style')
  style.id = CUSTOM_CSS_ID
  style.textContent = css
  document.head.appendChild(style)
}

export function removeCustomCSS(): void {
  const existing = document.getElementById(CUSTOM_CSS_ID)
  if (existing) {
    existing.remove()
  }
}

/**
 * 为指定组件注入自定义 CSS
 * 使用独立的 style 标签,CSS 经过 sanitize 处理
 * @param css - 要注入的 CSS 字符串
 * @param componentId - 组件标识符 (page/sidebar/header/card/dialog)
 */
export function injectComponentCSS(css: string, componentId: string): void {
  const styleId = `${COMPONENT_CSS_ID_PREFIX}${componentId}`

  if (css.trim().length === 0) {
    removeComponentCSS(componentId)
    return
  }

  const sanitized = sanitizeCSS(css)
  const sanitizedCss = sanitized.css

  if (sanitizedCss.trim().length === 0) {
    removeComponentCSS(componentId)
    return
  }

  const existing = document.getElementById(styleId)
  if (existing) {
    existing.textContent = sanitizedCss
    return
  }

  const style = document.createElement('style')
  style.id = styleId
  style.textContent = sanitizedCss
  document.head.appendChild(style)
}

/**
 * 移除指定组件的自定义 CSS
 */
export function removeComponentCSS(componentId: string): void {
  const styleId = `${COMPONENT_CSS_ID_PREFIX}${componentId}`
  document.getElementById(styleId)?.remove()
}

/**
 * 移除所有组件的自定义 CSS
 */
export function removeAllComponentCSS(): void {
  COMPONENT_IDS.forEach(removeComponentCSS)
}

export function applyThemePipeline(config: UserThemeConfig, isDark: boolean): void {
  const root = document.documentElement
  const tokens = buildTokens(config, isDark)
  const dashboardStyle = config.dashboardStyle ?? DEFAULT_DASHBOARD_STYLE
  // 仅原版风格开放自定义 CSS；未来复古与千禧的外观由各自的样式表完整接管。
  const customCSS =
    dashboardStyle === 'modern' ? config.styleCustomCSS?.[dashboardStyle] : undefined
  const backgroundConfig = config.styleBackgroundConfig?.[dashboardStyle]

  injectTokensAsCSS(tokens, root)

  // 原版风格的桌面端样式表（styles/modern.css）用这组变量替换图表的系列 2–5；手机端和其它风格不读取它们。
  const modernChartKeys = ['chart-2', 'chart-3', 'chart-4', 'chart-5'] as const
  if (dashboardStyle === 'modern') {
    const companions = isDefaultAccentColor(config.accentColor)
      ? getModernChartCompanions(isDark)
      : modernChartKeys.map((key) => tokens.color[key])
    modernChartKeys.forEach((key, index) => {
      root.style.setProperty(`--modern-${key}`, companions[index])
    })
  } else {
    modernChartKeys.forEach((key) => root.style.removeProperty(`--modern-${key}`))
  }
  if (customCSS) {
    const sanitized = sanitizeCSS(customCSS)
    if (sanitized.css.trim().length > 0) {
      injectCustomCSS(sanitized.css)
    } else {
      removeCustomCSS()
    }
  } else {
    removeCustomCSS()
  }

  // 应用组件级 CSS(注入顺序在全局 CSS 之后)
  if (backgroundConfig) {
    const { page, sidebar, header, card, dialog } = backgroundConfig
    ;[
      ['page', page],
      ['sidebar', sidebar],
      ['header', header],
      ['card', card],
      ['dialog', dialog],
    ].forEach(([id, cfg]) => {
      if (cfg && typeof cfg === 'object' && 'customCSS' in cfg && cfg.customCSS) {
        injectComponentCSS(cfg.customCSS, id as string)
      } else {
        removeComponentCSS(id as string)
      }
    })
  } else {
    removeAllComponentCSS()
  }
}
