// WebUI 支持的界面语言定义与 BCP-47 归一化工具
export const LANGUAGE_CODES = ['zh', 'zh-TW', 'en', 'ja', 'ko'] as const

export type LanguageCode = (typeof LANGUAGE_CODES)[number]

export const LANGUAGE_NAMES: Record<LanguageCode, string> = {
  zh: '简体中文',
  'zh-TW': '繁體中文',
  en: 'English',
  ja: '日本語',
  ko: '한국어',
}

const TRADITIONAL_CHINESE_SUBTAGS = new Set(['hant', 'tw', 'hk', 'mo'])

/**
 * 将浏览器的 BCP-47 / 下划线语言代码归一化到 WebUI 支持的规范语言代码。
 * 按脚本子标签优先于区域子标签处理，例如 `zh-Hans-TW` 归为 `zh`，`zh-Hant` / `zh-HK` 归为 `zh-TW`。
 */
export function normalizeLanguageCode(language?: string): LanguageCode | null {
  if (!language) {
    return null
  }

  const subtags = language
    .trim()
    .replace(/_/g, '-')
    .toLowerCase()
    .split('-')
    .filter(Boolean)

  if (subtags.length === 0) {
    return null
  }

  const [primary, ...rest] = subtags
  if (primary === 'zh') {
    if (rest.includes('hans')) {
      return 'zh'
    }
    if (rest.some((tag) => TRADITIONAL_CHINESE_SUBTAGS.has(tag))) {
      return 'zh-TW'
    }
    return 'zh'
  }

  if (primary === 'en' || primary === 'ja' || primary === 'ko') {
    return primary
  }

  return null
}

/**
 * 将语言代码解析为受支持的规范语言代码，不支持或缺失时回退到指定默认语言。
 */
export function resolveLanguageCode(
  language?: string,
  fallback: LanguageCode = 'zh'
): LanguageCode {
  return normalizeLanguageCode(language) ?? fallback
}
