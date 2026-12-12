/**
 * useModelConfig —— Model 配置页面核心领域 hook（页面逻辑下沉）。
 *
 * 把 model.tsx 的状态机整体收编：models / apiProviders / model_task_config 三份「可编辑草稿」，
 * 以及围绕它们的加载（loadConfig）、手动保存（saveConfig）、模型/提供商 CRUD、搜索/分页/批量、
 * 表单校验、任务配置问题检查、提供商连接测试、提供商删除级联移除关联模型等全部编排。
 *
 * 设计判断：
 * - 不引入 useQuery —— 这三份是加载进本地态、autosave 回写的草稿，不是只读服务端态；
 *   保留「加载→本地草稿」与 updateModelConfig/Section 写回。
 * - models / providers / taskConfig / save 高度耦合（provider 删除连带删模型跨三份状态、
 *   手动保存需要三者），故合并为一个核心 hook，避免互相回调的脆弱接口。
 * - embedding 换模型警告单独收进 useEmbeddingWarning（usePendingOperation 包装），
 *   本 hook 通过 applyEmbeddingUpdate / detectChange 与其协调。
 */
import {
  createElement,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from 'react'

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
  updateModelConfigSection as saveModelSection,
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
import type { APIProvider, DeleteConfirmState } from '../../modelProvider/types'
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

interface ProviderSaveBarrierCheckpoint {
  generation: number
  sourceSnapshot: string
  targetSnapshot: string
}

interface ConfigDraftPersistResult {
  applyModels: boolean
  applyProviders: boolean
  applyTaskConfig: boolean
}

export function useModelConfig() {
  const { toast } = useToast()
  const [configWarnings, setConfigWarnings] = useState<string[]>([])
  const sharedRevision = useRef<string | undefined>(undefined)
  const taskRevision = useRef<string | undefined>(undefined)
  const recordSave = useCallback((result: Record<string, unknown>, wroteTasks: boolean) => {
    if (typeof result.catalog_revision === 'string')
      sharedRevision.current = result.catalog_revision
    // 保存价格等公共设置时，页面上的任务草稿仍基于原来的分工版本。
    if (wroteTasks && typeof result.task_revision === 'string')
      taskRevision.current = result.task_revision
    setConfigWarnings((result.warnings as string[] | undefined) ?? [])
  }, [])
  const updateModelConfig = useCallback(
    async (changes: Record<string, unknown>) => {
      const wroteTasks = 'model_task_config' in changes
      const data = wroteTasks ? { ...changes, _task_revision: taskRevision.current } : changes
      const result = await saveModelConfig(data, sharedRevision.current)
      recordSave(result, wroteTasks)
    },
    [recordSave]
  )
  const updateModelConfigSection = useCallback(
    async (section: string, data: unknown) => {
      const wroteTasks = section === 'model_task_config'
      const result = await saveModelSection(
        section,
        data,
        sharedRevision.current,
        wroteTasks ? taskRevision.current : undefined
      )
      recordSave(result, wroteTasks)
    },
    [recordSave]
  )

  // ---- 三份可编辑草稿 + 派生态 ----
  const [models, setModelList] = useState<ModelInfo[]>([])
  const [providers, setProviders] = useState<string[]>([])
  const [providerConfigs, setProviderConfigs] = useState<ProviderConfig[]>([])
  const [apiProviders, setApiProviders] = useState<APIProvider[]>([])
  const modelNames = useMemo(() => models.map((model) => model.name), [models])
  const [taskConfig, setTaskConfig] = useState<ModelTaskConfig | null>(null)
  const [webConfig, setWebConfig] = useState<WebSearchConfig>(() => readWebSearchConfig(undefined))

  // ---- 加载 / 保存状态 ----
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  const [modelAutoSaving, setModelAutoSaving] = useState(false)
  const [providerAutoSaving, setProviderAutoSaving] = useState(false)
  const [modelHasUnsavedChanges, setModelHasUnsavedChanges] = useState(false)
  const [providerHasUnsavedChanges, setProviderHasUnsavedChanges] = useState(false)
  const autoSaving = modelAutoSaving || providerAutoSaving
  const hasUnsavedChanges = modelHasUnsavedChanges || providerHasUnsavedChanges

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
  const [providerDeleteDialogOpen, setProviderDeleteDialogOpen] = useState(false)
  const [deletingProviderIndex, setDeletingProviderIndex] = useState<number | null>(null)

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

  // ---- 提供商删除级联确认 ----
  const [deleteConfirmState, setDeleteConfirmState] = useState<DeleteConfirmState>({
    isOpen: false,
    providersToDelete: [],
    affectedModels: [],
    pendingProviders: [],
    context: 'auto',
    oldProviders: [],
  })

  // ---- schema / 任务配置问题检查 ----
  const [taskConfigSchema, setTaskConfigSchema] = useState<ConfigSchema | null>(null)
  const taskConfigSchemaRef = useRef<ConfigSchema | null>(null)
  const [invalidModelRefs, setInvalidModelRefs] = useState<
    { taskName: string; invalidModels: string[] }[]
  >([])
  const [emptyTasks, setEmptyTasks] = useState<string[]>([])

  // ---- provider 自动保存定时器 / 快照 ----
  const providerAutoSaveTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const isMountedRef = useRef(true)
  const providersSnapshotRef = useRef<string | null>(null)
  const latestProvidersSnapshotRef = useRef('')
  const providerGenerationRef = useRef(0)
  const providerSaveCountRef = useRef(0)
  const configWriteChainRef = useRef<Promise<void>>(Promise.resolve())
  const providerSnapshotText = useMemo(
    () => JSON.stringify(apiProviders.map(cleanProviderData)),
    [apiProviders]
  )
  useLayoutEffect(() => {
    latestProvidersSnapshotRef.current = providerSnapshotText
  }, [providerSnapshotText])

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
    saveSection: updateModelConfigSection,
    saveChanges: updateModelConfig,
    onSavingChange: setModelAutoSaving,
    onUnsavedChange: setModelHasUnsavedChanges,
    onSaveError: handleAutoSaveError,
  })

  const cancelProviderAutoSaveTimer = useCallback(() => {
    if (providerAutoSaveTimerRef.current) {
      clearTimeout(providerAutoSaveTimerRef.current)
      providerAutoSaveTimerRef.current = null
    }
  }, [])

  const prepareProviderSaveBarrier = useCallback(
    (nextProviders: APIProvider[]): ProviderSaveBarrierCheckpoint => {
      cancelProviderAutoSaveTimer()
      return {
        generation: providerGenerationRef.current,
        sourceSnapshot: latestProvidersSnapshotRef.current,
        targetSnapshot: JSON.stringify(nextProviders.map(cleanProviderData)),
      }
    },
    [cancelProviderAutoSaveTimer]
  )

  const commitProviderSaveBarrier = useCallback(
    (checkpoint: ProviderSaveBarrierCheckpoint): boolean => {
      providersSnapshotRef.current = checkpoint.targetSnapshot
      const applyProviders =
        checkpoint.generation === providerGenerationRef.current &&
        checkpoint.sourceSnapshot === latestProvidersSnapshotRef.current

      if (applyProviders) {
        latestProvidersSnapshotRef.current = checkpoint.targetSnapshot
      }
      setProviderHasUnsavedChanges(latestProvidersSnapshotRef.current !== checkpoint.targetSnapshot)
      return applyProviders
    },
    []
  )

  const updateProviderSavingCount = useCallback((delta: number) => {
    providerSaveCountRef.current += delta
    setProviderAutoSaving(providerSaveCountRef.current > 0)
  }, [])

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
  const loadConfig = useCallback(async () => {
    try {
      setLoading(true)
      // 用 allSettled：模型配置为必需，schema 为可选，二者失败互不影响
      const [result, schemaResult, versionsResult] = await Promise.allSettled([
        getModelConfigCached(),
        getModelConfigSchema(),
        getModelConfigVersions(),
      ])
      if (result.status !== 'fulfilled') {
        toast({
          title: '加载失败',
          description: result.reason instanceof Error ? result.reason.message : '加载模型配置失败',
          variant: 'destructive',
        })
        setLoading(false)
        return
      }
      const config = result.value
      const shared = config._shared_catalog as { revision: string } | undefined
      sharedRevision.current = shared?.revision
      taskRevision.current = config._task_revision as string | undefined
      setConfigWarnings((config._warnings as string[] | undefined) ?? [])
      setWebConfig(readWebSearchConfig(config.web))
      const modelList = (config.models as ModelInfo[]) || []
      for (const model of modelList) {
        if (!['llm', 'embedding', 'image_embedding', 'asr', 'tts'].includes(model.model_type)) {
          throw new Error(`模型 ${model.name} 缺少或包含无效的 model_type，请检查配置升级是否完成`)
        }
      }
      setModels(modelList)

      const providerList = (config.api_providers as ProviderConfig[]) || []
      setProviders(providerList.map((p) => p.name))
      setProviderConfigs(providerList)
      setApiProviders(providerList.map((provider) => cleanProviderData(provider as APIProvider)))
      const providersSnapshot = JSON.stringify(
        providerList.map((provider) => cleanProviderData(provider as APIProvider))
      )
      providersSnapshotRef.current = providersSnapshot
      latestProvidersSnapshotRef.current = providersSnapshot
      providerGenerationRef.current += 1

      const taskConf = (config.model_task_config as ModelTaskConfig) || null
      setTaskConfig(taskConf)
      resetSnapshots(modelList, taskConf)

      // 解析 model_task_config 的 schema
      const nextTaskConfigSchema =
        schemaResult.status === 'fulfilled'
          ? (schemaResult.value.nested?.model_task_config ?? null)
          : null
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

      // 初始化上一次的 embedding 模型列表
      const embeddingModels = taskConf?.embedding?.model_list || []
      setPreviousEmbedding(embeddingModels)
      setModelHasUnsavedChanges(false)
      setProviderHasUnsavedChanges(false)
      initialLoadRef.current = false
    } catch (error) {
      console.error('加载配置失败:', error)
    } finally {
      setLoading(false)
    }
  }, [
    initialLoadRef,
    checkTaskConfigIssues,
    resetSnapshots,
    setModels,
    setPreviousEmbedding,
    toast,
  ])

  // 初始加载
  useEffect(() => {
    loadConfig()
  }, [loadConfig])

  const providerSnapshot = useMemo(() => {
    const configs = new Map<string, ProviderConfig>()
    for (const provider of providerConfigs) {
      configs.set(provider.name, provider)
    }
    const apis = new Map<string, { provider: APIProvider; index: number }>()
    apiProviders.forEach((provider, index) => {
      apis.set(provider.name, { provider, index })
    })
    return { configs, apis }
  }, [apiProviders, providerConfigs])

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
      providerSnapshot.configs.get(providerName),
    [providerSnapshot]
  )

  // ---- 提供商状态同步 / 级联删除 ----
  const syncProviderState = useCallback((nextProviders: APIProvider[]) => {
    const cleanedProviders = nextProviders.map(cleanProviderData)
    setApiProviders(cleanedProviders)
    setProviders(cleanedProviders.map((provider) => provider.name))
    setProviderConfigs(
      cleanedProviders.map((provider) => ({
        name: provider.name,
        base_url: provider.base_url,
        api_key: provider.api_key,
        client_type: provider.client_type,
        default_headers: provider.default_headers,
        max_retry: provider.max_retry,
        timeout: provider.timeout,
        retry_interval: provider.retry_interval,
      }))
    )
  }, [])

  const removeModelsAndTaskReferences = useCallback(
    (
      sourceModels: ModelInfo[],
      sourceTaskConfig: ModelTaskConfig | null,
      removedModels: unknown[]
    ) => {
      const removedModelNames = new Set(
        removedModels
          .map((model) =>
            typeof model === 'object' && model !== null && 'name' in model
              ? String((model as Record<string, unknown>).name)
              : ''
          )
          .filter(Boolean)
      )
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

  const checkDeleteProviderImpact = useCallback(
    async (nextProviders: APIProvider[], context: 'auto' | 'manual' = 'auto') => {
      const oldProviderNames = new Set(apiProviders.map((provider) => provider.name))
      const nextProviderNames = new Set(nextProviders.map((provider) => provider.name))
      const deletedProviders = Array.from(oldProviderNames).filter(
        (name) => !nextProviderNames.has(name)
      )

      if (deletedProviders.length === 0) {
        return { shouldProceed: true }
      }

      const affectedModels = models.filter((model) => deletedProviders.includes(model.api_provider))
      if (affectedModels.length === 0) {
        return { shouldProceed: true }
      }

      setDeleteConfirmState({
        isOpen: true,
        providersToDelete: deletedProviders,
        affectedModels,
        pendingProviders: nextProviders,
        context,
        oldProviders: [...apiProviders],
      })
      return { shouldProceed: false }
    },
    [apiProviders, models]
  )

  const persistModelConfigDraft = useCallback(
    async (
      nextModels: ModelInfo[],
      nextTaskConfig: ModelTaskConfig | null,
      nextApiProviders: APIProvider[],
      renames?: Record<string, string>
    ): Promise<ConfigDraftPersistResult> => {
      const modelCheckpoint = prepareSaveBarrier(nextModels, nextTaskConfig)
      const providerCheckpoint = prepareProviderSaveBarrier(nextApiProviders)

      const changes = modelCheckpoint.changes
      if (
        providerCheckpoint.targetSnapshot !== providersSnapshotRef.current ||
        providerSaveCountRef.current > 0
      ) {
        changes.api_providers = nextApiProviders.map(cleanProviderData)
      }
      if (renames) changes._model_renames = renames

      // 与自动保存共用队列。跨小节的修改一次提交，未编辑的分工和提供商不随旧草稿回写。
      await enqueueConfigWrite(async () => {
        if (Object.keys(changes).length) await updateModelConfig(changes)
      })

      const modelCommit = commitSaveBarrier(modelCheckpoint)
      const applyProviders = commitProviderSaveBarrier(providerCheckpoint)
      return {
        applyModels: modelCommit.applyModels,
        applyProviders,
        applyTaskConfig: modelCommit.applyTaskConfig,
      }
    },
    [
      commitProviderSaveBarrier,
      commitSaveBarrier,
      enqueueConfigWrite,
      prepareProviderSaveBarrier,
      prepareSaveBarrier,
      updateModelConfig,
    ]
  )

  const saveProviders = useCallback(
    async (nextProviders: APIProvider[], affectedModels: unknown[] = []) => {
      const cleanedProviders = nextProviders.map(cleanProviderData)
      if (affectedModels.length === 0) {
        // 单独保存提供商，允许先配置提供商再添加模型；模型和任务草稿继续各自自动保存。
        const providerCheckpoint = prepareProviderSaveBarrier(cleanedProviders)
        await enqueueConfigWrite(async () => {
          await updateModelConfigSection('api_providers', cleanedProviders)
        })
        if (commitProviderSaveBarrier(providerCheckpoint)) {
          syncProviderState(cleanedProviders)
        }
        return
      }

      // 级联删除涉及模型和任务引用，变更的小节必须一起写入。
      const { models: nextModels, taskConfig: nextTaskConfig } = removeModelsAndTaskReferences(
        models,
        taskConfig,
        affectedModels
      )

      const persistResult = await persistModelConfigDraft(
        nextModels,
        nextTaskConfig,
        cleanedProviders
      )
      if (persistResult.applyProviders) {
        syncProviderState(cleanedProviders)
      }
      if (persistResult.applyModels) {
        setModels(nextModels)
      }
      if (persistResult.applyTaskConfig) {
        setTaskConfig(nextTaskConfig)
      }
      if (persistResult.applyModels && persistResult.applyTaskConfig) {
        checkTaskConfigIssues(nextTaskConfig, nextModels)
      }
    },
    [
      checkTaskConfigIssues,
      commitProviderSaveBarrier,
      enqueueConfigWrite,
      models,
      persistModelConfigDraft,
      prepareProviderSaveBarrier,
      removeModelsAndTaskReferences,
      setModels,
      syncProviderState,
      taskConfig,
      updateModelConfigSection,
    ]
  )

  const autoSaveProviders = useCallback(
    async (nextProviders: APIProvider[], snapshot: string, generation: number) => {
      if (initialLoadRef.current) return
      if (
        generation !== providerGenerationRef.current ||
        snapshot !== latestProvidersSnapshotRef.current
      ) {
        return
      }

      const { shouldProceed } = await checkDeleteProviderImpact(nextProviders, 'auto')
      if (!shouldProceed) {
        setProviderHasUnsavedChanges(true)
        return
      }
      if (
        generation !== providerGenerationRef.current ||
        snapshot !== latestProvidersSnapshotRef.current
      ) {
        return
      }

      updateProviderSavingCount(1)
      try {
        await enqueueConfigWrite(async () => {
          await updateModelConfigSection('api_providers', nextProviders.map(cleanProviderData))
        })
        if (
          generation === providerGenerationRef.current &&
          snapshot === latestProvidersSnapshotRef.current
        ) {
          providersSnapshotRef.current = snapshot
          setProviderHasUnsavedChanges(false)
        }
      } catch (error) {
        console.error('自动保存提供商失败:', error)
        if (generation === providerGenerationRef.current) {
          toast({
            title: '自动保存失败',
            description: (error as Error).message,
            variant: 'destructive',
          })
          setProviderHasUnsavedChanges(true)
        }
      } finally {
        updateProviderSavingCount(-1)
      }
    },
    [
      checkDeleteProviderImpact,
      enqueueConfigWrite,
      initialLoadRef,
      toast,
      updateModelConfigSection,
      updateProviderSavingCount,
    ]
  )

  // 在定时器清理前标记卸载，让切换页面时的待保存改动立即入队。
  useEffect(() => {
    isMountedRef.current = true
    return () => {
      isMountedRef.current = false
    }
  }, [])

  // 监听 apiProviders 变化，防抖自动保存
  useEffect(() => {
    if (initialLoadRef.current) return
    const snapshot = providerSnapshotText
    if (providersSnapshotRef.current === null) {
      providersSnapshotRef.current = snapshot
      return
    }

    providerGenerationRef.current += 1
    const generation = providerGenerationRef.current
    const dirty = snapshot !== providersSnapshotRef.current || providerSaveCountRef.current > 0
    setProviderHasUnsavedChanges(dirty)
    if (!dirty) return

    providerAutoSaveTimerRef.current = setTimeout(() => {
      providerAutoSaveTimerRef.current = null
      void autoSaveProviders(apiProviders, snapshot, generation)
    }, 2000)

    return () => {
      if (providerAutoSaveTimerRef.current) {
        clearTimeout(providerAutoSaveTimerRef.current)
        providerAutoSaveTimerRef.current = null
        if (!isMountedRef.current) {
          void autoSaveProviders(apiProviders, snapshot, generation)
        }
      }
    }
  }, [apiProviders, autoSaveProviders, initialLoadRef, providerSnapshotText])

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
    return persistModelConfigDraft(models, taskConfig, apiProviders)
  }, [apiProviders, models, persistModelConfigDraft, taskConfig])

  // 保存配置（手动保存）
  const saveConfig = useCallback(async () => {
    try {
      setSaving(true)

      const persistResult = await persistCurrentDraft()
      toast({
        title: '保存成功',
        description: '模型配置已保存',
      })
      if (
        persistResult.applyModels &&
        persistResult.applyProviders &&
        persistResult.applyTaskConfig
      ) {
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
          cancelProviderAutoSaveTimer()
        }
        await enqueueConfigWrite(async () => {
          await switchModelConfigVersion(versionId)
        })
        await loadConfig()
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
      cancelProviderAutoSaveTimer,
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
          const persistResult = await persistModelConfigDraft(nextModels, taskConfig, nextProviders)
          if (persistResult.applyProviders) {
            syncProviderState(nextProviders)
          }
          if (persistResult.applyModels) {
            setModels(nextModels)
          }
          if (persistResult.applyTaskConfig) {
            setTaskConfig(taskConfig)
          }
          if (persistResult.applyModels && persistResult.applyTaskConfig) {
            checkTaskConfigIssues(taskConfig, nextModels)
          }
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
    [
      apiProviders,
      checkTaskConfigIssues,
      models,
      persistModelConfigDraft,
      saveProviders,
      setModels,
      syncProviderState,
      taskConfig,
      toast,
    ]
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
        const nextProviders = [...apiProviders]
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
          nextProviders.push(provider)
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
        const result = await persistModelConfigDraft(nextModels, nextTaskConfig, nextProviders)
        if (result.applyProviders) syncProviderState(nextProviders)
        if (result.applyModels) {
          setModels(nextModels)
        }
        if (result.applyTaskConfig) setTaskConfig(nextTaskConfig)
        if (result.applyModels && result.applyTaskConfig) {
          checkTaskConfigIssues(nextTaskConfig, nextModels)
        }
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
    [
      apiProviders,
      checkTaskConfigIssues,
      models,
      persistModelConfigDraft,
      setModels,
      syncProviderState,
      taskConfig,
      toast,
    ]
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
        const persistResult = await persistModelConfigDraft(nextModels, taskConfig, apiProviders)
        if (persistResult.applyModels) {
          setModels(nextModels)
        }
        if (persistResult.applyTaskConfig) setTaskConfig(taskConfig)
        if (persistResult.applyModels && persistResult.applyTaskConfig) {
          checkTaskConfigIssues(taskConfig, nextModels)
        }
        return { added: createdModels.length, skipped }
      } finally {
        setSaving(false)
      }
    },
    [apiProviders, checkTaskConfigIssues, models, persistModelConfigDraft, setModels, taskConfig]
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
        const nextProviders = newProvider
          ? [...apiProviders, cleanProviderData(newProvider)]
          : apiProviders
        const persistResult = await persistModelConfigDraft(
          newModels,
          newTaskConfig,
          nextProviders,
          modelRenamed ? { [oldModelName]: modelToSave.name } : undefined
        )
        if (newProvider && persistResult.applyProviders) syncProviderState(nextProviders)
        if (persistResult.applyModels) {
          setModels(newModels)
        }
        if (persistResult.applyTaskConfig) {
          setTaskConfig(newTaskConfig)
        }
        if (persistResult.applyModels && persistResult.applyTaskConfig) {
          checkTaskConfigIssues(newTaskConfig, newModels)
        }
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
    [
      apiProviders,
      checkTaskConfigIssues,
      editingIndex,
      editingModel,
      models,
      persistModelConfigDraft,
      setModels,
      syncProviderState,
      taskConfig,
      toast,
    ]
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

  const openProviderDeleteDialog = useCallback((index: number) => {
    setDeletingProviderIndex(index)
    setProviderDeleteDialogOpen(true)
  }, [])

  const handleConfirmProviderDelete = useCallback(async () => {
    if (deletingProviderIndex !== null) {
      const nextProviders = apiProviders.filter((_, index) => index !== deletingProviderIndex)
      const { shouldProceed } = await checkDeleteProviderImpact(nextProviders, 'manual')
      if (shouldProceed) {
        syncProviderState(nextProviders)
        toast({
          title: '删除成功',
          description: '提供商已从列表中移除',
        })
      }
    }
    setProviderDeleteDialogOpen(false)
    setDeletingProviderIndex(null)
  }, [apiProviders, checkDeleteProviderImpact, deletingProviderIndex, syncProviderState, toast])

  const handleConfirmDeleteProviderImpact = useCallback(async () => {
    const isAutoSave = deleteConfirmState.context === 'auto'
    try {
      if (isAutoSave) {
        updateProviderSavingCount(1)
      } else {
        setSaving(true)
      }
      await saveProviders(deleteConfirmState.pendingProviders, deleteConfirmState.affectedModels)
      toast({
        title: '删除成功',
        description: `已删除 ${deleteConfirmState.providersToDelete.length} 个提供商和 ${deleteConfirmState.affectedModels.length} 个关联模型`,
      })
      setDeleteConfirmState({
        isOpen: false,
        providersToDelete: [],
        affectedModels: [],
        pendingProviders: [],
        context: 'auto',
        oldProviders: [],
      })
    } catch (error) {
      toast({
        title: '删除失败',
        description: (error as Error).message,
        variant: 'destructive',
      })
    } finally {
      if (isAutoSave) {
        updateProviderSavingCount(-1)
      } else {
        setSaving(false)
      }
    }
  }, [deleteConfirmState, saveProviders, toast, updateProviderSavingCount])

  const handleCancelDeleteProviderImpact = useCallback(() => {
    const currentSnapshot = providerSnapshotText
    const pendingSnapshot = JSON.stringify(
      deleteConfirmState.pendingProviders.map(cleanProviderData)
    )
    if (deleteConfirmState.oldProviders.length > 0 && currentSnapshot === pendingSnapshot) {
      syncProviderState(deleteConfirmState.oldProviders)
      const restoredSnapshot = JSON.stringify(
        deleteConfirmState.oldProviders.map(cleanProviderData)
      )
      providersSnapshotRef.current = restoredSnapshot
      latestProvidersSnapshotRef.current = restoredSnapshot
      providerGenerationRef.current += 1
      setProviderHasUnsavedChanges(false)
    } else {
      setProviderHasUnsavedChanges(currentSnapshot !== providersSnapshotRef.current)
    }
    setDeleteConfirmState({
      isOpen: false,
      providersToDelete: [],
      affectedModels: [],
      pendingProviders: [],
      context: 'auto',
      oldProviders: [],
    })
  }, [deleteConfirmState, providerSnapshotText, syncProviderState])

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
        await updateModelConfigSection('web', next)
        setWebConfig(next)
      })
    },
    [enqueueConfigWrite, updateModelConfigSection]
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
    providerDeleteDialogOpen,
    setProviderDeleteDialogOpen,
    deletingProviderIndex,
    openProviderDeleteDialog,
    handleConfirmProviderDelete,
    // 级联删除确认
    deleteConfirmState,
    handleConfirmDeleteProviderImpact,
    handleCancelDeleteProviderImpact,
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
