import { ChevronDown, Plus, Trash2 } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover'
import { Textarea } from '@/components/ui/textarea'
import { fieldTitleClassName } from '@/components/dynamic-form/fieldStyle'
import type { FieldHookComponent } from '@/lib/field-hooks'
import { createJsonFieldHook } from '../JsonFieldHookFactory'
import { createListItemEditorHook } from '../ListItemEditorHookFactory'

import { platformLabel, ruleTypeLabel } from './scopeModel'

export interface StringListHookOptions {
  addLabel: string
  borderless?: boolean
  emptyText: string
  label: string
  multiline?: boolean
  placeholder?: string
}

export function createStringListHook(options: StringListHookOptions): FieldHookComponent {
  return ({ onChange, schema, value }) => {
    const items = Array.isArray(value) ? value.map((item) => String(item ?? '')) : []

    const updateItems = (nextItems: string[]) => {
      onChange?.(nextItems)
    }

    const addItem = () => {
      updateItems([...items, ''])
    }

    const removeItem = (itemIndex: number) => {
      updateItems(items.filter((_, index) => index !== itemIndex))
    }

    const updateItem = (itemIndex: number, nextValue: string) => {
      updateItems(items.map((item, index) => (index === itemIndex ? nextValue : item)))
    }

    const InputComponent = options.multiline ? Textarea : Input

    return (
      <div className="space-y-3">
        <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
          <Label className={fieldTitleClassName(schema, 'text-[15px] leading-6')}>
            {options.label}
          </Label>
          <Button type="button" size="sm" variant="outline" onClick={addItem}>
            <Plus className="mr-2 h-4 w-4" />
            {options.addLabel}
          </Button>
        </div>

        {items.length === 0 ? (
          <div className="bg-muted/30 text-muted-foreground rounded-md border border-dashed px-4 py-5 text-center text-sm">
            {options.emptyText}
          </div>
        ) : (
          <div className="space-y-2">
            {items.map((item, itemIndex) => (
              <div
                key={itemIndex}
                className={`grid grid-cols-[minmax(0,1fr)_2.5rem] items-start gap-2${options.borderless ? '' : 'bg-muted/20 rounded-md border p-3'}`}
              >
                <InputComponent
                  value={item}
                  aria-label={`${options.label} ${itemIndex + 1}`}
                  placeholder={options.placeholder}
                  onChange={(event) => updateItem(itemIndex, event.target.value)}
                  {...(options.multiline ? { rows: 2 } : {})}
                />
                <div className="flex items-start justify-end">
                  <Button
                    type="button"
                    size="icon"
                    variant="ghost"
                    aria-label={`删除${options.label} ${itemIndex + 1}`}
                    onClick={() => removeItem(itemIndex)}
                  >
                    <Trash2 className="h-4 w-4" />
                  </Button>
                </div>
              </div>
            ))}
          </div>
        )}
      </div>
    )
  }
}

export const AliasNamesEditor = createStringListHook({
  addLabel: '添加别名',
  borderless: true,
  emptyText: '暂无别名。',
  label: '别名',
  placeholder: '小麦',
})

export const AliasNamesHook: FieldHookComponent = (props) => {
  const aliasCount = Array.isArray(props.value) ? props.value.length : 0

  return (
    <div className="space-y-1.5">
      <Label className={fieldTitleClassName(props.schema, 'block text-[15px] leading-6')}>
        别名
      </Label>
      <Popover>
        <PopoverTrigger asChild>
          <Button type="button" variant="outline" className="flex w-full items-center gap-2">
            {aliasCount > 0 ? `${aliasCount} 个别名` : '添加别名'}
            <ChevronDown className="h-4 w-4 shrink-0" />
          </Button>
        </PopoverTrigger>
        <PopoverContent
          align="end"
          className="max-h-[min(24rem,var(--radix-popover-content-available-height))] w-96 max-w-[calc(100vw-2rem)] overflow-y-auto"
          aria-label="别名列表"
        >
          <AliasNamesEditor {...props} />
        </PopoverContent>
      </Popover>
    </div>
  )
}

export const MultipleReplyStyleHook = createStringListHook({
  addLabel: '添加表达风格',
  borderless: true,
  emptyText: '暂无备用表达风格。',
  label: '备用表达风格',
  multiline: true,
  placeholder: '输入一种备用表达风格',
})

export const PrivateReplyPauseRulesHook = createListItemEditorHook({
  addLabel: '添加私聊暂停规则',
  helperText:
    '填写具体平台和用户 ID。开启开关暂停该私聊，关闭开关允许回复；删除规则后跟随全局私聊设置。也可直接在聊天流设置中切换。',
  emptyText: '所有私聊都跟随全局暂停开关。',
  fieldRows: [['platform', 'item_id', 'paused']],
  itemTitle: (item) =>
    `${String(item.platform || '平台')} · ${String(item.item_id || '用户')} · ${item.paused ? '暂停回复' : '正常回复'}`,
})

export const ChatPromptsHook = createListItemEditorHook({
  addLabel: '添加额外 Prompt',
  helperText:
    '为指定平台和聊天流添加额外提示。platform、item_id 和 prompt 同时留空时表示空条目；填写任意一项后这三项都需要填写。',
  emptyText: '尚未配置任何聊天额外 Prompt。',
  addButtonPlacement: 'top',
  fieldRows: [['platform', 'item_id', 'rule_type']],
  fieldSchemaOverrides: {
    item_id: {
      'x-input-width': '6.5rem',
      'x-layout': 'inline-right',
    },
    platform: {
      'x-input-width': '5.5rem',
      'x-layout': 'inline-right',
    },
    prompt: {
      'x-textarea-min-height': 38,
      'x-textarea-rows': 1,
    },
    rule_type: {
      'x-input-width': '5.5rem',
      'x-layout': 'inline-right',
    },
  },
  itemTitle: (item) => {
    return `${platformLabel(item)} · ${ruleTypeLabel(item.rule_type)}`
  },
})

export const HiddenFieldHook: FieldHookComponent = () => null

export const MCPRootItemsHook = createJsonFieldHook({
  emptyValue: [],
  helperText: 'MCP Roots 条目为对象数组，使用 JSON 编辑。',
  placeholder:
    '[\n  {\n    "enabled": true,\n    "uri": "file:///Users/example/project",\n    "name": "project-root"\n  }\n]',
})

export const MCPServersHook = createJsonFieldHook({
  emptyValue: [],
  helperText: 'MCP 服务器配置结构较复杂，使用 JSON 编辑。',
  placeholder:
    '[\n  {\n    "name": "example-server",\n    "enabled": true,\n    "transport": "stdio",\n    "command": "uvx",\n    "args": ["example-server"],\n    "env": {},\n    "url": "",\n    "headers": {},\n    "http_timeout_seconds": 30.0,\n    "read_timeout_seconds": 300.0,\n    "authorization": {\n      "mode": "none",\n      "bearer_token": ""\n    }\n  }\n]',
})
