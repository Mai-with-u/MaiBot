import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { unifiedWsClient as UnifiedWsClientType } from '../unified-ws'

// 可变的 mock 状态：ws 基地址与错误与前端设置，均在各用例中按需调整
const apiState = vi.hoisted(() => ({
  settings: { wsMaxReconnectAttempts: 2, wsReconnectInterval: 1000 } as Record<string, number>,
  wsBaseError: null as Error | null,
  wsBaseUrl: 'ws://test-host',
  wsBaseDeferred: null as Promise<string> | null,
}))

vi.mock('@/lib/api-base', () => ({
  getWsBaseUrl: async () => {
    if (apiState.wsBaseDeferred) return await apiState.wsBaseDeferred
    if (apiState.wsBaseError) throw apiState.wsBaseError
    return apiState.wsBaseUrl
  },
}))

vi.mock('../auth', () => ({ checkAuthStatus: async () => true }))

vi.mock('../settings-manager', () => ({
  getSetting: (key: string) => {
    const value = apiState.settings[key]
    if (value === undefined) {
      throw new Error(`未处理的设置项: ${key}`)
    }
    return value
  },
}))

/** 发送到服务端的信封结构（测试用宽松类型） */
interface SentEnvelope {
  op: string
  id?: string
  domain?: string
  topic?: string
  method?: string
  session?: string
  data?: Record<string, unknown>
}

/** 假 WebSocket：记录实例与发送内容，并提供服务端事件触发辅助 */
class FakeWebSocket {
  static readonly CONNECTING = 0
  static readonly OPEN = 1
  static readonly CLOSING = 2
  static readonly CLOSED = 3
  static instances: FakeWebSocket[] = []

  readonly url: string
  readyState = FakeWebSocket.CONNECTING
  sent: string[] = []
  onopen: (() => void) | null = null
  onmessage: ((event: MessageEvent) => void) | null = null
  onerror: (() => void) | null = null
  onclose: ((event: CloseEvent) => void) | null = null

  constructor(url: string) {
    this.url = url
    FakeWebSocket.instances.push(this)
  }

  send(data: string): void {
    this.sent.push(data)
  }

  close(): void {
    // 模拟浏览器行为：主动 close 也会触发 close 事件
    this.readyState = FakeWebSocket.CLOSED
    this.onclose?.({ code: 1000 } as CloseEvent)
  }

  /** 服务端确认连接 */
  serverOpen(): void {
    this.readyState = FakeWebSocket.OPEN
    this.onopen?.()
  }

  /** 服务端下发一条 JSON 消息 */
  serverMessage(payload: unknown): void {
    this.onmessage?.({ data: JSON.stringify(payload) } as MessageEvent)
  }

  /** 服务端下发原始文本（用于测坏 JSON） */
  serverRaw(data: string): void {
    this.onmessage?.({ data } as MessageEvent)
  }

  /** 服务端异常断开 */
  serverClose(code: number): void {
    this.readyState = FakeWebSocket.CLOSED
    this.onclose?.({ code } as CloseEvent)
  }

  /** 触发 socket.onerror（连接失败路径） */
  serverError(): void {
    this.onerror?.()
  }

  lastSent(): SentEnvelope {
    const raw = this.sent[this.sent.length - 1]
    return JSON.parse(raw) as SentEnvelope
  }
}

async function flushMicrotasks(): Promise<void> {
  for (let index = 0; index < 10; index += 1) {
    await Promise.resolve()
  }
}

async function loadClient(): Promise<typeof UnifiedWsClientType> {
  const module = await import('../unified-ws')
  return module.unifiedWsClient
}

/** 建立连接并打开最新创建的 socket，返回客户端与 socket */
async function connectAndOpen() {
  const client = await loadClient()
  const connectPromise = client.connect()
  await flushMicrotasks()
  const socket = FakeWebSocket.instances[FakeWebSocket.instances.length - 1]
  socket.serverOpen()
  await connectPromise
  return { client, socket }
}

describe('unifiedWsClient', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    vi.resetModules()
    FakeWebSocket.instances = []
    apiState.settings = { wsMaxReconnectAttempts: 2, wsReconnectInterval: 1000 }
    apiState.wsBaseError = null
    apiState.wsBaseUrl = 'ws://test-host'
    apiState.wsBaseDeferred = null
    vi.stubGlobal('WebSocket', FakeWebSocket)
    // 静音重连/心跳路径上的预期错误日志
    vi.spyOn(console, 'error').mockImplementation(() => {})
    vi.spyOn(console, 'warn').mockImplementation(() => {})
  })

  afterEach(async () => {
    // 断开本用例的客户端实例，移除其挂在 window/document 上的恢复监听，避免串扰后续用例
    const client = await loadClient()
    client.disconnect()
    vi.unstubAllGlobals()
    vi.useRealTimers()
  })

  it('连接成功：URL 通过宿主 Cookie 登录，状态依次经过 connecting 与 connected', async () => {
    const client = await loadClient()
    const connections: boolean[] = []
    client.onConnectionChange((connected) => connections.push(connected))

    const connectPromise = client.connect()
    expect(client.getStatus()).toBe('connecting')
    await flushMicrotasks()

    const socket = FakeWebSocket.instances[0]
    expect(socket.url).toBe('ws://test-host/api/webui/ws')

    socket.serverOpen()
    await connectPromise

    expect(client.getStatus()).toBe('connected')
    // 注册时立即回调当前连接状态 false，随后 connecting(false)、connected(true)
    expect(connections).toEqual([false, false, true])
  })

  it('基址为空时 connect 抛错并回到 idle 状态', async () => {
    apiState.wsBaseUrl = ''
    const client = await loadClient()

    await expect(client.connect()).rejects.toThrow('无法建立统一 WebSocket 连接')
    expect(client.getStatus()).toBe('idle')
    expect(FakeWebSocket.instances).toHaveLength(0)
  })

  it('首次握手失败后补开聊天会话，后续重连不重发消息', async () => {
    const { chatWsClient } = await import('../chat-ws-client')
    const initial = chatWsClient.openSession('tab', { user_name: 'Alice' })
    await flushMicrotasks()
    FakeWebSocket.instances[0].serverClose(1006)
    await expect(initial).rejects.toThrow('已关闭')

    await vi.advanceTimersByTimeAsync(1000)
    const socket = FakeWebSocket.instances[1]
    socket.serverOpen()
    await flushMicrotasks()
    expect(socket.sent).toHaveLength(1)
    expect(socket.lastSent()).toMatchObject({
      method: 'session.open',
      session: 'tab',
      data: { user_name: 'Alice', restore: true },
    })
    socket.serverMessage({ op: 'response', id: socket.lastSent().id, ok: true })
    await flushMicrotasks()
    const send = chatWsClient.sendMessage('tab', '只发一次', 'Alice')
    await flushMicrotasks()
    expect(socket.lastSent().method).toBe('message.send')
    socket.serverClose(1006)
    await expect(send).rejects.toThrow('已关闭')

    await vi.advanceTimersByTimeAsync(1000)
    const next = FakeWebSocket.instances[2]
    next.serverOpen()
    await flushMicrotasks()
    expect(next.sent).toHaveLength(1)
    expect(next.lastSent().method).toBe('session.open')
    next.serverMessage({ op: 'response', id: next.lastSent().id, ok: true })
  })

  it('正常握手和重连均只打开一次聊天会话、订阅一次日志', async () => {
    apiState.settings.logCacheSize = 50
    const { chatWsClient } = await import('../chat-ws-client')
    const { logWebSocket } = await import('../log-websocket')
    let logConnected = false
    const stopConn = logWebSocket.onConnectionChange((connected) => {
      logConnected = connected
    })
    const opening = chatWsClient.openSession('tab', { user_name: 'Alice' })
    const stop = logWebSocket.onLog(vi.fn())
    await flushMicrotasks()
    for (const index of [0, 1]) {
      const socket = FakeWebSocket.instances[index]
      socket.serverOpen()
      await flushMicrotasks()
      const requests = socket.sent.map((raw) => JSON.parse(raw) as SentEnvelope)
      expect(requests.map((req) => req.method ?? req.op).sort()).toEqual([
        'session.open',
        'subscribe',
      ])
      expect(logConnected).toBe(false)
      for (const req of requests) socket.serverMessage({ op: 'response', id: req.id, ok: true })
      await flushMicrotasks()
      expect(logConnected).toBe(true)
      expect(socket.sent).toHaveLength(2)
      socket.serverClose(1006)
      await vi.advanceTimersByTimeAsync(1000)
    }
    await opening
    stop()
    stopConn()
  })

  it('日志页在订阅确认前退出又返回时复用请求，后续重连仍会恢复一次订阅', async () => {
    apiState.settings.logCacheSize = 50
    const { socket } = await connectAndOpen()
    const { logWebSocket } = await import('../log-websocket')
    let logConnected = false
    const stopConn = logWebSocket.onConnectionChange((connected) => {
      logConnected = connected
    })
    const stopFirst = logWebSocket.onLog(vi.fn())
    await flushMicrotasks()
    expect(socket.lastSent()).toMatchObject({ op: 'subscribe', domain: 'logs' })
    stopFirst()
    const stopSecond = logWebSocket.onLog(vi.fn())
    expect(logConnected).toBe(false)
    socket.serverMessage({ op: 'response', id: socket.lastSent().id, ok: true })
    await flushMicrotasks()
    expect(socket.sent).toHaveLength(1)
    expect(logConnected).toBe(true)

    socket.serverClose(1006)
    await vi.advanceTimersByTimeAsync(1000)
    const next = FakeWebSocket.instances[1]
    next.serverOpen()
    await flushMicrotasks()
    expect(logConnected).toBe(false)
    expect(next.sent).toHaveLength(1)
    expect(next.lastSent()).toMatchObject({ op: 'subscribe', domain: 'logs', data: { replay: 50 } })
    next.serverMessage({ op: 'response', id: next.lastSent().id, ok: true })
    await flushMicrotasks()
    expect(logConnected).toBe(true)
    stopSecond()
    stopConn()
  })

  it('日志订阅遵守统一握手重试上限，网络恢复后重新订阅', async () => {
    apiState.settings.logCacheSize = 50
    apiState.settings.wsMaxReconnectAttempts = 1
    const { logWebSocket } = await import('../log-websocket')
    let logConnected = false
    const stopConn = logWebSocket.onConnectionChange((connected) => {
      logConnected = connected
    })
    const stop = logWebSocket.onLog(vi.fn())
    await flushMicrotasks()
    FakeWebSocket.instances[0].serverClose(1006)
    await vi.advanceTimersByTimeAsync(1000)
    FakeWebSocket.instances[1].serverClose(1006)
    await vi.advanceTimersByTimeAsync(60000)
    expect(FakeWebSocket.instances).toHaveLength(2)
    expect(logConnected).toBe(false)

    window.dispatchEvent(new Event('online'))
    await flushMicrotasks()
    const socket = FakeWebSocket.instances[2]
    socket.serverOpen()
    await flushMicrotasks()
    expect(socket.lastSent()).toMatchObject({ op: 'subscribe', domain: 'logs' })
    socket.serverMessage({ op: 'response', id: socket.lastSent().id, ok: true })
    await flushMicrotasks()
    expect(logConnected).toBe(true)
    stop()
    stopConn()
  })

  it('重连等待前一个主题确认时，已取消的后续主题不再恢复', async () => {
    const { client, socket } = await connectAndOpen()
    for (const domain of ['plugin_runtime', 'logs']) {
      const request = client.subscribe(domain, 'main')
      await flushMicrotasks()
      socket.serverMessage({ op: 'response', id: socket.lastSent().id, ok: true })
      await request
    }
    socket.serverClose(1006)
    await vi.advanceTimersByTimeAsync(1000)
    const next = FakeWebSocket.instances[1]
    next.serverOpen()
    const first = next.lastSent()
    expect(first).toMatchObject({ op: 'subscribe', domain: 'plugin_runtime' })
    const stop = client.unsubscribe('logs', 'main')
    next.serverMessage({ op: 'response', id: first.id, ok: true })
    next.serverMessage({ op: 'response', id: next.lastSent().id, ok: true })
    await stop
    await flushMicrotasks()
    expect(next.sent).toHaveLength(2)
    expect(next.lastSent()).toMatchObject({ op: 'unsubscribe', domain: 'logs' })
  })

  it('call 发送 call 信封并用响应 data 解析，未知请求 ID 的响应被忽略', async () => {
    const { client, socket } = await connectAndOpen()

    const callPromise = client.call({
      domain: 'chat',
      method: 'message.send',
      session: 's1',
      data: { text: 'hi' },
    })
    await flushMicrotasks()

    const payload = socket.lastSent()
    expect(payload).toMatchObject({
      op: 'call',
      domain: 'chat',
      method: 'message.send',
      session: 's1',
      data: { text: 'hi' },
    })
    expect(typeof payload.id).toBe('string')

    // 未知请求 ID 的响应不影响挂起请求
    socket.serverMessage({ op: 'response', id: 'unknown-id', ok: true, data: {} })
    socket.serverMessage({ op: 'response', id: payload.id, ok: true, data: { echoed: true } })

    await expect(callPromise).resolves.toEqual({ echoed: true })
  })

  it('响应 ok=false 时用后端错误信息拒绝请求', async () => {
    const { client, socket } = await connectAndOpen()

    const callPromise = client.call({ domain: 'chat', method: 'session.open' })
    await flushMicrotasks()
    const payload = socket.lastSent()

    const expectation = expect(callPromise).rejects.toThrow('后端拒绝了请求')
    socket.serverMessage({
      op: 'response',
      id: payload.id,
      ok: false,
      error: { message: '后端拒绝了请求' },
    })
    await expectation
  })

  it('请求 10 秒无响应时按超时拒绝', async () => {
    const { client } = await connectAndOpen()

    const callPromise = client.call({ domain: 'chat', method: 'slow.call' })
    await flushMicrotasks()

    const expectation = expect(callPromise).rejects.toThrow('统一 WebSocket 请求超时')
    await vi.advanceTimersByTimeAsync(10000)
    await expectation
  })

  it('心跳每 30 秒发送 ping，超过 90 秒无 pong 时重启连接', async () => {
    const { socket } = await connectAndOpen()

    await vi.advanceTimersByTimeAsync(30000)
    expect(socket.lastSent()).toEqual({ op: 'ping' })

    // 服务端回 pong，刷新 lastPongAt
    socket.serverMessage({ op: 'pong', ts: Date.now() })

    // 此后 120 秒无 pong：在 150 秒的心跳 tick 上判定超时并重启（旧 socket 被关闭）
    await vi.advanceTimersByTimeAsync(120000)
    expect(socket.readyState).toBe(FakeWebSocket.CLOSED)

    // 重启走重连路径：按 1000ms 退避后建立新 socket
    await vi.advanceTimersByTimeAsync(1000)
    await flushMicrotasks()
    expect(FakeWebSocket.instances).toHaveLength(2)
  })

  it('异常断开后按退避重连，恢复订阅并通知重连监听器', async () => {
    const { client, socket } = await connectAndOpen()

    // 建立订阅并等服务端 ACK
    const subscribePromise = client.subscribe('logs', 'main', { level: 'INFO' })
    await flushMicrotasks()
    const subscribePayload = socket.lastSent()
    expect(subscribePayload).toMatchObject({
      op: 'subscribe',
      domain: 'logs',
      topic: 'main',
      data: { level: 'INFO' },
    })
    socket.serverMessage({ op: 'response', id: subscribePayload.id, ok: true, data: {} })
    await subscribePromise

    const onReconnect = vi.fn()
    client.onReconnect(onReconnect)

    // 服务端异常断开：状态回到 idle 并调度重连
    socket.serverClose(1006)
    expect(client.getStatus()).toBe('idle')

    await vi.advanceTimersByTimeAsync(1000)
    await flushMicrotasks()
    const nextSocket = FakeWebSocket.instances[1]
    nextSocket.serverOpen()
    await flushMicrotasks()

    const restorePayload = nextSocket.lastSent()
    expect(restorePayload).toMatchObject({
      op: 'subscribe',
      domain: 'logs',
      topic: 'main',
      data: { level: 'INFO' },
    })

    // 订阅 ACK 返回前不通知重连监听器
    expect(onReconnect).not.toHaveBeenCalled()
    nextSocket.serverMessage({ op: 'response', id: restorePayload.id, ok: true, data: {} })
    await flushMicrotasks()
    expect(onReconnect).toHaveBeenCalledExactlyOnceWith([])
  })

  it('subscribe 请求失败时自动回滚订阅登记，重连不会恢复幽灵订阅', async () => {
    const { client, socket } = await connectAndOpen()

    const subscribePromise = client.subscribe('maisaka_monitor', 'main', { mode: 'paged' })
    await flushMicrotasks()
    const payload = socket.lastSent()
    const expectation = expect(subscribePromise).rejects.toThrow('订阅被拒绝')
    socket.serverMessage({
      op: 'response',
      id: payload.id,
      ok: false,
      error: { message: '订阅被拒绝' },
    })
    await expectation

    socket.serverClose(1006)
    await vi.advanceTimersByTimeAsync(1000)
    await flushMicrotasks()
    const nextSocket = FakeWebSocket.instances[1]
    nextSocket.serverOpen()
    await flushMicrotasks()

    expect(nextSocket.sent).toHaveLength(0)
  })

  it('达到最大重连次数后停止重连', async () => {
    const { socket } = await connectAndOpen()

    // 第一次断开：调度第 1 次重连（1000ms）
    socket.serverClose(1006)
    await vi.advanceTimersByTimeAsync(1000)
    await flushMicrotasks()
    expect(FakeWebSocket.instances).toHaveLength(2)

    // 第 1 次重连失败：调度第 2 次重连（2000ms 退避）
    FakeWebSocket.instances[1].serverClose(1006)
    await vi.advanceTimersByTimeAsync(1999)
    await flushMicrotasks()
    expect(FakeWebSocket.instances).toHaveLength(2)
    await vi.advanceTimersByTimeAsync(1)
    await flushMicrotasks()
    expect(FakeWebSocket.instances).toHaveLength(3)

    // 第 2 次重连失败：已达最大次数（2），不再重连
    FakeWebSocket.instances[2].serverClose(1006)
    await vi.advanceTimersByTimeAsync(600000)
    await flushMicrotasks()
    expect(FakeWebSocket.instances).toHaveLength(3)
  })

  it('手动断开会拒绝挂起请求且不再自动重连', async () => {
    const { client } = await connectAndOpen()

    const callPromise = client.call({ domain: 'chat', method: 'pending.call' })
    await flushMicrotasks()

    const expectation = expect(callPromise).rejects.toThrow('统一 WebSocket 已手动断开')
    client.disconnect()
    await expectation

    expect(client.getStatus()).toBe('idle')
    await vi.advanceTimersByTimeAsync(600000)
    await flushMicrotasks()
    expect(FakeWebSocket.instances).toHaveLength(1)
  })

  it('未连接时 unsubscribe 直接返回 null 而不发请求', async () => {
    const client = await loadClient()
    await expect(client.unsubscribe('logs', 'main')).resolves.toBeNull()
    expect(FakeWebSocket.instances).toHaveLength(0)
  })

  it('事件信封分发给事件监听器，坏 JSON 消息被安全忽略', async () => {
    const { client, socket } = await connectAndOpen()

    const received: unknown[] = []
    const removeListener = client.addEventListener((message) => received.push(message))

    socket.serverRaw('not-json')
    socket.serverMessage({
      op: 'event',
      domain: 'logs',
      event: 'entry',
      data: { entry: { id: 'log-1' } },
    })

    expect(received).toEqual([
      {
        op: 'event',
        domain: 'logs',
        event: 'entry',
        data: { entry: { id: 'log-1' } },
      },
    ])

    // 取消监听后不再接收事件
    removeListener()
    socket.serverMessage({ op: 'event', domain: 'logs', event: 'entry', data: {} })
    expect(received).toHaveLength(1)
  })

  it('基址解析抛错或为空时无法建立连接', async () => {
    apiState.wsBaseError = new Error('网络中断')
    const client = await loadClient()
    await expect(client.connect()).rejects.toThrow('无法建立统一 WebSocket 连接')
    expect(console.error).toHaveBeenCalledWith('构建统一 WebSocket 地址失败:', expect.any(Error))

    apiState.wsBaseError = null
    apiState.wsBaseUrl = ''
    await expect(client.connect()).rejects.toThrow('无法建立统一 WebSocket 连接')
    expect(FakeWebSocket.instances).toHaveLength(0)
  })

  it('socket.onerror 在握手未完成时拒绝连接，完成后忽略', async () => {
    const client = await loadClient()
    const connectPromise = client.connect()
    await flushMicrotasks()
    FakeWebSocket.instances[0]?.serverError()
    await expect(connectPromise).rejects.toThrow('统一 WebSocket 连接失败')

    const opened = await connectAndOpen()
    opened.socket.serverError()
    expect(opened.client.getStatus()).toBe('connected')
  })

  it('握手完成前收到 close 会按关闭码拒绝连接', async () => {
    const client = await loadClient()
    const connectPromise = client.connect()
    await flushMicrotasks()
    FakeWebSocket.instances[0]?.serverClose(1006)
    await expect(connectPromise).rejects.toThrow('统一 WebSocket 已关闭 (1006)')
  })

  it('关闭码 4001 在非 /auth 页跳转登录，已在 /auth 则不再跳转且不重连', async () => {
    const locationState = {
      href: 'http://localhost/chat',
      pathname: '/chat',
      protocol: 'http:',
      host: 'localhost',
    }
    vi.stubGlobal('location', locationState)
    const { socket } = await connectAndOpen()
    socket.serverClose(4001)
    expect(locationState.href).toBe('/auth')

    await vi.advanceTimersByTimeAsync(600000)
    await flushMicrotasks()
    expect(FakeWebSocket.instances).toHaveLength(1)

    locationState.pathname = '/auth'
    locationState.href = 'http://localhost/auth'
    const second = await connectAndOpen()
    second.socket.serverClose(4001)
    expect(locationState.href).toBe('http://localhost/auth')
  })

  it('没有现存 socket 时 restart 会主动建连；已有 socket 则关闭并立即重建', async () => {
    const client = await loadClient()
    const restartPromise = client.restart()
    await flushMicrotasks()
    expect(FakeWebSocket.instances).toHaveLength(1)
    FakeWebSocket.instances[0]?.serverOpen()
    await restartPromise
    expect(client.getStatus()).toBe('connected')

    const secondRestart = client.restart()
    expect(FakeWebSocket.instances[0]?.readyState).toBe(FakeWebSocket.CLOSED)
    await flushMicrotasks()
    expect(FakeWebSocket.instances).toHaveLength(2)
    FakeWebSocket.instances[1]?.serverOpen()
    await secondRestart
    expect(client.getStatus()).toBe('connected')
  })

  it('半开连接的 close 事件迟迟不来时，restart 不等待旧 socket 直接重建', async () => {
    const { client, socket } = await connectAndOpen()
    // 模拟半开连接：close() 发出后收不到 close 事件
    socket.close = () => {
      socket.readyState = FakeWebSocket.CLOSING
    }

    const restartPromise = client.restart()
    await flushMicrotasks()
    expect(FakeWebSocket.instances).toHaveLength(2)
    FakeWebSocket.instances[1]?.serverOpen()
    await restartPromise
    expect(client.getStatus()).toBe('connected')

    // 旧 socket 迟到的 close 事件不影响新连接
    socket.serverClose(1006)
    expect(client.getStatus()).toBe('connected')
  })

  it('已连接时 unsubscribe 发送退订请求；未 OPEN 的 sendRequest 会抛错', async () => {
    const { client, socket } = await connectAndOpen()
    const unsubscribePromise = client.unsubscribe('logs', 'main')
    await flushMicrotasks()
    const payload = socket.lastSent()
    expect(payload).toMatchObject({
      op: 'unsubscribe',
      domain: 'logs',
      topic: 'main',
      data: {},
    })
    socket.serverMessage({ op: 'response', id: payload.id, ok: true, data: { released: true } })
    await expect(unsubscribePromise).resolves.toEqual({ released: true })

    const pendingCall = client.call({ domain: 'chat', method: 'noop' })
    socket.readyState = FakeWebSocket.CLOSING
    await expect(pendingCall).rejects.toThrow('统一 WebSocket 尚未连接')
  })

  it('连接处于 CLOSING 且未触发 close 时，再次 connect 会重建连接而非短路复用旧 Promise', async () => {
    const { client, socket } = await connectAndOpen()
    socket.readyState = FakeWebSocket.CLOSING

    const reconnectPromise = client.connect()
    await flushMicrotasks()
    expect(FakeWebSocket.instances).toHaveLength(2)
    FakeWebSocket.instances[1]?.serverOpen()
    await reconnectPromise
    expect(client.getStatus()).toBe('connected')
  })

  it('在异步解析 WebSocket 地址窗口调用 disconnect 后，不会新建连接或安排重连', async () => {
    let resolveUrl!: (url: string) => void
    apiState.wsBaseDeferred = new Promise<string>((resolve) => {
      resolveUrl = resolve
    })
    const client = await loadClient()
    const connectPromise = client.connect()
    client.disconnect()
    resolveUrl('ws://test-host')

    await expect(connectPromise).rejects.toThrow('统一 WebSocket 已手动断开')
    expect(FakeWebSocket.instances).toHaveLength(0)
    expect(client.getStatus()).toBe('idle')

    await vi.advanceTimersByTimeAsync(60000)
    expect(FakeWebSocket.instances).toHaveLength(0)
  })

  it('sendRequest 在 socket.send 同步抛错时清理定时器与挂起请求', async () => {
    const { client, socket } = await connectAndOpen()
    socket.send = () => {
      throw new Error('发送失败')
    }

    await expect(client.call({ domain: 'chat', method: 'broken.send' })).rejects.toThrow('发送失败')
    await vi.advanceTimersByTimeAsync(15000)
    expect(client.getStatus()).toBe('connected')
  })

  it('subscribe 与 unsubscribe 对同一 topic 维护独立订阅者令牌，新订阅重发 snapshot 且最后一个退出才退订', async () => {
    const { client, socket } = await connectAndOpen()
    const token1 = Symbol('sub-1')
    const token2 = Symbol('sub-2')

    const sub1 = client.subscribe('plugin_runtime', 'main', undefined, token1)
    await flushMicrotasks()
    expect(socket.sent).toHaveLength(1)
    const subPayload1 = socket.lastSent()
    expect(subPayload1).toMatchObject({ op: 'subscribe', domain: 'plugin_runtime', topic: 'main' })
    socket.serverMessage({ op: 'response', id: subPayload1.id, ok: true, data: { ok: 1 } })
    await expect(sub1).resolves.toEqual({ ok: 1 })

    // 第二个订阅者加入时必须重发 subscribe，确保后端重新下发初始 snapshot
    const sub2 = client.subscribe('plugin_runtime', 'main', undefined, token2)
    await flushMicrotasks()
    expect(socket.sent).toHaveLength(2)
    const subPayload2 = socket.lastSent()
    expect(subPayload2).toMatchObject({ op: 'subscribe', domain: 'plugin_runtime', topic: 'main' })
    socket.serverMessage({ op: 'response', id: subPayload2.id, ok: true, data: { ok: 2 } })
    await expect(sub2).resolves.toEqual({ ok: 2 })

    // token1 重复退订具有幂等性，不会扣减 token2 的订阅
    await expect(client.unsubscribe('plugin_runtime', 'main', token1)).resolves.toBeNull()
    await expect(client.unsubscribe('plugin_runtime', 'main', token1)).resolves.toBeNull()
    expect(socket.sent).toHaveLength(2)

    // 未带 token 的兼容退订也不能误杀已注册的 token2
    await expect(client.unsubscribe('plugin_runtime', 'main')).resolves.toBeNull()
    expect(socket.sent).toHaveLength(2)

    // 最后一个订阅者 token2 退出才发送 unsubscribe
    const unsubPromise = client.unsubscribe('plugin_runtime', 'main', token2)
    await flushMicrotasks()
    expect(socket.sent).toHaveLength(3)
    const unsubPayload = socket.lastSent()
    expect(unsubPayload).toMatchObject({
      op: 'unsubscribe',
      domain: 'plugin_runtime',
      topic: 'main',
    })
    socket.serverMessage({ op: 'response', id: unsubPayload.id, ok: true, data: { released: true } })
    await expect(unsubPromise).resolves.toEqual({ released: true })
  })

  it('过期 socket 的 open/message/error/close 不会改写当前连接', async () => {
    const client = await loadClient()
    const connectPromise = client.connect()
    await flushMicrotasks()
    const stale = FakeWebSocket.instances[0]
    expect(stale).toBeDefined()

    const restartPromise = client.restart()
    await expect(connectPromise).rejects.toThrow('统一 WebSocket 已关闭')
    await flushMicrotasks()
    FakeWebSocket.instances[1]?.serverOpen()
    await restartPromise

    stale?.serverOpen()
    stale?.serverMessage({ op: 'event', domain: 'logs', event: 'entry', data: {} })
    stale?.serverError()
    stale?.serverClose(1006)
    expect(client.getStatus()).toBe('connected')
    expect(FakeWebSocket.instances).toHaveLength(2)
  })

  it('onReconnect / onConnectionChange 退订后不再收到后续通知', async () => {
    const { client, socket } = await connectAndOpen()
    const reconnect = vi.fn()
    const connections: boolean[] = []

    const stopReconnect = client.onReconnect(reconnect)
    const stopConnection = client.onConnectionChange((connected) => connections.push(connected))
    stopReconnect()
    stopConnection()

    socket.serverClose(1006)
    await vi.advanceTimersByTimeAsync(1000)
    await flushMicrotasks()
    FakeWebSocket.instances[1]?.serverOpen()
    await flushMicrotasks()

    expect(connections).toEqual([true])
    expect(reconnect).not.toHaveBeenCalled()
  })

  it('已连接时再次 connect 直接返回', async () => {
    const { client } = await connectAndOpen()
    await client.connect()
    expect(FakeWebSocket.instances).toHaveLength(1)
    expect(client.getStatus()).toBe('connected')
  })

  it('并发 connect 共享同一个握手 Promise', async () => {
    const client = await loadClient()
    const first = client.connect()
    const second = client.connect()
    await flushMicrotasks()
    expect(FakeWebSocket.instances).toHaveLength(1)
    FakeWebSocket.instances[0]?.serverOpen()
    await Promise.all([first, second])
    expect(client.getStatus()).toBe('connected')
  })

  it('call 缺省 data 发空对象；成功响应缺 data 解析为 {}；无 id 或默认错误信息按约定处理', async () => {
    const { client, socket } = await connectAndOpen()
    const callPromise = client.call({ domain: 'chat', method: 'session.ping' })
    await flushMicrotasks()
    const payload = socket.lastSent()
    expect(payload.data).toEqual({})

    socket.serverMessage({ op: 'response', ok: true, data: { ignored: true } })
    socket.serverMessage({ op: 'response', id: payload.id, ok: true })
    await expect(callPromise).resolves.toEqual({})

    const failPromise = client.call({ domain: 'chat', method: 'session.fail' })
    await flushMicrotasks()
    const failPayload = socket.lastSent()
    const expectation = expect(failPromise).rejects.toThrow('统一 WebSocket 请求失败')
    socket.serverMessage({ op: 'response', id: failPayload.id, ok: false })
    await expectation
  })

  it('事件/连接/重连监听器抛错时其余监听器仍继续执行', async () => {
    const { client, socket } = await connectAndOpen()
    const healthyEvent = vi.fn()
    client.addEventListener(() => {
      throw new Error('事件监听器失败')
    })
    client.addEventListener(healthyEvent)

    const connThrow = vi.fn()
    connThrow.mockImplementationOnce(() => undefined)
    connThrow.mockImplementation(() => {
      throw new Error('连接监听器失败')
    })
    const healthyConn = vi.fn()
    client.onConnectionChange(connThrow)
    client.onConnectionChange(healthyConn)

    const reconnectThrow = vi.fn(() => {
      throw new Error('重连监听器失败')
    })
    const healthyReconnect = vi.fn()
    client.onReconnect(reconnectThrow)
    client.onReconnect(healthyReconnect)

    socket.serverMessage({ op: 'event', domain: 'logs', event: 'entry', data: { id: 'e1' } })
    expect(healthyEvent).toHaveBeenCalledTimes(1)

    const subscribePromise = client.subscribe('logs', 'main')
    await flushMicrotasks()
    socket.serverMessage({ op: 'response', id: socket.lastSent().id, ok: true, data: {} })
    await subscribePromise

    socket.serverClose(1006)
    await vi.advanceTimersByTimeAsync(1000)
    await flushMicrotasks()
    const nextSocket = FakeWebSocket.instances[1]
    nextSocket.serverOpen()
    await flushMicrotasks()
    nextSocket.serverMessage({ op: 'response', id: nextSocket.lastSent().id, ok: true, data: {} })
    await flushMicrotasks()

    expect(healthyConn).toHaveBeenCalled()
    expect(healthyReconnect).toHaveBeenCalledTimes(1)
    expect(console.error).toHaveBeenCalledWith(
      '统一 WebSocket 事件监听器执行失败:',
      expect.any(Error)
    )
    expect(console.error).toHaveBeenCalledWith('WebSocket 连接监听器执行失败:', expect.any(Error))
    expect(console.error).toHaveBeenCalledWith(
      '统一 WebSocket 重连监听器执行失败:',
      expect.any(Error)
    )
  })

  it('重连监听器接收未恢复的订阅，心跳在 socket 非 OPEN 时不发 ping', async () => {
    const { client, socket } = await connectAndOpen()
    const subscribePromise = client.subscribe('logs', 'main', { replay: 1 })
    await flushMicrotasks()
    socket.serverMessage({ op: 'response', id: socket.lastSent().id, ok: true, data: {} })
    await subscribePromise

    const onReconnect = vi.fn()
    client.onReconnect(onReconnect)
    socket.serverClose(1006)
    await vi.advanceTimersByTimeAsync(1000)
    await flushMicrotasks()
    const nextSocket = FakeWebSocket.instances[1]
    nextSocket.serverOpen()
    await flushMicrotasks()
    nextSocket.serverMessage({
      op: 'response',
      id: nextSocket.lastSent().id,
      ok: false,
      error: { message: '恢复失败' },
    })
    await flushMicrotasks()
    expect(onReconnect).toHaveBeenCalledExactlyOnceWith([
      { domain: 'logs', topic: 'main', data: { replay: 1 } },
    ])
    expect(console.error).toHaveBeenCalledWith('恢复统一 WebSocket 订阅失败:', expect.any(Error))

    nextSocket.readyState = FakeWebSocket.CLOSED
    const sentBefore = nextSocket.sent.length
    await vi.advanceTimersByTimeAsync(30000)
    expect(nextSocket.sent).toHaveLength(sentBefore)
  })

  it('重复 disconnect 不会重复广播 idle；未识别 op 被忽略', async () => {
    const client = await loadClient()
    const connections: boolean[] = []
    client.onConnectionChange((connected) => connections.push(connected))
    client.disconnect()
    client.disconnect()
    expect(connections).toEqual([false])

    const opened = await connectAndOpen()
    const received = vi.fn()
    opened.client.addEventListener(received)
    opened.socket.serverMessage({ op: 'unknown', data: {} })
    expect(received).not.toHaveBeenCalled()
  })

  it('subscribe 省略 data 时发送空对象；重连 connect 失败会记日志', async () => {
    const { client, socket } = await connectAndOpen()
    const subscribePromise = client.subscribe('logs', 'main')
    await flushMicrotasks()
    expect(socket.lastSent()).toMatchObject({
      op: 'subscribe',
      domain: 'logs',
      topic: 'main',
      data: {},
    })
    socket.serverMessage({ op: 'response', id: socket.lastSent().id, ok: true, data: {} })
    await subscribePromise

    apiState.wsBaseUrl = ''
    socket.serverClose(1006)
    await vi.advanceTimersByTimeAsync(1000)
    await flushMicrotasks()
    expect(console.error).toHaveBeenCalledWith('统一 WebSocket 重连失败:', expect.any(Error))
  })

  it('重连时 基址解析失败会继续按退避重试，直到恢复', async () => {
    apiState.settings = { wsMaxReconnectAttempts: 5, wsReconnectInterval: 1000 }
    const { client, socket } = await connectAndOpen()

    apiState.wsBaseError = new Error('后端重启中')
    socket.serverClose(1006)

    // 第 1 次重连（1000ms）：基址解析失败，未创建 socket
    await vi.advanceTimersByTimeAsync(1000)
    await flushMicrotasks()
    expect(FakeWebSocket.instances).toHaveLength(1)

    // 后端恢复后，第 2 次重连（2000ms 退避）成功建连
    apiState.wsBaseError = null
    await vi.advanceTimersByTimeAsync(2000)
    await flushMicrotasks()
    expect(FakeWebSocket.instances).toHaveLength(2)
    FakeWebSocket.instances[1]?.serverOpen()
    await flushMicrotasks()
    expect(client.getStatus()).toBe('connected')
  })

  it('首次 connect 因基址解析失败时也会自动安排重连', async () => {
    apiState.wsBaseError = new Error('后端尚未就绪')
    const client = await loadClient()
    await expect(client.connect()).rejects.toThrow('无法建立统一 WebSocket 连接')

    apiState.wsBaseError = null
    await vi.advanceTimersByTimeAsync(1000)
    await flushMicrotasks()
    expect(FakeWebSocket.instances).toHaveLength(1)
    FakeWebSocket.instances[0]?.serverOpen()
    await flushMicrotasks()
    expect(client.getStatus()).toBe('connected')
  })

  it('同一次断线的多个 close 回调只安排一次重连', async () => {
    apiState.settings = { wsMaxReconnectAttempts: 5, wsReconnectInterval: 1000 }
    const { socket } = await connectAndOpen()
    socket.serverError()
    socket.serverClose(1006)
    socket.serverClose(1006)

    await vi.advanceTimersByTimeAsync(1000)
    await flushMicrotasks()
    expect(FakeWebSocket.instances).toHaveLength(2)
  })

  it('重连次数耗尽后，网络恢复 online 事件会重置次数并立即重连', async () => {
    apiState.settings = { wsMaxReconnectAttempts: 1, wsReconnectInterval: 1000 }
    const { client, socket } = await connectAndOpen()

    socket.serverClose(1006)
    await vi.advanceTimersByTimeAsync(1000)
    await flushMicrotasks()
    FakeWebSocket.instances[1]?.serverClose(1006)
    await vi.advanceTimersByTimeAsync(600000)
    await flushMicrotasks()
    expect(FakeWebSocket.instances).toHaveLength(2)

    window.dispatchEvent(new Event('online'))
    await flushMicrotasks()
    expect(FakeWebSocket.instances).toHaveLength(3)
    FakeWebSocket.instances[2]?.serverOpen()
    await flushMicrotasks()
    expect(client.getStatus()).toBe('connected')
  })

  it('页面重新可见时跳过退避等待立即重连；隐藏或已连接时不触发', async () => {
    apiState.settings = { wsMaxReconnectAttempts: 5, wsReconnectInterval: 10000 }
    const visibility = { value: 'hidden' as DocumentVisibilityState }
    vi.spyOn(document, 'visibilityState', 'get').mockImplementation(() => visibility.value)
    const { socket } = await connectAndOpen()

    // 连接正常时可见性变化不做任何事
    visibility.value = 'visible'
    document.dispatchEvent(new Event('visibilitychange'))
    await flushMicrotasks()
    expect(FakeWebSocket.instances).toHaveLength(1)

    socket.serverClose(1006)
    visibility.value = 'hidden'
    document.dispatchEvent(new Event('visibilitychange'))
    await flushMicrotasks()
    expect(FakeWebSocket.instances).toHaveLength(1)

    visibility.value = 'visible'
    document.dispatchEvent(new Event('visibilitychange'))
    await flushMicrotasks()
    expect(FakeWebSocket.instances).toHaveLength(2)

    // 原退避计时器已取消，不会再额外建连
    FakeWebSocket.instances[1]?.serverOpen()
    await vi.advanceTimersByTimeAsync(60000)
    expect(FakeWebSocket.instances).toHaveLength(2)
  })

  it('手动断开后 online 事件不会触发重连', async () => {
    const { client, socket } = await connectAndOpen()
    socket.serverClose(1006)
    client.disconnect()

    window.dispatchEvent(new Event('online'))
    await vi.advanceTimersByTimeAsync(600000)
    await flushMicrotasks()
    expect(FakeWebSocket.instances).toHaveLength(1)
  })
})
