import { memo, useCallback, useMemo, useRef, useState } from 'react'
import { GripVertical, Pencil, Plus, Trash2 } from 'lucide-react'
import { TimeRangeTicks, TimeRangeTrack } from '@/components/ui/time-range-track'
import { formatTalkTimeRange, getTimelineSegments, parseTalkTimeRange, type TimelineRange } from '@/lib/time-range'
import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { SegmentedControl } from '@/components/ui/management'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { Slider } from '@/components/ui/slider'
import { Switch } from '@/components/ui/switch'
import { formatChatDisplayName } from '@/lib/chat-display'
import type { FieldHookComponent } from '@/lib/field-hooks'
import { createListItemEditorHook } from '../ListItemEditorHookFactory'

import { platformLabel, ruleTypeLabel, talkRuleGroupKey, talkRuleGroupLabel, talkRuleTargetValues, talkTargetScopeLabel } from './scopeModel'
import { useExactChatTargetResolution } from './scopeFields'

export interface TimelineSegment {
  left: number
  width: number
}

export interface TalkRuleTimelineItem {
  groupKey: string
  groupLabel: string
  itemId: string
  platform: string
  ruleType: string
  index: number
  rawTime: string
  scopeLabel: string
  title: string
  timeLabel: string
  value: number
  enabled: boolean
  invalidTime: boolean
  range: TimelineRange | null
  segments: TimelineSegment[]
}

export interface TalkRuleTimelineGroup {
  key: string
  label: string
  itemId: string
  platform: string
  ruleType: string
  scopeLabel: string
  hasFallback: boolean
  hasWildcard: boolean
  items: TalkRuleTimelineItem[]
}

export const fullDaySegment = (): TimelineSegment => ({ left: 0, width: 100 })

export const parseTalkTimeSegments = (
  time: string
): { invalid: boolean; label: string; segments: TimelineSegment[] } => {
  const normalizedTime = time.trim()
  if (!normalizedTime) {
    return { invalid: false, label: '兜底', segments: [fullDaySegment()] }
  }
  if (normalizedTime === '*') {
    return { invalid: false, label: '强制全天', segments: [fullDaySegment()] }
  }

  const range = parseTalkTimeRange(normalizedTime)
  if (!range) {
    return { invalid: true, label: '时间格式错误', segments: [fullDaySegment()] }
  }
  return { invalid: false, label: normalizedTime, segments: getTimelineSegments(range) }
}

export const normalizeTalkValue = (value: unknown) => {
  if (typeof value === 'number' && Number.isFinite(value)) {
    return Math.max(0, Math.min(1, value))
  }
  if (typeof value === 'string') {
    const parsedValue = Number(value)
    if (Number.isFinite(parsedValue)) {
      return Math.max(0, Math.min(1, parsedValue))
    }
  }
  return 0
}

export const talkValueColor = (value: number) => {
  if (value <= 0.25) return 'bg-sky-500'
  if (value <= 0.5) return 'bg-emerald-500'
  if (value <= 0.75) return 'bg-amber-500'
  return 'bg-rose-500'
}

export const buildTalkTimelineItems = (items: Record<string, unknown>[]): TalkRuleTimelineItem[] => {
  return items.map((item, index) => {
    const time = typeof item.time === 'string' ? item.time : ''
    const parsedTime = parseTalkTimeSegments(time)
    const range = time.trim() && time.trim() !== '*' ? parseTalkTimeRange(time) : null
    const value = normalizeTalkValue(item.value)
    const scopeLabel = talkTargetScopeLabel(item)
    const { platform, itemId, ruleType } = talkRuleTargetValues(item)
    return {
      groupKey: talkRuleGroupKey(item),
      groupLabel: talkRuleGroupLabel(item),
      itemId,
      platform,
      ruleType,
      index,
      rawTime: time.trim(),
      scopeLabel,
      title: `轨道 ${index + 1}`,
      timeLabel: parsedTime.label,
      value,
      enabled: item.enabled !== false,
      invalidTime: parsedTime.invalid,
      range,
      segments: parsedTime.segments,
    }
  })
}

export const groupTalkTimelineItems = (items: TalkRuleTimelineItem[]): TalkRuleTimelineGroup[] => {
  const groups: TalkRuleTimelineGroup[] = []
  const groupMap = new Map<string, TalkRuleTimelineGroup>()

  for (const item of items) {
    const existingGroup = groupMap.get(item.groupKey)
    if (existingGroup) {
      existingGroup.items.push(item)
      continue
    }

    const nextGroup: TalkRuleTimelineGroup = {
      key: item.groupKey,
      label: item.groupLabel,
      itemId: item.itemId,
      platform: item.platform,
      ruleType: item.ruleType,
      scopeLabel: item.scopeLabel,
      hasFallback: item.rawTime === '',
      hasWildcard: item.rawTime === '*',
      items: [item],
    }
    groups.push(nextGroup)
    groupMap.set(item.groupKey, nextGroup)
  }

  for (const group of groups) {
    group.hasFallback = group.items.some((item) => item.rawTime === '')
    group.hasWildcard = group.items.some((item) => item.rawTime === '*')
  }

  return groups.map((group) => ({
    ...group,
    items: [...group.items].sort((a, b) => {
      const priority = (item: TalkRuleTimelineItem) => {
        if (item.rawTime === '') return 3
        if (item.rawTime === '*') return 1
        return 2
      }
      const priorityDiff = priority(a) - priority(b)
      return priorityDiff || a.index - b.index
    }),
  }))
}

export const createTalkRuleForGroup = (
  group: Pick<TalkRuleTimelineGroup, 'itemId' | 'platform' | 'ruleType'>,
  time: string
) => ({
  platform: group.platform,
  item_id: group.itemId,
  rule_type: group.ruleType || 'group',
  time,
  value: 0.5,
})

export const normalizeTalkRuleItems = (
  items: Record<string, unknown>[],
  context?: { addedIndex?: number; changedIndex?: number; changedField?: string }
) => {
  if (context?.changedField === 'enabled') return items
  const preferredIndex = context?.changedIndex ?? context?.addedIndex
  const specialTimeOwner = new Map<string, number>()
  const duplicateIndexes = new Set<number>()

  items.forEach((item, index) => {
    const rawTime = typeof item.time === 'string' ? item.time.trim() : ''
    if (rawTime !== '' && rawTime !== '*') {
      return
    }

    const ownerKey = `${talkRuleGroupKey(item)}\u0000${rawTime}`
    const existingOwner = specialTimeOwner.get(ownerKey)
    if (existingOwner === undefined) {
      specialTimeOwner.set(ownerKey, index)
      return
    }

    if (index === preferredIndex) {
      duplicateIndexes.add(existingOwner)
      specialTimeOwner.set(ownerKey, index)
      return
    }

    duplicateIndexes.add(index)
  })

  if (duplicateIndexes.size === 0) {
    return items
  }

  return items.map((item, index) =>
    duplicateIndexes.has(index)
      ? {
          ...item,
          time: '00:00-23:59',
        }
      : item
  )
}

export const moveTalkRuleItem = (items: Record<string, unknown>[], fromIndex: number, toIndex: number) => {
  if (fromIndex === toIndex || fromIndex < 0 || toIndex < 0) {
    return items
  }
  if (fromIndex >= items.length || toIndex >= items.length) {
    return items
  }

  const nextItems = [...items]
  const [movedItem] = nextItems.splice(fromIndex, 1)
  nextItems.splice(toIndex, 0, movedItem)
  return nextItems
}

export const TALK_TRACK_GRID_CLASS =
  'grid grid-cols-[7.5rem_minmax(14rem,1fr)_8.5rem_auto] items-center gap-3'

export function TalkGroupTargetLabel({ group }: { group: TalkRuleTimelineGroup }) {
  const target = platformLabel({ platform: group.platform, item_id: group.itemId })
  const { session } = useExactChatTargetResolution(
    group.platform,
    group.itemId,
    'group',
    group.scopeLabel === '精确'
  )
  return (
    <span className="min-w-0 truncate text-sm font-semibold" title={target}>
      {session ? formatChatDisplayName(session.display_name, session.account_id) : target}
    </span>
  )
}

export function TalkEmptyState({ text }: { text: string }) {
  return (
    <div className="border-muted-foreground/25 text-muted-foreground rounded-md border border-dashed p-6 text-center text-sm">
      {text}
    </div>
  )
}

function talkTimelineSignature(item: TalkRuleTimelineItem): string {
  const range = item.range ? `${item.range.start}:${item.range.end}` : ''
  const segments = item.segments.map((segment) => `${segment.left}:${segment.width}`).join(',')
  return [
    item.index,
    item.groupKey,
    item.groupLabel,
    item.itemId,
    item.platform,
    item.ruleType,
    item.rawTime,
    item.scopeLabel,
    item.title,
    item.timeLabel,
    String(item.value),
    item.enabled ? '1' : '0',
    item.invalidTime ? '1' : '0',
    range,
    segments,
  ].join('\u0001')
}

function useStableTalkItems(items: Record<string, unknown>[]): TalkRuleTimelineItem[] {
  const cacheRef = useRef(new Map<string, TalkRuleTimelineItem>())
  return useMemo(() => {
    const built = buildTalkTimelineItems(items)
    const next = new Map<string, TalkRuleTimelineItem>()
    const stable = built.map((item) => {
      const key = talkTimelineSignature(item)
      const cached = cacheRef.current.get(key)
      const resolved = cached ?? item
      next.set(key, resolved)
      return resolved
    })
    cacheRef.current = next
    return stable
  }, [items])
}

const TalkTimelineTrackRow = memo(function TalkTimelineTrackRow({
  draggingTrackRef,
  groupLabel,
  item,
  onItemFieldChange,
  onRemoveItem,
  onReorder,
  trackIndex,
}: {
  draggingTrackRef: { current: { groupKey: string; index: number } | null }
  groupLabel: string
  item: TalkRuleTimelineItem
  onItemFieldChange: (index: number, fieldName: string, fieldValue: unknown) => void
  onRemoveItem: (index: number) => void
  onReorder: (item: TalkRuleTimelineItem) => void
  trackIndex: number
}) {
  return (
    <div
      className={`${TALK_TRACK_GRID_CLASS} min-h-9`}
      onDragOver={(event) => {
        if (item.range && draggingTrackRef.current?.groupKey === item.groupKey) {
          event.preventDefault()
        }
      }}
      onDrop={(event) => {
        event.preventDefault()
        onReorder(item)
      }}
    >
      <div className="flex min-w-0 items-center gap-1">
        <button
          type="button"
          draggable={Boolean(item.range)}
          disabled={!item.range}
          className="text-muted-foreground hover:text-foreground inline-flex h-6 w-4 shrink-0 items-center justify-center transition-colors disabled:cursor-default disabled:opacity-0"
          aria-label={`拖动${groupLabel}轨道 ${trackIndex + 1} 调整顺序`}
          onDragEnd={() => {
            draggingTrackRef.current = null
          }}
          onDragStart={(event) => {
            if (!item.range) {
              event.preventDefault()
              return
            }
            draggingTrackRef.current = {
              groupKey: item.groupKey,
              index: item.index,
            }
            event.dataTransfer.effectAllowed = 'move'
          }}
        >
          <GripVertical className="h-3.5 w-3.5" />
        </button>
        <span
          className={`truncate font-mono text-xs ${item.invalidTime ? 'text-destructive' : 'text-muted-foreground'}`}
          title={
            item.range && item.range.start > item.range.end
              ? `${item.timeLabel}（跨夜）`
              : item.timeLabel
          }
        >
          {item.timeLabel}
        </span>
      </div>
      <TimeRangeTrack
        range={item.range}
        segments={item.segments}
        disabled={item.invalidTime}
        label={`${groupLabel}轨道 ${trackIndex + 1} `}
        colorClassName={`${talkValueColor(item.value)} ${item.invalidTime || !item.enabled ? 'opacity-35' : 'opacity-85'}`}
        onChange={(next) => onItemFieldChange(item.index, 'time', formatTalkTimeRange(next))}
      />
      <Slider
        value={[item.value]}
        min={0}
        max={1}
        step={0.01}
        onValueChange={(values) => onItemFieldChange(item.index, 'value', values[0])}
        variant="value"
        valueFormat="fixed-2"
      />
      <div className="flex items-center gap-2">
        <Switch
          checked={item.enabled}
          aria-label={`启用${groupLabel}轨道 ${trackIndex + 1}`}
          onCheckedChange={(enabled) => onItemFieldChange(item.index, 'enabled', enabled)}
        />
        <Button
          type="button"
          size="icon"
          variant="ghost"
          className="text-destructive hover:text-destructive h-7 w-7"
          aria-label={`删除${groupLabel} 轨道 ${trackIndex + 1}`}
          onClick={() => onRemoveItem(item.index)}
        >
          <Trash2 className="h-3.5 w-3.5" />
        </Button>
      </div>
    </div>
  )
})

const TalkGroupedTrackRow = memo(function TalkGroupedTrackRow({
  groupLabel,
  hasFallback,
  hasWildcard,
  item,
  onItemFieldChange,
  onRemoveItem,
  trackIndex,
}: {
  groupLabel: string
  hasFallback: boolean
  hasWildcard: boolean
  item: TalkRuleTimelineItem
  onItemFieldChange: (index: number, fieldName: string, fieldValue: unknown) => void
  onRemoveItem: (index: number) => void
  trackIndex: number
}) {
  const isFallback = item.rawTime === ''
  const isWildcard = item.rawTime === '*'
  const canUseFallback = isFallback || !hasFallback
  const canUseWildcard = isWildcard || !hasWildcard

  return (
    <div className="grid gap-3 py-3 lg:grid-cols-[4rem_minmax(16rem,1fr)_14rem_2.5rem]">
      <div className="flex items-center gap-2 lg:flex-col lg:items-start">
        <span className="text-muted-foreground text-xs">轨道 {trackIndex + 1}</span>
        <Switch
          checked={item.enabled}
          aria-label={`启用${groupLabel}轨道 ${trackIndex + 1}`}
          onCheckedChange={(enabled) => onItemFieldChange(item.index, 'enabled', enabled)}
        />
      </div>
      <div className="space-y-2">
        <div className="grid grid-cols-3 gap-2">
          <Button
            type="button"
            size="sm"
            variant={isFallback ? 'default' : 'outline'}
            disabled={!canUseFallback}
            onClick={() => onItemFieldChange(item.index, 'time', '')}
          >
            兜底
          </Button>
          <Button
            type="button"
            size="sm"
            variant={!isFallback && !isWildcard ? 'default' : 'outline'}
            onClick={() =>
              onItemFieldChange(
                item.index,
                'time',
                !isFallback && !isWildcard ? item.rawTime : '00:00-23:59'
              )
            }
          >
            时间段
          </Button>
          <Button
            type="button"
            size="sm"
            variant={isWildcard ? 'default' : 'outline'}
            disabled={!canUseWildcard}
            title="时间为 *：全天强制使用该频率"
            onClick={() => onItemFieldChange(item.index, 'time', '*')}
          >
            全天
          </Button>
        </div>
        <Input
          value={!isFallback && !isWildcard ? item.rawTime : ''}
          disabled={isFallback || isWildcard}
          placeholder="HH:MM-HH:MM"
          onChange={(event) => onItemFieldChange(item.index, 'time', event.target.value)}
        />
      </div>
      <div className="space-y-2">
        <Label className="text-xs font-medium">查看频率</Label>
        <div className="flex items-center gap-2">
          <Slider
            value={[item.value]}
            min={0}
            max={1}
            step={0.01}
            onValueChange={(values) => onItemFieldChange(item.index, 'value', values[0])}
            variant="value"
            valueFormat="fixed-2"
          />
          <Input
            type="number"
            min={0}
            max={1}
            step={0.01}
            value={item.value}
            onChange={(event) => {
              const nextValue = Number(event.target.value)
              if (Number.isFinite(nextValue)) {
                onItemFieldChange(item.index, 'value', Math.max(0, Math.min(1, nextValue)))
              }
            }}
            className="h-8 w-20 text-right"
          />
        </div>
      </div>
      <div className="flex items-center justify-end">
        <Button
          type="button"
          size="icon"
          variant="ghost"
          className="text-destructive hover:text-destructive"
          aria-label={`删除${groupLabel}轨道 ${trackIndex + 1}`}
          onClick={() => onRemoveItem(item.index)}
        >
          <Trash2 className="h-4 w-4" />
        </Button>
      </div>
    </div>
  )
})

export function TalkValueTimelineOverview({
  emptyText,
  items,
  onAddItem,
  onItemFieldChange,
  onItemsChange,
  onRemoveItem,
}: {
  emptyText: string
  items: Record<string, unknown>[]
  onAddItem: (item?: Record<string, unknown>) => void
  onItemFieldChange: (index: number, fieldName: string, fieldValue: unknown) => void
  onItemsChange: (
    items: Record<string, unknown>[],
    context?: { addedIndex?: number; changedIndex?: number }
  ) => void
  onRemoveItem: (index: number) => void
}) {
  const itemsRef = useRef(items)
  const onItemsChangeRef = useRef(onItemsChange)
  const onItemFieldChangeRef = useRef(onItemFieldChange)
  const onRemoveItemRef = useRef(onRemoveItem)
  itemsRef.current = items
  onItemsChangeRef.current = onItemsChange
  onItemFieldChangeRef.current = onItemFieldChange
  onRemoveItemRef.current = onRemoveItem
  const timelineItems = useStableTalkItems(items)
  const timelineGroups = groupTalkTimelineItems(timelineItems)
  const draggingTrackRef = useRef<{ groupKey: string; index: number } | null>(null)
  const emitItemFieldChange = useCallback(
    (index: number, fieldName: string, fieldValue: unknown) => {
      onItemFieldChangeRef.current(index, fieldName, fieldValue)
    },
    []
  )
  const emitRemoveItem = useCallback((index: number) => {
    onRemoveItemRef.current(index)
  }, [])
  const reorderTrack = useCallback((targetItem: TalkRuleTimelineItem) => {
    const draggingTrack = draggingTrackRef.current
    if (!draggingTrack || draggingTrack.groupKey !== targetItem.groupKey) {
      return
    }
    if (draggingTrack.index === targetItem.index || !targetItem.range) {
      return
    }

    const nextItems = moveTalkRuleItem(itemsRef.current, draggingTrack.index, targetItem.index)
    onItemsChangeRef.current(nextItems, { changedIndex: targetItem.index })
    draggingTrackRef.current = null
  }, [])
  if (timelineItems.length === 0) return <TalkEmptyState text={emptyText} />

  // 只保留一层分组：聊天之间用分隔线隔开，轨道行直接排在聊天标题下面。
  return (
    <div className="overflow-x-auto">
      <div className="min-w-[600px]">
        <div className={`${TALK_TRACK_GRID_CLASS} text-muted-foreground pb-1.5 text-xs`}>
          <div>时段</div>
          <TimeRangeTicks />
          <div>频率</div>
          <div />
        </div>
        <div className="divide-y border-y">
          {timelineGroups.map((group) => (
            <section key={group.key} className="py-2.5" aria-label={group.label}>
              <div className="flex flex-wrap items-center gap-x-2 gap-y-1 pb-1">
                <TalkGroupTargetLabel group={group} />
                <span className="text-muted-foreground text-xs">{group.scopeLabel}</span>
                <div className="ml-auto flex gap-1">
                  <Button
                    type="button"
                    size="xs"
                    variant="ghost"
                    onClick={() => onAddItem(createTalkRuleForGroup(group, '00:00-23:59'))}
                  >
                    <Plus className="mr-1 h-3 w-3" />
                    时间段
                  </Button>
                  <Button
                    type="button"
                    size="xs"
                    variant="ghost"
                    disabled={group.hasFallback}
                    title="时间留空：该范围内没有时间段命中时使用"
                    onClick={() => onAddItem(createTalkRuleForGroup(group, ''))}
                  >
                    <Plus className="mr-1 h-3 w-3" />
                    兜底
                  </Button>
                  <Button
                    type="button"
                    size="xs"
                    variant="ghost"
                    disabled={group.hasWildcard}
                    title="时间为 *：全天强制使用该频率"
                    onClick={() => onAddItem(createTalkRuleForGroup(group, '*'))}
                  >
                    <Plus className="mr-1 h-3 w-3" />
                    全天
                  </Button>
                </div>
              </div>
              {group.items.map((item, trackIndex) => (
                <TalkTimelineTrackRow
                  key={item.index}
                  draggingTrackRef={draggingTrackRef}
                  groupLabel={group.label}
                  item={item}
                  onItemFieldChange={emitItemFieldChange}
                  onRemoveItem={emitRemoveItem}
                  onReorder={reorderTrack}
                  trackIndex={trackIndex}
                />
              ))}
            </section>
          ))}
        </div>
      </div>
    </div>
  )
}

export function TalkValueGroupedRuleEditor({
  emptyText,
  items,
  onItemFieldChange,
  onItemsChange,
  onRemoveItem,
}: {
  emptyText: string
  items: Record<string, unknown>[]
  onItemFieldChange: (index: number, fieldName: string, fieldValue: unknown) => void
  onItemsChange: (
    items: Record<string, unknown>[],
    context?: { addedIndex?: number; changedIndex?: number }
  ) => void
  onRemoveItem: (index: number) => void
}) {
  const onItemFieldChangeRef = useRef(onItemFieldChange)
  const onRemoveItemRef = useRef(onRemoveItem)
  onItemFieldChangeRef.current = onItemFieldChange
  onRemoveItemRef.current = onRemoveItem
  const emitItemFieldChange = useCallback(
    (index: number, fieldName: string, fieldValue: unknown) => {
      onItemFieldChangeRef.current(index, fieldName, fieldValue)
    },
    []
  )
  const emitRemoveItem = useCallback((index: number) => {
    onRemoveItemRef.current(index)
  }, [])
  const timelineItems = useStableTalkItems(items)
  const timelineGroups = groupTalkTimelineItems(timelineItems)
  if (timelineGroups.length === 0) {
    return <TalkEmptyState text={emptyText} />
  }

  const updateGroupField = (
    group: TalkRuleTimelineGroup,
    fieldName: 'item_id' | 'platform' | 'rule_type',
    fieldValue: string
  ) => {
    const groupIndexes = new Set(group.items.map((item) => item.index))
    const nextItems = items.map((item, index) => {
      if (!groupIndexes.has(index)) {
        return item
      }
      return {
        ...item,
        [fieldName]: fieldValue,
      }
    })
    onItemsChange(nextItems, { changedIndex: group.items[0]?.index })
  }

  return (
    <div className="divide-y border-y">
      {timelineGroups.map((group) => (
        <section key={group.items[0]?.index} className="space-y-3 py-4" aria-label={group.label}>
          <div className="flex flex-wrap items-baseline gap-x-2">
            <TalkGroupTargetLabel group={group} />
            <span className="text-muted-foreground inline-flex items-center gap-2 text-xs">
              <span>{group.scopeLabel}</span>
              <span className="tabular-nums">{group.items.length} 条轨道</span>
            </span>
          </div>

          <div className="grid gap-3 md:grid-cols-3">
            <div className="space-y-2">
              <Label className="text-xs font-medium">平台</Label>
              <Input
                value={group.platform}
                placeholder="平台名称，* 表示任意平台"
                onChange={(event) => updateGroupField(group, 'platform', event.target.value)}
              />
            </div>
            <div className="space-y-2">
              <Label className="text-xs font-medium">聊天流 ID</Label>
              <Input
                value={group.itemId}
                placeholder="群号，留空表示平台兜底"
                onChange={(event) => updateGroupField(group, 'item_id', event.target.value)}
              />
            </div>
            <div className="space-y-2">
              <Label className="text-xs font-medium">聊天类型</Label>
              <Select value="group" disabled>
                <SelectTrigger>
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="group">群聊</SelectItem>
                </SelectContent>
              </Select>
            </div>
          </div>

          <div className="divide-y divide-dashed">
            {group.items.map((item, trackIndex) => (
              <TalkGroupedTrackRow
                key={item.index}
                groupLabel={group.label}
                hasFallback={group.hasFallback}
                hasWildcard={group.hasWildcard}
                item={item}
                onItemFieldChange={emitItemFieldChange}
                onRemoveItem={emitRemoveItem}
                trackIndex={trackIndex}
              />
            ))}
          </div>
        </section>
      ))}
    </div>
  )
}

export type TalkValueEditorMode = 'grouped' | 'timeline'

export function TalkValueRuleEditor({
  emptyText,
  items,
  onAddItem,
  onItemFieldChange,
  onItemsChange,
  onRemoveItem,
}: {
  emptyText: string
  items: Record<string, unknown>[]
  onAddItem: (item?: Record<string, unknown>) => void
  onItemFieldChange: (index: number, fieldName: string, fieldValue: unknown) => void
  onItemsChange: (
    items: Record<string, unknown>[],
    context?: { addedIndex?: number; changedIndex?: number }
  ) => void
  onRemoveItem: (index: number) => void
}) {
  const [mode, setMode] = useState<TalkValueEditorMode>('timeline')
  const [addDialogOpen, setAddDialogOpen] = useState(false)
  const [draftPlatform, setDraftPlatform] = useState('')
  const [draftItemId, setDraftItemId] = useState('')
  const platform = draftPlatform.trim()
  const itemId = draftItemId.trim()
  const validTarget = Boolean((platform && platform !== '*') || (itemId && itemId !== '*'))
  const handleAddRule = () => {
    onAddItem({
      platform,
      item_id: itemId,
      rule_type: 'group',
      time: '00:00-23:59',
      value: 0.5,
    })
    setMode('grouped')
    setAddDialogOpen(false)
  }

  const groupCount = new Set(items.map(talkRuleGroupKey)).size

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
        <Button
          type="button"
          size="sm"
          variant="outline"
          onClick={() => {
            setDraftPlatform('')
            setDraftItemId('')
            setAddDialogOpen(true)
          }}
        >
          <Plus className="mr-1 h-4 w-4" />
          添加规则
        </Button>
        {items.length > 0 && (
          <span className="text-muted-foreground inline-flex items-center gap-2 text-xs">
            <span className="tabular-nums">{groupCount} 个聊天</span>
            <span className="tabular-nums">{items.length} 条轨道</span>
          </span>
        )}
        <SegmentedControl
          className="ml-auto"
          aria-label="编辑方式"
          value={mode}
          onValueChange={(value) => setMode(value as TalkValueEditorMode)}
          options={[
            { value: 'timeline', label: '时间轴' },
            { value: 'grouped', label: '逐项编辑' },
          ]}
        />
      </div>
      <Dialog open={addDialogOpen} onOpenChange={setAddDialogOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>添加查看频率规则</DialogTitle>
            <DialogDescription>
              至少指定平台或群聊 ID。留空表示默认范围，* 表示通配。
            </DialogDescription>
          </DialogHeader>
          <div className="grid gap-3 sm:grid-cols-2">
            <div className="space-y-2">
              <Label htmlFor="talk-rule-platform">平台</Label>
              <Input
                id="talk-rule-platform"
                placeholder="qq"
                value={draftPlatform}
                onChange={(event) => setDraftPlatform(event.target.value)}
              />
            </div>
            <div className="space-y-2">
              <Label htmlFor="talk-rule-item-id">群聊 ID</Label>
              <Input
                id="talk-rule-item-id"
                value={draftItemId}
                onChange={(event) => setDraftItemId(event.target.value)}
              />
            </div>
          </div>
          <DialogFooter>
            <Button type="button" variant="outline" onClick={() => setAddDialogOpen(false)}>
              取消
            </Button>
            <Button type="button" disabled={!validTarget} onClick={handleAddRule}>
              添加
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
      {mode === 'timeline' ? (
        <TalkValueTimelineOverview
          emptyText={emptyText}
          items={items}
          onAddItem={onAddItem}
          onItemFieldChange={onItemFieldChange}
          onItemsChange={onItemsChange}
          onRemoveItem={onRemoveItem}
        />
      ) : (
        <TalkValueGroupedRuleEditor
          emptyText={emptyText}
          items={items}
          onItemFieldChange={onItemFieldChange}
          onItemsChange={onItemsChange}
          onRemoveItem={onRemoveItem}
        />
      )}
    </div>
  )
}

export const GroupTalkValueRulesHook = createListItemEditorHook({
  addLabel: '添加查看频率规则',
  addButtonPlacement: 'none',
  helperText:
    '仅对群聊生效，须指定平台或群聊 ID。时间留空表示该范围内兜底，* 表示强制全天。没有规则命中时使用总体查看频率。',
  emptyText: '尚未配置任何规则，将使用总体查看频率。',
  collapseButtonDisplay: 'icon',
  fieldRows: [
    ['platform', 'item_id', 'rule_type'],
    ['time', 'value'],
  ],
  normalizeItems: normalizeTalkRuleItems,
  renderItems: ({
    emptyText,
    items,
    onAddItem,
    onItemFieldChange,
    onItemsChange,
    onRemoveItem,
  }) => (
    <TalkValueRuleEditor
      emptyText={emptyText}
      items={items}
      onAddItem={onAddItem}
      onItemFieldChange={onItemFieldChange}
      onItemsChange={onItemsChange}
      onRemoveItem={onRemoveItem}
    />
  ),
  itemTitle: (item) => {
    const rawTime = typeof item.time === 'string' ? item.time.trim() : ''
    const time = rawTime === '' ? '兜底' : rawTime === '*' ? '强制全天' : rawTime
    const value = typeof item.value === 'number' ? item.value.toFixed(2) : '—'
    return `${platformLabel(item)}（${ruleTypeLabel(item.rule_type)}）${time} 频率 ${value}`
  },
  renderItemTitle: (item) => {
    const rawTime = typeof item.time === 'string' ? item.time.trim() : ''
    const time = rawTime === '' ? '兜底' : rawTime === '*' ? '强制全天' : rawTime
    const value = typeof item.value === 'number' ? item.value.toFixed(2) : '—'
    return (
      <span className="flex flex-wrap items-center gap-x-2">
        <span>{platformLabel(item)}</span>
        <span className="text-muted-foreground font-normal">{ruleTypeLabel(item.rule_type)}</span>
        <span className="text-muted-foreground font-mono text-xs font-normal">{time}</span>
        <span className="text-muted-foreground font-normal tabular-nums">频率 {value}</span>
      </span>
    )
  },
})

export interface TalkRuleGroup {
  name: string
  rules: Record<string, unknown>[]
}

export interface TalkRuleGroupsConfig {
  active_group: string
  groups: TalkRuleGroup[]
}

export const ChatTalkRuleGroupsHook: FieldHookComponent = (props) => {
  const [nameEditor, setNameEditor] = useState<'create' | 'rename' | null>(null)
  const [name, setName] = useState('')
  const config = props.value as Partial<TalkRuleGroupsConfig> | undefined
  const defaultName = props.nestedSchema?.fields.find((field) => field.name === 'active_group')
    ?.default as string
  const activeName = config?.active_group ?? defaultName
  const groups = config?.groups ?? [{ name: defaultName, rules: [] }]
  const activeGroup = groups.find((group) => group.name === activeName)
  if (!activeGroup)
    return (
      <p role="alert" className="text-destructive text-sm">
        找不到启用的查看频率规则组。
      </p>
    )

  const rules = activeGroup.rules ?? []
  const privateRules = rules.filter((rule) => rule.rule_type === 'private')
  const nextName = name.trim()
  const duplicateName = groups.some(
    (group) => group.name === nextName && (nameEditor === 'create' || group !== activeGroup)
  )
  const saveName = () => {
    if (!nextName || duplicateName) return
    const nextGroup = { name: nextName, rules }
    props.onChange?.({
      active_group: nextName,
      groups:
        nameEditor === 'create'
          ? [...groups, nextGroup]
          : groups.map((group) => (group === activeGroup ? nextGroup : group)),
    })
    setNameEditor(null)
  }

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-2">
        <Label htmlFor="talk-rule-group">当前规则组</Label>
        <Select
          value={activeName}
          onValueChange={(active_group) => {
            setNameEditor(null)
            props.onChange?.({ active_group, groups })
          }}
        >
          <SelectTrigger id="talk-rule-group" className="max-w-64 min-w-32 flex-1">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            {groups.map((group) => (
              <SelectItem key={group.name} value={group.name}>
                {group.name}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <Button
          type="button"
          size="sm"
          variant="outline"
          onClick={() => {
            setName('')
            setNameEditor('create')
          }}
        >
          <Plus className="mr-1 h-4 w-4" /> 新建组
        </Button>
        <Button
          type="button"
          size="sm"
          variant="outline"
          onClick={() => {
            setName(activeName)
            setNameEditor('rename')
          }}
        >
          <Pencil className="mr-1 h-4 w-4" /> 重命名
        </Button>
      </div>
      {nameEditor && (
        <div className="space-y-2 rounded-md border p-3">
          <Label htmlFor="talk-rule-group-name">
            {nameEditor === 'create' ? '新规则组名称' : '规则组名称'}
          </Label>
          <div className="flex flex-wrap gap-2">
            <Input
              id="talk-rule-group-name"
              className="min-w-32 flex-1"
              value={name}
              onChange={(event) => setName(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === 'Enter') {
                  event.preventDefault()
                  saveName()
                }
              }}
            />
            <Button
              type="button"
              size="sm"
              disabled={!nextName || duplicateName}
              onClick={saveName}
            >
              保存
            </Button>
            <Button type="button" size="sm" variant="ghost" onClick={() => setNameEditor(null)}>
              取消
            </Button>
          </div>
          {duplicateName && (
            <p role="alert" className="text-destructive text-sm">
              该规则组名称已存在。
            </p>
          )}
          {nameEditor === 'create' && (
            <p className="text-muted-foreground text-xs">新组复制当前规则，保存后切换到新组。</p>
          )}
        </div>
      )}
      <GroupTalkValueRulesHook
        key={activeName}
        {...props}
        nestedSchema={props.nestedSchema?.nested?.groups?.nested?.rules}
        value={rules.filter((rule) => rule.rule_type !== 'private')}
        onChange={(value) => {
          // 旧私聊频率规则不再展示或生效，编辑群聊时仍保留原配置。
          const nextRules = [...privateRules, ...(value as Record<string, unknown>[])]
          props.onChange?.({
            active_group: activeName,
            groups: groups.map((group) =>
              group === activeGroup ? { ...group, rules: nextRules } : group
            ),
          })
        }}
      />
    </div>
  )
}
