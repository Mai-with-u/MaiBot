// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, renderHook, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import * as transferApi from '@/lib/data-transfer-api'
import type { DataTransferJob } from '@/lib/data-transfer-api'
import { ApiError } from '@/lib/http'

import { DataTransferPage } from '../data-transfer'
import { useDataTransfer } from '../data-transfer/useDataTransfer'

const routerState = vi.hoisted(() => ({
  search: { tab: 'transfer' } as {
    tab?: string
    source?: string
    target?: string
    fromMapping?: string
  },
  navigate: vi.fn(),
}))

const toastMock = vi.hoisted(() => vi.fn())
const localCacheMountSpy = vi.hoisted(() => vi.fn())

vi.mock('@tanstack/react-router', () => ({
  useSearch: () => routerState.search,
  useNavigate: () => routerState.navigate,
}))

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}))

vi.mock('@/host/state', () => ({
  useHostRuntime: () => ({
    host: false,
    authenticated: false,
    selected_bot_id: null,
    selected_bot_running: true,
    bots: [],
  }),
}))

vi.mock('@/hooks/use-feature-flags', () => ({
  useFeatureFlags: () => ({ flags: { files: true } }),
}))

vi.mock('@/hooks/use-toast', () => ({
  useToast: () => ({ toast: toastMock }),
}))

vi.mock('@/lib/data-transfer-api', () => ({
  cancelDataExportJob: vi.fn(),
  createDataExportJob: vi.fn(),
  createDataImportJob: vi.fn(),
  deleteDataExport: vi.fn(),
  downloadDataExport: vi.fn(),
  getDataExportHistory: vi.fn(async () => []),
  getDataTransferJob: vi.fn(),
}))

vi.mock('@/routes/settings/LocalCacheTab', () => ({
  LocalCacheTab: () => {
    localCacheMountSpy()
    return <div data-testid="local-cache-tab-stub">本地缓存面板</div>
  },
}))

vi.mock('@/routes/data-transfer/DataTransferWorkspace', () => ({
  DataTransferWorkspace: ({ headerActions }: { headerActions?: React.ReactNode }) => (
    <div data-testid="transfer-workspace-stub">{headerActions}</div>
  ),
}))

vi.mock('@/routes/data-transfer/ChatMigrationWorkspace', () => ({
  ChatMigrationWorkspace: () => <div data-testid="chat-migration-stub" />,
}))

vi.mock('@/routes/files', () => ({
  FilesPage: () => <div data-testid="files-page-stub" />,
}))

vi.mock('@/components/user-data-injection', () => ({
  UserDataInjection: () => null,
}))

function makeJob(overrides: Partial<DataTransferJob> = {}): DataTransferJob {
  return {
    job_id: 'job-1',
    kind: 'export',
    status: 'running',
    progress: 10,
    message: '导出中',
    total_files: 10,
    processed_files: 1,
    total_bytes: 1000,
    processed_bytes: 100,
    filename: null,
    download_url: null,
    manifest: null,
    error: null,
    ...overrides,
  }
}

describe('DataTransferPage LocalCacheTab 懒挂载', () => {
  beforeEach(() => {
    window.location.hash = ''
    routerState.search = { tab: 'transfer' }
    localCacheMountSpy.mockClear()
    toastMock.mockClear()
  })

  afterEach(() => {
    window.location.hash = ''
    cleanup()
  })

  it('未展开 local-cache 或切到非 transfer 页签时不挂载 LocalCacheTab', async () => {
    const { rerender } = render(<DataTransferPage />)
    await act(async () => {
      await Promise.resolve()
    })
    expect(screen.queryByTestId('local-cache-tab-stub')).not.toBeInTheDocument()
    expect(localCacheMountSpy).not.toHaveBeenCalled()

    const details = document.getElementById('local-cache') as HTMLDetailsElement
    expect(details.open).toBe(false)

    // 展开 details 后才挂载 LocalCacheTab
    details.open = true
    fireEvent(details, new Event('toggle'))
    const mountedNode = screen.getByTestId('local-cache-tab-stub')
    expect(mountedNode).toBeInTheDocument()
    expect(localCacheMountSpy).toHaveBeenCalledTimes(1)

    // 折叠 details 后仍保持同一实例挂载，保留用户筛选与状态
    details.open = false
    fireEvent(details, new Event('toggle'))
    expect(screen.getByTestId('local-cache-tab-stub')).toBe(mountedNode)

    // 切换到 files 页签后立即卸载
    routerState.search = { tab: 'files' }
    rerender(<DataTransferPage />)
    expect(screen.queryByTestId('local-cache-tab-stub')).not.toBeInTheDocument()
  })

  it('带 #local-cache 锚点打开时自动展开并挂载 LocalCacheTab', async () => {
    window.location.hash = '#local-cache'
    render(<DataTransferPage />)
    await act(async () => {
      await Promise.resolve()
    })
    const details = document.getElementById('local-cache') as HTMLDetailsElement
    expect(details.open).toBe(true)
    expect(screen.getByTestId('local-cache-tab-stub')).toBeInTheDocument()
  })
})

describe('useDataTransfer 轮询失败收敛与退避', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    vi.clearAllMocks()
    vi.mocked(transferApi.getDataExportHistory).mockResolvedValue([])
  })

  afterEach(() => {
    vi.useRealTimers()
    cleanup()
  })

  it('遇 ApiError 404/401/403 立即停轮询、将任务标失败并解锁取消状态', async () => {
    vi.mocked(transferApi.createDataExportJob).mockResolvedValue(makeJob())
    vi.mocked(transferApi.cancelDataExportJob).mockResolvedValue(undefined as never)
    vi.mocked(transferApi.getDataTransferJob).mockRejectedValue(
      new ApiError('任务不存在', { status: 404 })
    )

    const { result } = renderHook(() => useDataTransfer())
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0)
    })

    await act(async () => {
      await result.current.createExport()
    })
    await act(async () => {
      await result.current.cancelExport()
    })
    expect(result.current.exportCancelling).toBe(true)

    await act(async () => {
      await vi.advanceTimersByTimeAsync(1200)
    })

    expect(transferApi.getDataTransferJob).toHaveBeenCalledTimes(1)
    expect(result.current.exportJob?.status).toBe('failed')
    expect(result.current.exportJob?.error).toBe('任务不存在')
    expect(result.current.exportCancelling).toBe(false)
    expect(toastMock).toHaveBeenCalledWith(
      expect.objectContaining({
        title: '任务进度刷新失败',
        description: '任务不存在',
        variant: 'destructive',
      })
    )

    await act(async () => {
      await vi.advanceTimersByTimeAsync(10_000)
    })
    expect(transferApi.getDataTransferJob).toHaveBeenCalledTimes(1)
  })

  it('可重试错误按指数退避并去重 Toast，达到上限后停止轮询并结束运行态', async () => {
    vi.mocked(transferApi.createDataExportJob).mockResolvedValue(makeJob())
    vi.mocked(transferApi.getDataTransferJob).mockRejectedValue(new ApiError('网关超时', { status: 502 }))

    const { result } = renderHook(() => useDataTransfer())
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0)
    })

    await act(async () => {
      await result.current.createExport()
    })
    toastMock.mockClear()

    // 第 1 次失败（1200ms）：触发 1 次 Toast，任务仍维持 running 准备退避重试
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1200)
    })
    expect(transferApi.getDataTransferJob).toHaveBeenCalledTimes(1)
    expect(toastMock).toHaveBeenCalledTimes(1)
    expect(result.current.exportJob?.status).toBe('running')

    // 未到 2400ms 退避窗口不会提前请求
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1200)
    })
    expect(transferApi.getDataTransferJob).toHaveBeenCalledTimes(1)

    // 走完第 2~5 次失败（2400 + 4800 + 9600 + 10000ms），同错误文案不重复弹 Toast
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1200 + 4800 + 9600 + 10_000)
    })
    expect(transferApi.getDataTransferJob).toHaveBeenCalledTimes(5)
    expect(toastMock).toHaveBeenCalledTimes(1)
    expect(result.current.exportJob?.status).toBe('failed')

    // 停止后不再继续轮询
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000)
    })
    expect(transferApi.getDataTransferJob).toHaveBeenCalledTimes(5)
  })
})
