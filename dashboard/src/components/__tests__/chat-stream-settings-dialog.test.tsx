import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, expect, it, vi } from 'vitest'

import { deleteChatStream, updateChatStreamTalkFrequency } from '@/lib/chat-management-api'

import { ChatStreamSettingsDialog } from '../chat-stream-settings-dialog'

const chat = { session_id: 's1', display_name: '测试群' }
const detail = {
  ...chat,
  platform: 'qq',
  chat_type: 'group',
  target_id: '123',
  adapters: [],
  prompts: { base_prompt: '', chat_prompts: [] },
  talk_frequency: {
    active_group: '工作日',
    base_value: 0.2,
    base_value_label: '0.2',
    effective_value: 0.2,
    effective_value_label: '0.2',
    current_time: '09:00',
    matched_rules: [],
  },
}

vi.mock('@/routes/monitor/use-maisaka-monitor', () => ({ removeDeletedChatFromMonitor: vi.fn() }))
vi.mock('@/lib/chat-management-api', () => ({
  getAdapterPolicyDefaults: async () => ({ group: 'allow', private: 'allow' }),
  getChatStreamDetail: async () => detail,
  updateChatStreamTalkFrequency: vi.fn(async () => detail),
  deleteChatStream: vi.fn(),
}))

afterEach(cleanup)

it('聊天流删除成功后立即显示结果，列表刷新期间无法重复删除', async () => {
  const user = userEvent.setup()
  const client = new QueryClient()
  vi.spyOn(client, 'invalidateQueries').mockReturnValue(new Promise<void>(() => undefined))
  vi.mocked(deleteChatStream).mockResolvedValue({
    success: true,
    session_id: chat.session_id,
    deleted_total: 2,
    items: [{ key: 'messages', label: '消息', count: 2 }],
  })
  const onDeleted = vi.fn()
  render(
    <QueryClientProvider client={client}>
      <ChatStreamSettingsDialog chat={chat} onOpenChange={vi.fn()} onDeleted={onDeleted} />
    </QueryClientProvider>
  )
  await user.click(screen.getByRole('button', { name: '删除聊天流' }))
  await user.type(screen.getByLabelText('请输入完整 session_id 以确认删除'), chat.session_id)
  await user.click(screen.getByRole('button', { name: '永久删除' }))
  await screen.findByText('删除完成')
  expect(onDeleted).toHaveBeenCalledWith(chat.session_id)
  expect(client.invalidateQueries).toHaveBeenCalledWith({ queryKey: ['chat-streams'] })
  expect(screen.queryByRole('button', { name: '永久删除' })).not.toBeInTheDocument()
})

it('新增查看频率只打开草稿，切换视图保留修改，确认保存时才提交', async () => {
  const user = userEvent.setup()
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ChatStreamSettingsDialog chat={chat} onOpenChange={vi.fn()} onDeleted={vi.fn()} />
    </QueryClientProvider>
  )
  const add = await screen.findByRole('button', { name: '新增规则' })
  await user.click(add)
  expect(updateChatStreamTalkFrequency).not.toHaveBeenCalled()
  await user.click(screen.getByRole('button', { name: '取消新增' }))
  await user.click(add)
  await user.click(screen.getByRole('button', { name: '普通' }))
  const input = screen.getByPlaceholderText('* 或 HH:MM-HH:MM')
  await user.clear(input)
  await user.type(input, '08:00-12:00')
  await user.click(screen.getByRole('button', { name: '时间轴' }))
  expect(updateChatStreamTalkFrequency).not.toHaveBeenCalled()
  await user.click(screen.getByRole('button', { name: '保存新增' }))
  await waitFor(() => expect(updateChatStreamTalkFrequency).toHaveBeenCalledTimes(1))
  expect(updateChatStreamTalkFrequency).toHaveBeenCalledWith('s1', {
    active_group: '工作日',
    previous_time: null,
    time: '08:00-12:00',
    value: 1,
    enabled: true,
  })
})
