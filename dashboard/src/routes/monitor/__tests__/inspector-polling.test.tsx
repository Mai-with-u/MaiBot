import { QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

import { backendApi } from '@/lib/http'
import { createQueryClient } from '@/lib/query'

import { InspectorPanel } from '../inspector-panel'
import { ScheduleInspectorView } from '../schedule-panel'
import { setSubagentPanelState } from '../subagent-panel-state'

vi.mock('@/lib/http', () => ({ backendApi: { get: vi.fn() } }))
vi.mock('../use-maisaka-monitor', () => ({ useSubagentTasks: () => [] }))

const get = vi.mocked(backendApi.get)

afterEach(() => {
  cleanup()
  setSubagentPanelState({ open: false })
  vi.useRealTimers()
})

it('事项在页面可见时刷新，切换筛选时取消原请求', async () => {
  vi.useFakeTimers()
  const visibility = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden')
  get.mockResolvedValue({ items: [] })
  render(
    <QueryClientProvider client={createQueryClient()}>
      <ScheduleInspectorView sessionId={null} />
    </QueryClientProvider>
  )
  async function changeVisibility(state: DocumentVisibilityState, ms: number) {
    visibility.mockReturnValue(state)
    await act(async () => {
      document.dispatchEvent(new Event('visibilitychange', { bubbles: true }))
      await vi.advanceTimersByTimeAsync(ms)
    })
  }
  expect(get).not.toHaveBeenCalled()
  await changeVisibility('visible', 20)
  expect(get).toHaveBeenCalledTimes(1)
  await changeVisibility('hidden', 6500)
  expect(get).toHaveBeenCalledTimes(1)
  get.mockResolvedValueOnce({ items: [] }).mockImplementation(() => new Promise(() => {}))
  await changeVisibility('visible', 6500)
  // 恢复时立即刷新，3 秒后发起的下一次请求未完成，6 秒时不重复请求。
  expect(get).toHaveBeenCalledTimes(3)
  const request = get.mock.calls[2][1]
  fireEvent.click(screen.getByRole('checkbox'))
  expect(request?.signal?.aborted).toBe(true)
  expect(get.mock.calls[3][1]?.query).toEqual({ include_completed: true })
})

it('未选中聊天流时不请求上下文，切换聊天流时取消旧请求', () => {
  get.mockImplementation(() => new Promise(() => {}))
  setSubagentPanelState({ open: true, view: 'stats' })
  const client = createQueryClient()
  const stats = {
    messages: 0,
    cycles: 0,
    toolCalls: 0,
    contextTokens: 0,
    messageImages: null,
    contextSections: [],
    totalPromptTokens: 0,
    totalCompletionTokens: 0,
    cacheHitRate: null,
  }
  const panel = (sessionId: string | null) => (
    <QueryClientProvider client={client}>
      <InspectorPanel stats={stats} sessionId={sessionId} />
    </QueryClientProvider>
  )
  const { rerender, unmount } = render(panel(null))
  expect(get).not.toHaveBeenCalled()
  rerender(panel('a'))
  rerender(panel('b'))
  expect(get.mock.calls.map(([, options]) => options?.query?.session_id)).toEqual(['a', 'b'])
  expect(get.mock.calls[0][1]?.signal?.aborted).toBe(true)
  unmount()
  expect(get.mock.calls[1][1]?.signal?.aborted).toBe(true)
})
