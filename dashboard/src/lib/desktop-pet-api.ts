import { queryOptions } from '@tanstack/react-query'

import { backendApi } from '@/lib/http'

const root = '/api/webui/desktop-pet'

export interface DesktopPetTodo {
  id: string
  text: string
  due_at: number | null
}

/** 首页桌宠卡片用的状态：桌宠服务的 status() 加上未完成待办。 */
export interface DesktopPetStatus {
  enabled: boolean
  supported: boolean
  running: boolean
  mode: 'local' | 'remote'
  ready: boolean
  visible: boolean
  error: string
  skin_id: string
  thinking: boolean
  /** 最近一次显示的气泡文字，没有时为空 */
  bubble: string
  /** 桌宠关闭或日程读取失败时没有待办快照。 */
  todos: { pending: number; items: DesktopPetTodo[] } | null
}

export function getDesktopPetStatus(signal?: AbortSignal) {
  return backendApi.get<DesktopPetStatus>(`${root}/status`, { signal })
}

export const desktopPetStatusQueryOptions = queryOptions({
  queryKey: ['desktop-pet-status'],
  queryFn: ({ signal }) => getDesktopPetStatus(signal),
  // 开启时及时更新状态，关闭时降低轮询频率。
  refetchInterval: (query) => (query.state.data?.enabled ? 3_000 : 30_000),
  refetchIntervalInBackground: false,
  retry: false,
})

export function setDesktopPetVisible(visible: boolean) {
  return backendApi.post<Omit<DesktopPetStatus, 'todos'>>(`${root}/visibility`, {
    body: { visible },
  })
}

export function restartDesktopPet() {
  return backendApi.post<{ reloaded: boolean }>(`${root}/restart`)
}

export function sendDesktopPetMessage(text: string) {
  return backendApi.post<{ message_id: string }>(`${root}/chat`, { body: { text } })
}

export interface DesktopPetSkinFrame {
  file: string
  rect: [number, number, number, number]
  duration_ms: number
}

export interface DesktopPetSkin {
  id: string
  name: string
  animations: Record<
    string,
    { sequence?: DesktopPetSkinFrame[]; duration_ms?: number; motion?: string }
  >
  /** 标准状态（idle / thinking / talking / dragging）对应的动画名 */
  states?: Record<string, string>
  resources?: Record<string, string>
}

export function getDesktopPetSkin(skinId: string, signal?: AbortSignal) {
  return backendApi.get<DesktopPetSkin>(`${root}/skins/${encodeURIComponent(skinId)}`, { signal })
}

/** 卡片在首页的显示状态，由服务状态推出来 */
export type DesktopPetCardState = 'idle' | 'thinking' | 'hidden' | 'starting' | 'waiting' | 'error'

export function desktopPetCardState(status: DesktopPetStatus): DesktopPetCardState {
  if (!status.supported || (status.error && !(status.running && status.ready))) return 'error'
  if (status.mode === 'remote' && !status.running) return 'waiting'
  if (!status.ready) return 'starting'
  if (status.thinking) return 'thinking'
  return status.visible ? 'idle' : 'hidden'
}
