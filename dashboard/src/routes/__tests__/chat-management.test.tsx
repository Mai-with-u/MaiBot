import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { ChatManagementPage } from '../chat-management'
import * as api from '@/lib/sharing-groups-api'
import * as chats from '@/lib/chat-management-api'

vi.mock('@/lib/sharing-groups-api', () => ({
  getSharingGroups: vi.fn(),
  saveSharingGroup: vi.fn(),
  deleteSharingGroup: vi.fn(),
}))
vi.mock('@/lib/chat-management-api', () => ({ getAllChatStreams: vi.fn() }))
const group: api.SharingGroup = {
  id: 'uuid-a',
  name: '日常伙伴',
  color: '#39845A',
  note: '',
  enabled: true,
  revision: 1,
  member_ids: [],
  rules: [],
  resolved_ids: [],
  capabilities: { expression: true, memory: true },
  created_at: 1,
  updated_at: 1,
}
beforeEach(() => {
  vi.clearAllMocks()
  window.history.replaceState(null, '', '/')
  vi.mocked(api.getSharingGroups).mockResolvedValue({
    data: [group],
    capabilities: { expression: '表达', jargon: '黑话', memory: '记忆' },
  })
  vi.mocked(chats.getAllChatStreams).mockResolvedValue([])
  vi.mocked(api.saveSharingGroup).mockResolvedValue(group)
})
afterEach(cleanup)
function show() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(
    <QueryClientProvider client={client}>
      <ChatManagementPage />
    </QueryClientProvider>
  )
}
it('一个组只显示一个节点，能力作为开关和图层', async () => {
  show()
  const graph = await screen.findByRole('region', { name: '相通关系图' })
  expect(within(graph).getAllByRole('button', { name: /日常伙伴/ })).toHaveLength(1)
  expect(screen.queryByRole('tablist')).not.toBeInTheDocument()
})
it('关系图和成员编辑共用完整列表，能定位第 1001 个聊天', async () => {
  const user = userEvent.setup()
  const member = { session_id: 'late', display_name: '很久没发言的群' } as chats.ChatStream
  const recent = Array.from({ length: 1000 }, (_, index) => ({
    ...member,
    session_id: String(index),
    display_name: `聊天 ${index}`,
  }))
  vi.mocked(chats.getAllChatStreams).mockResolvedValue([...recent, member])
  vi.mocked(api.getSharingGroups).mockResolvedValueOnce({
    data: [{ ...group, member_ids: ['late'], resolved_ids: ['late'] }],
    capabilities: { expression: '表达', jargon: '黑话', memory: '记忆' },
  })
  show()
  const graph = await screen.findByRole('region', { name: '相通关系图' })
  expect(within(graph).getByText(member.display_name)).toBeInTheDocument()
  await user.click(within(graph).getByRole('button', { name: /日常伙伴/ }))
  await user.type(await screen.findByPlaceholderText('搜索聊天名称'), '很久')
  expect(await screen.findByRole('checkbox', { name: '选择 很久没发言的群' })).toBeChecked()
  expect(screen.queryByText('未找到聊天流')).not.toBeInTheDocument()
  expect(chats.getAllChatStreams).toHaveBeenCalledTimes(1)
})
it('聊天列表读取失败时保留错误和重试入口', async () => {
  vi.mocked(chats.getAllChatStreams).mockRejectedValueOnce(new Error('读取超时'))
  show()
  expect(await screen.findByRole('alert')).toHaveTextContent('读取超时')
  await userEvent.click(screen.getByRole('button', { name: '重试' }))
  await screen.findByRole('region', { name: '相通关系图' })
})
it('稳定 ID 直达编辑，名称颜色备注及能力一起保存', async () => {
  const user = userEvent.setup()
  window.history.replaceState(null, '', '/?group=uuid-a')
  show()
  const dialog = await screen.findByRole('dialog')
  const name = within(dialog).getByRole('textbox', { name: '名称' })
  await user.clear(name)
  await user.type(name, '新名字')
  await user.type(within(dialog).getByRole('textbox', { name: '备注' }), '备注内容')
  fireEvent.change(within(dialog).getByLabelText('颜色'), { target: { value: '#397fae' } })
  await user.click(within(dialog).getByRole('switch', { name: '共享黑话' }))
  await user.click(within(dialog).getByRole('button', { name: '保存' }))
  await waitFor(() =>
    expect(api.saveSharingGroup).toHaveBeenCalledWith(
      expect.objectContaining({
        name: '新名字',
        note: '备注内容',
        color: '#397fae',
        revision: 1,
        capabilities: { expression: true, memory: true, jargon: true },
      }),
      'uuid-a'
    )
  )
})
it('创建独立组时无需切换类别', async () => {
  const user = userEvent.setup()
  show()
  await user.click(await screen.findByRole('button', { name: '新建相通组' }))
  const dialog = await screen.findByRole('dialog')
  await user.type(within(dialog).getByRole('textbox', { name: '名称' }), '新组')
  await user.click(within(dialog).getByRole('button', { name: '保存' }))
  await waitFor(() =>
    expect(api.saveSharingGroup).toHaveBeenCalledWith(
      expect.objectContaining({ name: '新组', note: '', member_ids: [] }),
      undefined
    )
  )
})
it('画布滚轮缩放后可重置', async () => {
  const user = userEvent.setup()
  show()
  const graph = await screen.findByRole('region', { name: '相通关系图' })
  fireEvent.wheel(graph, { deltaY: -10000, clientX: 200, clientY: 100 })
  expect(screen.getByText('250%')).toBeInTheDocument()
  await user.click(screen.getByRole('button', { name: '重置' }))
  expect(screen.getByText('100%')).toBeInTheDocument()
})
