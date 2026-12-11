import { normalizeLanguageCode } from '@/i18n/languages'
import type { LanguageCode } from '@/i18n/languages'
import type { FieldSchema, LocalizedText } from '@/types/config-schema'

const LANGUAGE_ALIASES: Record<LanguageCode, string[]> = {
  zh: ['zh_CN', 'zh-CN', 'zh_Hans', 'zh-Hans', 'zh'],
  'zh-TW': ['zh_TW', 'zh-TW', 'zh_Hant', 'zh-Hant', 'zh_HK', 'zh-HK', 'zh_CN', 'zh-CN', 'zh'],
  en: ['en_US', 'en-US', 'en'],
  ja: ['ja_JP', 'ja-JP', 'ja'],
  ko: ['ko_KR', 'ko-KR', 'ko'],
}

export function getLanguageCandidates(language?: string): string[] {
  const normalizedUnderscore = (language || '').replace(/-/g, '_')
  const normalizedHyphen = (language || '').replace(/_/g, '-')
  const canonical = normalizeLanguageCode(language)

  return Array.from(
    new Set(
      [
        normalizedUnderscore,
        normalizedHyphen,
        language || '',
        ...(canonical ? LANGUAGE_ALIASES[canonical] : []),
        'zh_CN',
        'zh-CN',
        'zh',
      ].filter(Boolean)
    )
  )
}

export function resolveLocalizedText(
  text: LocalizedText | undefined,
  language?: string,
  fallback = ''
): string {
  if (!text) {
    return fallback
  }

  if (typeof text === 'string') {
    return text || fallback
  }

  for (const key of getLanguageCandidates(language)) {
    const value = text[key]
    if (value) {
      return value
    }
  }

  return Object.values(text).find(Boolean) ?? fallback
}

export function getAllLocalizedText(text: LocalizedText | undefined): string[] {
  if (!text) {
    return []
  }
  return typeof text === 'string' ? [text] : Object.values(text)
}

export function resolveFieldLabel(field: FieldSchema, language?: string): string {
  return resolveLocalizedText(field.label, language, field.name)
}
