import { useEffect, useState, type CSSProperties } from 'react'
import { AlertCircle, Check, ChevronsUpDown } from 'lucide-react'
import { Avatar, AvatarFallback, AvatarImage } from '@/components/ui/avatar'
import { Button } from '@/components/ui/button'
import { Command, CommandEmpty, CommandGroup, CommandInput, CommandItem, CommandList } from '@/components/ui/command'
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { resolveChatTargets, type ChatStream, type ChatTargetResolveRequest } from '@/lib/chat-management-api'
import { formatChatDisplayName } from '@/lib/chat-display'
import { useResolvedAvatarUrl } from '@/lib/avatar-url'

import { chatStreamOptionKey, chatStreamSelectLabel, chatStreamTargetId, chatStreamTypeLabel, findSharedMemoryChatStream, normalizeExpressionRuleType, normalizeSpecialTextValue, withCurrentPlatformOption, type ExpressionGroupTarget, type ExpressionRuleType, type PlatformSelectOption } from './scopeModel'

export function LearningPlatformControl({
  invalid = false,
  onChange,
  platformOptions,
  usePlatformSelect,
  value,
}: {
  invalid?: boolean
  onChange: (value: string) => void
  platformOptions: PlatformSelectOption[]
  usePlatformSelect: boolean
  value: string
}) {
  const choices = withCurrentPlatformOption(platformOptions, value)

  if (usePlatformSelect) {
    return (
      <Select disabled={choices.length === 0} value={value} onValueChange={onChange}>
        <SelectTrigger
          className={`h-8 min-w-0 ${invalid ? 'border-destructive focus:ring-destructive' : ''}`}
        >
          <SelectValue placeholder={choices.length > 0 ? '选择平台' : '未定义平台'} />
        </SelectTrigger>
        <SelectContent>
          {choices.map((choice) => (
            <SelectItem key={choice.value} value={choice.value}>
              {choice.label}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
    )
  }

  return (
    <Input
      className={`h-8 min-w-0 ${invalid ? 'border-destructive focus-visible:ring-destructive' : ''}`}
      value={value}
      placeholder="qq"
      onChange={(event) => onChange(event.target.value)}
    />
  )
}

export type ChatTargetResolutionState =
  | { status: 'idle' | 'loading' | 'missing' | 'error'; session?: undefined }
  | { status: 'found'; session: ChatStream }

export const CHAT_TARGET_RESOLUTION_CACHE = new Map<string, ChatTargetResolutionState>()
let chatTargetResolutionQueue: Array<{
  key: string
  request: ChatTargetResolveRequest
  reject: (error: unknown) => void
  resolve: (state: ChatTargetResolutionState) => void
}> = []
let chatTargetResolutionTimer: number | null = null

export const chatTargetResolutionKey = (
  platform: string,
  itemId: string,
  ruleType: ExpressionRuleType
) => {
  return `${platform}\u0000${itemId}\u0000${ruleType}`
}

export function enqueueChatTargetResolution(
  request: ChatTargetResolveRequest
): Promise<ChatTargetResolutionState> {
  const key = chatTargetResolutionKey(
    request.platform,
    request.item_id,
    request.rule_type as ExpressionRuleType
  )
  const cachedState = CHAT_TARGET_RESOLUTION_CACHE.get(key)
  if (cachedState) {
    return Promise.resolve(cachedState)
  }

  return new Promise((resolve, reject) => {
    chatTargetResolutionQueue.push({ key, request, resolve, reject })
    if (chatTargetResolutionTimer !== null) {
      return
    }

    chatTargetResolutionTimer = window.setTimeout(() => {
      const pendingQueue = chatTargetResolutionQueue
      chatTargetResolutionQueue = []
      chatTargetResolutionTimer = null

      const uniqueRequests: ChatTargetResolveRequest[] = []
      const uniqueKeyIndex = new Map<string, number>()
      pendingQueue.forEach((entry) => {
        if (uniqueKeyIndex.has(entry.key)) {
          return
        }
        uniqueKeyIndex.set(entry.key, uniqueRequests.length)
        uniqueRequests.push(entry.request)
      })

      resolveChatTargets(uniqueRequests)
        .then((results) => {
          pendingQueue.forEach((entry) => {
            const result = results[uniqueKeyIndex.get(entry.key) ?? -1]
            const state: ChatTargetResolutionState =
              result?.found && result.session
                ? { status: 'found', session: result.session }
                : { status: 'missing' }
            CHAT_TARGET_RESOLUTION_CACHE.set(entry.key, state)
            entry.resolve(state)
          })
        })
        .catch((error: unknown) => {
          pendingQueue.forEach((entry) => entry.reject(error))
        })
    }, 40)
  })
}

export function useExactChatTargetResolution(
  platform: string,
  itemId: string,
  ruleType: ExpressionRuleType,
  enabled: boolean
): ChatTargetResolutionState {
  const [state, setState] = useState<ChatTargetResolutionState>({ status: 'idle' })

  useEffect(() => {
    let ignored = false
    const normalizedPlatform = platform.trim()
    const normalizedItemId = itemId.trim()
    if (!enabled || !normalizedPlatform || !normalizedItemId) {
      window.setTimeout(() => {
        if (!ignored) setState({ status: 'idle' })
      }, 0)
      return () => {
        ignored = true
      }
    }

    const timer = window.setTimeout(() => {
      setState({ status: 'loading' })
      enqueueChatTargetResolution({
        platform: normalizedPlatform,
        item_id: normalizedItemId,
        rule_type: ruleType,
      })
        .then((resultState) => {
          if (ignored) return
          setState(resultState)
        })
        .catch(() => {
          if (!ignored) setState({ status: 'error' })
        })
    }, 250)

    return () => {
      ignored = true
      window.clearTimeout(timer)
    }
  }, [enabled, itemId, platform, ruleType])

  return state
}

export function ChatTargetResolutionPreview({ state }: { state: ChatTargetResolutionState }) {
  if (state.status === 'idle') {
    return null
  }

  if (state.status === 'loading') {
    return <div className="text-muted-foreground text-xs">正在验证聊天流...</div>
  }

  if (state.status === 'missing') {
    return (
      <div className="text-destructive flex items-center gap-1.5 text-xs">
        <AlertCircle className="h-3.5 w-3.5" />
        无效的聊天流
      </div>
    )
  }

  if (state.status === 'error') {
    return (
      <div className="text-destructive flex items-center gap-1.5 text-xs">
        <AlertCircle className="h-3.5 w-3.5" />
        聊天流验证失败
      </div>
    )
  }

  if (state.status === 'found') {
    return <ResolvedChatTargetInfo chat={state.session} />
  }

  return null
}

export function ResolvedChatTargetInfo({ chat }: { chat: ChatStream }) {
  const targetId =
    chat.chat_type === 'group' ? chat.group_id || chat.target_id : chat.user_id || chat.target_id
  const avatarUrl = useResolvedAvatarUrl(
    chat.platform,
    targetId,
    chat.chat_type === 'group' ? 'group' : 'user'
  )
  const fallbackText = (chat.display_name || targetId || chat.platform || '?').slice(0, 1)

  return (
    <div className="text-muted-foreground flex min-w-0 items-center gap-2 text-xs">
      <Avatar className="h-5 w-5">
        {avatarUrl && <AvatarImage src={avatarUrl} alt={`${chat.display_name} 的头像`} />}
        <AvatarFallback className="text-xs">{fallbackText}</AvatarFallback>
      </Avatar>
      <span className="text-foreground min-w-0 truncate">
        {formatChatDisplayName(chat.display_name, chat.account_id)}
      </span>
      <span className="text-muted-foreground shrink-0 font-mono text-xs">
        {chat.platform}:{chat.target_id}
      </span>
    </div>
  )
}

export function ScopeTargetFields({
  chatTargetState,
  itemId,
  onItemIdChange,
  onPlatformChange,
  platform,
  platformFallback,
  platformLabelVisibility,
  platformOptions,
  scopeKind,
  suppressedScopes,
  usePlatformSelect,
}: {
  chatTargetState: ChatTargetResolutionState
  itemId: string
  onItemIdChange: (value: string) => void
  onPlatformChange: (value: string) => void
  platform: string
  platformFallback: string
  platformLabelVisibility: 'always' | 'chat-only'
  platformOptions: PlatformSelectOption[]
  scopeKind: string
  suppressedScopes: readonly string[]
  usePlatformSelect: boolean
}) {
  const platformValue = platform && platform !== '*' ? platform : platformFallback
  const invalidChatTarget =
    chatTargetState.status === 'missing' || chatTargetState.status === 'error'
  const showPlatformLabel = platformLabelVisibility === 'always' || scopeKind === 'chat'

  if (suppressedScopes.includes(scopeKind)) {
    return null
  }

  if (scopeKind === 'target') {
    return (
      <div className="flex min-w-0 items-center gap-2">
        <Label className="text-muted-foreground shrink-0 text-xs leading-none whitespace-nowrap">
          聊天流 ID
        </Label>
        <Input
          className="h-8 w-40 min-w-0 font-mono"
          value={itemId === '*' ? '' : itemId}
          placeholder="群号或用户 ID"
          onChange={(event) => onItemIdChange(event.target.value)}
        />
      </div>
    )
  }

  return (
    <div className="min-w-0 space-y-1.5">
      <div className="flex min-w-0 flex-wrap items-center gap-3">
        <div className="flex min-w-0 items-center gap-2">
          <Label
            className={
              showPlatformLabel
                ? 'text-muted-foreground shrink-0 text-xs leading-none whitespace-nowrap'
                : 'sr-only'
            }
          >
            平台
          </Label>
          <div className="w-28 min-w-0">
            <LearningPlatformControl
              invalid={invalidChatTarget}
              value={platformValue}
              platformOptions={platformOptions}
              usePlatformSelect={usePlatformSelect}
              onChange={onPlatformChange}
            />
          </div>
        </div>
        {scopeKind === 'chat' && (
          <div className="flex min-w-0 items-center gap-2">
            <Label className="text-muted-foreground shrink-0 text-xs leading-none whitespace-nowrap">
              聊天流 ID
            </Label>
            <Input
              className={`h-8 w-40 min-w-0 font-mono ${invalidChatTarget ? 'border-destructive focus-visible:ring-destructive' : ''}`}
              value={itemId === '*' ? '' : itemId}
              placeholder="群号或用户 ID"
              onChange={(event) => onItemIdChange(event.target.value)}
            />
          </div>
        )}
      </div>
    </div>
  )
}
export function SharedMemoryChatStreamSelect({
  chats,
  onSelect,
  target,
}: {
  chats: ChatStream[]
  onSelect: (patch: Partial<ExpressionGroupTarget>) => void
  target: ExpressionGroupTarget
}) {
  const [open, setOpen] = useState(false)
  const [search, setSearch] = useState('')
  const selectedChat = findSharedMemoryChatStream(chats, target)
  const normalizedSearch = search.trim().toLocaleLowerCase()
  const matchedChats = chats.filter((chat) => {
    if (!normalizedSearch) return true
    return [
      chat.display_name,
      chat.account_id,
      chat.platform,
      chatStreamTargetId(chat),
      chatStreamTypeLabel(chat.chat_type),
      chat.session_id,
      chat.group_name,
      chat.user_nickname,
      chat.user_cardname,
    ]
      .filter(Boolean)
      .join(' ')
      .toLocaleLowerCase()
      .includes(normalizedSearch)
  })
  const resultLimit = 50
  const allGroups = matchedChats.filter((chat) => chat.chat_type === 'group')
  const allPrivateChats = matchedChats.filter((chat) => chat.chat_type === 'private')
  const groups = allGroups.slice(0, resultLimit)
  const privateChats = allPrivateChats.slice(0, resultLimit)
  const isResultLimited =
    groups.length < allGroups.length || privateChats.length < allPrivateChats.length

  const renderOption = (chat: ChatStream) => {
    const selected = selectedChat
      ? chatStreamOptionKey(selectedChat) === chatStreamOptionKey(chat)
      : false
    return (
      <CommandItem
        key={chatStreamOptionKey(chat)}
        value={chatStreamOptionKey(chat)}
        onSelect={() => {
          onSelect({
            platform: chat.platform,
            item_id: chatStreamTargetId(chat),
            rule_type: chat.chat_type,
          })
          setOpen(false)
          setSearch('')
        }}
      >
        <Check className={`h-4 w-4 ${selected ? 'opacity-100' : 'opacity-0'}`} />
        <span className="min-w-0 truncate">{chatStreamSelectLabel(chat)}</span>
      </CommandItem>
    )
  }

  return (
    <div className="flex min-w-0 items-center gap-2">
      <Label className="text-muted-foreground shrink-0 text-xs leading-none whitespace-nowrap">
        选择群聊/私聊
      </Label>
      <Popover open={open} onOpenChange={setOpen}>
        <PopoverTrigger asChild>
          <Button
            type="button"
            variant="outline"
            role="combobox"
            aria-expanded={open}
            aria-label="选择群聊或私聊"
            className="h-8 min-w-0 flex-1 justify-between font-normal"
          >
            {selectedChat ? (
              <span className="min-w-0 truncate">{chatStreamSelectLabel(selectedChat)}</span>
            ) : (
              <span className="text-muted-foreground min-w-0 truncate">
                {chats.length > 0 ? '搜索或选择已知聊天流' : '暂无已知聊天流'}
              </span>
            )}
            <ChevronsUpDown
              strokeWidth={1.75}
              className="text-muted-foreground/70 size-3.5 shrink-0"
            />
          </Button>
        </PopoverTrigger>
        <PopoverContent
          align="start"
          className="p-0"
          style={{ width: 'var(--radix-popover-trigger-width)' }}
        >
          <Command shouldFilter={false}>
            <CommandInput
              value={search}
              onValueChange={setSearch}
              placeholder="搜索群名、私聊名、群号或用户 ID..."
            />
            <CommandList className="max-h-[280px]">
              <CommandEmpty>未找到匹配的聊天流</CommandEmpty>
              {groups.length > 0 && (
                <CommandGroup heading="群聊">{groups.map(renderOption)}</CommandGroup>
              )}
              {privateChats.length > 0 && (
                <CommandGroup heading="私聊">{privateChats.map(renderOption)}</CommandGroup>
              )}
              {isResultLimited && (
                <div className="text-muted-foreground border-t px-3 py-2 text-xs">
                  群聊和私聊各最多显示 {resultLimit} 个匹配项，请输入关键词缩小范围。
                </div>
              )}
            </CommandList>
          </Command>
        </PopoverContent>
      </Popover>
    </div>
  )
}

export function ChatTargetFields({
  onChange,
  target,
}: {
  onChange: (patch: Partial<ExpressionGroupTarget>) => void
  target: ExpressionGroupTarget
}) {
  const platform = normalizeSpecialTextValue(target.platform)
  const itemId = normalizeSpecialTextValue(target.item_id)

  return (
    <div className="bg-muted/20 rounded-md border p-2.5">
      <div className="grid min-w-0 gap-2 sm:grid-cols-[minmax(8rem,0.8fr)_minmax(10rem,1fr)_minmax(8rem,0.7fr)]">
        <div className="min-w-0 space-y-1">
          <Label className="text-muted-foreground text-xs leading-none">平台</Label>
          <Input
            className="h-8 min-w-0"
            value={platform}
            placeholder="qq"
            onChange={(event) => onChange({ platform: event.target.value })}
          />
        </div>
        <div className="min-w-0 space-y-1">
          <Label className="text-muted-foreground text-xs leading-none">群号或用户 ID</Label>
          <Input
            className="h-8 min-w-0 font-mono"
            value={itemId === '*' ? '' : itemId}
            placeholder="群号或用户 ID"
            onChange={(event) => onChange({ item_id: event.target.value })}
          />
        </div>
        <div className="min-w-0 space-y-1">
          <Label className="text-muted-foreground text-xs leading-none">聊天类型</Label>
          <Select
            value={target.rule_type}
            onValueChange={(value) => onChange({ rule_type: normalizeExpressionRuleType(value) })}
          >
            <SelectTrigger aria-label="选择聊天类型" className="h-8 min-w-0">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="group">群聊</SelectItem>
              <SelectItem value="private">私聊</SelectItem>
            </SelectContent>
          </Select>
        </div>
      </div>
    </div>
  )
}

export function AddTargetScopeDialog<TScopeKind extends string>({
  description,
  defaultScope,
  open,
  onAdd,
  onOpenChange,
  scopeOptions,
  title,
}: {
  description: string
  defaultScope: TScopeKind
  open: boolean
  onAdd: (scopeKind: TScopeKind, ruleType: ExpressionRuleType) => void
  onOpenChange: (open: boolean) => void
  scopeOptions: Array<{
    description: string
    kind: TScopeKind
    title: string
  }>
  title: string
}) {
  const [selectedScope, setSelectedScope] = useState<TScopeKind>(defaultScope)
  const [ruleType, setRuleType] = useState<ExpressionRuleType>('group')
  const fallbackScope =
    scopeOptions.find((option) => option.kind === defaultScope)?.kind ?? scopeOptions[0]?.kind
  if (fallbackScope === undefined) {
    throw new Error('聊天流范围选择器至少需要一个可选范围')
  }
  const activeScope = scopeOptions.some((option) => option.kind === selectedScope)
    ? selectedScope
    : fallbackScope

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent style={{ '--dialog-width': '44rem' } as CSSProperties}>
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
          <DialogDescription>{description}</DialogDescription>
        </DialogHeader>
        <div className="space-y-3">
          <div className="grid gap-2 md:grid-cols-2">
            {scopeOptions.map((option) => (
              <button
                key={option.kind}
                type="button"
                className={`focus-visible:ring-ring rounded-md border p-3 text-left transition-colors focus-visible:ring-2 focus-visible:outline-none ${
                  activeScope === option.kind
                    ? 'border-primary bg-primary text-primary-foreground'
                    : 'bg-muted/20 hover:bg-muted/40'
                }`}
                onClick={() => setSelectedScope(option.kind)}
              >
                <span className="block text-sm font-semibold">{option.title}</span>
                <span className="mt-1 block text-xs leading-5 opacity-75">
                  {option.description}
                </span>
              </button>
            ))}
          </div>
          <div className="max-w-40 space-y-1">
            <Label className="text-muted-foreground text-xs leading-none">聊天类型</Label>
            <Select
              value={ruleType}
              onValueChange={(nextRuleType) =>
                setRuleType(normalizeExpressionRuleType(nextRuleType))
              }
            >
              <SelectTrigger className="h-8">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="group">群聊</SelectItem>
                <SelectItem value="private">私聊</SelectItem>
              </SelectContent>
            </Select>
          </div>
        </div>
        <DialogFooter>
          <Button type="button" variant="outline" onClick={() => onOpenChange(false)}>
            取消
          </Button>
          <Button type="button" onClick={() => onAdd(activeScope, ruleType)}>
            添加
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

export const SharedMemoryManualFields = ChatTargetFields
