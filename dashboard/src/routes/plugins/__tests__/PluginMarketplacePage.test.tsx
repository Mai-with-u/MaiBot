// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { PluginMarketplacePage } from '../PluginMarketplacePage'
import type { PluginInfo } from '../types'

const routerState = vi.hoisted(() => ({
  search: {} as { pluginId?: string },
  navigate: vi.fn(),
}))

const mockPlugins: PluginInfo[] = [
  {
    id: 'plugin-a',
    source: 'market',
    downloads: 0,
    rating: 0,
    review_count: 0,
    installed: false,
    published_at: '',
    updated_at: '',
    manifest: {
      manifest_version: 1,
      id: 'plugin-a',
      name: 'Plugin A',
      version: '1.0.0',
      description: 'First plugin',
      author: { name: 'Author' },
      license: 'MIT',
      host_application: { min_version: '0.10.0' },
      keywords: [],
      default_locale: 'zh-CN',
      urls: {},
    },
  },
  {
    id: 'plugin-b',
    source: 'market',
    downloads: 0,
    rating: 0,
    review_count: 0,
    installed: false,
    published_at: '',
    updated_at: '',
    manifest: {
      manifest_version: 1,
      id: 'plugin-b',
      name: 'Plugin B',
      version: '1.0.0',
      description: 'Second plugin',
      author: { name: 'Author' },
      license: 'MIT',
      host_application: { min_version: '0.10.0' },
      keywords: [],
      default_locale: 'zh-CN',
      urls: {},
    },
  },
]

vi.mock('@tanstack/react-router', () => ({
  useNavigate: () => routerState.navigate,
  useSearch: () => routerState.search,
}))

vi.mock('@/lib/motion', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/motion')>()
  return {
    ...actual,
    useMotion: () => ({
      ...actual.useMotion(),
      enabled: true,
      reduced: false,
    }),
  }
})

vi.mock('@/hooks/use-toast', () => ({
  useToast: () => ({ toast: vi.fn() }),
}))

vi.mock('@/hooks/use-plugin-progress', () => ({
  usePluginProgress: () => ({ subscribe: vi.fn(() => () => {}) }),
}))

vi.mock('@/lib/plugin-api', () => ({
  fetchPluginList: vi.fn(async () => mockPlugins),
  getCachedPluginList: vi.fn(() => mockPlugins),
  installPlugin: vi.fn(),
  isMarketPluginCompatible: vi.fn(() => true),
  isPluginCompatible: vi.fn(() => true),
  isPluginCompatibilityMode: vi.fn(() => false),
  isVersionNewer: vi.fn(() => false),
  uninstallPlugin: vi.fn(),
  updatePlugin: vi.fn(),
}))

vi.mock('@/lib/plugin-stats', () => ({
  getPluginStatsSummary: vi.fn(async () => ({ items: {}, status: { available: false, reason: '' } })),
  getPluginUserStates: vi.fn(async () => ({})),
  likePlugin: vi.fn(),
  recordPluginDownload: vi.fn(),
}))

vi.mock('../usePluginRuntime', () => ({
  usePluginRuntime: () => ({
    git: { data: { git_available: true } },
    version: { data: { version: '1.0.0', compatible: true } },
    installed: { data: [], isSuccess: true, isPending: false, isError: false, refetch: vi.fn() },
  }),
}))

vi.mock('../MarketplaceTab', () => ({
  MarketplaceTab: ({
    plugins,
    onDetail,
  }: {
    plugins: PluginInfo[]
    onDetail: (plugin: PluginInfo) => void
  }) => (
    <div>
      {plugins.map((plugin) => (
        <button key={plugin.id} type="button" onClick={() => onDetail(plugin)}>
          查看 {plugin.id}
        </button>
      ))}
    </div>
  ),
}))

vi.mock('../../plugin-detail', () => ({
  PluginDetailPage: ({
    pluginId,
    deferContent,
  }: {
    pluginId?: string
    deferContent?: boolean
  }) => (
    <div
      data-testid="detail-panel-stub"
      data-plugin-id={pluginId ?? ''}
      data-defer-content={String(Boolean(deferContent))}
    />
  ),
}))

vi.mock('../PluginInstallDialog', () => ({
  PluginInstallDialog: () => null,
}))

vi.mock('../PluginSettingsDialog', () => ({
  PluginSettingsDialog: () => null,
}))

vi.mock('../PluginRuntimeErrors', () => ({
  PluginRuntimeErrors: () => null,
}))

describe('PluginMarketplacePage 详情滑动过渡守卫', () => {
  beforeEach(() => {
    routerState.search = {}
    routerState.navigate.mockReset()
  })

  afterEach(() => {
    vi.useRealTimers()
    cleanup()
  })

  it('列表进入详情触发过渡并在 transitioncancel 时解除 deferContent 锁', async () => {
    render(<PluginMarketplacePage />)

    await act(async () => {
      await Promise.resolve()
    })

    fireEvent.click(screen.getByRole('button', { name: '查看 plugin-a' }))

    const detailStub = screen.getByTestId('detail-panel-stub')
    expect(detailStub).toHaveAttribute('data-plugin-id', 'plugin-a')
    expect(detailStub).toHaveAttribute('data-defer-content', 'true')

    const slider = document.querySelector('.will-change-transform') as HTMLElement
    expect(slider).not.toBeNull()
    const cancelEvent = new Event('transitioncancel', { bubbles: true })
    Object.defineProperty(cancelEvent, 'propertyName', { value: 'transform' })
    fireEvent(slider, cancelEvent)

    expect(screen.getByTestId('detail-panel-stub')).toHaveAttribute('data-defer-content', 'false')
    expect(routerState.navigate).toHaveBeenCalledWith(
      expect.objectContaining({
        search: { pluginId: 'plugin-a' },
      })
    )
  })

  it('详情页间通过路由直切时保持 deferContent=false，不依赖 transitionend', async () => {
    routerState.search = { pluginId: 'plugin-a' }
    const { rerender } = render(<PluginMarketplacePage />)

    await act(async () => {
      await Promise.resolve()
    })

    expect(screen.getByTestId('detail-panel-stub')).toHaveAttribute('data-plugin-id', 'plugin-a')
    expect(screen.getByTestId('detail-panel-stub')).toHaveAttribute('data-defer-content', 'false')

    routerState.search = { pluginId: 'plugin-b' }
    rerender(<PluginMarketplacePage />)

    expect(screen.getByTestId('detail-panel-stub')).toHaveAttribute('data-plugin-id', 'plugin-b')
    expect(screen.getByTestId('detail-panel-stub')).toHaveAttribute('data-defer-content', 'false')
  })

  it('无过渡事件兜底定时器会在超时后解除 deferContent 锁', async () => {
    vi.useFakeTimers()
    render(<PluginMarketplacePage />)

    await act(async () => {
      await Promise.resolve()
    })

    fireEvent.click(screen.getByRole('button', { name: '查看 plugin-a' }))
    expect(screen.getByTestId('detail-panel-stub')).toHaveAttribute('data-defer-content', 'true')

    act(() => {
      vi.advanceTimersByTime(450)
    })

    expect(screen.getByTestId('detail-panel-stub')).toHaveAttribute('data-defer-content', 'false')
  })
})
