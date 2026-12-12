/**
 * 前端设置管理器
 * 统一管理所有前端 localStorage 设置
 */

import { DEFAULT_ACCENT_COLOR_HSL, isValidHSLString, normalizeAccentColor } from './theme/palette'
import { THEME_STORAGE_KEYS } from './theme/storage'

// 主题键由 theme/storage 维护
export const STORAGE_KEYS = {
  // 外观设置
  ENABLE_ANIMATIONS: 'maibot-animations',
  ENABLE_AVATAR_FETCH: 'maibot-enable-avatar-fetch',

  // 调试设置
  ALWAYS_SHOW_UPDATE_NOTICE: 'maibot-always-show-update-notice',
  ALWAYS_SHOW_UPDATE_BUTTON: 'maibot-always-show-update-button',
  EDIT_DEFAULT_PROMPT: 'maibot-edit-default-prompt',

  // 性能与存储设置
  LOG_CACHE_SIZE: 'maibot-log-cache-size',
  LOG_AUTO_SCROLL: 'maibot-log-auto-scroll',
  LOG_LEVEL_FILTER: 'maibot-log-level-filter',
  LOG_MODULE_FILTER: 'maibot-log-module-filter',
  LOG_FILTERS_OPEN: 'maibot-log-filters-open',
  LOG_FONT_SIZE: 'maibot-log-font-size',
  LOG_LINE_SPACING: 'maibot-log-line-spacing',
  LOG_COLUMN_WIDTH_EXTRA: 'maibot-log-column-width-extra',
  DATA_SYNC_INTERVAL: 'maibot-data-sync-interval',
  WS_RECONNECT_INTERVAL: 'maibot-ws-reconnect-interval',
  WS_MAX_RECONNECT_ATTEMPTS: 'maibot-ws-max-reconnect-attempts',

  // 用户数据
  COMPLETED_TOURS: 'maibot-completed-tours',
  CHAT_USER_ID: 'maibot_webui_user_id',
  CHAT_USER_NAME: 'maibot_webui_user_name',
} as const

const GUIDE_AND_NOTICE_LOCAL_STORAGE_KEYS = [
  STORAGE_KEYS.COMPLETED_TOURS,
  'bot-config-file-mode-notice-dismissed',
  'bot-config-tabs-guide-dismissed',
  'bot-config-experimental-features-notice-dismissed',
  'model-assignment-tour-entry-dismissed',
  'log-viewer-switch-hint-dismissed',
  'plugins-restart-notice-dismissed',
  'memory-quick-start-dismissed',
] as const

const GUIDE_AND_NOTICE_SESSION_STORAGE_KEYS = ['http-warning-dismissed'] as const

/** 资讯的已读记录和首页资讯条的关闭记录。 */
const NEWS_NOTIFICATION_STORAGE_KEYS = ['maibot:news:read', 'maibot:news:strip-dismissed'] as const

export const NOTIFICATIONS_RESET_EVENT = 'maibot-notifications-reset'

// 默认设置值
export const DEFAULT_SETTINGS = {
  // 外观
  theme: 'system' as 'light' | 'dark' | 'system',
  accentColor: DEFAULT_ACCENT_COLOR_HSL,
  enableAnimations: true,
  enableAvatarFetch: true,

  // 调试
  alwaysShowUpdateNotice: false,
  alwaysShowUpdateButton: false,
  editDefaultPrompt: false,

  // 性能与存储
  logCacheSize: 1000,
  logAutoScroll: true,
  logLevelFilter: 'INFO' as 'all' | 'DEBUG' | 'INFO' | 'WARNING' | 'ERROR' | 'CRITICAL',
  logModuleFilter: 'all',
  logFiltersOpen: false,
  logFontSize: 'xs' as 'xs' | 'sm' | 'base',
  logLineSpacing: 4,
  logColumnWidthExtra: 48,
  dataSyncInterval: 30, // 秒
  wsReconnectInterval: 3000, // 毫秒
  wsMaxReconnectAttempts: 10,
}

// 设置类型定义
export type Settings = typeof DEFAULT_SETTINGS

// 可导出的设置（不包含敏感信息）
export type ExportableSettings = Omit<Settings, never> & {
  completedTours?: string[]
}

/**
 * 获取单个设置值
 */
export function getSetting<K extends keyof Settings>(key: K): Settings[K] {
  const storageKey = getStorageKey(key)
  const stored = localStorage.getItem(storageKey)

  if (stored === null) {
    return DEFAULT_SETTINGS[key]
  }

  if (key === 'accentColor') {
    return normalizeAccentColor(stored) as Settings[K]
  }

  // 根据默认值类型进行转换
  const defaultValue = DEFAULT_SETTINGS[key]

  if (typeof defaultValue === 'boolean') {
    return (stored === 'true') as Settings[K]
  }

  if (typeof defaultValue === 'number') {
    const num = parseFloat(stored)
    return (isNaN(num) ? defaultValue : num) as Settings[K]
  }

  return stored as Settings[K]
}

/**
 * 设置单个值
 */
export function setSetting<K extends keyof Settings>(key: K, value: Settings[K]): void {
  const storageKey = getStorageKey(key)
  const stored = key === 'accentColor' ? normalizeAccentColor(String(value)) : value
  localStorage.setItem(storageKey, String(stored))

  // 触发自定义事件，通知其他组件设置已更新
  window.dispatchEvent(
    new CustomEvent('maibot-settings-change', {
      detail: { key, value: stored },
    })
  )
}

/**
 * 获取所有设置
 */
export function getAllSettings(): Settings {
  return {
    theme: getSetting('theme'),
    accentColor: getSetting('accentColor'),
    enableAnimations: getSetting('enableAnimations'),
    enableAvatarFetch: getSetting('enableAvatarFetch'),
    alwaysShowUpdateNotice: getSetting('alwaysShowUpdateNotice'),
    alwaysShowUpdateButton: getSetting('alwaysShowUpdateButton'),
    editDefaultPrompt: getSetting('editDefaultPrompt'),
    logCacheSize: getSetting('logCacheSize'),
    logAutoScroll: getSetting('logAutoScroll'),
    logLevelFilter: getSetting('logLevelFilter'),
    logModuleFilter: getSetting('logModuleFilter'),
    logFiltersOpen: getSetting('logFiltersOpen'),
    logFontSize: getSetting('logFontSize'),
    logLineSpacing: getSetting('logLineSpacing'),
    logColumnWidthExtra: getSetting('logColumnWidthExtra'),
    dataSyncInterval: getSetting('dataSyncInterval'),
    wsReconnectInterval: getSetting('wsReconnectInterval'),
    wsMaxReconnectAttempts: getSetting('wsMaxReconnectAttempts'),
  }
}

/**
 * 导出设置（用于备份）
 */
export function exportSettings(): ExportableSettings {
  const settings = getAllSettings()

  // 添加已完成的引导
  const completedToursStr = localStorage.getItem(STORAGE_KEYS.COMPLETED_TOURS)
  const completedTours = completedToursStr ? JSON.parse(completedToursStr) : []

  return {
    ...settings,
    completedTours,
  }
}

/**
 * 导入设置
 */
export function importSettings(settings: Partial<ExportableSettings>): {
  success: boolean
  imported: string[]
  skipped: string[]
} {
  const imported: string[] = []
  const skipped: string[] = []

  // 验证并导入每个设置
  for (const [key, value] of Object.entries(settings)) {
    if (key === 'completedTours') {
      // 特殊处理已完成的引导
      if (Array.isArray(value)) {
        localStorage.setItem(STORAGE_KEYS.COMPLETED_TOURS, JSON.stringify(value))
        imported.push('completedTours')
      } else {
        skipped.push('completedTours')
      }
      continue
    }

    if (key in DEFAULT_SETTINGS) {
      const settingKey = key as keyof Settings
      const defaultValue = DEFAULT_SETTINGS[settingKey]

      // 类型验证
      if (typeof value === typeof defaultValue) {
        // 额外验证
        if (settingKey === 'theme' && !['light', 'dark', 'system'].includes(value as string)) {
          skipped.push(key)
          continue
        }
        if (settingKey === 'accentColor') {
          const color = (value as string).trim()
          if (!isValidHSLString(color) && !/^#(?:[0-9a-f]{3}){1,2}$/i.test(color)) {
            skipped.push(key)
            continue
          }
        }
        if (settingKey === 'logFontSize' && !['xs', 'sm', 'base'].includes(value as string)) {
          skipped.push(key)
          continue
        }
        if (
          settingKey === 'logLevelFilter' &&
          !['all', 'DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL'].includes(value as string)
        ) {
          skipped.push(key)
          continue
        }

        setSetting(settingKey, value as Settings[typeof settingKey])
        imported.push(key)
      } else {
        skipped.push(key)
      }
    } else {
      skipped.push(key)
    }
  }

  return {
    success: imported.length > 0,
    imported,
    skipped,
  }
}

/**
 * 重置所有设置为默认值
 */
export function resetAllSettings(): void {
  for (const key of Object.keys(DEFAULT_SETTINGS) as (keyof Settings)[]) {
    setSetting(key, DEFAULT_SETTINGS[key])
  }

  // 清除已完成的引导
  localStorage.removeItem(STORAGE_KEYS.COMPLETED_TOURS)

  // 触发全局事件
  window.dispatchEvent(new CustomEvent('maibot-settings-reset'))
}

/**
 * 重置 WebUI 中所有已关闭或已完成的引导与提示。
 * 仅清理提示状态，不影响用户设置、认证信息或业务数据。
 */
export function resetAllGuidesAndNotices(): number {
  let clearedCount = 0

  for (const key of GUIDE_AND_NOTICE_LOCAL_STORAGE_KEYS) {
    if (localStorage.getItem(key) !== null) {
      localStorage.removeItem(key)
      clearedCount += 1
    }
  }

  for (const key of GUIDE_AND_NOTICE_SESSION_STORAGE_KEYS) {
    if (sessionStorage.getItem(key) !== null) {
      sessionStorage.removeItem(key)
      clearedCount += 1
    }
  }

  window.dispatchEvent(new CustomEvent('maibot-guides-reset'))
  return clearedCount
}

/**
 * 调试用：重置所有通知状态，包括资讯已读、资讯条关闭以及各页面提示的关闭记录。
 * 已完成的引导教程不在此列，仍由 resetAllGuidesAndNotices 负责。
 */
export function resetAllNotificationStates(): number {
  let clearedCount = 0
  const localKeys = [
    ...NEWS_NOTIFICATION_STORAGE_KEYS,
    ...GUIDE_AND_NOTICE_LOCAL_STORAGE_KEYS.filter((key) => key !== STORAGE_KEYS.COMPLETED_TOURS),
  ]

  for (const key of localKeys) {
    if (localStorage.getItem(key) !== null) {
      localStorage.removeItem(key)
      clearedCount += 1
    }
  }

  for (const key of GUIDE_AND_NOTICE_SESSION_STORAGE_KEYS) {
    if (sessionStorage.getItem(key) !== null) {
      sessionStorage.removeItem(key)
      clearedCount += 1
    }
  }

  window.dispatchEvent(new CustomEvent(NOTIFICATIONS_RESET_EVENT))
  return clearedCount
}

/**
 * 清除所有本地缓存
 * 注意：认证信息现在存储在 HttpOnly Cookie 中，不受此函数影响
 */
export function clearLocalCache(): { clearedKeys: string[]; preservedKeys: string[] } {
  const clearedKeys: string[] = []
  const preservedKeys: string[] = []

  // 遍历所有 localStorage 项
  const keysToRemove: string[] = []
  for (let i = 0; i < localStorage.length; i++) {
    const key = localStorage.key(i)
    if (key && (key.startsWith('maibot') || key.startsWith('accent-color'))) {
      keysToRemove.push(key)
    }
  }

  // 删除需要清除的 key
  for (const key of keysToRemove) {
    localStorage.removeItem(key)
    clearedKeys.push(key)
  }

  return { clearedKeys, preservedKeys }
}

/**
 * 获取本地存储使用情况
 */
export function getStorageUsage(): {
  used: number
  items: number
  details: { key: string; size: number }[]
} {
  let totalSize = 0
  const details: { key: string; size: number }[] = []

  for (let i = 0; i < localStorage.length; i++) {
    const key = localStorage.key(i)
    if (key) {
      const value = localStorage.getItem(key) || ''
      const size = (key.length + value.length) * 2 // UTF-16 编码，每个字符 2 字节
      totalSize += size
      details.push({ key, size })
    }
  }

  // 按大小排序
  details.sort((a, b) => b.size - a.size)

  return {
    used: totalSize,
    items: localStorage.length,
    details,
  }
}

/**
 * 格式化字节大小
 */
export function formatBytes(bytes: number): string {
  if (bytes === 0) return '0 B'
  const k = 1024
  const sizes = ['B', 'KB', 'MB']
  const i = Math.floor(Math.log(bytes) / Math.log(k))
  return parseFloat((bytes / Math.pow(k, i)).toFixed(2)) + ' ' + sizes[i]
}

// 内部辅助函数：获取 localStorage key
function getStorageKey(settingKey: keyof Settings): string {
  const keyMap: Record<keyof Settings, string> = {
    theme: THEME_STORAGE_KEYS.MODE,
    accentColor: THEME_STORAGE_KEYS.ACCENT,
    enableAnimations: STORAGE_KEYS.ENABLE_ANIMATIONS,
    enableAvatarFetch: STORAGE_KEYS.ENABLE_AVATAR_FETCH,
    alwaysShowUpdateNotice: STORAGE_KEYS.ALWAYS_SHOW_UPDATE_NOTICE,
    alwaysShowUpdateButton: STORAGE_KEYS.ALWAYS_SHOW_UPDATE_BUTTON,
    editDefaultPrompt: STORAGE_KEYS.EDIT_DEFAULT_PROMPT,
    logCacheSize: STORAGE_KEYS.LOG_CACHE_SIZE,
    logAutoScroll: STORAGE_KEYS.LOG_AUTO_SCROLL,
    logLevelFilter: STORAGE_KEYS.LOG_LEVEL_FILTER,
    logModuleFilter: STORAGE_KEYS.LOG_MODULE_FILTER,
    logFiltersOpen: STORAGE_KEYS.LOG_FILTERS_OPEN,
    logFontSize: STORAGE_KEYS.LOG_FONT_SIZE,
    logLineSpacing: STORAGE_KEYS.LOG_LINE_SPACING,
    logColumnWidthExtra: STORAGE_KEYS.LOG_COLUMN_WIDTH_EXTRA,
    dataSyncInterval: STORAGE_KEYS.DATA_SYNC_INTERVAL,
    wsReconnectInterval: STORAGE_KEYS.WS_RECONNECT_INTERVAL,
    wsMaxReconnectAttempts: STORAGE_KEYS.WS_MAX_RECONNECT_ATTEMPTS,
  }
  return keyMap[settingKey]
}
