/**
 * useImportQueue —— 长期记忆「导入队列」领域 hook（页面逻辑下沉的样板切片）。
 *
 * 收编导入任务队列相关的服务端状态与交互：
 * - 任务列表（tasks）与导入设置（settings）走 useQuery，仅在导入面板激活时拉取（enabled: active）；
 * - 轮询刷新任务进度：仅在面板激活且存在活跃（运行中/排队中）任务时启用；
 * - 选中任务详情与分块走受 active && detailOpen && selectedImportTaskId 门控的声明式 useQuery；
 * - 队列读失败用 importErrorText 局部呈现，取消/重试写失败仍走全局 toast。
 *
 * 与 useImportForm 共享 settings 查询（同 queryKey 由 React Query 去重），表单侧负责默认值 seed 与别名联动。
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'

import { useQuery, useQueryClient } from '@tanstack/react-query'

import { useToast } from '@/hooks/use-toast'
import {
  cancelMemoryImportTask,
  getMemoryImportSettings,
  getMemoryImportTask,
  getMemoryImportTaskChunks,
  getMemoryImportTasks,
  retryMemoryImportTask,
  type MemoryImportChunkPayload,
  type MemoryImportFilePayload,
  type MemoryImportRetrySummary,
  type MemoryImportSettings,
  type MemoryImportTaskListPayload,
  type MemoryImportTaskPayload,
} from '@/lib/memory-api'

import { IMPORT_CHUNK_PAGE_SIZE, QUEUED_IMPORT_STATUS, RUNNING_IMPORT_STATUS } from '../constants'

export interface UseImportQueueOptions {
  /** 导入面板是否激活；非激活时不拉取、不轮询 */
  active: boolean
  /** 任务详情弹窗是否打开；关闭时不拉取详情与分块（默认 true 以兼容仅测队列 hook 的调用方） */
  detailOpen?: boolean
  /** 重试时构建 overrides 的回调，由表单 hook 提供当前公共参数（拆分前 retry 直接读表单参数） */
  buildRetryOverrides?: () => Record<string, unknown>
}

export interface UseImportQueueResult {
  refreshImportQueue: (silent?: boolean) => Promise<void>
  runningImportTasks: MemoryImportTaskPayload[]
  queuedImportTasks: MemoryImportTaskPayload[]
  recentImportTasks: MemoryImportTaskPayload[]
  selectedImportTaskId: string
  selectImportTask: (taskId: string) => Promise<void>
  importPollInterval: number
  importErrorText: string
  cancelSelectedImportTask: () => Promise<void>
  retrySelectedImportTask: () => Promise<void>
  selectedImportTaskLoading: boolean
  selectedImportTaskResolved: MemoryImportTaskPayload | null | undefined
  selectedImportRetrySummary: MemoryImportRetrySummary | null | undefined
  selectedImportTaskErrorText: string
  selectedImportFiles: MemoryImportFilePayload[]
  selectedImportFileId: string
  selectImportFile: (fileId: string) => Promise<void>
  importChunkTotal: number
  importChunkOffset: number
  moveImportChunkPage: (direction: -1 | 1) => Promise<void>
  canImportChunkPrev: boolean
  canImportChunkNext: boolean
  importChunksLoading: boolean
  selectedImportChunks: MemoryImportChunkPayload[]
  /** 供 useImportForm 在创建任务成功后调用：刷新队列并选中新任务 */
  afterCreated: (taskId: string) => Promise<void>
  /** 外部变更后重新拉取导入任务查询 */
  invalidate: () => void
}

function isImportTaskActive(task: MemoryImportTaskPayload): boolean {
  const status = String(task.status ?? '').trim()
  return RUNNING_IMPORT_STATUS.has(status) || QUEUED_IMPORT_STATUS.has(status)
}

export function useImportQueue({
  active,
  detailOpen = true,
  buildRetryOverrides,
}: UseImportQueueOptions): UseImportQueueResult {
  const { toast } = useToast()
  const queryClient = useQueryClient()

  // 导入设置：仅用于派生轮询间隔；与 useImportForm 共享同一查询缓存
  const settingsQuery = useQuery({
    queryKey: ['memory-import', 'settings'],
    queryFn: () => getMemoryImportSettings(),
    enabled: active,
  })
  const importSettings: MemoryImportSettings = settingsQuery.data?.settings ?? {}
  const importPollInterval = useMemo(
    () => Math.max(200, Number(importSettings.poll_interval_ms ?? 1000)),
    [importSettings.poll_interval_ms]
  )

  const cachedTasksData = queryClient.getQueryData<MemoryImportTaskListPayload>([
    'memory-import',
    'tasks',
  ])
  const hasCachedActiveTasks = (cachedTasksData?.items ?? []).some(isImportTaskActive)

  // 导入任务列表：队列存在活跃任务时按 poll_interval_ms 轮询；空闲时仅在窗口聚焦/页面重现时自动补刷外部任务。
  const tasksQuery = useQuery({
    queryKey: ['memory-import', 'tasks'],
    queryFn: () => getMemoryImportTasks(20),
    enabled: active,
    refetchInterval: active && hasCachedActiveTasks ? importPollInterval : false,
    refetchOnWindowFocus: active ? 'always' : false,
  })
  const { refetch: refetchTasks } = tasksQuery
  const importTasks = useMemo(() => tasksQuery.data?.items ?? [], [tasksQuery.data?.items])

  useEffect(() => {
    if (!active || typeof document === 'undefined') {
      return
    }
    const handleVisibilityChange = () => {
      if (document.visibilityState === 'visible') {
        void refetchTasks()
      }
    }
    document.addEventListener('visibilitychange', handleVisibilityChange)
    return () => {
      document.removeEventListener('visibilitychange', handleVisibilityChange)
    }
  }, [active, refetchTasks])

  const invalidate = useCallback(() => {
    void refetchTasks()
  }, [refetchTasks])

  // 队列读失败：局部 importErrorText 呈现（沿用原 refreshImportQueue 的错误文案语义）
  const [importErrorText, setImportErrorText] = useState('')
  const [selectedImportTaskId, setSelectedImportTaskId] = useState('')
  const [selectedImportFileId, setSelectedImportFileId] = useState('')
  const [importChunkOffset, setImportChunkOffset] = useState(0)

  const silentDetailToastRef = useRef(false)
  const lastHandledDetailErrorAtRef = useRef(0)
  const lastHandledChunksErrorAtRef = useRef(0)
  const detailOpenRef = useRef(detailOpen)
  detailOpenRef.current = detailOpen
  const pendingDetailInvalidateTaskIdRef = useRef('')
  const lastActiveTaskRef = useRef<{ taskId: string; active: boolean } | null>(null)

  // 选中任务摘要与活跃态：统一列表摘要与详情的活跃状态判定，避免任一侧切终态后详情冻结或分块继续轮询
  const selectedImportTaskSummary = useMemo(() => {
    if (!selectedImportTaskId) {
      return null
    }
    return importTasks.find((task) => task.task_id === selectedImportTaskId) ?? null
  }, [importTasks, selectedImportTaskId])

  const detailEnabled = active && detailOpen && Boolean(selectedImportTaskId)
  const selectedTaskSummaryActive = selectedImportTaskSummary
    ? isImportTaskActive(selectedImportTaskSummary)
    : false
  const cachedDetailTask = selectedImportTaskId
    ? queryClient.getQueryData<MemoryImportTaskPayload>([
        'memory-import',
        'task',
        selectedImportTaskId,
      ])
    : undefined
  const selectedTaskDetailActive = cachedDetailTask
    ? isImportTaskActive(cachedDetailTask)
    : selectedTaskSummaryActive
  const selectedTaskActive =
    selectedImportTaskSummary && cachedDetailTask
      ? selectedTaskSummaryActive && selectedTaskDetailActive
      : selectedTaskSummaryActive || selectedTaskDetailActive

  const detailQuery = useQuery({
    queryKey: ['memory-import', 'task', selectedImportTaskId],
    queryFn: async () => {
      const payload = await getMemoryImportTask(selectedImportTaskId, false)
      if (!payload.success || !payload.task) {
        throw new Error(payload.error || '任务不存在')
      }
      return payload.task
    },
    enabled: detailEnabled,
    refetchInterval: detailEnabled && selectedTaskActive ? importPollInterval : false,
  })
  const { refetch: refetchDetail } = detailQuery

  const selectedImportTask = detailEnabled ? (detailQuery.data ?? null) : null
  const selectedImportFiles = useMemo(() => {
    return Array.isArray(selectedImportTask?.files) ? selectedImportTask.files : []
  }, [selectedImportTask?.files])

  const effectiveImportFileId = useMemo(() => {
    if (!detailEnabled || selectedImportFiles.length === 0) {
      return ''
    }
    if (
      selectedImportFileId &&
      selectedImportFiles.some((file) => file.file_id === selectedImportFileId)
    ) {
      return selectedImportFileId
    }
    return String(selectedImportFiles[0]?.file_id ?? '')
  }, [detailEnabled, selectedImportFileId, selectedImportFiles])

  const chunksEnabled = detailEnabled && Boolean(effectiveImportFileId)

  const chunksQuery = useQuery({
    queryKey: [
      'memory-import',
      'task-chunks',
      selectedImportTaskId,
      effectiveImportFileId,
      importChunkOffset,
      IMPORT_CHUNK_PAGE_SIZE,
    ],
    queryFn: async () => {
      const payload = await getMemoryImportTaskChunks(
        selectedImportTaskId,
        effectiveImportFileId,
        importChunkOffset,
        IMPORT_CHUNK_PAGE_SIZE
      )
      if (!payload.success) {
        throw new Error(payload.error || '加载分块详情失败')
      }
      return payload
    },
    enabled: chunksEnabled,
    refetchInterval: chunksEnabled && selectedTaskActive ? importPollInterval : false,
  })
  const { refetch: refetchChunks } = chunksQuery

  // 选中任务由活跃态进入终态时，强制对详情与分块做最后一次补拉，保证弹窗与分块停在最终状态
  useEffect(() => {
    if (!active || !selectedImportTaskId) {
      lastActiveTaskRef.current = null
      return
    }
    const previous = lastActiveTaskRef.current
    lastActiveTaskRef.current = { taskId: selectedImportTaskId, active: selectedTaskActive }
    if (previous?.taskId !== selectedImportTaskId || !previous.active || selectedTaskActive) {
      return
    }
    if (detailEnabled) {
      void refetchDetail()
      if (chunksEnabled) {
        void refetchChunks()
      }
    }
    if (selectedTaskSummaryActive) {
      void refetchTasks()
    }
  }, [
    active,
    chunksEnabled,
    detailEnabled,
    refetchChunks,
    refetchDetail,
    refetchTasks,
    selectedImportTaskId,
    selectedTaskActive,
    selectedTaskSummaryActive,
  ])

  // 当通过 openTaskDetail 打开已选中的任务详情弹窗时，在 detailOpen 真正生效后刷新缓存
  useEffect(() => {
    if (!active || !detailOpen || !selectedImportTaskId) {
      return
    }
    if (pendingDetailInvalidateTaskIdRef.current !== selectedImportTaskId) {
      return
    }
    pendingDetailInvalidateTaskIdRef.current = ''
    const detailState = queryClient.getQueryState(['memory-import', 'task', selectedImportTaskId])
    if (detailState && detailState.dataUpdatedAt > 0) {
      void Promise.all([
        queryClient.invalidateQueries({ queryKey: ['memory-import', 'task', selectedImportTaskId] }),
        queryClient.invalidateQueries({
          queryKey: ['memory-import', 'task-chunks', selectedImportTaskId],
        }),
      ])
    }
  }, [active, detailOpen, queryClient, selectedImportTaskId])

  // 任务列表查询失败时同步到局部错误文案；恢复成功后清除
  const tasksError = tasksQuery.error
  useEffect(() => {
    if (tasksError) {
      setImportErrorText(tasksError instanceof Error ? tasksError.message : '刷新导入任务失败')
      return
    }
    if (tasksQuery.isSuccess && !detailQuery.error && !chunksQuery.error) {
      setImportErrorText('')
    }
  }, [chunksQuery.error, detailQuery.error, tasksError, tasksQuery.isSuccess])

  // 详情查询失败时同步错误文案并按需提示 toast
  useEffect(() => {
    if (!detailEnabled || !detailQuery.error || detailQuery.errorUpdatedAt === 0) {
      return
    }
    if (lastHandledDetailErrorAtRef.current === detailQuery.errorUpdatedAt) {
      return
    }
    lastHandledDetailErrorAtRef.current = detailQuery.errorUpdatedAt
    const message =
      detailQuery.error instanceof Error ? detailQuery.error.message : '加载导入任务详情失败'
    setImportErrorText(message)
    if (!silentDetailToastRef.current) {
      toast({
        title: '加载导入任务详情失败',
        description: message,
        variant: 'destructive',
      })
    }
  }, [detailEnabled, detailQuery.error, detailQuery.errorUpdatedAt, toast])

  // 分块查询失败时同步错误文案并按需提示 toast
  useEffect(() => {
    if (!chunksEnabled || !chunksQuery.error || chunksQuery.errorUpdatedAt === 0) {
      return
    }
    if (lastHandledChunksErrorAtRef.current === chunksQuery.errorUpdatedAt) {
      return
    }
    lastHandledChunksErrorAtRef.current = chunksQuery.errorUpdatedAt
    const message =
      chunksQuery.error instanceof Error ? chunksQuery.error.message : '加载分块详情失败'
    setImportErrorText(message)
    if (!silentDetailToastRef.current) {
      toast({
        title: '加载分块详情失败',
        description: message,
        variant: 'destructive',
      })
    }
  }, [chunksEnabled, chunksQuery.error, chunksQuery.errorUpdatedAt, toast])

  // 任务加载后若未选中任务则自动选第一个；选中任务已不在列表则切到第一项或清空
  useEffect(() => {
    if (!active || !tasksQuery.isFetched) {
      return
    }
    if (importTasks.length <= 0) {
      if (selectedImportTaskId) {
        setSelectedImportTaskId('')
        setSelectedImportFileId('')
        setImportChunkOffset(0)
      }
      return
    }
    if (!selectedImportTaskId || !importTasks.some((task) => task.task_id === selectedImportTaskId)) {
      silentDetailToastRef.current = false
      setSelectedImportTaskId(importTasks[0].task_id)
      setSelectedImportFileId('')
      setImportChunkOffset(0)
    }
  }, [active, importTasks, selectedImportTaskId, tasksQuery.isFetched])

  // 命令式刷新队列：触发任务列表查询重拉，并在弹窗打开时同步刷新当前任务详情与分块
  const refreshImportQueue = useCallback(
    async (silent: boolean = false) => {
      try {
        const result = await refetchTasks({ throwOnError: true })
        const nextTasks = result.data?.items ?? []
        setImportErrorText('')

        if (nextTasks.length <= 0) {
          setSelectedImportTaskId('')
          setSelectedImportFileId('')
          setImportChunkOffset(0)
          return
        }

        const nextTaskId =
          !selectedImportTaskId || !nextTasks.some((item) => item.task_id === selectedImportTaskId)
            ? nextTasks[0].task_id
            : selectedImportTaskId

        if (nextTaskId !== selectedImportTaskId) {
          silentDetailToastRef.current = silent
          setSelectedImportTaskId(nextTaskId)
          setSelectedImportFileId('')
          setImportChunkOffset(0)
        } else if (active && detailOpen) {
          silentDetailToastRef.current = silent
          await refetchDetail()
          if (effectiveImportFileId) {
            await refetchChunks()
          }
        }
      } catch (error) {
        const message = error instanceof Error ? error.message : '刷新导入任务失败'
        setImportErrorText(message)
        if (!silent) {
          toast({
            title: '刷新导入任务失败',
            description: message,
            variant: 'destructive',
          })
        }
      }
    },
    [
      active,
      detailOpen,
      effectiveImportFileId,
      refetchChunks,
      refetchDetail,
      refetchTasks,
      selectedImportTaskId,
      toast,
    ]
  )

  const afterCreated = useCallback(
    async (taskId: string) => {
      silentDetailToastRef.current = true
      await refreshImportQueue(true)
      if (taskId) {
        setSelectedImportTaskId(taskId)
        setSelectedImportFileId('')
        setImportChunkOffset(0)
        await queryClient.invalidateQueries({ queryKey: ['memory-import', 'task', taskId] })
      }
    },
    [queryClient, refreshImportQueue]
  )

  const selectImportTask = useCallback(
    async (taskId: string) => {
      silentDetailToastRef.current = false
      setSelectedImportTaskId(taskId)
      setSelectedImportFileId('')
      setImportChunkOffset(0)
      if (active && taskId && taskId === selectedImportTaskId) {
        if (detailOpenRef.current) {
          await Promise.all([
            queryClient.invalidateQueries({ queryKey: ['memory-import', 'task', taskId] }),
            queryClient.invalidateQueries({
              queryKey: ['memory-import', 'task-chunks', taskId],
            }),
          ])
        } else {
          pendingDetailInvalidateTaskIdRef.current = taskId
        }
      }
    },
    [active, queryClient, selectedImportTaskId]
  )

  const selectImportFile = useCallback(
    async (fileId: string) => {
      if (!selectedImportTaskId) {
        return
      }
      silentDetailToastRef.current = false
      setSelectedImportFileId(fileId)
      setImportChunkOffset(0)
    },
    [selectedImportTaskId]
  )

  const moveImportChunkPage = useCallback(
    async (direction: -1 | 1) => {
      if (!selectedImportTaskId || !effectiveImportFileId) {
        return
      }
      const nextOffset =
        direction < 0
          ? Math.max(0, importChunkOffset - IMPORT_CHUNK_PAGE_SIZE)
          : importChunkOffset + IMPORT_CHUNK_PAGE_SIZE
      if (nextOffset === importChunkOffset) {
        return
      }
      silentDetailToastRef.current = false
      setImportChunkOffset(nextOffset)
    },
    [effectiveImportFileId, importChunkOffset, selectedImportTaskId]
  )

  const cancelSelectedImportTask = useCallback(async () => {
    if (!selectedImportTaskId) {
      return
    }
    try {
      const payload = await cancelMemoryImportTask(selectedImportTaskId)
      if (!payload.success) {
        throw new Error(payload.error || '取消导入任务失败')
      }
      silentDetailToastRef.current = true
      await refreshImportQueue(true)
      await queryClient.invalidateQueries({
        queryKey: ['memory-import', 'task', selectedImportTaskId],
      })
      await queryClient.invalidateQueries({
        queryKey: ['memory-import', 'task-chunks', selectedImportTaskId],
      })
      toast({
        title: '已请求取消任务',
        description: `任务 ${selectedImportTaskId.slice(0, 12)} 正在取消`,
      })
    } catch (error) {
      const message = error instanceof Error ? error.message : '取消导入任务失败'
      setImportErrorText(message)
      toast({
        title: '取消导入任务失败',
        description: message,
        variant: 'destructive',
      })
    }
  }, [queryClient, refreshImportQueue, selectedImportTaskId, toast])

  const retrySelectedImportTask = useCallback(async () => {
    if (!selectedImportTaskId) {
      return
    }
    try {
      const payload = await retryMemoryImportTask(selectedImportTaskId, {
        overrides: buildRetryOverrides?.() ?? {},
      })
      if (!payload.success) {
        throw new Error(payload.error || '重试失败项失败')
      }
      const nextTaskId = String(payload.task?.task_id ?? '')
      silentDetailToastRef.current = true
      await refreshImportQueue(true)
      if (nextTaskId) {
        setSelectedImportTaskId(nextTaskId)
        setSelectedImportFileId('')
        setImportChunkOffset(0)
        await queryClient.invalidateQueries({ queryKey: ['memory-import', 'task', nextTaskId] })
      } else {
        await queryClient.invalidateQueries({
          queryKey: ['memory-import', 'task', selectedImportTaskId],
        })
        await queryClient.invalidateQueries({
          queryKey: ['memory-import', 'task-chunks', selectedImportTaskId],
        })
      }
      toast({
        title: '重试任务已创建',
        description: nextTaskId
          ? `重试任务 ${nextTaskId.slice(0, 12)} 已进入队列`
          : '失败项已提交重试',
      })
    } catch (error) {
      const message = error instanceof Error ? error.message : '重试失败项失败'
      setImportErrorText(message)
      toast({
        title: '重试失败项失败',
        description: message,
        variant: 'destructive',
      })
    }
  }, [buildRetryOverrides, queryClient, refreshImportQueue, selectedImportTaskId, toast])

  // 派生：任务分组、选中任务的衍生信息、分块分页
  const runningImportTasks = useMemo(
    () => importTasks.filter((task) => RUNNING_IMPORT_STATUS.has(String(task.status ?? '').trim())),
    [importTasks]
  )
  const queuedImportTasks = useMemo(
    () => importTasks.filter((task) => QUEUED_IMPORT_STATUS.has(String(task.status ?? '').trim())),
    [importTasks]
  )
  const recentImportTasks = useMemo(
    () =>
      importTasks.filter((task) => {
        const status = String(task.status ?? '').trim()
        return !RUNNING_IMPORT_STATUS.has(status) && !QUEUED_IMPORT_STATUS.has(status)
      }),
    [importTasks]
  )

  const selectedImportChunks = useMemo(() => {
    return chunksEnabled && Array.isArray(chunksQuery.data?.items) ? chunksQuery.data.items : []
  }, [chunksEnabled, chunksQuery.data?.items])

  const selectedImportTaskResolved = selectedImportTaskId
    ? (selectedImportTask ?? selectedImportTaskSummary)
    : null
  const selectedImportTaskErrorText = String(selectedImportTaskResolved?.error ?? '').trim()
  const selectedImportRetrySummary = selectedImportTaskResolved?.retry_summary

  const importChunkTotal = chunksEnabled ? Number(chunksQuery.data?.total ?? 0) : 0
  const canImportChunkPrev = importChunkOffset > 0
  const canImportChunkNext = importChunkOffset + IMPORT_CHUNK_PAGE_SIZE < importChunkTotal
  const selectedImportTaskLoading = detailEnabled && detailQuery.isLoading
  const importChunksLoading = chunksEnabled && chunksQuery.isLoading

  return useMemo(
    () => ({
      refreshImportQueue,
      runningImportTasks,
      queuedImportTasks,
      recentImportTasks,
      selectedImportTaskId,
      selectImportTask,
      importPollInterval,
      importErrorText,
      cancelSelectedImportTask,
      retrySelectedImportTask,
      selectedImportTaskLoading,
      selectedImportTaskResolved,
      selectedImportRetrySummary,
      selectedImportTaskErrorText,
      selectedImportFiles,
      selectedImportFileId: effectiveImportFileId,
      selectImportFile,
      importChunkTotal,
      importChunkOffset,
      moveImportChunkPage,
      canImportChunkPrev,
      canImportChunkNext,
      importChunksLoading,
      selectedImportChunks,
      afterCreated,
      invalidate,
    }),
    [
      afterCreated,
      canImportChunkNext,
      canImportChunkPrev,
      cancelSelectedImportTask,
      effectiveImportFileId,
      importChunkOffset,
      importChunkTotal,
      importChunksLoading,
      importErrorText,
      importPollInterval,
      invalidate,
      moveImportChunkPage,
      queuedImportTasks,
      recentImportTasks,
      refreshImportQueue,
      retrySelectedImportTask,
      runningImportTasks,
      selectImportFile,
      selectImportTask,
      selectedImportChunks,
      selectedImportFiles,
      selectedImportRetrySummary,
      selectedImportTaskErrorText,
      selectedImportTaskId,
      selectedImportTaskLoading,
      selectedImportTaskResolved,
    ]
  )
}
