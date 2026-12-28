import { render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import { FieldEnvNote } from './FieldEnvNote'

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, options: { name: string }) => `${key}:${options.name}`,
  }),
}))

describe('FieldEnvNote', () => {
  it.each([
    ['', true, 'available'],
    [undefined, true, 'available'],
    ['', false, 'notSet'],
    ['  ', false, 'notSet'],
    ['filled', true, 'overridden'],
    ['filled', false, 'overridden'],
  ])('值为 %j、变量已设置 %s 时显示 %s', (value, available, state) => {
    render(<FieldEnvNote field={{ env: 'DEMO_KEY', env_available: available }} value={value} />)
    expect(screen.getByText(`pluginConfigEnv.${state}:DEMO_KEY`)).toBeInTheDocument()
  })

  it('没有声明环境变量时不显示', () => {
    const { container } = render(<FieldEnvNote field={{}} value="" />)
    expect(container).toBeEmptyDOMElement()
  })
})
