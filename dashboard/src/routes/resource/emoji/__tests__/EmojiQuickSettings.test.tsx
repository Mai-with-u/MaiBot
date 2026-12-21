import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { EmojiQuickSettings } from '../EmojiQuickSettings'

const hoisted = vi.hoisted(() => ({
  toastMock: vi.fn(),
  updateBotConfigSectionMock: vi.fn(),
  refreshEmojiLibraryMock: vi.fn(),
}))

vi.mock('@/hooks/use-toast', () => ({ useToast: () => ({ toast: hoisted.toastMock }) }))
vi.mock('@/lib/config-api', () => ({
  updateBotConfigSection: hoisted.updateBotConfigSectionMock,
}))
vi.mock('@/lib/emoji-api', () => ({
  refreshEmojiLibrary: hoisted.refreshEmojiLibraryMock,
}))

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

function renderQuickSettings(
  overrides: Partial<React.ComponentProps<typeof EmojiQuickSettings>> = {}
) {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  })
  const onSaved = vi.fn().mockResolvedValue(undefined)
  const onRefreshed = vi.fn().mockResolvedValue(undefined)

  render(
    <QueryClientProvider client={queryClient}>
      <EmojiQuickSettings
        maxCount={64}
        autoRegister={true}
        replaceWhenFull={true}
        checkInterval={10}
        onSaved={onSaved}
        onRefreshed={onRefreshed}
        {...overrides}
      />
    </QueryClientProvider>
  )

  return { onSaved, onRefreshed }
}

describe('EmojiQuickSettings', () => {
  it('支持将检查间隔修改为 0（关闭自动检查）并提交配置补丁', async () => {
    hoisted.updateBotConfigSectionMock.mockResolvedValue({ success: true })
    const { onSaved } = renderQuickSettings({ checkInterval: 10 })

    const intervalInput = screen.getByLabelText('检查间隔（分钟）')
    expect(intervalInput).toHaveValue(10)
    expect(screen.getByText('0 表示关闭自动检查')).toBeInTheDocument()

    fireEvent.change(intervalInput, { target: { value: '0' } })
    fireEvent.click(screen.getByRole('button', { name: '保存' }))

    await waitFor(() => {
      expect(hoisted.updateBotConfigSectionMock).toHaveBeenCalledWith('emoji', {
        check_interval: 0,
      })
    })
    expect(onSaved).toHaveBeenCalledTimes(1)
    expect(hoisted.toastMock).toHaveBeenCalledWith({ title: '表情包设置已保存' })
  })

  it('检查间隔为负数时阻止保存并展示校验提示', () => {
    renderQuickSettings({ checkInterval: 0 })

    const intervalInput = screen.getByLabelText('检查间隔（分钟）')
    expect(intervalInput).toHaveValue(0)

    fireEvent.change(intervalInput, { target: { value: '-1' } })

    expect(screen.getByText('请输入非负整数')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '保存' })).toBeDisabled()
  })

  it('点击刷新表情库时触发手动刷新接口并回调刷新列表数据', async () => {
    hoisted.refreshEmojiLibraryMock.mockResolvedValue({
      success: true,
      message: '刷新完成：新注册 2 个，清理失效记录 1 条，当前可用 20 个',
      scanned_candidates: 2,
      registered_count: 2,
      skipped_count: 0,
      failed_count: 0,
      removed_count: 1,
      available_count: 20,
    })
    const { onRefreshed } = renderQuickSettings()

    fireEvent.click(screen.getByRole('button', { name: '刷新表情库' }))

    await waitFor(() => {
      expect(hoisted.refreshEmojiLibraryMock).toHaveBeenCalledTimes(1)
    })
    expect(onRefreshed).toHaveBeenCalledTimes(1)
    expect(hoisted.toastMock).toHaveBeenCalledWith({
      title: '表情包库已刷新',
      description: '刷新完成：新注册 2 个，清理失效记录 1 条，当前可用 20 个',
    })
  })

  it('手动刷新失败时在面板内展示错误告警', async () => {
    hoisted.refreshEmojiLibraryMock.mockRejectedValue(new Error('刷新表情包库失败'))
    renderQuickSettings()

    fireEvent.click(screen.getByRole('button', { name: '刷新表情库' }))

    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent('刷新表情包库失败')
    })
  })
})
