// @vitest-environment node
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { WsEventEnvelope } from '../unified-ws'

// maisakaMonitorClient 是模块级单例（initialized/subscriptionActive 等内部状态），
// 因此每个用例都通过 vi.resetModules + 动态 import 获取全新实例，避免跨用例状态污染。
type MonitorModule = typeof import('../maisaka-monitor-client')

const wsMocks = vi.hoisted(() => ({
  addEventListener: vi.fn(),
  subscribe: vi.fn(),
  unsubscribe: vi.fn(),
  restart: vi.fn(),
}))

vi.mock('../unified-ws', () => ({
  unifiedWsClient: wsMocks,
}))

describe('maisakaMonitorClient', () => {
  let client: MonitorModule['maisakaMonitorClient']
  let capturedWsListener: ((message: WsEventEnvelope) => void) | null

  beforeEach(async () => {
    vi.resetModules()
    capturedWsListener = null
    wsMocks.addEventListener.mockImplementation((listener: (message: WsEventEnvelope) => void) => {
      capturedWsListener = listener
      return vi.fn()
    })
    wsMocks.subscribe.mockResolvedValue({})
    wsMocks.unsubscribe.mockResolvedValue({})
    wsMocks.restart.mockResolvedValue(undefined)

    const monitorModule: MonitorModule = await import('../maisaka-monitor-client')
    client = monitorModule.maisakaMonitorClient
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  it('首次订阅时注册底层事件监听并以分页模式订阅 maisaka_monitor 主题', async () => {
    await client.subscribe(vi.fn())

    expect(wsMocks.addEventListener).toHaveBeenCalledTimes(1)
    expect(wsMocks.subscribe).toHaveBeenCalledTimes(1)
    expect(wsMocks.subscribe).toHaveBeenCalledWith(
      'maisaka_monitor',
      'main',
      { mode: 'paged' },
      expect.any(Symbol)
    )
  })

  it('只转发 maisaka_monitor 域的事件，并把 event/data 映射为监控事件', async () => {
    const listener = vi.fn()
    await client.subscribe(listener)
    expect(capturedWsListener).not.toBeNull()

    // 其它域的事件应被忽略
    capturedWsListener?.({
      op: 'event',
      domain: 'logs',
      event: 'entry',
      data: { message: '无关日志' },
    })
    expect(listener).not.toHaveBeenCalled()

    const sessionStartData = {
      session_id: 'session-1',
      session_name: '测试群聊',
      timestamp: 1_753_500_000,
    }
    capturedWsListener?.({
      op: 'event',
      domain: 'maisaka_monitor',
      event: 'session.start',
      data: sessionStartData,
    })

    expect(listener).toHaveBeenCalledTimes(1)
    expect(listener).toHaveBeenCalledWith({
      type: 'session.start',
      data: sessionStartData,
    })
  })

  it('监听器抛错时记录错误且不中断后续事件处理', async () => {
    const consoleErrorSpy = vi.spyOn(console, 'error').mockImplementation(() => {})
    const listener = vi
      .fn()
      .mockImplementationOnce(() => {
        throw new Error('监听器内部错误')
      })
      .mockImplementation(() => {})
    await client.subscribe(listener)

    const stageData = { session_id: 'session-2', stage: '规划中', timestamp: 1 }
    capturedWsListener?.({
      op: 'event',
      domain: 'maisaka_monitor',
      event: 'stage.status',
      data: stageData,
    })
    capturedWsListener?.({
      op: 'event',
      domain: 'maisaka_monitor',
      event: 'stage.status',
      data: { ...stageData, timestamp: 2 },
    })

    expect(listener).toHaveBeenCalledTimes(2)
    expect(consoleErrorSpy).toHaveBeenCalledWith(
      'MaiSaka 监控事件监听器执行失败:',
      expect.any(Error)
    )
  })

  it('重置消息通知业务开始回放，Planner 增量还原成完整事件再分发', async () => {
    const listener = vi.fn()
    await client.subscribe(listener)
    const envelope = { op: 'event' as const, domain: 'maisaka_monitor' }
    capturedWsListener?.({ ...envelope, event: 'planner.reset', data: {} })
    expect(listener).toHaveBeenCalledWith({ type: 'replay.started', data: {} })
    const data = {
      session_id: 's',
      run_id: 'r',
      cycle_id: 1,
      event_id: 1,
      tools: [],
      planner: { content: '思考' },
    }
    capturedWsListener?.({ ...envelope, event: 'planner.progress', data })
    capturedWsListener?.({
      ...envelope,
      event: 'planner.delta',
      data: {
        session_id: 's',
        run_id: 'r',
        cycle_id: 1,
        base_event_id: 1,
        event_type: 'planner.finalized',
        changes: { event_id: 2 },
        removed_fields: [],
      },
    })
    expect(listener).toHaveBeenLastCalledWith({
      type: 'planner.finalized',
      data: { ...data, event_id: 2 },
    })
  })

  it('订阅失败时回收监听器并向上抛错，不再转发后续事件', async () => {
    wsMocks.subscribe.mockRejectedValueOnce(new Error('订阅失败'))
    const listener = vi.fn()

    await expect(client.subscribe(listener)).rejects.toThrow('订阅失败')

    capturedWsListener?.({
      op: 'event',
      domain: 'maisaka_monitor',
      event: 'stage.status',
      data: { session_id: 'session-2', stage: '规划中', timestamp: 1 },
    })
    expect(listener).not.toHaveBeenCalled()
  })

  it('Planner 增量缺少基准时报告错误并重连恢复，避免持续丢帧', async () => {
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {})
    const listener = vi.fn()
    await client.subscribe(listener)
    capturedWsListener?.({
      op: 'event',
      domain: 'maisaka_monitor',
      event: 'planner.delta',
      data: {
        session_id: 's',
        run_id: 'r',
        cycle_id: 1,
        base_event_id: 1,
        event_type: 'planner.progress',
        changes: { event_id: 2 },
        removed_fields: [],
      },
    })
    expect(errorSpy).toHaveBeenCalledWith('MaiSaka 监控增量解码失败，重新连接:', expect.any(Error))
    expect(wsMocks.restart).toHaveBeenCalledTimes(1)
    expect(listener).not.toHaveBeenCalled()
  })

  it('退订后停止转发事件并取消底层 maisaka_monitor 订阅', async () => {
    const listener = vi.fn()
    const stopListening = await client.subscribe(listener)
    const token = wsMocks.subscribe.mock.calls[0][3]

    await stopListening()
    expect(wsMocks.unsubscribe).toHaveBeenCalledTimes(1)
    expect(wsMocks.unsubscribe).toHaveBeenCalledWith('maisaka_monitor', 'main', token)

    // 重复调用同一释放函数应保持幂等
    await stopListening()
    expect(wsMocks.unsubscribe).toHaveBeenCalledTimes(1)

    capturedWsListener?.({
      op: 'event',
      domain: 'maisaka_monitor',
      event: 'message.sent',
      data: { session_id: 'session-3', speaker_name: '麦麦', timestamp: 2 },
    })
    expect(listener).not.toHaveBeenCalled()
  })

  it('多个并发订阅者共存时不互相覆盖，仅最后一个释放者注销底层监听', async () => {
    const listenerA = vi.fn()
    const listenerB = vi.fn()
    const stopA = await client.subscribe(listenerA)
    const stopB = await client.subscribe(listenerB)

    expect(wsMocks.addEventListener).toHaveBeenCalledTimes(1)
    expect(wsMocks.subscribe).toHaveBeenCalledTimes(2)
    const tokenA = wsMocks.subscribe.mock.calls[0][3]
    const tokenB = wsMocks.subscribe.mock.calls[1][3]
    expect(tokenA).not.toBe(tokenB)

    capturedWsListener?.({
      op: 'event',
      domain: 'maisaka_monitor',
      event: 'message.sent',
      data: { session_id: 'session-3', speaker_name: '麦麦', timestamp: 3 },
    })
    expect(listenerA).toHaveBeenCalledTimes(1)
    expect(listenerB).toHaveBeenCalledTimes(1)

    await stopA()
    expect(wsMocks.unsubscribe).toHaveBeenCalledTimes(1)
    expect(wsMocks.unsubscribe).toHaveBeenCalledWith('maisaka_monitor', 'main', tokenA)

    capturedWsListener?.({
      op: 'event',
      domain: 'maisaka_monitor',
      event: 'message.sent',
      data: { session_id: 'session-3', speaker_name: '麦麦', timestamp: 4 },
    })
    expect(listenerA).toHaveBeenCalledTimes(1)
    expect(listenerB).toHaveBeenCalledTimes(2)

    await stopB()
    expect(wsMocks.unsubscribe).toHaveBeenCalledTimes(2)
    expect(wsMocks.unsubscribe).toHaveBeenLastCalledWith('maisaka_monitor', 'main', tokenB)
  })
})
