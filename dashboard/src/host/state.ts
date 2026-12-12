import { useSyncExternalStore } from 'react'

import type { HostBot } from './api'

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
const listeners = new Set<() => void>()

export function getHostRuntime(): HostRuntime {
  return state
}

/** 用于 img/audio/link 等同步资源地址，外部 URL 和已固定实例的地址保持原样。 */
export function scopeBotResourcePath(path: string): string {
  if (!state.host || path.startsWith('/api/host/') || !path.startsWith('/api/')) return path
  if (!state.selected_bot_id) throw new Error('请先选择 Bot')
  return `/api/host/bots/${encodeURIComponent(state.selected_bot_id)}/proxy${path}`
}

const HOST_BOT_COMPARE_KEYS = [
  'bot_id',
  'name',
  'directory',
  'created_at',
  'owned',
  'initialization',
  'initialization_error',
  'desired_state',
  'restart_policy',
  'status',
  'detail',
  'pid',
  'started_at',
  'exited_at',
  'exit_code',
  'error',
  'retry_at',
  'log_path',
] as const satisfies readonly (keyof HostBot)[]

function hostBotsEqual(current: readonly HostBot[], next: readonly HostBot[]): boolean {
  if (current === next) return true
  if (current.length !== next.length) return false
  for (let index = 0; index < current.length; index += 1) {
    const left = current[index]
    const right = next[index]
    if (left === right) continue
    for (const key of HOST_BOT_COMPARE_KEYS) {
      if (left[key] !== right[key]) return false
    }
  }
  return true
}

function hostRuntimeEqual(current: HostRuntime, next: HostRuntime): boolean {
  return (
    current.host === next.host &&
    current.authenticated === next.authenticated &&
    current.selected_bot_id === next.selected_bot_id &&
    current.selected_bot_running === next.selected_bot_running &&
    hostBotsEqual(current.bots, next.bots)
  )
}

function notifyHostRuntime(): void {
  for (const listener of listeners) listener()
}

export function setHostRuntime(next: HostRuntime): void {
  if (hostRuntimeEqual(state, next)) return
  state = next
  notifyHostRuntime()
}

export function updateHostBots(bots: HostBot[]): void {
  if (!state.host) return
  const selected = bots.find((bot) => bot.bot_id === state.selected_bot_id)
  const selectedBotRunning = selected?.status === 'running'
  if (selectedBotRunning === state.selected_bot_running && hostBotsEqual(state.bots, bots)) return
  setHostRuntime({ ...state, bots, selected_bot_running: selectedBotRunning })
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

/** 只订阅当前选中的 Bot ID。 */
export function useSelectedBotId(): string | null {
  return useSyncExternalStore(subscribe, getSelectedBotId, getSelectedBotId)
}
