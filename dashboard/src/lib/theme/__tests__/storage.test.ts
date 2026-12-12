/**
 * theme/storage 单元测试：验证主题配置在 localStorage 中的
 * 读取归一化、保存、部分更新、导入导出与重置。
 */
import { beforeEach, describe, expect, it } from 'vitest'

import entryHtml from '../../../../index.html?raw'
import { DEFAULT_ACCENT_COLOR_HSL } from '../palette'
import {
  THEME_STORAGE_KEYS,
  exportThemeJSON,
  importThemeJSON,
  loadThemeConfig,
  resetThemeToDefault,
  saveThemeConfig,
  saveThemePartial,
} from '../storage'
import { DEFAULT_DASHBOARD_STYLE, DEFAULT_DASHBOARD_STYLE_CONFIG } from '../tokens'
import type { UserThemeConfig } from '../tokens'

/** 构造一份合法的完整主题配置，按需覆盖字段 */
const buildConfig = (overrides: Partial<UserThemeConfig> = {}): UserThemeConfig => ({
  selectedPreset: 'light',
  accentColor: DEFAULT_ACCENT_COLOR_HSL,
  styleTokenOverrides: {},
  styleCustomCSS: {},
  styleBackgroundConfig: {},
  dashboardStyle: 'future-retro',
  styleConfig: DEFAULT_DASHBOARD_STYLE_CONFIG,
  ...overrides,
})

beforeEach(() => {
  localStorage.clear()
})

describe('首帧主题', () => {
  function renderFirstFrame() {
    const page = new DOMParser().parseFromString(entryHtml, 'text/html')
    const initTheme = new Function('document', page.head.querySelector('script')!.text)
    initTheme(page)
    return page.documentElement.className
  }

  it.each(['ui-theme', 'maibot-ui-theme'])('首次沿用 %s，重置后跟随系统', (key) => {
    localStorage.setItem(key, 'dark')
    expect(renderFirstFrame()).toBe('dark')
    expect(localStorage.getItem(THEME_STORAGE_KEYS.MODE)).toBe('dark')
    resetThemeToDefault()
    expect(renderFirstFrame()).toBe('light')
  })

  it('新旧键共存时以当前模式为准，重置后不会闪回旧模式', () => {
    localStorage.setItem('ui-theme', 'dark')
    localStorage.setItem('maibot-ui-theme', 'dark')
    localStorage.setItem(THEME_STORAGE_KEYS.MODE, 'light')
    expect(renderFirstFrame()).toBe('light')
    resetThemeToDefault()
    expect(renderFirstFrame()).toBe('light')
  })
})

describe('loadThemeConfig', () => {
  it('存储为空时返回默认配置', () => {
    expect(loadThemeConfig()).toEqual({
      selectedPreset: 'light',
      accentColor: DEFAULT_ACCENT_COLOR_HSL,
      styleTokenOverrides: {},
      styleCustomCSS: {},
      styleBackgroundConfig: {},
      dashboardStyle: 'millennium',
      styleConfig: DEFAULT_DASHBOARD_STYLE_CONFIG,
    })
  })

  it('读取已存值并逐字段归一化', () => {
    localStorage.setItem(THEME_STORAGE_KEYS.PRESET, 'ocean')
    // 十六进制强调色会被转换为 HSL 字符串
    localStorage.setItem(THEME_STORAGE_KEYS.ACCENT, '#ff0000')
    localStorage.setItem(THEME_STORAGE_KEYS.DASHBOARD_STYLE, 'modern')
    // 未知风格 key（bogus）应被丢弃
    localStorage.setItem(
      THEME_STORAGE_KEYS.STYLE_OVERRIDES,
      JSON.stringify({
        modern: { color: { primary: '1 2% 3%' } },
        bogus: { color: { primary: '9 9% 9%' } },
      })
    )
    // 自定义 CSS 只保留 modern 风格
    localStorage.setItem(
      THEME_STORAGE_KEYS.STYLE_CUSTOM_CSS,
      JSON.stringify({ modern: '.a { color: red; }', 'future-retro': '.b {}' })
    )
    localStorage.setItem(
      THEME_STORAGE_KEYS.STYLE_BACKGROUND_CONFIG,
      JSON.stringify({ modern: { card: { type: 'none' } }, junk: 1 })
    )
    // 旧版关闭纸面颗粒会迁移为无纹理，其余非法字段回退或限制在有效范围。
    localStorage.setItem(
      THEME_STORAGE_KEYS.STYLE_CONFIG,
      JSON.stringify({
        futureRetro: {
          paperTexture: false,
          paperWarmth: 180,
          textureIntensity: -20,
          panelDepth: 'deep',
        },
      })
    )

    const config = loadThemeConfig()

    expect(config.selectedPreset).toBe('ocean')
    expect(config.accentColor).toBe('0 100% 50%')
    expect(config.dashboardStyle).toBe('modern')
    expect(config.styleTokenOverrides).toEqual({ modern: { color: { primary: '1 2% 3%' } } })
    expect(config.styleCustomCSS).toEqual({ modern: '.a { color: red; }' })
    expect(config.styleBackgroundConfig).toEqual({ modern: { card: { type: 'none' } } })
    expect(config.styleConfig).toEqual({
      millennium: { colorfulIcons: false },
      futureRetro: {
        paperWarmth: 100,
        textureStyle: 'none',
        textureIntensity: 0,
        panelDepth: 100,
      },
    })
  })

  it('渲染时逐项报告损坏的样式，导出时停止并指出损坏的键', () => {
    localStorage.setItem(THEME_STORAGE_KEYS.STYLE_OVERRIDES, '{broken')
    localStorage.setItem(THEME_STORAGE_KEYS.STYLE_CUSTOM_CSS, 'not-json')
    localStorage.setItem(THEME_STORAGE_KEYS.STYLE_BACKGROUND_CONFIG, '[]')
    localStorage.setItem(THEME_STORAGE_KEYS.STYLE_CONFIG, '')

    const errors: Error[] = []
    const config = loadThemeConfig((error) => errors.push(error))

    expect(errors.map((error) => error.message)).toEqual([
      expect.stringContaining(THEME_STORAGE_KEYS.STYLE_OVERRIDES),
      expect.stringContaining(THEME_STORAGE_KEYS.STYLE_CUSTOM_CSS),
      expect.stringContaining(THEME_STORAGE_KEYS.STYLE_BACKGROUND_CONFIG),
      expect.stringContaining(THEME_STORAGE_KEYS.STYLE_CONFIG),
    ])
    expect(errors[0].cause).toBeInstanceOf(SyntaxError)
    expect(exportThemeJSON).toThrow(THEME_STORAGE_KEYS.STYLE_OVERRIDES)
    expect(config.styleTokenOverrides).toEqual({})
    expect(config.styleCustomCSS).toEqual({})
    expect(config.styleBackgroundConfig).toEqual({})
    expect(config.styleConfig).toEqual(DEFAULT_DASHBOARD_STYLE_CONFIG)
  })

  it('非法的 dashboardStyle 与强调色回退默认值', () => {
    localStorage.setItem(THEME_STORAGE_KEYS.DASHBOARD_STYLE, 'neon')
    localStorage.setItem(THEME_STORAGE_KEYS.ACCENT, 'garbage')

    const config = loadThemeConfig()

    expect(config.dashboardStyle).toBe(DEFAULT_DASHBOARD_STYLE)
    expect(config.accentColor).toBe(DEFAULT_ACCENT_COLOR_HSL)
  })
})

describe('saveThemeConfig', () => {
  it('归一化后写入各存储 key', () => {
    saveThemeConfig(
      buildConfig({
        selectedPreset: 'dark',
        // 默认强调色的十六进制形式会被归一化回默认 HSL
        accentColor: '#55AB49',
        // future-retro 的自定义 CSS 不受支持，保存时会被丢弃
        styleCustomCSS: { 'future-retro': '.x {}' },
        dashboardStyle: 'modern',
      })
    )

    expect(localStorage.getItem(THEME_STORAGE_KEYS.PRESET)).toBe('dark')
    expect(localStorage.getItem(THEME_STORAGE_KEYS.ACCENT)).toBe(DEFAULT_ACCENT_COLOR_HSL)
    expect(localStorage.getItem(THEME_STORAGE_KEYS.DASHBOARD_STYLE)).toBe('modern')
    expect(JSON.parse(localStorage.getItem(THEME_STORAGE_KEYS.STYLE_CUSTOM_CSS)!)).toEqual({})
    expect(JSON.parse(localStorage.getItem(THEME_STORAGE_KEYS.STYLE_OVERRIDES)!)).toEqual({})
    expect(JSON.parse(localStorage.getItem(THEME_STORAGE_KEYS.STYLE_CONFIG)!)).toEqual(
      DEFAULT_DASHBOARD_STYLE_CONFIG
    )
  })
})

describe('saveThemePartial', () => {
  it('仅修改强调色和界面风格时保留其他键的原文', () => {
    const css = '{broken'
    const background = '{ "modern": {}, "extra": {} }'
    localStorage.setItem(THEME_STORAGE_KEYS.STYLE_CUSTOM_CSS, css)
    localStorage.setItem(THEME_STORAGE_KEYS.STYLE_BACKGROUND_CONFIG, background)

    saveThemePartial({ accentColor: '#ff0000' })
    saveThemePartial({ dashboardStyle: 'modern' })

    expect(localStorage.getItem(THEME_STORAGE_KEYS.STYLE_CUSTOM_CSS)).toBe(css)
    expect(localStorage.getItem(THEME_STORAGE_KEYS.STYLE_BACKGROUND_CONFIG)).toBe(background)
    expect(localStorage.getItem(THEME_STORAGE_KEYS.ACCENT)).toBe('0 100% 50%')
    expect(localStorage.length).toBe(4)
  })

  it('只覆盖给定字段并保留其余已存配置', () => {
    saveThemeConfig(buildConfig({ selectedPreset: 'dark', dashboardStyle: 'future-retro' }))

    saveThemePartial({ dashboardStyle: 'modern' })

    const config = loadThemeConfig()
    expect(config.selectedPreset).toBe('dark')
    expect(config.dashboardStyle).toBe('modern')
  })
})

describe('exportThemeJSON', () => {
  it('导出的 JSON 可解析且等于当前配置', () => {
    saveThemeConfig(buildConfig({ selectedPreset: 'dark', dashboardStyle: 'modern' }))

    const json = exportThemeJSON()

    expect(JSON.parse(json)).toEqual(loadThemeConfig())
  })
})

describe('importThemeJSON', () => {
  it('非法 JSON 时返回失败与格式错误信息', () => {
    const result = importThemeJSON('{oops')

    expect(result.success).toBe(false)
    expect(result.errors).toHaveLength(1)
    expect(result.errors[0]).toContain('Invalid JSON format')
  })

  it('非对象 JSON 时返回失败', () => {
    expect(importThemeJSON('42')).toEqual({
      success: false,
      errors: ['Configuration must be a JSON object'],
    })
  })

  it('缺少必填字段时汇总所有错误', () => {
    const result = importThemeJSON('{}')

    expect(result.success).toBe(false)
    expect(result.errors).toEqual([
      'selectedPreset must be a string',
      'accentColor must be a string',
    ])
  })

  it('可选字段类型错误时报告错误且不写入存储', () => {
    const result = importThemeJSON(
      JSON.stringify({
        selectedPreset: 'light',
        accentColor: '#123456',
        styleTokenOverrides: 'oops',
        dashboardStyle: 42,
      })
    )

    expect(result.success).toBe(false)
    expect(result.errors).toEqual([
      'styleTokenOverrides must be an object',
      'dashboardStyle must be a string',
    ])
    expect(localStorage.getItem(THEME_STORAGE_KEYS.PRESET)).toBeNull()
  })

  it('合法配置导入成功并落盘', () => {
    const result = importThemeJSON(
      JSON.stringify({
        selectedPreset: 'dark',
        accentColor: '200 50% 40%',
        dashboardStyle: 'modern',
        styleCustomCSS: { modern: '.a { color: red; }' },
      })
    )

    expect(result).toEqual({ success: true, errors: [] })
    expect(localStorage.getItem(THEME_STORAGE_KEYS.PRESET)).toBe('dark')
    expect(localStorage.getItem(THEME_STORAGE_KEYS.ACCENT)).toBe('200 50% 40%')
    expect(localStorage.getItem(THEME_STORAGE_KEYS.DASHBOARD_STYLE)).toBe('modern')
    expect(JSON.parse(localStorage.getItem(THEME_STORAGE_KEYS.STYLE_CUSTOM_CSS)!)).toEqual({
      modern: '.a { color: red; }',
    })
  })
})

describe('resetThemeToDefault', () => {
  it('移除所有主题相关存储 key', () => {
    saveThemeConfig(buildConfig())
    localStorage.setItem(THEME_STORAGE_KEYS.MODE, 'dark')

    resetThemeToDefault()

    Object.values(THEME_STORAGE_KEYS).forEach((key) => {
      expect(localStorage.getItem(key)).toBeNull()
    })
  })
})
