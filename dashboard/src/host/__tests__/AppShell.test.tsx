import { useEffect, type ReactNode } from 'react'
import { act, render, screen, waitFor } from '@testing-library/react'
import {
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
  Outlet,
  RouterProvider,
} from '@tanstack/react-router'
import { afterEach, expect, it, vi } from 'vitest'

import { AppShell } from '@/components/app-shell'
import { cancelDataExportJob, createDataExportJob, getDataTransferJob } from '@/lib/data-transfer-api'
import { DataTransferPage } from '@/routes/data-transfer'
import type { HostBot } from '../api'
import { setHostRuntime, updateHostBots } from '../state'

vi.mock('@/components/observation-layout/ObservationLayout', () => ({
  ObservationLayout: ({ children }: { children: ReactNode }) => <div>{children}</div>,
}))
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}))
vi.mock('@/hooks/use-feature-flags', () => ({
  useFeatureFlags: () => ({ flags: { files: true } }),
}))
vi.mock('@/routes/settings/LocalCacheTab', () => ({ LocalCacheTab: () => <div>缓存管理内容</div> }))
vi.mock('@/routes/files', () => ({ FilesPage: () => <div>文件管理内容</div> }))
vi.mock('@/routes/data-transfer/ChatMigrationWorkspace', () => ({
  ChatMigrationWorkspace: vi.fn(),
}))
vi.mock('@/components/user-data-injection', () => ({ UserDataInjection: vi.fn() }))
vi.mock('@/lib/data-transfer-api', () => ({
  cancelDataExportJob: vi.fn(),
  createDataExportJob: vi.fn(),
  getDataTransferJob: vi.fn(),
  getDataExportHistory: async () => [],
}))

afterEach(() => {
  setHostRuntime({
    host: false,
    authenticated: false,
    selected_bot_id: null,
    selected_bot_running: false,
    bots: [],
  })
})

it('传输暂停 Bot 后继续跟踪原任务，仅开放宿主传输功能', async () => {
  const bot = { bot_id: 'bot-a', status: 'running' } as HostBot
  setHostRuntime({
    host: true,
    authenticated: true,
    selected_bot_id: bot.bot_id,
    selected_bot_running: true,
    bots: [bot],
  })
  const job = {
    job_id: 'backup',
    kind: 'export',
    status: 'pending',
    progress: 0,
    message: '等待处理',
    total_files: 0,
    processed_files: 0,
    total_bytes: 0,
    processed_bytes: 0,
    filename: null,
    download_url: null,
    manifest: null,
    error: null,
  } as const
  vi.mocked(createDataExportJob).mockResolvedValue(job)
  vi.mocked(getDataTransferJob).mockResolvedValue({
    ...job,
    status: 'completed',
    progress: 100,
    message: '导出完成',
    download_url: '/backup',
    error: '恢复 Bot 失败：启动失败',
  })
  const root = createRootRoute({ component: Outlet })
  const protectedRoute = createRoute({
    getParentRoute: () => root,
    id: 'protected',
    component: () => (
      <AppShell>
        <Outlet />
      </AppShell>
    ),
  })
  const transfer = createRoute({
    getParentRoute: () => protectedRoute,
    path: '/data-transfer',
    component: DataTransferPage,
  })
  const router = createRouter({
    routeTree: root.addChildren([protectedRoute.addChildren([transfer])]),
    history: createMemoryHistory({ initialEntries: ['/data-transfer'] }),
  })
  render(<RouterProvider router={router} />)
  const button = await screen.findByRole('button', { name: '开始导出' })
  act(() => button.click())
  await screen.findByText('等待处理')
  act(() => updateHostBots({ bots: [{ ...bot, status: 'stopped' }], workspace: '/host' }))
  expect(screen.queryByText('缓存管理内容')).not.toBeInTheDocument()
  expect(screen.getByRole('tab', { name: '聊天迁移' })).toBeDisabled()
  expect(screen.getByRole('tab', { name: 'files.title' })).toBeDisabled()
  await screen.findByRole('button', { name: '下载压缩包' }, { timeout: 3000 })
  expect(screen.getByText('恢复 Bot 失败：启动失败')).toBeInTheDocument()
  expect(getDataTransferJob).toHaveBeenCalledWith('backup')

  const nextJob = { ...job, job_id: 'cancel' }
  vi.mocked(createDataExportJob).mockResolvedValueOnce(nextJob)
  vi.mocked(cancelDataExportJob).mockResolvedValueOnce({ ...nextJob, status: 'running' })
  vi.mocked(getDataTransferJob).mockResolvedValueOnce({
    ...nextJob,
    status: 'failed',
    message: '导出已取消，恢复 Bot 失败',
    error: '恢复 Bot 失败：进程不可用',
  })
  await act(async () => button.click())
  const cancel = screen.getByRole('button', { name: '取消导出' })
  await act(async () => cancel.click())
  expect(cancelDataExportJob).toHaveBeenCalledWith('cancel')
  expect(cancel).toBeDisabled()
  await screen.findByText('恢复 Bot 失败：进程不可用', {}, { timeout: 3000 })
  expect(getDataTransferJob).toHaveBeenCalledWith('cancel')
  expect(button).toBeEnabled()

  await act(() => router.navigate({ to: '/data-transfer', search: { tab: 'files' } }))
  expect(screen.queryByText('文件管理内容')).not.toBeInTheDocument()
  await act(() => router.navigate({ to: '/data-transfer' }))
  act(() => updateHostBots({ bots: [], workspace: '/host' }))
  expect(screen.queryByRole('button', { name: '开始导出' })).not.toBeInTheDocument()
})

it('停止的 Bot 从配置页返回管理页时，不在路由交接中挂载旧配置页', async () => {
  setHostRuntime({
    host: true,
    authenticated: true,
    selected_bot_id: 'bot-a',
    selected_bot_running: false,
    bots: [],
  })
  const loadBotConfig = vi.fn()
  function ConfigPage() {
    useEffect(() => {
      loadBotConfig()
    }, [])
    return <div>Bot configuration</div>
  }

  let releaseBots!: () => void
  const botsReady = new Promise<void>((resolve) => {
    releaseBots = resolve
  })
  const root = createRootRoute({ component: Outlet })
  const protectedRoute = createRoute({
    getParentRoute: () => root,
    id: 'protected',
    component: () => (
      <AppShell>
        <Outlet />
      </AppShell>
    ),
  })
  const config = createRoute({
    getParentRoute: () => protectedRoute,
    path: '/config/bot',
    component: ConfigPage,
  })
  const bots = createRoute({
    getParentRoute: () => protectedRoute,
    path: '/bots',
    beforeLoad: () => botsReady,
    component: () => <div>Bot management</div>,
  })
  const router = createRouter({
    routeTree: root.addChildren([protectedRoute.addChildren([config, bots])]),
    history: createMemoryHistory({ initialEntries: ['/config/bot'] }),
    defaultPendingMs: 10_000,
  })
  render(<RouterProvider router={router} />)
  await screen.findByRole('heading', { name: 'hostManager.selectedStopped' })
  expect(loadBotConfig).not.toHaveBeenCalled()

  let navigation!: Promise<void>
  act(() => {
    navigation = router.navigate({ to: '/bots' })
  })
  try {
    await waitFor(() => expect(router.state.location.pathname).toBe('/bots'))
    expect(router.state.matches.at(-1)?.pathname).toBe('/config/bot')
    expect(loadBotConfig).not.toHaveBeenCalled()
  } finally {
    await act(async () => {
      releaseBots()
      await navigation
    })
  }
  expect(await screen.findByText('Bot management')).toBeInTheDocument()
  expect(loadBotConfig).not.toHaveBeenCalled()
})
