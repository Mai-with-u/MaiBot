import { act, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { getApiBaseUrl, getControlApiBaseUrl, getWsBaseUrl, resolveApiPath } from '@/lib/api-base'
import { authApi, backendApi } from '@/lib/http/instances'

import { bootstrapHostRuntime, type HostBot, refreshHostBots } from '../api'
import {
  botStatusKey,
  getHostRuntime,
  runBotAction,
  scopeBotResourcePath,
  setHostRuntime,
  updateHostBots,
  useHostListStatus,
  useHostRuntime,
  usePendingBotActions,
} from '../state'

const fetchMock = vi.fn()

beforeEach(() => {
  sessionStorage.clear()
  setHostRuntime({
    host: false,
    authenticated: false,
    selected_bot_id: null,
    selected_bot_running: false,
    bots: [],
  })
  vi.stubGlobal('fetch', fetchMock)
})

afterEach(() => {
  vi.unstubAllGlobals()
})

function json(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

describe('统一 WebUI 的 Bot 归属', () => {
  it('兼容没有 Host API 的单 Bot 后端', async () => {
    fetchMock.mockResolvedValue(json({ detail: 'Not Found' }, 404))
    await bootstrapHostRuntime()
    expect(getHostRuntime().host).toBe(false)
    expect(await getApiBaseUrl()).toBe('')
  })

  it('另一个标签页改变默认选择后，刷新仍读取本标签页固定的 Bot', async () => {
    const key = `maibot-selected-bot:${window.location.origin}`
    sessionStorage.setItem(key, 'bot-a')
    fetchMock.mockImplementation((url: string) =>
      Promise.resolve(
        url.includes('/mode')
          ? json({
              host: true,
              authenticated: true,
              selected_bot_id: 'bot-b',
              selected_bot_running: true,
            })
          : json({
              workspace: '/host',
              bots: [
                { bot_id: 'bot-a', status: 'stopped' },
                { bot_id: 'bot-b', status: 'running' },
              ],
            })
      )
    )
    await bootstrapHostRuntime()
    expect(fetchMock.mock.calls[0][0]).toBe('/api/host/mode?bot_id=bot-a')
    expect(getHostRuntime().selected_bot_id).toBe('bot-a')
    expect(getHostRuntime().selected_bot_running).toBe(false)
    expect(await getApiBaseUrl()).toBe('/api/host/bots/bot-a/proxy')
  })

  it('HTTP、WebSocket 与资源固定到同一 Bot，认证请求保持在宿主', async () => {
    setHostRuntime({
      host: true,
      authenticated: true,
      selected_bot_id: 'bot-a',
      selected_bot_running: true,
      bots: [],
    })
    const prefix = '/api/host/bots/bot-a/proxy'
    expect(await getControlApiBaseUrl()).toBe('')
    expect(await resolveApiPath('/api/webui/avatar')).toBe(`${prefix}/api/webui/avatar`)
    expect(await resolveApiPath(`${prefix}/api/webui/avatar`)).toBe(`${prefix}/api/webui/avatar`)
    expect(scopeBotResourcePath('https://example.com/photo.png')).toBe(
      'https://example.com/photo.png'
    )
    expect(await getWsBaseUrl()).toBe(`${window.location.origin.replace(/^http/, 'ws')}${prefix}`)
    fetchMock.mockImplementation(() => Promise.resolve(json({ authenticated: true })))
    await authApi.get('/api/webui/auth/check')
    expect(fetchMock.mock.calls.at(-1)?.[0]).toBe('/api/webui/auth/check')
    await backendApi.post('/api/webui/config/bot', { body: { nickname: 'A' } })
    expect(fetchMock.mock.calls.at(-1)?.[0]).toBe(`${prefix}/api/webui/config/bot`)
  })

  it('未选择 Bot 时不会把业务写入宿主或默认 Bot', async () => {
    setHostRuntime({
      host: true,
      authenticated: true,
      selected_bot_id: null,
      selected_bot_running: false,
      bots: [],
    })
    await expect(backendApi.post('/api/webui/config/bot', { body: {} })).rejects.toThrow('选择')
    expect(fetchMock).not.toHaveBeenCalled()
  })

  it('先兑换一次性票据，再读取已登录状态和默认 Bot', async () => {
    window.history.replaceState(null, '', '/bots#ticket=once')
    fetchMock.mockImplementation((url: string) => {
      expect(window.location.hash).toBe('')
      if (url === '/api/host/session') return Promise.resolve(json({ authenticated: true }))
      if (url.includes('/mode'))
        return Promise.resolve(
          json({
            host: true,
            authenticated: true,
            selected_bot_id: 'bot-a',
            selected_bot_running: true,
          })
        )
      return Promise.resolve(
        json({ workspace: '/host', bots: [{ bot_id: 'bot-a', status: 'running' }] })
      )
    })
    await bootstrapHostRuntime()
    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
      '/api/host/session',
      '/api/host/mode',
      '/api/host/bots',
    ])
    expect(getHostRuntime().authenticated).toBe(true)
    expect(getHostRuntime().selected_bot_id).toBe('bot-a')
    window.history.replaceState(null, '', '/')
  })

  it('并发刷新共用一次请求，读取失败保留上次结果，恢复时清除错误并更新时间', async () => {
    setHostRuntime({
      host: true,
      authenticated: true,
      selected_bot_id: 'bot-a',
      selected_bot_running: false,
      bots: [],
    })
    const list = { workspace: '/host', bots: [{ bot_id: 'bot-a', status: 'running' }] }
    const status = renderHook(useHostListStatus)
    fetchMock.mockResolvedValueOnce(json(list))
    await act(async () => {
      await Promise.all([refreshHostBots(), refreshHostBots()])
    })
    expect(fetchMock).toHaveBeenCalledTimes(1)
    const first = status.result.current
    expect(first.lastUpdated).toBeInstanceOf(Date)
    expect(first.workspace).toBe('/host')
    const runtime = getHostRuntime()
    expect(runtime.selected_bot_running).toBe(true)

    fetchMock.mockResolvedValueOnce(json({ detail: '宿主读取失败' }, 500))
    await act(refreshHostBots)
    expect(status.result.current).toEqual({
      ...first,
      readError: expect.stringContaining('宿主读取失败'),
    })
    expect(getHostRuntime()).toBe(runtime)

    fetchMock.mockResolvedValueOnce(json(list))
    await act(refreshHostBots)
    expect(status.result.current.readError).toBe('')
    expect(status.result.current.lastUpdated).not.toBe(first.lastUpdated)
    expect(getHostRuntime()).toBe(runtime)
  })

  it('相同 bots 数组连续传入 updateHostBots 不触发运行时订阅组件重绘', () => {
    const bot: HostBot = {
      bot_id: 'bot-a',
      name: 'Alpha',
      directory: '/bots/a',
      created_at: '2026-01-01T00:00:00Z',
      owned: true,
      initialization: 'initialized',
      initialization_error: null,
      desired_state: 'running',
      restart_policy: 'on-failure',
      status: 'running',
      detail: '',
      pid: 10,
      started_at: null,
      exited_at: null,
      exit_code: null,
      error: null,
      retry_at: null,
      log_path: '/logs/a',
    }
    setHostRuntime({
      host: true,
      authenticated: true,
      selected_bot_id: 'bot-a',
      selected_bot_running: true,
      bots: [],
    })
    let notifications = 0
    const hook = renderHook(() => {
      notifications += 1
      return useHostRuntime()
    })
    const baseline = notifications
    act(() => {
      updateHostBots({ bots: [bot], workspace: '/host' })
    })
    expect(notifications).toBeGreaterThan(baseline)
    const afterChange = notifications
    const snapshot = getHostRuntime()
    act(() => {
      updateHostBots({ bots: [{ ...bot }], workspace: '/host' })
    })
    expect(notifications).toBe(afterChange)
    expect(getHostRuntime()).toBe(snapshot)
    expect(hook.result.current).toBe(snapshot)

    // 任一字段变化后立即触发更新
    act(() => {
      updateHostBots({ bots: [{ ...bot, detail: 'migrating' }], workspace: '/host' })
    })
    expect(notifications).toBeGreaterThan(afterChange)
    expect(getHostRuntime().bots[0].detail).toBe('migrating')
  })

  it('botStatusKey 统一覆盖初始化、初始化失败与崩溃循环状态', () => {
    const base = { initialization: 'initialized', status: 'running' } as HostBot
    expect(botStatusKey({ ...base, initialization: 'initializing' })).toBe('initializing')
    expect(botStatusKey({ ...base, initialization: 'failed' })).toBe('initializationFailed')
    expect(botStatusKey({ ...base, status: 'crash_loop' })).toBe('crashLoop')
    expect(botStatusKey(base)).toBe('running')
  })

  it('runBotAction 跨组件共享并发锁与 pending 状态，结束后刷新列表并清理', async () => {
    setHostRuntime({
      host: true,
      authenticated: true,
      selected_bot_id: 'bot-a',
      selected_bot_running: false,
      bots: [],
    })
    const pendingHook = renderHook(usePendingBotActions)
    let resolveControl!: (response: Response) => void
    const controlPromise = new Promise<Response>((resolve) => {
      resolveControl = resolve
    })
    fetchMock.mockImplementation((url: string) => {
      if (url === '/api/host/bots/bot-a/start') return controlPromise
      if (url === '/api/host/bots') {
        return Promise.resolve(
          json({ workspace: '/host', bots: [{ bot_id: 'bot-a', status: 'running' }] })
        )
      }
      return Promise.resolve(json({}))
    })

    let firstAction!: Promise<HostBot | null>
    act(() => {
      firstAction = runBotAction('bot-a', 'start')
    })
    expect(pendingHook.result.current).toEqual({ 'bot-a': 'start' })

    // 同一 Bot 在途时二次调用直接忽略，不发重复请求
    await expect(runBotAction('bot-a', 'restart')).resolves.toBeNull()
    expect(fetchMock).toHaveBeenCalledTimes(1)

    await act(async () => {
      resolveControl(json({ bot_id: 'bot-a', status: 'running' }))
      await firstAction
    })
    expect(pendingHook.result.current).toEqual({})
    expect(getHostRuntime().selected_bot_running).toBe(true)
  })
})
