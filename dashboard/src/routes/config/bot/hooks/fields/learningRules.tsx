import { memo, useCallback, useEffect, useRef, useState } from 'react'
import { Plus, Trash2 } from 'lucide-react'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { Button } from '@/components/ui/button'
import { Switch } from '@/components/ui/switch'
import { getBotConfigCached } from '@/lib/config-api'
import { createListItemEditorHook } from '../ListItemEditorHookFactory'

import { LEARNING_ITEM_FALLBACK_SCHEMA, LEARNING_RULE_SCOPE_OPTIONS, buildDefinedPlatformOptions, buildLearningRulePatch, learningFlagLabel, learningScopeLabel, normalizeExpressionRuleType, normalizeSpecialTextValue, platformLabel, resolveLearningScopeKind, ruleTypeLabel, withCurrentPlatformOption, type ExpressionRuleType, type LearningRuleEditorProps, type LearningScopeKind, type PlatformSelectOption } from './scopeModel'
import { AddTargetScopeDialog, ChatTargetResolutionPreview, ScopeTargetFields, useExactChatTargetResolution } from './scopeFields'

export const LearningRuleItem = memo(function LearningRuleItem({
  definedPlatformOptions,
  index,
  item,
  onItemFieldChange,
  onRemoveItem,
  scopeKindOverride,
  usePlatformSelect,
}: {
  definedPlatformOptions: PlatformSelectOption[]
  index: number
  item: Record<string, unknown>
  onItemFieldChange: (index: number, fieldName: string, fieldValue: unknown) => void
  onRemoveItem: (index: number) => void
  scopeKindOverride?: LearningScopeKind
  usePlatformSelect: boolean
}) {
  const platformOptions = withCurrentPlatformOption(
    definedPlatformOptions,
    typeof item.platform === 'string' ? item.platform : ''
  )
  const ruleType = normalizeExpressionRuleType(item.type)
  const scopeKind = scopeKindOverride ?? resolveLearningScopeKind(item)
  const platform = normalizeSpecialTextValue(item.platform)
  const itemId = normalizeSpecialTextValue(item.item_id)
  const scopeLabel =
    scopeKindOverride === 'chat'
      ? `${platform || '留空'}:${itemId && itemId !== '*' ? itemId : '待填写聊天流'}`
      : learningScopeLabel(item)
  const platformValue = platform && platform !== '*' ? platform : (platformOptions[0]?.value ?? '')
  const chatTargetState = useExactChatTargetResolution(
    platformValue,
    itemId,
    ruleType,
    scopeKind === 'chat'
  )
  const updateScopeField = (fieldName: string, fieldValue: unknown) => {
    onItemFieldChange(index, fieldName, fieldValue)
  }

  return (
    <TableRow>
      <TableCell>
        <div className="flex min-w-0 flex-wrap items-center gap-1.5">
          <span className="truncate font-semibold">{scopeLabel}</span>
          {scopeKind === 'chat' && <ChatTargetResolutionPreview state={chatTargetState} />}
        </div>
      </TableCell>
      <TableCell>{ruleTypeLabel(ruleType)}</TableCell>
      <TableCell>
        {scopeKind === 'default' || scopeKind === 'global' ? (
          <span className="text-muted-foreground">全部平台</span>
        ) : (
          <ScopeTargetFields
            chatTargetState={chatTargetState}
            itemId={itemId}
            onItemIdChange={(value) => updateScopeField('item_id', value)}
            onPlatformChange={(value) => updateScopeField('platform', value)}
            platform={platform}
            platformFallback={platformOptions[0]?.value ?? ''}
            platformLabelVisibility="chat-only"
            platformOptions={platformOptions}
            scopeKind={scopeKind}
            suppressedScopes={['default', 'global']}
            usePlatformSelect={usePlatformSelect}
          />
        )}
      </TableCell>
      <TableCell>
        <Switch
          aria-label={`使用 ${scopeLabel}`}
          checked={Boolean(item.use)}
          onCheckedChange={(checked) => onItemFieldChange(index, 'use', checked)}
        />
      </TableCell>
      <TableCell>
        <Switch
          aria-label={`学习 ${scopeLabel}`}
          checked={Boolean(item.learn)}
          onCheckedChange={(checked) => onItemFieldChange(index, 'learn', checked)}
        />
      </TableCell>
      <TableCell className="text-right">
        <Button
          type="button"
          size="icon"
          variant="ghost"
          className="text-destructive hover:text-destructive h-7 w-7"
          aria-label={`删除学习规则 ${index + 1}`}
          title="删除"
          onClick={() => onRemoveItem(index)}
        >
          <Trash2 className="h-4 w-4" />
        </Button>
      </TableCell>
    </TableRow>
  )
})

export function LearningRuleEditor({
  emptyText,
  items,
  onAddItem,
  onItemFieldChange,
  onRemoveItem,
  usePlatformSelect = false,
}: LearningRuleEditorProps) {
  const [definedPlatformOptions, setDefinedPlatformOptions] = useState<PlatformSelectOption[]>([])
  const [showAddDialog, setShowAddDialog] = useState(false)
  const [scopeKindOverrides, setScopeKindOverrides] = useState<Record<number, LearningScopeKind>>(
    {}
  )

  useEffect(() => {
    if (!usePlatformSelect) {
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
        console.error('加载黑话学习配置平台列表失败:', error)
      })

    return () => {
      disposed = true
    }
  }, [usePlatformSelect])

  const onItemFieldChangeRef = useRef(onItemFieldChange)
  const removeRuleRef = useRef<(index: number) => void>(() => {})
  onItemFieldChangeRef.current = onItemFieldChange
  const emitItemFieldChange = useCallback(
    (index: number, fieldName: string, fieldValue: unknown) => {
      onItemFieldChangeRef.current(index, fieldName, fieldValue)
    },
    []
  )
  const emitRemoveRule = useCallback((index: number) => {
    removeRuleRef.current(index)
  }, [])
  const createLearningRule = (scopeKind: LearningScopeKind, ruleType: ExpressionRuleType) => {
    const baseRule = {
      type: ruleType,
      use: true,
      learn: true,
    }
    return {
      ...baseRule,
      ...buildLearningRulePatch(scopeKind, baseRule, definedPlatformOptions),
    }
  }

  const addRule = (scopeKind: LearningScopeKind, ruleType: ExpressionRuleType) => {
    if (scopeKind === 'chat') {
      setScopeKindOverrides((current) => ({ ...current, [items.length]: scopeKind }))
    }
    onAddItem(createLearningRule(scopeKind, ruleType))
    setShowAddDialog(false)
  }

  const removeRule = (index: number) => {
    setScopeKindOverrides((current) => {
      const next: Record<number, LearningScopeKind> = {}
      Object.entries(current).forEach(([key, value]) => {
        const numericKey = Number(key)
        if (numericKey < index) {
          next[numericKey] = value
        } else if (numericKey > index) {
          next[numericKey - 1] = value
        }
      })
      return next
    })
    onRemoveItem(index)
  }
  removeRuleRef.current = removeRule

  return (
    <div className="space-y-2">
      {items.length === 0 ? (
        <div className="bg-muted/30 text-muted-foreground rounded-md border border-dashed px-4 py-5 text-center text-sm">
          {emptyText}
        </div>
      ) : (
        <Table className="min-w-[40rem]">
          <TableHeader>
            <TableRow>
              <TableHead>范围</TableHead>
              <TableHead className="w-24">类型</TableHead>
              <TableHead className="w-[22rem]">平台</TableHead>
              <TableHead className="w-24">使用</TableHead>
              <TableHead className="w-24">学习</TableHead>
              <TableHead className="w-14">
                <span className="sr-only">操作</span>
              </TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {items.map((item, index) => (
              <LearningRuleItem
                key={index}
                index={index}
                item={item}
                definedPlatformOptions={definedPlatformOptions}
                onItemFieldChange={emitItemFieldChange}
                onRemoveItem={emitRemoveRule}
                scopeKindOverride={scopeKindOverrides[index]}
                usePlatformSelect={usePlatformSelect}
              />
            ))}
          </TableBody>
        </Table>
      )}

      <Button
        type="button"
        size="sm"
        variant="outline"
        className="h-8 w-full"
        onClick={() => setShowAddDialog(true)}
      >
        <Plus className="mr-1 h-4 w-4" />
        添加学习规则
      </Button>
      <AddTargetScopeDialog
        defaultScope="chat"
        description="选择规则作用范围和聊天类型。添加后范围与类型不可直接修改，需要删除后重新添加。"
        open={showAddDialog}
        onAdd={addRule}
        onOpenChange={setShowAddDialog}
        scopeOptions={LEARNING_RULE_SCOPE_OPTIONS}
        title="添加学习规则"
      />
    </div>
  )
}

export const ExpressionLearningListHook = createListItemEditorHook({
  addLabel: '添加学习规则',
  addButtonPlacement: 'none',
  infoText:
    '可以单独为每个聊天开启学习和使用；平台和聊天流 ID 都留空表示全局默认，只填平台表示平台默认；越具体的规则越优先，* 与留空等价。',
  emptyText: '尚未配置任何学习规则。',
  fallbackNestedSchema: LEARNING_ITEM_FALLBACK_SCHEMA,
  renderItems: ({ emptyText, items, onAddItem, onItemFieldChange, onRemoveItem }) => (
    <LearningRuleEditor
      emptyText={emptyText}
      items={items}
      onAddItem={onAddItem}
      onItemFieldChange={onItemFieldChange}
      onRemoveItem={onRemoveItem}
    />
  ),
  itemTitle: (item) => {
    return `${learningScopeLabel(item)} · ${ruleTypeLabel(item.type)} · ${learningFlagLabel(item)}`
  },
})

export const JargonLearningListHook = createListItemEditorHook({
  addLabel: '添加黑话学习规则',
  addButtonPlacement: 'none',
  infoText:
    '可以单独为每个聊天开启黑话学习和使用；平台和聊天流 ID 都留空表示全局默认，只填平台表示平台默认；越具体的规则越优先，* 与留空等价。平台下拉来自基础设置中已定义的平台。',
  emptyText: '尚未配置任何黑话学习规则。',
  fallbackNestedSchema: LEARNING_ITEM_FALLBACK_SCHEMA,
  renderItems: ({ emptyText, items, onAddItem, onItemFieldChange, onRemoveItem }) => (
    <LearningRuleEditor
      emptyText={emptyText}
      items={items}
      onAddItem={onAddItem}
      onItemFieldChange={onItemFieldChange}
      onRemoveItem={onRemoveItem}
      usePlatformSelect
    />
  ),
  itemTitle: (item) => {
    return `${learningScopeLabel(item)} · ${ruleTypeLabel(item.type)} · ${learningFlagLabel(item)}`
  },
})

export const FocusWhitelistHook = createListItemEditorHook({
  addLabel: '添加 Focus 白名单',
  infoText:
    '配置后只有命中的聊天流会进入 Focus；留空表示所有符合聊天类型开关的聊天都可进入 Focus。',
  emptyText: '尚未配置 Focus 白名单。',
  fallbackNestedSchema: LEARNING_ITEM_FALLBACK_SCHEMA,
  fieldRows: [['platform', 'item_id', 'type']],
  itemTitle: (item) => {
    return `${platformLabel(item)} · ${ruleTypeLabel(item.type)}`
  },
})
