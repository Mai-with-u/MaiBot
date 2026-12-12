import { act, renderHook } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

import type { ModelInfo, ModelTaskConfig } from '../types'
import { useModelAutoSave } from './useModelAutoSave'

const models: ModelInfo[] = [
  {
    name: 'unused',
    model_identifier: 'unused',
    model_type: 'llm',
    api_provider: 'main',
    price_in: 0,
    price_out: 0,
  },
]
const tasks: ModelTaskConfig = { replyer: { model_list: [] } }
const editedTasks = { replyer: { model_list: [], temperature: 0.7 } }

function startEditing() {
  vi.useFakeTimers()
  let writes = Promise.resolve()
  const options = {
    enqueueWrite(operation: () => Promise<void>) {
      writes = writes.then(operation)
      return writes
    },
    saveChanges: vi.fn().mockResolvedValue(undefined),
    onSaveError: vi.fn(),
    onSavingChange: vi.fn(),
    onUnsavedChange: vi.fn(),
  }
  const { result, rerender } = renderHook((draft) => useModelAutoSave({ ...options, ...draft }), {
    initialProps: { models, taskConfig: tasks },
  })
  result.current.initialLoadRef.current = false
  return {
    ...options,
    edit(models: ModelInfo[], taskConfig: ModelTaskConfig) {
      rerender({ models, taskConfig })
      act(() => {
        vi.advanceTimersByTime(2000)
      })
    },
    flush: () => writes,
  }
}

afterEach(() => {
  vi.useRealTimers()
})

it('模型删除入队后修改任务，第二笔只写分工', async () => {
  const { edit, flush, saveChanges } = startEditing()
  edit([], tasks)
  edit([], editedTasks)
  await flush()
  expect(saveChanges.mock.calls).toEqual([[{ models: [] }], [{ model_task_config: editedTasks }]])
})

it.each([true, false])('撤销已入队的修改，仅在前一笔成功时补写原值（成功 %s）', async (success) => {
  const { edit, flush, saveChanges, onSaveError, onUnsavedChange } = startEditing()
  if (!success) saveChanges.mockRejectedValueOnce(new Error('写入失败'))
  edit(models, editedTasks)
  edit(models, tasks)
  await flush()
  expect(saveChanges).toHaveBeenCalledTimes(success ? 2 : 1)
  if (success) expect(saveChanges).toHaveBeenLastCalledWith({ model_task_config: tasks })
  else expect(onSaveError).toHaveBeenCalledWith('taskConfig', expect.any(Error))
  expect(onUnsavedChange).toHaveBeenLastCalledWith(false)
})
