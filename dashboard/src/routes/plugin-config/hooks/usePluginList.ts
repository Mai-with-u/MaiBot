/**
 * usePluginList —— 插件列表页核心领域 hook（页面逻辑下沉）。
 *
 * 收编 plugin-config 列表侧的状态机：
 * - plugins 列表加载（loadPlugins）+ 深链接 ?plugin=/?tab= 自动选中；
 * - 搜索 / 「仅看有更新」过滤、去重、可见列表派生；
 * - 选中插件（openPluginConfig / closePluginConfig，含 URL replaceState）；
 * - 启停插件（performTogglePlugin）；
 * - 市场版本比对（checkPluginUpdates / fetchPluginList）+ 更新状态派生（getPluginUpdateState）；
 * - 各类加载/熔断状态派生（getPluginStatusMeta 等）与统计计数。
 *
 * config / sourceCode 等可编辑草稿不在此 hook —— 编辑器草稿见 usePluginConfigEditor；
 * 更新/卸载破坏性流程见 usePluginLifecycle（本 hook 仅提供 getPluginRepositoryUrl / loadPlugins 供其注入）。
 */
import { useEffect, useRef, useState } from 'react'

import {
  fetchPluginList,
  getInstalledPlugins,
  getMaimaiVersion,
  isMarketPluginCompatible,
  isPluginManifestCompatible,
  isVersionNewer,
  togglePlugin,
} from '@/lib/plugin-api'
import type { InstalledPlugin, MaimaiVersion } from '@/lib/plugin-api'
import { refreshPluginWebUI } from '@/lib/plugin-webui'
import type { PluginInfo } from '@/types/plugin'
import { useToast } from '@/hooks/use-toast'
import { unifiedWsClient } from '@/lib/unified-ws'
import { getPluginType } from '../../plugins/types'
import { getPluginConfigRoutePath, isAdapterManagementPath } from '../utils'

type PluginStatusIcon = 'loading' | 'warning' | 'circuit'

export interface PluginStatusMeta {
  dotClassName: string
  label: string
  badgeClassName?: string
  icon?: PluginStatusIcon
  showsBadge?: boolean
}

export interface PluginUpdateState {
  canUpdate: boolean
  hasUpdate: boolean
  latestVersion?: string
  title?: string
}

export interface PluginListGroup {
  key:
    | 'success'
    | 'loading'
    | 'offline'
    | 'failed'
    | 'disabled'
    | 'inactive'
    | 'stopped'
    | 'not_loaded'
  label: string
  dotClassName: string
  plugins: InstalledPlugin[]
}

const VERSION_INCOMPATIBILITY_MARKERS = ['Host 版本不兼容', 'SDK 版本不兼容', 'Manifest 版本不兼容']

function getInitialPluginConfigTarget(): { pluginId: string | null; tabId: string | null } {
  if (typeof window === 'undefined') {
    return { pluginId: null, tabId: null }
  }

  const params = new URLSearchParams(window.location.search)
  return {
    pluginId: params.get('plugin'),
    tabId: params.get('tab'),
  }
}

export function usePluginList() {
  const { toast } = useToast()
  const adapterOnly = isAdapterManagementPath()
  // 深链接初始目标（仅首次渲染读取一次）
  const [initialTarget] = useState(getInitialPluginConfigTarget)

  const [plugins, setPlugins] = useState<InstalledPlugin[]>([])
  const [loading, setLoading] = useState(true)
  const [searchQuery, setSearchQuery] = useState('')
  const [showUpdateOnly, setShowUpdateOnly] = useState(false)
  const [selectedPlugin, setSelectedPlugin] = useState<InstalledPlugin | null>(null)
  const [selectedPluginTab, setSelectedPluginTab] = useState<string | undefined>(
    initialTarget.tabId ?? undefined
  )
  const [actingPluginId, setActingPluginId] = useState<string | null>(null)
  const [marketPluginsById, setMarketPluginsById] = useState<Record<string, PluginInfo>>({})
  const [maimaiVersion, setMaimaiVersion] = useState<MaimaiVersion | null>(null)
  const [checkingUpdates, setCheckingUpdates] = useState(!initialTarget.pluginId)
  const [updateCheckError, setUpdateCheckError] = useState<string | null>(null)
  const updateCheckStartedRef = useRef(false)
  const initialTargetHandledRef = useRef(false)
  const refreshGenerationRef = useRef(0)
  const refreshRequestRef = useRef<Promise<void> | null>(null)
  const refreshPendingRef = useRef(false)
  const runtimeSubscriptionRef = useRef(0)

  const openPluginConfig = (plugin: InstalledPlugin, tabId?: string | null) => {
    initialTargetHandledRef.current = true
    const params = new URLSearchParams({ plugin: plugin.id })
    if (tabId) {
      params.set('tab', tabId)
    }
    if (getPluginType(plugin) === 'adapter' && !adapterOnly) {
      window.location.assign(`/adapter-management?${params.toString()}`)
      return
    }
    setSelectedPlugin(plugin)
    setSelectedPluginTab(tabId ?? undefined)
    window.history.replaceState(null, '', `${getPluginConfigRoutePath()}?${params.toString()}`)
  }

  const closePluginConfig = () => {
    initialTargetHandledRef.current = true
    setSelectedPlugin(null)
    setSelectedPluginTab(undefined)
    window.history.replaceState(null, '', getPluginConfigRoutePath())
    void checkPluginUpdates()
  }

  const checkPluginUpdates = async () => {
    if (updateCheckStartedRef.current) {
      return
    }
    updateCheckStartedRef.current = true
    setCheckingUpdates(true)
    setUpdateCheckError(null)
    try {
      const [marketPlugins, currentMaimaiVersion] = await Promise.all([
        fetchPluginList(),
        getMaimaiVersion(),
      ])
      const nextMarketPluginsById: Record<string, PluginInfo> = {}
      for (const marketPlugin of marketPlugins) {
        nextMarketPluginsById[marketPlugin.id] = marketPlugin
        if (marketPlugin.manifest.id) {
          nextMarketPluginsById[marketPlugin.manifest.id] = marketPlugin
        }
      }
      setMarketPluginsById(nextMarketPluginsById)
      setMaimaiVersion(currentMaimaiVersion)
    } catch (error) {
      updateCheckStartedRef.current = false
      setUpdateCheckError(error instanceof Error ? error.message : String(error))
    } finally {
      setCheckingUpdates(false)
    }
  }

  // 首次加载、手动刷新和运行时通知共用队列；请求期间的变化合并为下一轮后台刷新。
  const refreshPlugins = (background = false): Promise<void> => {
    refreshPendingRef.current = true
    if (refreshRequestRef.current) return refreshRequestRef.current

    const generation = refreshGenerationRef.current
    if (!background) setLoading(true)
    const request = (async () => {
      try {
        while (refreshPendingRef.current && generation === refreshGenerationRef.current) {
          refreshPendingRef.current = false
          // 导航单独刷新，列表不等待其请求结束；运行状态仍须跳过缓存。
          void refreshPluginWebUI(true)
          try {
            const allInstalled = await getInstalledPlugins({ forceRefresh: true })
            if (generation !== refreshGenerationRef.current) return
            const installed = adapterOnly
              ? allInstalled.filter((plugin) => getPluginType(plugin) === 'adapter')
              : allInstalled
            setPlugins(installed)
            // 加载插件列表（含深链接自动选中）；第一轮返回即展示，不等待补刷。
            if (!initialTargetHandledRef.current && initialTarget.pluginId) {
              const targetPlugin = installed.find((plugin) => plugin.id === initialTarget.pluginId)
              if (targetPlugin) {
                openPluginConfig(targetPlugin, initialTarget.tabId)
              } else {
                initialTargetHandledRef.current = true
                void checkPluginUpdates()
              }
            }
          } catch (error) {
            if (generation !== refreshGenerationRef.current) return
            toast({
              title: '加载插件列表失败',
              description: error instanceof Error ? error.message : '未知错误',
              variant: 'destructive',
            })
          } finally {
            if (generation === refreshGenerationRef.current) setLoading(false)
          }
        }
      } finally {
        if (generation === refreshGenerationRef.current) refreshRequestRef.current = null
      }
    })()
    refreshRequestRef.current = request
    return request
  }
  const loadPlugins = () => refreshPlugins()

  useEffect(() => {
    loadPlugins()
    if (!initialTarget.pluginId) {
      void checkPluginUpdates()
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  useEffect(() => {
    const subscriptionId = ++runtimeSubscriptionRef.current
    const subscriberToken = Symbol(`usePluginList:${subscriptionId}`)
    let cancelled = false
    let subscribed = false
    const removeListener = unifiedWsClient.addEventListener((message) => {
      if (message.domain === 'plugin_runtime' && message.topic === 'main') {
        void refreshPlugins(true)
      }
    })
    void unifiedWsClient
      .subscribe('plugin_runtime', 'main', undefined, subscriberToken)
      .then(() => {
        subscribed = true
        if (cancelled) {
          subscribed = false
          void unifiedWsClient
            .unsubscribe('plugin_runtime', 'main', subscriberToken)
            .catch((error) => {
              console.error('退订插件运行状态失败:', error)
            })
        }
      })
      .catch((error) => console.error('订阅插件运行状态失败:', error))
    return () => {
      cancelled = true
      refreshGenerationRef.current += 1
      refreshPendingRef.current = false
      refreshRequestRef.current = null
      removeListener()
      if (subscribed) {
        subscribed = false
        void unifiedWsClient
          .unsubscribe('plugin_runtime', 'main', subscriberToken)
          .catch((error) => {
            console.error('退订插件运行状态失败:', error)
          })
      }
    }
    // refreshPlugins 使用本次页面的筛选设置；重连由统一客户端重新订阅并获取快照。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [adapterOnly])

  const handleShowUpdateOnlyChange = (enabled: boolean) => {
    setShowUpdateOnly(enabled)
    if (enabled) void checkPluginUpdates()
  }

  // 过滤插件
  const filteredPlugins = plugins.filter((plugin) => {
    const query = searchQuery.toLowerCase()
    return (
      plugin.id.toLowerCase().includes(query) ||
      plugin.manifest.name.toLowerCase().includes(query) ||
      plugin.manifest.description?.toLowerCase().includes(query)
    )
  })

  // 去重：如果有重复的 plugin.id，只保留第一个
  const uniqueFilteredPlugins = filteredPlugins.filter(
    (plugin, index, self) => index === self.findIndex((p) => p.id === plugin.id)
  )

  // 统计数据 / 状态派生
  const isPluginDisabled = (plugin: InstalledPlugin) =>
    plugin.load_status === 'disabled' ||
    (!plugin.load_status && (plugin.disabled === true || plugin.enabled === false))
  const isPluginLoadSuccess = (plugin: InstalledPlugin) => plugin.load_status === 'success'
  const isPluginLoading = (plugin: InstalledPlugin) =>
    plugin.load_status === 'loading' ||
    plugin.load_status === 'timed_out' ||
    plugin.load_status === 'stopping'
  const isPluginOffline = (plugin: InstalledPlugin) =>
    !isPluginDisabled(plugin) && plugin.load_status === 'offline'
  const isPluginCircuitOpen = (plugin: InstalledPlugin) =>
    !isPluginDisabled(plugin) && plugin.circuit_status?.state === 'open'
  const isPluginCircuitHalfOpen = (plugin: InstalledPlugin) =>
    !isPluginDisabled(plugin) && plugin.circuit_status?.state === 'half_open'
  const isPluginCircuitActive = (plugin: InstalledPlugin) =>
    isPluginCircuitOpen(plugin) || isPluginCircuitHalfOpen(plugin)
  const isPluginLoadFailed = (plugin: InstalledPlugin) => plugin.load_status === 'failed'
  const isPluginVersionIncompatible = (plugin: InstalledPlugin) => {
    if (!isPluginLoadFailed(plugin)) {
      return false
    }

    const loadError = plugin.load_error?.trim() || ''
    if (VERSION_INCOMPATIBILITY_MARKERS.some((marker) => loadError.includes(marker))) {
      return true
    }

    return (
      maimaiVersion !== null &&
      !isPluginManifestCompatible(plugin.manifest, maimaiVersion, { requireManifestV2: true })
    )
  }
  const installedCount = plugins.length
  const disabledCount = plugins.filter(isPluginDisabled).length
  const loadSuccessCount = plugins.filter(isPluginLoadSuccess).length
  const loadingCount = plugins.filter(isPluginLoading).length
  const timedOutCount = plugins.filter((plugin) => plugin.load_status === 'timed_out').length
  const offlineCount = plugins.filter(isPluginOffline).length
  const circuitOpenCount = plugins.filter(isPluginCircuitOpen).length
  const circuitActiveCount = plugins.filter(isPluginCircuitActive).length
  const loadFailedCount = plugins.filter(isPluginLoadFailed).length
  const enabledCount = installedCount - disabledCount
  const showsCircuitSummary = circuitOpenCount > 0
  const modernLoadSummaryLabel = [
    `加载成功 ${loadSuccessCount} 个`,
    `加载中 ${loadingCount} 个${timedOutCount > 0 ? `（其中超时 ${timedOutCount} 个，仍在等待）` : ''}`,
    offlineCount > 0 ? `已离线 ${offlineCount} 个` : '',
    showsCircuitSummary ? `熔断中 ${circuitOpenCount} 个` : '',
    `加载失败 ${loadFailedCount} 个`,
  ]
    .filter(Boolean)
    .join('，')
  const futureRetroPluginSummaryLabel = [
    `已安装 ${installedCount} 个插件`,
    `已启用 ${enabledCount} 个`,
    `已禁用 ${disabledCount} 个`,
    `加载中 ${loadingCount} 个${timedOutCount > 0 ? `（其中超时 ${timedOutCount} 个，仍在等待）` : ''}`,
    offlineCount > 0 ? `已离线 ${offlineCount} 个` : '',
    showsCircuitSummary ? `熔断中 ${circuitOpenCount} 个` : '',
    `启动失败 ${loadFailedCount} 个`,
  ]
    .filter(Boolean)
    .join('，')

  const getPluginStatusBarClassName = (plugin: InstalledPlugin) =>
    getPluginStatusMeta(plugin).dotClassName
  const getPluginStatusLabel = (plugin: InstalledPlugin) =>
    isPluginLoadSuccess(plugin)
      ? '已启用'
      : isPluginLoadFailed(plugin) && !isPluginCircuitActive(plugin)
        ? '启动失败'
        : getPluginStatusMeta(plugin).label
  const getPluginStatusMeta = (plugin: InstalledPlugin): PluginStatusMeta => {
    if (isPluginDisabled(plugin)) {
      return { dotClassName: 'bg-muted-foreground/45', label: '已禁用', showsBadge: false }
    }
    if (isPluginCircuitOpen(plugin)) {
      const remainingSec = Math.ceil(plugin.circuit_status?.remaining_sec ?? 0)
      return {
        dotClassName: 'bg-orange-500',
        label: remainingSec > 0 ? `熔断中 ${remainingSec}s` : '熔断中',
        badgeClassName: 'border-orange-600 text-orange-600',
        icon: 'circuit' as const,
      }
    }
    if (isPluginCircuitHalfOpen(plugin)) {
      return {
        dotClassName: 'bg-yellow-500',
        label: '半开测试',
        badgeClassName: 'border-yellow-600 text-yellow-700',
        icon: 'warning' as const,
      }
    }
    if (plugin.load_status === 'timed_out') {
      return {
        dotClassName: 'bg-amber-500',
        label: '加载超时，仍在等待',
        badgeClassName: 'border-amber-600 text-amber-700',
        icon: 'warning' as const,
      }
    }
    if (isPluginLoading(plugin)) {
      return {
        dotClassName: 'bg-sky-500',
        label: plugin.load_status === 'stopping' ? '正在停止' : '加载中',
        badgeClassName: 'border-sky-600 text-sky-600',
        icon: 'loading' as const,
      }
    }
    if (isPluginOffline(plugin)) {
      return {
        dotClassName: 'bg-slate-500',
        label: '已离线',
        badgeClassName: 'border-slate-500 text-slate-600',
        icon: 'warning' as const,
      }
    }
    if (isPluginLoadSuccess(plugin)) {
      return { dotClassName: 'bg-emerald-500', label: '加载成功', showsBadge: false }
    }
    if (!isPluginLoadFailed(plugin)) {
      return {
        dotClassName: 'bg-slate-500',
        label:
          plugin.load_status === 'inactive'
            ? '未激活'
            : plugin.load_status === 'stopped'
              ? '运行时未启动'
              : '尚未加载',
        badgeClassName: 'border-slate-500 text-slate-600',
      }
    }
    return {
      dotClassName: 'bg-red-500',
      label: '加载失败',
      badgeClassName: 'border-red-600 text-red-600',
      icon: 'warning' as const,
    }
  }
  const getPluginRepositoryUrl = (plugin: InstalledPlugin): string | undefined => {
    const marketPlugin =
      marketPluginsById[plugin.id] ||
      (plugin.manifest.id ? marketPluginsById[plugin.manifest.id] : undefined)
    const urls = plugin.manifest.urls as { repository?: string } | undefined
    if (!marketPlugin && plugin.git?.remote_url) {
      return plugin.git.remote_url
    }
    return (
      plugin.manifest.repository_url ||
      urls?.repository ||
      marketPlugin?.manifest.repository_url ||
      marketPlugin?.manifest.urls?.repository ||
      plugin.git?.remote_url
    )
  }
  const getPluginUpdateOptions = (plugin: InstalledPlugin) => {
    const marketPlugin =
      marketPluginsById[plugin.id] ||
      (plugin.manifest.id ? marketPluginsById[plugin.manifest.id] : undefined)
    if (!marketPlugin && !plugin.release && plugin.git?.remote_url) {
      return {
        branch: plugin.git.branch || '',
        release: null as null,
        direct: true,
      }
    }
    return undefined
  }
  const getPluginUpdateState = (plugin: InstalledPlugin): PluginUpdateState => {
    if (plugin.builtin) return { canUpdate: false, hasUpdate: false, title: '内置插件随本体更新' }
    if (checkingUpdates) {
      return { canUpdate: false, hasUpdate: false, title: '正在检查更新' }
    }
    if (updateCheckError) {
      return { canUpdate: false, hasUpdate: false, title: `检查更新失败：${updateCheckError}` }
    }

    const marketPlugin =
      marketPluginsById[plugin.id] ||
      (plugin.manifest.id ? marketPluginsById[plugin.manifest.id] : undefined)
    if (!marketPlugin) {
      if (!plugin.release && plugin.git?.remote_url) {
        return {
          canUpdate: true,
          hasUpdate: false,
          title: plugin.git.branch
            ? `从 Git 仓库拉取更新（分支 ${plugin.git.branch}）`
            : '从 Git 仓库拉取更新',
        }
      }
      return {
        canUpdate: false,
        hasUpdate: false,
        title: '插件市场中没有找到该插件，无法判断新版本',
      }
    }

    if (!getPluginRepositoryUrl(plugin)) {
      return { canUpdate: false, hasUpdate: false, title: '插件清单中没有仓库地址，无法更新/升级' }
    }

    const currentVersion = plugin.manifest.version
    const hasBackendCompatibility =
      Boolean(marketPlugin.releases?.sync_error) ||
      marketPlugin.releases?.mode === 'releases' ||
      marketPlugin.releases?.branch_compatible !== undefined
    const latestVersion =
      marketPlugin.releases?.mode === 'releases' && marketPlugin.releases.recommended_version
        ? marketPlugin.releases.recommended_version
        : marketPlugin.manifest.version
    if (!isVersionNewer(latestVersion, currentVersion)) {
      return { canUpdate: false, hasUpdate: false, latestVersion, title: '当前已是最新版本' }
    }

    if (
      (hasBackendCompatibility || maimaiVersion) &&
      !isMarketPluginCompatible(marketPlugin, maimaiVersion, { requireManifestV2: true })
    ) {
      return {
        canUpdate: false,
        hasUpdate: false,
        latestVersion,
        title: `插件市场最新版本 v${latestVersion} 与当前麦麦不兼容`,
      }
    }

    return {
      canUpdate: true,
      hasUpdate: true,
      latestVersion,
      title: `发现新版本 v${latestVersion}`,
    }
  }

  const filteredVisiblePlugins = showUpdateOnly
    ? uniqueFilteredPlugins.filter((plugin) => getPluginUpdateState(plugin).hasUpdate)
    : uniqueFilteredPlugins

  const pluginListGroupDefinitions: Array<Omit<PluginListGroup, 'plugins'>> = [
    { key: 'success', label: '加载成功', dotClassName: 'bg-emerald-500' },
    { key: 'loading', label: '加载中', dotClassName: 'bg-sky-500' },
    { key: 'offline', label: '已离线', dotClassName: 'bg-slate-500' },
    { key: 'failed', label: '加载失败', dotClassName: 'bg-red-500' },
    { key: 'disabled', label: '已禁用', dotClassName: 'bg-muted-foreground/45' },
    { key: 'inactive', label: '未激活', dotClassName: 'bg-amber-500' },
    { key: 'stopped', label: '运行时未启动', dotClassName: 'bg-slate-500' },
    { key: 'not_loaded', label: '尚未加载', dotClassName: 'bg-slate-500' },
  ]
  const getPluginListGroupKey = (plugin: InstalledPlugin): PluginListGroup['key'] => {
    if (isPluginLoadSuccess(plugin)) {
      return 'success'
    }
    if (isPluginLoading(plugin)) {
      return 'loading'
    }
    if (isPluginOffline(plugin)) {
      return 'offline'
    }
    if (isPluginLoadFailed(plugin)) {
      return 'failed'
    }
    if (isPluginDisabled(plugin)) return 'disabled'
    if (plugin.load_status === 'inactive') return 'inactive'
    if (plugin.load_status === 'stopped') return 'stopped'
    return 'not_loaded'
  }
  const visiblePluginGroups = pluginListGroupDefinitions
    .map((group) => ({
      ...group,
      plugins: filteredVisiblePlugins.filter(
        (plugin) => getPluginListGroupKey(plugin) === group.key
      ),
    }))
    .filter((group) => group.plugins.length > 0)
  const visiblePlugins = visiblePluginGroups.flatMap((group) => group.plugins)

  // 列表内启停插件
  const performTogglePlugin = async (plugin: InstalledPlugin) => {
    setActingPluginId(plugin.id)
    try {
      const toggleResult = await togglePlugin(plugin.id)
      toast({
        title: toggleResult.message,
        description: toggleResult.note,
      })
      await loadPlugins()
    } catch (error) {
      toast({
        title: '切换插件状态失败',
        description: error instanceof Error ? error.message : '未知错误',
        variant: 'destructive',
      })
    } finally {
      setActingPluginId(null)
    }
  }

  // 取列表里的最新插件对象；列表里没有时沿用打开时的快照
  const liveSelectedPlugin = selectedPlugin
    ? (plugins.find((plugin) => plugin.id === selectedPlugin.id) ?? selectedPlugin)
    : null

  return {
    // 列表 / 选中
    plugins,
    loading,
    selectedPlugin: liveSelectedPlugin,
    selectedPluginTab,
    openPluginConfig,
    closePluginConfig,
    loadPlugins,
    // 搜索 / 过滤
    searchQuery,
    setSearchQuery,
    showUpdateOnly,
    setShowUpdateOnly: handleShowUpdateOnlyChange,
    visiblePlugins,
    visiblePluginGroups,
    // 启停
    actingPluginId,
    setActingPluginId,
    performTogglePlugin,
    // 市场版本 / 更新派生
    checkingUpdates,
    updateCheckError,
    checkPluginUpdates,
    marketPluginsById,
    getPluginUpdateState,
    getPluginUpdateOptions,
    getPluginRepositoryUrl,
    // 状态派生
    isPluginDisabled,
    isPluginLoadFailed,
    isPluginVersionIncompatible,
    getPluginStatusBarClassName,
    getPluginStatusLabel,
    getPluginStatusMeta,
    // 统计计数
    installedCount,
    disabledCount,
    loadingCount,
    circuitOpenCount,
    circuitActiveCount,
    loadFailedCount,
    enabledCount,
    loadSuccessCount,
    showsCircuitSummary,
    modernLoadSummaryLabel,
    futureRetroPluginSummaryLabel,
  }
}
