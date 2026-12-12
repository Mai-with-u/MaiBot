import type { ReactNode } from 'react'

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, renderHook, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { useConfigForm } from '../useConfigForm'

interface RawConfig {
  config?: { section?: { value: number } }
}
interface Schema {
  nested?: { section?: { fields: string[] } }
}
interface Draft {
  value: number
}

function makeWrapper() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  return ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  )
}

const seed = (config: RawConfig): Draft => ({ value: config.config?.section?.value ?? 0 })

function renderConfigForm(
  overrides: {
    loadConfig?: () => Promise<RawConfig>
    loadSchema?: () => Promise<Schema>
  } = {}
) {
  const loadConfig =
    overrides.loadConfig ?? vi.fn(async () => ({ config: { section: { value: 1 } } }))
  return renderHook(
    () =>
      useConfigForm<Draft, RawConfig, Schema>({
        queryKey: ['test-config'],
        loadConfig,
        loadSchema: overrides.loadSchema,
        seed,
      }),
    { wrapper: makeWrapper() }
  )
}

afterEach(() => {
  vi.clearAllMocks()
})

describe('useConfigForm', () => {
  it('config 到达后 seed 草稿，初始 isDirty 为 false', async () => {
    const { result } = renderConfigForm()
    expect(result.current.isLoading).toBe(true)
    expect(result.current.draft).toBeUndefined()

    await waitFor(() => expect(result.current.draft).toEqual({ value: 1 }))
    expect(result.current.isDirty).toBe(false)
    expect(result.current.isLoading).toBe(false)
  })

  it('setDraft 改值后 isDirty 翻为 true', async () => {
    const { result } = renderConfigForm()
    await waitFor(() => expect(result.current.draft).toEqual({ value: 1 }))

    act(() => result.current.setDraft({ value: 2 }))
    expect(result.current.draft).toEqual({ value: 2 })
    expect(result.current.isDirty).toBe(true)
  })

  it('setDraft 支持更新函数', async () => {
    const { result } = renderConfigForm()
    await waitFor(() => expect(result.current.draft).toEqual({ value: 1 }))

    act(() => result.current.setDraft((prev) => ({ value: prev.value + 10 })))
    expect(result.current.draft).toEqual({ value: 11 })
    expect(result.current.isDirty).toBe(true)
  })

  it('reset 把草稿还原到 seed 快照', async () => {
    const { result } = renderConfigForm()
    await waitFor(() => expect(result.current.draft).toEqual({ value: 1 }))

    act(() => result.current.setDraft({ value: 99 }))
    expect(result.current.isDirty).toBe(true)

    act(() => result.current.reset())
    expect(result.current.draft).toEqual({ value: 1 })
    expect(result.current.isDirty).toBe(false)
  })

  it('reload 后以服务端最新数据重新 seed 并清脏', async () => {
    let current = 1
    const loadConfig = vi.fn(async () => ({ config: { section: { value: current } } }))
    const { result } = renderConfigForm({ loadConfig })
    await waitFor(() => expect(result.current.draft).toEqual({ value: 1 }))

    act(() => result.current.setDraft({ value: 50 }))
    expect(result.current.isDirty).toBe(true)

    // 服务端值更新后 reload：草稿被服务端新值覆盖、isDirty 归零
    current = 7
    act(() => result.current.reload())
    await waitFor(() => expect(result.current.draft).toEqual({ value: 7 }))
    expect(result.current.isDirty).toBe(false)
    expect(loadConfig).toHaveBeenCalledTimes(2)
  })

  it('未提供 loadSchema 时 schema 为 undefined 且不阻塞草稿', async () => {
    const { result } = renderConfigForm()
    await waitFor(() => expect(result.current.draft).toEqual({ value: 1 }))
    expect(result.current.schema).toBeUndefined()
  })

  it('提供 loadSchema 时暴露 schema，且 schema 失败不阻塞草稿', async () => {
    const okSchema = renderConfigForm({
      loadSchema: vi.fn(async () => ({ nested: { section: { fields: ['a'] } } })),
    })
    await waitFor(() =>
      expect(okSchema.result.current.schema).toEqual({ nested: { section: { fields: ['a'] } } })
    )
    expect(okSchema.result.current.draft).toEqual({ value: 1 })

    // schema 失败：草稿仍 seed 成功
    const failSchema = renderConfigForm({
      loadSchema: vi.fn(async () => {
        throw new Error('schema 挂了')
      }),
    })
    await waitFor(() => expect(failSchema.result.current.draft).toEqual({ value: 1 }))
    expect(failSchema.result.current.schema).toBeUndefined()
  })

  it('config 加载失败时 error 暴露、草稿保持 undefined', async () => {
    const loadConfig = vi.fn(async () => {
      throw new Error('config 挂了')
    })
    const { result } = renderConfigForm({ loadConfig })
    await waitFor(() => expect(result.current.error).toBeTruthy())
    expect(result.current.draft).toBeUndefined()
  })

  it('未编辑与 reset 后引用短路，无关重渲染不重复序列化草稿', async () => {
    const stringifySpy = vi.spyOn(JSON, 'stringify')
    const countDraftSerializations = () =>
      stringifySpy.mock.calls.filter(
        ([arg]) => typeof arg === 'object' && arg !== null && !Array.isArray(arg)
      ).length

    const { result, rerender } = renderConfigForm()
    await waitFor(() => expect(result.current.draft).toEqual({ value: 1 }))

    const callsAfterSeed = countDraftSerializations()
    rerender()
    rerender()
    expect(result.current.isDirty).toBe(false)
    expect(countDraftSerializations()).toBe(callsAfterSeed)

    act(() => result.current.setDraft({ value: 42 }))
    expect(result.current.isDirty).toBe(true)
    const callsAfterEdit = countDraftSerializations()

    rerender()
    rerender()
    expect(countDraftSerializations()).toBe(callsAfterEdit)

    act(() => result.current.reset())
    expect(result.current.isDirty).toBe(false)
    const callsAfterReset = countDraftSerializations()
    rerender()
    expect(countDraftSerializations()).toBe(callsAfterReset)
    stringifySpy.mockRestore()
  })

  it('属性测试：随机编辑、回写等值对象、reset 与 reload 始终满足脏状态等价不变量', async () => {
    let serverValue = 10
    const loadConfig = vi.fn(async () => ({ config: { section: { value: serverValue } } }))
    const { result, rerender } = renderConfigForm({ loadConfig })
    await waitFor(() => expect(result.current.draft).toEqual({ value: 10 }))

    let rngState = 0x5f3759df
    const nextRand = () => {
      rngState = (Math.imul(rngState, 1664525) + 1013904223) >>> 0
      return rngState
    }

    let expectedClean = 10
    let expectedDraft = 10
    let expectedCalls = 1

    for (let step = 0; step < 120; step += 1) {
      const op = nextRand() % 5
      if (op === 0) {
        const candidate = (nextRand() % 7) + 8
        expectedDraft = candidate
        act(() => result.current.setDraft({ value: candidate }))
      } else if (op === 1) {
        expectedDraft = expectedClean
        act(() => result.current.setDraft({ value: expectedClean }))
      } else if (op === 2) {
        expectedDraft = expectedClean
        act(() => result.current.reset())
      } else if (op === 3) {
        rerender()
      } else {
        const nextServer = (nextRand() % 20) + 1
        serverValue = nextServer
        expectedClean = nextServer
        expectedDraft = nextServer
        expectedCalls += 1
        act(() => result.current.reload())
        await waitFor(() => {
          expect(loadConfig).toHaveBeenCalledTimes(expectedCalls)
          expect(result.current.draft).toEqual({ value: expectedClean })
          expect(result.current.isDirty).toBe(false)
        })
      }

      expect(result.current.draft).toEqual({ value: expectedDraft })
      expect(result.current.isDirty).toBe(expectedDraft !== expectedClean)
    }
  })
})
