import { getHostRuntime } from '@/host/state'

import { VIRTUAL_TABS_STORAGE_KEY } from './types'
import type {
  ChatMessage,
  ChatTab,
  MessageSegment,
  SavedVirtualTab,
  UserMessageEvent,
} from './types'

const USER_AVATAR_VERSION_STORAGE_KEY = 'maibot_webui_user_avatar_version'
const CHAT_CLEARED_AT_STORAGE_PREFIX = 'maibot_webui_chat_cleared_at'

// Bot 内部统一聊天中主人的固定用户 ID，与主程序 INTERNAL_CHAT_USER_ID 一致；所有网页聊天室共用这一身份
export const INTERNAL_CHAT_USER_ID = 'owner'

// 每个聊天页保留一份按标签区分的草稿。只有输入区订阅文字变化，输入时无需重绘消息列表。
export function createChatDrafts() {
  const texts = new Map<string, string>()
  const listeners = new Set<() => void>()
  return {
    read: (id: string) => texts.get(id) ?? '',
    write(id: string, value: string) {
      if (value) texts.set(id, value)
      else texts.delete(id)
      listeners.forEach((notify) => notify())
    },
    subscribe(notify: () => void) {
      listeners.add(notify)
      return () => listeners.delete(notify)
    },
  }
}

/** 本人和其他客户端的消息均取自服务端 user_message，使用与历史记录一致的 ID。 */
export function userMessageFromEvent(event: UserMessageEvent): ChatMessage {
  const segments: MessageSegment[] = []
  for (const [type, items] of [
    ['image', event.images],
    ['emoji', event.emojis],
    ['voice', event.voices],
  ] as const) {
    for (const item of items) {
      segments.push({ type, data: `data:${item.mime_type};base64,${item.base64}` })
    }
  }
  for (const file of event.files) segments.push({ type: 'file', data: file })
  const rich = segments.length > 0
  if (rich && event.raw_content) segments.unshift({ type: 'text', data: event.raw_content })
  return {
    id: event.message_id,
    type: 'user',
    content: event.content,
    timestamp: event.timestamp,
    sender: event.sender,
    message_type: rich ? 'rich' : 'text',
    segments: rich ? segments : undefined,
  }
}

export function isChatRuntimeEventCurrent(
  messages: ChatMessage[],
  timestamp: number,
  replayed = false
): boolean {
  return (
    !replayed &&
    !messages.some(
      (message) =>
        (message.type === 'user' || message.type === 'bot') && message.timestamp > timestamp
    )
  )
}

// 从 localStorage 获取用户昵称
export function getStoredUserName(): string {
  return localStorage.getItem('maibot_webui_user_name') || '人类'
}

// 保存用户昵称到 localStorage
export function saveUserName(name: string): void {
  localStorage.setItem('maibot_webui_user_name', name)
}

export function getStoredUserAvatarVersion(): number | undefined {
  const value = Number(localStorage.getItem(USER_AVATAR_VERSION_STORAGE_KEY))
  return Number.isFinite(value) && value > 0 ? value : undefined
}

export function saveUserAvatarVersion(version: number): void {
  localStorage.setItem(USER_AVATAR_VERSION_STORAGE_KEY, String(version))
}

// 从 localStorage 获取保存的虚拟标签页
export function getSavedVirtualTabs(): SavedVirtualTab[] {
  try {
    const saved = localStorage.getItem(VIRTUAL_TABS_STORAGE_KEY)
    if (saved) {
      return JSON.parse(saved)
    }
  } catch (e) {
    console.error('[Chat] 加载虚拟标签页失败:', e)
  }
  return []
}

// 保存虚拟标签页到 localStorage
export function saveVirtualTabs(tabs: SavedVirtualTab[]): void {
  try {
    localStorage.setItem(VIRTUAL_TABS_STORAGE_KEY, JSON.stringify(tabs))
  } catch (e) {
    console.error('[Chat] 保存虚拟标签页失败:', e)
  }
}

function chatClearedAtStorageKey(): string {
  return `${CHAT_CLEARED_AT_STORAGE_PREFIX}:${getHostRuntime().selected_bot_id ?? 'standalone'}`
}

function readChatClearedAtMap(): Record<string, number> {
  const raw = localStorage.getItem(chatClearedAtStorageKey())
  if (!raw) return {}
  const parsed: unknown = JSON.parse(raw)
  if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) {
    throw new Error('聊天清空时间戳存储格式无效')
  }
  const map: Record<string, number> = {}
  for (const [tabId, value] of Object.entries(parsed)) {
    if (typeof value === 'number' && Number.isFinite(value)) {
      map[tabId] = value
    }
  }
  return map
}

export function getChatClearedAt(tabId: string): number | null {
  return readChatClearedAtMap()[tabId] ?? null
}

export function setChatClearedAt(tabId: string, timestampSeconds: number): void {
  const map = readChatClearedAtMap()
  map[tabId] = timestampSeconds
  localStorage.setItem(chatClearedAtStorageKey(), JSON.stringify(map))
}

export function clearChatClearedAt(tabId: string): void {
  const map = readChatClearedAtMap()
  delete map[tabId]
  if (Object.keys(map).length === 0) {
    localStorage.removeItem(chatClearedAtStorageKey())
    return
  }
  localStorage.setItem(chatClearedAtStorageKey(), JSON.stringify(map))
}

export function filterMessagesAfterClear<T extends { timestamp: number }>(
  messages: T[],
  clearedAt: number | null
): T[] {
  if (clearedAt == null) return messages
  return messages.filter((message) => message.timestamp > clearedAt)
}

// 本地聊天会话对用户来说就是和 bot 对话，不展示内部 WebUI 占位名。
export function getChatTabDisplayName(tab: ChatTab, botNameFallback: string): string {
  if (tab.type === 'virtual') {
    return tab.label
  }
  return tab.sessionInfo.bot_name?.trim() || botNameFallback
}
