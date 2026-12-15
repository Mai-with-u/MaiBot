/**
 * 模型列表与任务引用可能同时改变。一次编辑只提交变化的小节，共用一次防抖和一次写入。
 */
import { useCallback, useEffect, useLayoutEffect, useRef } from 'react'

import type { ModelInfo, ModelTaskConfig } from '../types'
import { serializeModel } from '../serializeModel'

interface UseModelAutoSaveOptions {
  models: ModelInfo[]
  taskConfig: ModelTaskConfig | null
  enqueueWrite: (operation: () => Promise<void>) => Promise<void>
  saveChanges: (changes: Record<string, unknown>) => Promise<unknown>
  debounceMs?: number
  onSavingChange: (saving: boolean) => void
  onUnsavedChange: (hasUnsaved: boolean) => void
  onSaveError: (domain: 'models' | 'taskConfig', error: unknown) => void
}

interface DraftState {
  models: ModelInfo[]
  tasks: ModelTaskConfig | null
}

interface Checkpoint {
  source: DraftState
  target: DraftState
  saveModels: boolean
  saveTasks: boolean
  changes: () => Record<string, unknown>
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) return false
  const proto = Object.getPrototypeOf(value)
  return proto === Object.prototype || proto === null
}

function isEqualValue(a: unknown, b: unknown): boolean {
  if (Object.is(a, b)) return true
  if (Array.isArray(a) && Array.isArray(b)) {
    if (a.length !== b.length) return false
    for (let i = 0; i < a.length; i += 1) {
      if (!isEqualValue(a[i], b[i])) return false
    }
    return true
  }
  if (isPlainObject(a) && isPlainObject(b)) {
    const keysA = Object.keys(a)
    const keysB = Object.keys(b)
    if (keysA.length !== keysB.length) return false
    for (const key of keysA) {
      if (!Object.prototype.hasOwnProperty.call(b, key) || !isEqualValue(a[key], b[key])) {
        return false
      }
    }
    return true
  }
  return false
}

export function useModelAutoSave({
  models,
  taskConfig,
  enqueueWrite,
  saveChanges,
  debounceMs = 2000,
  onSavingChange,
  onUnsavedChange,
  onSaveError,
}: UseModelAutoSaveOptions) {
  const initialLoadRef = useRef(true)
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null)
  const isMounted = useRef(true)
  const latestRef = useRef<DraftState>({ models, tasks: taskConfig })
  const savedRef = useRef<DraftState>({ models, tasks: taskConfig })
  const dirtyRef = useRef({ models: false, tasks: false })
  const pendingRef = useRef({ models: 0, tasks: 0 })

  useLayoutEffect(() => {
    latestRef.current = { models, tasks: taskConfig }
  }, [models, taskConfig])

  const syncDirty = useCallback(
    (notify: boolean) => {
      const modelsDirty = !isEqualValue(latestRef.current.models, savedRef.current.models)
      const tasksDirty = !isEqualValue(latestRef.current.tasks, savedRef.current.tasks)
      dirtyRef.current = { models: modelsDirty, tasks: tasksDirty }
      if (notify && isMounted.current) {
        onUnsavedChange(modelsDirty || tasksDirty)
      }
      return modelsDirty || tasksDirty
    },
    [onUnsavedChange]
  )

  const cancelPendingTimers = useCallback(() => {
    if (timer.current) clearTimeout(timer.current)
    timer.current = null
  }, [])

  const resetSnapshots = useCallback(
    (nextModels: ModelInfo[], nextTasks: ModelTaskConfig | null) => {
      cancelPendingTimers()
      const baseline: DraftState = { models: nextModels, tasks: nextTasks }
      savedRef.current = baseline
      latestRef.current = baseline
      dirtyRef.current = { models: false, tasks: false }
      onUnsavedChange(false)
    },
    [cancelPendingTimers, onUnsavedChange]
  )

  const prepareSaveBarrier = useCallback(
    (nextModels: ModelInfo[], nextTasks: ModelTaskConfig | null): Checkpoint => {
      cancelPendingTimers()
      const target: DraftState = { models: nextModels, tasks: nextTasks }
      // 已入队的旧修订仍会落盘。即使用户撤销到基线，也要把最新编辑排在其后。
      const saveModels =
        !isEqualValue(target.models, savedRef.current.models) || pendingRef.current.models > 0
      const saveTasks =
        nextTasks !== null &&
        (!isEqualValue(target.tasks, savedRef.current.tasks) || pendingRef.current.tasks > 0)
      return {
        source: latestRef.current,
        target,
        saveModels,
        saveTasks,
        // 编辑时确定涉及的小节，轮到写入时再与前一笔成功保存的内容比较。
        changes() {
          const changes: Record<string, unknown> = {}
          if (saveModels && !isEqualValue(target.models, savedRef.current.models)) {
            changes.models = target.models.map(serializeModel)
          }
          if (saveTasks && !isEqualValue(target.tasks, savedRef.current.tasks)) {
            changes.model_task_config = target.tasks
          }
          return changes
        },
      }
    },
    [cancelPendingTimers]
  )

  const commitSaveBarrier = useCallback(
    ({ source, target, saveModels, saveTasks }: Checkpoint) => {
      // 仅回填保存期间没有被继续编辑的小节。
      const applyModels = isEqualValue(latestRef.current.models, source.models)
      const applyTaskConfig = isEqualValue(latestRef.current.tasks, source.tasks)
      if (saveModels) savedRef.current = { ...savedRef.current, models: target.models }
      if (saveTasks) savedRef.current = { ...savedRef.current, tasks: target.tasks }
      latestRef.current = {
        models: applyModels ? target.models : latestRef.current.models,
        tasks: applyTaskConfig ? target.tasks : latestRef.current.tasks,
      }
      syncDirty(true)
      return { applyModels, applyTaskConfig }
    },
    [syncDirty]
  )

  const queueSave = useCallback(
    (checkpoint: Checkpoint) => {
      const { saveModels, saveTasks } = checkpoint
      if (saveModels) pendingRef.current.models++
      if (saveTasks) pendingRef.current.tasks++
      if (isMounted.current) onSavingChange(true)
      return enqueueWrite(async () => {
        const changes = checkpoint.changes()
        try {
          if (Object.keys(changes).length) await saveChanges(changes)
          commitSaveBarrier(checkpoint)
        } catch (error) {
          onSaveError('models' in changes ? 'models' : 'taskConfig', error)
          if (isMounted.current) onUnsavedChange(true)
        } finally {
          if (saveModels) pendingRef.current.models--
          if (saveTasks) pendingRef.current.tasks--
          if (isMounted.current)
            onSavingChange(Boolean(pendingRef.current.models || pendingRef.current.tasks))
        }
      })
    },
    [commitSaveBarrier, enqueueWrite, onSaveError, onSavingChange, onUnsavedChange, saveChanges]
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
    const dirty = checkpoint.saveModels || checkpoint.saveTasks
    dirtyRef.current = { models: checkpoint.saveModels, tasks: checkpoint.saveTasks }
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
