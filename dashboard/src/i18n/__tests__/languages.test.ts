// @vitest-environment node
import { describe, expect, it } from 'vitest'

import {
  LANGUAGE_CODES,
  LANGUAGE_NAMES,
  normalizeLanguageCode,
  resolveLanguageCode,
} from '../languages'

describe('i18n/languages', () => {
  it('暴露受支持语言清单与原生展示名称', () => {
    expect(LANGUAGE_CODES).toEqual(['zh', 'zh-TW', 'en', 'ja', 'ko'])
    expect(LANGUAGE_NAMES).toEqual({
      zh: '简体中文',
      'zh-TW': '繁體中文',
      en: 'English',
      ja: '日本語',
      ko: '한국어',
    })
  })

  it.each([
    ['zh', 'zh'],
    ['zh-CN', 'zh'],
    ['zh_CN', 'zh'],
    ['zh-SG', 'zh'],
    ['zh-Hans', 'zh'],
    ['zh-Hans-HK', 'zh'],
    ['zh-Hans-TW', 'zh'],
    ['zh-TW', 'zh-TW'],
    ['zh_TW', 'zh-TW'],
    ['zh-tw', 'zh-TW'],
    ['zh-HK', 'zh-TW'],
    ['zh-MO', 'zh-TW'],
    ['zh-Hant', 'zh-TW'],
    ['zh-Hant-TW', 'zh-TW'],
    ['zh-Hant-SG', 'zh-TW'],
    ['  zh_Hant_HK  ', 'zh-TW'],
    ['en', 'en'],
    ['en-US', 'en'],
    ['ja', 'ja'],
    ['ja-JP', 'ja'],
    ['ko', 'ko'],
    ['ko-KR', 'ko'],
    ['fr', null],
    ['de-DE', null],
    ['', null],
    ['   ', null],
    [undefined, null],
  ] as const)('normalizeLanguageCode(%s) => %s', (input, expected) => {
    expect(normalizeLanguageCode(input)).toBe(expected)
  })

  it('resolveLanguageCode 对不受支持或缺失值返回默认语言', () => {
    expect(resolveLanguageCode('zh-TW')).toBe('zh-TW')
    expect(resolveLanguageCode('zh-HK')).toBe('zh-TW')
    expect(resolveLanguageCode('fr')).toBe('zh')
    expect(resolveLanguageCode(undefined, 'en')).toBe('en')
  })
})
