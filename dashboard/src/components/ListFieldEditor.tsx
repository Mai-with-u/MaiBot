/**
 * ListFieldEditor - 动态数组字段编辑器
 *
 * 支持功能：
 * - 字符串数组 (string[])
 * - 数字数组 (number[])
 * - 对象数组 (object[]) - 根据 item_fields 定义渲染
 * - 拖拽排序
 * - 动态增删项
 */

import { useCallback, useMemo, useState, type ReactNode } from 'react'
import {
  DndContext,
  closestCenter,
  KeyboardSensor,
  PointerSensor,
  useSensor,
  useSensors,
  type DragEndEvent,
} from '@dnd-kit/core'
import {
  arrayMove,
  SortableContext,
  sortableKeyboardCoordinates,
  useSortable,
  verticalListSortingStrategy,
} from '@dnd-kit/sortable'
import { CSS } from '@dnd-kit/utilities'
import { Button } from '@/components/ui/button'
import { DraftNumberInput } from '@/components/ui/draft-number-input'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Card } from '@/components/ui/card'
import { MultiSelect } from '@/components/ui/multi-select'
import { Switch } from '@/components/ui/switch'
import { Textarea } from '@/components/ui/textarea'
import { Slider } from '@/components/ui/slider'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { GripVertical, Plus, Trash2, AlertCircle, X } from 'lucide-react'
import {
  FieldHintPopover,
  RichHintContent,
  resolveFieldHintDisplay,
} from '@/components/ui/field-hint-popover'
import type { FieldHintDisplay, ItemFieldDefinition } from '@/lib/plugin-api/types'
import { cn } from '@/lib/utils'

// ============ 类型定义 ============

export type { FieldHintDisplay, ItemFieldDefinition }

export interface ListFieldEditorProps {
  /** 当前值 */
  value: unknown[] | unknown
  /** 值变化回调 */
  onChange: (value: unknown[]) => void
  /** 数组元素类型: "string" | "integer" | "number" | "object" */
  itemType?: string
  /** 当 itemType="object" 时的字段定义 */
  itemFields?: Record<string, ItemFieldDefinition>
  /** 最小元素数量 */
  minItems?: number
  /** 最大元素数量 */
  maxItems?: number
  /** 是否禁用 */
  disabled?: boolean
  /** 新项的占位符文字 */
  placeholder?: string
  /** 列表为空时的提示文字 */
  emptyText?: string
  /** 在文本项输入框后展示补充信息，不修改列表保存值 */
  renderItemSuffix?: (value: unknown, index: number) => ReactNode
}

// ============ 可排序项组件 ============

interface SortableItemProps {
  id: string
  index: number
  itemType: string
  itemFields?: Record<string, ItemFieldDefinition>
  value: unknown
  onChange: (value: unknown) => void
  onRemove: () => void
  disabled?: boolean
  canRemove: boolean
  placeholder?: string
  renderItemSuffix?: (value: unknown, index: number) => ReactNode
}

function SortableItem({
  id,
  index,
  itemType,
  itemFields,
  value,
  onChange,
  onRemove,
  disabled,
  canRemove,
  placeholder,
  renderItemSuffix,
}: SortableItemProps) {
  const { attributes, listeners, setNodeRef, transform, transition, isDragging } = useSortable({
    id,
    disabled,
  })

  const style = {
    transform: CSS.Transform.toString(transform),
    transition,
  }

  return (
    <div
      ref={setNodeRef}
      style={style}
      className={cn(
        'group flex items-start',
        renderItemSuffix && itemType === 'string' ? 'gap-1' : 'gap-2',
        isDragging && 'z-50 opacity-50'
      )}
    >
      {/* 拖拽手柄 */}
      <button
        type="button"
        className={cn(
          'flex-shrink-0 cursor-grab active:cursor-grabbing',
          renderItemSuffix && itemType === 'string' ? 'px-0.5 py-2' : 'p-2',
          'text-muted-foreground hover:text-foreground transition-colors',
          'opacity-0 group-hover:opacity-100 focus:opacity-100',
          disabled && 'cursor-not-allowed opacity-30'
        )}
        {...attributes}
        {...listeners}
      >
        <GripVertical className="h-4 w-4" />
      </button>

      {/* 内容区域 */}
      <div
        className={cn(
          'min-w-0 flex-1',
          renderItemSuffix && itemType === 'string' && 'flex items-center gap-2'
        )}
      >
        {itemType === 'object' && itemFields ? (
          <ObjectItemEditor
            value={value as Record<string, unknown>}
            onChange={onChange}
            fields={itemFields}
            disabled={disabled}
          />
        ) : itemType === 'number' || itemType === 'integer' ? (
          <DraftNumberInput
            value={value}
            defaultValue={0}
            integer={itemType === 'integer'}
            onValueChange={onChange}
            placeholder={placeholder ?? `第 ${index + 1} 项`}
            disabled={disabled}
            className="font-mono"
          />
        ) : (
          <Input
            type="text"
            value={(value as string) ?? ''}
            onChange={(e) => onChange(e.target.value)}
            placeholder={placeholder ?? `第 ${index + 1} 项`}
            disabled={disabled}
            className={renderItemSuffix ? 'w-24 min-w-0 flex-1 sm:max-w-40' : undefined}
          />
        )}
        {itemType === 'string' && renderItemSuffix?.(value, index)}
      </div>

      {/* 删除按钮 */}
      <Button
        type="button"
        variant="ghost"
        size="icon"
        onClick={onRemove}
        disabled={disabled || !canRemove}
        className={cn(
          'text-muted-foreground hover:text-destructive flex-shrink-0',
          'opacity-0 transition-opacity group-hover:opacity-100 focus:opacity-100'
        )}
      >
        <Trash2 className="h-4 w-4" />
      </Button>
    </div>
  )
}

// ============ 紧凑的标签列表（对象项里的字符串数组） ============

interface ChipListInputProps {
  value: string[]
  onChange: (value: string[]) => void
  placeholder?: string
  disabled?: boolean
}

/** 字符串数组的紧凑编辑：已有项显示为标签，输入后回车或逗号添加；没有项时只占一行。 */
function ChipListInput({ value, onChange, placeholder, disabled }: ChipListInputProps) {
  const [draft, setDraft] = useState('')

  const commit = () => {
    const next = draft.trim()
    if (!next) return
    if (!value.includes(next)) onChange([...value, next])
    setDraft('')
  }

  return (
    <div
      className={cn(
        'bg-background flex min-h-8 flex-wrap items-center gap-1.5 rounded-md border px-2 py-1',
        disabled && 'opacity-60'
      )}
    >
      {value.map((item, index) => (
        <span
          key={`${item}-${index}`}
          className="bg-muted inline-flex max-w-full items-center gap-1 rounded px-1.5 py-0.5 font-mono text-xs"
        >
          <span className="truncate">{item}</span>
          <button
            type="button"
            aria-label={`移除 ${item}`}
            disabled={disabled}
            className="text-muted-foreground hover:text-destructive"
            onClick={() => onChange(value.filter((_, itemIndex) => itemIndex !== index))}
          >
            <X className="h-3 w-3" />
          </button>
        </span>
      ))}
      <input
        value={draft}
        disabled={disabled}
        placeholder={value.length === 0 ? (placeholder ?? '输入后回车添加') : '继续添加'}
        className="placeholder:text-muted-foreground min-w-24 flex-1 bg-transparent text-sm outline-none"
        onChange={(event) => setDraft(event.target.value)}
        onBlur={commit}
        onKeyDown={(event) => {
          if (event.key === 'Enter' || event.key === ',') {
            event.preventDefault()
            commit()
          } else if (event.key === 'Backspace' && !draft && value.length > 0) {
            onChange(value.slice(0, -1))
          }
        }}
      />
    </div>
  )
}

// ============ 对象项编辑器 ============

interface ObjectItemEditorProps {
  value: Record<string, unknown>
  onChange: (value: Record<string, unknown>) => void
  fields: Record<string, ItemFieldDefinition>
  disabled?: boolean
}

interface ItemFieldHintMeta {
  hint?: string
  hintDisplay?: FieldHintDisplay
  copyText?: string
  copyLabel?: string
}

function ItemFieldLabel({
  label,
  hint,
  hintDisplay,
  copyText,
  copyLabel,
}: { label: string } & ItemFieldHintMeta) {
  const mode = resolveFieldHintDisplay({ hint, hintDisplay, copyText, context: 'item' })
  const hasPopoverContent = Boolean(hint?.trim() || copyText?.trim())

  if (mode === 'popover' && hasPopoverContent) {
    return (
      <div className="inline-flex min-w-0 items-center gap-1.5">
        <Label className="leading-snug [overflow-wrap:anywhere]">{label}</Label>
        <FieldHintPopover label={label} hint={hint} copyText={copyText} copyLabel={copyLabel} />
      </div>
    )
  }

  return <Label className="leading-snug [overflow-wrap:anywhere]">{label}</Label>
}

function ItemFieldHint({ hint, hintDisplay, copyText, copyLabel }: ItemFieldHintMeta) {
  if (resolveFieldHintDisplay({ hint, hintDisplay, copyText, context: 'item' }) !== 'inline') {
    return null
  }
  return (
    <RichHintContent hint={hint} copyText={copyText} copyLabel={copyLabel} variant="inline" />
  )
}

function ObjectItemEditor({ value, onChange, fields, disabled }: ObjectItemEditorProps) {
  const handleFieldChange = useCallback(
    (fieldName: string, fieldValue: unknown) => {
      onChange({
        ...value,
        [fieldName]: fieldValue,
      })
    },
    [value, onChange]
  )

  const renderField = (fieldName: string, fieldDef: ItemFieldDefinition) => {
    const fieldValue = value?.[fieldName]
    const fieldLabel = fieldDef.label ?? fieldName
    const hintMeta: ItemFieldHintMeta = {
      hint: fieldDef.hint,
      hintDisplay: fieldDef.hint_display,
      copyText: fieldDef.copy_text,
      copyLabel: fieldDef.copy_label,
    }
    const isNumericField = fieldDef.type === 'number' || fieldDef.type === 'integer'

    // boolean / switch
    if (fieldDef.type === 'boolean' || fieldDef.type === 'switch') {
      return (
        <div className="flex items-start justify-between gap-3 py-1">
          <div className="min-w-0 space-y-1">
            <ItemFieldLabel label={fieldLabel} {...hintMeta} />
            <ItemFieldHint {...hintMeta} />
          </div>
          <Switch
            className="shrink-0"
            checked={Boolean(fieldValue ?? fieldDef.default)}
            onCheckedChange={(checked) => handleFieldChange(fieldName, checked)}
            disabled={disabled}
          />
        </div>
      )
    }

    // slider (number / integer with min/max)
    if (
      fieldDef.type === 'slider' ||
      (isNumericField && fieldDef.min != null && fieldDef.max != null)
    ) {
      const numValue = (fieldValue as number) ?? (fieldDef.default as number) ?? fieldDef.min ?? 0
      return (
        <div className="space-y-1.5">
          <div className="flex items-start justify-between gap-2">
            <ItemFieldLabel label={fieldLabel} {...hintMeta} />
            <span className="text-muted-foreground shrink-0 text-xs">{numValue}</span>
          </div>
          <Slider
            value={[numValue]}
            onValueChange={(v) => handleFieldChange(fieldName, v[0])}
            min={fieldDef.min ?? 0}
            max={fieldDef.max ?? 100}
            step={fieldDef.step ?? 1}
            disabled={disabled}
            className="py-1"
          />
          <ItemFieldHint {...hintMeta} />
        </div>
      )
    }

    // select
    if (fieldDef.type === 'select' && fieldDef.choices) {
      const selectedValues = Array.isArray(fieldValue)
        ? fieldValue.map((item) => String(item))
        : Array.isArray(fieldDef.default)
          ? fieldDef.default.map((item) => String(item))
          : []

      return (
        <div className="space-y-1.5">
          <ItemFieldLabel label={fieldLabel} {...hintMeta} />
          {fieldDef.multiple ? (
            <MultiSelect
              options={fieldDef.choices.map((choice) => ({
                label: String(choice),
                value: String(choice),
              }))}
              selected={selectedValues}
              onChange={(nextValue) => handleFieldChange(fieldName, nextValue)}
              placeholder={fieldDef.placeholder ?? '请选择'}
              compact
              disabled={disabled}
            />
          ) : (
            <Select
              value={String(fieldValue ?? fieldDef.default ?? '')}
              onValueChange={(v) => handleFieldChange(fieldName, v)}
              disabled={disabled}
            >
              <SelectTrigger className="h-8 text-sm">
                <SelectValue placeholder={fieldDef.placeholder ?? '请选择'} />
              </SelectTrigger>
              <SelectContent>
                {fieldDef.choices.map((choice) => (
                  <SelectItem key={String(choice)} value={String(choice)}>
                    {String(choice)}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          )}
          <ItemFieldHint {...hintMeta} />
        </div>
      )
    }

    // number / integer
    if (isNumericField) {
      return (
        <div className="space-y-1.5">
          <ItemFieldLabel label={fieldLabel} {...hintMeta} />
          <DraftNumberInput
            value={fieldValue}
            defaultValue={fieldDef.default}
            integer={fieldDef.type === 'integer'}
            onValueChange={(nextValue) => handleFieldChange(fieldName, nextValue)}
            min={fieldDef.min}
            max={fieldDef.max}
            step={fieldDef.step ?? 1}
            placeholder={fieldDef.placeholder}
            disabled={disabled}
            className="h-8 text-sm"
          />
          <ItemFieldHint {...hintMeta} />
        </div>
      )
    }

    // array
    if (fieldDef.type === 'array') {
      const selectedValues = Array.isArray(fieldValue)
        ? fieldValue
        : Array.isArray(fieldDef.default)
          ? fieldDef.default
          : []
      const itemType = fieldDef.item_type ?? 'string'

      return (
        <div className="space-y-1.5">
          <ItemFieldLabel label={fieldLabel} {...hintMeta} />
          {itemType === 'string' ? (
            <ChipListInput
              value={selectedValues.map(String)}
              onChange={(nextValue) => handleFieldChange(fieldName, nextValue)}
              placeholder={fieldDef.placeholder}
              disabled={disabled}
            />
          ) : (
            <ListFieldEditor
              value={selectedValues}
              onChange={(nextValue) => handleFieldChange(fieldName, nextValue)}
              itemType={itemType}
              itemFields={fieldDef.item_fields}
              minItems={fieldDef.min_items}
              maxItems={fieldDef.max_items}
              disabled={disabled}
              placeholder={fieldDef.placeholder}
            />
          )}
          <ItemFieldHint {...hintMeta} />
        </div>
      )
    }

    // string (default)：内容随长度自动增高，长文本不会被截断
    const textValue = (fieldValue as string) ?? (fieldDef.default as string) ?? ''
    return (
      <div className="space-y-1.5">
        <ItemFieldLabel label={fieldLabel} {...hintMeta} />
        <Textarea
          value={textValue}
          onChange={(e) => handleFieldChange(fieldName, e.target.value)}
          placeholder={fieldDef.placeholder}
          disabled={disabled}
          rows={Math.min(
            8,
            Math.max(1, Math.ceil(textValue.length / 56), textValue.split('\n').length)
          )}
          className="min-h-8 resize-y py-1.5 text-sm leading-6"
        />
        <ItemFieldHint {...hintMeta} />
      </div>
    )
  }

  // 短字段两列并排，长文本（字符串）独占一行
  const isFullRow = (fieldDef: ItemFieldDefinition) =>
    !['array', 'boolean', 'switch', 'integer', 'number', 'slider', 'select'].includes(fieldDef.type)

  return (
    <Card className="bg-muted/30 grid gap-x-4 gap-y-3 p-3 sm:grid-cols-2">
      {Object.entries(fields).map(([fieldName, fieldDef]) => (
        <div key={fieldName} className={cn('min-w-0', isFullRow(fieldDef) && 'sm:col-span-2')}>
          {renderField(fieldName, fieldDef)}
        </div>
      ))}
    </Card>
  )
}

// ============ 主组件 ============

export function ListFieldEditor({
  value,
  onChange,
  itemType = 'string',
  itemFields,
  minItems,
  maxItems,
  disabled,
  placeholder,
  emptyText = '暂无数据，点击下方按钮添加',
  renderItemSuffix,
}: ListFieldEditorProps) {
  // 确保 value 是数组
  const items: unknown[] = useMemo(() => {
    if (Array.isArray(value)) return value
    if (typeof value === 'string' && value.trim()) {
      // 尝试解析逗号分隔的字符串
      return value.split(',').map((s: string) => s.trim())
    }
    return []
  }, [value])

  // 为每个项生成稳定的 ID
  const [itemIds] = useState(() => new Map<number, string>())
  const getItemId = useCallback(
    (index: number) => {
      if (!itemIds.has(index)) {
        itemIds.set(index, `item-${Date.now()}-${index}-${Math.random().toString(36).slice(2)}`)
      }
      return itemIds.get(index)!
    },
    [itemIds]
  )

  // 同步 itemIds
  const sortableIds = useMemo(() => {
    // 清理多余的 ID
    const newIds: string[] = []
    for (let i = 0; i < items.length; i++) {
      newIds.push(getItemId(i))
    }
    return newIds
    // 同长度排序也会改变每个位置对应的数据项，需要重新读取已重排的 ID 映射。
  }, [items, getItemId])

  // DnD 传感器配置
  const sensors = useSensors(
    useSensor(PointerSensor, {
      activationConstraint: {
        distance: 8,
      },
    }),
    useSensor(KeyboardSensor, {
      coordinateGetter: sortableKeyboardCoordinates,
    })
  )

  // 拖拽结束处理
  const handleDragEnd = useCallback(
    (event: DragEndEvent) => {
      const { active, over } = event
      if (over && active.id !== over.id) {
        const oldIndex = sortableIds.indexOf(active.id as string)
        const newIndex = sortableIds.indexOf(over.id as string)
        if (oldIndex === -1 || newIndex === -1) return

        const newItems = arrayMove(items, oldIndex, newIndex)
        // key 必须跟随被拖拽的数据项移动，避免 React 按旧位置复用输入框等子组件状态。
        arrayMove(sortableIds, oldIndex, newIndex).forEach((id, index) => {
          itemIds.set(index, id)
        })
        onChange(newItems)
      }
    },
    [items, sortableIds, itemIds, onChange]
  )

  // 添加新项
  const handleAddItem = useCallback(() => {
    if (maxItems != null && items.length >= maxItems) return

    let newItem: unknown
    if (itemType === 'object' && itemFields) {
      // 创建包含默认值的对象
      newItem = Object.fromEntries(Object.entries(itemFields).map(([k, v]) => [k, v.default ?? '']))
    } else if (itemType === 'number' || itemType === 'integer') {
      newItem = 0
    } else {
      newItem = ''
    }

    onChange([...items, newItem])
  }, [items, maxItems, itemType, itemFields, onChange])

  // 修改项
  const handleItemChange = useCallback(
    (index: number, newValue: unknown) => {
      const newItems = [...items]
      newItems[index] = newValue
      onChange(newItems)
    },
    [items, onChange]
  )

  // 删除项
  const handleRemoveItem = useCallback(
    (index: number) => {
      if (minItems != null && items.length <= minItems) return
      const newItems = items.filter((_: unknown, i: number) => i !== index)
      // 删除后后续数据项会前移，对应的 key 也要前移。
      sortableIds
        .filter((_: string, i: number) => i !== index)
        .forEach((id, nextIndex) => {
          itemIds.set(nextIndex, id)
        })
      // 前移后 Map 中仍会残留旧的最后一项索引，需要按新长度删除尾部 ID。
      itemIds.delete(newItems.length)
      onChange(newItems)
    },
    [items, minItems, sortableIds, itemIds, onChange]
  )

  const canAdd = maxItems == null || items.length < maxItems
  const canRemove = minItems == null || items.length > minItems

  return (
    <div className="space-y-2">
      {/* 列表项 */}
      {items.length === 0 ? (
        <div className="text-muted-foreground flex items-center justify-center gap-2 rounded-md border border-dashed py-4 text-sm">
          <AlertCircle className="h-4 w-4" />
          <span>{emptyText}</span>
        </div>
      ) : (
        <DndContext sensors={sensors} collisionDetection={closestCenter} onDragEnd={handleDragEnd}>
          <SortableContext items={sortableIds} strategy={verticalListSortingStrategy}>
            <div className="space-y-2">
              {items.map((item: unknown, index: number) => (
                <SortableItem
                  key={sortableIds[index]}
                  id={sortableIds[index]}
                  index={index}
                  itemType={itemType}
                  itemFields={itemFields}
                  value={item}
                  onChange={(newValue) => handleItemChange(index, newValue)}
                  onRemove={() => handleRemoveItem(index)}
                  disabled={disabled}
                  canRemove={canRemove}
                  placeholder={placeholder}
                  renderItemSuffix={renderItemSuffix}
                />
              ))}
            </div>
          </SortableContext>
        </DndContext>
      )}

      {/* 添加按钮 */}
      <Button
        type="button"
        variant="outline"
        size="sm"
        onClick={handleAddItem}
        disabled={disabled || !canAdd}
        className="w-full"
      >
        <Plus className="mr-1 h-4 w-4" />
        添加项目
        {maxItems !== undefined && (
          <span className="text-muted-foreground ml-2 text-xs">
            ({items.length}/{maxItems})
          </span>
        )}
      </Button>

      {/* 限制提示 */}
      {(minItems != null || maxItems != null) && (minItems !== null || maxItems !== null) && (
        <p className="text-muted-foreground text-center text-xs">
          {minItems != null && maxItems != null
            ? `允许 ${minItems} - ${maxItems} 项`
            : minItems != null
              ? `至少 ${minItems} 项`
              : `最多 ${maxItems} 项`}
        </p>
      )}
    </div>
  )
}

export default ListFieldEditor
