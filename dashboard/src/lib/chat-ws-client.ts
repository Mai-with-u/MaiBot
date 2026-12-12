import { unifiedWsClient, type ConnectionStatus } from './unified-ws'

const SESSION_RELEASE_DELAY_MS = 5 * 60 * 1000

interface ChatSessionOpenPayload {
  client?: {
    type?: 'webui' | 'floating' | 'launcher'
    name?: string
    version?: string
  }
  group_id?: string
  group_name?: string
  person_id?: string
  platform?: string
  user_id?: string
  user_name?: string
}

export interface ChatImagePayload {
  name: string
  mime_type: string
  base64: string
}

interface ChatSendOptions {
  files?: Array<{ file_ref: string; name: string }>
  images?: ChatImagePayload[]
  emojis?: ChatImagePayload[]
}

type ChatSessionListener = (message: Record<string, unknown>) => void

/** 浅层比较两个 session.open 负载是否完全一致。 */
function arePayloadsEqual(left: ChatSessionOpenPayload, right: ChatSessionOpenPayload): boolean {
  const keys = new Set<keyof ChatSessionOpenPayload>([
    ...(Object.keys(left) as Array<keyof ChatSessionOpenPayload>),
    ...(Object.keys(right) as Array<keyof ChatSessionOpenPayload>),
  ])
  for (const key of keys) {
    if (key === 'client') {
      if (JSON.stringify(left.client ?? {}) !== JSON.stringify(right.client ?? {})) {
        return false
      }
      continue
    }
    if (left[key] !== right[key]) {
      return false
    }
  }
  return true
}

class ChatWsClient {
  private initialized = false
  private listeners: Map<string, Set<ChatSessionListener>> = new Map()
  private sessionPayloads: Map<string, ChatSessionOpenPayload> = new Map()
  // 记录当前 WS 连接上已打开的会话，避免 React StrictMode 双挂载重复发送 ``session.open``。
  private openedSessions: Set<string> = new Set()
  // 记录正在进行中的打开请求，使同一会话的重复调用复用同一个 Promise。
  private pendingOpens = new Map<string, Promise<Record<string, unknown>>>()
  // 页面切换时暂时保留逻辑会话，避免路由卸载立即触发关闭和重建。
  private pendingReleases: Map<string, ReturnType<typeof setTimeout>> = new Map()

  private cancelPendingRelease(sessionId: string): boolean {
    const releaseTimer = this.pendingReleases.get(sessionId)
    if (releaseTimer === undefined) {
      return false
    }

    clearTimeout(releaseTimer)
    this.pendingReleases.delete(sessionId)
    return true
  }

  private initialize(): void {
    if (this.initialized) {
      return
    }

    unifiedWsClient.addEventListener((message) => {
      if (message.domain !== 'chat' || !message.session) {
        return
      }

      const sessionListeners = this.listeners.get(message.session)
      if (!sessionListeners) {
        return
      }

      sessionListeners.forEach((listener) => {
        try {
          listener(message.data)
        } catch (error) {
          console.error('聊天会话监听器执行失败:', error)
        }
      })
    })

    unifiedWsClient.onConnectionChange((connected) => {
      if (!connected) {
        // 连接断开后，下次重新连上需要重新发送 session.open。
        this.openedSessions.clear()
        this.pendingOpens.clear()
        return
      }
      // 首次握手失败后也会走到这里。仍在等待连接的打开请求会自行发送。
      for (const [sessionId, payload] of this.sessionPayloads) {
        // 已离开页面的会话等重新挂载时再同步历史。
        if (this.pendingReleases.has(sessionId)) continue
        if (this.pendingOpens.has(sessionId) || this.openedSessions.has(sessionId)) continue
        void this.requestOpen(sessionId, payload, true).catch((error) => {
          console.error(`恢复聊天会话失败 (${sessionId}):`, error)
        })
      }
    })

    this.initialized = true
  }

  async openSession(sessionId: string, payload: ChatSessionOpenPayload): Promise<void> {
    this.initialize()

    const isResuming = this.cancelPendingRelease(sessionId)
    const previousPayload = this.sessionPayloads.get(sessionId)

    // 不同虚拟身份不能共享上一次打开的结果。
    const inflight = this.pendingOpens.get(sessionId)
    if (inflight) {
      await inflight
      if (
        previousPayload &&
        (previousPayload.person_id !== payload.person_id ||
          previousPayload.group_id !== payload.group_id ||
          previousPayload.platform !== payload.platform)
      ) {
        return this.openSession(sessionId, payload)
      }
      return
    }
    this.sessionPayloads.set(sessionId, payload)

    // 页面返回时复用服务端逻辑会话，并通过 restore 重新同步离开期间的聊天状态。
    // 普通重复调用仍直接跳过，避免重复下发历史记录。
    if (
      this.openedSessions.has(sessionId) &&
      previousPayload !== undefined &&
      arePayloadsEqual(previousPayload, payload) &&
      !isResuming
    ) {
      return
    }

    await this.requestOpen(sessionId, payload, isResuming)
  }

  private async requestOpen(
    sessionId: string,
    payload: ChatSessionOpenPayload,
    restore: boolean
  ): Promise<void> {
    // 重新绑定失败后服务端会解除旧身份，下一次打开必须重新请求。
    this.openedSessions.delete(sessionId)
    const openPromise = unifiedWsClient.call({
      domain: 'chat',
      method: 'session.open',
      session: sessionId,
      data: restore ? { ...payload, restore: true } : { ...payload },
    })

    this.pendingOpens.set(sessionId, openPromise)
    try {
      await openPromise
      if (this.pendingOpens.get(sessionId) === openPromise) this.openedSessions.add(sessionId)
    } finally {
      if (this.pendingOpens.get(sessionId) === openPromise) this.pendingOpens.delete(sessionId)
    }
  }

  releaseSession(sessionId: string): void {
    if (this.pendingReleases.has(sessionId) || !this.sessionPayloads.has(sessionId)) {
      return
    }

    const releaseTimer = setTimeout(() => {
      void this.closeSession(sessionId)
    }, SESSION_RELEASE_DELAY_MS)
    this.pendingReleases.set(sessionId, releaseTimer)
  }

  async closeSession(sessionId: string): Promise<void> {
    this.cancelPendingRelease(sessionId)
    this.sessionPayloads.delete(sessionId)
    const opened = this.openedSessions.delete(sessionId)
    const opening = this.pendingOpens.delete(sessionId)
    // 断线会释放旧连接上的全部会话，新连接只关闭实际打开过的标签。
    if ((!opened && !opening) || unifiedWsClient.getStatus() !== 'connected') {
      return
    }

    try {
      await unifiedWsClient.call({
        domain: 'chat',
        method: 'session.close',
        session: sessionId,
        data: {},
      })
    } catch (error) {
      console.warn(`关闭聊天会话失败 (${sessionId}):`, error)
    }
  }

  async sendMessage(
    sessionId: string,
    content: string,
    userName: string,
    options: ChatSendOptions = {}
  ): Promise<void> {
    await unifiedWsClient.call({
      domain: 'chat',
      method: 'message.send',
      session: sessionId,
      data: {
        content,
        images: options.images ?? [],
        emojis: options.emojis ?? [],
        files: options.files ?? [],
        user_name: userName,
      },
    })
  }

  async updateNickname(sessionId: string, userName: string): Promise<void> {
    const currentPayload = this.sessionPayloads.get(sessionId)
    if (currentPayload) {
      this.sessionPayloads.set(sessionId, {
        ...currentPayload,
        user_name: userName,
      })
    }

    await unifiedWsClient.call({
      domain: 'chat',
      method: 'session.update_nickname',
      session: sessionId,
      data: {
        user_name: userName,
      },
    })
  }

  onSessionMessage(sessionId: string, listener: ChatSessionListener): () => void {
    this.initialize()
    const sessionListeners = this.listeners.get(sessionId) ?? new Set<ChatSessionListener>()
    sessionListeners.add(listener)
    this.listeners.set(sessionId, sessionListeners)

    return () => {
      const currentListeners = this.listeners.get(sessionId)
      if (!currentListeners) {
        return
      }

      currentListeners.delete(listener)
      if (currentListeners.size === 0) {
        this.listeners.delete(sessionId)
      }
    }
  }

  onConnectionChange(listener: (connected: boolean) => void): () => void {
    return unifiedWsClient.onConnectionChange(listener)
  }

  onStatusChange(listener: (status: ConnectionStatus) => void): () => void {
    return unifiedWsClient.onStatusChange(listener)
  }

  async restart(): Promise<void> {
    await unifiedWsClient.restart()
  }
}

export const chatWsClient = new ChatWsClient()
