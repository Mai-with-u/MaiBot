import {
  BrainCircuit,
  Check,
  ChevronRight,
  Circle,
  CircleAlert,
  Clock3,
  ListChecks,
  Loader2,
  Lock,
  MessageSquare,
  Pause,
  PenLine,
  Play,
  RotateCcw,
  Send,
  ShieldOff,
  Square,
  Wrench,
} from 'lucide-react'
import {
  type Dispatch,
  type KeyboardEvent,
  memo,
  type SetStateAction,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react'
import { useTranslation } from 'react-i18next'

import { MarkdownRenderer } from '@/components/markdown-renderer'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { StatusLight, type LightStatus } from '@/components/ui/status-light'
import { PageFrame } from '@/components/ui/surface'
import {
  type AgentApi,
  type AgentEvent,
  type AgentPendingPermission,
  type AgentPermissionDecision,
  type AgentPermissionPolicy,
  type AgentPlanEntry,
  type AgentSessionSummary,
  type AgentTaskSummary,
} from '@/lib/agent-api'
import { cn } from '@/lib/utils'

import { AgentPermissionCards } from './AgentPermissionCards'
import { AgentSessionControls } from './AgentSessionControls'

const ALL_SCOPES = '__all__'
const SHARED_SCOPE = '__shared__'
const DIRECT_SCOPE = '__direct__'

function itemText(item: AgentEvent['items'][number]) {
  return [
    ...(item.summary_parts ?? []),
    ...(item.text_parts ?? []),
    ...(item.parts ?? []).filter((part) => part.type === 'text').map((part) => part.text),
  ]
    .filter(Boolean)
    .join('\n')
}

const eventTimeMsCache = new WeakMap<AgentEvent, number>()
const formattedTimeCache = new Map<string, string>()

function getEventTimeMs(event: AgentEvent): number {
  const cached = eventTimeMsCache.get(event)
  if (cached !== undefined) return cached
  const parsed = Date.parse(event.time)
  const timeMs = Number.isNaN(parsed) ? 0 : parsed
  eventTimeMsCache.set(event, timeMs)
  return timeMs
}

function formatEventTime(time: string): string {
  const cached = formattedTimeCache.get(time)
  if (cached !== undefined) return cached
  const formatted = new Date(time).toLocaleString()
  if (formattedTimeCache.size >= 4096) {
    formattedTimeCache.clear()
  }
  formattedTimeCache.set(time, formatted)
  return formatted
}

function areValuesEqual(a: unknown, b: unknown): boolean {
  if (Object.is(a, b)) return true
  if (typeof a !== typeof b || a === null || b === null) return false
  if (Array.isArray(a) || Array.isArray(b)) {
    if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false
    for (let i = 0; i < a.length; i++) {
      if (!areValuesEqual(a[i], b[i])) return false
    }
    return true
  }
  if (typeof a === 'object') {
    const objA = a as Record<string, unknown>
    const objB = b as Record<string, unknown>
    const keysA = Object.keys(objA)
    const keysB = Object.keys(objB)
    if (keysA.length !== keysB.length) return false
    for (const key of keysA) {
      if (
        !Object.prototype.hasOwnProperty.call(objB, key) ||
        !areValuesEqual(objA[key], objB[key])
      ) {
        return false
      }
    }
    return true
  }
  return false
}

function canMergeTextEvents(previous: AgentEvent | undefined, event: AgentEvent): boolean {
  const item = event.items[0]
  const previousItem = previous?.items[0]
  // ACP 的连续文本事件是流式增量，直接拼接；用户输入、工具、会话切换和消息类型切换都会分段。
  return Boolean(
    event.kind === 'step' &&
      event.items.length === 1 &&
      (item.item_type === 'ReasoningItem' || item.item_type === 'AssistantMessageItem') &&
      (item.parts ?? []).every((part) => part.type === 'text') &&
      previous?.kind === 'step' &&
      previous.items.length === 1 &&
      previous.scope_key === event.scope_key &&
      previousItem?.item_type === item.item_type &&
      previousItem.logical_turn_id === item.logical_turn_id &&
      (previousItem.parts ?? []).every((part) => part.type === 'text')
  )
}

function appendMergedTextEvent(merged: AgentEvent[], event: AgentEvent): void {
  const previous = merged[merged.length - 1]
  if (canMergeTextEvents(previous, event)) {
    const previousItem = previous.items[0]
    const item = event.items[0]
    merged[merged.length - 1] = {
      ...previous,
      items: [
        {
          ...previousItem,
          summary_parts: [],
          parts: [],
          text_parts: [itemText(previousItem) + itemText(item)],
        },
      ],
    }
  } else {
    merged.push(event)
  }
}

function mergeTextEvents(events: AgentEvent[]): AgentEvent[] {
  const merged: AgentEvent[] = []
  for (const event of events) {
    appendMergedTextEvent(merged, event)
  }
  return merged
}

interface CommittedEventState {
  raw: AgentEvent[]
  merged: AgentEvent[]
  ids: Set<string>
  lastTimeMs: number
}

const EMPTY_COMMITTED_STATE: CommittedEventState = {
  raw: [],
  merged: [],
  ids: new Set(),
  lastTimeMs: -Infinity,
}

function buildCommittedState(rawEvents: AgentEvent[]): CommittedEventState {
  const raw = rawEvents.length > 2000 ? rawEvents.slice(-2000) : rawEvents
  if (raw.length === 0) return EMPTY_COMMITTED_STATE
  const byId = new Map<string, AgentEvent>()
  for (const event of raw) {
    getEventTimeMs(event)
    formatEventTime(event.time)
    byId.set(event.id, event)
  }
  const sorted = [...byId.values()].sort((a, b) => getEventTimeMs(a) - getEventTimeMs(b))
  return {
    raw,
    merged: mergeTextEvents(sorted),
    ids: new Set(byId.keys()),
    lastTimeMs: sorted.length ? getEventTimeMs(sorted[sorted.length - 1]) : -Infinity,
  }
}

function appendCommittedState(
  prev: CommittedEventState,
  incoming: AgentEvent[]
): CommittedEventState {
  if (incoming.length === 0) return prev
  let canAppendIncrementally = prev.raw.length + incoming.length <= 2000
  const seenIncoming = new Set<string>()
  let cursorTimeMs = prev.lastTimeMs

  for (const event of incoming) {
    const timeMs = getEventTimeMs(event)
    formatEventTime(event.time)
    if (
      !canAppendIncrementally ||
      prev.ids.has(event.id) ||
      seenIncoming.has(event.id) ||
      timeMs < cursorTimeMs
    ) {
      canAppendIncrementally = false
    } else {
      seenIncoming.add(event.id)
      cursorTimeMs = timeMs
    }
  }

  if (!canAppendIncrementally) {
    return buildCommittedState([...prev.raw, ...incoming])
  }

  const nextIds = new Set(prev.ids)
  const nextMerged = prev.merged.slice()
  for (const event of incoming) {
    nextIds.add(event.id)
    appendMergedTextEvent(nextMerged, event)
  }
  return {
    raw: [...prev.raw, ...incoming],
    merged: nextMerged,
    ids: nextIds,
    lastTimeMs: cursorTimeMs,
  }
}

function formatElapsed(seconds: number | null): string {
  if (seconds === null || Number.isNaN(seconds)) return ''
  const total = Math.round(seconds)
  if (total < 60) return `${total}s`
  const mins = Math.floor(total / 60)
  const rem = total % 60
  return `${mins}m${rem}s`
}

const VALID_PERMISSION_POLICIES = new Set<AgentPermissionPolicy>([
  'approval_required',
  'auto_accept_edits',
  'full_access',
])

function permissionPolicyMeta(policy: AgentPermissionPolicy, t: (key: string) => string) {
  if (policy === 'approval_required') {
    return {
      Icon: Lock,
      label: t('chat.agent.policyApprovalRequired'),
      description: t('chat.agent.policyApprovalRequiredDesc'),
    }
  }
  if (policy === 'auto_accept_edits') {
    return {
      Icon: PenLine,
      label: t('chat.agent.policyAutoAcceptEdits'),
      description: t('chat.agent.policyAutoAcceptEditsDesc'),
    }
  }
  return {
    Icon: ShieldOff,
    label: t('chat.agent.policyFullAccess'),
    description: t('chat.agent.policyFullAccessDesc'),
  }
}

function resolveScopeLabel(
  scopeKey: string,
  chatName: string | undefined,
  t: (key: string) => string
): string {
  if (chatName) return chatName
  if (scopeKey === ALL_SCOPES) return t('chat.agent.allSessions')
  if (scopeKey === SHARED_SCOPE) return t('chat.agent.sharedSession')
  if (scopeKey === DIRECT_SCOPE || !scopeKey) return t('chat.agent.directSession')
  return t('chat.agent.unknownChat')
}

function PlanStepList({ entries }: { entries: AgentPlanEntry[] }) {
  return (
    <ol className="space-y-1.5 text-xs">
      {entries.map((entry, index) => (
        <li key={`${index}-${entry.content}`} className="flex items-start gap-2">
          {entry.status === 'completed' ? (
            <Check
              aria-hidden="true"
              className="mt-0.5 size-3.5 shrink-0 text-emerald-600 dark:text-emerald-400"
            />
          ) : entry.status === 'in_progress' ? (
            <Loader2
              aria-hidden="true"
              className="text-primary mt-0.5 size-3.5 shrink-0 animate-spin"
            />
          ) : (
            <Circle aria-hidden="true" className="text-muted-foreground/60 mt-0.5 size-3.5 shrink-0" />
          )}
          <span
            className={cn(
              'min-w-0 flex-1 break-words',
              entry.status === 'completed' && 'text-muted-foreground line-through'
            )}
          >
            {entry.content}
          </span>
        </li>
      ))}
    </ol>
  )
}

const HistoryItem = memo(function HistoryItem({
  item,
}: {
  item: AgentEvent['items'][number]
}) {
  const { t } = useTranslation()
  if (item.display_kind === 'plan' && item.plan_entries?.length) {
    const completed = item.plan_entries.filter((entry) => entry.status === 'completed').length
    return (
      <details open className="group bg-muted/20 rounded-lg border text-sm">
        <summary className="flex cursor-pointer list-none items-center gap-2 px-3 py-2">
          <ListChecks aria-hidden="true" className="text-muted-foreground size-3.5 shrink-0" />
          <span className="min-w-0 flex-1 text-xs font-medium">{t('chat.agent.planTitle')}</span>
          <span className="text-muted-foreground text-xs tabular-nums">
            {completed}/{item.plan_entries.length}
          </span>
          <ChevronRight
            aria-hidden="true"
            className="text-muted-foreground size-3.5 transition-transform group-open:rotate-90"
          />
        </summary>
        <div className="border-t px-3 py-2">
          <PlanStepList entries={item.plan_entries} />
        </div>
      </details>
    )
  }
  if (
    item.tool_call ||
    item.item_type === 'FunctionCallOutputItem' ||
    item.display_kind === 'tool_result'
  ) {
    const failed = item.success === false
    return (
      <details
        className={cn(
          'group bg-muted/20 rounded-lg border text-sm',
          failed && 'border-destructive/30 bg-destructive/5'
        )}
      >
        <summary className="flex cursor-pointer list-none items-center gap-2 px-3 py-2">
          {item.tool_call ? (
            <Wrench aria-hidden="true" className="text-muted-foreground size-3.5" />
          ) : failed ? (
            <CircleAlert aria-hidden="true" className="text-destructive size-3.5" />
          ) : (
            <Check aria-hidden="true" className="text-muted-foreground size-3.5" />
          )}
          <span className="min-w-0 flex-1 truncate font-mono text-xs">
            {item.tool_call?.func_name ?? item.tool_name}
          </span>
          <span className="text-muted-foreground text-xs">
            {t(
              item.tool_call
                ? 'chat.agent.toolCall'
                : failed
                  ? 'chat.agent.failed'
                  : 'chat.agent.toolResult'
            )}
          </span>
          <ChevronRight
            aria-hidden="true"
            className="text-muted-foreground size-3.5 transition-transform group-open:rotate-90"
          />
        </summary>
        <pre className="max-h-80 overflow-auto border-t px-3 py-2 text-xs leading-relaxed break-words whitespace-pre-wrap">
          {item.tool_call ? JSON.stringify(item.tool_call.args, null, 2) : item.output}
        </pre>
      </details>
    )
  }
  const text = itemText(item)
  if (!text) return null
  if (item.item_type === 'ReasoningItem') {
    // 思考默认折叠，只露出一行预览；展开后完整显示，避免长推理把回复挤到屏幕外。
    const preview = text.split('\n').find((line) => line.trim()) ?? ''
    return (
      <details data-agent-thought="true" className="group bg-muted/20 rounded-lg border text-sm">
        <summary className="text-muted-foreground flex cursor-pointer list-none items-center gap-2 px-3 py-2">
          <ChevronRight
            aria-hidden="true"
            className="size-3.5 shrink-0 transition-transform group-open:rotate-90"
          />
          <BrainCircuit aria-hidden="true" className="size-3.5 shrink-0" />
          <span className="shrink-0 text-xs font-medium">{t('chat.agent.thought')}</span>
          <span className="min-w-0 flex-1 truncate text-xs group-open:hidden">{preview}</span>
        </summary>
        <p className="text-muted-foreground border-t px-3 py-2 font-mono text-xs leading-6 break-words whitespace-pre-wrap">
          {text}
        </p>
      </details>
    )
  }
  if (item.item_type === 'AssistantMessageItem') {
    return (
      <MarkdownRenderer
        content={text}
        untrusted
        className="text-sm leading-7 break-words [&>*:first-child]:mt-0 [&>*:last-child]:mb-0 [&_h1]:text-lg [&_h2]:text-base [&_h3]:text-sm [&_h4]:text-sm"
      />
    )
  }
  return <div className="text-sm leading-7 break-words whitespace-pre-wrap">{text}</div>
})

function stateLight(state: string, failed: boolean): LightStatus {
  if (failed) return 'error'
  if (state === 'thinking' || state === 'tool') return 'mixed'
  if (state === 'paused') return 'off'
  return state === 'idle' ? 'off' : 'on'
}

function AgentHistory({
  api,
  sessions,
  onSessionsChange,
  onUpdateSessions,
  effectiveScope,
  onSelectScope,
  onResetScope,
  sessionScope,
  onSessionScopeChange,
}: {
  api: AgentApi
  sessions: AgentSessionSummary[]
  onSessionsChange: (sessions: AgentSessionSummary[]) => void
  onUpdateSessions: Dispatch<SetStateAction<AgentSessionSummary[]>>
  effectiveScope: string
  onSelectScope: (scopeKey: string) => void
  onResetScope: (scopeKey: string) => void
  sessionScope: 'per_chat' | 'shared'
  onSessionScopeChange: (scope: 'per_chat' | 'shared') => void
}) {
  const { t } = useTranslation()
  const [committed, setCommitted] = useState<CommittedEventState>(EMPTY_COMMITTED_STATE)
  const [queued, setQueued] = useState<AgentEvent[]>([])
  const [activeTasks, setActiveTasks] = useState<AgentTaskSummary[]>([])
  const [queuedTasks, setQueuedTasks] = useState<AgentTaskSummary[]>([])
  const [pendingPermissions, setPendingPermissions] = useState<AgentPendingPermission[]>([])
  const [legacySharedSessionPresent, setLegacySharedSessionPresent] = useState(false)
  const [legacyNoticeDismissed, setLegacyNoticeDismissed] = useState(false)
  const [permissionPolicy, setPermissionPolicy] = useState<AgentPermissionPolicy | null>(null)
  const [maxConcurrent, setMaxConcurrent] = useState(1)
  const [activeTurnsCount, setActiveTurnsCount] = useState(0)
  const [error, setError] = useState('')
  const [actionNotice, setActionNotice] = useState('')
  const [state, setState] = useState('idle')
  const [pending, setPending] = useState(false)
  const [actionBusy, setActionBusy] = useState(false)
  const [busyPermissionIds, setBusyPermissionIds] = useState<ReadonlySet<string>>(() => new Set())
  const [permissionErrors, setPermissionErrors] = useState<Record<string, string>>({})
  const scroll = useRef<HTMLDivElement>(null)
  const follow = useRef(true)
  const tabRefs = useRef<Record<string, HTMLButtonElement | null>>({})

  useEffect(() => {
    if (follow.current && scroll.current) scroll.current.scrollTop = scroll.current.scrollHeight
  }, [committed, queued, pending, effectiveScope])

  useEffect(() => {
    const abort = new AbortController()
    let after = 0
    let generation = ''
    let timer: ReturnType<typeof setTimeout> | undefined
    let inFlight = false

    const clearTimer = () => {
      if (timer !== undefined) {
        clearTimeout(timer)
        timer = undefined
      }
    }

    const scheduleNext = () => {
      clearTimer()
      if (!abort.signal.aborted && !document.hidden) {
        timer = setTimeout(() => void tick(), 1000)
      }
    }

    const tick = async () => {
      if (abort.signal.aborted || document.hidden || inFlight) return
      inFlight = true
      clearTimer()
      try {
        const result = await api.events(after, abort.signal, generation || undefined)
        if (!abort.signal.aborted) {
          if (typeof result.history_generation === 'string' && result.history_generation) {
            generation = result.history_generation
          }
          if (result.history_reset) {
            setCommitted((current) =>
              areValuesEqual(current.raw, result.events)
                ? current
                : buildCommittedState(result.events)
            )
            after =
              typeof result.history_next_index === 'number'
                ? result.history_next_index
                : result.events.length
                  ? result.events[result.events.length - 1].index + 1
                  : 0
          } else if (result.events.length) {
            setCommitted((current) => appendCommittedState(current, result.events))
            after = result.events[result.events.length - 1].index + 1
          } else if (
            typeof result.history_next_index === 'number' &&
            result.history_next_index > after
          ) {
            after = result.history_next_index
          }
          setQueued((current) => (areValuesEqual(current, result.queued) ? current : result.queued))
          setState(result.state)
          setPending(result.pending)
          setError(result.error)
          if (result.sessions) onSessionsChange(result.sessions)
          if (result.active_tasks) {
            const nextActiveTasks = result.active_tasks
            setActiveTasks((current) =>
              areValuesEqual(current, nextActiveTasks) ? current : nextActiveTasks
            )
          }
          if (result.queued_tasks) {
            const nextQueuedTasks = result.queued_tasks
            setQueuedTasks((current) =>
              areValuesEqual(current, nextQueuedTasks) ? current : nextQueuedTasks
            )
          }
          if (result.pending_permissions) {
            const nextPendingPermissions = result.pending_permissions
            setPendingPermissions((current) =>
              areValuesEqual(current, nextPendingPermissions) ? current : nextPendingPermissions
            )
            const activeIds = new Set(nextPendingPermissions.map((item) => item.request_id))
            setPermissionErrors((current) => {
              const keys = Object.keys(current)
              if (keys.every((id) => activeIds.has(id))) return current
              const next: Record<string, string> = {}
              for (const id of keys) {
                if (activeIds.has(id)) next[id] = current[id]
              }
              return next
            })
          }
          if (result.session_scope) {
            onSessionScopeChange(result.session_scope)
          }
          if (typeof result.legacy_shared_session_present === 'boolean') {
            setLegacySharedSessionPresent(result.legacy_shared_session_present)
          }
          if (
            result.permission_policy &&
            VALID_PERMISSION_POLICIES.has(result.permission_policy)
          ) {
            setPermissionPolicy(result.permission_policy)
          }
          if (typeof result.max_concurrent_turns === 'number') {
            setMaxConcurrent(result.max_concurrent_turns)
          }
          if (typeof result.active_turns_count === 'number') {
            setActiveTurnsCount(result.active_turns_count)
          }
        }
      } catch (cause) {
        if (!abort.signal.aborted) setError(String(cause))
      } finally {
        inFlight = false
        scheduleNext()
      }
    }

    const handleVisibilityChange = () => {
      if (document.hidden) {
        clearTimer()
      } else if (!abort.signal.aborted && !inFlight) {
        void tick()
      }
    }

    document.addEventListener('visibilitychange', handleVisibilityChange)
    if (!document.hidden) {
      void tick()
    }
    return () => {
      abort.abort()
      clearTimer()
      document.removeEventListener('visibilitychange', handleVisibilityChange)
    }
  }, [api, onSessionsChange, onSessionScopeChange])

  const sessionMap = useMemo(() => {
    const map = new Map<string, AgentSessionSummary>()
    for (const session of sessions) {
      map.set(session.scope_key, session)
    }
    return map
  }, [sessions])

  const tabs = useMemo(() => {
    const list: Array<{
      scopeKey: string
      label: string
      state: string
      queuedCount: number
    }> = [
      {
        scopeKey: ALL_SCOPES,
        label: t('chat.agent.allSessions'),
        state: activeTurnsCount > 0 ? state : 'idle',
        queuedCount: queuedTasks.length,
      },
    ]
    for (const session of sessions) {
      list.push({
        scopeKey: session.scope_key,
        label: resolveScopeLabel(session.scope_key, session.chat_name, t),
        state: session.state,
        queuedCount: session.queued_count,
      })
    }
    return list
  }, [sessions, activeTurnsCount, state, queuedTasks.length, t])

  const selectedSession = effectiveScope === ALL_SCOPES ? null : (sessionMap.get(effectiveScope) ?? null)

  const handleTabKeyDown = (event: KeyboardEvent<HTMLButtonElement>, currentIndex: number) => {
    let nextIndex = -1
    if (event.key === 'ArrowRight') nextIndex = (currentIndex + 1) % tabs.length
    else if (event.key === 'ArrowLeft') nextIndex = (currentIndex - 1 + tabs.length) % tabs.length
    else if (event.key === 'Home') nextIndex = 0
    else if (event.key === 'End') nextIndex = tabs.length - 1
    if (nextIndex < 0) return
    event.preventDefault()
    const nextTab = tabs[nextIndex]
    onSelectScope(nextTab.scopeKey)
    const button = tabRefs.current[nextTab.scopeKey]
    button?.focus()
    button?.scrollIntoView({ block: 'nearest', inline: 'nearest' })
  }

  const combinedEvents = useMemo(() => {
    if (queued.length === 0) return committed.merged
    // 同一条消息可能同时出现在队列和历史中，以历史记录为准。
    const unmergedQueued = queued.filter((event) => !committed.ids.has(event.id))
    if (unmergedQueued.length === 0) return committed.merged

    let monotonicAfterCommitted = true
    let cursorTimeMs = committed.lastTimeMs
    for (const event of unmergedQueued) {
      const timeMs = getEventTimeMs(event)
      if (timeMs < cursorTimeMs) {
        monotonicAfterCommitted = false
        break
      }
      cursorTimeMs = timeMs
    }

    if (monotonicAfterCommitted) {
      const nextMerged = committed.merged.slice()
      for (const event of unmergedQueued) {
        appendMergedTextEvent(nextMerged, event)
      }
      return nextMerged
    }

    const byId = new Map<string, AgentEvent>()
    for (const event of unmergedQueued) byId.set(event.id, event)
    for (const event of committed.raw) byId.set(event.id, event)
    return mergeTextEvents(
      [...byId.values()].sort((a, b) => getEventTimeMs(a) - getEventTimeMs(b))
    )
  }, [committed, queued])

  const visible = useMemo(() => {
    if (effectiveScope === ALL_SCOPES) return combinedEvents
    return combinedEvents.filter((event) => {
      if (event.scope_key) return event.scope_key === effectiveScope
      if (event.chat_id) return event.chat_id === effectiveScope
      return effectiveScope === DIRECT_SCOPE || effectiveScope === SHARED_SCOPE
    })
  }, [combinedEvents, effectiveScope])

  const scopedActiveTasks = useMemo(
    () =>
      effectiveScope === ALL_SCOPES
        ? activeTasks
        : activeTasks.filter((task) => task.scope_key === effectiveScope),
    [activeTasks, effectiveScope]
  )

  const scopedQueuedTasks = useMemo(
    () =>
      effectiveScope === ALL_SCOPES
        ? queuedTasks
        : queuedTasks.filter((task) => task.scope_key === effectiveScope),
    [queuedTasks, effectiveScope]
  )

  const scopedPermissions = useMemo(
    () =>
      effectiveScope === ALL_SCOPES
        ? pendingPermissions
        : pendingPermissions.filter((item) => item.scope_key === effectiveScope),
    [pendingPermissions, effectiveScope]
  )

  const activePlanSessions = useMemo(() => {
    const candidates = selectedSession ? [selectedSession] : sessions
    return candidates.filter((session) => session.plan.length > 0)
  }, [selectedSession, sessions])

  const showLivePanel =
    scopedPermissions.length > 0 ||
    scopedActiveTasks.length > 0 ||
    scopedQueuedTasks.length > 0 ||
    activePlanSessions.length > 0

  const handleTogglePause = async (operation: 'pause' | 'resume') => {
    setActionBusy(true)
    try {
      const result = operation === 'resume' ? await api.resume() : await api.pause()
      setState(operation === 'pause' ? 'paused' : result.agent_state)
      setError(result.error)
    } catch (cause) {
      setError(String(cause))
    } finally {
      setActionBusy(false)
    }
  }

  const handleCancelTask = async (taskId: string, scopeKey?: string) => {
    setActionBusy(true)
    try {
      const res = await api.cancel({ taskId, scopeKey })
      if (res.session_detached) {
        setActionNotice(t('chat.agent.cancelDetachedNotice'))
      } else if (res.acknowledged === false) {
        setActionNotice(t('chat.agent.cancelPreservedNotice'))
      } else {
        setActionNotice('')
      }
      setError('')
    } catch (cause) {
      setActionNotice(String(cause))
    } finally {
      setActionBusy(false)
    }
  }

  const handleResetSession = async (scopeKey: string) => {
    setActionBusy(true)
    try {
      await api.resetSession(scopeKey)
      setError('')
      onResetScope(scopeKey)
    } catch (cause) {
      setError(String(cause))
    } finally {
      setActionBusy(false)
    }
  }

  const handleRespondPermission = async (
    requestId: string,
    decision: AgentPermissionDecision,
    optionId?: string
  ) => {
    setBusyPermissionIds((current) => {
      const next = new Set(current)
      next.add(requestId)
      return next
    })
    try {
      await api.respondPermission(requestId, decision, optionId ?? '')
      setPendingPermissions((current) =>
        current.filter((item) => item.request_id !== requestId)
      )
      setPermissionErrors((current) => {
        if (!(requestId in current)) return current
        const next = { ...current }
        delete next[requestId]
        return next
      })
      setError('')
    } catch (cause) {
      setPermissionErrors((current) => ({ ...current, [requestId]: String(cause) }))
    } finally {
      setBusyPermissionIds((current) => {
        const next = new Set(current)
        next.delete(requestId)
        return next
      })
    }
  }

  const handleChangeSessionMode = async (scopeKey: string, modeId: string) => {
    setActionBusy(true)
    try {
      const result = await api.setSessionMode(scopeKey, modeId)
      const effectiveModeId = result.mode_id || modeId
      onUpdateSessions((current) =>
        current.map((session) =>
          session.scope_key === scopeKey &&
          (!result.session_id || session.external_session_id === result.session_id)
            ? {
                ...session,
                ...(session.modes
                  ? { modes: { ...session.modes, current_mode_id: effectiveModeId } }
                  : {}),
                ...(Array.isArray(result.config_options)
                  ? { config_options: result.config_options }
                  : {}),
              }
            : session
        )
      )
      setError('')
    } catch (cause) {
      setError(String(cause))
    } finally {
      setActionBusy(false)
    }
  }

  const handleChangeSessionConfig = async (
    scopeKey: string,
    configId: string,
    value: string | boolean
  ) => {
    setActionBusy(true)
    try {
      const result = await api.setSessionConfig(scopeKey, configId, value)
      const effectiveValue = result.value ?? value
      onUpdateSessions((current) =>
        current.map((session) => {
          if (session.scope_key !== scopeKey) return session
          if (result.session_id && session.external_session_id !== result.session_id) return session
          const nextModes =
            result.mode_id && session.modes
              ? { ...session.modes, current_mode_id: result.mode_id }
              : session.modes
          if (Array.isArray(result.config_options)) {
            return { ...session, modes: nextModes, config_options: result.config_options }
          }
          return {
            ...session,
            modes: nextModes,
            config_options: (session.config_options ?? []).map((opt) =>
              opt.id === configId ? { ...opt, current_value: effectiveValue } : opt
            ),
          }
        })
      )
      setError('')
    } catch (cause) {
      setError(String(cause))
    } finally {
      setActionBusy(false)
    }
  }

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div
        role="status"
        className="bg-muted/10 text-muted-foreground flex flex-wrap items-center gap-2 border-b px-5 py-2.5 text-xs"
      >
        <StatusLight status={stateLight(state, Boolean(error))} decorative />
        <span>{t(`chat.agent.${state}`)}</span>
        <Badge variant="outline">ACP</Badge>
        <Badge variant="secondary">
          {sessionScope === 'per_chat'
            ? t('chat.agent.scopePerChat')
            : t('chat.agent.scopeShared')}
        </Badge>
        {permissionPolicy && (() => {
          const { Icon, label, description } = permissionPolicyMeta(permissionPolicy, t)
          return (
            <Badge
              variant="outline"
              title={description}
              data-permission-policy={permissionPolicy}
              className="gap-1"
            >
              <Icon aria-hidden="true" className="size-3" />
              {label}
            </Badge>
          )
        })()}
        {(maxConcurrent > 1 || activeTurnsCount > 0) && (
          <Badge variant="outline" className="tabular-nums">
            {t('chat.agent.concurrencyBadge', {
              active: activeTurnsCount,
              max: maxConcurrent,
            })}
          </Badge>
        )}
        {state === 'paused' ? (
          <Button
            type="button"
            size="sm"
            variant="outline"
            disabled={actionBusy}
            onClick={() => void handleTogglePause('resume')}
          >
            <Play aria-hidden="true" className="mr-1 size-3" />
            {t('chat.agent.resume')}
          </Button>
        ) : (
          state !== 'disabled' && (
            <Button
              type="button"
              size="sm"
              variant="outline"
              disabled={actionBusy}
              onClick={() => void handleTogglePause('pause')}
            >
              <Pause aria-hidden="true" className="mr-1 size-3" />
              {t('chat.agent.pause')}
            </Button>
          )
        )}
        {selectedSession && (
          <Button
            type="button"
            size="sm"
            variant="outline"
            disabled={actionBusy}
            aria-label={`${t('chat.agent.resetSession')} ${resolveScopeLabel(selectedSession.scope_key, selectedSession.chat_name, t)}`}
            onClick={() => void handleResetSession(selectedSession.scope_key)}
          >
            <RotateCcw aria-hidden="true" className="mr-1 size-3" />
            {t('chat.agent.resetSession')}
          </Button>
        )}
        <span className="ml-auto tabular-nums">
          {t('chat.agent.eventCount', { count: visible.length })}
        </span>
      </div>

      {sessions.length > 0 && (
        <div
          role="tablist"
          aria-label={t('chat.agent.sessionsLabel')}
          className="bg-muted/5 flex flex-nowrap items-center gap-1 overflow-x-auto border-b px-4"
        >
          {tabs.map((tab, index) => {
            const selected = tab.scopeKey === effectiveScope
            return (
              <button
                key={tab.scopeKey}
                ref={(node) => {
                  tabRefs.current[tab.scopeKey] = node
                }}
                type="button"
                role="tab"
                aria-selected={selected}
                tabIndex={selected ? 0 : -1}
                onKeyDown={(event) => handleTabKeyDown(event, index)}
                onClick={(event) => {
                  onSelectScope(tab.scopeKey)
                  event.currentTarget.scrollIntoView({ block: 'nearest', inline: 'nearest' })
                }}
                className={cn(
                  'relative flex shrink-0 items-center gap-1.5 border-b-2 border-transparent px-3 py-2 text-xs whitespace-nowrap transition-colors',
                  'focus-visible:ring-ring focus-visible:ring-2 focus-visible:outline-none',
                  selected
                    ? 'border-primary text-foreground font-medium'
                    : 'text-muted-foreground hover:text-foreground'
                )}
              >
                {tab.state !== 'idle' && (
                  <StatusLight status={stateLight(tab.state, false)} decorative />
                )}
                <span className="max-w-44 truncate">{tab.label}</span>
                {tab.queuedCount > 0 && (
                  <Badge variant="secondary" className="px-1.5 py-0 text-[10px] tabular-nums">
                    {tab.queuedCount}
                  </Badge>
                )}
              </button>
            )
          })}
        </div>
      )}

      {selectedSession && (
        <AgentSessionControls
          session={selectedSession}
          disabled={actionBusy}
          onChangeMode={(scopeKey, modeId) => void handleChangeSessionMode(scopeKey, modeId)}
          onChangeConfig={(scopeKey, configId, value) =>
            void handleChangeSessionConfig(scopeKey, configId, value)
          }
        />
      )}

      {legacySharedSessionPresent && !legacyNoticeDismissed && (
        <div
          role="status"
          data-legacy-shared-session-notice="true"
          className="flex items-center justify-between gap-2 border-b border-blue-500/30 bg-blue-500/10 px-5 py-2 text-xs text-blue-900 dark:text-blue-200"
        >
          <span>{t('chat.agent.legacySharedSessionNotice')}</span>
          <Button
            type="button"
            size="sm"
            variant="ghost"
            aria-label={t('chat.agent.dismissLegacyNotice')}
            className="h-6 shrink-0 px-2 text-xs"
            onClick={() => setLegacyNoticeDismissed(true)}
          >
            {t('chat.agent.closeNotice')}
          </Button>
        </div>
      )}

      {actionNotice && (
        <div
          role="status"
          className="border-b border-amber-500/30 bg-amber-500/10 px-5 py-2 text-xs text-amber-800 dark:text-amber-200 flex items-center justify-between gap-2"
        >
          <span>{actionNotice}</span>
          <Button
            type="button"
            size="sm"
            variant="ghost"
            className="h-6 px-2 text-xs"
            onClick={() => setActionNotice('')}
          >
            ×
          </Button>
        </div>
      )}

      {Object.entries(permissionErrors).map(([reqId, msg]) => (
        <div
          key={reqId}
          role="status"
          data-permission-error={reqId}
          className="bg-amber-500/10 text-amber-700 dark:text-amber-300 flex items-center justify-between gap-2 border-b px-5 py-2 text-xs"
        >
          <span>{msg}</span>
          <Button
            type="button"
            size="sm"
            variant="ghost"
            className="h-6 px-2 text-xs"
            onClick={() =>
              setPermissionErrors((current) => {
                const next = { ...current }
                delete next[reqId]
                return next
              })
            }
          >
            ×
          </Button>
        </div>
      ))}

      {showLivePanel && (
        <div className="bg-muted/10 space-y-2 border-b px-5 py-3">
          <AgentPermissionCards
            permissions={scopedPermissions}
            busyRequestIds={busyPermissionIds}
            resolveScopeLabel={(scopeKey, chatName) => resolveScopeLabel(scopeKey, chatName, t)}
            onRespond={(requestId, decision, optionId) =>
              void handleRespondPermission(requestId, decision, optionId)
            }
          />

                    {scopedActiveTasks.length > 0 && (
            <ul className="space-y-1.5">
              {scopedActiveTasks.map((task) => {
                const label = resolveScopeLabel(task.scope_key, task.chat_name, t)
                const taskSession = sessions.find((item) => item.scope_key === task.scope_key)
                const liveThought = taskSession?.last_thought?.trim()
                const totalTokens = taskSession?.usage?.total_tokens
                const contextUsed = taskSession?.usage?.context_used
                const contextSize = taskSession?.usage?.context_size
                const displayedTokens =
                  typeof totalTokens === 'number' && totalTokens > 0
                    ? totalTokens
                    : typeof contextUsed === 'number' && contextUsed > 0
                      ? contextUsed
                      : null
                return (
                  <li
                    key={task.task_id}
                    className="bg-background flex flex-wrap items-center gap-2 rounded-lg border px-3 py-2 text-xs"
                  >
                    <Loader2
                      aria-hidden="true"
                      className="text-primary size-3.5 shrink-0 animate-spin"
                    />
                    <Badge variant="outline" className="shrink-0">
                      {label}
                    </Badge>
                    <span className="min-w-0 flex-1 truncate">{task.summary || t('chat.agent.running')}</span>
                    {task.active_tool && (
                      <Badge variant="secondary" className="max-w-40 truncate font-mono text-[11px]">
                        <Wrench aria-hidden="true" className="mr-1 size-3 shrink-0" />
                        {task.active_tool}
                      </Badge>
                    )}
                    {displayedTokens !== null && (
                      <Badge variant="outline" className="shrink-0 tabular-nums text-[11px]">
                        {typeof totalTokens === 'number' && totalTokens > 0
                          ? t('chat.agent.tokensBadge', { formattedCount: displayedTokens.toLocaleString() })
                          : typeof contextSize === 'number' && contextSize > 0
                            ? `${displayedTokens.toLocaleString()} / ${contextSize.toLocaleString()}`
                            : t('chat.agent.tokensBadge', { formattedCount: displayedTokens.toLocaleString() })}
                      </Badge>
                    )}
                    {task.elapsed_sec !== null && (
                      <span className="text-muted-foreground shrink-0 tabular-nums">
                        {formatElapsed(task.elapsed_sec)}
                      </span>
                    )}
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      disabled={actionBusy}
                      aria-label={`${t('chat.agent.cancelTask')} ${label}`}
                      onClick={() => void handleCancelTask(task.task_id, task.scope_key)}
                    >
                      <Square aria-hidden="true" className="mr-1 size-3" />
                      {t('chat.agent.cancelTask')}
                    </Button>
                    {liveThought && (
                      <p className="text-muted-foreground w-full truncate pl-5 text-[11px]">
                        {liveThought}
                      </p>
                    )}
                  </li>
                )
              })}
            </ul>
          )}

          {scopedQueuedTasks.length > 0 && (
            <ul className="space-y-1">
              {scopedQueuedTasks.map((task) => {
                const label = resolveScopeLabel(task.scope_key, task.chat_name, t)
                return (
                  <li
                    key={task.task_id}
                    className="bg-muted/30 flex flex-wrap items-center gap-2 rounded-lg border px-3 py-1.5 text-xs"
                  >
                    <Badge variant="secondary" className="shrink-0 tabular-nums">
                      #{task.queue_position ?? '?'}
                    </Badge>
                    <Badge variant="outline" className="shrink-0">
                      {label}
                    </Badge>
                    <span className="text-muted-foreground min-w-0 flex-1 truncate">
                      {task.summary || t('chat.agent.queued')}
                    </span>
                    <Button
                      type="button"
                      size="sm"
                      variant="ghost"
                      disabled={actionBusy}
                      aria-label={`${t('chat.agent.cancelTask')} ${label} #${task.queue_position ?? ''}`}
                      onClick={() => void handleCancelTask(task.task_id, task.scope_key)}
                    >
                      {t('chat.agent.cancelTask')}
                    </Button>
                  </li>
                )
              })}
            </ul>
          )}

          {activePlanSessions.map((session) => (
            <div key={`plan-${session.scope_key}`} className="bg-background rounded-lg border px-3 py-2">
              <div className="text-muted-foreground mb-1.5 flex items-center gap-2 text-xs font-medium">
                <ListChecks aria-hidden="true" className="size-3.5" />
                <span>{t('chat.agent.planTitle')}</span>
                {effectiveScope === ALL_SCOPES && (
                  <Badge variant="outline">
                    {resolveScopeLabel(session.scope_key, session.chat_name, t)}
                  </Badge>
                )}
              </div>
              <PlanStepList entries={session.plan} />
            </div>
          ))}
        </div>
      )}

      <div
        ref={scroll}
        className="min-h-0 flex-1 overflow-y-auto px-4 py-6 md:px-8"
        onScroll={(event) => {
          const element = event.currentTarget
          follow.current = element.scrollHeight - element.scrollTop - element.clientHeight < 80
        }}
      >
        <div className="mx-auto max-w-4xl">
          {error && (
            <Alert variant="destructive" className="mb-4">
              <CircleAlert aria-hidden="true" className="size-4" />
              <AlertDescription className="break-words">{error}</AlertDescription>
            </Alert>
          )}
          {!visible.length && !error && (
            <div className="text-muted-foreground flex min-h-60 flex-col items-center justify-center gap-3">
              <BrainCircuit aria-hidden="true" className="size-8 opacity-40" />
              <p className="text-sm">{t('chat.agent.noEvents')}</p>
            </div>
          )}
          {visible.map((event) => {
            const input = event.kind === 'user'
            const Icon = input ? MessageSquare : BrainCircuit
            const eventScopeLabel =
              effectiveScope === ALL_SCOPES && (event.chat_name || event.scope_key)
                ? resolveScopeLabel(event.scope_key ?? '', event.chat_name, t)
                : ''
            return (
              <article
                key={event.id}
                className="border-border/70 relative border-l pb-7 pl-6 last:border-transparent"
              >
                <span
                  aria-hidden="true"
                  className={cn(
                    'bg-background absolute top-0 -left-3 flex size-6 items-center justify-center rounded-full border',
                    input && 'text-primary'
                  )}
                >
                  <Icon className="size-3" />
                </span>
                <header className="text-muted-foreground mb-2 flex items-center gap-2 pt-0.5 text-xs">
                  <span className={cn('font-medium', input ? 'text-primary' : 'text-foreground')}>
                    {t(
                      input
                        ? 'chat.agent.userMessage'
                        : event.kind === 'system'
                          ? 'chat.agent.systemEvent'
                          : 'chat.agent.stepEvent'
                    )}
                  </span>
                  {eventScopeLabel && (
                    <Badge variant="outline" className="max-w-40 truncate py-0 text-[11px]">
                      {eventScopeLabel}
                    </Badge>
                  )}
                  {input && event.index === -1 && (
                    <span className="bg-muted rounded-full px-2 py-0.5">
                      {t('chat.agent.queued')}
                    </span>
                  )}
                  <time
                    dateTime={event.time}
                    className="ml-auto flex items-center gap-1 tabular-nums"
                  >
                    <Clock3 aria-hidden="true" className="size-3" />
                    {formatEventTime(event.time)}
                  </time>
                </header>
                <div
                  className={cn(
                    'space-y-2',
                    input && 'border-primary/15 bg-primary/5 rounded-xl border px-4 py-3'
                  )}
                >
                  {event.items.map((item, index) => (
                    <HistoryItem key={index} item={item} />
                  ))}
                </div>
              </article>
            )
          })}
          {(effectiveScope === ALL_SCOPES ? pending : scopedActiveTasks.length > 0) &&
            state !== 'paused' && (
              <div className="text-muted-foreground flex items-center gap-2 pl-6 text-sm">
                <span aria-hidden="true" className="bg-primary size-1.5 animate-pulse rounded-full" />
                {t('chat.agent.running')}
              </div>
            )}
        </div>
      </div>
    </div>
  )
}

export function AgentWorkspace({ api, titleKey }: { api: AgentApi; titleKey: string }) {
  const { t } = useTranslation()
  const messageKey = 'chat.agent.message'
  const [text, setText] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [sessions, setSessions] = useState<AgentSessionSummary[]>([])
  const [sessionScope, setSessionScope] = useState<'per_chat' | 'shared'>('per_chat')
  const [selectedScope, setSelectedScope] = useState(ALL_SCOPES)
  const [replyToChat, setReplyToChat] = useState(false)
  const [staleDraftTarget, setStaleDraftTarget] = useState<{
    scopeKey: string
    label: string
  } | null>(null)
  const textRef = useRef(text)
  const sessionsRef = useRef(sessions)
  const selectedScopeRef = useRef(selectedScope)
  useEffect(() => {
    textRef.current = text
    sessionsRef.current = sessions
    selectedScopeRef.current = selectedScope
  }, [text, sessions, selectedScope])

  const markDraftStaleIfNeeded = useCallback((lostScope: string) => {
    if (
      lostScope === ALL_SCOPES ||
      lostScope === SHARED_SCOPE ||
      lostScope === DIRECT_SCOPE ||
      !textRef.current.trim()
    ) {
      return
    }
    const prevSession = sessionsRef.current.find((session) => session.scope_key === lostScope)
    const label = prevSession?.chat_name || lostScope
    setStaleDraftTarget({ scopeKey: lostScope, label })
  }, [])

  const handleSelectScope = useCallback((scopeKey: string) => {
    if (scopeKey === selectedScopeRef.current) return
    selectedScopeRef.current = scopeKey
    setSelectedScope(scopeKey)
    setReplyToChat(false)
    setStaleDraftTarget(null)
    setError('')
  }, [])

  const handleResetScope = useCallback(
    (scopeKey: string) => {
      if (selectedScopeRef.current === scopeKey) {
        markDraftStaleIfNeeded(scopeKey)
        setSelectedScope(ALL_SCOPES)
        setReplyToChat(false)
      }
    },
    [markDraftStaleIfNeeded]
  )

  const handleSessionsChange = useCallback(
    (nextSessions: AgentSessionSummary[]) => {
      const currentScope = selectedScopeRef.current
      if (
        currentScope !== ALL_SCOPES &&
        !nextSessions.some((session) => session.scope_key === currentScope)
      ) {
        markDraftStaleIfNeeded(currentScope)
        setSelectedScope(ALL_SCOPES)
        setReplyToChat(false)
      }
      setSessions((current) => (areValuesEqual(current, nextSessions) ? current : nextSessions))
    },
    [markDraftStaleIfNeeded]
  )

  const effectiveScope = useMemo(
    () =>
      selectedScope === ALL_SCOPES || sessions.some((session) => session.scope_key === selectedScope)
        ? selectedScope
        : ALL_SCOPES,
    [selectedScope, sessions]
  )

  const targetScopeForSend =
    effectiveScope === ALL_SCOPES ||
    effectiveScope === SHARED_SCOPE ||
    effectiveScope === DIRECT_SCOPE
      ? ''
      : effectiveScope
  const targetChatSession = useMemo(
    () =>
      targetScopeForSend
        ? (sessions.find((session) => session.scope_key === targetScopeForSend) ?? null)
        : null,
    [sessions, targetScopeForSend]
  )
  const targetDisplayLabel = targetScopeForSend
    ? resolveScopeLabel(targetScopeForSend, targetChatSession?.chat_name, t)
    : sessionScope === 'shared'
      ? t('chat.agent.sharedSession')
      : t('chat.agent.directSession')
  const willReplyToChat = Boolean(targetScopeForSend && replyToChat)

  return (
    <PageFrame className="flex h-full min-h-0 flex-col">
      <header className="flex flex-wrap items-center gap-2 border-b p-4">
        <h1 className="mr-auto font-semibold">{t(titleKey)}</h1>
      </header>
      <AgentHistory
        api={api}
        sessions={sessions}
        onSessionsChange={handleSessionsChange}
        onUpdateSessions={setSessions}
        effectiveScope={effectiveScope}
        onSelectScope={handleSelectScope}
        onResetScope={handleResetScope}
        sessionScope={sessionScope}
        onSessionScopeChange={setSessionScope}
      />
      {staleDraftTarget && (
        <div
          role="alert"
          className="flex flex-wrap items-center gap-2 border-t border-amber-500/30 bg-amber-500/5 px-4 py-2 text-xs text-amber-700 dark:text-amber-300"
        >
          <span className="min-w-0 flex-1">
            {t('chat.agent.staleDraftNotice', { label: staleDraftTarget.label })}
          </span>
          <Button
            type="button"
            size="sm"
            variant="outline"
            className="h-6 px-2 text-xs"
            onClick={() => setStaleDraftTarget(null)}
          >
            {t('chat.agent.confirmSendToCurrentTarget')}
          </Button>
        </div>
      )}
      <div
        data-composer-target-bar="true"
        data-target-scope={targetScopeForSend || (sessionScope === 'shared' ? SHARED_SCOPE : DIRECT_SCOPE)}
        data-reply-to-chat={willReplyToChat ? 'true' : 'false'}
        className={cn(
          'flex flex-wrap items-center justify-between gap-2 border-t px-4 py-2 text-xs',
          willReplyToChat
            ? 'bg-amber-500/10 text-amber-800 dark:text-amber-200'
            : 'bg-muted/20 text-muted-foreground'
        )}
      >
        <span className="min-w-0 truncate">
          {targetScopeForSend ? (
            willReplyToChat ? (
              <>
                {t('chat.agent.targetSessionPrefix')}
                <strong className="font-medium text-foreground">{targetDisplayLabel}</strong>
                {t('chat.agent.targetReplyToChatEnabled')}
              </>
            ) : (
              <>
                {t('chat.agent.targetSessionPrefix')}
                <strong className="font-medium text-foreground">{targetDisplayLabel}</strong>
                {t('chat.agent.targetContextWebuiOnly')}
              </>
            )
          ) : (
            <>
              {t('chat.agent.directTargetPrefix')}
              <strong className="font-medium text-foreground">{targetDisplayLabel}</strong>
              {t('chat.agent.directTargetWebuiOnly')}
            </>
          )}
        </span>
        {targetScopeForSend && (
          <label className="flex shrink-0 cursor-pointer items-center gap-1.5 select-none">
            <input
              type="checkbox"
              checked={replyToChat}
              disabled={busy}
              onChange={(event) => setReplyToChat(event.target.checked)}
              className="accent-primary size-3.5 rounded"
            />
            <span>{t('chat.agent.allowReplyToChat')}</span>
          </label>
        )}
      </div>
      <form
        className="flex gap-2 border-t p-4"
        onSubmit={async (event) => {
          event.preventDefault()
          if (!text.trim() || busy || staleDraftTarget !== null) return
          setBusy(true)
          setError('')
          try {
            await api.message(text, targetScopeForSend, willReplyToChat)
            setText('')
            setStaleDraftTarget(null)
          } catch (cause) {
            setError(String(cause))
          } finally {
            setBusy(false)
          }
        }}
      >
        <Input
          value={text}
          onChange={(event) => {
            const nextText = event.target.value
            textRef.current = nextText
            setText(nextText)
            if (!nextText.trim()) {
              setStaleDraftTarget(null)
            }
          }}
          disabled={busy}
          placeholder={t(messageKey)}
          aria-label={t(messageKey)}
        />
        <Button type="submit" disabled={busy || !text.trim() || staleDraftTarget !== null}>
          <Send aria-hidden="true" className="mr-1.5 size-4" />
          {t('chat.agent.send')}
        </Button>
      </form>
      {error && (
        <p role="alert" className="text-destructive px-4 pb-3 text-sm">
          {error}
        </p>
      )}
    </PageFrame>
  )
}
