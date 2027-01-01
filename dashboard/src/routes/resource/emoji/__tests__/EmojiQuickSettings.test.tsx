import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { createInstance } from 'i18next'
import { I18nextProvider, initReactI18next } from 'react-i18next'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import i18n from '@/i18n'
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

beforeEach(async () => {
  await i18n.changeLanguage('zh')
})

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
    <I18nextProvider i18n={i18n}>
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
    </I18nextProvider>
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
      message: '后端固定中文文案不应直接展示',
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

  it('目标语言缺失词条时回退到可读默认值而不展示原始键名', async () => {
    const isolatedI18n = createInstance()
    await isolatedI18n.use(initReactI18next).init({
      lng: 'en',
      fallbackLng: false,
      resources: { en: { translation: {} } },
      interpolation: { escapeValue: false },
    })
    hoisted.refreshEmojiLibraryMock.mockResolvedValue({
      success: true,
      message: 'ignored',
      scanned_candidates: 2,
      registered_count: 2,
      skipped_count: 0,
      failed_count: 0,
      removed_count: 1,
      available_count: 20,
    })
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    })
    render(
      <I18nextProvider i18n={isolatedI18n}>
        <QueryClientProvider client={queryClient}>
          <EmojiQuickSettings
            maxCount={64}
            autoRegister={true}
            replaceWhenFull={true}
            checkInterval={10}
            onSaved={vi.fn().mockResolvedValue(undefined)}
            onRefreshed={vi.fn().mockResolvedValue(undefined)}
          />
        </QueryClientProvider>
      </I18nextProvider>
    )

    expect(screen.getByLabelText('检查间隔（分钟）')).toHaveValue(10)
    expect(screen.getByText('0 表示关闭自动检查')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: '刷新表情库' }))

    await waitFor(() => {
      expect(hoisted.toastMock).toHaveBeenCalledWith({
        title: '表情包库已刷新',
        description: '刷新完成：新注册 2 个，清理失效记录 1 条，当前可用 20 个',
      })
    })
  })

  it('保存与刷新错误提示在另一操作触发时双向清除', async () => {
    hoisted.updateBotConfigSectionMock.mockRejectedValueOnce(new Error('保存失败'))
    hoisted.refreshEmojiLibraryMock.mockRejectedValueOnce(new Error('刷新失败'))
    hoisted.updateBotConfigSectionMock.mockResolvedValueOnce({ success: true })
    renderQuickSettings({ checkInterval: 10 })

    // 1. 保存失败显示保存错误
    fireEvent.change(screen.getByLabelText('检查间隔（分钟）'), { target: { value: '0' } })
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent('保存失败')
    })

    // 2. 随后刷新失败，应清除旧保存错误并展示新刷新错误
    fireEvent.click(screen.getByRole('button', { name: '刷新表情库' }))
    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent('刷新失败')
    })

    // 3. 再次保存成功，应先确认保存成功再校验错误告警已清除
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => {
      expect(hoisted.toastMock).toHaveBeenCalledWith({ title: '表情包设置已保存' })
    })
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it('切换语言为英文时本地化展示维护文案和刷新结果计数', async () => {
    const isolatedI18n = createInstance()
    await isolatedI18n.use(initReactI18next).init({
      lng: 'en',
      fallbackLng: false,
      resources: {
        en: {
          translation: {
            emojiMaintenance: {
              checkIntervalLabel: 'Check interval (min)',
              checkIntervalTitle:
                'How often (in minutes) to check the emoji library; 0 disables automatic checks',
              checkIntervalHint: '0 disables automatic checks',
              refreshButton: 'Refresh emoji library',
              refreshing: 'Refreshing…',
              refreshSuccessTitle: 'Emoji library refreshed',
              refreshPartialTitle: 'Emoji library refreshed (index retry needed)',
              refreshSuccessDescription:
                'Refresh complete: {{registered}} registered, {{removed}} stale removed, {{available}} available',
              refreshBackfillWarning: '; vector index backfill failed, please try again later',
            },
          },
        },
      },
      interpolation: { escapeValue: false },
    })
    hoisted.refreshEmojiLibraryMock
      .mockResolvedValueOnce({
        success: true,
        message: '后端固定中文文案不应直接展示',
        scanned_candidates: 3,
        registered_count: 2,
        skipped_count: 1,
        failed_count: 0,
        removed_count: 1,
        available_count: 20,
        index_backfill_ok: true,
      })
      .mockResolvedValueOnce({
        success: true,
        message: '后端固定中文文案不应直接展示',
        scanned_candidates: 1,
        registered_count: 0,
        skipped_count: 0,
        failed_count: 0,
        removed_count: 0,
        available_count: 20,
        index_backfill_ok: false,
      })
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    })
    render(
      <I18nextProvider i18n={isolatedI18n}>
        <QueryClientProvider client={queryClient}>
          <EmojiQuickSettings
            maxCount={64}
            autoRegister={true}
            replaceWhenFull={true}
            checkInterval={10}
            onSaved={vi.fn().mockResolvedValue(undefined)}
            onRefreshed={vi.fn().mockResolvedValue(undefined)}
          />
        </QueryClientProvider>
      </I18nextProvider>
    )

    expect(screen.getByLabelText('Check interval (min)')).toHaveValue(10)
    expect(screen.getByText('0 disables automatic checks')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'Refresh emoji library' }))

    await waitFor(() => {
      expect(hoisted.toastMock).toHaveBeenCalledWith({
        title: 'Emoji library refreshed',
        description: 'Refresh complete: 2 registered, 1 stale removed, 20 available',
      })
    })

    fireEvent.click(screen.getByRole('button', { name: 'Refresh emoji library' }))

    await waitFor(() => {
      expect(hoisted.toastMock).toHaveBeenCalledWith({
        title: 'Emoji library refreshed (index retry needed)',
        description:
          'Refresh complete: 0 registered, 0 stale removed, 20 available; vector index backfill failed, please try again later',
      })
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
