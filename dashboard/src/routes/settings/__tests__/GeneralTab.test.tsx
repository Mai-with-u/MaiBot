import { cleanup, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { GeneralTab } from '../GeneralTab'

if (!Element.prototype.hasPointerCapture) {
  Element.prototype.hasPointerCapture = () => false
}
if (!Element.prototype.setPointerCapture) {
  Element.prototype.setPointerCapture = () => {}
}
if (!Element.prototype.releasePointerCapture) {
  Element.prototype.releasePointerCapture = () => {}
}

const i18nMocks = vi.hoisted(() => {
  const t = (key: string) => key
  return {
    t,
    resolvedLanguage: 'zh' as string | undefined,
    language: 'zh',
    changeLanguage: vi.fn(),
  }
})

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: i18nMocks.t,
    i18n: {
      resolvedLanguage: i18nMocks.resolvedLanguage,
      language: i18nMocks.language,
      changeLanguage: i18nMocks.changeLanguage,
    },
  }),
}))

vi.mock('../component-library', () => ({
  ComponentLibrary: () => null,
}))

vi.mock('@/host/HostUpdateSection', () => ({
  HostUpdateSection: () => null,
}))

beforeEach(() => {
  i18nMocks.resolvedLanguage = 'zh'
  i18nMocks.language = 'zh'
  i18nMocks.changeLanguage.mockReset()
})

afterEach(() => {
  cleanup()
})

describe('GeneralTab', () => {
  it('当前语言为 zh-TW 时保持选中繁體中文且不会被截断回简体中文', () => {
    i18nMocks.resolvedLanguage = 'zh-TW'
    i18nMocks.language = 'zh-TW'

    render(<GeneralTab />)

    const select = screen.getByRole('combobox', { name: 'header.switchLanguage' })
    expect(select).toHaveTextContent('繁體中文')
    expect(select).not.toHaveTextContent('简体中文')
  })

  it('选择繁體中文会调用 i18n.changeLanguage("zh-TW")', async () => {
    const user = userEvent.setup({ pointerEventsCheck: 0 })
    render(<GeneralTab />)

    const select = screen.getByRole('combobox', { name: 'header.switchLanguage' })
    expect(select).toHaveTextContent('简体中文')

    await user.click(select)
    await user.click(await screen.findByRole('option', { name: '繁體中文' }))

    expect(i18nMocks.changeLanguage).toHaveBeenCalledWith('zh-TW')
  })
})
