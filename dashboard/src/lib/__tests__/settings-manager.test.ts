import { beforeEach, describe, expect, it } from 'vitest'

import {
  DEFAULT_SETTINGS,
  STORAGE_KEYS,
  clearLocalCache,
  exportSettings,
  formatBytes,
  getAllSettings,
  getSetting,
  getStorageUsage,
  importSettings,
  resetAllSettings,
  setSetting,
} from '../settings-manager'
import { loadThemeConfig, THEME_STORAGE_KEYS } from '../theme/storage'

describe('settings-manager', () => {
  beforeEach(() => {
    localStorage.clear()
  })

  describe('getSetting', () => {
    it('未存储时返回默认值', () => {
      expect(getSetting('theme')).toBe('system')
      expect(getSetting('logCacheSize')).toBe(1000)
      expect(getSetting('enableAnimations')).toBe(true)
    })

    it('按默认值类型解析布尔与数字', () => {
      localStorage.setItem(STORAGE_KEYS.ENABLE_ANIMATIONS, 'false')
      localStorage.setItem(STORAGE_KEYS.LOG_CACHE_SIZE, '250')
      localStorage.setItem(STORAGE_KEYS.LOG_LINE_SPACING, '2.5')

      expect(getSetting('enableAnimations')).toBe(false)
      expect(getSetting('logCacheSize')).toBe(250)
      expect(getSetting('logLineSpacing')).toBe(2.5)
    })

    it('数字设置存储了非法值时回落到默认值', () => {
      localStorage.setItem(STORAGE_KEYS.LOG_CACHE_SIZE, 'not-a-number')
      expect(getSetting('logCacheSize')).toBe(1000)
    })

    it('字符串设置原样返回存储值', () => {
      localStorage.setItem(STORAGE_KEYS.LOG_LEVEL_FILTER, 'ERROR')
      expect(getSetting('logLevelFilter')).toBe('ERROR')
    })
  })

  describe('setSetting', () => {
    it('写入 localStorage 并派发设置变更事件', () => {
      const events: CustomEvent[] = []
      const handler = (event: Event) => {
        events.push(event as CustomEvent)
      }
      window.addEventListener('maibot-settings-change', handler)

      try {
        setSetting('logCacheSize', 500)
      } finally {
        window.removeEventListener('maibot-settings-change', handler)
      }

      expect(localStorage.getItem(STORAGE_KEYS.LOG_CACHE_SIZE)).toBe('500')
      expect(events).toHaveLength(1)
      expect(events[0].detail).toEqual({ key: 'logCacheSize', value: 500 })
    })
  })

  describe('getAllSettings / exportSettings', () => {
    it('空存储时 getAllSettings 等于默认设置', () => {
      expect(getAllSettings()).toEqual(DEFAULT_SETTINGS)
    })

    it('导出当前主题模式、归一化的强调色和已完成的引导', () => {
      localStorage.setItem(STORAGE_KEYS.COMPLETED_TOURS, JSON.stringify(['tour-a']))
      localStorage.setItem('maibot-ui-theme', 'light')
      localStorage.setItem('accent-color', '#0000ff')
      localStorage.setItem(THEME_STORAGE_KEYS.MODE, 'dark')
      localStorage.setItem(THEME_STORAGE_KEYS.ACCENT, '#ff0000')

      const exported = exportSettings()
      expect(exported.theme).toBe('dark')
      expect(exported.accentColor).toBe('0 100% 50%')
      expect(exported.completedTours).toEqual(['tour-a'])
    })

    it('exportSettings 无引导记录时 completedTours 为空数组', () => {
      expect(exportSettings().completedTours).toEqual([])
    })
  })

  describe('importSettings', () => {
    it('旧备份跳过已移除的首页刷新间隔，继续导入其他设置', () => {
      const backup = { dataSyncInterval: 10, enableAnimations: false }
      expect(importSettings(backup)).toEqual({
        success: true,
        imported: ['enableAnimations'],
        skipped: ['dataSyncInterval'],
      })
      expect(exportSettings()).not.toHaveProperty('dataSyncInterval')
      expect(localStorage.getItem('enable-animations')).toBe('false')
    })

    it('旧备份的主题字段写入当前主题存储，保留其他外观配置', () => {
      localStorage.setItem(THEME_STORAGE_KEYS.DASHBOARD_STYLE, 'modern')
      const result = importSettings({ theme: 'dark', accentColor: '#00ff00' })

      expect(result.imported).toEqual(['theme', 'accentColor'])
      expect(localStorage.getItem(THEME_STORAGE_KEYS.MODE)).toBe('dark')
      expect(localStorage.getItem(THEME_STORAGE_KEYS.ACCENT)).toBe('120 100% 50%')
      expect(loadThemeConfig()).toMatchObject({
        accentColor: '120 100% 50%',
        dashboardStyle: 'modern',
      })
      expect(localStorage.getItem('maibot-ui-theme')).toBeNull()
      expect(localStorage.getItem('accent-color')).toBeNull()
    })

    it('导入合法设置并跳过非法与未知项', () => {
      const result = importSettings({
        theme: 'dark',
        logCacheSize: 200,
        logFontSize: 'xl' as unknown as 'xs', // 非法枚举值应被跳过
        unknownKey: 'x',
      } as Parameters<typeof importSettings>[0])

      expect(result.success).toBe(true)
      expect(result.imported).toEqual(['theme', 'logCacheSize'])
      expect(result.skipped).toEqual(['logFontSize', 'unknownKey'])
      expect(getSetting('theme')).toBe('dark')
      expect(getSetting('logCacheSize')).toBe(200)
    })

    it('类型不匹配的值被跳过', () => {
      const result = importSettings({
        logCacheSize: '200' as unknown as number,
      })

      expect(result.success).toBe(false)
      expect(result.skipped).toEqual(['logCacheSize'])
      expect(getSetting('logCacheSize')).toBe(1000)
    })

    it('非法主题、强调色与日志级别被跳过', () => {
      localStorage.setItem(THEME_STORAGE_KEYS.ACCENT, '120 100% 50%')
      const result = importSettings({
        theme: 'rainbow' as unknown as 'dark',
        accentColor: '#xyz',
        logLevelFilter: 'VERBOSE' as unknown as 'INFO',
      })

      expect(result.success).toBe(false)
      expect(result.skipped).toEqual(['theme', 'accentColor', 'logLevelFilter'])
      expect(loadThemeConfig().accentColor).toBe('120 100% 50%')
    })

    it('completedTours 为数组时写入，非数组时跳过', () => {
      const arrayResult = importSettings({ completedTours: ['a', 'b'] })
      expect(arrayResult.imported).toEqual(['completedTours'])
      expect(localStorage.getItem(STORAGE_KEYS.COMPLETED_TOURS)).toBe(JSON.stringify(['a', 'b']))

      const invalidResult = importSettings({
        completedTours: 'oops' as unknown as string[],
      })
      expect(invalidResult.skipped).toEqual(['completedTours'])
    })
  })

  describe('resetAllSettings', () => {
    it('重置全部设置为默认值并清除引导记录', () => {
      localStorage.setItem(THEME_STORAGE_KEYS.MODE, 'dark')
      localStorage.setItem(THEME_STORAGE_KEYS.ACCENT, '0 100% 50%')
      setSetting('logCacheSize', 42)
      localStorage.setItem(STORAGE_KEYS.COMPLETED_TOURS, JSON.stringify(['tour-a']))

      const resetEvents: Event[] = []
      const handler = (event: Event) => {
        resetEvents.push(event)
      }
      window.addEventListener('maibot-settings-reset', handler)

      try {
        resetAllSettings()
      } finally {
        window.removeEventListener('maibot-settings-reset', handler)
      }

      expect(getAllSettings()).toEqual(DEFAULT_SETTINGS)
      expect(localStorage.getItem(THEME_STORAGE_KEYS.MODE)).toBe('system')
      expect(loadThemeConfig().accentColor).toBe(DEFAULT_SETTINGS.accentColor)
      expect(localStorage.getItem(STORAGE_KEYS.COMPLETED_TOURS)).toBeNull()
      expect(resetEvents).toHaveLength(1)
    })
  })

  describe('clearLocalCache', () => {
    it('清除 maibot、accent-color 前缀及 enable-animations 键，保留第三方键', () => {
      localStorage.setItem('maibot-ui-theme', 'dark')
      localStorage.setItem('maibot_user_id', 'user-1')
      localStorage.setItem('accent-color', '1 2% 3%')
      localStorage.setItem(STORAGE_KEYS.ENABLE_ANIMATIONS, 'false')
      localStorage.setItem('third-party-key', 'keep')

      const result = clearLocalCache()

      expect(result.clearedKeys.sort()).toEqual([
        'accent-color',
        'enable-animations',
        'maibot-ui-theme',
        'maibot_user_id',
      ])
      expect(localStorage.getItem('third-party-key')).toBe('keep')
      expect(localStorage.getItem('maibot-ui-theme')).toBeNull()
      expect(localStorage.getItem(STORAGE_KEYS.ENABLE_ANIMATIONS)).toBeNull()
    })
  })

  describe('getStorageUsage', () => {
    it('按 UTF-16 双字节统计大小并按大小降序排列', () => {
      localStorage.setItem('a', 'xy') // (1 + 2) * 2 = 6
      localStorage.setItem('bb', 'wxyz') // (2 + 4) * 2 = 12

      const usage = getStorageUsage()

      expect(usage.items).toBe(2)
      expect(usage.used).toBe(18)
      expect(usage.details).toEqual([
        { key: 'bb', size: 12 },
        { key: 'a', size: 6 },
      ])
    })
  })

  describe('formatBytes', () => {
    it('格式化 0、整数与小数进位', () => {
      expect(formatBytes(0)).toBe('0 B')
      expect(formatBytes(512)).toBe('512 B')
      expect(formatBytes(2048)).toBe('2 KB')
      expect(formatBytes(1536)).toBe('1.5 KB')
      expect(formatBytes(3 * 1024 * 1024)).toBe('3 MB')
    })
  })
})
