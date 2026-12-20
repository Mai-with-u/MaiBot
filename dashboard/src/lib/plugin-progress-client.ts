import type { PluginLoadProgress } from '@/lib/plugin-api/types'

import { unifiedWsClient } from './unified-ws'

type ProgressListener = (progress: PluginLoadProgress) => void

export interface PluginProgressSubscribeOptions {
  pluginId?: string
  operations?: ReadonlyArray<PluginLoadProgress['operation']>
}

interface ProgressSubscriptionEntry {
  listener: ProgressListener
  options?: PluginProgressSubscribeOptions
}

export function matchesProgressFilter(
  progress: PluginLoadProgress,
  options?: PluginProgressSubscribeOptions
): boolean {
  if (!options) return true
  if (options.pluginId !== undefined && progress.plugin_id !== options.pluginId) {
    return false
  }
  if (options.operations && !options.operations.includes(progress.operation)) {
    return false
  }
  return true
}

class PluginProgressClient {
  private initialized = false
  private subscribePromise: Promise<void> | null = null
  private subscriptions: Set<ProgressSubscriptionEntry> = new Set()
  private subscriptionActive = false
  private unsubscribePromise: Promise<void> | null = null

  private initialize(): void {
    if (this.initialized) {
      return
    }

    unifiedWsClient.addEventListener((message) => {
      if (message.domain !== 'plugin_progress') {
        return
      }

      const progress = message.data.progress as PluginLoadProgress | undefined
      if (!progress) {
        return
      }

      this.subscriptions.forEach((entry) => {
        if (!matchesProgressFilter(progress, entry.options)) {
          return
        }
        try {
          entry.listener(progress)
        } catch (error) {
          console.error('插件进度监听器执行失败:', error)
          this.subscriptions.delete(entry)
        }
      })
    })

    this.initialized = true
  }

  private ensureSubscribed(): Promise<void> {
    if (this.subscriptionActive) {
      return Promise.resolve()
    }
    if (!this.subscribePromise) {
      const promise = (async () => {
        if (this.unsubscribePromise) {
          await this.unsubscribePromise.catch(() => undefined)
        }
        if (this.subscriptions.size === 0) {
          this.subscriptionActive = false
          return
        }
        await unifiedWsClient.subscribe('plugin_progress', 'main')
        if (this.subscriptions.size === 0) {
          this.subscriptionActive = false
          await unifiedWsClient.unsubscribe('plugin_progress', 'main').catch((error) => {
            console.error('退订插件进度失败:', error)
          })
          return
        }
        this.subscriptionActive = true
      })().finally(() => {
        if (this.subscribePromise === promise) {
          this.subscribePromise = null
        }
      })
      this.subscribePromise = promise
    }
    return this.subscribePromise
  }

  async subscribe(
    listener: ProgressListener,
    options?: PluginProgressSubscribeOptions
  ): Promise<() => Promise<void>> {
    this.initialize()
    const entry: ProgressSubscriptionEntry = { listener, options }
    this.subscriptions.add(entry)

    try {
      await this.ensureSubscribed()
    } catch (error) {
      this.subscriptions.delete(entry)
      throw error
    }

    let unsubscribed = false
    return async () => {
      if (unsubscribed) {
        return
      }
      unsubscribed = true
      this.subscriptions.delete(entry)
      if (this.subscriptions.size === 0 && this.subscriptionActive) {
        this.subscriptionActive = false
        const unsubPromise = unifiedWsClient
          .unsubscribe('plugin_progress', 'main')
          .then(() => undefined)
          .finally(() => {
            if (this.unsubscribePromise === unsubPromise) {
              this.unsubscribePromise = null
            }
          })
        this.unsubscribePromise = unsubPromise
        await unsubPromise
      }
    }
  }
}

export const pluginProgressClient = new PluginProgressClient()
