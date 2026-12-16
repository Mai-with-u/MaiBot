import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { applyHostUpdate, checkHostUpdate, getHostUpdate } from '../api'
import { HostUpdateSection } from '../HostUpdateSection'

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key, i18n: { language: 'zh-CN' } }),
}))

vi.mock('../api', () => ({
  applyHostUpdate: vi.fn(),
  checkHostUpdate: vi.fn(),
  getHostUpdate: vi.fn(),
}))

const getHostUpdateMock = vi.mocked(getHostUpdate)
const checkHostUpdateMock = vi.mocked(checkHostUpdate)
const applyHostUpdateMock = vi.mocked(applyHostUpdate)

describe('HostUpdateSection', () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval', 'Date'] })
  })

  afterEach(() => {
    cleanup()
    vi.useRealTimers()
    vi.clearAllMocks()
  })

  it('本地时钟大幅快于服务端时，仍依据服务端 previousFinishedAt 变化完成轮询', async () => {
    // 浏览器本地时钟比服务端快 10 天
    vi.setSystemTime(new Date('2026-12-20T00:00:00Z'))
    const serverOldFinishedAt = Math.floor(new Date('2026-12-10T00:00:00Z').getTime() / 1000)
    const serverNewFinishedAt = serverOldFinishedAt + 30

    getHostUpdateMock.mockResolvedValue({
      busy: false,
      local: { version: '1.0.0', commit: 'commit-old' },
      last_result: {
        success: true,
        error: '',
        rollback_error: '',
        started_at: serverOldFinishedAt - 10,
        finished_at: serverOldFinishedAt,
        to_version: '1.0.0',
      },
    })
    checkHostUpdateMock.mockResolvedValue({
      local: { version: '1.0.0', commit: 'commit-old' },
      latest_commit: 'commit-new',
      latest_version: '1.0.1',
      can_apply: true,
      blocker_messages: [],
    })
    applyHostUpdateMock.mockResolvedValue({})

    render(<HostUpdateSection />)
    await act(async () => {
      await Promise.resolve()
    })

    fireEvent.click(screen.getByRole('button', { name: 'hostOperations.check' }))
    await act(async () => {
      await Promise.resolve()
    })

    // 首次返回旧的 finished_at，应继续保持 restarting 状态
    fireEvent.click(screen.getByRole('button', { name: 'hostOperations.apply' }))
    await act(async () => {
      await Promise.resolve()
      await Promise.resolve()
    })
    expect(screen.getByText('hostOperations.restarting')).toBeInTheDocument()

    // 服务端完成更新并返回新的 finished_at（仍远早于浏览器本地时钟）
    getHostUpdateMock.mockResolvedValue({
      busy: false,
      local: { version: '1.0.1', commit: 'commit-new' },
      last_result: {
        success: true,
        error: '',
        rollback_error: '',
        started_at: serverNewFinishedAt - 10,
        finished_at: serverNewFinishedAt,
        to_version: '1.0.1',
      },
    })

    await act(async () => {
      vi.advanceTimersByTime(5000)
      await Promise.resolve()
      await Promise.resolve()
    })

    expect(screen.queryByText('hostOperations.restarting')).not.toBeInTheDocument()
    expect(screen.getByText('hostOperations.updated')).toBeInTheDocument()
  })
})
