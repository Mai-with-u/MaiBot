import { memo, useCallback, useEffect, useRef, useState } from 'react'
import { ChevronDown, ChevronUp, ExternalLink, Plus, Trash2 } from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Label } from '@/components/ui/label'
import { Switch } from '@/components/ui/switch'
import { getChatStreams, type ChatStream } from '@/lib/chat-management-api'
import { getBotConfigCached } from '@/lib/config-api'
import type { FieldHookComponent } from '@/lib/field-hooks'

import { EXACT_GROUP_SCOPE_OPTIONS, GROUP_SCOPE_OPTIONS, buildDefinedPlatformOptions, buildGroupTargetPatch, chatStreamTargetId, chatStreamTypeLabel, expressionTargetOptionKey, findSharedMemoryChatStream, groupScopeLabel, normalizeExpressionRuleType, normalizeSharedMemoryChatStreams, normalizeSpecialTextValue, resolveGroupPlatformValue, resolveGroupScopeKind, ruleTypeLabel, withCurrentPlatformOption, type ExpressionGroupTarget, type ExpressionGroupValue, type ExpressionRuleType, type GroupScopeKind, type PlatformSelectOption } from './scopeModel'
import { AddTargetScopeDialog, ChatTargetResolutionPreview, ScopeTargetFields, SharedMemoryChatStreamSelect, SharedMemoryManualFields, useExactChatTargetResolution } from './scopeFields'

export const ExpressionGroupMemberItem = memo(function ExpressionGroupMemberItem({
  chatStreamOptions = [],
  definedPlatformOptions,
  groupIndex,
  groupLabel,
  isSharedMemoryGroup = false,
  member,
  memberIndex,
  onRemoveMember,
  onUpdateMember,
  scopeKind,
  usePlatformSelect,
}: {
  chatStreamOptions?: ChatStream[]
  definedPlatformOptions: PlatformSelectOption[]
  groupIndex: number
  groupLabel: string
  isSharedMemoryGroup?: boolean
  member: ExpressionGroupTarget
  memberIndex: number
  onRemoveMember: (groupIndex: number, memberIndex: number) => void
  onUpdateMember: (
    groupIndex: number,
    memberIndex: number,
    patch: Partial<ExpressionGroupTarget>
  ) => void
  scopeKind: GroupScopeKind
  usePlatformSelect: boolean
}) {
  const platformOptions = withCurrentPlatformOption(definedPlatformOptions, member.platform)
  const platform = normalizeSpecialTextValue(member.platform)
  const itemId = normalizeSpecialTextValue(member.item_id)
  const platformValue =
    platform && platform !== '*' ? platform : (platformOptions[0]?.value ?? 'qq')
  const chatTargetState = useExactChatTargetResolution(
    platformValue,
    itemId,
    member.rule_type,
    scopeKind === 'chat'
  )
  const sharedMemoryChat = isSharedMemoryGroup
    ? findSharedMemoryChatStream(chatStreamOptions, member)
    : undefined
  const hasSharedMemoryTarget = isSharedMemoryGroup && Boolean(platform && itemId)
  const unmatchedSharedMemoryTarget =
    isSharedMemoryGroup && hasSharedMemoryTarget && !sharedMemoryChat
  const unmatchedSharedMemoryTargetKey = unmatchedSharedMemoryTarget
    ? expressionTargetOptionKey(member)
    : ''
  const [openedUnmatchedTargetKey, setOpenedUnmatchedTargetKey] = useState(
    unmatchedSharedMemoryTargetKey
  )
  const [manualEditing, setManualEditing] = useState(unmatchedSharedMemoryTarget)
  const showSharedMemoryManualFields = isSharedMemoryGroup && manualEditing

  if (isSharedMemoryGroup) {
    if (!unmatchedSharedMemoryTargetKey) {
      if (openedUnmatchedTargetKey !== '' || manualEditing) {
        setOpenedUnmatchedTargetKey('')
        setManualEditing(false)
      }
    } else if (openedUnmatchedTargetKey !== unmatchedSharedMemoryTargetKey) {
      setOpenedUnmatchedTargetKey(unmatchedSharedMemoryTargetKey)
      setManualEditing(true)
    }
  }

  const updateScopeField = (patch: Partial<ExpressionGroupTarget>) => {
    onUpdateMember(groupIndex, memberIndex, {
      ...patch,
      ...(patch.platform !== undefined && scopeKind === 'platform' ? { item_id: '*' } : {}),
      ...(patch.item_id !== undefined &&
      scopeKind === 'chat' &&
      (!normalizeSpecialTextValue(member.platform) || member.platform === '*')
        ? { platform: resolveGroupPlatformValue(member, platformOptions) }
        : {}),
    })
  }

  return (
    <div className="bg-background/80 space-y-2 rounded-md px-2.5 py-2">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex min-w-0 flex-wrap items-center gap-1.5">
          {isSharedMemoryGroup ? (
            sharedMemoryChat ? (
              <>
                <span className="max-w-[24rem] truncate text-sm font-semibold">
                  {sharedMemoryChat.display_name || chatStreamTargetId(sharedMemoryChat)}
                </span>
                <Badge variant="secondary" className="px-1.5 py-0 text-xs">
                  {chatStreamTypeLabel(sharedMemoryChat.chat_type)}
                </Badge>
                <span className="text-muted-foreground max-w-[18rem] truncate font-mono text-xs">
                  {sharedMemoryChat.platform}:{chatStreamTargetId(sharedMemoryChat)}
                </span>
              </>
            ) : (
              <>
                <span className="text-muted-foreground truncate text-sm font-semibold">
                  {hasSharedMemoryTarget ? `${platform}:${itemId}` : '未选择聊天流'}
                </span>
                <Badge variant="secondary" className="px-1.5 py-0 text-xs">
                  {hasSharedMemoryTarget ? '未匹配' : '待选择'}
                </Badge>
              </>
            )
          ) : (
            <>
              <span className="truncate text-sm font-semibold">{groupScopeLabel(member)}</span>
              <Badge variant="secondary" className="px-1.5 py-0 text-xs">
                {ruleTypeLabel(member.rule_type)}
              </Badge>
              {scopeKind === 'chat' && <ChatTargetResolutionPreview state={chatTargetState} />}
            </>
          )}
        </div>
        <Button
          type="button"
          size="icon"
          variant="ghost"
          className="text-destructive hover:text-destructive h-7 w-7"
          aria-label={`删除${groupLabel} ${groupIndex + 1} 的成员 ${memberIndex + 1}`}
          title="删除成员"
          onClick={() => onRemoveMember(groupIndex, memberIndex)}
        >
          <Trash2 className="h-4 w-4" />
        </Button>
      </div>

      {isSharedMemoryGroup ? (
        <div className="space-y-2">
          <div className="flex min-w-0 flex-col gap-2 sm:flex-row sm:items-center">
            <div className="min-w-0 flex-1">
              <SharedMemoryChatStreamSelect
                chats={chatStreamOptions}
                target={member}
                onSelect={(patch) => {
                  setManualEditing(false)
                  updateScopeField(patch)
                }}
              />
            </div>
            <Button
              type="button"
              size="sm"
              variant="outline"
              className="h-8 shrink-0"
              onClick={() => setManualEditing((current) => !current)}
            >
              {showSharedMemoryManualFields ? '收起手动填写' : '手动填写'}
            </Button>
          </div>
          {showSharedMemoryManualFields && (
            <SharedMemoryManualFields target={member} onChange={updateScopeField} />
          )}
        </div>
      ) : scopeKind === 'global' ? (
        <div className="bg-background/70 text-muted-foreground rounded-md border px-2.5 py-2 text-xs">
          当前范围不需要填写平台或聊天流 ID。
        </div>
      ) : (
        <ScopeTargetFields
          chatTargetState={chatTargetState}
          itemId={itemId}
          onItemIdChange={(value) => updateScopeField({ item_id: value })}
          onPlatformChange={(value) => updateScopeField({ platform: value })}
          platform={platform}
          platformFallback={platformOptions[0]?.value ?? 'qq'}
          platformLabelVisibility="always"
          platformOptions={platformOptions}
          scopeKind={scopeKind}
          suppressedScopes={['global']}
          usePlatformSelect={usePlatformSelect}
        />
      )}
    </div>
  )
}, (previous, next) => {
  return (
    previous.groupIndex === next.groupIndex &&
    previous.memberIndex === next.memberIndex &&
    previous.groupLabel === next.groupLabel &&
    previous.isSharedMemoryGroup === next.isSharedMemoryGroup &&
    previous.scopeKind === next.scopeKind &&
    previous.usePlatformSelect === next.usePlatformSelect &&
    previous.chatStreamOptions === next.chatStreamOptions &&
    previous.definedPlatformOptions === next.definedPlatformOptions &&
    previous.onRemoveMember === next.onRemoveMember &&
    previous.onUpdateMember === next.onUpdateMember &&
    previous.member.platform === next.member.platform &&
    previous.member.item_id === next.member.item_id &&
    previous.member.rule_type === next.member.rule_type
  )
})

export const normalizeExpressionTarget = (value: unknown): ExpressionGroupTarget => {
  const source = value && typeof value === 'object' ? (value as Record<string, unknown>) : {}
  return {
    platform: typeof source.platform === 'string' ? source.platform.trim() : 'qq',
    item_id: typeof source.item_id === 'string' ? source.item_id.trim() : '',
    rule_type: normalizeExpressionRuleType(source.rule_type ?? source.type),
  }
}

export const normalizeExpressionGroups = (value: unknown): ExpressionGroupValue[] => {
  if (!Array.isArray(value)) return []
  return value.map((item) => {
    const source = item && typeof item === 'object' ? (item as Record<string, unknown>) : {}
    let rawMembers: unknown[] = []
    if (Array.isArray(source.targets)) {
      rawMembers = source.targets
    } else if (Array.isArray(source.expression_groups)) {
      rawMembers = source.expression_groups
    } else if (Array.isArray(source.jargon_groups)) {
      rawMembers = source.jargon_groups
    }
    const members = rawMembers.map(normalizeExpressionTarget)
    return { targets: members }
  })
}

export const createExpressionTarget = (
  scopeKind: GroupScopeKind,
  platformOptions: PlatformSelectOption[],
  ruleType: ExpressionRuleType = 'group'
): ExpressionGroupTarget => {
  const baseTarget: ExpressionGroupTarget = {
    platform: platformOptions[0]?.value ?? 'qq',
    item_id: '',
    rule_type: ruleType,
  }
  return {
    ...baseTarget,
    ...buildGroupTargetPatch(scopeKind, baseTarget, platformOptions),
  }
}

export const ExpressionGroupsHook: FieldHookComponent = ({
  fieldPath,
  onChange,
  onParentChange,
  parentValues,
  schema,
  value,
}) => {
  const groups = normalizeExpressionGroups(value)
  const isJargonGroup = fieldPath?.includes('jargon') ?? false
  const isSharedMemoryGroup = fieldPath?.includes('shared_memory_groups') ?? false
  const isFocusGroup = fieldPath?.includes('focus_groups') ?? false
  const displaysAsSection =
    isSharedMemoryGroup &&
    Boolean(schema && 'x-display-as-section' in schema && schema['x-display-as-section'])
  const globalMemorySharingEnabled =
    isSharedMemoryGroup && parentValues?.global_memory_sharing_enabled === true
  const groupLabel = isSharedMemoryGroup
    ? '共享记忆组'
    : isFocusGroup
      ? 'Focus 共享组'
      : isJargonGroup
        ? '黑话共享组'
        : '表达共享组'
  const learnedContentLabel = isJargonGroup ? '黑话' : '表达方式'
  const supportsWildcardTargets = !isSharedMemoryGroup
  const groupScopeOptions = supportsWildcardTargets
    ? GROUP_SCOPE_OPTIONS
    : EXACT_GROUP_SCOPE_OPTIONS
  const helperText = isSharedMemoryGroup
    ? '把几个群聊或私聊放进同一组后，麦麦在其中任意一个聊天里回忆长期记忆时，会一起参考同组聊天的记忆；新产生的内容仍记在原来的聊天里。'
    : isFocusGroup
      ? '配置后只有同组聊天流共享 Focus，不同组可以分别进入 Focus。'
      : `每个共享组内的聊天流会共享已学习的${learnedContentLabel}。`
  const [collapsedGroups, setCollapsedGroups] = useState<Set<number>>(() =>
    isSharedMemoryGroup
      ? new Set(Array.from({ length: groups.length }, (_, index) => index))
      : new Set()
  )
  const [definedPlatformOptions, setDefinedPlatformOptions] = useState<PlatformSelectOption[]>([])
  const [chatStreamOptions, setChatStreamOptions] = useState<ChatStream[]>([])
  const [showAddGroupPanel, setShowAddGroupPanel] = useState(false)
  const [addingMemberGroupIndex, setAddingMemberGroupIndex] = useState<number | null>(null)

  if (isSharedMemoryGroup) {
    if (globalMemorySharingEnabled) {
      const allGroupIndexes = new Set(Array.from({ length: groups.length }, (_, index) => index))
      let collapsedSame = collapsedGroups.size === allGroupIndexes.size
      if (collapsedSame) {
        for (const index of allGroupIndexes) {
          if (!collapsedGroups.has(index)) {
            collapsedSame = false
            break
          }
        }
      }
      if (!collapsedSame) {
        setCollapsedGroups(allGroupIndexes)
      }
      if (showAddGroupPanel) {
        setShowAddGroupPanel(false)
      }
      if (addingMemberGroupIndex !== null) {
        setAddingMemberGroupIndex(null)
      }
    } else {
      let needsPrune = false
      collapsedGroups.forEach((index) => {
        if (index >= groups.length) {
          needsPrune = true
        }
      })
      if (needsPrune) {
        const next = new Set<number>()
        collapsedGroups.forEach((index) => {
          if (index < groups.length) {
            next.add(index)
          }
        })
        setCollapsedGroups(next)
      }
    }
  }

  useEffect(() => {
    if (!isSharedMemoryGroup) {
      return
    }

    let disposed = false
    getChatStreams()
      .then((chats) => {
        if (!disposed) {
          setChatStreamOptions(normalizeSharedMemoryChatStreams(chats))
        }
      })
      .catch((error: unknown) => {
        console.error('加载共享记忆组聊天流列表失败:', error)
      })

    return () => {
      disposed = true
    }
  }, [isSharedMemoryGroup])

  useEffect(() => {
    if (!isJargonGroup) {
      return
    }

    let disposed = false
    getBotConfigCached()
      .then((config) => {
        if (!disposed) {
          setDefinedPlatformOptions(buildDefinedPlatformOptions(config))
        }
      })
      .catch((error: unknown) => {
        console.error('加载黑话共享组平台列表失败:', error)
      })

    return () => {
      disposed = true
    }
  }, [isJargonGroup])

  const updateGroups = (nextGroups: ExpressionGroupValue[]) => {
    onChange?.(
      nextGroups.map((group) => ({
        targets: group.targets.map((target) => ({
          platform: target.platform,
          item_id: target.item_id,
          rule_type: target.rule_type,
        })),
      }))
    )
  }

  const addGroup = (scopeKind: GroupScopeKind, ruleType: ExpressionRuleType) => {
    if (globalMemorySharingEnabled) return

    updateGroups([
      ...groups,
      { targets: [createExpressionTarget(scopeKind, definedPlatformOptions, ruleType)] },
    ])
    setShowAddGroupPanel(false)
  }

  const toggleGroupCollapsed = (groupIndex: number) => {
    if (globalMemorySharingEnabled) return

    setCollapsedGroups((current) => {
      const next = new Set(current)
      if (next.has(groupIndex)) {
        next.delete(groupIndex)
      } else {
        next.add(groupIndex)
      }
      return next
    })
  }

  const removeGroup = (groupIndex: number) => {
    updateGroups(groups.filter((_, index) => index !== groupIndex))
  }

  const addMember = (
    groupIndex: number,
    scopeKind: GroupScopeKind,
    ruleType: ExpressionRuleType
  ) => {
    if (globalMemorySharingEnabled) return

    updateGroups(
      groups.map((group, index) =>
        index === groupIndex
          ? {
              targets: [
                ...group.targets,
                createExpressionTarget(scopeKind, definedPlatformOptions, ruleType),
              ],
            }
          : group
      )
    )
    setAddingMemberGroupIndex(null)
  }

  const removeMember = (groupIndex: number, memberIndex: number) => {
    updateGroups(
      groups.map((group, index) =>
        index === groupIndex
          ? {
              targets: group.targets.filter(
                (_, currentMemberIndex) => currentMemberIndex !== memberIndex
              ),
            }
          : group
      )
    )
  }

  const updateMember = (
    groupIndex: number,
    memberIndex: number,
    patch: Partial<ExpressionGroupTarget>
  ) => {
    updateGroups(
      groups.map((group, index) =>
        index === groupIndex
          ? {
              targets: group.targets.map((member, currentMemberIndex) =>
                currentMemberIndex === memberIndex ? { ...member, ...patch } : member
              ),
            }
          : group
      )
    )
  }
  const removeMemberRef = useRef(removeMember)
  const updateMemberRef = useRef(updateMember)
  removeMemberRef.current = removeMember
  updateMemberRef.current = updateMember
  const stableRemoveMember = useCallback((groupIndex: number, memberIndex: number) => {
    removeMemberRef.current(groupIndex, memberIndex)
  }, [])
  const stableUpdateMember = useCallback(
    (groupIndex: number, memberIndex: number, patch: Partial<ExpressionGroupTarget>) => {
      updateMemberRef.current(groupIndex, memberIndex, patch)
    },
    []
  )

  return (
    <div
      className={displaysAsSection ? 'space-y-3' : 'bg-card space-y-3 rounded-lg border p-4 sm:p-5'}
    >
      {isSharedMemoryGroup && (
        <div className="bg-muted/20 flex flex-col gap-3 rounded-md border px-3 py-3 sm:flex-row sm:items-center sm:justify-between">
          <div className="space-y-1">
            <Label className="text-sm font-medium">全局共享记忆</Label>
            <p className="text-muted-foreground text-xs">
              开启后普通记忆查询会在所有聊天流范围内检索。
            </p>
          </div>
          <Switch
            aria-label="全局共享记忆"
            checked={globalMemorySharingEnabled}
            onCheckedChange={(checked) =>
              onParentChange?.('global_memory_sharing_enabled', checked)
            }
          />
        </div>
      )}
      <div className="flex flex-col gap-2 sm:flex-row sm:items-start sm:justify-between">
        <div className="space-y-1">
          {!displaysAsSection && <h3 className="text-base font-semibold">{groupLabel}</h3>}
          <p className="text-muted-foreground text-sm">{helperText}</p>
        </div>
        <div className="flex shrink-0 items-center gap-2">
          {isSharedMemoryGroup && (
            <Button asChild size="sm" variant="outline" className="h-8">
              <a href="/config/bot?mode=groups&kind=memory">
                <ExternalLink className="h-3.5 w-3.5" />
                共享组设置
              </a>
            </Button>
          )}
          <Button
            type="button"
            size="icon"
            variant="outline"
            aria-label={`添加${groupLabel}`}
            title={
              globalMemorySharingEnabled ? '全局共享开启时不需要配置共享组' : `添加${groupLabel}`
            }
            disabled={globalMemorySharingEnabled}
            onClick={() => {
              setShowAddGroupPanel(true)
            }}
          >
            <Plus className="h-4 w-4" />
          </Button>
        </div>
      </div>

      <AddTargetScopeDialog
        defaultScope="chat"
        description="选择成员作用范围和聊天类型；可选范围由当前配置能力决定。"
        open={showAddGroupPanel && !globalMemorySharingEnabled}
        title={`选择${groupLabel}的第一个成员`}
        onAdd={addGroup}
        onOpenChange={(open) => {
          if (globalMemorySharingEnabled) {
            setShowAddGroupPanel(false)
            return
          }
          setShowAddGroupPanel(open)
        }}
        scopeOptions={groupScopeOptions}
      />

      {groups.length === 0 ? (
        <div className="bg-muted/30 text-muted-foreground rounded-md border border-dashed px-4 py-8 text-center text-sm">
          {globalMemorySharingEnabled
            ? '全局共享已开启，暂不需要配置共享记忆组。'
            : isSharedMemoryGroup
              ? `暂无${groupLabel}，点击上方按钮添加后可直接选择群聊或私聊。`
              : `暂无${groupLabel}，点击上方按钮选择第一个成员。`}
        </div>
      ) : (
        <div className="space-y-2">
          {groups.map((group, groupIndex) => {
            const isCollapsed = globalMemorySharingEnabled || collapsedGroups.has(groupIndex)

            return (
              <div
                key={groupIndex}
                className="bg-muted/20 space-y-2 rounded-md border p-2.5 sm:p-3"
              >
                <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-sm font-medium">
                      {groupLabel} {groupIndex + 1}
                    </span>
                    <Badge variant="secondary">{group.targets.length} 个成员</Badge>
                  </div>
                  <div className="flex gap-2">
                    <Button
                      type="button"
                      size="icon"
                      variant="outline"
                      className="h-8 w-8"
                      aria-label={`添加${groupLabel} ${groupIndex + 1} 的成员`}
                      title={globalMemorySharingEnabled ? '全局共享开启时共享组已折叠' : '添加成员'}
                      disabled={globalMemorySharingEnabled}
                      onClick={() =>
                        setAddingMemberGroupIndex((currentGroupIndex) =>
                          currentGroupIndex === groupIndex ? null : groupIndex
                        )
                      }
                    >
                      <Plus className="h-4 w-4" />
                    </Button>
                    <Button
                      type="button"
                      size="icon"
                      variant="ghost"
                      className="h-8 w-8"
                      aria-label={
                        isCollapsed
                          ? `展开${groupLabel} ${groupIndex + 1}`
                          : `折叠${groupLabel} ${groupIndex + 1}`
                      }
                      title={
                        globalMemorySharingEnabled
                          ? '全局共享开启时共享组已折叠'
                          : isCollapsed
                            ? '展开'
                            : '折叠'
                      }
                      disabled={globalMemorySharingEnabled}
                      onClick={() => toggleGroupCollapsed(groupIndex)}
                    >
                      {isCollapsed ? (
                        <ChevronDown className="h-4 w-4" />
                      ) : (
                        <ChevronUp className="h-4 w-4" />
                      )}
                    </Button>
                    <Button
                      type="button"
                      size="icon"
                      variant="ghost"
                      className="h-8 w-8"
                      aria-label={`删除${groupLabel} ${groupIndex + 1}`}
                      title={
                        globalMemorySharingEnabled
                          ? '全局共享开启时共享组已折叠'
                          : `删除${groupLabel} ${groupIndex + 1}`
                      }
                      disabled={globalMemorySharingEnabled}
                      onClick={() => removeGroup(groupIndex)}
                    >
                      <Trash2 className="h-4 w-4" />
                    </Button>
                  </div>
                </div>

                {!isCollapsed &&
                  (group.targets.length === 0 ? (
                    <div className="bg-background/70 text-muted-foreground rounded-md px-3 py-4 text-sm">
                      这个{groupLabel}还没有成员。
                    </div>
                  ) : (
                    <div className="space-y-1.5">
                      {group.targets.map((member, memberIndex) => {
                        const scopeKind = supportsWildcardTargets
                          ? resolveGroupScopeKind(member)
                          : 'chat'

                        return (
                          <ExpressionGroupMemberItem
                            chatStreamOptions={chatStreamOptions}
                            key={`${groupIndex}-${memberIndex}`}
                            definedPlatformOptions={definedPlatformOptions}
                            groupIndex={groupIndex}
                            groupLabel={groupLabel}
                            isSharedMemoryGroup={isSharedMemoryGroup}
                            member={member}
                            memberIndex={memberIndex}
                            onRemoveMember={stableRemoveMember}
                            onUpdateMember={stableUpdateMember}
                            scopeKind={scopeKind}
                            usePlatformSelect={isJargonGroup}
                          />
                        )
                      })}
                    </div>
                  ))}
              </div>
            )
          })}
        </div>
      )}
      <AddTargetScopeDialog
        defaultScope="chat"
        description="选择成员作用范围和聊天类型；可选范围由当前配置能力决定。"
        open={addingMemberGroupIndex !== null && !globalMemorySharingEnabled}
        title={`选择${groupLabel} ${
          addingMemberGroupIndex === null ? '' : addingMemberGroupIndex + 1
        } 的新成员`}
        onAdd={(scopeKind, ruleType) => {
          if (addingMemberGroupIndex === null) return
          addMember(addingMemberGroupIndex, scopeKind, ruleType)
        }}
        onOpenChange={(open) => {
          if (globalMemorySharingEnabled || !open) setAddingMemberGroupIndex(null)
        }}
        scopeOptions={groupScopeOptions}
      />
    </div>
  )
}

export const JargonGroupsHook = ExpressionGroupsHook

export const AMemorixSharedMemoryGroupsHook = ExpressionGroupsHook

export const FocusGroupsHook = ExpressionGroupsHook
