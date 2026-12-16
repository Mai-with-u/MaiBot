import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  AlertCircle,
  Copy,
  Info,
  Loader2,
  MoreHorizontal,
  Plus,
  SlidersHorizontal,
  Trash2,
  UsersRound,
} from 'lucide-react'
import { useEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'

import { ListFieldEditor } from '@/components/ListFieldEditor'
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert'
import { Avatar, AvatarFallback, AvatarImage } from '@/components/ui/avatar'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Switch } from '@/components/ui/switch'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from '@/components/ui/tooltip'
import { useToast } from '@/hooks/use-toast'
import { useResolvedAvatarUrl } from '@/lib/avatar-url'
import { generateId } from '@/lib/id'
import {
  getAdapterHostPolicy,
  getAllChatStreams,
  updateAdapterHostPolicy,
} from '@/lib/chat-management-api'
import type {
  AdapterAccountEntry,
  AdapterActiveIdentity,
  AdapterHostDefaultAction,
  AdapterHostPolicy,
  AdapterHostPolicyGroup,
  AdapterPolicyDefaults,
  ChatStreamType,
} from '@/lib/chat-management-api'

interface AdapterHostPolicyPanelProps {
  pluginId: string
  /** 账号与分组操作工具栏的挂载点（页签同一行）；未提供时渲染在面板顶部 */
  toolbarContainer?: HTMLElement | null
  /** 停止编辑后的自动保存防抖时长（毫秒），默认沿用 AUTOSAVE_DELAY_MS */
  autosaveDelayMs?: number
}

interface AdapterHostPolicyEditorProps {
  policy: AdapterHostPolicy
  globalDefaults: AdapterPolicyDefaults
  activeIdentity: AdapterActiveIdentity | null | undefined
  hasEntry: boolean | undefined
  accountEntries: AdapterAccountEntry[] | undefined
  saveStatus: string | null
  onGroupsChange: (policy: AdapterHostPolicy) => void
  toolbarContainer?: HTMLElement | null
  onSectionChange: (
    chatType: ChatStreamType,
    field: 'default_action' | 'allow_ids' | 'deny_ids' | 'disabled_ids',
    value: AdapterHostDefaultAction | string[]
  ) => void
}

/** 编辑停止后自动保存的防抖时长，与主程序配置页保持一致。 */
export const AUTOSAVE_DELAY_MS = 2000

function clonePolicy(policy: AdapterHostPolicy): AdapterHostPolicy {
  const cloned: AdapterHostPolicy = {
    group: {
      default_action: policy.group.default_action,
      allow_ids: [...policy.group.allow_ids],
      deny_ids: [...policy.group.deny_ids],
      ...(policy.group.disabled_ids?.length
        ? { disabled_ids: [...policy.group.disabled_ids] }
        : {}),
    },
    private: {
      default_action: policy.private.default_action,
      allow_ids: [...policy.private.allow_ids],
      deny_ids: [...policy.private.deny_ids],
      ...(policy.private.disabled_ids?.length
        ? { disabled_ids: [...policy.private.disabled_ids] }
        : {}),
    },
  }
  if (policy.policy_groups) {
    cloned.active_group = policy.active_group
    cloned.policy_groups = policy.policy_groups.map((group) => ({
      id: group.id,
      name: group.name,
      ...clonePolicy({ group: group.group, private: group.private }),
    }))
  }
  return cloned
}

function normalizePolicy(policy: AdapterHostPolicy): AdapterHostPolicy {
  const normalized = clonePolicy(policy)
  for (const chatType of ['group', 'private'] as const) {
    for (const field of ['allow_ids', 'deny_ids'] as const) {
      normalized[chatType][field] = [
        ...new Set(policy[chatType][field].map((id) => id.trim()).filter(Boolean)),
      ]
    }
  }
  for (const chatType of ['group', 'private'] as const) {
    const section = normalized[chatType]
    const disabledIds = [...new Set((section.disabled_ids ?? []).map((id) => id.trim()))].filter(
      (id) => section.allow_ids.includes(id) || section.deny_ids.includes(id)
    )
    if (disabledIds.length) section.disabled_ids = disabledIds
    else delete section.disabled_ids
  }
  if (normalized.policy_groups) {
    normalized.policy_groups = normalized.policy_groups.map((group) => ({
      id: group.id,
      name: group.name,
      ...normalizePolicy(
        group.id === normalized.active_group
          ? { group: normalized.group, private: normalized.private }
          : { group: group.group, private: group.private }
      ),
    }))
  }
  return normalized
}

/** 当前草稿先写入所在分组，再执行切换、复制等操作，避免丢失尚未自动保存的编辑。 */
function getDraftGroups(policy: AdapterHostPolicy): AdapterHostPolicyGroup[] {
  const draft = clonePolicy(policy)
  const groups = draft.policy_groups ?? [
    { id: 'default', name: '默认分组', group: draft.group, private: draft.private },
  ]
  return groups.map((group) =>
    group.id === (draft.active_group ?? 'default')
      ? { ...group, group: draft.group, private: draft.private }
      : group
  )
}

function formatSaveTime(timestamp: number): string {
  return new Date(timestamp).toLocaleTimeString('zh-CN', { hour12: false })
}

function GroupIdentity({
  groupId,
  name,
  identity,
}: {
  groupId: string
  name?: string
  identity: AdapterActiveIdentity
}) {
  const avatarUrl = useResolvedAvatarUrl(identity.platform, groupId, 'group', undefined, {
    accountId: identity.account_id,
    scope: identity.scope,
  })
  return (
    <div className="flex min-w-0 flex-1 items-center gap-2 overflow-hidden">
      <Avatar className="h-7 w-7">
        <AvatarImage src={avatarUrl} alt={name || groupId} />
        <AvatarFallback>
          <UsersRound className="text-muted-foreground h-4 w-4" />
        </AvatarFallback>
      </Avatar>
      {name && (
        <span className="truncate text-sm" title={name}>
          {name}
        </span>
      )}
    </div>
  )
}

function AdapterHostPolicyEditor({
  policy,
  globalDefaults,
  activeIdentity,
  hasEntry,
  accountEntries,
  saveStatus,
  onGroupsChange,
  toolbarContainer,
  onSectionChange,
}: AdapterHostPolicyEditorProps) {
  const [groupDialog, setGroupDialog] = useState<'new' | 'copy' | 'manage' | null>(null)
  const [groupName, setGroupName] = useState('')
  const groups = getDraftGroups(policy)
  const activeGroup = policy.active_group ?? 'default'
  const nameError = !groupName.trim()
    ? '请输入分组名称'
    : groups.some((group) => group.name === groupName.trim())
      ? '分组名称已存在'
      : null
  const changeGroups = (nextGroups: AdapterHostPolicyGroup[], nextActive = activeGroup) => {
    const selected = nextGroups.find((group) => group.id === nextActive)
    if (!selected) return
    onGroupsChange({
      group: selected.group,
      private: selected.private,
      policy_groups: nextGroups,
      active_group: nextActive,
    })
  }
  const addGroup = () => {
    if (nameError) return
    const rules =
      groupDialog === 'copy'
        ? clonePolicy(policy)
        : {
            group: { default_action: 'inherit' as const, allow_ids: [], deny_ids: [] },
            private: { default_action: 'inherit' as const, allow_ids: [], deny_ids: [] },
          }
    changeGroups([
      ...groups,
      {
        id: generateId(),
        name: groupName.trim(),
        group: rules.group,
        private: rules.private,
      },
    ])
    setGroupDialog(null)
  }
  const streamsQuery = useQuery({
    queryKey: ['chat-streams', 'all'],
    queryFn: getAllChatStreams,
    enabled: Boolean(
      activeIdentity?.platform && (policy.group.allow_ids.length || policy.group.deny_ids.length)
    ),
    staleTime: 60_000,
  })
  const groupNames = useMemo(() => {
    const names = new Map<string, string>()
    if (!activeIdentity) return names
    for (const stream of streamsQuery.data ?? []) {
      if (
        stream.platform !== activeIdentity.platform ||
        !stream.group_id ||
        !stream.group_name?.trim()
      )
        continue
      // 同一群有多个聊天流时，优先使用当前账号和连接记录的真实群名称。
      if (
        !names.has(stream.group_id) ||
        (stream.account_id === activeIdentity.account_id && stream.scope === activeIdentity.scope)
      )
        names.set(stream.group_id, stream.group_name.trim())
    }
    return names
  }, [streamsQuery.data, activeIdentity])
  const renderGroupIdentity = (value: unknown) => {
    if (!activeIdentity || typeof value !== 'string') return null
    const trimmedId = value.trim()
    const platformPrefix = `${activeIdentity.platform}:`
    const groupId = trimmedId.startsWith(platformPrefix)
      ? trimmedId.slice(platformPrefix.length)
      : trimmedId
    if (!groupId || groupId.includes('*') || groupId.includes(':')) return null
    return (
      <GroupIdentity groupId={groupId} name={groupNames.get(groupId)} identity={activeIdentity} />
    )
  }
  // 当前账号之外的条目：换账号登录后旧条目保留在配置中但不再生效
  // 同一账号可能在多个网关下各有条目，按账号 ID 去重
  const staleAccounts = [
    ...new Set(
      (accountEntries ?? [])
        .map((entry) => entry.account_id)
        .filter((id) => id && id !== (activeIdentity?.account_id ?? ''))
    ),
  ]

  const toolbar = (
    <div className="flex flex-wrap items-center justify-between gap-3">
      <div className="flex flex-wrap items-center gap-2">
        <Badge variant="secondary" data-testid="active-account-badge">
          当前账号 ID：{activeIdentity?.account_id || '未获取'}
        </Badge>
        {hasEntry === false && <Badge variant="outline">无专属规则，按全局默认生效</Badge>}
      </div>
      <div className="ml-auto flex flex-wrap items-center gap-2">
        <Select
          value={activeGroup}
          disabled={saveStatus === '自动保存中'}
          onValueChange={(id) => changeGroups(groups, id)}
        >
          <SelectTrigger id="adapter-policy-group" aria-label="当前生效分组" className="h-8 w-48">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            {groups.map((group) => (
              <SelectItem key={group.id} value={group.id}>
                {group.name}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        {saveStatus && (
          <span className="text-muted-foreground text-xs" data-testid="host-policy-save-status">
            {saveStatus}
          </span>
        )}
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button
              type="button"
              size="sm"
              variant="outline"
              aria-label="分组操作"
              title="分组操作"
            >
              <MoreHorizontal className="h-4 w-4" />
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end">
            <DropdownMenuItem
              disabled={saveStatus === '自动保存中'}
              onSelect={() => {
                setGroupName('')
                setGroupDialog('new')
              }}
            >
              <Plus className="h-4 w-4" />
              新建分组
            </DropdownMenuItem>
            <DropdownMenuItem
              disabled={saveStatus === '自动保存中'}
              onSelect={() => {
                setGroupName('')
                setGroupDialog('copy')
              }}
            >
              <Copy className="h-4 w-4" />
              复制当前组
            </DropdownMenuItem>
            <DropdownMenuItem onSelect={() => setGroupDialog('manage')}>
              <SlidersHorizontal className="h-4 w-4" />
              管理分组
            </DropdownMenuItem>
          </DropdownMenuContent>
        </DropdownMenu>
      </div>
    </div>
  )

  return (
    <div className="space-y-4">
      {toolbarContainer ? createPortal(toolbar, toolbarContainer) : toolbar}
      <Dialog
        open={groupDialog !== null}
        onOpenChange={(open) => {
          if (!open) setGroupDialog(null)
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>
              {groupDialog === 'manage'
                ? '管理策略分组'
                : groupDialog === 'copy'
                  ? '复制当前分组'
                  : '新建策略分组'}
            </DialogTitle>
            <DialogDescription>
              {groupDialog === 'manage'
                ? '当前生效分组不能删除，请先切换到其他分组。'
                : groupDialog === 'copy'
                  ? '复制当前组的全部规则，创建后仍使用当前组。'
                  : '新组默认继承全局设置，名单为空；创建后可从下拉框切换。'}
            </DialogDescription>
          </DialogHeader>
          {groupDialog === 'manage' ? (
            <div className="max-h-80 space-y-2 overflow-y-auto">
              {groups.map((group) => (
                <div
                  key={group.id}
                  className="flex items-center justify-between gap-2 rounded-md border p-3"
                >
                  <span className="truncate">{group.name}</span>
                  {group.id === activeGroup ? (
                    <Badge>当前生效</Badge>
                  ) : (
                    <Button
                      size="sm"
                      variant="outline"
                      aria-label={`删除分组 ${group.name}`}
                      disabled={saveStatus === '自动保存中'}
                      onClick={() => changeGroups(groups.filter((item) => item.id !== group.id))}
                    >
                      <Trash2 className="mr-1 h-4 w-4" />
                      删除
                    </Button>
                  )}
                </div>
              ))}
            </div>
          ) : (
            <form
              onSubmit={(event) => {
                event.preventDefault()
                addGroup()
              }}
              className="space-y-4"
            >
              <div className="space-y-2">
                <Label htmlFor="adapter-policy-group-name">分组名称</Label>
                <Input
                  id="adapter-policy-group-name"
                  value={groupName}
                  maxLength={100}
                  onChange={(event) => setGroupName(event.target.value)}
                  placeholder="例如：日常、测试、维护"
                />
                {groupName && nameError && <p className="text-destructive text-sm">{nameError}</p>}
              </div>
              <DialogFooter>
                <Button type="button" variant="outline" onClick={() => setGroupDialog(null)}>
                  取消
                </Button>
                <Button type="submit" disabled={Boolean(nameError) || saveStatus === '自动保存中'}>
                  创建
                </Button>
              </DialogFooter>
            </form>
          )}
        </DialogContent>
      </Dialog>
      {hasEntry === false && staleAccounts.length > 0 && (
        <Alert>
          <AlertCircle className="h-4 w-4" />
          <AlertDescription>
            规则按账号 ID 区分：当前账号（{activeIdentity?.account_id || '未知'}
            ）还没有专属规则，以下编辑保存后将为其新建；历史账号
            {staleAccounts.map((id) => ` ${id}`).join('、')}{' '}
            的规则保留在配置中，但对当前账号不再生效。
          </AlertDescription>
        </Alert>
      )}
      <div className="flex flex-col gap-4">
        {(['group', 'private'] as const).map((chatType) => {
          const section = policy[chatType]
          const globalAction = globalDefaults[chatType]
          const title = chatType === 'group' ? '群聊规则' : '私聊规则'
          const chatLabel = chatType === 'group' ? '群聊' : '私聊'
          const idLabel = chatType === 'group' ? '群号' : '用户 ID'
          const effectiveAction =
            section.default_action === 'inherit' ? globalAction : section.default_action
          // 接收所有消息时「接收」名单不起作用；默认不接收时「不接收」名单只在接收名单含 * 时才有意义
          const allowInactive = effectiveAction === 'allow'
          const denyInactive = effectiveAction === 'block' && !section.allow_ids.includes('*')
          const modeHint =
            effectiveAction === 'allow'
              ? `黑名单模式：接收所有${chatLabel}消息，只需在「拒收名单」中添加要屏蔽的${idLabel}。`
              : `白名单模式：默认不接收${chatLabel}消息，只需在「接收名单」中添加要接收的${idLabel}。`
          return (
            <Card key={chatType}>
              <CardHeader>
                <div className="flex items-start justify-between gap-3">
                  <CardTitle className="text-base">{title}</CardTitle>
                  <TooltipProvider>
                    <Tooltip>
                      <TooltipTrigger asChild>
                        <button
                          type="button"
                          aria-label={`${title}帮助`}
                          className="text-muted-foreground hover:text-foreground"
                        >
                          <Info className="h-4 w-4" />
                        </button>
                      </TooltipTrigger>
                      <TooltipContent>
                        拒收优先，支持 * 匹配全部。关闭条目后保留记录，暂不参与名单匹配。
                      </TooltipContent>
                    </Tooltip>
                  </TooltipProvider>
                </div>
              </CardHeader>
              <CardContent className="space-y-5">
                <div className="space-y-2">
                  <Label>默认规则：</Label>
                  <Select
                    value={section.default_action}
                    onValueChange={(value) =>
                      onSectionChange(chatType, 'default_action', value as AdapterHostDefaultAction)
                    }
                  >
                    <SelectTrigger>
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value="allow">接收所有消息</SelectItem>
                      <SelectItem value="block">默认不接收消息</SelectItem>
                      <SelectItem value="inherit">
                        与全局设置一致（
                        {globalAction === 'allow' ? '接收所有消息' : '默认不接收消息'}）
                      </SelectItem>
                    </SelectContent>
                  </Select>
                  <p
                    className="text-muted-foreground text-xs"
                    data-testid={`mode-hint:${chatType}`}
                  >
                    {modeHint}
                  </p>
                </div>

                {!allowInactive && (
                  <div className="space-y-2" data-testid={`allow-section:${chatType}`}>
                    <div>
                      <Label>接收名单</Label>
                    </div>
                    <ListFieldEditor
                      value={section.allow_ids}
                      onChange={(value) =>
                        onSectionChange(
                          chatType,
                          'allow_ids',
                          value.map((item) => String(item))
                        )
                      }
                      itemType="string"
                      emptyText="空列表"
                      placeholder={
                        chatType === 'group' ? '输入接收消息的群号' : '输入接收消息的用户 ID'
                      }
                      renderItemSuffix={(value) => {
                        const id = String(value).trim()
                        const enabled = !(section.disabled_ids ?? []).includes(id)
                        return (
                          <>
                            {chatType === 'group' && renderGroupIdentity(value)}
                            <Switch
                              checked={enabled}
                              disabled={!id}
                              aria-label={`启用名单规则 ${id}`}
                              onCheckedChange={(checked) =>
                                onSectionChange(
                                  chatType,
                                  'disabled_ids',
                                  checked
                                    ? (section.disabled_ids ?? []).filter((item) => item !== id)
                                    : [...(section.disabled_ids ?? []), id]
                                )
                              }
                            />
                          </>
                        )
                      }}
                    />
                  </div>
                )}

                {!denyInactive && (
                  <div className="space-y-2" data-testid={`deny-section:${chatType}`}>
                    <div>
                      <Label>拒收名单</Label>
                    </div>
                    <ListFieldEditor
                      value={section.deny_ids}
                      onChange={(value) =>
                        onSectionChange(
                          chatType,
                          'deny_ids',
                          value.map((item) => String(item))
                        )
                      }
                      itemType="string"
                      emptyText="空列表"
                      placeholder={
                        chatType === 'group' ? '输入不接收消息的群号' : '输入不接收消息的用户 ID'
                      }
                      renderItemSuffix={(value) => {
                        const id = String(value).trim()
                        const enabled = !(section.disabled_ids ?? []).includes(id)
                        return (
                          <>
                            {chatType === 'group' && renderGroupIdentity(value)}
                            <Switch
                              checked={enabled}
                              disabled={!id}
                              aria-label={`启用名单规则 ${id}`}
                              onCheckedChange={(checked) =>
                                onSectionChange(
                                  chatType,
                                  'disabled_ids',
                                  checked
                                    ? (section.disabled_ids ?? []).filter((item) => item !== id)
                                    : [...(section.disabled_ids ?? []), id]
                                )
                              }
                            />
                          </>
                        )
                      }}
                    />
                  </div>
                )}
              </CardContent>
            </Card>
          )
        })}
      </div>
    </div>
  )
}

export function AdapterHostPolicyPanel({
  pluginId,
  toolbarContainer,
  autosaveDelayMs = AUTOSAVE_DELAY_MS,
}: AdapterHostPolicyPanelProps) {
  const queryClient = useQueryClient()
  const { toast } = useToast()
  const queryKey = ['adapter-host-policy', pluginId] as const
  const policyQuery = useQuery({
    queryKey,
    queryFn: () => getAdapterHostPolicy(pluginId),
    // 未连接时频繁检查，连接成功后自动显示规则；连接后定期同步账号与规则归属。
    refetchInterval: (query) => (query.state.data?.active_identity ? 30_000 : 3_000),
    refetchOnMount: 'always',
    refetchOnWindowFocus: 'always',
  })
  const serverPolicy = policyQuery.data?.policy
  const hasActiveIdentity = Boolean(policyQuery.data?.active_identity)
  const serverPolicyText = serverPolicy ? JSON.stringify(serverPolicy) : null
  // 草稿与保存状态放在面板层：回包只更新内容，不重挂载组件；
  // 与服务端数据比较一律用内容快照，结构化共享会保留相同内容的旧对象引用。
  const [policy, setPolicy] = useState<AdapterHostPolicy | null>(() =>
    serverPolicy ? clonePolicy(serverPolicy) : null
  )
  // 保存成功时间按内容记录：草稿内容变化后自动失效，切换插件不会残留过期状态
  const [lastSaved, setLastSaved] = useState<{ text: string; at: number } | null>(null)
  const [serverSnapshot, setServerSnapshot] = useState<string | null>(serverPolicyText)
  const pendingSaveRef = useRef<AdapterHostPolicy | null>(null)
  const autosaveTimerRef = useRef<number | null>(null)
  // 空白行只属于编辑草稿；保存与脏状态比较使用和后端一致的有效规则。
  const policyText = policy ? JSON.stringify(normalizePolicy(policy)) : null

  const hasUnsavedChanges =
    policyText !== null && serverPolicyText !== null && policyText !== serverPolicyText

  const saveMutation = useMutation({
    mutationFn: (next: AdapterHostPolicy) =>
      updateAdapterHostPolicy(pluginId, normalizePolicy(next)),
    onSuccess: (response) => {
      const savedText = JSON.stringify(response.policy)
      setServerSnapshot(savedText)
      // 保存回包只更新服务端快照，保留空白输入框和请求期间产生的新编辑。
      setLastSaved({ text: savedText, at: Date.now() })
      queryClient.setQueryData(queryKey, response)
      void queryClient.invalidateQueries({ queryKey: ['chat-stream-detail'] })
    },
    onError: (error) => {
      toast({
        title: '主程序放行规则保存失败',
        description: error instanceof Error ? error.message : '请稍后重试',
        variant: 'destructive',
      })
    },
  })
  const { mutate } = saveMutation

  // 服务端内容变化（切换插件或重新拉取）时重置草稿，实现热重载。
  // 快照与回包一致时不覆盖，避免保存期间的新编辑被热重载冲掉。
  if (
    serverPolicyText !== null &&
    serverPolicy !== undefined &&
    serverPolicyText !== serverSnapshot
  ) {
    setServerSnapshot(serverPolicyText)
    setPolicy(clonePolicy(serverPolicy))
  }

  // 自动保存：编辑停止后写回后端
  useEffect(() => {
    // 适配器断开后不能确定规则归属，取消尚未提交的草稿保存。
    if (!hasActiveIdentity) {
      pendingSaveRef.current = null
      return
    }
    if (!hasUnsavedChanges || !policy) {
      pendingSaveRef.current = null
      return
    }
    pendingSaveRef.current = policy
    // 等当前保存结束再提交最新草稿，避免并发回包打乱规则顺序。
    if (saveMutation.isPending) {
      return
    }
    const timer = window.setTimeout(() => {
      autosaveTimerRef.current = null
      pendingSaveRef.current = null
      mutate(policy)
    }, autosaveDelayMs)
    autosaveTimerRef.current = timer
    return () => {
      window.clearTimeout(timer)
      if (autosaveTimerRef.current === timer) {
        autosaveTimerRef.current = null
      }
    }
  }, [
    policy,
    hasUnsavedChanges,
    hasActiveIdentity,
    saveMutation.isPending,
    mutate,
    autosaveDelayMs,
  ])

  // 切换页签会卸载面板；立即提交尚在防抖期的最新草稿，避免编辑丢失
  useEffect(
    () => () => {
      if (pendingSaveRef.current) {
        mutate(pendingSaveRef.current)
        pendingSaveRef.current = null
      }
    },
    [mutate]
  )

  // 分组变更立即保存：取消尚未执行的自动保存，立即写回最新策略
  const saveNow = (nextPolicy = policy) => {
    if (autosaveTimerRef.current !== null) {
      window.clearTimeout(autosaveTimerRef.current)
      autosaveTimerRef.current = null
    }
    pendingSaveRef.current = null
    if (nextPolicy && hasActiveIdentity) {
      mutate(nextPolicy)
    }
  }

  if (policyQuery.isLoading) {
    return (
      <div className="text-muted-foreground flex h-48 items-center justify-center gap-2 text-sm">
        <Loader2 className="h-4 w-4 animate-spin" />
        正在加载主程序规则
      </div>
    )
  }

  if (policyQuery.isError || !policyQuery.data || !policy) {
    return (
      <Alert variant="destructive">
        <AlertCircle className="h-4 w-4" />
        <AlertDescription>
          {policyQuery.error instanceof Error ? policyQuery.error.message : '主程序规则加载失败'}
        </AlertDescription>
      </Alert>
    )
  }

  if (!hasActiveIdentity) {
    return (
      <Alert>
        <Info className="h-4 w-4" />
        <AlertTitle>适配器未连接上对应平台</AlertTitle>
        <AlertDescription>
          需要正确填写适配器的相关连接配置，连接上对应平台后，可以设置黑白名单对应规则。
        </AlertDescription>
      </Alert>
    )
  }

  const saveStatus = saveMutation.isPending
    ? '自动保存中'
    : saveMutation.isError
      ? '自动保存失败'
      : hasUnsavedChanges
        ? '未保存的更改'
        : lastSaved && lastSaved.text === policyText
          ? `已保存 ${formatSaveTime(lastSaved.at)}`
          : null

  return (
    <AdapterHostPolicyEditor
      policy={policy}
      globalDefaults={policyQuery.data.global_defaults}
      activeIdentity={policyQuery.data.active_identity}
      hasEntry={policyQuery.data.has_entry}
      accountEntries={policyQuery.data.account_entries}
      saveStatus={saveStatus}
      onGroupsChange={(nextPolicy) => {
        setPolicy(nextPolicy)
        saveNow(nextPolicy)
      }}
      toolbarContainer={toolbarContainer}
      onSectionChange={(chatType, field, value) =>
        setPolicy((current) => {
          if (!current) return current
          const section = { ...current[chatType], [field]: value }
          if ((field === 'allow_ids' || field === 'deny_ids') && Array.isArray(value)) {
            const previous = current[chatType][field]
            // 修改 ID 时保留开关状态；删除时同时清理状态，避免重新添加后意外停用。
            section.disabled_ids = (section.disabled_ids ?? [])
              .map((id) => {
                const index = previous.findIndex((item) => item.trim() === id)
                return previous.length === value.length &&
                  index >= 0 &&
                  !value.some((item) => item.trim() === id)
                  ? value[index].trim()
                  : id
              })
              .filter((id) =>
                [...section.allow_ids, ...section.deny_ids].some((item) => item.trim() === id)
              )
          }
          return { ...current, [chatType]: section }
        })
      }
    />
  )
}
