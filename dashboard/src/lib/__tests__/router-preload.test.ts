import { beforeEach, describe, expect, it, vi } from 'vitest'

const {
  checkAuthMock,
  getBotConfigMock,
  rememberPersonalityImportMock,
  rememberMarketInstallMock,
} = vi.hoisted(() => ({
  checkAuthMock: vi.fn(),
  getBotConfigMock: vi.fn(),
  rememberPersonalityImportMock: vi.fn(),
  rememberMarketInstallMock: vi.fn(),
}))

vi.mock('@/routes/404', () => ({ NotFoundPage: () => null }))
vi.mock('@/components/app-shell', () => ({ AppShell: () => null }))
vi.mock('@/components/tour/BasicFeaturesTour', () => ({ BasicFeaturesTour: () => null }))
vi.mock('@/components/route-pending-fallback', () => ({ RoutePendingFallback: () => null }))
vi.mock('@/components/error-boundary', () => ({ RouteErrorBoundary: () => null }))
vi.mock('@/hooks/use-auth', () => ({ checkAuth: checkAuthMock }))
vi.mock('@/lib/config-api', () => ({ getBotConfig: getBotConfigMock }))
vi.mock('@/lib/personality-import', () => ({
  rememberPersonalityImport: rememberPersonalityImportMock,
}))
vi.mock('@/lib/plugin-market-navigation', () => ({
  rememberMarketInstall: rememberMarketInstallMock,
}))

import { router } from '@/router'

describe('router beforeLoad preload guards', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    checkAuthMock.mockResolvedValue(true)
    getBotConfigMock.mockResolvedValue({ desktop_pet: { enabled: true } })
    rememberPersonalityImportMock.mockReturnValue(false)
  })

  it('preload 为 true 时 4 处 beforeLoad 入口直接返回，不触发鉴权/配置请求或会话存储写入', async () => {
    await router.routeTree.options.beforeLoad?.({
      location: { pathname: '/', searchStr: '', hash: '' },
      preload: true,
    } as never)
    expect(checkAuthMock).not.toHaveBeenCalled()

    await router.routesByPath['/config/bot']?.options.beforeLoad?.({
      location: { pathname: '/config/bot', searchStr: '', hash: '#personality-import=x' },
      preload: true,
    } as never)
    expect(rememberPersonalityImportMock).not.toHaveBeenCalled()

    await router.routesByPath['/desktop-pet']?.options.beforeLoad?.({
      preload: true,
    } as never)
    expect(getBotConfigMock).not.toHaveBeenCalled()

    await router.routesByPath['/plugins']?.options.beforeLoad?.({
      search: { installPluginId: 'demo' },
      preload: true,
    } as never)
    expect(rememberMarketInstallMock).not.toHaveBeenCalled()
  })

  it('preload 为 false 时正常执行鉴权、配置检查与参数记忆逻辑', async () => {
    await router.routeTree.options.beforeLoad?.({
      location: { pathname: '/', searchStr: '', hash: '' },
      preload: false,
    } as never)
    expect(checkAuthMock).toHaveBeenCalledTimes(1)

    await router.routesByPath['/config/bot']?.options.beforeLoad?.({
      location: { pathname: '/config/bot', searchStr: '', hash: '' },
      preload: false,
    } as never)
    expect(rememberPersonalityImportMock).toHaveBeenCalledTimes(1)

    await router.routesByPath['/desktop-pet']?.options.beforeLoad?.({
      preload: false,
    } as never)
    expect(getBotConfigMock).toHaveBeenCalledTimes(1)

    await router.routesByPath['/plugins']?.options.beforeLoad?.({
      search: { installPluginId: 'demo' },
      preload: false,
    } as never)
    expect(rememberMarketInstallMock).toHaveBeenCalledWith({ installPluginId: 'demo' })
  })
})
