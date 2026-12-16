import { useSyncExternalStore } from 'react'

import type { BotAction, HostBot, HostBotList } from './api'

export interface HostMode {
  host: boolean
  authenticated: boolean
  selected_bot_id: string | null
  selected_bot_running: boolean
}

export interface HostRuntime extends HostMode {
  bots: HostBot[]
}

let state: HostRuntime = {
  host: false,
  authenticated: false,
  selected_bot_id: null,
  selected_bot_running: false,
  bots: [],
}
// 轮询时间和错误只由管理页订阅，状态未变时保持业务页的运行时快照。
const emptyListStatus = { workspace: '', lastUpdated: null as Date | null, readError: '' }
let listStatus = emptyListStatus
const listeners = new Set<() => void>()
let pendingActions: Readonly<Record<string, BotAction>> = {}
const pendingActionListeners = new Set<() => void>()

export function getHostRuntime(): HostRuntime {
  return state
}

/** 用于 img/audio/link 等同步资源地址，外部 URL 和已固定实例的地址保持原样。 */
export function scopeBotResourcePath(path: string): string {
  if (!state.host || path.startsWith('/api/host/') || !path.startsWith('/api/')) return path
  if (!state.selected_bot_id) throw new Error('请先选择 Bot')
  return `/api/host/bots/${encodeURIComponent(state.selected_bot_id)}/proxy${path}`
}

function hostBotShallowEqual(left: HostBot, right: HostBot): boolean {
  if (left === right) return true
  const leftKeys = Object.keys(left) as (keyof HostBot)[]
  if (leftKeys.length !== Object.keys(right).length) return false
  for (const key of leftKeys) {
    if (!Object.prototype.hasOwnProperty.call(right, key) || left[key] !== right[key]) {
      return false
    }
  }
  return true
}

function hostBotsEqual(current: readonly HostBot[], next: readonly HostBot[]): boolean {
  if (current === next) return true
  if (current.length !== next.length) return false
  for (let index = 0; index < current.length; index += 1) {
    if (!hostBotShallowEqual(current[index], next[index])) return false
  }
  return true
}

export function botStatusKey(bot: HostBot): string {
  if (bot.initialization === 'initializing') return 'initializing'
  if (bot.initialization === 'failed') return 'initializationFailed'
  return bot.status === 'crash_loop' ? 'crashLoop' : bot.status
}

function notifyHostRuntime(): void {
  for (const listener of listeners) listener()
}

function notifyPendingActions(): void {
  for (const listener of pendingActionListeners) listener()
}

export function setHostRuntime(next: HostRuntime): void {
  state = next
  listStatus = emptyListStatus
  if (!next.host && Object.keys(pendingActions).length > 0) {
    pendingActions = {}
    notifyPendingActions()
  }
  notifyHostRuntime()
}

export function updateHostBots({ bots, workspace }: HostBotList): void {
  if (!state.host) return
  const selected = bots.find((bot) => bot.bot_id === state.selected_bot_id)
  const selectedBotRunning = selected?.status === 'running'
  if (selectedBotRunning !== state.selected_bot_running || !hostBotsEqual(state.bots, bots)) {
    state = { ...state, bots, selected_bot_running: selectedBotRunning }
  }
  listStatus = { workspace, lastUpdated: new Date(), readError: '' }
  notifyHostRuntime()
}

export function reportHostListError(reason: unknown): void {
  listStatus = {
    ...listStatus,
    readError: reason instanceof Error ? reason.message : String(reason),
  }
  notifyHostRuntime()
}

function subscribe(listener: () => void) {
  listeners.add(listener)
  return () => {
    listeners.delete(listener)
  }
}

export function useHostRuntime(): HostRuntime {
  return useSyncExternalStore(subscribe, getHostRuntime, getHostRuntime)
}

export function useHostListStatus() {
  return useSyncExternalStore(subscribe, () => listStatus)
}

/** 不依赖任何 Bot 的页面：所有 Bot 都停止或还在加载时仍然可以打开。 */
export const BOT_INDEPENDENT_PATHS: readonly string[] = ['/bots', '/manage', '/settings']

export function canOpenBotPage(path: string | undefined, runtime: HostRuntime): boolean {
  if (!runtime.host || runtime.selected_bot_running || BOT_INDEPENDENT_PATHS.includes(path ?? ''))
    return true
  // 数据传输由宿主执行，备份和导入期间选中的 Bot 会主动停机。
  return (
    path === '/data-transfer' && runtime.bots.some((bot) => bot.bot_id === runtime.selected_bot_id)
  )
}

function getBotAvailable(): boolean {
  return !state.host || state.selected_bot_running
}

function getSelectedBotId(): string | null {
  return state.selected_bot_id
}

/** 只订阅「当前是否有可用 Bot」，bots 列表的其他字段变化不会重渲染。 */
export function useBotAvailable(): boolean {
  return useSyncExternalStore(subscribe, getBotAvailable, getBotAvailable)
}

function subscribePendingActions(listener: () => void) {
  pendingActionListeners.add(listener)
  return () => {
    pendingActionListeners.delete(listener)
  }
}

export function getPendingBotActions(): Readonly<Record<string, BotAction>> {
  return pendingActions
}

/** 跨管理页与侧栏切换器共享的在途 Bot 控制状态。 */
export function usePendingBotActions(): Readonly<Record<string, BotAction>> {
  return useSyncExternalStore(subscribePendingActions, getPendingBotActions, getPendingBotActions)
}

/** 尝试标记单个 Bot 进入在途操作；若已有同类操作进行中则返回 false。 */
export function tryStartBotAction(botId: string, action: BotAction): boolean {
  if (botId in pendingActions) return false
  pendingActions = { ...pendingActions, [botId]: action }
  notifyPendingActions()
  return true
}

/** 结束单个 Bot 的在途操作并通知订阅者。 */
export function finishBotAction(botId: string): void {
  if (!(botId in pendingActions)) return
  const next = { ...pendingActions }
  delete next[botId]
  pendingActions = next
  notifyPendingActions()
}

/** 只订阅当前选中的 Bot ID。 */
export function useSelectedBotId(): string | null {
  return useSyncExternalStore(subscribe, getSelectedBotId, getSelectedBotId)
}
