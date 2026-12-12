import { fireEvent, render, screen } from '@testing-library/react'
import { expect, it, vi } from 'vitest'

import { DesktopPetCardBody } from '../DesktopPetCard'

vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }))

it('待办读取失败时保留桌宠状态与聊天功能，恢复后才显示空列表', async () => {
  const status = {
    enabled: true,
    supported: true,
    running: true,
    mode: 'local',
    ready: true,
    visible: true,
    error: '',
    skin_id: 'builtin',
    thinking: false,
    bubble: '你好',
    todos: null,
  } as const
  const onChanged = vi.fn()
  const { rerender } = render(<DesktopPetCardBody status={status} onChanged={onChanged} />)
  expect(screen.getByRole('alert')).toHaveTextContent('observation.pet.todosLoadFailed')
  expect(screen.getByText('你好')).toBeInTheDocument()
  expect(screen.getByRole('textbox')).toBeEnabled()
  rerender(
    <DesktopPetCardBody
      status={{ ...status, todos: { pending: 0, items: [] } }}
      onChanged={onChanged}
    />
  )
  expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  fireEvent.click(screen.getByRole('button', { name: 'observation.pet.todosLabel' }))
  expect(await screen.findByText('observation.pet.todosEmpty')).toBeInTheDocument()
})
