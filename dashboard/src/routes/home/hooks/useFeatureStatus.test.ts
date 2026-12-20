import { act, cleanup, renderHook, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { getBotConfigCached, getModelConfigCached } from '@/lib/config-api'

import { useFeatureStatus } from './useFeatureStatus'

vi.mock('@/lib/config-api', () => ({
  getBotConfigCached: vi.fn(),
  getModelConfigCached: vi.fn(),
}))

const getBotConfigCachedMock = vi.mocked(getBotConfigCached)
const getModelConfigCachedMock = vi.mocked(getModelConfigCached)

const botConfig = { a_memorix: { plugin: { enabled: true } } }
const modelConfig = {
  _task_revision: 'tasks',
  _shared_catalog: { revision: 'catalog' },
  api_providers: [],
  models: [],
  model_task_config: { vlm: { model_list: ['gpt-4v'] } },
}

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

describe('useFeatureStatus', () => {
  it('两盏灯独立更新，不必等待另一份配置读完', async () => {
    let resolveBot!: (value: typeof botConfig) => void
    getBotConfigCachedMock.mockReturnValue(
      new Promise((resolve) => {
        resolveBot = resolve
      })
    )
    getModelConfigCachedMock.mockResolvedValue(modelConfig)
    const { result } = renderHook(() => useFeatureStatus())
    expect(result.current).toEqual({ memory: 'mixed', visual: 'mixed' })
    await waitFor(() => expect(result.current).toEqual({ memory: 'mixed', visual: 'on' }))
    await act(async () => resolveBot(botConfig))
    expect(result.current).toEqual({ memory: 'on', visual: 'on' })
  })

  it('明确关闭记忆且没有有效视觉模型时显示关闭', async () => {
    getBotConfigCachedMock.mockResolvedValue({ a_memorix: { plugin: { enabled: false } } })
    getModelConfigCachedMock.mockResolvedValue({
      ...modelConfig,
      model_task_config: { vlm: { model_list: ['', '  '] } },
    })
    const { result } = renderHook(() => useFeatureStatus())
    await waitFor(() => expect(result.current).toEqual({ memory: 'off', visual: 'off' }))
  })

  it('模型配置失败时仍显示读取成功的记忆状态', async () => {
    const error = new Error('模型配置不可用')
    const log = vi.spyOn(console, 'error').mockImplementation(() => {})
    getBotConfigCachedMock.mockResolvedValue(botConfig)
    getModelConfigCachedMock.mockRejectedValue(error)
    const { result } = renderHook(() => useFeatureStatus())
    await waitFor(() => expect(result.current).toEqual({ memory: 'on', visual: 'error' }))
    expect(log).toHaveBeenCalledWith('读取视觉启用状态失败', error)
  })

  it('主配置失败时仍显示读取成功的视觉状态', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {})
    getBotConfigCachedMock.mockRejectedValue(new Error('主配置不可用'))
    getModelConfigCachedMock.mockResolvedValue(modelConfig)
    const { result } = renderHook(() => useFeatureStatus())
    await waitFor(() => expect(result.current).toEqual({ memory: 'error', visual: 'on' }))
  })

  it('缺失字段和格式错误均显示异常', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {})
    getBotConfigCachedMock.mockResolvedValue({})
    getModelConfigCachedMock.mockResolvedValue({
      ...modelConfig,
      model_task_config: { vlm: { model_list: 'gpt-4v' } },
    })
    const { result } = renderHook(() => useFeatureStatus())
    await waitFor(() => expect(result.current).toEqual({ memory: 'error', visual: 'error' }))
  })
})
