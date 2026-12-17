import { getWsBaseUrl } from '@/lib/api-base'

import { getSetting } from './settings-manager'

export type ConnectionStatus = 'idle' | 'connecting' | 'connected'

export interface WsErrorPayload {
  code?: string
  message: string
}

export interface WsEventEnvelope {
  op: 'event'
  domain: string
  event: string
  session?: string
  topic?: string
  data: Record<string, unknown>
}

interface WsResponseEnvelope {
  op: 'response'
  id?: string
  ok: boolean
  data?: Record<string, unknown>
  error?: WsErrorPayload
}

interface WsPongEnvelope {
  op: 'pong'
  ts: number
}

type WsServerEnvelope = WsEventEnvelope | WsPongEnvelope | WsResponseEnvelope

interface PendingRequest {
  reject: (error: Error) => void
  resolve: (data: Record<string, unknown>) => void
  timeoutId: number
}

interface SubscriptionDefinition {
  data?: Record<string, unknown>
  domain: string
  topic: string
}

type EventListener = (message: WsEventEnvelope) => void
type ConnectionListener = (connected: boolean) => void
type ReconnectListener = (failedSubscriptions: readonly SubscriptionDefinition[]) => void

function isResponseEnvelope(message: WsServerEnvelope): message is WsResponseEnvelope {
  return message.op === 'response'
}

function isEventEnvelope(message: WsServerEnvelope): message is WsEventEnvelope {
  return message.op === 'event'
}

class UnifiedWebSocketClient {
  private readonly heartbeatIntervalMs = 30000
  private readonly heartbeatTimeoutMs = 90000
  private connectPromise: Promise<void> | null = null
  private connectionListeners: Set<ConnectionListener> = new Set()
  private eventListeners: Set<EventListener> = new Set()
  private readonly defaultSubscriberTokens: Map<string, symbol> = new Map()
  private hasConnectedOnce = false
  private heartbeatIntervalId: number | null = null
  private lastInboundAt = 0
  private manualDisconnect = false
  private pendingRequests: Map<string, PendingRequest> = new Map()
  private reconnectAttempts = 0
  private reconnectListeners: Set<ReconnectListener> = new Set()
  private reconnectTimeout: number | null = null
  private recoveryWatchEnabled = false
  private requestCounter = 0
  private status: ConnectionStatus = 'idle'
  private subscribersByChannel: Map<string, Map<unknown, SubscriptionDefinition>> = new Map()
  private subscriptions: Map<string, SubscriptionDefinition> = new Map()
  private ws: WebSocket | null = null

  private getReconnectDelay(): number {
    const baseDelay = getSetting('wsReconnectInterval')
    return Math.min(baseDelay * Math.max(this.reconnectAttempts, 1), 30000)
  }

  private getMaxReconnectAttempts(): number {
    return getSetting('wsMaxReconnectAttempts')
  }

  private getSubscriptionKey(domain: string, topic: string): string {
    return `${domain}:${topic}`
  }

  private resolveSubscriberToken(key: string, subscriberToken?: unknown): unknown {
    if (subscriberToken !== undefined) {
      return subscriberToken
    }
    let token = this.defaultSubscriberTokens.get(key)
    if (!token) {
      token = Symbol(`default-subscriber:${key}`)
      this.defaultSubscriberTokens.set(key, token)
    }
    return token
  }

  private nextRequestId(): string {
    this.requestCounter += 1
    return `ws-${Date.now()}-${this.requestCounter}`
  }

  private setStatus(status: ConnectionStatus): void {
    if (this.status === status) {
      return
    }

    this.status = status
    const connected = status === 'connected'
    this.connectionListeners.forEach((listener) => {
      try {
        listener(connected)
      } catch (error) {
        console.error('WebSocket 连接监听器执行失败:', error)
      }
    })
  }

  private stopHeartbeat(): void {
    if (this.heartbeatIntervalId !== null) {
      clearInterval(this.heartbeatIntervalId)
      this.heartbeatIntervalId = null
    }
  }

  private startHeartbeat(): void {
    this.stopHeartbeat()
    this.heartbeatIntervalId = window.setInterval(() => {
      if (this.ws?.readyState !== WebSocket.OPEN) {
        return
      }

      const now = Date.now()
      if (this.lastInboundAt > 0 && now - this.lastInboundAt > this.heartbeatTimeoutMs) {
        console.warn('统一 WebSocket 心跳超时，准备重连')
        void this.restart().catch((error) => {
          console.error('统一 WebSocket 心跳重连失败:', error)
        })
        return
      }

      this.ws.send(JSON.stringify({ op: 'ping' }))
    }, this.heartbeatIntervalMs)
  }

  private clearReconnectTimer(): void {
    if (this.reconnectTimeout !== null) {
      clearTimeout(this.reconnectTimeout)
      this.reconnectTimeout = null
    }
  }

  // 网络恢复或页面重新可见时立即重连，不必等退避计时器，也能救回已放弃重连的连接
  private readonly handleRecoverySignal = (): void => {
    if (document.visibilityState === 'hidden') {
      return
    }
    if (this.manualDisconnect || this.status !== 'idle' || this.reconnectAttempts === 0) {
      return
    }

    this.clearReconnectTimer()
    this.reconnectAttempts = 0
    void this.connect().catch((error) => {
      console.error('统一 WebSocket 恢复连接失败:', error)
    })
  }

  private setRecoveryWatch(enabled: boolean): void {
    if (typeof window === 'undefined' || this.recoveryWatchEnabled === enabled) {
      return
    }

    this.recoveryWatchEnabled = enabled
    const method = enabled ? 'addEventListener' : 'removeEventListener'
    window[method]('online', this.handleRecoverySignal)
    document[method]('visibilitychange', this.handleRecoverySignal)
  }

  private rejectPendingRequests(error: Error): void {
    this.pendingRequests.forEach((pendingRequest, requestId) => {
      clearTimeout(pendingRequest.timeoutId)
      pendingRequest.reject(error)
      this.pendingRequests.delete(requestId)
    })
  }

  private scheduleReconnect(): void {
    if (this.manualDisconnect || this.reconnectTimeout !== null) {
      return
    }

    this.setRecoveryWatch(true)
    if (this.reconnectAttempts >= this.getMaxReconnectAttempts()) {
      console.warn(`统一 WebSocket 达到最大重连次数 (${this.getMaxReconnectAttempts()})，停止重连`)
      return
    }

    this.reconnectAttempts += 1
    const delay = this.getReconnectDelay()
    this.reconnectTimeout = window.setTimeout(() => {
      this.reconnectTimeout = null
      void this.connect().catch((error) => {
        console.error('统一 WebSocket 重连失败:', error)
      })
    }, delay)
  }

  private async createWebSocketUrl(): Promise<string | null> {
    try {
      const wsBaseUrl = await getWsBaseUrl()
      if (!wsBaseUrl) {
        return null
      }
      return `${wsBaseUrl}/api/webui/ws`
    } catch (error) {
      console.error('构建统一 WebSocket 地址失败:', error)
      return null
    }
  }

  private async sendRequest(
    payload: Record<string, unknown>,
    timeoutMs = 10000
  ): Promise<Record<string, unknown>> {
    const socket = this.ws
    if (socket?.readyState !== WebSocket.OPEN) {
      throw new Error('统一 WebSocket 尚未连接')
    }

    const requestId = payload.id as string
    return await new Promise<Record<string, unknown>>((resolve, reject) => {
      const timeoutId = window.setTimeout(() => {
        this.pendingRequests.delete(requestId)
        reject(new Error(`统一 WebSocket 请求超时: ${requestId}`))
      }, timeoutMs)

      this.pendingRequests.set(requestId, {
        resolve,
        reject,
        timeoutId,
      })
      try {
        socket.send(JSON.stringify(payload))
      } catch (error) {
        clearTimeout(timeoutId)
        this.pendingRequests.delete(requestId)
        reject(error instanceof Error ? error : new Error(String(error)))
      }
    })
  }

  private async restoreState(shouldNotifyReconnect: boolean): Promise<void> {
    const socket = this.ws
    const subscriptions = Array.from(this.subscriptions)
    const failed: SubscriptionDefinition[] = []
    for (const [key, subscription] of subscriptions) {
      // 前一个主题等待 ACK 期间，页面可能已退订或重新订阅后面的主题。
      if (this.subscriptions.get(key) !== subscription) continue
      try {
        await this.sendRequest({
          op: 'subscribe',
          id: this.nextRequestId(),
          domain: subscription.domain,
          topic: subscription.topic,
          data: subscription.data ?? {},
        })
      } catch (error) {
        failed.push(subscription)
        console.error('恢复统一 WebSocket 订阅失败:', error)
      }
      if (this.ws !== socket) return
    }

    if (shouldNotifyReconnect) {
      const pending = failed.filter(
        (item) => this.subscriptions.get(this.getSubscriptionKey(item.domain, item.topic)) === item
      )
      this.reconnectListeners.forEach((listener) => {
        try {
          listener(pending)
        } catch (error) {
          console.error('统一 WebSocket 重连监听器执行失败:', error)
        }
      })
    }
  }

  private handleServerMessage(socket: WebSocket, rawData: string): void {
    if (this.ws !== socket) {
      return
    }

    // 任何下行数据都说明连接存活；pong 可能排在大批量事件之后，不能只靠它判活
    this.lastInboundAt = Date.now()

    let message: WsServerEnvelope
    try {
      message = JSON.parse(rawData) as WsServerEnvelope
    } catch (error) {
      console.error('解析统一 WebSocket 消息失败:', error)
      return
    }

    if (message.op === 'pong') {
      return
    }

    if (isResponseEnvelope(message)) {
      const requestId = message.id
      if (!requestId) {
        return
      }

      const pendingRequest = this.pendingRequests.get(requestId)
      if (!pendingRequest) {
        return
      }

      clearTimeout(pendingRequest.timeoutId)
      this.pendingRequests.delete(requestId)
      if (message.ok) {
        pendingRequest.resolve(message.data ?? {})
      } else {
        pendingRequest.reject(new Error(message.error?.message ?? '统一 WebSocket 请求失败'))
      }
      return
    }

    if (isEventEnvelope(message)) {
      this.eventListeners.forEach((listener) => {
        try {
          listener(message)
        } catch (error) {
          console.error('统一 WebSocket 事件监听器执行失败:', error)
        }
      })
    }
  }

  /** 丢弃当前 socket 的全部运行态；之后该 socket 的回调都会被视为过期而忽略 */
  private releaseSocket(reason: Error): void {
    this.stopHeartbeat()
    this.lastInboundAt = 0
    this.ws = null
    this.connectPromise = null
    this.setStatus('idle')
    this.rejectPendingRequests(reason)
  }

  private handleClose(socket: WebSocket, event: CloseEvent): void {
    if (this.ws !== socket) {
      return
    }

    this.releaseSocket(new Error(`统一 WebSocket 已关闭 (${event.code})`))

    if (event.code === 4001) {
      this.manualDisconnect = true
      this.setRecoveryWatch(false)
      if (window.location.pathname !== '/auth') {
        window.location.href = '/auth'
      }
      return
    }

    this.scheduleReconnect()
  }

  async connect(): Promise<void> {
    if (this.ws?.readyState === WebSocket.OPEN) {
      return
    }

    if (this.connectPromise) {
      return await this.connectPromise
    }

    if (this.ws) {
      this.releaseSocket(new Error('统一 WebSocket 连接已重置'))
    }

    this.manualDisconnect = false
    this.setStatus('connecting')

    let connectPromise: Promise<void> | null = null
    connectPromise = (async () => {
      const wsUrl = await this.createWebSocketUrl()
      if (this.manualDisconnect || this.connectPromise !== connectPromise) {
        throw new Error(
          this.manualDisconnect ? '统一 WebSocket 已手动断开' : '统一 WebSocket 正在重启'
        )
      }
      if (!wsUrl) {
        this.setStatus('idle')
        // 后端重启期间 token 接口也不可用；此时尚未创建 socket，不会有 close 事件驱动重连
        this.scheduleReconnect()
        throw new Error('无法建立统一 WebSocket 连接')
      }

      await new Promise<void>((resolve, reject) => {
        let settled = false
        const socket = new WebSocket(wsUrl)
        this.ws = socket

        socket.onopen = () => {
          if (this.ws !== socket) {
            socket.close()
            return
          }

          settled = true
          const shouldNotifyReconnect = this.hasConnectedOnce
          this.hasConnectedOnce = true
          this.reconnectAttempts = 0
          this.clearReconnectTimer()
          this.setRecoveryWatch(false)
          this.lastInboundAt = Date.now()
          this.startHeartbeat()
          this.setStatus('connected')
          resolve()
          void this.restoreState(shouldNotifyReconnect)
        }

        socket.onmessage = (event) => {
          this.handleServerMessage(socket, event.data)
        }

        socket.onerror = () => {
          if (this.ws !== socket) {
            return
          }

          if (!settled) {
            settled = true
            reject(new Error('统一 WebSocket 连接失败'))
          }
        }

        socket.onclose = (event) => {
          if (!settled) {
            settled = true
            reject(new Error(`统一 WebSocket 已关闭 (${event.code})`))
          }
          this.handleClose(socket, event)
        }
      })
    })()
    this.connectPromise = connectPromise

    try {
      await connectPromise
    } finally {
      // restart 可能已换上新的握手 Promise，只清理属于本次握手的引用
      if (this.connectPromise === connectPromise) {
        this.connectPromise = null
      }
    }
  }

  disconnect(): void {
    this.manualDisconnect = true
    this.clearReconnectTimer()
    this.setRecoveryWatch(false)
    const socket = this.ws
    this.releaseSocket(new Error('统一 WebSocket 已手动断开'))
    socket?.close()
  }

  async restart(): Promise<void> {
    this.manualDisconnect = false
    this.clearReconnectTimer()
    const socket = this.ws
    if (socket) {
      // 半开连接上 close() 可能迟迟等不到 close 事件，先丢弃旧 socket 再立即重建
      this.releaseSocket(new Error('统一 WebSocket 正在重启'))
      socket.close()
    }
    await this.connect()
  }

  async call(params: {
    data?: Record<string, unknown>
    domain: string
    method: string
    session?: string
    timeoutMs?: number
  }): Promise<Record<string, unknown>> {
    await this.connect()
    const requestId = this.nextRequestId()
    return await this.sendRequest(
      {
        op: 'call',
        id: requestId,
        domain: params.domain,
        method: params.method,
        session: params.session,
        data: params.data ?? {},
      },
      params.timeoutMs
    )
  }

  async subscribe(
    domain: string,
    topic: string,
    data?: Record<string, unknown>,
    subscriberToken?: unknown
  ): Promise<Record<string, unknown>> {
    await this.connect()
    const key = this.getSubscriptionKey(domain, topic)
    const token = this.resolveSubscriberToken(key, subscriberToken)
    const subscription: SubscriptionDefinition = {
      domain,
      topic,
      data,
    }

    let channelMap = this.subscribersByChannel.get(key)
    if (!channelMap) {
      channelMap = new Map()
      this.subscribersByChannel.set(key, channelMap)
    }
    const previousChannelSubscription = this.subscriptions.get(key)
    const previousTokenSubscription = channelMap.get(token)
    channelMap.set(token, subscription)
    this.subscriptions.set(key, subscription)

    try {
      return await this.sendRequest({
        op: 'subscribe',
        id: this.nextRequestId(),
        domain,
        topic,
        data: data ?? {},
      })
    } catch (error) {
      const currentMap = this.subscribersByChannel.get(key)
      if (currentMap && currentMap.get(token) === subscription) {
        if (previousTokenSubscription) {
          currentMap.set(token, previousTokenSubscription)
        } else {
          currentMap.delete(token)
        }
        if (currentMap.size === 0) {
          this.subscribersByChannel.delete(key)
          this.subscriptions.delete(key)
        } else if (this.subscriptions.get(key) === subscription) {
          const fallback = previousChannelSubscription ?? Array.from(currentMap.values()).at(-1)
          if (fallback) {
            this.subscriptions.set(key, fallback)
          }
        }
      }
      throw error
    }
  }

  async unsubscribe(
    domain: string,
    topic: string,
    subscriberToken?: unknown
  ): Promise<Record<string, unknown> | null> {
    const key = this.getSubscriptionKey(domain, topic)
    const channelMap = this.subscribersByChannel.get(key)

    if (subscriberToken !== undefined) {
      if (!channelMap || !channelMap.has(subscriberToken)) {
        return null
      }
      const removed = channelMap.get(subscriberToken)
      channelMap.delete(subscriberToken)
      if (channelMap.size > 0) {
        if (this.subscriptions.get(key) === removed) {
          const nextActive = Array.from(channelMap.values()).at(-1)
          if (nextActive) {
            this.subscriptions.set(key, nextActive)
          }
        }
        return null
      }
      this.subscribersByChannel.delete(key)
      this.subscriptions.delete(key)
    } else if (channelMap) {
      const defaultToken = this.defaultSubscriberTokens.get(key)
      if (defaultToken !== undefined && channelMap.has(defaultToken)) {
        const removed = channelMap.get(defaultToken)
        channelMap.delete(defaultToken)
        if (channelMap.size > 0) {
          if (this.subscriptions.get(key) === removed) {
            const nextActive = Array.from(channelMap.values()).at(-1)
            if (nextActive) {
              this.subscriptions.set(key, nextActive)
            }
          }
          return null
        }
      } else if (channelMap.size > 0) {
        return null
      }
      this.subscribersByChannel.delete(key)
      this.subscriptions.delete(key)
    } else {
      this.subscriptions.delete(key)
    }

    if (this.ws?.readyState !== WebSocket.OPEN) {
      return null
    }

    return await this.sendRequest({
      op: 'unsubscribe',
      id: this.nextRequestId(),
      domain,
      topic,
      data: {},
    })
  }

  addEventListener(listener: EventListener): () => void {
    this.eventListeners.add(listener)
    return () => {
      this.eventListeners.delete(listener)
    }
  }

  onConnectionChange(listener: ConnectionListener): () => void {
    this.connectionListeners.add(listener)
    listener(this.status === 'connected')
    return () => {
      this.connectionListeners.delete(listener)
    }
  }

  onReconnect(listener: ReconnectListener): () => void {
    this.reconnectListeners.add(listener)
    return () => {
      this.reconnectListeners.delete(listener)
    }
  }

  getStatus(): ConnectionStatus {
    return this.status
  }
}

export const unifiedWsClient = new UnifiedWebSocketClient()
