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

function matchesProgressFilter(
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
  private subscriptions: Set<ProgressSubscriptionEntry> = new Set()
  private subscriptionActive = false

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

  async subscribe(
    listener: ProgressListener,
    options?: PluginProgressSubscribeOptions
  ): Promise<() => Promise<void>> {
    this.initialize()
    const entry: ProgressSubscriptionEntry = { listener, options }
    this.subscriptions.add(entry)

    if (!this.subscriptionActive) {
      try {
        await unifiedWsClient.subscribe('plugin_progress', 'main')
        this.subscriptionActive = true
      } catch (error) {
        this.subscriptions.delete(entry)
        throw error
      }
    }

    return async () => {
      this.subscriptions.delete(entry)
      if (this.subscriptions.size === 0 && this.subscriptionActive) {
        this.subscriptionActive = false
        await unifiedWsClient.unsubscribe('plugin_progress', 'main')
      }
    }
  }
}

export const pluginProgressClient = new PluginProgressClient()
