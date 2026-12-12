import { act, renderHook, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import {
  getModelConfig,
  getModelConfigCached,
  getModelConfigSchema,
  getModelConfigVersions,
  updateModelConfig,
  updateModelConfigSection,
} from '@/lib/config-api'

import { useModelConfig } from './useModelConfig'

const toastMock = vi.fn()

vi.mock('@/hooks/use-toast', () => ({
  useToast: () => ({ toast: toastMock }),
}))

vi.mock('@/lib/config-api', () => ({
  createModelConfigVersion: vi.fn(),
  deleteModelConfigVersion: vi.fn(),
  getModelConfig: vi.fn(),
  getModelConfigCached: vi.fn(),
  getModelConfigSchema: vi.fn(),
  getModelConfigVersions: vi.fn(),
  switchModelConfigVersion: vi.fn(),
  testModelCapability: vi.fn(),
  testProviderConnection: vi.fn(),
  updateModelConfig: vi.fn(),
  updateModelConfigSection: vi.fn(),
}))

const getModelConfigMock = vi.mocked(getModelConfig)
const getModelConfigCachedMock = vi.mocked(getModelConfigCached)
const getModelConfigSchemaMock = vi.mocked(getModelConfigSchema)
const getModelConfigVersionsMock = vi.mocked(getModelConfigVersions)
const updateModelConfigMock = vi.mocked(updateModelConfig)
const updateModelConfigSectionMock = vi.mocked(updateModelConfigSection)

function createDeferred<T>() {
  let resolve: (value: T | PromiseLike<T>) => void = () => {}
  const promise = new Promise<T>((resolvePromise) => {
    resolve = resolvePromise
  })
  return { promise, resolve }
}

const provider = (name: string) => ({
  name,
  base_url: `https://${name}.example.com/v1`,
  api_key: `key-${name}`,
  client_type: 'openai',
})

function modelConfig() {
  return {
    _shared_catalog: { revision: 'catalog-1' },
    _task_revision: 'tasks-1',
    models: [
      {
        name: 'model',
        model_identifier: 'model',
        model_type: 'llm',
        api_provider: 'main',
        price_in: 0,
        price_out: 0,
      },
    ],
    api_providers: [provider('main'), provider('spare-a'), provider('spare-b')],
    model_task_config: {
      replyer: { model_list: ['model'] },
    },
  }
}

beforeEach(() => {
  const config = modelConfig()
  getModelConfigMock.mockResolvedValue(config as never)
  getModelConfigCachedMock.mockResolvedValue(config as never)
  getModelConfigSchemaMock.mockResolvedValue({
    nested: {},
  } as never)
  getModelConfigVersionsMock.mockResolvedValue({
    active_version: null,
    versions: [],
  } as never)
  updateModelConfigMock.mockResolvedValue(config as never)
})

afterEach(() => {
  vi.useRealTimers()
  vi.clearAllMocks()
})

describe('useModelConfig provider 自动保存', () => {
  it('公共模型保存后使用返回的版本继续编辑', async () => {
    getModelConfigCachedMock.mockResolvedValue({
      ...modelConfig(),
      _shared_catalog: { revision: 'revision-1' },
    })
    updateModelConfigSectionMock
      .mockResolvedValueOnce({ catalog_revision: 'revision-2' })
      .mockResolvedValueOnce({ catalog_revision: 'revision-3' })
    const { result, unmount } = renderHook(() => useModelConfig())
    await waitFor(() => expect(result.current.loading).toBe(false))
    await act(async () => {
      await result.current.handleSaveProviderEdit(
        { ...result.current.apiProviders[0], api_key: 'first-key' },
        0
      )
    })
    await act(async () => {
      await result.current.handleSaveProviderEdit(
        { ...result.current.apiProviders[0], api_key: 'second-key' },
        0
      )
    })
    expect(updateModelConfigSectionMock.mock.calls.map((call) => call[2])).toEqual([
      'revision-1',
      'revision-2',
    ])
    unmount()
  })

  it('手动保存提供商不会取消模型和任务草稿的待执行自动保存', async () => {
    const config = modelConfig()
    config.models.push({ ...config.models[0], name: 'unused', model_identifier: 'unused' })
    getModelConfigCachedMock.mockResolvedValue(config)
    updateModelConfigSectionMock.mockResolvedValue({})
    const { result, unmount } = renderHook(() => useModelConfig())
    await waitFor(() => expect(result.current.loading).toBe(false))
    vi.useFakeTimers()

    act(() => result.current.openDeleteDialog(1))
    act(() => {
      result.current.handleConfirmDelete()
      result.current.updateTaskConfig('replyer', 'temperature', 0.7)
    })
    expect(result.current.hasUnsavedChanges).toBe(true)
    await act(async () => {
      await result.current.handleSaveProviderEdit(
        { ...result.current.apiProviders[0], api_key: 'rotated' },
        0
      )
    })
    expect(updateModelConfigMock).not.toHaveBeenCalled()
    expect(updateModelConfigSectionMock).toHaveBeenCalledTimes(1)
    expect(result.current.hasUnsavedChanges).toBe(true)

    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000)
    })
    expect(updateModelConfigMock).toHaveBeenCalledWith(
      {
        models: [expect.objectContaining({ name: 'model' })],
        model_task_config: { replyer: { model_list: ['model'], temperature: 0.7 } },
        _task_revision: 'tasks-1',
      },
      'catalog-1'
    )
    expect(result.current.hasUnsavedChanges).toBe(false)
    unmount()
  })

  it('提供商保存期间保持弹窗打开，随后删除其他提供商时沿用新密钥和版本', async () => {
    const manualSave = createDeferred<Record<string, unknown>>()
    updateModelConfigSectionMock.mockResolvedValue({}).mockReturnValueOnce(manualSave.promise)
    const { result, unmount } = renderHook(() => useModelConfig())
    await waitFor(() => expect(result.current.loading).toBe(false))
    vi.useFakeTimers()

    act(() => result.current.openProviderDialog(result.current.apiProviders[0], 0))
    let pending: ReturnType<typeof result.current.handleSaveProviderEdit> =
      Promise.resolve(undefined)
    await act(async () => {
      pending = result.current.handleSaveProviderEdit(
        { ...result.current.apiProviders[0], api_key: 'rotated' },
        0
      )
    })
    expect(updateModelConfigSectionMock).toHaveBeenCalledTimes(1)
    act(() => result.current.handleProviderDialogOpenChange(false))
    expect(result.current.providerDialogOpen).toBe(true)

    await act(async () => {
      manualSave.resolve({ catalog_revision: 'catalog-2' })
      await pending
    })
    expect(result.current.providerDialogOpen).toBe(false)
    act(() => result.current.openProviderDeleteDialog(1))
    await act(async () => {
      await result.current.handleConfirmProviderDelete()
    })
    expect(result.current.apiProviders.map(({ name }) => name)).toEqual(['main', 'spare-b'])
    expect(result.current.apiProviders[0].api_key).toBe('rotated')
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000)
    })
    expect(updateModelConfigSectionMock).toHaveBeenLastCalledWith(
      'api_providers',
      [
        expect.objectContaining({ name: 'main', api_key: 'rotated' }),
        expect.objectContaining({ name: 'spare-b' }),
      ],
      'catalog-2',
      undefined
    )
    expect(result.current.hasUnsavedChanges).toBe(false)
    unmount()
  })

  it('模型改名期间保持弹窗打开，随后删除其他模型时沿用新名称和版本', async () => {
    const config = modelConfig()
    config.models.push({ ...config.models[0], name: 'unused', model_identifier: 'unused' })
    getModelConfigCachedMock.mockResolvedValue(config)
    const manualSave = createDeferred<Record<string, unknown>>()
    updateModelConfigMock.mockReturnValueOnce(manualSave.promise)
    updateModelConfigSectionMock.mockResolvedValue({})
    const { result, unmount } = renderHook(() => useModelConfig())
    await waitFor(() => expect(result.current.loading).toBe(false))
    vi.useFakeTimers()

    act(() => {
      result.current.openEditDialog(result.current.models[0], 0)
      result.current.setEditingModel({ ...result.current.models[0], name: 'renamed' })
    })
    let pending: Promise<void>
    await act(async () => {
      pending = result.current.handleSaveEdit()
    })
    act(() => result.current.handleEditDialogClose(false))
    expect(result.current.editDialogOpen).toBe(true)
    await act(async () => {
      manualSave.resolve({ catalog_revision: 'catalog-2', task_revision: 'tasks-2' })
      await pending
    })
    expect(result.current.editDialogOpen).toBe(false)
    act(() => result.current.openDeleteDialog(1))
    act(() => result.current.handleConfirmDelete())
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000)
    })
    expect(result.current.taskConfig?.replyer.model_list).toEqual(['renamed'])
    expect(updateModelConfigSectionMock).toHaveBeenCalledWith(
      'models',
      [expect.objectContaining({ name: 'renamed' })],
      'catalog-2',
      undefined
    )
    expect(result.current.hasUnsavedChanges).toBe(false)
    unmount()
  })

  it('旧请求完成时不会把请求期间的新 provider 编辑回退', async () => {
    const firstSave = createDeferred<Record<string, unknown>>()
    const secondSave = createDeferred<Record<string, unknown>>()
    updateModelConfigSectionMock
      .mockImplementationOnce(() => firstSave.promise)
      .mockImplementationOnce(() => secondSave.promise)
    const { result } = renderHook(() => useModelConfig())
    await waitFor(() => expect(result.current.loading).toBe(false))
    vi.useFakeTimers()

    act(() => result.current.openProviderDeleteDialog(1))
    await act(async () => {
      await result.current.handleConfirmProviderDelete()
    })
    expect(result.current.apiProviders.map(({ name }) => name)).toEqual(['main', 'spare-b'])

    await act(async () => {
      vi.advanceTimersByTime(2000)
      await Promise.resolve()
      await Promise.resolve()
    })
    expect(updateModelConfigSectionMock).toHaveBeenCalledTimes(1)

    act(() => result.current.openProviderDeleteDialog(1))
    await act(async () => {
      await result.current.handleConfirmProviderDelete()
    })
    expect(result.current.apiProviders.map(({ name }) => name)).toEqual(['main'])

    await act(async () => {
      vi.advanceTimersByTime(2000)
      await Promise.resolve()
      await Promise.resolve()
    })
    expect(updateModelConfigSectionMock).toHaveBeenCalledTimes(1)

    await act(async () => {
      firstSave.resolve({})
      await firstSave.promise
      await Promise.resolve()
      await Promise.resolve()
    })

    expect(result.current.apiProviders.map(({ name }) => name)).toEqual(['main'])
    expect(updateModelConfigSectionMock).toHaveBeenCalledTimes(2)
    expect(updateModelConfigSectionMock).toHaveBeenLastCalledWith(
      'api_providers',
      [expect.objectContaining({ name: 'main' })],
      'catalog-1',
      undefined
    )

    await act(async () => {
      secondSave.resolve({})
      await secondSave.promise
      await Promise.resolve()
    })
    expect(result.current.hasUnsavedChanges).toBe(false)
    expect(result.current.autoSaving).toBe(false)
  })
})
