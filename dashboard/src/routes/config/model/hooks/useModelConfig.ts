/**
 * useModelConfig —— Model 配置页面核心领域 hook（页面逻辑下沉）。
 *
 * models / model_task_config 编辑草稿共用自动保存，提供商确认写入后再更新列表。
 * - 模型与提供商改名、级联删除需要一并提交关联变更，所有写入共用队列。
 * - embedding 换模型警告单独收进 useEmbeddingWarning（usePendingOperation 包装），
 *   本 hook 通过 applyEmbeddingUpdate / detectChange 与其协调。
 */
import { createElement, useCallback, useEffect, useMemo, useRef, useState } from 'react'

import { ToastAction, type ToastActionElement } from '@/components/ui/toast'
import {
  createModelConfigVersion,
  deleteModelConfigVersion,
  getModelConfigCached,
  getModelConfigSchema,
  getModelConfigVersions,
  switchModelConfigVersion,
  testModelCapability,
  testProviderConnection,
  updateModelConfig as saveModelConfig,
} from '@/lib/config-api'
import type {
  ModelConfigVersionInfo,
  ModelTestResult,
  TestConnectionResult,
} from '@/lib/config-api'
import { useToast } from '@/hooks/use-toast'
import type { ConfigSchema } from '@/types/config-schema'

import type {
  ModelInfo,
  ModelPricePeriod,
  ModelTaskConfig,
  ProviderConfig,
  TaskConfig,
} from '../types'
import { serializeModel } from '../serializeModel'
import type { APIProvider } from '../../modelProvider/types'
import { cleanProviderData } from '../../modelProvider/utils'
import { findTemplateByBaseUrl, PROVIDER_TEMPLATES } from '../../providerTemplates'
import { useModelAutoSave } from './useModelAutoSave'
import { useEmbeddingWarning, type PendingEmbeddingUpdate } from './useEmbeddingWarning'
import { readWebSearchConfig, type WebSearchConfig } from '../../webSearch/types'

const ADVANCED_MODEL_TASK_NAMES = new Set(['memory', 'learner', 'voice', 'tts'])

function getRequiredTaskNames(schema: ConfigSchema | null): Set<string> {
  return new Set(
    (schema?.fields ?? [])
      .filter(
        (field) =>
          field.type === 'object' && !field.advanced && !ADVANCED_MODEL_TASK_NAMES.has(field.name)
      )
      .map((field) => field.name)
  )
}

/** 表单验证错误 */
export interface ModelFormErrors {
  name?: string
  api_provider?: string
  model_identifier?: string
  price_periods?: string
  price_excluded_dates?: string
}

function validatePricePeriods(periods: ModelPricePeriod[] = []): string | undefined {
  const timePattern = /^([01]\d|2[0-3]):[0-5]\d$/
  const segments: { start: number; end: number; index: number }[] = []
  const priceFields = [
    ['price_in', '输入价格'],
    ['price_out', '输出价格'],
    ['cache_price_in', '缓存价格'],
  ] as const

  for (const [index, period] of periods.entries()) {
    for (const [field, label] of [
      ['start_time', '开始时间'],
      ['end_time', '结束时间'],
    ] as const) {
      if (
        typeof period[field] !== 'string' ||
        period[field].length !== 5 ||
        !timePattern.test(period[field])
      ) {
        return `时段 ${index + 1} 的${label}必须为 HH:MM（00:00-23:59）`
      }
    }
    if (period.start_time === period.end_time) {
      return `时段 ${index + 1} 的开始时间与结束时间不能相同`
    }
    for (const [field, label] of priceFields) {
      if (!Number.isFinite(period[field]) || period[field] < 0) {
        return `时段 ${index + 1} 的${label}必须为非负有限数值（可为 0）`
      }
    }

    const [startHour, startMinute] = period.start_time.split(':').map(Number)
    const [endHour, endMinute] = period.end_time.split(':').map(Number)
    const start = startHour * 60 + startMinute
    const end = endHour * 60 + endMinute
    // 跨午夜拆成同一天内的两个左闭右开区间；结束于午夜时不添加空区间。
    if (start < end) {
      segments.push({ start, end, index })
    } else {
      segments.push({ start, end: 1440, index })
      if (end > 0) segments.push({ start: 0, end, index })
    }
  }

  segments.sort((a, b) => a.start - b.start)
  for (let i = 1; i < segments.length; i += 1) {
    const previous = segments[i - 1]
    const current = segments[i]
    if (current.start < previous.end) {
      const first = Math.min(previous.index, current.index) + 1
      const second = Math.max(previous.index, current.index) + 1
      return `时段 ${first} 与时段 ${second} 重叠，请调整时间（相邻时段可以共用边界）`
    }
  }
  return undefined
}

function validatePriceExcludedDates(dates: string[] = []): string | undefined {
  const datePattern = /^(\d{4})-(\d{2})-(\d{2})$/
  for (const raw of dates) {
    const trimmed = typeof raw === 'string' ? raw.trim() : ''
    if (!trimmed) continue
    const match = datePattern.exec(trimmed)
    if (!match) {
      return `排除日期 "${trimmed}" 无效，请使用 YYYY-MM-DD 格式的有效日期`
    }
    const year = Number(match[1])
    const month = Number(match[2])
    const day = Number(match[3])
    const parsed = new Date(Date.UTC(year, month - 1, day))
    if (
      parsed.getUTCFullYear() !== year ||
      parsed.getUTCMonth() + 1 !== month ||
      parsed.getUTCDate() !== day
    ) {
      return `排除日期 "${trimmed}" 无效，请使用 YYYY-MM-DD 格式的有效日期`
    }
  }
  return undefined
}

type BatchAddModelItem = {
  model_identifier: string
  name: string
  model_type: ModelInfo['model_type']
}

function allocateBatchModelName(
  desiredName: string,
  providerName: string,
  usedNames: Set<string>
): string {
  const base = desiredName.trim()
  if (!usedNames.has(base.toLowerCase())) return base
  const withProvider = `${base} (${providerName})`
  if (!usedNames.has(withProvider.toLowerCase())) return withProvider
  let suffix = 2
  let candidate = `${withProvider} #${suffix}`
  while (usedNames.has(candidate.toLowerCase())) {
    suffix += 1
    candidate = `${withProvider} #${suffix}`
  }
  return candidate
}

function createCleanBatchModel(
  providerName: string,
  item: BatchAddModelItem,
  name: string
): ModelInfo {
  return serializeModel({
    model_identifier: item.model_identifier,
    model_type: item.model_type,
    name,
    api_provider: providerName,
    price_in: 0,
    price_out: 0,
    cache_price_in: 0,
    price_periods: [],
    price_excluded_dates: [],
    temperature: null,
    send_temperature: true,
    max_tokens: null,
    visual: false,
    max_images: 0,
    image_max_side: 8000,
    image_min_side: 1,
    force_stream_mode: false,
    extra_params: {},
  })
}

export function useModelConfig() {
  const { toast } = useToast()
  const [configWarnings, setConfigWarnings] = useState<string[]>([])
  const revisions = useRef<{ catalog: string; tasks: string } | null>(null)
  const updateModelConfig = useCallback(async (changes: Record<string, unknown>) => {
    const current = revisions.current
    if (!current) throw new Error('请先加载模型配置')
    const wroteTasks = 'model_task_config' in changes
    const data = wroteTasks ? { ...changes, _task_revision: current.tasks } : changes
    const result = await saveModelConfig(data, current.catalog)
    // 只推进本次编辑的版本，其他草稿仍基于原先加载的配置。
    if ('models' in changes || 'api_providers' in changes || 'web' in changes) {
      current.catalog = result.catalog_revision
    }
    if (wroteTasks) current.tasks = result.task_revision
    setConfigWarnings((result.warnings as string[] | undefined) ?? [])
  }, [])

  // ---- 模型和分工草稿、已保存的提供商 ----
  const [models, setModelList] = useState<ModelInfo[]>([])
  const [apiProviders, setApiProviders] = useState<ProviderConfig[]>([])
  const providers = useMemo(() => apiProviders.map((provider) => provider.name), [apiProviders])
  const modelNames = useMemo(() => models.map((model) => model.name), [models])
  const [taskConfig, setTaskConfig] = useState<ModelTaskConfig | null>(null)
  const [webConfig, setWebConfig] = useState<WebSearchConfig>(() => readWebSearchConfig(undefined))

  // ---- 加载 / 保存状态 ----
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [saving, setSaving] = useState(false)
  const [autoSaving, setAutoSaving] = useState(false)
  const [hasUnsavedChanges, setHasUnsavedChanges] = useState(false)

  // ---- 分工方案 ----
  const [activeConfigVersion, setActiveConfigVersion] = useState<ModelConfigVersionInfo | null>(
    null
  )
  const [configVersions, setConfigVersions] = useState<ModelConfigVersionInfo[]>([])
  const [versionsLoading, setVersionsLoading] = useState(false)
  const [switchingConfigVersion, setSwitchingConfigVersion] = useState<string | null>(null)
  const [creatingConfigVersion, setCreatingConfigVersion] = useState(false)

  // ---- 模型编辑对话框 ----
  const [editDialogOpen, setEditDialogOpen] = useState(false)
  const [editingModel, setEditingModel] = useState<ModelInfo | null>(null)
  const [editingIndex, setEditingIndex] = useState<number | null>(null)
  const [deleteDialogOpen, setDeleteDialogOpen] = useState(false)
  const [deletingIndex, setDeletingIndex] = useState<number | null>(null)
  const [formErrors, setFormErrors] = useState<ModelFormErrors>({})

  // ---- 提供商编辑对话框 ----
  const [providerDialogOpen, setProviderDialogOpen] = useState(false)
  const [editingProvider, setEditingProvider] = useState<APIProvider | null>(null)
  const [editingProviderIndex, setEditingProviderIndex] = useState<number | null>(null)
  const [providerDeletion, setProviderDeletion] = useState<{
    name: string
    confirmImpact: boolean
  } | null>(null)

  // ---- 搜索 / 分页 / 批量选择 ----
  const [searchQuery, setSearchQuery] = useState('')
  const [modelProviderFilter, setModelProviderFilter] = useState('')
  const [selectedModels, setSelectedModels] = useState<Set<string>>(new Set())
  const setModels = useCallback((next: ModelInfo[]) => {
    setModelList(next)
    // 删除或改名后丢弃退出列表的名称，列表顺序变化不影响其余勾选项。
    setSelectedModels((selected) => {
      if (!selected.size) return selected
      const names = new Set(next.map((model) => model.name))
      return new Set([...selected].filter((name) => names.has(name)))
    })
  }, [])
  const [batchDeleteDialogOpen, setBatchDeleteDialogOpen] = useState(false)
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(20)
  const [jumpToPage, setJumpToPage] = useState('')

  // ---- 提供商连接测试 ----
  const [testingProviders, setTestingProviders] = useState<Set<string>>(new Set())
  const [testResults, setTestResults] = useState<Map<string, TestConnectionResult>>(new Map())

  // ---- 单模型能力测试 ----
  const [testingModels, setTestingModels] = useState<Set<string>>(new Set())
  const [modelTestResults, setModelTestResults] = useState<Map<string, ModelTestResult>>(new Map())
  const [selectedModelTestResult, setSelectedModelTestResult] = useState<ModelTestResult | null>(
    null
  )

  const buildModelTestDetailAction = useCallback(
    (testResult: ModelTestResult): ToastActionElement =>
      createElement(
        ToastAction,
        {
          altText: '查看模型测试详情',
          onClick: () => setSelectedModelTestResult(testResult),
        },
        '详情'
      ) as unknown as ToastActionElement,
    []
  )

  // ---- schema / 任务配置问题检查 ----
  const [taskConfigSchema, setTaskConfigSchema] = useState<ConfigSchema | null>(null)
  const taskConfigSchemaRef = useRef<ConfigSchema | null>(null)
  const [invalidModelRefs, setInvalidModelRefs] = useState<
    { taskName: string; invalidModels: string[] }[]
  >([])
  const [emptyTasks, setEmptyTasks] = useState<string[]>([])

  const configWriteChainRef = useRef<Promise<void>>(Promise.resolve())
  const enqueueConfigWrite = useCallback((operation: () => Promise<void>): Promise<void> => {
    const operationPromise = configWriteChainRef.current.then(operation)
    // 单次写入失败不能阻断后续保存，但调用方仍会收到本次失败。
    configWriteChainRef.current = operationPromise.catch(() => undefined)
    return operationPromise
  }, [])

  const handleAutoSaveError = useCallback(
    (domain: 'models' | 'taskConfig', error: unknown) => {
      toast({
        title: domain === 'taskConfig' ? '功能分配保存失败' : '模型列表保存失败',
        description: error instanceof Error ? error.message : String(error),
        variant: 'destructive',
      })
    },
    [toast]
  )

  // 自动保存 models / taskConfig（沿用既有 hook）
  const {
    cancelPendingTimers: cancelModelAutoSaveTimers,
    commitSaveBarrier,
    initialLoadRef,
    prepareSaveBarrier,
    resetSnapshots,
  } = useModelAutoSave({
    models,
    taskConfig,
    enqueueWrite: enqueueConfigWrite,
    saveChanges: updateModelConfig,
    onSavingChange: setAutoSaving,
    onUnsavedChange: setHasUnsavedChanges,
    onSaveError: handleAutoSaveError,
  })

  // 检查任务配置问题
  const checkTaskConfigIssues = useCallback(
    (taskConf: ModelTaskConfig | null, modelList: ModelInfo[], schema?: ConfigSchema | null) => {
      if (!taskConf) return

      const modelNameSet = new Set(modelList.map((m) => m.name))
      const requiredTaskNames = getRequiredTaskNames(schema ?? taskConfigSchemaRef.current)
      const invalidRefs: { taskName: string; invalidModels: string[] }[] = []
      const emptyTaskList: string[] = []

      for (const [key, task] of Object.entries(taskConf)) {
        // 联网任务引用 web.services，不属于 LLM/嵌入模型的引用检查范围。
        if (!task || key === 'web_search') continue

        // 检查是否有模型
        if (!task.model_list || task.model_list.length === 0) {
          if (requiredTaskNames.has(key)) {
            emptyTaskList.push(key)
          }
          continue
        }

        // 检查是否引用了不存在的模型
        const invalid = task.model_list.filter((modelName) => !modelNameSet.has(modelName))
        if (invalid.length > 0) {
          invalidRefs.push({ taskName: key, invalidModels: invalid })
        }
      }

      setInvalidModelRefs(invalidRefs)
      setEmptyTasks(emptyTaskList)
    },
    []
  )

  // 应用待定的 embedding 更新（供 useEmbeddingWarning 在确认时回调）
  const applyEmbeddingUpdate = useCallback(
    (update: PendingEmbeddingUpdate) => {
      setTaskConfig((current) => {
        if (!current) return current
        const newTaskConfig = {
          ...current,
          embedding: {
            ...current.embedding,
            [update.field]: update.value,
          },
        }
        // 重新检查任务配置问题
        checkTaskConfigIssues(newTaskConfig, models)
        return newTaskConfig
      })
    },
    [checkTaskConfigIssues, models]
  )

  const embeddingWarning = useEmbeddingWarning({ applyUpdate: applyEmbeddingUpdate })
  const { setPrevious: setPreviousEmbedding, detectChange: detectEmbeddingChange } =
    embeddingWarning

  const loadConfigVersions = useCallback(async () => {
    try {
      setVersionsLoading(true)
      const versionResult = await getModelConfigVersions()
      setActiveConfigVersion(versionResult.active_version)
      setConfigVersions(versionResult.versions)
    } catch (error) {
      console.error('加载分工方案失败:', error)
      toast({
        title: '分工方案列表加载失败',
        description: (error as Error).message,
        variant: 'destructive',
      })
    } finally {
      setVersionsLoading(false)
    }
  }, [toast])

  // 加载配置
  const loadConfig = useCallback(
    async (refresh = false) => {
      try {
        setLoading(true)
        // 模型配置为必需，schema 和方案列表可以独立加载失败。
        const [result, schemaResult, versionsResult] = await Promise.allSettled([
          getModelConfigCached(refresh),
          getModelConfigSchema(),
          getModelConfigVersions(),
        ])
        if (result.status === 'rejected') throw result.reason
        const config = result.value
        const modelList = config.models as ModelInfo[]
        for (const model of modelList) {
          if (!['llm', 'embedding', 'image_embedding', 'asr', 'tts'].includes(model.model_type)) {
            throw new Error(
              `模型 ${model.name} 缺少或包含无效的 model_type，请检查配置升级是否完成`
            )
          }
        }
        const providerList = (config.api_providers as APIProvider[]).map(cleanProviderData)
        const taskConf = (config.model_task_config as ModelTaskConfig | undefined) ?? null
        const loadedWeb = readWebSearchConfig(config.web)

        // 解析 model_task_config 的 schema
        const nextTaskConfigSchema =
          schemaResult.status === 'fulfilled'
            ? (schemaResult.value.nested?.model_task_config ?? null)
            : null
        if (schemaResult.status === 'rejected') {
          console.error('加载模型配置架构失败:', schemaResult.reason)
        }
        taskConfigSchemaRef.current = nextTaskConfigSchema
        setTaskConfigSchema(nextTaskConfigSchema)
        if (versionsResult.status === 'fulfilled') {
          setActiveConfigVersion(versionsResult.value.active_version)
          setConfigVersions(versionsResult.value.versions)
        } else {
          console.error('加载分工方案失败:', versionsResult.reason)
        }

        // 检查任务配置问题
        checkTaskConfigIssues(taskConf, modelList, nextTaskConfigSchema)

        revisions.current = {
          catalog: config._shared_catalog.revision,
          tasks: config._task_revision,
        }
        setConfigWarnings((config._warnings as string[] | undefined) ?? [])
        setWebConfig(loadedWeb)
        setModels(modelList)
        setApiProviders(providerList)
        setTaskConfig(taskConf)
        resetSnapshots(modelList, taskConf)

        // 初始化上一次的 embedding 模型列表
        const embeddingModels = taskConf?.embedding?.model_list || []
        setPreviousEmbedding(embeddingModels)
        initialLoadRef.current = false
        setLoadError(null)
        return true
      } catch (error) {
        console.error('加载模型配置失败:', error)
        revisions.current = null
        setLoadError(error instanceof Error ? error.message : String(error))
        return false
      } finally {
        setLoading(false)
      }
    },
    [initialLoadRef, checkTaskConfigIssues, resetSnapshots, setModels, setPreviousEmbedding]
  )

  // 初始加载
  useEffect(() => {
    loadConfig()
  }, [loadConfig])

  const providerSnapshot = useMemo(
    () => new Map(apiProviders.map((provider, index) => [provider.name, { provider, index }])),
    [apiProviders]
  )

  const taskUsageMap = useMemo(() => {
    const usage = new Map<string, string[]>()
    if (!taskConfig) return usage
    for (const [taskName, task] of Object.entries(taskConfig)) {
      if (taskName === 'web_search' || !task?.model_list) continue
      for (const modelName of task.model_list) {
        const tasks = usage.get(modelName)
        if (tasks) tasks.push(taskName)
        else usage.set(modelName, [taskName])
      }
    }
    return usage
  }, [taskConfig])

  // 获取指定提供商的配置
  const getProviderConfig = useCallback(
    (providerName: string): ProviderConfig | undefined =>
      providerSnapshot.get(providerName)?.provider,
    [providerSnapshot]
  )

  const removeModelsAndTaskReferences = useCallback(
    (
      sourceModels: ModelInfo[],
      sourceTaskConfig: ModelTaskConfig | null,
      removedModels: ModelInfo[]
    ) => {
      const removedModelNames = new Set(removedModels.map((model) => model.name))
      if (removedModelNames.size === 0) {
        return { models: sourceModels, taskConfig: sourceTaskConfig }
      }

      const nextModels = sourceModels.filter((model) => !removedModelNames.has(model.name))
      if (!sourceTaskConfig) {
        return { models: nextModels, taskConfig: sourceTaskConfig }
      }

      const nextTaskConfig: ModelTaskConfig = {}
      for (const [taskName, task] of Object.entries(sourceTaskConfig)) {
        if (taskName === 'web_search') {
          nextTaskConfig[taskName] = task
          continue
        }
        nextTaskConfig[taskName] = {
          ...task,
          model_list: (task?.model_list || []).filter(
            (modelName) => !removedModelNames.has(modelName)
          ),
        }
      }
      return { models: nextModels, taskConfig: nextTaskConfig }
    },
    []
  )

  const persistModelConfigDraft = useCallback(
    async (
      nextModels: ModelInfo[],
      nextTaskConfig: ModelTaskConfig | null,
      nextProviders?: APIProvider[],
      renames?: Record<string, string>
    ) => {
      const checkpoint = prepareSaveBarrier(nextModels, nextTaskConfig)
      // 与自动保存共用队列。跨小节的修改一次提交，未编辑的分工和提供商不随旧草稿回写。
      await enqueueConfigWrite(async () => {
        const changes = checkpoint.changes()
        const cleanedProviders = nextProviders?.map(cleanProviderData)
        if (cleanedProviders) changes.api_providers = cleanedProviders
        if (renames) changes._model_renames = renames
        if (Object.keys(changes).length) await updateModelConfig(changes)
        if (cleanedProviders) setApiProviders(cleanedProviders)
      })

      const { applyModels, applyTaskConfig } = commitSaveBarrier(checkpoint)
      if (applyModels) setModels(nextModels)
      if (applyTaskConfig) setTaskConfig(nextTaskConfig)
      if (applyModels && applyTaskConfig) checkTaskConfigIssues(nextTaskConfig, nextModels)
      return applyModels && applyTaskConfig
    },
    [
      checkTaskConfigIssues,
      commitSaveBarrier,
      enqueueConfigWrite,
      prepareSaveBarrier,
      setModels,
      updateModelConfig,
    ]
  )

  const saveProviders = useCallback(
    async (nextProviders: APIProvider[], affectedModels: ModelInfo[] = []) => {
      if (affectedModels.length === 0) {
        // 单独保存提供商，允许先配置提供商再添加模型，保留模型和任务草稿的自动保存。
        const cleanedProviders = nextProviders.map(cleanProviderData)
        await enqueueConfigWrite(async () => {
          await updateModelConfig({ api_providers: cleanedProviders })
          setApiProviders(cleanedProviders)
        })
        return
      }

      // 级联删除涉及模型和任务引用，变更的小节必须一起写入。
      const next = removeModelsAndTaskReferences(models, taskConfig, affectedModels)
      await persistModelConfigDraft(next.models, next.taskConfig, nextProviders)
    },
    [
      enqueueConfigWrite,
      models,
      persistModelConfigDraft,
      removeModelsAndTaskReferences,
      taskConfig,
      updateModelConfig,
    ]
  )

  // 一键删除所有无效模型引用
  const handleRemoveInvalidRefs = useCallback(() => {
    if (!taskConfig) return

    const modelNameSet = new Set(models.map((m) => m.name))
    const newTaskConfig: ModelTaskConfig = {}

    // 遍历所有任务，过滤掉无效的模型引用
    for (const [key, task] of Object.entries(taskConfig)) {
      if (key === 'web_search') {
        newTaskConfig[key] = task
        continue
      }
      if (task && task.model_list) {
        newTaskConfig[key] = {
          ...task,
          model_list: task.model_list.filter((modelName) => modelNameSet.has(modelName)),
        }
      } else {
        newTaskConfig[key] = task
      }
    }

    setTaskConfig(newTaskConfig)
    setInvalidModelRefs([])

    toast({
      title: '清理完成',
      description: '已删除所有无效的模型引用',
    })
  }, [taskConfig, models, toast])

  const persistCurrentDraft = useCallback(async () => {
    return persistModelConfigDraft(models, taskConfig)
  }, [models, persistModelConfigDraft, taskConfig])

  // 保存配置（手动保存）
  const saveConfig = useCallback(async () => {
    try {
      setSaving(true)

      const canReload = await persistCurrentDraft()
      toast({
        title: '保存成功',
        description: '模型配置已保存',
      })
      if (canReload) {
        await loadConfig() // 保存期间没有新编辑时再重新加载，避免覆盖屏障后的草稿。
      }
    } catch (error) {
      console.error('保存配置失败:', error)
      toast({
        title: '保存失败',
        description: (error as Error).message,
        variant: 'destructive',
      })
    } finally {
      setSaving(false)
    }
  }, [loadConfig, persistCurrentDraft, toast])

  const handleCreateConfigVersion = useCallback(
    async (label: string) => {
      try {
        setCreatingConfigVersion(true)
        setSaving(true)
        if (hasUnsavedChanges) {
          await persistCurrentDraft()
        }
        const version = await createModelConfigVersion(label)
        await loadConfigVersions()
        toast({
          title: '分工方案已创建',
          description: `已保存为「${version.label}」`,
        })
      } catch (error) {
        toast({
          title: '创建分工方案失败',
          description: (error as Error).message,
          variant: 'destructive',
        })
      } finally {
        setCreatingConfigVersion(false)
        setSaving(false)
      }
    },
    [hasUnsavedChanges, loadConfigVersions, persistCurrentDraft, toast]
  )

  const handleSwitchConfigVersion = useCallback(
    async (versionId: string) => {
      if (!versionId || versionId === 'active') return

      try {
        setSwitchingConfigVersion(versionId)
        setSaving(true)
        if (hasUnsavedChanges) {
          await persistCurrentDraft()
        } else {
          cancelModelAutoSaveTimers()
        }
        await enqueueConfigWrite(async () => {
          await switchModelConfigVersion(versionId)
        })
        if (!(await loadConfig())) return
        toast({
          title: '分工方案已切换',
          description: '切换前的分工方案已自动保存',
        })
      } catch (error) {
        toast({
          title: '切换分工方案失败',
          description: (error as Error).message,
          variant: 'destructive',
        })
      } finally {
        setSwitchingConfigVersion(null)
        setSaving(false)
      }
    },
    [
      cancelModelAutoSaveTimers,
      enqueueConfigWrite,
      hasUnsavedChanges,
      loadConfig,
      persistCurrentDraft,
      toast,
    ]
  )

  const handleDeleteConfigVersion = useCallback(
    async (versionId: string) => {
      try {
        await deleteModelConfigVersion(versionId)
        await loadConfigVersions()
        toast({
          title: '分工方案已删除',
        })
      } catch (error) {
        toast({
          title: '删除分工方案失败',
          description: (error as Error).message,
          variant: 'destructive',
        })
      }
    },
    [loadConfigVersions, toast]
  )

  // ---- 模型编辑对话框 ----
  const openEditDialog = useCallback(
    (
      model: ModelInfo | null,
      index: number | null,
      onOpened?: () => void,
      preferredProvider?: string,
      modelType: ModelInfo['model_type'] = 'llm'
    ) => {
      // 清除表单验证错误
      setFormErrors({})

      const defaultProvider = preferredProvider || providers[0] || ''

      setEditingModel(
        model
          ? {
              ...model,
              price_periods: model.price_periods?.map((period) => ({ ...period })),
              price_excluded_dates: [...(model.price_excluded_dates ?? [])],
            }
          : {
              model_identifier: '',
              model_type: modelType,
              name: '',
              api_provider: defaultProvider,
              price_in: 0,
              price_out: 0,
              cache_price_in: 0,
              price_periods: [],
              price_excluded_dates: [],
              temperature: null,
              send_temperature: true,
              max_tokens: null,
              visual: false,
              max_images: 0,
              image_max_side: 8000,
              image_min_side: 1,
              force_stream_mode: false,
              extra_params: {},
            }
      )
      onOpened?.()
      setEditingIndex(index)
      setEditDialogOpen(true)
    },
    [providers]
  )

  const openProviderDialog = useCallback((provider: APIProvider | null, index: number | null) => {
    setEditingProvider(
      provider || {
        name: '',
        base_url: '',
        api_key: '',
        client_type: 'openai',
      }
    )
    setEditingProviderIndex(index)
    setProviderDialogOpen(true)
  }, [])

  const handleSaveProviderEdit = useCallback(
    async (provider: APIProvider, index: number | null, templateId?: string) => {
      const providerToSave = cleanProviderData(provider)
      const nextProviders = [...apiProviders]
      if (index !== null) {
        nextProviders[index] = providerToSave
      } else {
        nextProviders.push(providerToSave)
      }

      const oldProviderName = index !== null ? apiProviders[index].name : null
      const providerRenamed = oldProviderName !== null && oldProviderName !== providerToSave.name
      const hasLinkedModels =
        providerRenamed && models.some((model) => model.api_provider === oldProviderName)

      try {
        setSaving(true)
        const template = PROVIDER_TEMPLATES.find((item) => item.id === templateId)
        const presetModels =
          template?.base_url === providerToSave.base_url ? template.models : undefined
        if (hasLinkedModels || presetModels?.length) {
          // 改名迁移供应商引用；预设模型与供应商一起写入，避免留下无效引用。
          const nextModels = models.map((model) =>
            providerRenamed && model.api_provider === oldProviderName
              ? { ...model, api_provider: providerToSave.name }
              : model
          )
          // 重复保存只补齐缺失项，保留已有模型参数；全局重名时加供应商后缀。
          const usedNames = new Set(nextModels.map((model) => model.name.toLowerCase()))
          for (const preset of presetModels ?? []) {
            if (
              nextModels.some(
                (model) =>
                  model.api_provider === providerToSave.name &&
                  model.model_identifier === preset.model_identifier
              )
            )
              continue
            let name = preset.name
            let suffix = 2
            while (usedNames.has(name.toLowerCase())) {
              name = `${preset.name} (${providerToSave.name}${suffix === 2 ? '' : ` ${suffix}`})`
              suffix += 1
            }
            usedNames.add(name.toLowerCase())
            nextModels.push({ ...preset, name, api_provider: providerToSave.name })
          }
          await persistModelConfigDraft(nextModels, taskConfig, nextProviders)
        } else {
          await saveProviders(nextProviders)
        }
        if (providerRenamed) {
          setModelProviderFilter((current) =>
            current === oldProviderName ? providerToSave.name : current
          )
        }
        setProviderDialogOpen(false)
        setEditingProvider(null)
        setEditingProviderIndex(null)
        toast({
          title: index !== null ? '提供商已更新' : '提供商已添加',
          description: presetModels?.length
            ? '提供商及全部预设模型已保存，请在回复模型中选择使用'
            : hasLinkedModels
              ? '供应商名称及关联模型已同步保存，任务分配已保留'
              : '模型配置已保存',
        })
        return providerToSave
      } catch (error) {
        toast({
          title: '保存失败',
          description: (error as Error).message,
          variant: 'destructive',
        })
      } finally {
        setSaving(false)
      }
    },
    [apiProviders, models, persistModelConfigDraft, saveProviders, taskConfig, toast]
  )

  const handleConfigureMaiReplier = useCallback(
    async (modelIdentifier: 'mai_replier' | 'mai_replier_today'): Promise<boolean> => {
      try {
        setSaving(true)
        const template = PROVIDER_TEMPLATES.find((item) => item.id === 'mai_replier')
        const preset = template?.models?.find((model) => model.model_identifier === modelIdentifier)
        if (!template || !preset || !template.defaultApiKey) {
          throw new Error('麦麦特调回复模板不完整')
        }
        if (!taskConfig) throw new Error('任务配置尚未加载')

        // 按服务地址识别已改名的提供商，保留用户的密钥和连接参数。
        let provider = apiProviders.find(
          (item) => findTemplateByBaseUrl(item.base_url)?.id === template.id
        )
        let nextProviders: APIProvider[] | undefined
        if (!provider) {
          let name = template.name
          let suffix = 2
          const usedNames = new Set(apiProviders.map((item) => item.name.trim().toLowerCase()))
          while (usedNames.has(name.toLowerCase())) name = `${template.name} (${suffix++})`
          provider = {
            name,
            base_url: template.base_url,
            api_key: template.defaultApiKey,
            client_type: template.client_type,
            ...template.providerDefaults,
          }
          nextProviders = [...apiProviders, provider]
        }

        const providerName = provider.name
        const nextModels = [...models]
        let model = models.find(
          (item) => item.api_provider === providerName && item.model_identifier === modelIdentifier
        )
        if (!model) {
          let name = preset.name
          let suffix = 2
          const usedNames = new Set(models.map((item) => item.name.trim().toLowerCase()))
          while (usedNames.has(name.toLowerCase())) name = `${preset.name} (${suffix++})`
          model = { ...preset, name, api_provider: providerName }
          nextModels.push(model)
        }
        const nextTaskConfig = {
          ...taskConfig,
          replyer: { ...taskConfig.replyer, model_list: [model.name] },
        }
        await persistModelConfigDraft(nextModels, nextTaskConfig, nextProviders)
        toast({
          title: '麦麦特调回复已配置',
          description: `已选择「${model.name}」用于回复，配置已保存`,
        })
        return true
      } catch (error) {
        toast({ title: '配置失败', description: (error as Error).message, variant: 'destructive' })
        return false
      } finally {
        setSaving(false)
      }
    },
    [apiProviders, models, persistModelConfigDraft, taskConfig, toast]
  )

  const handleBatchAddModels = useCallback(
    async (
      providerName: string,
      items: BatchAddModelItem[]
    ): Promise<{ added: number; skipped: number }> => {
      const usedNames = new Set(models.map((model) => model.name.trim().toLowerCase()))
      const createdModels: ModelInfo[] = []
      let skipped = 0

      for (const item of items) {
        const identifier = item.model_identifier
        const exists =
          models.some(
            (model) => model.api_provider === providerName && model.model_identifier === identifier
          ) || createdModels.some((model) => model.model_identifier === identifier)
        if (exists) {
          skipped += 1
          continue
        }
        const desiredName = item.name.trim() || identifier.trim()
        const name = allocateBatchModelName(desiredName, providerName, usedNames)
        usedNames.add(name.toLowerCase())
        createdModels.push(createCleanBatchModel(providerName, item, name))
      }

      if (createdModels.length === 0) return { added: 0, skipped }

      const nextModels = [...models, ...createdModels]
      try {
        setSaving(true)
        await persistModelConfigDraft(nextModels, taskConfig)
        return { added: createdModels.length, skipped }
      } finally {
        setSaving(false)
      }
    },
    [models, persistModelConfigDraft, taskConfig]
  )

  // 保存模型编辑
  const handleSaveEdit = useCallback(
    async (newProvider?: APIProvider | null) => {
      if (!editingModel) return

      // 验证必填项
      const errors: ModelFormErrors = {}
      if (!editingModel.name?.trim()) {
        errors.name = '请输入模型名称'
      } else {
        // 检查名称是否与现有模型重复
        const isDuplicate = models.some((m, index) => {
          // 编辑时排除自身
          if (editingIndex !== null && index === editingIndex) {
            return false
          }
          return m.name.trim().toLowerCase() === editingModel.name.trim().toLowerCase()
        })
        if (isDuplicate) {
          errors.name = '模型名称已存在，请使用其他名称'
        }
      }
      if (!editingModel.api_provider?.trim()) {
        errors.api_provider = '请选择 API 提供商'
      }
      if (!editingModel.model_identifier?.trim()) {
        errors.model_identifier = '请输入模型标识符'
      }
      if (newProvider && !newProvider.api_key.trim()) errors.api_provider = '请输入 API Key'
      if (
        newProvider &&
        apiProviders.some((p) => p.name.toLowerCase() === newProvider.name.toLowerCase())
      ) {
        errors.api_provider = '厂商名称已存在，请重新选择提供商'
      }
      const pricePeriodsError = validatePricePeriods(editingModel.price_periods)
      if (pricePeriodsError) errors.price_periods = pricePeriodsError
      const priceExcludedDatesError = validatePriceExcludedDates(editingModel.price_excluded_dates)
      if (priceExcludedDatesError) errors.price_excluded_dates = priceExcludedDatesError

      if (Object.keys(errors).length > 0) {
        setFormErrors(errors)
        return
      }

      // 清除错误状态
      setFormErrors({})

      const modelToSave = serializeModel(editingModel)

      let newModels: ModelInfo[]
      const oldModelName = editingIndex === null ? null : models[editingIndex].name

      if (editingIndex !== null) {
        newModels = [...models]
        newModels[editingIndex] = modelToSave
      } else {
        newModels = [...models, modelToSave]
      }

      // 如果模型名称发生变化，更新任务配置中对该模型的引用
      const modelRenamed = oldModelName !== null && oldModelName !== modelToSave.name
      let newTaskConfig = taskConfig
      if (modelRenamed && taskConfig) {
        const updateModelList = (list: string[]): string[] => {
          return list.map((name) => (name === oldModelName ? modelToSave.name : name))
        }

        newTaskConfig = {}
        for (const [key, task] of Object.entries(taskConfig)) {
          newTaskConfig[key] =
            key === 'web_search'
              ? task
              : { ...task, model_list: updateModelList(task?.model_list || []) }
        }
      }

      try {
        setSaving(true)
        // 模型名称与任务引用必须在同一次写入中保存，避免热重载读到不一致的中间状态。
        await persistModelConfigDraft(
          newModels,
          newTaskConfig,
          newProvider ? [...apiProviders, newProvider] : undefined,
          modelRenamed ? { [oldModelName]: modelToSave.name } : undefined
        )
        setEditDialogOpen(false)
        setEditingModel(null)
        setEditingIndex(null)
        toast({
          title: editingIndex !== null ? '模型已更新' : '模型已添加',
          description: modelRenamed ? '模型名称及任务引用已同步保存' : '模型配置已保存',
        })
      } catch (error) {
        console.error('保存模型配置失败:', error)
        toast({
          title: '保存失败',
          description: (error as Error).message,
          variant: 'destructive',
        })
      } finally {
        setSaving(false)
      }
    },
    [apiProviders, editingIndex, editingModel, models, persistModelConfigDraft, taskConfig, toast]
  )

  // 写入成功后才更新列表。保存期间保持弹窗打开，避免下一次编辑取到旧列表。
  const handleProviderDialogOpenChange = useCallback(
    (open: boolean) => {
      if (!saving) setProviderDialogOpen(open)
    },
    [saving]
  )

  const handleEditDialogClose = useCallback(
    (open: boolean) => {
      if (saving) return
      if (!open && editingModel) {
        // 关闭时填充默认值
        const updatedModel = {
          ...editingModel,
          price_in: editingModel.price_in ?? 0,
          price_out: editingModel.price_out ?? 0,
        }
        setEditingModel(updatedModel)
      }
      setEditDialogOpen(open)
    },
    [editingModel, saving]
  )

  // 打开删除确认对话框
  const openDeleteDialog = useCallback((index: number) => {
    setDeletingIndex(index)
    setDeleteDialogOpen(true)
  }, [])

  // 确认删除模型
  const handleConfirmDelete = useCallback(() => {
    if (deletingIndex !== null) {
      const { models: newModels, taskConfig: nextTaskConfig } = removeModelsAndTaskReferences(
        models,
        taskConfig,
        models.filter((_, i) => i === deletingIndex)
      )
      setModels(newModels)
      setTaskConfig(nextTaskConfig)
      // 重新检查任务配置问题
      checkTaskConfigIssues(nextTaskConfig, newModels)
      toast({
        title: '删除成功',
        description: '配置将在 2 秒后自动保存',
      })
    }
    setDeleteDialogOpen(false)
    setDeletingIndex(null)
  }, [
    checkTaskConfigIssues,
    deletingIndex,
    models,
    removeModelsAndTaskReferences,
    setModels,
    taskConfig,
    toast,
  ])

  const openProviderDeleteDialog = (index: number) => {
    setProviderDeletion({ name: apiProviders[index].name, confirmImpact: false })
  }

  const cancelProviderDelete = () => {
    if (!saving) setProviderDeletion(null)
  }

  const affectedModels = providerDeletion
    ? models.filter((model) => model.api_provider === providerDeletion.name)
    : []

  const handleConfirmProviderDelete = async () => {
    if (!providerDeletion) return
    if (affectedModels.length && !providerDeletion.confirmImpact) {
      setProviderDeletion({ ...providerDeletion, confirmImpact: true })
      return
    }

    try {
      setSaving(true)
      await saveProviders(
        apiProviders.filter((provider) => provider.name !== providerDeletion.name),
        affectedModels
      )
      setProviderDeletion(null)
      toast({
        title: '删除成功',
        description: affectedModels.length
          ? `已删除 1 个提供商和 ${affectedModels.length} 个关联模型`
          : '提供商已从列表中移除',
      })
    } catch (error) {
      toast({
        title: '删除失败',
        description: (error as Error).message,
        variant: 'destructive',
      })
    } finally {
      setSaving(false)
    }
  }

  // ---- 提供商连接测试 ----
  const handleTestProviderConnection = useCallback(
    async (providerName: string) => {
      setTestingProviders((prev) => new Set(prev).add(providerName))
      try {
        const testResult = await testProviderConnection(providerName)
        setTestResults((prev) => new Map(prev).set(providerName, testResult))
        if (testResult.network_ok && testResult.api_key_valid !== false) {
          toast({
            title: testResult.api_key_valid === true ? '连接正常' : '网络连接正常',
            description: `${providerName} 可以访问 (${testResult.latency_ms}ms)`,
          })
        } else {
          toast({
            title: testResult.network_ok ? '连接正常但 Key 无效' : '连接失败',
            description: testResult.error || `${providerName} API Key 无效或无法连接`,
            variant: 'destructive',
          })
        }
      } catch (error) {
        toast({
          title: '测试失败',
          description: (error as Error).message,
          variant: 'destructive',
        })
      } finally {
        setTestingProviders((prev) => {
          const next = new Set(prev)
          next.delete(providerName)
          return next
        })
      }
    },
    [toast]
  )

  const handleTestAllProviderConnections = useCallback(async () => {
    for (const provider of apiProviders) {
      await handleTestProviderConnection(provider.name)
    }
  }, [apiProviders, handleTestProviderConnection])

  const handleTestModelCapability = useCallback(
    async (modelName: string) => {
      setTestingModels((prev) => new Set(prev).add(modelName))
      try {
        const testResult = await testModelCapability(modelName)
        setModelTestResults((prev) => new Map(prev).set(modelName, testResult))
        if (testResult.success) {
          toast({
            title: '模型测试通过',
            description: `${modelName} ${testResult.test_kind === 'replyer' ? '已完成模拟 replyer 回复测试' : `已完成文本${testResult.visual_tested ? '、视觉' : ''}与工具调用测试`} (${testResult.latency_ms != null ? `${(testResult.latency_ms / 1000).toFixed(2)}s` : '-'})`,
            duration: 8000,
            action: buildModelTestDetailAction(testResult),
          })
        } else {
          toast({
            title:
              testResult.test_kind === 'replyer'
                ? '回复测试未通过'
                : testResult.tool_call_ok
                  ? '模型响应异常'
                  : '工具调用未通过',
            description: `${modelName} 未通过模型能力测试，请点击“详情”查看完整错误信息`,
            variant: 'destructive',
            duration: 10000,
            action: buildModelTestDetailAction(testResult),
          })
        }
      } catch (error) {
        toast({
          title: '模型测试失败',
          description: (error as Error).message,
          variant: 'destructive',
        })
      } finally {
        setTestingModels((prev) => {
          const next = new Set(prev)
          next.delete(modelName)
          return next
        })
      }
    },
    [buildModelTestDetailAction, toast]
  )

  // ---- 模型批量选择 ----
  // 过滤模型列表（搜索）
  const filteredModels = useMemo(
    () =>
      models.filter((model) => {
        if (modelProviderFilter && model.api_provider !== modelProviderFilter) return false
        if (!searchQuery) return true
        const query = searchQuery.toLowerCase()
        return (
          model.name.toLowerCase().includes(query) ||
          model.model_identifier.toLowerCase().includes(query) ||
          model.api_provider.toLowerCase().includes(query)
        )
      }),
    [modelProviderFilter, models, searchQuery]
  )

  useEffect(() => {
    setPage(1)
    setSelectedModels(new Set())
  }, [modelProviderFilter, searchQuery])

  const toggleModelSelection = useCallback((name: string) => {
    setSelectedModels((prev) => {
      const newSelected = new Set(prev)
      if (newSelected.has(name)) {
        newSelected.delete(name)
      } else {
        newSelected.add(name)
      }
      return newSelected
    })
  }, [])

  // 全选只作用于当前筛选出的模型。
  const toggleSelectAll = useCallback(
    (shown: ModelInfo[] = filteredModels) => {
      setSelectedModels((selected) =>
        shown.every((model) => selected.has(model.name))
          ? new Set()
          : new Set(shown.map((model) => model.name))
      )
    },
    [filteredModels]
  )

  // 打开批量删除确认对话框
  const openBatchDeleteDialog = useCallback(() => {
    if (selectedModels.size === 0) {
      toast({
        title: '提示',
        description: '请先选择要删除的模型',
        variant: 'default',
      })
      return
    }
    setBatchDeleteDialogOpen(true)
  }, [selectedModels, toast])

  // 确认批量删除
  const handleConfirmBatchDelete = useCallback(() => {
    const deletedCount = selectedModels.size
    const { models: newModels, taskConfig: nextTaskConfig } = removeModelsAndTaskReferences(
      models,
      taskConfig,
      models.filter((model) => selectedModels.has(model.name))
    )
    setModels(newModels)
    setTaskConfig(nextTaskConfig)
    // 重新检查任务配置问题
    checkTaskConfigIssues(nextTaskConfig, newModels)
    setSelectedModels(new Set())
    setBatchDeleteDialogOpen(false)
    toast({
      title: '批量删除成功',
      description: `已删除 ${deletedCount} 个模型，配置将在 2 秒后自动保存`,
    })
  }, [
    checkTaskConfigIssues,
    models,
    removeModelsAndTaskReferences,
    selectedModels,
    setModels,
    taskConfig,
    toast,
  ])

  // ---- 任务配置更新（与 embedding 警告协调）----
  const updateTaskConfig = useCallback(
    (taskName: string, field: keyof TaskConfig, value: string[] | number | string) => {
      if (!taskConfig) return

      // 检测 embedding 模型列表变化：有变化则交由 useEmbeddingWarning 拦截弹警告
      if (taskName === 'embedding' && field === 'model_list' && Array.isArray(value)) {
        const intercepted = detectEmbeddingChange(field, value)
        if (intercepted) {
          return
        }
      }

      // 正常更新配置
      const newTaskConfig = {
        ...taskConfig,
        [taskName]: {
          ...taskConfig[taskName],
          [field]: value,
        },
      }
      setTaskConfig(newTaskConfig)

      // 重新检查任务配置问题
      checkTaskConfigIssues(newTaskConfig, models)

      // 如果是 embedding 模型列表，更新 previous ref
      if (taskName === 'embedding' && field === 'model_list' && Array.isArray(value)) {
        setPreviousEmbedding(value)
      }
    },
    [checkTaskConfigIssues, detectEmbeddingChange, models, setPreviousEmbedding, taskConfig]
  )

  // ---- 分页 ----
  const totalPages = Math.ceil(filteredModels.length / pageSize)
  const paginatedModels = useMemo(
    () => filteredModels.slice((page - 1) * pageSize, page * pageSize),
    [filteredModels, page, pageSize]
  )

  // 页码跳转
  const handleJumpToPage = useCallback(() => {
    const targetPage = parseInt(jumpToPage)
    if (targetPage >= 1 && targetPage <= totalPages) {
      setPage(targetPage)
      setJumpToPage('')
    }
  }, [jumpToPage, totalPages])

  // 检查模型是否被任务使用
  const isModelUsed = useCallback(
    (modelName: string): boolean => (taskUsageMap.get(modelName)?.length ?? 0) > 0,
    [taskUsageMap]
  )

  const saveWebConfig = useCallback(
    async (next: WebSearchConfig) => {
      // 与模型自动保存共用写入队列，避免整份配置保存覆盖联网服务的修改。
      await enqueueConfigWrite(async () => {
        await updateModelConfig({ web: next })
        setWebConfig(next)
      })
    },
    [enqueueConfigWrite, updateModelConfig]
  )

  return {
    // 草稿态
    webConfig,
    saveWebConfig,
    models,
    providers,
    apiProviders,
    modelNames,
    taskConfig,
    taskConfigSchema,
    // 加载 / 保存
    loading,
    loadError,
    saving,
    autoSaving,
    hasUnsavedChanges,
    activeConfigVersion,
    configVersions,
    versionsLoading,
    switchingConfigVersion,
    creatingConfigVersion,
    loadConfig,
    loadConfigVersions,
    saveConfig,
    handleCreateConfigVersion,
    handleSwitchConfigVersion,
    handleDeleteConfigVersion,
    // 任务配置问题
    configWarnings,
    invalidModelRefs,
    emptyTasks,
    handleRemoveInvalidRefs,
    // 模型编辑
    editDialogOpen,
    editingModel,
    setEditingModel,
    editingIndex,
    formErrors,
    setFormErrors,
    openEditDialog,
    handleSaveEdit,
    handleBatchAddModels,
    handleEditDialogClose,
    deleteDialogOpen,
    setDeleteDialogOpen,
    deletingIndex,
    openDeleteDialog,
    handleConfirmDelete,
    getProviderConfig,
    // 提供商编辑
    providerDialogOpen,
    handleProviderDialogOpenChange,
    editingProvider,
    editingProviderIndex,
    openProviderDialog,
    handleSaveProviderEdit,
    handleConfigureMaiReplier,
    providerDeletion,
    affectedModels,
    openProviderDeleteDialog,
    handleConfirmProviderDelete,
    cancelProviderDelete,
    // 连接测试
    testingProviders,
    testResults,
    handleTestProviderConnection,
    handleTestAllProviderConnections,
    testingModels,
    modelTestResults,
    selectedModelTestResult,
    setSelectedModelTestResult,
    handleTestModelCapability,
    // 模型批量
    selectedModels,
    setSelectedModels,
    toggleModelSelection,
    toggleSelectAll,
    batchDeleteDialogOpen,
    setBatchDeleteDialogOpen,
    openBatchDeleteDialog,
    handleConfirmBatchDelete,
    // 任务配置
    updateTaskConfig,
    // 搜索 / 分页
    searchQuery,
    setSearchQuery,
    modelProviderFilter,
    setModelProviderFilter,
    filteredModels,
    paginatedModels,
    page,
    setPage,
    pageSize,
    setPageSize,
    jumpToPage,
    setJumpToPage,
    handleJumpToPage,
    isModelUsed,
    providerSnapshot,
    taskUsageMap,
    // embedding 警告
    embeddingWarning,
  }
}
