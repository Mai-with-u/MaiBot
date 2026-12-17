import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

import { stashQuickChatMessage } from '@/lib/quick-chat'

import { ChatPage } from '../index'
import { VIRTUAL_TABS_STORAGE_KEY } from '../types'

const { send, toast } = vi.hoisted(() => ({ send: vi.fn(), toast: vi.fn() }))
vi.mock('@/lib/chat-ws-client', () => ({
  chatWsClient: {
    onSessionMessage: (id: string, listener: (event: object) => void) => {
      listener({ type: 'session_info', session_id: id })
      return () => {}
    },
    openSession: async () => {},
    releaseSession: () => {},
    onConnectionChange: () => () => {},
    sendMessage: send,
  },
}))
vi.mock('@/hooks/use-toast', () => ({ toast, useToast: () => ({ toast }) }))
vi.mock('@/hooks/use-feature-flags', () => ({
  useFeatureFlags: () => ({ flags: { files: true } }),
}))
vi.mock('@/lib/files-api', () => ({
  uploadFile: async (file: File) => ({ name: file.name, file_ref: file.name }),
}))
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key, i18n: { language: 'zh' } }),
}))
vi.mock('@tanstack/react-router', () => ({ useNavigate: () => {}, useRouterState: () => false }))
vi.mock('@tanstack/react-query', () => ({
  useQuery: () => ({ data: [] }),
  useQueryClient: () => {},
}))
vi.mock('@/components/tour/use-tour', () => ({ useTour: () => ({}) }))
vi.mock('@/components/layout/mobile-nav-context', () => ({ useHideMobileTabBar: () => {} }))
vi.mock('@/routes/monitor/use-maisaka-monitor', () => {
  const overview = {
    sessions: new Map(),
    stageStatuses: new Map(),
    latestMessages: new Map(),
    llmNotices: new Map(),
  }
  return { useMaisakaMonitorOverview: () => overview }
})
vi.mock('@/routes/monitor/maisaka-monitor', () => ({ MaisakaMonitor: () => null }))
vi.mock('@/routes/agent', () => ({ AgentPage: () => null }))
vi.mock('@/components/chat-stream-settings-dialog', () => ({
  ChatStreamSettingsDialog: () => null,
}))
vi.mock('../ChatConversationHeader', () => ({ ChatConversationHeader: () => null }))
vi.mock('../MessageList', () => ({ MessageList: () => null }))
vi.mock('../UserEmojiManager', () => ({ UserEmojiManager: () => null }))
vi.mock('../MobileChat', () => ({
  MobileChatList: () => null,
  MobileChatRoomBar: () => null,
  MobileChatRoomTabAvatar: () => null,
}))
vi.mock('../ChatWorkspaceSidebar', () => ({
  ChatWorkspaceSidebar: ({ onSwitch }: { onSwitch: (id: string) => void }) => (
    <>
      <button onClick={() => onSwitch('virtual')}>虚拟</button>
      <button onClick={() => onSwitch('webui-default')}>本地</button>
    </>
  ),
}))

afterEach(() => {
  cleanup()
  localStorage.removeItem(VIRTUAL_TABS_STORAGE_KEY)
})

it('首页带入的消息只发送一次，服务端拒绝时留在输入区', async () => {
  vi.spyOn(console, 'error').mockImplementation(() => {})
  stashQuickChatMessage('来自首页')
  send.mockRejectedValueOnce(new Error('未能接收消息'))
  render(<ChatPage />)
  await waitFor(() => expect(toast).toHaveBeenCalled())
  expect(send).toHaveBeenCalledTimes(1)
  expect(send.mock.calls[0].slice(0, 2)).toEqual(['webui-default', '来自首页'])
  expect(screen.getByRole('textbox')).toHaveValue('来自首页')
})

it('服务端拒绝时保留文字和附件，确认后清除已发送的内容', async () => {
  vi.spyOn(console, 'error').mockImplementation(() => {})
  send.mockRejectedValueOnce(new Error('附件读取失败')).mockResolvedValueOnce(undefined)
  const { container } = render(<ChatPage />)
  const input = screen.getByRole('textbox')
  const button = screen.getByRole('button', { name: 'chat.actions.send' })
  fireEvent.change(input, { target: { value: '带附件' } })
  fireEvent.change(container.querySelector('input[type=file]:not([accept])')!, {
    target: { files: [new File(['abc'], 'a.txt')] },
  })
  await screen.findByText('a.txt')
  fireEvent.change(container.querySelector('input[accept="image/*"]')!, {
    target: { files: [new File(['abc'], 'b.png', { type: 'image/png' })] },
  })
  await screen.findByAltText('b.png')
  fireEvent.click(button)
  await waitFor(() =>
    expect(toast).toHaveBeenCalledWith(expect.objectContaining({ description: '附件读取失败' }))
  )
  expect(input).toHaveValue('带附件')
  expect(screen.getByText('a.txt')).toBeInTheDocument()
  expect(screen.getByAltText('b.png')).toBeInTheDocument()

  fireEvent.click(button)
  await waitFor(() => expect(input).toHaveValue(''))
  expect(send.mock.calls[1]).toEqual(send.mock.calls[0])
  expect(screen.queryByText('a.txt')).toBeNull()
  expect(screen.queryByAltText('b.png')).toBeNull()
})

it('等待确认时可以继续编辑，切换标签后确认只作用于原标签', async () => {
  localStorage.setItem(
    VIRTUAL_TABS_STORAGE_KEY,
    JSON.stringify([{ id: 'virtual', virtualConfig: { userId: '1', platform: 'qq' } }])
  )
  let accept!: () => void
  send.mockReturnValueOnce(
    new Promise<void>((resolve) => {
      accept = resolve
    })
  )
  render(<ChatPage />)
  const input = screen.getByRole('textbox')
  const button = screen.getByRole('button', { name: 'chat.actions.send' })
  fireEvent.change(input, { target: { value: '第一条' } })
  fireEvent.click(button)
  expect(input).toHaveValue('第一条')
  expect(button).toBeDisabled()
  fireEvent.change(input, { target: { value: '第二条' } })
  fireEvent.click(screen.getByText('虚拟'))
  expect(screen.getByRole('textbox')).toHaveValue('')
  fireEvent.change(screen.getByRole('textbox'), { target: { value: '其他会话' } })
  await act(async () => accept())
  expect(screen.getByRole('textbox')).toHaveValue('其他会话')
  fireEvent.click(screen.getByText('本地'))
  expect(screen.getByRole('textbox')).toHaveValue('第二条')
  expect(send).toHaveBeenCalledTimes(1)
})
