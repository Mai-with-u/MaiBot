/**
 * usePluginConfigEditor —— 单个插件配置编辑器领域 hook（页面逻辑下沉）。
 *
 * 表单和 TOML 共用服务端返回的配置快照，只保留当前模式的草稿。
 * 保存后重新读取两种表示，保留插件校验结果、默认值和实际写入的 TOML。
 * 保存按编辑模式分流：可视化 → updatePluginConfig；
 * 源代码 → 先 parseToml 校验、失败弹提示并标记 hasTomlError，成功才 updatePluginConfigRaw。
 *
 * 离开拦截用 @tanstack/react-router 的 useBlocker（hasChanges 为真时拦截），
 * 配合内部「返回」按钮的确认对话框（internalLeavePromptOpen）。
 */
import { useBlocker } from '@tanstack/react-router'
import { useCallback, useEffect, useState } from 'react'
import { parse as parseToml } from 'smol-toml'

import {
  getPluginConfigBundle,
  resetPluginConfig,
  togglePlugin,
  updatePluginConfig,
  updatePluginConfigRaw,
} from '@/lib/plugin-api'
import type { InstalledPlugin, PluginConfigBundle } from '@/lib/plugin-api'
import { useToast } from '@/hooks/use-toast'

import { getPluginConfigRoutePath, setNestedField } from '../utils'

export interface UsePluginConfigEditorOptions {
  plugin: InstalledPlugin
  /** 返回列表（无未保存更改或确认离开后调用） */
  onBack: () => void
  /** 深链接初始配置标签页 */
  initialTab?: string
}

export function usePluginConfigEditor(options: UsePluginConfigEditorOptions) {
  const { plugin, onBack, initialTab } = options
  const { toast } = useToast()

  const [editMode, selectMode] = useState<'visual' | 'source'>('visual')
  const [pluginPageTab, setPluginPageTab] = useState<'settings' | 'details'>('settings')
  const [activeConfigTab, setActiveConfigTab] = useState<string | undefined>(initialTab)
  const [bundle, setBundle] = useState<PluginConfigBundle | null>(null)
  const [draft, setDraft] = useState<Record<string, unknown> | string>()
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  const [hasTomlError, setHasTomlError] = useState(false)
  const [resetDialogOpen, setResetDialogOpen] = useState(false)
  const [internalLeavePromptOpen, setInternalLeavePromptOpen] = useState(false)

  const hasChanges =
    typeof draft === 'string'
      ? draft !== bundle?.rawConfig
      : draft !== undefined && JSON.stringify(draft) !== JSON.stringify(bundle?.config)

  const navigationBlocker = useBlocker({
    shouldBlockFn: () => hasChanges,
    enableBeforeUnload: hasChanges,
    withResolver: true,
  })

  const discardChanges = useCallback(() => {
    setDraft(undefined)
    setHasTomlError(false)
  }, [])

  const loadConfig = useCallback(
    async (errorTitle = '加载配置失败') => {
      try {
        const next = await getPluginConfigBundle(plugin.id)
        setBundle(next)
        if (next.configError) selectMode('source')
        return true
      } catch (error) {
        setBundle(null)
        toast({
          title: errorTitle,
          description: error instanceof Error ? error.message : '未知错误',
          variant: 'destructive',
        })
        return false
      } finally {
        discardChanges()
        setLoading(false)
      }
    },
    [discardChanges, plugin.id, toast]
  )

  useEffect(() => {
    loadConfig()
  }, [loadConfig])

  const setEditMode = (mode: 'visual' | 'source') => {
    if (hasChanges) return
    selectMode(mode)
    discardChanges()
  }

  const handleFieldChange = useCallback(
    (sectionName: string, fieldName: string, value: unknown) => {
      setDraft((prev) =>
        setNestedField(
          typeof prev === 'object' ? prev : (bundle?.config ?? {}),
          sectionName,
          fieldName,
          value
        )
      )
    },
    [bundle]
  )

  // 源代码草稿变更（编辑后清除上次 TOML 错误标记）
  const handleSourceCodeChange = useCallback((value: string) => {
    setDraft(value)
    setHasTomlError(false)
  }, [])

  // 保存配置
  const handleSave = useCallback(async (): Promise<boolean> => {
    if (draft === undefined) return true
    setSaving(true)
    try {
      if (typeof draft === 'string') {
        // 源代码模式：先验证 TOML 格式
        try {
          parseToml(draft)
        } catch (error) {
          setHasTomlError(true)
          toast({
            title: 'TOML 格式错误',
            description: error instanceof Error ? error.message : '无法解析 TOML 配置，请检查语法',
            variant: 'destructive',
          })
          return false
        }
      }

      const result =
        typeof draft === 'string'
          ? await updatePluginConfigRaw(plugin.id, draft)
          : await updatePluginConfig(plugin.id, draft)
      if (await loadConfig('配置已保存，重新加载失败')) {
        toast({ title: '配置已保存', description: result.note ?? result.message })
      }
      return true
    } catch (error) {
      toast({
        title: '保存失败',
        description: error instanceof Error ? error.message : '未知错误',
        variant: 'destructive',
      })
      return false
    } finally {
      setSaving(false)
    }
  }, [draft, loadConfig, plugin.id, toast])

  const handleBack = useCallback(() => {
    if (!hasChanges) {
      onBack()
      return
    }
    setInternalLeavePromptOpen(true)
  }, [hasChanges, onBack])

  const closeLeavePrompt = useCallback(() => {
    if (navigationBlocker.status === 'blocked') {
      navigationBlocker.reset?.()
    }
    setInternalLeavePromptOpen(false)
  }, [navigationBlocker])

  const leaveWithoutSaving = useCallback(() => {
    if (internalLeavePromptOpen) {
      setInternalLeavePromptOpen(false)
      onBack()
      return
    }
    navigationBlocker.proceed?.()
  }, [internalLeavePromptOpen, navigationBlocker, onBack])

  const saveAndLeave = useCallback(async () => {
    const saved = await handleSave()
    if (!saved) {
      return
    }
    if (internalLeavePromptOpen) {
      setInternalLeavePromptOpen(false)
      onBack()
      return
    }
    navigationBlocker.proceed?.()
  }, [handleSave, internalLeavePromptOpen, navigationBlocker, onBack])

  // 重置配置
  const handleReset = useCallback(async () => {
    setLoading(true)
    try {
      await resetPluginConfig(plugin.id)
      toast({
        title: '配置已重置',
        description: '下次加载插件时将使用默认配置',
      })
      setResetDialogOpen(false)
      await loadConfig()
    } catch (error) {
      setLoading(false)
      toast({
        title: '重置失败',
        description: error instanceof Error ? error.message : '未知错误',
        variant: 'destructive',
      })
    }
  }, [loadConfig, plugin.id, toast])

  // 切换启用状态
  const handleToggle = useCallback(async () => {
    if (hasChanges) return
    setLoading(true)
    try {
      const toggleResult = await togglePlugin(plugin.id)
      toast({
        title: toggleResult.message,
        description: toggleResult.note,
      })
      await loadConfig()
    } catch (error) {
      setLoading(false)
      toast({
        title: '切换状态失败',
        description: error instanceof Error ? error.message : '未知错误',
        variant: 'destructive',
      })
    }
  }, [hasChanges, loadConfig, plugin.id, toast])

  // 配置标签页切换（同步 URL）
  const handleConfigTabChange = useCallback(
    (nextTab: string) => {
      setActiveConfigTab(nextTab)
      const params = new URLSearchParams({ plugin: plugin.id, tab: nextTab })
      window.history.replaceState(null, '', `${getPluginConfigRoutePath()}?${params.toString()}`)
    },
    [plugin.id]
  )

  return {
    // 模式 / 页签
    editMode,
    setEditMode,
    pluginPageTab,
    setPluginPageTab,
    activeConfigTab,
    handleConfigTabChange,
    // schema / 草稿
    schema: bundle?.schema ?? null,
    configError: bundle?.configError ?? '',
    config: typeof draft === 'object' ? draft : (bundle?.config ?? {}),
    sourceCode: typeof draft === 'string' ? draft : (bundle?.rawConfig ?? ''),
    handleSourceCodeChange,
    handleFieldChange,
    // 状态
    loading,
    saving,
    hasChanges,
    discardChanges,
    hasTomlError,
    // 保存 / 重置 / 启停
    handleSave,
    handleReset,
    handleToggle,
    resetDialogOpen,
    setResetDialogOpen,
    // 离开拦截
    navigationBlocker,
    internalLeavePromptOpen,
    handleBack,
    closeLeavePrompt,
    leaveWithoutSaving,
    saveAndLeave,
  }
}
