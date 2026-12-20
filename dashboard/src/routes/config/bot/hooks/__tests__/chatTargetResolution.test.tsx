import { act, renderHook } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

import { resolveChatTargets, type ChatStream } from '@/lib/chat-management-api'

import { useExactChatTargetResolution } from '../fields/scopeFields'

vi.mock('@/lib/chat-management-api', () => ({ resolveChatTargets: vi.fn() }))

afterEach(() => {
  vi.useRealTimers()
})

it('重新打开配置页时重新解析上次不存在的聊天流', async () => {
  vi.useFakeTimers()
  const session = { session_id: 'new-session' } as ChatStream
  vi.mocked(resolveChatTargets)
    .mockResolvedValueOnce([{ found: false, session: null }])
    .mockResolvedValueOnce([{ found: true, session }])

  const open = () => renderHook(() => useExactChatTargetResolution('qq', '123', 'group', true))
  const first = open()
  await act(async () => {
    await vi.runAllTimersAsync()
  })
  expect(first.result.current.status).toBe('missing')
  first.unmount()

  const second = open()
  await act(async () => {
    await vi.runAllTimersAsync()
  })
  expect(second.result.current).toEqual({ status: 'found', session })
})
