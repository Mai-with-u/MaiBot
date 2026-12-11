import type { BackendModule, ResourceKey } from 'i18next'
import LanguageDetector from 'i18next-browser-languagedetector'
import { initReactI18next } from 'react-i18next'
import i18next from 'i18next'

import { LANGUAGE_CODES, normalizeLanguageCode } from './languages'
import type { LanguageCode } from './languages'

interface LocaleModule {
  default: ResourceKey
}

const LOCALE_LOADERS = {
  en: () => import('./locales/en.json'),
  ja: () => import('./locales/ja.json'),
  ko: () => import('./locales/ko.json'),
  zh: () => import('./locales/zh.json'),
  'zh-TW': () => import('./locales/zh-TW.json'),
} satisfies Record<LanguageCode, () => Promise<LocaleModule>>

const localeBackend: BackendModule = {
  type: 'backend',
  init() {},
  read(language, _namespace, callback) {
    const normalizedLanguage = normalizeLanguageCode(language)
    if (!normalizedLanguage) {
      callback(new Error(`不支持的语言：${language}`), false)
      return
    }

    const loader = LOCALE_LOADERS[normalizedLanguage]
    void loader().then(
      (module) => callback(null, module.default),
      (error: unknown) =>
        callback(error instanceof Error ? error : new Error(`加载语言包 ${language} 失败`), false)
    )
  },
}

function updateDocumentLanguage(language: string) {
  if (typeof document !== 'undefined') {
    document.documentElement.lang = language
  }
}

i18next.on('languageChanged', updateDocumentLanguage)

await i18next
  .use(LanguageDetector)
  .use(localeBackend)
  .use(initReactI18next)
  .init({
    fallbackLng: {
      'zh-TW': ['zh', 'en'],
      default: ['en'],
    },
    supportedLngs: LANGUAGE_CODES,
    load: 'currentOnly',
    interpolation: {
      escapeValue: false,
    },
    detection: {
      order: ['localStorage', 'navigator'],
      lookupLocalStorage: 'maibot-locale',
      caches: ['localStorage'],
      convertDetectedLanguage: (language) => normalizeLanguageCode(language) ?? language,
    },
    keySeparator: '.',
  })

updateDocumentLanguage(i18next.resolvedLanguage ?? i18next.language)

export default i18next
