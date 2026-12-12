import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { expect, it, vi } from 'vitest'

import { backendApi } from '@/lib/http'
import { FilesPage } from './index'

vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }))
vi.mock('@/hooks/use-feature-flags', () => ({
  useFeatureFlags: () => ({ flags: { files: true } }),
}))
vi.mock('@/lib/http', () => ({ backendApi: { get: vi.fn() } }))

const chats = [
  { session_id: 'a', name: '聊天 A' },
  { session_id: 'b', name: '聊天 B' },
]
const listing = (name: string, state = 'ready') => ({
  items: [{ name, file_ref: 'doc', state, size: 1 }],
  usage: { used_bytes: 1, reserved_bytes: 0, max_bytes: 10, max_file_bytes: 5 },
})

function openFiles() {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <FilesPage />
    </QueryClientProvider>
  )
}

it('手动刷新各查询一次，预览已就绪的文件不刷新列表', async () => {
  vi.mocked(backendApi.get).mockImplementation(async (path) => {
    if (path.endsWith('/chats')) return chats
    if (path.endsWith('/text'))
      return { text: '正文', offset: 0, next_offset: 2, total_characters: 2 }
    return listing('test.txt')
  })
  openFiles()
  const read = await screen.findByText('files.read')
  const refresh = screen.getByText('files.refresh')
  vi.mocked(backendApi.get).mockClear()
  fireEvent.click(refresh)
  await waitFor(() => expect(refresh).toBeEnabled())
  expect(
    vi
      .mocked(backendApi.get)
      .mock.calls.map(([path]) => path)
      .sort()
  ).toEqual(['/api/webui/files', '/api/webui/files/chats'])
  fireEvent.click(read)
  expect(await screen.findByText('正文')).toBeInTheDocument()
  expect(backendApi.get).toHaveBeenCalledTimes(3)
})

it('首次预览远端文件只更新文件列表和容量，不重读会话清单', async () => {
  let state = 'remote'
  vi.mocked(backendApi.get).mockImplementation(async (path) => {
    if (path.endsWith('/chats')) return chats
    if (path.endsWith('/text')) {
      state = 'ready'
      return { text: '正文', offset: 0, next_offset: 2, total_characters: 2 }
    }
    return listing('remote.txt', state)
  })
  openFiles()
  fireEvent.click(await screen.findByText('files.read'))
  expect(await screen.findByText(/files.state.ready/)).toBeInTheDocument()
  expect(backendApi.get).toHaveBeenCalledTimes(4)
})

it('切换会话后旧响应不能覆盖新列表，筛选不会重读会话清单', async () => {
  let finishA!: (value: ReturnType<typeof listing>) => void
  const pending = new Promise<ReturnType<typeof listing>>((resolve) => {
    finishA = resolve
  })
  vi.mocked(backendApi.get).mockImplementation(async (path, options) => {
    if (path.endsWith('/chats')) return chats
    if (options?.query?.session_id === 'a') return pending
    return listing(options?.query?.session_id === 'b' ? 'B.txt' : 'all.txt')
  })
  openFiles()
  await screen.findByText('all.txt')
  for (const { name } of chats) {
    fireEvent.keyDown(screen.getByRole('combobox', { name: 'files.chat' }), { key: 'ArrowDown' })
    fireEvent.click(await screen.findByRole('option', { name }))
  }
  await screen.findByText('B.txt')
  await act(async () => finishA(listing('A.txt')))
  expect(screen.getByText('B.txt')).toBeInTheDocument()
  expect(screen.queryByText('A.txt')).not.toBeInTheDocument()
  expect(
    vi.mocked(backendApi.get).mock.calls.filter(([path]) => path.endsWith('/chats'))
  ).toHaveLength(1)
})
