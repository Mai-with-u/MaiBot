import { cleanup, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { ChatConversationHeader } from '../ChatConversationHeader'
import type { ChatTab } from '../types'

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}))

/** jsdom 未实现 Pointer Capture，Radix Popover 打开时会调用 */
function stubPointerCapture() {
  if (!Element.prototype.hasPointerCapture) {
    Element.prototype.hasPointerCapture = () => false
  }
  if (!Element.prototype.setPointerCapture) {
    Element.prototype.setPointerCapture = () => {}
  }
  if (!Element.prototype.releasePointerCapture) {
    Element.prototype.releasePointerCapture = () => {}
  }
}

function makeTab(): ChatTab {
  return {
    id: 'tab-virtual',
    type: 'virtual',
    label: '测试会话',
    messages: [{ id: 'm1', type: 'user', content: '你好', timestamp: 10 }],
    isConnected: true,
    isTyping: false,
    sessionInfo: {},
  }
}

beforeEach(() => {
  stubPointerCapture()
})

afterEach(() => {
  cleanup()
})

describe('ChatConversationHeader 已隐藏消息', () => {
  it('hasHiddenMessages 为 false 时不渲染重新显示按钮', async () => {
    const user = userEvent.setup()
    render(
      <ChatConversationHeader
        tab={makeTab()}
        onClear={vi.fn()}
        hasHiddenMessages={false}
        onRestoreHidden={vi.fn()}
      />
    )

    await user.click(screen.getByRole('button', { name: '会话信息' }))

    expect(screen.queryByRole('button', { name: '重新显示已隐藏的消息' })).not.toBeInTheDocument()
  })

  it('有隐藏消息时，会话信息弹窗中的恢复按钮会触发 onRestoreHidden', async () => {
    const user = userEvent.setup()
    const onRestoreHidden = vi.fn()
    render(
      <ChatConversationHeader
        tab={makeTab()}
        onClear={vi.fn()}
        hasHiddenMessages
        onRestoreHidden={onRestoreHidden}
      />
    )

    await user.click(screen.getByRole('button', { name: '会话信息' }))

    await user.click(screen.getByRole('button', { name: '重新显示已隐藏的消息' }))
    expect(onRestoreHidden).toHaveBeenCalledOnce()
  })
})
