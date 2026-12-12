import type { ChatStream } from '@/lib/chat-management-api'
import { formatChatDisplayName } from '@/lib/chat-display'
import type { ConfigSchema } from '@/types/config-schema'

export type ExpressionRuleType = 'group' | 'private'

export interface ExpressionGroupTarget {
  platform: string
  item_id: string
  rule_type: ExpressionRuleType
}

export interface ExpressionGroupValue {
  targets: ExpressionGroupTarget[]
}

export interface PlatformAccountRow {
  platform: string
  account: string
}

export interface LearningRuleEditorProps {
  emptyText: string
  items: Record<string, unknown>[]
  onAddItem: (item?: Record<string, unknown>) => void
  onItemFieldChange: (index: number, fieldName: string, fieldValue: unknown) => void
  onRemoveItem: (index: number) => void
  usePlatformSelect?: boolean
}

export interface PlatformSelectOption {
  label: string
  value: string
}

export type LearningScopeKind = 'chat' | 'default' | 'global' | 'platform' | 'platformDefault' | 'target'
export type GroupScopeKind = 'chat' | 'global' | 'platform' | 'target'

export const DEFAULT_LEARNING_PLATFORM = 'qq'
export const PLATFORM_ACCOUNT_ROW_GRID_CLASS =
  'grid gap-2 rounded-md border bg-muted/20 p-3 sm:grid-cols-[minmax(0,5.5rem)_minmax(0,8.5rem)_5rem] md:grid-cols-[minmax(0,6rem)_minmax(0,9.5rem)_5rem]'

export const LEARNING_ITEM_FALLBACK_SCHEMA: ConfigSchema = {
  className: 'LearningItem',
  classDoc: '学习规则',
  fields: [
    {
      name: 'platform',
      type: 'string',
      label: {
        zh_CN: '平台',
        en_US: 'Platform',
        ja_JP: 'プラットフォーム',
      },
      description: '平台，与 ID 一起留空表示全局。',
      required: false,
      default: '',
      'x-widget': 'input',
    },
    {
      name: 'item_id',
      type: 'string',
      label: {
        zh_CN: '聊天流 ID',
        en_US: 'Chat stream ID',
        ja_JP: 'チャットストリーム ID',
      },
      description: '要单独配置的群号或用户 ID；留空表示默认规则。',
      required: false,
      default: '',
      'x-widget': 'input',
    },
    {
      name: 'type',
      type: 'select',
      label: {
        zh_CN: '聊天类型',
        en_US: 'Chat type',
        ja_JP: 'チャット種別',
      },
      description: '这条规则作用于群聊还是私聊。',
      required: false,
      default: 'group',
      options: ['group', 'private'],
      'x-widget': 'select',
      'x-option-descriptions': {
        group: '群聊',
        private: '私聊',
      },
    },
    {
      name: 'use',
      type: 'boolean',
      label: {
        zh_CN: '使用',
        en_US: 'Use',
        ja_JP: '使用',
      },
      description: '是否在这个聊天里使用已学到的内容。',
      required: false,
      default: true,
      'x-widget': 'switch',
    },
    {
      name: 'learn',
      type: 'boolean',
      label: {
        zh_CN: '学习',
        en_US: 'Learn',
        ja_JP: '学習',
      },
      description: '是否从这个聊天里继续学习新内容。',
      required: false,
      default: true,
      'x-widget': 'switch',
    },
  ],
}

export const ruleTypeLabel = (rule: unknown) => {
  if (rule === 'private') return '私聊'
  if (rule === 'group') return '群聊'
  return rule ? String(rule) : '未指定'
}

export const learningFlagLabel = (item: Record<string, unknown>) => {
  const flags: string[] = []
  if (item.use) flags.push('使用')
  if (item.learn) flags.push('学习')
  return flags.length ? flags.join(' / ') : '使用和学习均关闭'
}

export const platformLabel = (item: Record<string, unknown>) => {
  const platform = typeof item.platform === 'string' ? item.platform.trim() : ''
  const itemId = typeof item.item_id === 'string' ? item.item_id.trim() : ''
  if (!platform && !itemId) return '全局'
  if (!platform) return itemId
  if (!itemId) return platform
  return `${platform}:${itemId}`
}

export const talkTargetScopeLabel = (item: Record<string, unknown>) => {
  const platform = typeof item.platform === 'string' ? item.platform.trim() : ''
  const itemId = typeof item.item_id === 'string' ? item.item_id.trim() : ''
  if (!platform && !itemId) return '全局'
  if (platform === '*' || itemId === '*') return '通配'
  if (!platform || !itemId) return '默认'
  return '精确'
}

export const talkRuleTargetValues = (item: Record<string, unknown>) => {
  const platform = typeof item.platform === 'string' ? item.platform.trim() : ''
  const itemId = typeof item.item_id === 'string' ? item.item_id.trim() : ''
  const ruleType = typeof item.rule_type === 'string' ? item.rule_type.trim() : 'group'
  return { platform, itemId, ruleType }
}

export const talkRuleGroupKey = (item: Record<string, unknown>) => {
  const { platform, itemId, ruleType } = talkRuleTargetValues(item)
  return `${platform}\u0000${itemId}\u0000${ruleType}`
}

// 学习规则里 platform/item_id 的 * 与留空等价，都表示该层级的默认值。
export const learningTargetValues = (item: Record<string, unknown>) => {
  const platform = typeof item.platform === 'string' ? item.platform.trim() : ''
  const itemId = typeof item.item_id === 'string' ? item.item_id.trim() : ''
  return {
    anyPlatform: platform === '*',
    platform: platform === '*' ? '' : platform,
    itemId: itemId === '*' ? '' : itemId,
  }
}

export const learningScopeLabel = (item: Record<string, unknown>) => {
  const { anyPlatform, platform, itemId } = learningTargetValues(item)
  if (!platform && !itemId) return '全局默认'
  if (anyPlatform) return `任意平台:${itemId}`
  if (!platform) return `留空:${itemId}`
  if (!itemId) return `${platform}:平台默认`
  return `${platform}:${itemId}`
}

export const talkRuleGroupLabel = (item: Record<string, unknown>) => {
  return `${platformLabel(item)} · ${ruleTypeLabel(talkRuleTargetValues(item).ruleType)}`
}

export const normalizeSpecialTextValue = (value: unknown) => {
  return typeof value === 'string' ? value.trim() : ''
}

export const parsePlatformName = (value: unknown) => {
  const text = typeof value === 'string' ? value.trim() : ''
  if (!text) return ''
  const separatorIndex = text.indexOf(':')
  return separatorIndex >= 0 ? text.slice(0, separatorIndex).trim() : text
}

export const buildDefinedPlatformOptions = (config: Record<string, unknown>): PlatformSelectOption[] => {
  const botConfig =
    config.bot && typeof config.bot === 'object' && !Array.isArray(config.bot)
      ? (config.bot as Record<string, unknown>)
      : {}
  const options: PlatformSelectOption[] = []
  const knownValues = new Set<string>()
  const addPlatform = (value: unknown) => {
    const platform = parsePlatformName(value)
    if (!platform || knownValues.has(platform)) {
      return
    }
    knownValues.add(platform)
    options.push({ label: platform, value: platform })
  }

  addPlatform(botConfig.platform)
  if (Array.isArray(botConfig.platforms)) {
    botConfig.platforms.forEach((platform) => addPlatform(platform))
  }

  return options
}

export const withCurrentPlatformOption = (
  options: PlatformSelectOption[],
  currentPlatform: string
): PlatformSelectOption[] => {
  const normalizedPlatform = currentPlatform.trim()
  if (!normalizedPlatform || options.some((option) => option.value === normalizedPlatform)) {
    return options
  }

  return [
    ...options,
    {
      label: `${normalizedPlatform}（当前值）`,
      value: normalizedPlatform,
    },
  ]
}

export const LEARNING_RULE_SCOPE_OPTIONS: Array<{
  description: string
  kind: LearningScopeKind
  title: string
}> = [
  {
    kind: 'default',
    title: '全局默认',
    description: '没有更具体规则命中时使用',
  },
  {
    kind: 'platformDefault',
    title: '平台默认',
    description: '该平台没有更具体规则时使用',
  },
  {
    kind: 'chat',
    title: '指定聊天流',
    description: '指定平台里的一个具体聊天',
  },
]

export const GROUP_SCOPE_OPTIONS: Array<{
  description: string
  kind: GroupScopeKind
  title: string
}> = [
  {
    kind: 'global',
    title: '全局通配',
    description: '当前聊天类型下全部聊天流都加入同组',
  },
  {
    kind: 'platform',
    title: '指定平台',
    description: '某个平台下的全部聊天流',
  },
  {
    kind: 'chat',
    title: '指定聊天流',
    description: '指定平台里的一个具体聊天',
  },
]

export const EXACT_GROUP_SCOPE_OPTIONS: Array<{
  description: string
  kind: GroupScopeKind
  title: string
}> = [
  {
    kind: 'chat',
    title: '指定聊天流',
    description: '精确选择一个平台里的具体聊天',
  },
]

export const resolveLearningScopeKind = (item: Record<string, unknown>): LearningScopeKind => {
  const { anyPlatform, platform, itemId } = learningTargetValues(item)
  if (!platform && !itemId) return 'default'
  if (anyPlatform) return 'target'
  if (platform && !itemId) return 'platformDefault'
  return 'chat'
}

export const resolveLearningPlatformValue = (
  item: Record<string, unknown>,
  platformOptions: PlatformSelectOption[]
) => {
  const platform = normalizeSpecialTextValue(item.platform)
  if (platform && platform !== '*') {
    return platform
  }
  return platformOptions[0]?.value ?? DEFAULT_LEARNING_PLATFORM
}

export const buildLearningRulePatch = (
  scopeKind: LearningScopeKind,
  item: Record<string, unknown>,
  platformOptions: PlatformSelectOption[]
) => {
  const platform = resolveLearningPlatformValue(item, platformOptions)
  const itemId = normalizeSpecialTextValue(item.item_id)

  switch (scopeKind) {
    case 'default':
      return { platform: '', item_id: '' }
    case 'global':
      return { platform: '*', item_id: '*' }
    case 'platform':
      return { platform, item_id: '*' }
    case 'platformDefault':
      return { platform, item_id: '' }
    case 'target':
      return {
        platform: '*',
        item_id: itemId && itemId !== '*' ? itemId : '',
      }
    case 'chat':
      return {
        platform,
        item_id: itemId && itemId !== '*' ? itemId : '',
      }
  }
}

export const resolveGroupScopeKind = (target: ExpressionGroupTarget): GroupScopeKind => {
  const platform = normalizeSpecialTextValue(target.platform)
  const itemId = normalizeSpecialTextValue(target.item_id)
  if (platform === '*' && itemId === '*') return 'global'
  if (platform === '*' && itemId && itemId !== '*') return 'target'
  if (platform && platform !== '*' && itemId === '*') return 'platform'
  return 'chat'
}

export const groupScopeLabel = (target: ExpressionGroupTarget) => {
  const platform = normalizeSpecialTextValue(target.platform)
  const itemId = normalizeSpecialTextValue(target.item_id)
  if (platform === '*' && itemId === '*') return '全部聊天流'
  if (platform === '*') return `任意平台:${itemId || '未填写'}`
  if (itemId === '*') return `${platform || '未填写'}:全部目标`
  if (!platform || !itemId) return `${platform || '未填写'}:${itemId || '未填写'}`
  return `${platform}:${itemId}`
}

export const chatStreamTargetId = (chat: ChatStream) => {
  return chat.chat_type === 'group'
    ? chat.group_id || chat.target_id
    : chat.user_id || chat.target_id
}

export const chatStreamOptionKey = (chat: ChatStream) => {
  const targetId = chatStreamTargetId(chat)
  return [chat.platform, targetId, chat.chat_type]
    .map((value) => encodeURIComponent(value))
    .join('::')
}

export const expressionTargetOptionKey = (target: ExpressionGroupTarget) => {
  return [
    normalizeSpecialTextValue(target.platform),
    normalizeSpecialTextValue(target.item_id),
    target.rule_type,
  ]
    .map((value) => encodeURIComponent(value))
    .join('::')
}

export const chatStreamTypeLabel = (chatType: string) => {
  return chatType === 'private' ? '私聊' : '群聊'
}

export const chatStreamSelectLabel = (chat: ChatStream) => {
  const targetId = chatStreamTargetId(chat)
  const name = formatChatDisplayName(
    chat.display_name || targetId || chat.session_id,
    chat.account_id
  )
  return `${name} · ${chatStreamTypeLabel(chat.chat_type)} · ${chat.platform}:${targetId}`
}

export const findSharedMemoryChatStream = (chats: ChatStream[], target: ExpressionGroupTarget) => {
  const selectedKey = expressionTargetOptionKey(target)
  return chats.find((chat) => chatStreamOptionKey(chat) === selectedKey)
}

export const normalizeSharedMemoryChatStreams = (chats: ChatStream[]) => {
  const optionMap = new Map<string, ChatStream>()
  chats.forEach((chat) => {
    const targetId = chatStreamTargetId(chat)
    if (!chat.platform || !targetId || !['group', 'private'].includes(chat.chat_type)) {
      return
    }
    const optionKey = chatStreamOptionKey(chat)
    if (!optionMap.has(optionKey)) {
      // 接口按最近活跃时间倒序返回；保留首条，避免旧版无账号聊天流覆盖当前真实聊天流。
      optionMap.set(optionKey, chat)
    }
  })

  return Array.from(optionMap.values()).sort((left, right) => {
    const typeOrder = left.chat_type === right.chat_type ? 0 : left.chat_type === 'group' ? -1 : 1
    if (typeOrder !== 0) return typeOrder
    return chatStreamSelectLabel(left).localeCompare(chatStreamSelectLabel(right), 'zh-Hans-CN')
  })
}

export const resolveGroupPlatformValue = (
  target: ExpressionGroupTarget,
  platformOptions: PlatformSelectOption[]
) => {
  const platform = normalizeSpecialTextValue(target.platform)
  if (platform && platform !== '*') {
    return platform
  }
  return platformOptions[0]?.value ?? DEFAULT_LEARNING_PLATFORM
}

export const buildGroupTargetPatch = (
  scopeKind: GroupScopeKind,
  target: ExpressionGroupTarget,
  platformOptions: PlatformSelectOption[]
) => {
  const platform = resolveGroupPlatformValue(target, platformOptions)
  const itemId = normalizeSpecialTextValue(target.item_id)

  switch (scopeKind) {
    case 'global':
      return { platform: '*', item_id: '*' }
    case 'platform':
      return { platform, item_id: '*' }
    case 'target':
      return {
        platform: '*',
        item_id: itemId && itemId !== '*' ? itemId : '',
      }
    case 'chat':
      return {
        platform,
        item_id: itemId && itemId !== '*' ? itemId : '',
      }
  }
}

export const normalizeExpressionRuleType = (value: unknown): ExpressionRuleType => {
  return value === 'private' ? 'private' : 'group'
}
