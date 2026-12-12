// @vitest-environment jsdom
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { setHostRuntime } from '@/host/state'

import { VIRTUAL_TABS_STORAGE_KEY } from './types'
import type { ChatTab, SavedVirtualTab, UserMessageEvent } from './types'
import {
  clearChatClearedAt,
  filterMessagesAfterClear,
  getChatClearedAt,
  getChatTabDisplayName,
  getSavedVirtualTabs,
  getStoredUserAvatarVersion,
  getStoredUserName,
  isChatRuntimeEventCurrent,
  saveUserAvatarVersion,
  saveUserName,
  saveVirtualTabs,
  setChatClearedAt,
  userMessageFromEvent,
} from './utils'

const USER_NAME_STORAGE_KEY = 'maibot_webui_user_name'
const USER_AVATAR_VERSION_STORAGE_KEY = 'maibot_webui_user_avatar_version'

/** 构造一个最小可用的 webui 类型标签页 */
function makeWebuiTab(sessionInfo: ChatTab['sessionInfo'] = {}): ChatTab {
  return {
    id: 'tab-webui',
    type: 'webui',
    label: '内部占位名',
    messages: [],
    isConnected: false,
    isTyping: false,
    sessionInfo,
  }
}

/** 构造一个最小可用的虚拟身份标签页 */
function makeVirtualTab(label: string): ChatTab {
  return {
    id: 'tab-virtual',
    type: 'virtual',
    label,
    messages: [],
    isConnected: false,
    isTyping: false,
    sessionInfo: {},
  }
}

/** 构造一个持久化虚拟标签页配置 */
function makeSavedTab(id: string): SavedVirtualTab {
  return {
    id,
    label: `虚拟会话-${id}`,
    virtualConfig: {
      platform: 'qq',
      personId: 'person-1',
      userId: 'user-1',
      userName: '小明',
      groupName: '测试群',
      groupId: 'group-1',
    },
    createdAt: 1700000000000,
  }
}

beforeEach(() => {
  localStorage.clear()
})

it('本人回显保留历史 ID、服务端时间和全部附件', () => {
  const event: UserMessageEvent = {
    type: 'user_message',
    origin: 'conn:webui-default',
    message_id: 'msg-1',
    timestamp: 42,
    content: '你好',
    raw_content: '你好',
    sender: { name: 'Alice', user_id: 'owner' },
    images: [],
    emojis: [],
    voices: [],
    files: [],
  }
  expect(userMessageFromEvent(event)).toMatchObject({
    id: 'msg-1',
    timestamp: 42,
    message_type: 'text',
    content: '你好',
  })
  const file = { file_ref: 'doc-1', name: '说明.txt', size: 8 }
  const message = userMessageFromEvent({
    ...event,
    content: '你好 [图片] [表情] [语音] [文件]',
    images: [{ mime_type: 'image/png', base64: 'QQ==' }],
    emojis: [{ mime_type: 'image/gif', base64: 'Qg==' }],
    voices: [{ mime_type: 'audio/mpeg', base64: 'Qw==' }],
    files: [file],
  })
  expect(message.message_type).toBe('rich')
  expect(message.segments).toEqual([
    { type: 'text', data: '你好' },
    { type: 'image', data: 'data:image/png;base64,QQ==' },
    { type: 'emoji', data: 'data:image/gif;base64,Qg==' },
    { type: 'voice', data: 'data:audio/mpeg;base64,Qw==' },
    { type: 'file', data: file },
  ])
})

it('历史回放和早于聊天消息的模型状态不会成为当前状态', () => {
  const messages: ChatTab['messages'] = [
    { id: 'reply', type: 'bot', content: '回复', timestamp: 20 },
    { id: 'reconnect', type: 'system', content: '已连接', timestamp: 30 },
  ]

  expect(isChatRuntimeEventCurrent([], 10, true)).toBe(false)
  expect(isChatRuntimeEventCurrent(messages, 10)).toBe(false)
  expect(isChatRuntimeEventCurrent(messages, 25)).toBe(true)
})

describe('用户昵称存取', () => {
  it('未保存昵称时返回默认值「人类」', () => {
    expect(getStoredUserName()).toBe('人类')
  })

  it('saveUserName 保存后 getStoredUserName 读到同一昵称', () => {
    saveUserName('麦麦的朋友')
    expect(localStorage.getItem(USER_NAME_STORAGE_KEY)).toBe('麦麦的朋友')
    expect(getStoredUserName()).toBe('麦麦的朋友')
  })
})

describe('用户头像版本存取', () => {
  it('未保存版本号时返回 undefined', () => {
    expect(getStoredUserAvatarVersion()).toBeUndefined()
  })

  it('saveUserAvatarVersion 保存正整数版本后可读回数字', () => {
    saveUserAvatarVersion(3)
    expect(localStorage.getItem(USER_AVATAR_VERSION_STORAGE_KEY)).toBe('3')
    expect(getStoredUserAvatarVersion()).toBe(3)
  })

  it('存储值非数字时返回 undefined', () => {
    localStorage.setItem(USER_AVATAR_VERSION_STORAGE_KEY, 'abc')
    expect(getStoredUserAvatarVersion()).toBeUndefined()
  })

  it('存储值为 0 或负数时返回 undefined', () => {
    localStorage.setItem(USER_AVATAR_VERSION_STORAGE_KEY, '0')
    expect(getStoredUserAvatarVersion()).toBeUndefined()
    localStorage.setItem(USER_AVATAR_VERSION_STORAGE_KEY, '-2')
    expect(getStoredUserAvatarVersion()).toBeUndefined()
  })
})

describe('虚拟标签页持久化', () => {
  it('未存储时 getSavedVirtualTabs 返回空数组', () => {
    expect(getSavedVirtualTabs()).toEqual([])
  })

  it('saveVirtualTabs 写入 JSON，getSavedVirtualTabs 读回等价对象', () => {
    const tabs = [makeSavedTab('a'), makeSavedTab('b')]
    saveVirtualTabs(tabs)
    // 存储的是 JSON 字符串
    expect(JSON.parse(localStorage.getItem(VIRTUAL_TABS_STORAGE_KEY)!)).toEqual(tabs)
    // 读回与写入等价
    expect(getSavedVirtualTabs()).toEqual(tabs)
  })

  it('存储内容损坏（非法 JSON）时打日志并返回空数组', () => {
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {})
    localStorage.setItem(VIRTUAL_TABS_STORAGE_KEY, '{损坏的 JSON')
    expect(getSavedVirtualTabs()).toEqual([])
    expect(errorSpy).toHaveBeenCalledWith('[Chat] 加载虚拟标签页失败:', expect.any(SyntaxError))
  })

  it('写入 localStorage 抛错时 saveVirtualTabs 捕获异常并打日志', () => {
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {})
    const quotaError = new Error('配额已满')
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw quotaError
    })
    expect(() => saveVirtualTabs([makeSavedTab('a')])).not.toThrow()
    expect(errorSpy).toHaveBeenCalledWith('[Chat] 保存虚拟标签页失败:', quotaError)
  })
})

describe('getChatTabDisplayName', () => {
  it('虚拟标签页直接返回其 label', () => {
    const tab = makeVirtualTab('虚拟群聊')
    expect(getChatTabDisplayName(tab, '麦麦')).toBe('虚拟群聊')
  })

  it('webui 标签页返回去除首尾空白后的 bot_name', () => {
    const tab = makeWebuiTab({ bot_name: '  麦麦  ' })
    expect(getChatTabDisplayName(tab, '默认名')).toBe('麦麦')
  })

  it('bot_name 为纯空白时回退到 botNameFallback', () => {
    const tab = makeWebuiTab({ bot_name: '   ' })
    expect(getChatTabDisplayName(tab, '默认名')).toBe('默认名')
  })

  it('bot_name 缺失时回退到 botNameFallback', () => {
    const tab = makeWebuiTab({})
    expect(getChatTabDisplayName(tab, '默认名')).toBe('默认名')
  })
})

function selectBot(botId: string | null) {
  setHostRuntime({
    host: botId !== null,
    authenticated: false,
    selected_bot_id: botId,
    selected_bot_running: false,
    bots: [],
  })
}

describe('聊天清空时间戳', () => {
  beforeEach(() => {
    selectBot(null)
  })

  it('按当前 Bot 持久化、读取并清除秒级时间戳', () => {
    expect(getChatClearedAt('tab-1')).toBeNull()

    setChatClearedAt('tab-1', 1_700_000_000.5)
    setChatClearedAt('tab-2', 42)
    expect(getChatClearedAt('tab-1')).toBe(1_700_000_000.5)
    expect(getChatClearedAt('tab-2')).toBe(42)
    expect(localStorage.getItem('maibot_webui_chat_cleared_at:standalone')).toBe(
      JSON.stringify({ 'tab-1': 1_700_000_000.5, 'tab-2': 42 })
    )

    clearChatClearedAt('tab-1')
    expect(getChatClearedAt('tab-1')).toBeNull()
    expect(getChatClearedAt('tab-2')).toBe(42)
  })

  it('不同 Bot 实例的清空时间互不影响', () => {
    selectBot('bot-a')
    setChatClearedAt('tab-1', 10.5)

    selectBot('bot-b')
    expect(getChatClearedAt('tab-1')).toBeNull()
    setChatClearedAt('tab-1', 20)

    selectBot('bot-a')
    expect(getChatClearedAt('tab-1')).toBe(10.5)
    expect(localStorage.getItem('maibot_webui_chat_cleared_at:bot-a')).toBe(
      JSON.stringify({ 'tab-1': 10.5 })
    )
    expect(localStorage.getItem('maibot_webui_chat_cleared_at:bot-b')).toBe(
      JSON.stringify({ 'tab-1': 20 })
    )
  })

  it('filterMessagesAfterClear 只保留晚于截止时间的消息', () => {
    const messages = [{ timestamp: 10 }, { timestamp: 10.5 }, { timestamp: 10.75 }]

    expect(filterMessagesAfterClear(messages, null)).toBe(messages)
    expect(filterMessagesAfterClear(messages, 10.5)).toEqual([{ timestamp: 10.75 }])
  })
})
