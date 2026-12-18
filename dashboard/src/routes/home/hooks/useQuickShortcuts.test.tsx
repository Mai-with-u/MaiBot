import type { ReactNode } from 'react'

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, renderHook, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { getBotConfigSchema } from '@/lib/config-api'
import { getInstalledPlugins, getPluginConfigSchema } from '@/lib/plugin-api'
import type { InstalledPlugin, PluginConfigSchema } from '@/lib/plugin-api'

import { useQuickShortcuts } from './useQuickShortcuts'

vi.mock('react-i18next', () => {
  const t = (key: string) => key
  return { useTranslation: () => ({ t }) }
})

vi.mock('@/lib/config-api', () => ({
  getBotConfigSchema: vi.fn(),
}))

vi.mock('@/lib/plugin-api', () => ({
  getInstalledPlugins: vi.fn().mockResolvedValue([]),
  getPluginConfigSchema: vi.fn(),
}))

const getBotConfigSchemaMock = vi.mocked(getBotConfigSchema)
const getInstalledPluginsMock = vi.mocked(getInstalledPlugins)
const getPluginConfigSchemaMock = vi.mocked(getPluginConfigSchema)

const STORAGE_KEY = 'maibot-home-quick-shortcuts'
const DEFAULT_IDS = [
  'route:logs',
  'route:settings-appearance',
  'route:model-list',
  'route:chat',
  'route:logs:replyer',
  'route:logs:reasoning',
]
const SIDEBAR_REDUNDANT_IDS = [
  'route:plugin-market',
  'route:plugin-config',
  'route:model-providers',
  'route:bot-config',
  'route:emoji',
  'route:expression',
]

function createDeferred<T>() {
  let resolve: (value: T | PromiseLike<T>) => void = () => {}
  let reject: (reason?: unknown) => void = () => {}
  const promise = new Promise<T>((resolvePromise, rejectPromise) => {
    resolve = resolvePromise
    reject = rejectPromise
  })
  return { promise, resolve, reject }
}

function createPlugin(
  id: string,
  options?: {
    name?: string
    enabled?: boolean
    disabled?: boolean
  }
): InstalledPlugin {
  return {
    id,
    manifest: {
      manifest_version: 1,
      name: options?.name ?? id,
      version: '1.0.0',
      description: '',
      author: { name: 'tester' },
      license: 'MIT',
      host_application: { min_version: '0.0.0' },
    },
    path: `/plugins/${id}`,
    enabled: options?.enabled,
    disabled: options?.disabled,
  }
}

function createTabsSchema(
  pluginId: string,
  tabs: Array<{ id: string; title?: string }>
): PluginConfigSchema {
  return {
    plugin_id: pluginId,
    plugin_info: {
      name: pluginId,
      version: '1.0.0',
      description: '',
      author: 'tester',
    },
    sections: {},
    layout: {
      type: 'tabs',
      tabs: tabs.map((tab, order) => ({
        id: tab.id,
        title: tab.title ?? '',
        sections: [],
        order,
      })),
    },
  }
}

function makeWrapper() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  )
}

function renderQuickShortcuts(overrides?: Partial<Parameters<typeof useQuickShortcuts>[0]>) {
  return renderHook((props: Parameters<typeof useQuickShortcuts>[0]) => useQuickShortcuts(props), {
    initialProps: {
      isRestarting: false,
      handleRestart: vi.fn(),
      uncheckedCount: 0,
      onOpenReviewer: vi.fn(),
      ...overrides,
    },
    wrapper: makeWrapper(),
  })
}

beforeEach(() => {
  localStorage.clear()
  getBotConfigSchemaMock.mockReset()
  getInstalledPluginsMock.mockReset()
  getPluginConfigSchemaMock.mockReset()
  getInstalledPluginsMock.mockResolvedValue([])
  getBotConfigSchemaMock.mockResolvedValue({
    className: 'BotConfig',
    classDoc: '',
    fields: [],
    nested: {},
  })
})

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('useQuickShortcuts', () => {
  it('默认快捷操作不包含侧边栏冗余入口，且不无条件请求全量配置或插件列表', () => {
    const { result } = renderQuickShortcuts()

    const ids = result.current.selectedQuickShortcuts.map((item) => item.id)
    expect(ids).toEqual(DEFAULT_IDS)
    for (const redundantId of SIDEBAR_REDUNDANT_IDS) {
      expect(ids).not.toContain(redundantId)
    }
    expect(getBotConfigSchemaMock).not.toHaveBeenCalled()
    expect(getInstalledPluginsMock).not.toHaveBeenCalled()
    expect(getPluginConfigSchemaMock).not.toHaveBeenCalled()
  })

  it('只暴露 selectedQuickShortcuts，并清理旧版侧边栏冗余缓存与空值回退', () => {
    localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify(['route:plugin-market', 'route:logs', 'route:logs', 'route:bot-config'])
    )

    const { result } = renderQuickShortcuts()
    expect(Object.keys(result.current)).toEqual(['selectedQuickShortcuts'])
    expect(result.current.selectedQuickShortcuts.map((item) => item.id)).toEqual(['route:logs'])
    expect(localStorage.getItem(STORAGE_KEY)).toBe(JSON.stringify(['route:logs']))

    cleanup()
    localStorage.setItem(STORAGE_KEY, JSON.stringify(['route:plugin-market']))
    const fallbackView = renderQuickShortcuts()
    expect(fallbackView.result.current.selectedQuickShortcuts.map((item) => item.id)).toEqual(
      DEFAULT_IDS
    )
    expect(localStorage.getItem(STORAGE_KEY)).toBe(JSON.stringify(DEFAULT_IDS))
  })

  it('localStorage 损坏或非字符串元素时安全回退默认项', () => {
    localStorage.setItem(STORAGE_KEY, '{bad-json')
    const invalidJson = renderQuickShortcuts()
    expect(invalidJson.result.current.selectedQuickShortcuts.map((item) => item.id)).toEqual(
      DEFAULT_IDS
    )

    cleanup()
    localStorage.setItem(STORAGE_KEY, JSON.stringify(['', 123, 'route:chat', null]))
    const partial = renderQuickShortcuts()
    expect(partial.result.current.selectedQuickShortcuts.map((item) => item.id)).toEqual([
      'route:chat',
    ])
  })

  it('已选本地缓存快捷入口指向 /data-transfer#local-cache', () => {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(['route:settings-local-cache']))

    const { result } = renderQuickShortcuts()
    expect(result.current.selectedQuickShortcuts).toEqual([
      expect.objectContaining({
        id: 'route:settings-local-cache',
        href: '/data-transfer#local-cache',
      }),
    ])
  })

  it('仅当已选包含 route:bot-config:* 时才请求 bot 配置 schema', async () => {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(['route:bot-config:general']))
    getBotConfigSchemaMock.mockResolvedValue({
      className: 'BotConfig',
      classDoc: '',
      fields: [],
      nested: {
        general: {
          className: 'GeneralConfig',
          classDoc: '通用设置',
          uiLabel: '通用设置',
          fields: [{ name: 'nickname', type: 'str', default: 'Mai' }],
          nested: {},
        },
      },
    } as never)

    const { result } = renderQuickShortcuts()

    await waitFor(() => {
      expect(getBotConfigSchemaMock).toHaveBeenCalledTimes(1)
    })
    await waitFor(() => {
      expect(result.current.selectedQuickShortcuts[0]).toMatchObject({
        id: 'route:bot-config:general',
        href: '/config/bot?tab=general',
      })
    })
  })

  it('仅当已选包含插件快捷入口时按需拉取已安装插件与对应 Schema，失败时安全回退', async () => {
    localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify([
        'plugin-config:plug-a',
        'plugin-config:plug-a:tab:basic',
        'plugin-config:plug-missing',
      ])
    )
    getInstalledPluginsMock.mockResolvedValue([
      createPlugin('plug-a', { name: '插件A' }),
      createPlugin('plug-b', { name: '插件B' }),
      createPlugin('plug-disabled', { disabled: true }),
    ])
    getPluginConfigSchemaMock.mockResolvedValue(
      createTabsSchema('plug-a', [{ id: 'basic', title: '基础' }])
    )

    const { result } = renderQuickShortcuts()

    await waitFor(() => {
      expect(result.current.selectedQuickShortcuts).toEqual([
        expect.objectContaining({
          id: 'plugin-config:plug-a',
          href: '/plugin-config?plugin=plug-a',
        }),
        expect.objectContaining({
          id: 'plugin-config:plug-a:tab:basic',
          href: '/plugin-config?plugin=plug-a&tab=basic',
        }),
        expect.objectContaining({
          id: 'plugin-config:plug-missing',
          label: 'home.pluginShortcuts.fallbackLabel',
          href: '/plugin-config?plugin=plug-missing',
        }),
      ])
    })

    // 未被选中的 plug-b 不应触发 schema 请求
    expect(getPluginConfigSchemaMock).toHaveBeenCalledTimes(1)
    expect(getPluginConfigSchemaMock).toHaveBeenCalledWith('plug-a')
  })

  it('组件卸载后迟到的插件请求不会引发异常', async () => {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(['plugin-config:plug-a']))
    const deferred = createDeferred<InstalledPlugin[]>()
    getInstalledPluginsMock.mockReturnValue(deferred.promise)

    const { unmount } = renderQuickShortcuts()
    unmount()

    deferred.resolve([createPlugin('plug-a')])
    await Promise.resolve()
    expect(getPluginConfigSchemaMock).not.toHaveBeenCalled()
  })

  it('action 项透传外部重启状态、未审核角标（超过99显示99+）与回调', () => {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(['action:restart', 'action:expression-review']))
    const handleRestart = vi.fn()
    const onOpenReviewer = vi.fn()

    const { result, rerender } = renderQuickShortcuts({
      isRestarting: false,
      handleRestart,
      uncheckedCount: 5,
      onOpenReviewer,
    })

    expect(result.current.selectedQuickShortcuts[0]).toMatchObject({
      id: 'action:restart',
      label: 'home.quickActions.restart',
      disabled: false,
    })
    expect(result.current.selectedQuickShortcuts[1]).toMatchObject({
      id: 'action:expression-review',
      badge: '5',
    })

    result.current.selectedQuickShortcuts[0].action?.()
    result.current.selectedQuickShortcuts[1].action?.()
    expect(handleRestart).toHaveBeenCalledTimes(1)
    expect(onOpenReviewer).toHaveBeenCalledTimes(1)

    rerender({
      isRestarting: true,
      handleRestart,
      uncheckedCount: 120,
      onOpenReviewer,
    })

    expect(result.current.selectedQuickShortcuts[0]).toMatchObject({
      label: 'home.quickActions.restarting',
      disabled: true,
    })
    expect(result.current.selectedQuickShortcuts[1]).toMatchObject({
      badge: '99+',
    })
  })
})
