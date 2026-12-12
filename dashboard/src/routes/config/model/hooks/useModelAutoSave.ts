/**
 * 模型列表与任务引用可能同时改变。一次编辑只提交变化的小节，共用一次防抖和一次写入。
 */
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef } from 'react'

import type { ModelInfo, ModelTaskConfig } from '../types'
import { serializeModel } from '../serializeModel'

interface UseModelAutoSaveOptions {
  models: ModelInfo[]
  taskConfig: ModelTaskConfig | null
  enqueueWrite: (operation: () => Promise<void>) => Promise<void>
  saveSection: (section: string, data: unknown) => Promise<unknown>
  saveChanges: (changes: Record<string, unknown>) => Promise<unknown>
  debounceMs?: number
  onSavingChange: (saving: boolean) => void
  onUnsavedChange: (hasUnsaved: boolean) => void
  onSaveError: (domain: 'models' | 'taskConfig', error: unknown) => void
}

interface Snapshot {
  models: string
  tasks: string
}

interface Checkpoint {
  source: Snapshot
  target: Snapshot
  changes: Record<string, unknown>
}

function snapshot(models: ModelInfo[], taskConfig: ModelTaskConfig | null): Snapshot {
  return {
    models: JSON.stringify(models.map(serializeModel)),
    tasks: JSON.stringify(taskConfig),
  }
}

export function useModelAutoSave({
  models,
  taskConfig,
  enqueueWrite,
  saveSection,
  saveChanges,
  debounceMs = 2000,
  onSavingChange,
  onUnsavedChange,
  onSaveError,
}: UseModelAutoSaveOptions) {
  const initialLoadRef = useRef(true)
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null)
  const isMounted = useRef(true)
  const current = useMemo(() => snapshot(models, taskConfig), [models, taskConfig])
  const latest = useRef(current)
  const saved = useRef(current)
  const pending = useRef({ models: 0, tasks: 0 })
  useLayoutEffect(() => {
    latest.current = current
  }, [current])

  const cancelPendingTimers = useCallback(() => {
    if (timer.current) clearTimeout(timer.current)
    timer.current = null
  }, [])

  const resetSnapshots = useCallback(
    (nextModels: ModelInfo[], nextTasks: ModelTaskConfig | null) => {
      cancelPendingTimers()
      saved.current = latest.current = snapshot(nextModels, nextTasks)
      onUnsavedChange(false)
    },
    [cancelPendingTimers, onUnsavedChange]
  )

  const prepareSaveBarrier = useCallback(
    (nextModels: ModelInfo[], nextTasks: ModelTaskConfig | null): Checkpoint => {
      cancelPendingTimers()
      const target =
        nextModels === models && nextTasks === taskConfig
          ? current
          : snapshot(nextModels, nextTasks)
      const changes: Record<string, unknown> = {}
      // 已入队的旧修订仍会落盘。即使用户撤销到基线，也要把最新编辑排在其后。
      if (target.models !== saved.current.models || pending.current.models) {
        changes.models = nextModels.map(serializeModel)
      }
      if (nextTasks && (target.tasks !== saved.current.tasks || pending.current.tasks)) {
        changes.model_task_config = nextTasks
      }
      return { source: latest.current, target, changes }
    },
    [cancelPendingTimers, current, models, taskConfig]
  )

  const commitSaveBarrier = useCallback(
    ({ source, target, changes }: Checkpoint) => {
      // 仅回填保存期间没有被继续编辑的小节。
      const applyModels = latest.current.models === source.models
      const applyTaskConfig = latest.current.tasks === source.tasks
      if ('models' in changes) saved.current = { ...saved.current, models: target.models }
      if ('model_task_config' in changes) saved.current = { ...saved.current, tasks: target.tasks }
      latest.current = {
        models: applyModels ? target.models : latest.current.models,
        tasks: applyTaskConfig ? target.tasks : latest.current.tasks,
      }
      if (isMounted.current) {
        onUnsavedChange(
          latest.current.models !== saved.current.models ||
            latest.current.tasks !== saved.current.tasks
        )
      }
      return { applyModels, applyTaskConfig }
    },
    [onUnsavedChange]
  )

  const queueSave = useCallback(
    (checkpoint: Checkpoint) => {
      const { changes } = checkpoint
      const saveModels = 'models' in changes
      const saveTasks = 'model_task_config' in changes
      if (saveModels) pending.current.models++
      if (saveTasks) pending.current.tasks++
      if (isMounted.current) onSavingChange(true)
      return enqueueWrite(async () => {
        try {
          if (saveModels && saveTasks) await saveChanges(changes)
          else if (saveModels) await saveSection('models', changes.models)
          else await saveSection('model_task_config', changes.model_task_config)
          commitSaveBarrier(checkpoint)
        } catch (error) {
          onSaveError(saveModels ? 'models' : 'taskConfig', error)
          if (isMounted.current) onUnsavedChange(true)
        } finally {
          if (saveModels) pending.current.models--
          if (saveTasks) pending.current.tasks--
          if (isMounted.current)
            onSavingChange(Boolean(pending.current.models || pending.current.tasks))
        }
      })
    },
    [
      commitSaveBarrier,
      enqueueWrite,
      onSaveError,
      onSavingChange,
      onUnsavedChange,
      saveChanges,
      saveSection,
    ]
  )

  // 先登记卸载状态，后面的定时器清理才能区分重新编辑与离开页面。
  useEffect(() => {
    isMounted.current = true
    return () => {
      isMounted.current = false
    }
  }, [])

  useEffect(() => {
    if (initialLoadRef.current) return
    const checkpoint = prepareSaveBarrier(models, taskConfig)
    const dirty = Object.keys(checkpoint.changes).length > 0
    onUnsavedChange(dirty)
    if (!dirty) return

    timer.current = setTimeout(() => {
      timer.current = null
      void queueSave(checkpoint)
    }, debounceMs)

    return () => {
      if (!timer.current) return
      cancelPendingTimers()
      // 离开页面时立即入队，保留防抖期间的最后一次编辑。
      if (!isMounted.current) void queueSave(checkpoint)
    }
  }, [
    cancelPendingTimers,
    debounceMs,
    models,
    onUnsavedChange,
    prepareSaveBarrier,
    queueSave,
    taskConfig,
  ])

  return {
    cancelPendingTimers,
    commitSaveBarrier,
    initialLoadRef,
    prepareSaveBarrier,
    resetSnapshots,
  }
}
