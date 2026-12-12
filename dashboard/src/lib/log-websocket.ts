/**
 * 全局日志 WebSocket 管理器
 * 确保整个应用只通过统一连接层订阅日志流
 */

import { checkAuthStatus } from './auth'
import { getSetting } from './settings-manager'
import { unifiedWsClient } from './unified-ws'

export interface LogEntry {
  id: string
  timestamp: string
  level: 'DEBUG' | 'INFO' | 'WARNING' | 'ERROR' | 'CRITICAL'
  module: string
  moduleDisplayName?: string
  moduleBackgroundColor?: string
  moduleBold?: boolean
  moduleColor?: string
  message: string
}

type LogCallback = (logs: LogEntry[]) => void
type ConnectionCallback = (connected: boolean) => void

const LOG_NOTIFICATION_BATCH_MS = 50
const LOG_SUBSCRIPTION_RETRY_MS = 3000

export class LogWebSocketManager {
  private connectionCallbacks: Set<ConnectionCallback> = new Set()
  private initialized = false
  private isConnected = false
  private logCache: Map<string, LogEntry> = new Map()
  private logCallbacks: Set<LogCallback> = new Set()
  private logNotificationTimer: ReturnType<typeof setTimeout> | null = null
  private subscriptionRetryTimer: ReturnType<typeof setTimeout> | null = null
  private subscribePromise: Promise<void> | null = null
  private subscriptionActive = false
  private transportConnected = false

  private getMaxCacheSize(): number {
    return getSetting('logCacheSize')
  }

  private replaceLogs(entries: LogEntry[]): void {
    const maxCacheSize = this.getMaxCacheSize()
    const nextCache = new Map<string, LogEntry>()
    if (maxCacheSize <= 0) {
      this.logCache = nextCache
      return
    }

    for (const entry of entries.slice(-maxCacheSize)) {
      // 快照中若出现重复 ID，以最后一条为准并保持最后出现的顺序。
      nextCache.delete(entry.id)
      nextCache.set(entry.id, entry)
    }
    this.logCache = nextCache
  }

  private initialize(): void {
    if (this.initialized) {
      return
    }

    unifiedWsClient.addEventListener((message) => {
      if (message.domain !== 'logs') {
        return
      }

      if (message.event === 'snapshot') {
        const entries = Array.isArray(message.data.entries)
          ? (message.data.entries as LogEntry[])
          : []
        this.replaceLogs(entries)
        this.scheduleLogChange()
        return
      }

      if (message.event === 'entry' && message.data.entry) {
        this.appendLog(message.data.entry as LogEntry)
      }
    })

    unifiedWsClient.onConnectionChange((connected) => {
      this.transportConnected = connected
      if (!connected) {
        this.cancelSubscriptionRetry()
        this.updateConnectionState()
      } else {
        void this.connect()
      }
    })

    unifiedWsClient.onReconnect((failed) => {
      // 已有订阅由统一连接恢复。每次重新订阅都会触发服务端读取整份日志快照。
      if (!this.subscriptionActive) return
      if (failed.some(({ domain, topic }) => domain === 'logs' && topic === 'main')) {
        this.unsubscribe()
        void this.connect()
      }
      this.updateConnectionState()
    })

    this.initialized = true
  }

  private appendLog(log: LogEntry): void {
    if (this.logCache.has(log.id)) {
      return
    }

    const maxCacheSize = this.getMaxCacheSize()
    if (maxCacheSize <= 0) {
      return
    }

    this.logCache.set(log.id, log)
    while (this.logCache.size > maxCacheSize) {
      const oldestId = this.logCache.keys().next().value
      if (oldestId === undefined) {
        break
      }
      this.logCache.delete(oldestId)
    }
    this.scheduleLogChange()
  }

  private cancelLogNotification(): void {
    if (this.logNotificationTimer === null) {
      return
    }
    clearTimeout(this.logNotificationTimer)
    this.logNotificationTimer = null
  }

  private cancelSubscriptionRetry(): void {
    if (this.subscriptionRetryTimer === null) {
      return
    }
    clearTimeout(this.subscriptionRetryTimer)
    this.subscriptionRetryTimer = null
  }

  private scheduleSubscriptionRetry(): void {
    // 连接失败由统一客户端按设置退避。这里只重试在线时未获确认的日志订阅。
    if (
      !this.transportConnected ||
      !this.logCallbacks.size ||
      this.subscriptionRetryTimer !== null
    ) {
      return
    }

    this.subscriptionRetryTimer = setTimeout(() => {
      this.subscriptionRetryTimer = null
      void this.connect()
    }, LOG_SUBSCRIPTION_RETRY_MS)
  }

  private scheduleLogChange(): void {
    if (this.logCallbacks.size === 0 || this.logNotificationTimer !== null) {
      return
    }

    this.logNotificationTimer = setTimeout(() => {
      this.logNotificationTimer = null
      this.notifyLogChange()
    }, LOG_NOTIFICATION_BATCH_MS)
  }

  private notifyLogChange(): void {
    const logs = this.getAllLogs()
    this.logCallbacks.forEach((callback) => {
      try {
        callback(logs)
      } catch (error) {
        console.error('日志回调执行失败:', error)
      }
    })
  }

  private notifyConnection(connected: boolean): void {
    this.connectionCallbacks.forEach((callback) => {
      try {
        callback(connected)
      } catch (error) {
        console.error('连接状态回调执行失败:', error)
      }
    })
  }

  private updateConnectionState(): void {
    const connected = this.subscriptionActive && this.transportConnected
    if (connected === this.isConnected) {
      return
    }
    this.isConnected = connected
    this.notifyConnection(connected)
  }

  private unsubscribe(): void {
    this.subscriptionActive = false
    void unifiedWsClient.unsubscribe('logs', 'main').catch((error) => {
      console.error('取消日志流订阅失败:', error)
    })
  }

  private async startSubscription(): Promise<void> {
    if (!(await checkAuthStatus()) || !this.logCallbacks.size) return
    this.initialize()
    try {
      await unifiedWsClient.subscribe('logs', 'main', { replay: this.getMaxCacheSize() })
      this.cancelSubscriptionRetry()
      this.subscriptionActive = true
    } catch (error) {
      // subscribe 在 ACK 前登记期望订阅，失败时同步撤销。
      this.unsubscribe()
      this.scheduleSubscriptionRetry()
      throw error
    }
  }

  async connect(): Promise<void> {
    if (
      window.location.pathname === '/auth' ||
      this.logCallbacks.size === 0 ||
      this.subscriptionActive
    ) {
      return
    }

    this.subscribePromise ??= this.startSubscription()
      .catch((error) => console.error('订阅日志流失败:', error))
      .finally(() => {
        this.subscribePromise = null
        // 快速切回日志页时复用在途订阅。收到 ACK 后仍无人监听才退订一次。
        if (!this.logCallbacks.size) this.disconnect()
        else this.updateConnectionState()
      })
    return this.subscribePromise
  }

  disconnect(): void {
    this.cancelLogNotification()
    this.cancelSubscriptionRetry()
    if (this.subscriptionActive) this.unsubscribe()
    this.updateConnectionState()
  }

  onLog(callback: LogCallback): () => void {
    const shouldConnect = this.logCallbacks.size === 0
    this.logCallbacks.add(callback)
    if (shouldConnect) {
      void this.connect()
    }

    let subscribed = true
    return () => {
      if (!subscribed) {
        return
      }
      subscribed = false
      this.logCallbacks.delete(callback)
      if (this.logCallbacks.size === 0) {
        this.disconnect()
      }
    }
  }

  onConnectionChange(callback: ConnectionCallback): () => void {
    this.connectionCallbacks.add(callback)
    callback(this.isConnected)
    return () => this.connectionCallbacks.delete(callback)
  }

  getAllLogs(): LogEntry[] {
    return Array.from(this.logCache.values())
  }

  clearLogs(): void {
    this.logCache.clear()
    this.cancelLogNotification()
    this.notifyLogChange()
  }

  /** 将撤销快照合并回缓存前列，保留撤销窗口期间新到达的实时日志。 */
  restoreLogs(entries: LogEntry[]): void {
    if (entries.length === 0) return
    const current = this.getAllLogs()
    this.replaceLogs([...entries, ...current])
    this.cancelLogNotification()
    this.notifyLogChange()
  }

  getConnectionStatus(): boolean {
    return this.isConnected
  }
}

export const logWebSocket = new LogWebSocketManager()
