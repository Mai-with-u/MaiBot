import { useQuery } from '@tanstack/react-query'
import { useMemo, useState } from 'react'

import { Badge } from '@/components/ui/badge'
import { Checkbox } from '@/components/ui/checkbox'
import { Input } from '@/components/ui/input'
import { backendApi } from '@/lib/http'

import { InspectorRow, InspectorSection } from './inspector-rows'

interface ScheduleItem {
  id: string
  text: string
  session_id: string
  session_name: string
  trigger_people: { name: string; user_id: string }[]
  kind: 'bot' | 'user'
  created_at: number
  due_at: number | null
  /** 面板单独发版，旧版主程序不返回重复字段 */
  repeat?: 'none' | 'daily' | 'weekly' | 'monthly' | 'yearly'
  /** 仅每周重复使用，1 是周一；为空时沿用首次时间所在的星期 */
  repeat_weekdays?: number[]
  /** 重复日程上一次成功触发的时间 */
  last_triggered_at?: number
  condition: string
  status: 'pending' | 'dispatching' | 'triggered' | 'failed' | 'completed' | 'cancelled'
  error?: string
}

const STATUS_LABELS: Record<ScheduleItem['status'], string> = {
  pending: '待处理',
  dispatching: '执行中',
  triggered: '已触发',
  failed: '执行失败',
  completed: '已完成',
  cancelled: '已取消',
}

const REPEAT_LABELS = {
  daily: '每天',
  weekly: '每周',
  monthly: '每月',
  yearly: '每年',
}

function formatDate(timestamp: number): string {
  return new Date(timestamp * 1000).toLocaleString()
}

/** 不重复的事项返回空字符串。 */
function formatRepeat({ repeat, repeat_weekdays: weekdays }: ScheduleItem): string {
  if (!repeat || repeat === 'none') return ''
  const days = (weekdays ?? []).map((day) => '一二三四五六日'[day - 1]).join('、')
  return ` · ${REPEAT_LABELS[repeat]}${days}重复`
}

/** 所有聊天流的事项快照，仅在展开时读取并定时刷新。 */
export function ScheduleInspectorView({ sessionId }: { sessionId: string | null }) {
  const [includeCompleted, setIncludeCompleted] = useState(false)
  const [query, setQuery] = useState('')
  const { data, error, isPending } = useQuery({
    queryKey: ['monitor', 'schedules', includeCompleted],
    queryFn: ({ signal }) =>
      backendApi.get<{ items: ScheduleItem[] }>('/api/webui/schedules', {
        query: { include_completed: includeCompleted },
        signal,
      }),
    enabled: () => document.visibilityState === 'visible',
    refetchInterval: 3000,
    refetchOnWindowFocus: 'always',
    gcTime: 0,
  })
  const items = data?.items

  const visibleItems = useMemo(() => {
    const normalized = query.trim().toLowerCase()
    return (items ?? [])
      .filter(
        (item) =>
          !normalized || `${item.text} ${item.session_name}`.toLowerCase().includes(normalized)
      )
      .sort((a, b) => {
        const archivedA = a.status === 'completed' || a.status === 'cancelled'
        const archivedB = b.status === 'completed' || b.status === 'cancelled'
        return (
          Number(archivedA) - Number(archivedB) ||
          (a.due_at ?? Infinity) - (b.due_at ?? Infinity) ||
          b.created_at - a.created_at
        )
      })
  }, [items, query])

  return (
    <>
      <div className="space-y-2 p-3">
        <Input
          controlSize="sm"
          placeholder="搜索事项或聊天名称"
          aria-label="搜索事项或聊天名称"
          value={query}
          onChange={(event) => setQuery(event.target.value)}
        />
        <label
          htmlFor="schedule-include-completed"
          className="flex w-fit cursor-pointer items-center gap-2 text-xs"
        >
          <Checkbox
            id="schedule-include-completed"
            checked={includeCompleted}
            onCheckedChange={(checked) => setIncludeCompleted(checked === true)}
          />
          显示已完成和已取消
        </label>
      </div>
      {error && (
        <InspectorRow className="text-destructive break-words">
          读取事项失败：{error.message}
        </InspectorRow>
      )}
      {isPending && <InspectorRow className="text-muted-foreground">正在读取…</InspectorRow>}
      {items && (
        <>
          {sessionId && (
            <ScheduleSection
              title="当前聊天事项"
              items={visibleItems.filter((item) => item.session_id === sessionId)}
              query={query}
            />
          )}
          <ScheduleSection title="所有事项" items={visibleItems} query={query} />
        </>
      )}
    </>
  )
}

function ScheduleSection({
  title,
  items,
  query,
}: {
  title: string
  items: ScheduleItem[]
  query: string
}) {
  return (
    <>
      <InspectorSection title={title} meta={`${items.length} 项`} />
      {items.length === 0 && (
        <InspectorRow className="text-muted-foreground">
          {query.trim() ? '没有匹配的事项' : '暂无事项'}
        </InspectorRow>
      )}
      {items.map((item) => (
        <InspectorRow key={item.id} className="flex-col !items-stretch gap-1.5">
          <div className="flex min-w-0 items-center gap-2">
            <span
              className="text-muted-foreground min-w-0 flex-1 truncate"
              title={item.session_name}
            >
              {item.session_name}
            </span>
            <Badge variant={item.status === 'failed' ? 'destructive' : 'outline'}>
              {STATUS_LABELS[item.status]}
            </Badge>
          </div>
          <p className="break-words whitespace-pre-wrap">{item.text}</p>
          {item.trigger_people.length > 0 && (
            <p className="text-muted-foreground break-words">
              发起人：
              {item.trigger_people.map(({ name, user_id }) => `${name}（${user_id}）`).join('、')}
            </p>
          )}
          <p className="text-muted-foreground">
            {item.kind === 'bot' ? '麦麦日程' : '用户待办'} ·{' '}
            {item.due_at === null ? '未设置时间' : formatDate(item.due_at)}
            {formatRepeat(item)}
          </p>
          {item.last_triggered_at !== undefined && (
            <p className="text-muted-foreground">上次触发：{formatDate(item.last_triggered_at)}</p>
          )}
          {item.condition && (
            <p className="text-muted-foreground break-words whitespace-pre-wrap">
              触发条件：{item.condition}
            </p>
          )}
          {item.error && (
            <p className="text-destructive break-words whitespace-pre-wrap">{item.error}</p>
          )}
        </InspectorRow>
      ))}
    </>
  )
}
