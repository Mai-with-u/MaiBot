import {
  ConversationAvatar,
  MessageBubble,
  TraceRound,
  TraceStep,
} from '@/components/ui/conversation'
import { DataPanel } from '@/components/ui/surface'
import {
  ChatStreamSettingsDialog,
  type ChatStreamSettingsTarget,
} from '@/components/chat-stream-settings-dialog'
import { StatusIndicator } from '@/components/ui/data-browser'
import { VoicePlayer } from '@/components/VoicePlayer'
/**
 * MaiSaka 聊天流实时监控组件
 *
 * 通过 WebSocket 实时接收 MaiSaka 推理引擎事件，
 * 以时间线形式展示聊天流的推理过程。
 */
import { useNavigate } from '@tanstack/react-router'
import { elementScroll, useVirtualizer } from '@tanstack/react-virtual'
import {
  Activity,
  AlertCircle,
  ArrowRight,
  Bot,
  Brain,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Clock,
  Database,
  Forward,
  Globe2,
  Hourglass,
  ImageIcon,
  ImageOff,
  ImagePlus,
  Images,
  Loader2,
  MessageCircle,
  PauseCircle,
  Search,
  Share,
  Smile,
  Timer,
  UserRound,
  Wrench,
  XCircle,
} from 'lucide-react'
import type { LucideIcon } from 'lucide-react'
import { AnimatePresence, motion } from 'motion/react'
import {
  createElement,
  memo,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from 'react'
import { createPortal } from 'react-dom'

import {
  EnsureImageGallery,
  ImageGalleryProvider,
  useImageGallery,
  type GalleryImage,
} from '@/components/image-gallery'
import { Badge } from '@/components/ui/badge'
import { StatusLight } from '@/components/ui/status-light'
import { Button } from '@/components/ui/button'
import { CardTitle } from '@/components/ui/card'
import { FoldSection } from '@/components/ui/form-section'
import { ScrollArea } from '@/components/ui/scroll-area'
import { Separator } from '@/components/ui/separator'
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from '@/components/ui/tooltip'
import { useResolvedAvatarUrl } from '@/lib/avatar-url'
import { useMotion } from '@/lib/motion'
import { useVirtualizerUnmountGuard } from '@/lib/use-virtualizer-unmount-guard'
import { useToast } from '@/hooks/use-toast'
import { backendApi } from '@/lib/http'
import { cn } from '@/lib/utils'

import type {
  FlowStepEvent,
  LlmErrorEvent,
  LlmRetryEvent,
  MaisakaContextSection,
  MaisakaFinalizedToolResult,
  MaisakaMessageMedia,
  MaisakaToolCall,
  MessageIngestedEvent,
  MaisakaReplyPreview,
  MessageSentEvent,
  PlannerFinalizedEvent,
  PlannerResponseEvent,
  ReplierResponseEvent,
  TimingGateResultEvent,
  ToolExecutionEvent,
} from '@/lib/maisaka-monitor-client'
import type { StageStatusInfo, TimelineEntry } from './use-maisaka-monitor'
import { StageStatusLabel } from './StageStatusLabel'
import { TimelineScrollPosition } from './TimelineScrollPosition'
import { getStageStatusLight } from './stage-status-light'
import { ObservationHeader } from './ObservationHeader'
import { ChatSchedulingStatusButton } from './ChatSchedulingStatusButton'
import { isFocusFlowId } from '@/routes/chat/observed-sessions'
import { InspectorPanel, InspectorToggleButton, type MonitorStats } from './inspector-panel'
import { openSubagentPanel } from './subagent-panel-state'
import { useMaisakaMonitorSession } from './use-maisaka-monitor'

// ─── 工具函数 ──────────────────────────────────────────────────

function formatMs(ms: number): string {
  if (ms < 1000) return `${Math.round(ms)}ms`
  return `${(ms / 1000).toFixed(2)}s`
}

function buildCycleKey(sessionId: string, cycleId: number) {
  return `${sessionId}:${cycleId}`
}

function formatTimestamp(ts: number): string {
  return new Date(ts * 1000).toLocaleTimeString('zh-CN', {
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  })
}

function EventTimestamp({
  timestamp,
  durationMs,
  startedAt,
  endedAt,
}: {
  timestamp?: number
  durationMs?: number
  startedAt?: number | null
  endedAt?: number | null
}) {
  // 独立完成事件可用结束时间和耗时还原区间；快照必须使用实际记录的起止时间。
  const end = endedAt ?? (durationMs !== undefined ? timestamp : undefined)
  const start =
    startedAt ?? (end != null && durationMs !== undefined ? end - durationMs / 1000 : undefined)
  const recordedTime = start ?? end ?? timestamp
  if (recordedTime == null) return null
  return (
    <span className="text-muted-foreground text-xs whitespace-nowrap opacity-65">
      {start != null && end != null
        ? `${formatTimestamp(start)}-${formatTimestamp(end)}`
        : formatTimestamp(recordedTime)}
    </span>
  )
}

function formatRelativeTime(ts: number): string {
  const diff = Date.now() / 1000 - ts
  if (diff < 10) return '刚刚'
  if (diff < 60) return `${Math.round(diff)}秒前`
  if (diff < 3600) return `${Math.round(diff / 60)}分钟前`
  return `${Math.round(diff / 3600)}小时前`
}

/** 内置工具使用各自的图标，其余工具统一用扳手 */
const BUILTIN_TOOL_ICONS: Record<string, LucideIcon> = {
  reply: MessageCircle,
  wait: Hourglass,
  query_memory: Database,
  query_image_memory: Images,
  query_person_profile: UserRound,
  send_emoji: Smile,
  send_image: ImagePlus,
  tool_search: Search,
  view_forward_message: Forward,
}

function isMessageTimelineEntry(entry?: TimelineEntry) {
  return entry?.type === 'message.ingested' || entry?.type === 'message.sent'
}

function isWaitTool(toolName?: string) {
  return (toolName ?? '').trim().toLowerCase() === 'wait'
}

/** wait 区分无参数结束与定时等待，参数、JSON 与执行结果都不展示。 */
function formatWaitToolText(toolArgs?: Record<string, unknown>, completed = false) {
  if (toolArgs?.seconds === undefined) {
    return completed ? '已结束本轮，等待新消息' : '结束本轮并等待新消息'
  }
  const seconds = Number(toolArgs.seconds)
  if (!Number.isFinite(seconds) || seconds < 0) return '等待时长无效'
  return `${completed ? '已等待' : '等待'} ${Math.trunc(seconds)} 秒`
}

function getToolIcon(toolName?: string): LucideIcon {
  return BUILTIN_TOOL_ICONS[(toolName ?? '').trim().toLowerCase()] ?? Wrench
}

function ToolGlyph({ name, className }: { name?: string; className?: string }) {
  return createElement(getToolIcon(name), { className })
}

function getAgentStateLabel(agentState: string): string | null {
  const normalizedState = agentState.trim().toLowerCase()
  if (!normalizedState || normalizedState === 'stop') return null
  if (normalizedState === 'running') return '运行中'
  if (normalizedState === 'wait') return '等待中'
  return agentState
}

function MessageAvatar({
  data,
  kind,
}: {
  data: MessageIngestedEvent | MessageSentEvent
  kind: 'ingested' | 'sent'
}) {
  const isSent = kind === 'sent'
  const avatarUrl = useResolvedAvatarUrl(data.platform, data.user_id, 'user')

  return (
    <ConversationAvatar
      src={avatarUrl}
      name={data.speaker_name || (isSent ? '麦麦' : '用户')}
      bot={isSent}
    />
  )
}

// ─── 单条时间线事件渲染 ──────────────────────────────────────

interface StageStatusPanelProps {
  sessionName?: string
  allExpanded?: boolean
  onToggleAll?: () => void
  autoScroll: boolean
  sessionId: string | null
  onClearTimeline: () => void
  onFindPreviousBotMessage: () => void
  onScrollToTop: () => void
  onScrollToBottom: () => void
  status?: StageStatusInfo
  hideStatus?: boolean
}

function StageStatusPanel({
  sessionName,
  status,
  hideStatus = false,
  sessionId,
  ...navigation
}: StageStatusPanelProps) {
  const navigate = useNavigate()
  const [settingsChat, setSettingsChat] = useState<ChatStreamSettingsTarget | null>(null)
  return (
    <>
      <ObservationHeader
        title={sessionName || status?.sessionName}
        subtitle={
          <div className="h-7 w-full items-center gap-2 overflow-hidden whitespace-nowrap [&>*]:shrink-0">
            {sessionId &&
              (isFocusFlowId(sessionId) ? (
                <span className="text-muted-foreground text-xs">多个聊天一起看</span>
              ) : (
                <ChatSchedulingStatusButton sessionId={sessionId} />
              ))}
            {!hideStatus &&
              (status ? (
                <StageStatusContent status={status} />
              ) : (
                <span>暂时看不到麦麦正在做什么</span>
              ))}
          </div>
        }
        {...navigation}
        onEditChat={
          sessionId
            ? () =>
                setSettingsChat({
                  session_id: sessionId,
                  display_name: sessionName || status?.sessionName || '聊天流',
                })
            : undefined
        }
        tools={
          <>
            <InspectorToggleButton view="stats" />
            <InspectorToggleButton view="subagents" />
            <InspectorToggleButton view="schedules" />
          </>
        }
      />
      <ChatStreamSettingsDialog
        chat={settingsChat}
        onOpenChange={(open) => !open && setSettingsChat(null)}
        onDeleted={(deletedSessionId) => {
          setSettingsChat(null)
          if (deletedSessionId === sessionId) void navigate({ to: '/chat', search: {} })
        }}
      />
    </>
  )
}

function ToolExecutionElapsed({ startedAt }: { startedAt: number }) {
  const [now, setNow] = useState(() => Date.now() / 1000)
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now() / 1000), 1000)
    return () => window.clearInterval(timer)
  }, [])
  const seconds = Math.max(0, Math.floor(now - startedAt))
  return (
    <span>
      已执行 {seconds < 60 ? `${seconds} 秒` : `${Math.floor(seconds / 60)} 分 ${seconds % 60} 秒`}
    </span>
  )
}

function FloatingToolStatus({
  status,
  args,
}: {
  status: StageStatusInfo
  args: Record<string, unknown>
}) {
  const [expanded, setExpanded] = useState(false)
  const { enabled, transitions } = useMotion()
  return (
    <div
      data-maisaka-floating-status="true"
      className="bg-background/95 border-border pointer-events-auto max-w-full rounded-md border shadow-lg backdrop-blur-sm"
    >
      <button
        type="button"
        className="flex w-full cursor-pointer flex-wrap items-center gap-2 px-3 py-2 text-left"
        aria-label="查看当前工具调用参数"
        aria-expanded={expanded}
        onClick={() => setExpanded((value) => !value)}
      >
        <StageStatusContent status={status} floating />
        <ChevronDown
          className={cn(
            'text-muted-foreground h-3 w-3 transition-transform',
            expanded && 'rotate-180'
          )}
        />
      </button>
      <AnimatePresence initial={false}>
        {expanded && (
          <motion.div
            initial={enabled ? { height: 0, opacity: 0 } : false}
            animate={{ height: 'auto', opacity: 1 }}
            exit={enabled ? { height: 0, opacity: 0 } : undefined}
            transition={transitions.collapse}
            className="overflow-hidden"
          >
            <div className="flex max-h-60 flex-wrap gap-2 overflow-auto border-t px-3 py-2">
              {Object.entries(args).map(([name, value]) => (
                <ToolArgumentBlock key={name} name={name} value={value} />
              ))}
              {Object.keys(args).length === 0 && (
                <span className="text-muted-foreground text-xs">无参数</span>
              )}
            </div>
          </motion.div>
        )}
      </AnimatePresence>
    </div>
  )
}

function StageStatusContent({
  status,
  floating = false,
}: {
  status: StageStatusInfo
  floating?: boolean
}) {
  const agentStateLabel = getAgentStateLabel(status.agentState)
  return (
    <>
      <div className="flex flex-wrap items-center gap-1.5 text-xs">
        <StatusIndicator variant="inline" status={getStageStatusLight(status)}>
          <StageStatusLabel status={status} />
        </StatusIndicator>
        {status.roundText && <span>{status.roundText}</span>}
        {agentStateLabel && <span>{agentStateLabel}</span>}
        <span className="text-muted-foreground ml-auto text-xs tabular-nums">
          {floating || status.stage === '组织上下文' ? (
            <ToolExecutionElapsed key={status.stageStartedAt} startedAt={status.stageStartedAt} />
          ) : (
            `更新于 ${formatRelativeTime(status.updatedAt)}`
          )}
        </span>
      </div>
      {status.detail && (
        <p className="text-muted-foreground max-w-72 text-xs break-words" title={status.detail}>
          {status.detail}
        </p>
      )}
    </>
  )
}

function ReplyPreviewBlock({
  onJumpToMessage,
  replyTo,
}: {
  onJumpToMessage?: (messageId: string) => void
  replyTo?: MaisakaReplyPreview | null
}) {
  if (!replyTo) {
    return null
  }

  const canJump = Boolean(replyTo.message_id && onJumpToMessage)
  const className = cn(
    'mb-1.5 block max-w-xl rounded-md bg-muted/70 px-2.5 py-1.5 text-left text-xs text-muted-foreground',
    canJump &&
      'cursor-pointer transition-[background-color,box-shadow] hover:bg-muted hover:shadow-[inset_2px_0_0_hsl(var(--primary))] focus-visible:ring-2 focus-visible:ring-primary/55 focus-visible:outline-none'
  )
  const content = (
    <>
      <div className="mb-0.5 flex min-w-0 items-center gap-1.5">
        <span className="text-foreground/80 min-w-0 truncate font-medium">
          回复 {replyTo.sender_name || '未知用户'}
        </span>
        {replyTo.message_id && (
          <span className="text-muted-foreground/70 shrink-0 font-mono text-xs">
            #{replyTo.message_id}
          </span>
        )}
      </div>
      <div className="line-clamp-2 leading-4 break-words whitespace-pre-wrap">
        {replyTo.content || '原消息已无法访问'}
      </div>
    </>
  )

  if (canJump) {
    return (
      <button
        type="button"
        className={className}
        title="跳转到原始消息"
        onClick={() => onJumpToMessage?.(replyTo.message_id)}
      >
        {content}
      </button>
    )
  }

  return <div className={className}>{content}</div>
}

function buildMessageMediaKey(media: MaisakaMessageMedia, index: number) {
  return `${media.kind}:${media.hash}:${media.index ?? index}`
}

/** 可放大查看的媒体对应的图库条目；内联数据直接显示，远端原文件需带登录态读取。 */
function toGalleryImage(item: MaisakaMessageMedia): GalleryImage | null {
  if (item.kind === 'voice') return null
  const inlineSource = item.data_url?.trim() ?? ''
  const remoteSource = item.url.trim()
  if (!inlineSource && !remoteSource) return null
  const label = item.kind === 'emoji' ? '表情包' : '图片'
  // 原图显示使用固定媒体框，虚拟列表重挂载时不会从一行加载提示突然撑成大图。
  return { src: inlineSource || remoteSource, alt: `${label}大图`, authenticated: !inlineSource }
}

function MessageMediaItem({ item }: { item: MaisakaMessageMedia }) {
  const galleryImage = useMemo(() => toGalleryImage(item), [item])
  if (!galleryImage) return <MessageMediaItemBody item={item} />
  return (
    <EnsureImageGallery image={galleryImage}>
      <MessageMediaItemBody item={item} galleryImage={galleryImage} />
    </EnsureImageGallery>
  )
}

function MessageMediaItemBody({
  item,
  galleryImage,
}: {
  item: MaisakaMessageMedia
  galleryImage?: GalleryImage
}) {
  const gallery = useImageGallery()
  const inlineSource = item.data_url?.trim() ?? ''
  const remoteSource = item.url.trim()
  const canShowOriginal = Boolean(inlineSource || remoteSource)
  const [showOriginal, setShowOriginal] = useState(
    canShowOriginal && (item.kind === 'voice' || Boolean(item.default_original))
  )
  const [resolvedSource, setResolvedSource] = useState(inlineSource)
  const [playbackUrl, setPlaybackUrl] = useState<string>()
  const [loadState, setLoadState] = useState<'idle' | 'loading' | 'error'>(
    showOriginal && !inlineSource ? 'loading' : 'idle'
  )
  const [loadRequestId, setLoadRequestId] = useState(showOriginal && !inlineSource ? 1 : 0)
  const label = { image: '图片', emoji: '表情包', voice: '语音' }[item.kind]

  useEffect(() => {
    if (loadRequestId <= 0 || inlineSource || !remoteSource) {
      return
    }

    let cancelled = false
    let objectUrl: string | null = null

    void backendApi
      .get<Blob>(remoteSource, {
        parse: 'blob',
        // 旧版原件可能缓存为 application/octet-stream，显式区分原件和回放请求。
        query: item.kind === 'voice' ? { playback: false } : undefined,
        cache: 'force-cache',
        errorMessage: `读取${label}原文件失败`,
      })
      .then((blob) => {
        if (cancelled) {
          return
        }
        objectUrl = URL.createObjectURL(blob)
        setPlaybackUrl(blob.type === 'audio/silk' ? `${remoteSource}?playback=true` : undefined)
        setResolvedSource(objectUrl)
        setLoadState('idle')
      })
      .catch(() => {
        if (!cancelled) {
          setLoadState('error')
        }
      })

    return () => {
      cancelled = true
      if (objectUrl) {
        URL.revokeObjectURL(objectUrl)
      }
    }
  }, [inlineSource, item.kind, label, loadRequestId, remoteSource])

  if (item.kind === 'voice') {
    if (resolvedSource) {
      return <VoicePlayer key={resolvedSource} src={resolvedSource} playbackUrl={playbackUrl} />
    }
    if (loadState === 'error') {
      return (
        <Button
          variant="ghost"
          size="sm"
          onClick={() => {
            setLoadState('loading')
            setLoadRequestId((id) => id + 1)
          }}
        >
          语音读取失败，点击重试
        </Button>
      )
    }
    return (
      <span role="status" className="text-muted-foreground text-xs">
        正在读取语音…
      </span>
    )
  }

  return (
    <>
      <div className="relative max-w-full rounded-md">
        {showOriginal ? (
          <button
            type="button"
            className={cn(
              'focus-visible:ring-ring bg-muted/20 grid max-w-full cursor-zoom-in place-items-center overflow-hidden rounded-md text-left focus-visible:ring-2 disabled:cursor-default',
              item.kind === 'emoji' ? 'h-24 w-24' : 'h-56 w-80'
            )}
            title={`放大查看${label}`}
            aria-label={`放大查看${label}`}
            disabled={!resolvedSource}
            onClick={() => galleryImage && gallery?.open(galleryImage)}
          >
            {resolvedSource ? (
              <img
                src={resolvedSource}
                alt={`${label}原文件`}
                className="block h-full w-full rounded object-contain"
                onError={() => {
                  setResolvedSource('')
                  setLoadState('error')
                }}
              />
            ) : loadState === 'error' ? (
              <span className="text-destructive flex min-h-8 items-center gap-1.5 py-1 pr-9 pl-1 text-xs">
                <ImageOff className="h-3.5 w-3.5 shrink-0" />
                原文件读取失败
              </span>
            ) : (
              <span className="text-muted-foreground flex min-h-8 items-center gap-1.5 py-1 pr-9 pl-1 text-xs">
                <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin" />
                正在读取{label}…
              </span>
            )}
          </button>
        ) : (
          <span className="text-muted-foreground flex min-h-8 max-w-sm items-center gap-1.5 py-1 pr-9 text-xs">
            <ImageIcon className="h-3.5 w-3.5 shrink-0" />
            <span className="min-w-0 break-words whitespace-pre-wrap">
              {item.text || `[${label}]`}
            </span>
          </span>
        )}
        {canShowOriginal && (
          <button
            type="button"
            className={cn(
              'focus-visible:ring-ring absolute top-1 right-1 flex h-6 w-6 items-center justify-center rounded border text-xs font-medium shadow-sm focus-visible:ring-2',
              showOriginal
                ? 'bg-background/90 text-foreground hover:bg-background'
                : 'bg-primary text-primary-foreground'
            )}
            title={`切换为${showOriginal ? '识别文本' : '原文件'}`}
            aria-label={`切换为${showOriginal ? '识别文本' : '原文件'}`}
            aria-pressed={!showOriginal}
            onClick={() => {
              if (!showOriginal && !inlineSource && !resolvedSource && loadState !== 'loading') {
                setLoadState('loading')
                setLoadRequestId((current) => current + 1)
              }
              setShowOriginal((current) => !current)
            }}
          >
            文
          </button>
        )}
      </div>
    </>
  )
}

function MessageMediaContent({
  content,
  emptyLabel,
  media = [],
}: {
  content?: string
  emptyLabel: string
  media?: MaisakaMessageMedia[]
}) {
  const normalizedContent = content ?? ''
  const hasContent = normalizedContent.trim().length > 0
  const hasMedia = media.length > 0

  if (!hasContent && !hasMedia) {
    return (
      <p className="text-foreground/80 text-sm leading-relaxed wrap-break-word whitespace-pre-wrap">
        {emptyLabel}
      </p>
    )
  }

  return (
    <div className="space-y-1.5">
      {hasContent && (
        <p className="text-foreground/80 text-sm leading-relaxed wrap-break-word whitespace-pre-wrap">
          {normalizedContent}
        </p>
      )}
      {hasMedia && (
        <div className="flex flex-wrap gap-2">
          {media.map((item, index) => {
            const mediaKey = buildMessageMediaKey(item, index)
            return <MessageMediaItem key={mediaKey} item={item} />
          })}
        </div>
      )}
    </div>
  )
}

function MessageIngestedCard({
  data,
  onJumpToMessage,
}: {
  data: MessageIngestedEvent
  onJumpToMessage: (messageId: string) => void
}) {
  return (
    <MessageBubble
      name={data.speaker_name}
      time={formatTimestamp(data.timestamp)}
      avatar={<MessageAvatar data={data} kind="ingested" />}
    >
      <ReplyPreviewBlock onJumpToMessage={onJumpToMessage} replyTo={data.reply_to} />
      <MessageMediaContent content={data.content} emptyLabel="[空消息]" media={data.media} />
    </MessageBubble>
  )
}

function MessageSentCard({
  data,
  onJumpToMessage,
}: {
  data: MessageSentEvent
  onJumpToMessage: (messageId: string) => void
}) {
  return (
    <MessageBubble
      name={data.speaker_name || '麦麦'}
      time={formatTimestamp(data.timestamp)}
      avatar={<MessageAvatar data={data} kind="sent" />}
    >
      <ReplyPreviewBlock onJumpToMessage={onJumpToMessage} replyTo={data.reply_to} />
      <MessageMediaContent content={data.content} emptyLabel="[非文本消息]" media={data.media} />
    </MessageBubble>
  )
}

function TimingGateCard({ data }: { data: TimingGateResultEvent }) {
  const actionConfig: Record<
    string,
    { label: string; variant: 'default' | 'secondary' | 'destructive'; icon: typeof ArrowRight }
  > = {
    continue: { label: '继续执行', variant: 'default', icon: ArrowRight },
    wait: { label: '等待', variant: 'secondary', icon: PauseCircle },
    no_action: { label: '不回复', variant: 'destructive', icon: XCircle },
  }
  const config = actionConfig[data.action] ?? actionConfig.continue
  const Icon = config.icon

  return (
    <div className="bg-background flex items-start gap-3 rounded-md border px-3 py-2 shadow-sm">
      <div className="mt-1 flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-amber-500/15 text-amber-500">
        <Timer className="h-3.5 w-3.5" />
      </div>
      <div className="min-w-0 flex-1">
        <div className="mb-1 flex flex-wrap items-center gap-2">
          <span className="text-sm font-medium">反应</span>
          <EventTimestamp timestamp={data.timestamp} durationMs={data.duration_ms} />
          <Badge variant="outline" className="text-xs">
            react
          </Badge>
          <Badge variant={config.variant} className="gap-0.5 text-xs">
            <Icon className="h-2.5 w-2.5" />
            {config.label}
          </Badge>
          <span className="text-muted-foreground text-xs">{formatMs(data.duration_ms)}</span>
        </div>
        {data.content && <CollapsibleText text={data.content} maxLines={3} />}
      </div>
    </div>
  )
}

function ToolCallBadges({ toolCalls }: { toolCalls: MaisakaToolCall[] }) {
  if (toolCalls.length <= 0) {
    return null
  }

  return (
    <div className="mt-2 flex flex-wrap gap-1.5">
      {toolCalls.map((tc: MaisakaToolCall, idx: number) => (
        <Badge key={`${tc.id || tc.name}-${idx}`} variant="secondary" className="gap-1 text-xs">
          <Wrench className="h-2.5 w-2.5" />
          {tc.name}
        </Badge>
      ))}
    </div>
  )
}

interface ReasoningRecordTarget {
  session: string
  stage: string
  stem: string
}

function parsePromptHtmlReasoningTarget(uri: string): ReasoningRecordTarget | null {
  const normalized = uri.trim()
  if (!normalized || typeof window === 'undefined') return null

  let url: URL
  try {
    url = new URL(normalized, window.location.origin)
  } catch {
    return null
  }

  if (
    url.origin !== window.location.origin ||
    url.pathname !== '/api/webui/config/maisaka-prompt-preview'
  ) {
    return null
  }

  const previewPath = url.searchParams.get('path')?.trim() ?? ''
  const parts = previewPath.split('/').filter(Boolean)
  if (parts.length < 3) return null

  const [stage, session, filename] = parts
  const supportedSuffix = ['.html', '.json'].find((suffix) => filename.endsWith(suffix))
  if (!supportedSuffix) return null

  const stem = filename.slice(0, -supportedSuffix.length)
  if (!stage || !session || !stem) return null

  return { stage, session, stem }
}

function isPlannerInterrupted(data: PlannerFinalizedEvent) {
  const content = data.planner?.content?.trim() ?? ''
  return (
    data.interrupted === true ||
    (content.startsWith('Planner ') &&
      data.planner?.prompt_tokens === 0 &&
      data.planner?.completion_tokens === 0 &&
      data.planner?.tool_calls.length === 0)
  )
}

function PlannerInterruptedCard({ data }: { data: PlannerFinalizedEvent }) {
  const planner = data.planner

  return (
    <div className="rounded-md border border-amber-500/35 bg-amber-500/5 px-3 py-2">
      <div className="flex items-center gap-2 text-sm">
        <AlertCircle className="h-4 w-4 shrink-0 text-amber-500" />
        <span className="font-medium">Planner 被新消息打断</span>
        <EventTimestamp startedAt={data.planner_started_at} endedAt={data.planner_ended_at} />
        <Badge variant="outline" className="ml-auto text-xs tabular-nums">
          #{data.cycle_id}
        </Badge>
        {planner && planner.duration_ms > 0 && (
          <span className="text-muted-foreground text-xs">{formatMs(planner.duration_ms)}</span>
        )}
      </div>
      <p className="text-muted-foreground mt-1 text-sm">
        {planner?.content || '收到新消息，已停止当前思考并准备重新决策。'}
      </p>
    </div>
  )
}

function ModelReasoning({ text, durationMs }: { text?: string | null; durationMs: number }) {
  if (!text?.trim()) return null

  return (
    <details className="text-muted-foreground text-xs">
      <summary
        className="hover:text-foreground w-full cursor-pointer"
        data-maisaka-expand
        title="按本次模型请求耗时计算"
      >
        已思考
        {durationMs > 0 &&
          ` ${(durationMs / 1000).toLocaleString('zh-CN', { maximumFractionDigits: 2 })} 秒`}
      </summary>
      <p className="mt-1 border-l-2 pl-3 leading-relaxed wrap-break-word whitespace-pre-wrap">
        {text}
      </p>
    </details>
  )
}

function PlannerResponseCard({ data }: { data: PlannerResponseEvent }) {
  return (
    <div className="flex items-start gap-3">
      <div className="mt-1 flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-emerald-500/15 text-emerald-500">
        <Brain className="h-3.5 w-3.5" />
      </div>
      <div className="min-w-0 flex-1">
        <div className="mb-1 flex flex-wrap items-center gap-2">
          <span className="text-sm font-medium">规划器思考</span>
          <EventTimestamp timestamp={data.timestamp} durationMs={data.duration_ms} />
          <span className="text-muted-foreground text-xs">{formatMs(data.duration_ms)}</span>
          <Badge variant="outline" className="text-xs tabular-nums">
            {data.prompt_tokens}+{data.completion_tokens} tokens
          </Badge>
        </div>
        <ModelReasoning text={data.content} durationMs={data.duration_ms} />
        <ToolCallBadges toolCalls={data.tool_calls} />
      </div>
    </div>
  )
}

function ModelNameBadge({ modelName }: { modelName?: string | null }) {
  if (!modelName) return null

  return (
    <Badge
      variant="outline"
      className="text-muted-foreground max-w-full min-w-0 text-xs font-normal opacity-65"
      title={modelName}
    >
      <span className="max-w-64 truncate">{modelName}</span>
    </Badge>
  )
}

function PlannerFinalizedCard({
  data,
  onOpenReasoning,
}: {
  data: PlannerFinalizedEvent
  onOpenReasoning: (promptHtmlUri: string) => void
}) {
  const planner = data.planner
  const promptHtmlUri = planner?.prompt_html_uri?.trim() ?? ''
  const canOpenReasoning = Boolean(promptHtmlUri && parsePromptHtmlReasoningTarget(promptHtmlUri))

  return (
    <TraceStep data-maisaka-trace-card="true" data-maisaka-planner-card="true" tone="success">
      <div className="space-y-2">
        <div data-maisaka-trace-meta="true" className="flex flex-wrap items-center gap-2">
          <CardTitle className="text-sm font-medium">Planner</CardTitle>
          <ModelNameBadge modelName={planner?.model_name} />
          {data.request && (
            <span className="text-muted-foreground text-xs">
              上下文 {data.request.selected_history_count} 条 / 可用工具 {data.request.tool_count}
            </span>
          )}
          {canOpenReasoning && (
            <Button
              variant="outline"
              size="icon-xs"
              onClick={() => onOpenReasoning(promptHtmlUri)}
              aria-label="查看推理"
              data-maisaka-reasoning-button="true"
              title="在推理过程页查看对应记录"
            >
              <Share className="h-3.5 w-3.5" />
            </Button>
          )}
        </div>

        {/* 没有文本内容时只保留标题行，后面直接跟工具 */}
        {planner && <ModelReasoning text={planner.reasoning} durationMs={planner.duration_ms} />}
        {planner?.content && (
          <div className="space-y-1">
            <CollapsibleText text={planner.content} maxLines={6} className="text-foreground/90" />
          </div>
        )}
      </div>
    </TraceStep>
  )
}

function getValueTypeLabel(value: unknown) {
  if (Array.isArray(value)) return `array(${value.length})`
  if (value === null) return 'null'
  return typeof value
}

function formatToolValue(value: unknown) {
  if (typeof value === 'string') return value
  if (value === undefined) return 'undefined'
  return JSON.stringify(value, null, 2)
}

type DisplayTool = MaisakaFinalizedToolResult & { status?: 'running' | 'pending' }

type MonitorMessage = MessageIngestedEvent | MessageSentEvent
type ReplyToolMessageProps = {
  messages?: Map<string, MonitorMessage>
  onJumpToMessage?: (messageId: string) => void
}

function isReplyFlow(tool: DisplayTool) {
  return tool.tool_name === 'reply' && tool.tool_call_source === 'planner_text'
}

function toolDisplayName(tool: DisplayTool) {
  return isReplyFlow(tool) ? '回复流程' : tool.tool_name || 'unknown'
}

function ReplyFlowDetails({
  tool,
  messages,
  onJumpToMessage,
}: ReplyToolMessageProps & { tool: DisplayTool }) {
  const supplement = tool.reply_supplement
  const plan =
    supplement?.plan && typeof supplement.plan === 'object'
      ? (supplement.plan as Record<string, unknown>)
      : null
  const parts = Array.isArray(plan?.parts) ? (plan.parts as Record<string, unknown>[]) : []
  const quoteId = typeof plan?.msg_id === 'string' ? plan.msg_id : ''
  const messageLink = (id: string) => (
    <button
      type="button"
      className="text-primary text-left hover:underline"
      onClick={() => onJumpToMessage?.(id)}
    >
      {messages?.get(id)?.speaker_name || `消息 #${id}`}
      {messages?.get(id)?.content && ` · ${messages.get(id)?.content}`}
    </button>
  )
  return (
    <div className="space-y-3">
      <div className="border-muted-foreground/30 bg-muted/40 space-y-1.5 rounded-r-md border-l-2 px-3 py-2">
        <div className="text-muted-foreground flex flex-wrap items-center gap-2 text-xs font-medium">
          <span>回复补充器</span>
          <ModelNameBadge
            modelName={
              typeof supplement?.model_name === 'string' ? supplement.model_name : undefined
            }
          />
          <ToolFullJsonBlock tool={tool} />
        </div>
        {plan ? (
          <>
            <div className="text-xs leading-5">
              <span className="text-muted-foreground">回复目标：</span>
              {quoteId ? messageLink(quoteId) : '未指定特定消息'}
            </div>
            <ol className="space-y-2 text-xs">
              {parts.map((part, index) => {
                const source = String(part.source ?? '')
                const pictureIndex = Number(part.index ?? 0)
                const media =
                  part.type === 'pic'
                    ? messages?.get(source)?.media?.filter((item) => item.kind === 'image')[
                        pictureIndex
                      ]
                    : undefined
                return (
                  <li key={index} className="flex items-start gap-2">
                    <span className="text-muted-foreground w-4 shrink-0 leading-5 tabular-nums">
                      {index + 1}
                    </span>
                    <div className="min-w-0 space-y-1 leading-5 break-words">
                      {part.type === 'reply' ? (
                        '回复正文'
                      ) : part.type === 'at' ? (
                        <>@ {messageLink(String(part.msg_id))}</>
                      ) : part.type === 'emoji' ? (
                        `表情包 · 候选 #${part.index}`
                      ) : part.type === 'pic' ? (
                        <>
                          <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5">
                            <span>图片</span>
                            <span className="tabular-nums">第 {pictureIndex + 1} 张</span>
                            <span>
                              {source.startsWith('tool_result:')
                                ? `工具返回图片（${source}）`
                                : messageLink(source)}
                            </span>
                          </div>
                          {media && (
                            <MessageMediaItem item={{ ...media, default_original: true }} />
                          )}
                        </>
                      ) : (
                        `未知编排项：${String(part.type)}`
                      )}
                    </div>
                  </li>
                )
              })}
            </ol>
          </>
        ) : (
          <p className="text-muted-foreground text-xs">
            {supplement?.status === 'failed'
              ? `编排失败：${String(supplement.error)}`
              : '本条记录未保存补充编排详情。'}
          </p>
        )}
        {plan?.plugin_options &&
        typeof plan.plugin_options === 'object' &&
        Object.keys(plan.plugin_options).length > 0 ? (
          <div className="space-y-1 text-xs">
            <div className="text-muted-foreground">选用的插件回复扩展</div>
            {Object.entries(plan.plugin_options).map(([name, parameters]) => (
              <div key={name} className="flex items-baseline gap-2">
                <span className="text-muted-foreground shrink-0">{name}：</span>
                <span className="min-w-0 break-words whitespace-pre-wrap">
                  {formatToolValue(parameters)}
                </span>
              </div>
            ))}
          </div>
        ) : null}
      </div>
      <p className="text-sm leading-6 break-words whitespace-pre-wrap">
        {tool.reply_text || tool.error_message || '尚未记录回复内容。'}
      </p>
    </div>
  )
}

/** 已发送内容优先取结构化 reply_text，旧记录则从回执摘要里截出引号内正文。 */
function extractSentReply(tool: DisplayTool): string {
  if (tool.reply_text?.trim()) return tool.reply_text.trim()
  const matched = /发送了回复"([\s\S]*)"\s*$/.exec(tool.summary ?? '')
  return matched?.[1]?.trim() ?? ''
}

/** reply 结果：发出去的话放在最前，状态只用一盏灯表示，不再重复文字。 */
function ReplySentLine({ tool }: { tool: DisplayTool }) {
  const sent = extractSentReply(tool)
  const failed = !tool.success
  const reason = tool.error_message || tool.summary || '未返回失败原因'
  return (
    <div className="flex flex-wrap items-start gap-x-2 gap-y-1">
      <div className="flex min-w-0 flex-1 items-start gap-2">
        <span className="mt-1.5 flex shrink-0">
          <StatusLight status={failed ? 'error' : 'on'} label={failed ? '未送达' : '发送成功'} />
        </span>
        <p
          className={cn(
            'min-w-0 text-[15px] leading-5 font-medium break-words whitespace-pre-wrap',
            failed && 'text-destructive'
          )}
        >
          {failed ? sent || '回复未发出' : sent || tool.summary || '未返回结果摘要。'}
        </p>
      </div>
      <ToolFullJsonBlock tool={tool} />
      {failed && (
        <p className="text-destructive w-full pl-4 text-xs break-words">未送达 · {reason}</p>
      )}
    </div>
  )
}

function ReplyToolArguments({
  tool,
  messages,
  onJumpToMessage,
}: ReplyToolMessageProps & {
  tool: DisplayTool
}) {
  const args = tool.tool_args ?? {}
  const messageId = String(args.msg_id ?? '')
  const message = messages?.get(messageId)
  const atTargets = Array.isArray(args.attach_at) ? args.attach_at : []
  const pictures = Array.isArray(args.attach_pic) ? args.attach_pic : []
  const intentLabels: Record<string, string> = {
    focus: '表达重点',
    reply_act: '回复目的',
    scene: '场景',
    tone: '语气',
    prefer: '偏好',
    avoid: '避免',
  }
  const chatAnalysisText = typeof args.chat_anlyze === 'string' ? args.chat_anlyze.trim() : ''
  const replyStyle = typeof args.reply_style === 'string' ? args.reply_style.trim() : ''
  const handledArguments = new Set([
    'msg_id',
    'attach_at',
    'attach_pic',
    'expression_intent',
    'chat_anlyze',
    'reply_style',
    'set_quote',
  ])
  const sentText = extractSentReply(tool)
  // 被回复的原话和发出的话相同时只显示一次。
  const quoteText = message?.content && message.content.trim() !== sentText ? message.content : ''
  const extraArgs = Object.entries(args).filter(([name]) => !handledArguments.has(name))
  const [basisOpen, setBasisOpen] = useState(false)

  return (
    // 内边距交给 DataPanel 的主题默认值，避免内容贴到粗描边上。
    <DataPanel className="space-y-1.5 text-xs">
      <div className="flex flex-wrap items-center gap-1.5 empty:hidden">
        {messageId && (
          <Button
            type="button"
            variant="ghost"
            size="xs"
            className="max-w-full min-w-0 flex-1 basis-60 justify-start gap-1.5 font-normal"
            title={`跳转到消息 #${messageId}`}
            onClick={() => onJumpToMessage?.(messageId)}
          >
            <span className="text-muted-foreground shrink-0">↳ 回复</span>
            {message?.speaker_name && (
              <span className="shrink-0 font-medium">{message.speaker_name}</span>
            )}
            <span className="text-muted-foreground shrink-0 font-mono text-xs">#{messageId}</span>
            {quoteText && (
              <span className="text-muted-foreground min-w-0 truncate">{quoteText}</span>
            )}
          </Button>
        )}
        {atTargets.map((target, index) => {
          const targetId = String(target)
          return (
            <Button
              key={`${targetId}-${index}`}
              type="button"
              variant="link"
              size="xs"
              title={`跳转到目标消息 #${targetId}`}
              onClick={() => onJumpToMessage?.(targetId)}
            >
              @{messages?.get(targetId)?.speaker_name || `消息 #${targetId} 的发送者`}
            </Button>
          )
        })}
        {args.set_quote === true && <Badge variant="outline">引用</Badge>}
      </div>
      {!tool.status && <ReplySentLine tool={tool} />}
      {(args.expression_intent != null || chatAnalysisText || replyStyle) && (
        <FoldSection title="回复依据" open={basisOpen} onOpenChange={setBasisOpen}>
          <div className="space-y-2 pt-1.5 leading-6">
            {replyStyle && (
              <div className="space-y-1">
                <div className="text-muted-foreground">表达力度</div>
                <p className="leading-6 break-words whitespace-pre-wrap">{replyStyle}</p>
              </div>
            )}
            {chatAnalysisText && (
              <div className="space-y-1">
                <div className="text-muted-foreground">对话分析</div>
                <p className="leading-6 break-words whitespace-pre-wrap">{chatAnalysisText}</p>
              </div>
            )}
            {args.expression_intent != null && (
              <div className="space-y-1">
                <div className="text-muted-foreground">表达倾向</div>
                <div className="space-y-0.5 leading-6 break-words whitespace-pre-wrap">
                  {typeof args.expression_intent === 'object' &&
                  !Array.isArray(args.expression_intent)
                    ? Object.entries(args.expression_intent).map(([name, value]) => (
                        <div key={name}>
                          <span className="text-muted-foreground">
                            {intentLabels[name] ?? name}：
                          </span>
                          {Array.isArray(value)
                            ? value.map(formatToolValue).join('、')
                            : formatToolValue(value)}
                        </div>
                      ))
                    : formatToolValue(args.expression_intent)}
                </div>
              </div>
            )}
          </div>
        </FoldSection>
      )}
      {pictures.length > 0 && (
        <div className="space-y-1.5">
          <span className="text-muted-foreground">附加图片</span>
          <div className="flex flex-wrap items-start gap-2">
            {pictures.map((picture, index) => {
              if (!picture || typeof picture !== 'object') {
                return <ToolArgumentBlock key={index} name="图片" value={picture} />
              }
              const reference = picture as Record<string, unknown>
              const sourceId = String(reference.msg_id ?? '')
              const imageIndex = Number(reference.index ?? 0)
              const sourceMessage = messages?.get(sourceId)
              // 工具 index 是图片序号，监控媒体的 index 则是原始消息组件序号。
              const media = sourceMessage?.media?.filter((item) => item.kind === 'image')[
                imageIndex
              ]
              return (
                <div key={index} className="max-w-sm space-y-1 rounded-md border p-2">
                  {sourceId ? (
                    <button
                      type="button"
                      className="text-primary hover:underline"
                      title="跳转到图片来源消息"
                      onClick={() => onJumpToMessage?.(sourceId)}
                    >
                      {sourceMessage?.speaker_name || `消息 #${sourceId}`} · 第 {imageIndex + 1}{' '}
                      张图片
                    </button>
                  ) : (
                    <p className="break-all">工具媒体：{String(reference.media_index ?? '')}</p>
                  )}
                  {media && <MessageMediaItem item={{ ...media, default_original: true }} />}
                  {sourceId && !media && (
                    <p className="text-muted-foreground">图片不在当前监控记录中</p>
                  )}
                </div>
              )
            })}
          </div>
        </div>
      )}
      {extraArgs.map(([name, value]) => (
        <div key={name} className="flex items-baseline gap-2 leading-5">
          <span className="text-muted-foreground shrink-0">{name}：</span>
          <span className="min-w-0 break-words whitespace-pre-wrap">{formatToolValue(value)}</span>
        </div>
      ))}
    </DataPanel>
  )
}

const TOOL_PARAMETER_CLASS_NAME =
  'border-border text-muted-foreground inline-flex max-w-full min-w-0 items-center gap-1.5 rounded-md border bg-transparent px-2 py-1 font-mono text-xs'

function ToolArgumentBlock({ name, value }: { name: string; value: unknown }) {
  const formattedValue = formatToolValue(value)
  const inlineValue = formattedValue.replace(/\s+/g, ' ')

  return (
    <div
      className={TOOL_PARAMETER_CLASS_NAME}
      title={`${name} (${getValueTypeLabel(value)}): ${formattedValue}`}
    >
      <span className="shrink-0">{name}</span>
      <span className="shrink-0">=</span>
      <span className="max-w-72 min-w-0 truncate">{inlineValue}</span>
    </div>
  )
}

function ToolFullJsonBlock({
  tool,
}: {
  tool: {
    duration_ms: number
    error_message?: string
    prompt_html_uri?: string
    success: boolean
    summary: string
    tool_args: Record<string, unknown>
    tool_call_id: string
    tool_call_source?: string
    tool_call_source_label?: string
    tool_name: string
  }
}) {
  const [expanded, setExpanded] = useState(false)
  const payload = {
    tool_call_id: tool.tool_call_id,
    tool_name: tool.tool_name,
    tool_args: tool.tool_args,
    success: tool.success,
    error_message: tool.error_message || undefined,
    duration_ms: tool.duration_ms,
    summary: tool.summary,
    prompt_html_uri: tool.prompt_html_uri,
    tool_call_source: tool.tool_call_source,
    tool_call_source_label: tool.tool_call_source_label,
  }

  return (
    <>
      <button
        type="button"
        className="text-muted-foreground hover:text-foreground ml-auto flex h-6 cursor-pointer list-none items-center gap-1 px-1.5 text-xs"
        title="完整调用 JSON"
        data-maisaka-expand="true"
        aria-expanded={expanded}
        onClick={() => setExpanded((value) => !value)}
      >
        <ChevronRight
          className={cn('h-2.5 w-2.5 shrink-0 transition-transform', expanded && 'rotate-90')}
        />
        <span>JSON</span>
      </button>
      {expanded && (
        <pre className="bg-background/60 text-muted-foreground w-full min-w-0 basis-full rounded-md border px-2.5 py-1.5 font-mono text-xs leading-4 break-words whitespace-pre-wrap">
          {JSON.stringify(payload, null, 2)}
        </pre>
      )}
    </>
  )
}

function ToolResultImage({
  image,
}: {
  image: NonNullable<MaisakaFinalizedToolResult['images']>[number]
}) {
  const [failed, setFailed] = useState(false)

  // 加载、成功和失败使用同一尺寸，避免屏外缩略图重新加载时改变整行高度。
  const frameClassName = 'h-48 w-48 max-w-full shrink-0 rounded-md border bg-muted/20'
  if (failed || image.error || !image.thumbnail_url) {
    return (
      <span
        className={cn(
          frameClassName,
          'text-muted-foreground flex items-center justify-center gap-1.5 p-3 text-xs'
        )}
        title={image.label}
      >
        <ImageOff className="h-3.5 w-3.5 shrink-0" />
        {image.error || '图片读取失败'}
      </span>
    )
  }

  return (
    <img
      src={image.thumbnail_url}
      alt={image.label}
      title={image.label}
      loading="lazy"
      decoding="async"
      referrerPolicy="no-referrer"
      className={cn(frameClassName, 'object-contain')}
      onError={() => setFailed(true)}
    />
  )
}

function ToolResultImages({ images }: { images: MaisakaFinalizedToolResult['images'] }) {
  if (!images?.length) return null

  return (
    <div className="flex flex-wrap items-start gap-2 pt-1" aria-label="工具返回图片">
      {images.map((image, index) => (
        <ToolResultImage key={index} image={image} />
      ))}
    </div>
  )
}

/** 倒计时只刷新等待条目，避免每秒重绘整个时间线。 */
function WaitToolLabel({
  args,
  waitUntil,
  pending = false,
}: {
  args?: Record<string, unknown>
  waitUntil?: number
  pending?: boolean
}) {
  const timedWaitUntil = args?.seconds === undefined ? undefined : waitUntil
  const [now, setNow] = useState(() => Date.now() / 1000)
  useEffect(() => {
    if (timedWaitUntil === undefined) return
    const timer = window.setInterval(() => setNow(Date.now() / 1000), 1000)
    return () => window.clearInterval(timer)
  }, [timedWaitUntil])
  const remaining =
    timedWaitUntil === undefined ? undefined : Math.max(0, Math.ceil(timedWaitUntil - now))
  const completed = remaining === 0 || (remaining === undefined && !pending)
  return (
    <span className="inline-flex items-center gap-2">
      <Hourglass
        className={cn(
          'h-4 w-4 text-teal-500',
          remaining !== undefined && remaining > 0 && 'animate-spin'
        )}
        style={{ animationDuration: '3s' }}
      />
      <span>
        {completed
          ? formatWaitToolText(args, true)
          : remaining === undefined
            ? formatWaitToolText(args)
            : `等待 ${remaining} 秒`}
      </span>
    </span>
  )
}

function ToolDiscoveryBlock({ tools }: { tools: DisplayTool[] }) {
  if (!tools.some((tool) => tool.newly_discovered_tool_names?.length)) return null
  return (
    <TooltipProvider>
      <div className="flex flex-wrap gap-2">
        {tools.flatMap((tool) =>
          (tool.newly_discovered_tool_names ?? []).map((name) => (
            <Tooltip key={`${tool.tool_call_id}-${name}`}>
              <TooltipTrigger asChild>
                <button type="button" className={TOOL_PARAMETER_CLASS_NAME}>
                  {name}
                </button>
              </TooltipTrigger>
              <TooltipContent side="top" className="max-h-80 max-w-xl overflow-y-auto p-3 text-xs">
                <p className="mb-2">搜索关键词：{String(tool.tool_args.query ?? '')}</p>
                <pre className="font-mono break-words whitespace-pre-wrap">
                  {typeof tool.detail === 'string'
                    ? tool.detail
                    : JSON.stringify(
                        tool.detail ?? {
                          matched_tool_names: tool.matched_tool_names,
                          newly_discovered_tool_names: tool.newly_discovered_tool_names,
                          summary: tool.summary,
                        },
                        null,
                        2
                      )}
                </pre>
              </TooltipContent>
            </Tooltip>
          ))
        )}
      </div>
    </TooltipProvider>
  )
}

function PlannerToolResultCard({
  tool,
  index,
  hideHeader = false,
  waitUntil,
  onOpenReasoning,
  messages,
  onJumpToMessage,
}: ReplyToolMessageProps & {
  tool: DisplayTool
  index: number
  /** 单个工具时名称、耗时与推理入口已合并到卡片标题行 */
  hideHeader?: boolean
  waitUntil?: number
  onOpenReasoning: (promptHtmlUri: string) => void
}) {
  const argumentEntries = Object.entries(tool.tool_args ?? {})
  const statusText =
    tool.status === 'running'
      ? '执行中'
      : tool.status === 'pending'
        ? '等待执行'
        : tool.success
          ? '执行成功'
          : '执行失败'
  const promptHtmlUri = tool.prompt_html_uri?.trim() ?? ''
  const canOpenReasoning = Boolean(promptHtmlUri && parsePromptHtmlReasoningTarget(promptHtmlUri))

  const isToolSearch = tool.tool_name === 'tool_search'
  if (isWaitTool(tool.tool_name)) {
    if (hideHeader) return <ToolResultImages images={tool.images} />
    return (
      <div
        ref={activeToolRef(tool.tool_call_id)}
        data-maisaka-active-tool={tool.tool_call_id}
        className="space-y-1.5"
      >
        <div data-maisaka-trace-meta="true" className="flex flex-wrap items-center gap-1.5">
          <span className="text-foreground text-sm font-medium">
            <WaitToolLabel
              key={waitUntil}
              args={tool.tool_args}
              waitUntil={waitUntil}
              pending={Boolean(tool.status)}
            />
          </span>
          <EventTimestamp startedAt={tool.started_at} />
          <span className="text-muted-foreground ml-auto text-xs tabular-nums">#{index + 1}</span>
          {canOpenReasoning && (
            <Button
              variant="outline"
              size="icon-xs"
              onClick={() => onOpenReasoning(promptHtmlUri)}
              aria-label="查看推理"
              data-maisaka-reasoning-button="true"
              title="查看这个工具对应的推理"
            >
              <Share className="h-3.5 w-3.5" />
            </Button>
          )}
        </div>
        <ToolResultImages images={tool.images} />
      </div>
    )
  }

  return (
    <div
      ref={!hideHeader && tool.status === 'running' ? activeToolRef(tool.tool_call_id) : undefined}
      data-maisaka-active-tool={
        !hideHeader && tool.status === 'running' ? tool.tool_call_id : undefined
      }
      className="space-y-1.5"
    >
      {tool.session_name && (
        <div className="text-muted-foreground text-xs" title={tool.session_id}>
          目标聊天：{tool.session_name}
        </div>
      )}
      {!hideHeader && (
        <div data-maisaka-trace-meta="true" className="flex flex-wrap items-center gap-1.5">
          <span
            className={cn(
              'text-foreground text-sm font-semibold',
              !isReplyFlow(tool) && 'font-mono'
            )}
          >
            {toolDisplayName(tool)}
          </span>
          <EventTimestamp startedAt={tool.started_at} endedAt={tool.ended_at} />
          <ModelNameBadge modelName={tool.model_name} />
          {tool.status && (
            <Badge variant="secondary" className="h-5 px-1.5 text-xs">
              {statusText}
            </Badge>
          )}
          {!tool.status && !tool.success && (
            <>
              <XCircle className="h-3.5 w-3.5 text-red-500" />
              <Badge variant="destructive" className="h-5 px-1.5 text-xs">
                {statusText}
              </Badge>
            </>
          )}
          {tool.duration_ms > 0 && (
            <span className="text-muted-foreground text-xs font-normal tabular-nums opacity-65">
              {formatMs(tool.duration_ms)}
            </span>
          )}
          <span className="text-muted-foreground ml-auto text-xs tabular-nums">#{index + 1}</span>
          {canOpenReasoning && (
            <Button
              variant="outline"
              size="icon-xs"
              onClick={() => onOpenReasoning(promptHtmlUri)}
              aria-label="查看推理"
              data-maisaka-reasoning-button="true"
              title="查看这个工具对应的推理"
            >
              <Share className="h-3.5 w-3.5" />
            </Button>
          )}
        </div>
      )}

      <div className="space-y-1.5">
        {tool.tool_name === 'subagent' && (
          <button
            type="button"
            className="text-primary flex items-center gap-1 text-xs hover:underline"
            onClick={() => openSubagentPanel(tool.tool_call_id)}
            title="在右侧栏查看这个子代理的运行过程"
          >
            <Bot className="h-3 w-3" />
            查看子代理运行过程
          </button>
        )}
        {isReplyFlow(tool) && (
          <ReplyFlowDetails tool={tool} messages={messages} onJumpToMessage={onJumpToMessage} />
        )}
        {tool.tool_name === 'reply' && !isReplyFlow(tool) && (
          <ReplyToolArguments tool={tool} messages={messages} onJumpToMessage={onJumpToMessage} />
        )}
        {isToolSearch && !tool.status && tool.success && <ToolDiscoveryBlock tools={[tool]} />}
        {((!isToolSearch && tool.tool_name !== 'reply' && argumentEntries.length > 0) ||
          (!tool.status && !tool.success && tool.error_message)) && (
          <div className="flex flex-wrap items-center gap-1.5">
            {!isToolSearch &&
              tool.tool_name !== 'reply' &&
              argumentEntries.map(([name, value]) => (
                <ToolArgumentBlock key={name} name={name} value={value} />
              ))}
            {!tool.status && <ToolFullJsonBlock tool={tool} />}
          </div>
        )}

        {!tool.status &&
          !isReplyFlow(tool) &&
          tool.tool_name !== 'reply' &&
          (!isToolSearch || !tool.success) && (
            <div className="flex flex-wrap items-baseline gap-x-1.5 font-normal opacity-65">
              <span className="text-muted-foreground shrink-0 text-xs leading-4">执行结果</span>
              <p className="text-muted-foreground min-w-0 flex-1 text-xs leading-4 break-words whitespace-pre-wrap">
                {tool.summary || '未返回结果摘要。'}
              </p>
            </div>
          )}
        <ToolResultImages images={tool.images} />
      </div>
    </div>
  )
}

function PlannerToolCallsBlock({
  data,
  isProgress,
  onOpenReasoning,
  messages,
  onJumpToMessage,
  waitUntil,
}: ReplyToolMessageProps & {
  data: PlannerFinalizedEvent
  isProgress: boolean
  waitUntil?: number
  onOpenReasoning: (promptHtmlUri: string) => void
}) {
  const toolCalls = data.planner?.tool_calls ?? []
  const tools = data.tools ?? []
  const completedTools = new Map(tools.map((tool) => [tool.tool_call_id, tool]))
  const displayTools: DisplayTool[] = isProgress
    ? toolCalls.map(
        (toolCall) =>
          completedTools.get(toolCall.id) ?? {
            tool_call_id: toolCall.id,
            tool_name: toolCall.name,
            tool_args: toolCall.arguments ?? {},
            tool_call_source: toolCall.source,
            tool_call_source_label: toolCall.source_label,
            success: true,
            duration_ms: 0,
            summary: '',
            status: data.active_tool_call_id === toolCall.id ? 'running' : 'pending',
          }
      )
    : tools.length > 0
      ? tools
      : toolCalls.map((toolCall) => ({
          tool_call_id: toolCall.id,
          tool_name: toolCall.name,
          tool_args: toolCall.arguments ?? {},
          tool_call_source: toolCall.source,
          tool_call_source_label: toolCall.source_label,
          success: true,
          duration_ms: 0,
          summary: '',
        }))
  const isFinishTool = (toolName?: string) => toolName?.trim().toLowerCase() === 'finish'
  const finishTools = displayTools.filter((tool) => isFinishTool(tool.tool_name))
  const regularTools = displayTools.filter(
    (tool) => !isFinishTool(tool.tool_name) || tool.status || tool.images?.length
  )
  const plannerStopped =
    finishTools.some((tool) => !tool.status) ||
    data.final_state.end_reason === 'tool_stop_after_execution'
  const singleTool = regularTools.length === 1 ? regularTools[0] : null
  const singleToolIsWait = Boolean(singleTool && isWaitTool(singleTool.tool_name))
  const singleToolPromptHtmlUri = singleTool?.prompt_html_uri?.trim() ?? ''
  const canOpenSingleToolReasoning = Boolean(
    singleToolPromptHtmlUri && parsePromptHtmlReasoningTarget(singleToolPromptHtmlUri)
  )

  if (displayTools.length <= 0) {
    return null
  }

  if (regularTools.length <= 0 && finishTools.length > 0 && plannerStopped) {
    return (
      <div className="rounded-md border border-emerald-500/30 bg-emerald-500/5 px-3 py-2">
        <div className="flex items-center gap-2 text-sm">
          <CheckCircle2 className="h-4 w-4 shrink-0 text-emerald-500" />
          <span className="font-medium">本轮思考暂时结束</span>
          <EventTimestamp
            startedAt={finishTools[0]?.started_at}
            endedAt={finishTools[0]?.ended_at}
          />
          <span className="text-muted-foreground">等待新的消息。</span>
        </div>
      </div>
    )
  }

  return (
    <TraceStep data-maisaka-trace-card="true" tone="tool">
      <div
        ref={
          singleTool &&
          (singleTool.status === 'running' ||
            (singleToolIsWait && data.final_state.agent_state === 'wait'))
            ? activeToolRef(singleTool.tool_call_id)
            : undefined
        }
        data-maisaka-active-tool={
          singleTool &&
          (singleTool.status === 'running' ||
            (singleToolIsWait && data.final_state.agent_state === 'wait'))
            ? singleTool.tool_call_id
            : undefined
        }
        className="space-y-2"
      >
        <div data-maisaka-trace-meta="true" className="flex flex-wrap items-center gap-2">
          {!singleToolIsWait && (
            <ToolGlyph name={singleTool?.tool_name} className="h-4 w-4 text-teal-500" />
          )}
          <CardTitle
            className={cn(
              'text-sm font-semibold',
              !singleToolIsWait && !regularTools.some(isReplyFlow) && 'font-mono'
            )}
          >
            {singleToolIsWait ? (
              <WaitToolLabel
                key={waitUntil}
                args={singleTool?.tool_args}
                waitUntil={waitUntil}
                pending={Boolean(singleTool?.status)}
              />
            ) : (
              regularTools.map(toolDisplayName).join('、')
            )}
          </CardTitle>
          <ModelNameBadge modelName={singleTool?.model_name} />
          {singleTool && !singleTool.status && (
            <EventTimestamp
              startedAt={singleTool.started_at}
              endedAt={singleToolIsWait ? undefined : singleTool.ended_at}
            />
          )}
          {singleTool?.status && (
            <Badge variant="secondary" className="px-1.5 text-xs">
              {singleTool.status === 'running' ? '执行中' : '等待执行'}
            </Badge>
          )}
          {singleTool && !singleTool.status && !singleTool.success && (
            <Badge variant="destructive" className="px-1.5 text-xs">
              执行失败
            </Badge>
          )}
          {singleTool && !singleToolIsWait && singleTool.duration_ms > 0 && (
            <span className="text-muted-foreground text-xs font-normal tabular-nums opacity-65">
              {formatMs(singleTool.duration_ms)}
            </span>
          )}
          {!singleTool && (
            <Badge variant="secondary" className="ml-auto text-xs tabular-nums">
              {regularTools.length} 个
            </Badge>
          )}
          {canOpenSingleToolReasoning && (
            <Button
              variant="outline"
              size="icon-xs"
              className="ml-auto"
              onClick={() => onOpenReasoning(singleToolPromptHtmlUri)}
              aria-label="查看推理"
              data-maisaka-reasoning-button="true"
              title="查看这个工具对应的推理"
            >
              <Share className="h-3.5 w-3.5" />
            </Button>
          )}
        </div>
        {plannerStopped && (
          <div className="flex items-center gap-2 rounded-md border border-emerald-500/30 bg-emerald-500/5 px-2.5 py-1.5 text-xs">
            <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-emerald-500" />
            <span className="font-medium">本轮思考暂时结束</span>
            <span className="text-muted-foreground">等待新的消息。</span>
          </div>
        )}
        {(!singleToolIsWait || Boolean(singleTool?.images?.length)) && (
          <div className="space-y-2">
            {regularTools.map((tool, idx) => (
              <div key={`${tool.tool_call_id || tool.tool_name}-${idx}`} className="space-y-2">
                {idx > 0 && <Separator />}
                <PlannerToolResultCard
                  messages={messages}
                  onJumpToMessage={onJumpToMessage}
                  tool={tool}
                  index={idx}
                  hideHeader={Boolean(singleTool)}
                  waitUntil={isWaitTool(tool.tool_name) ? waitUntil : undefined}
                  onOpenReasoning={onOpenReasoning}
                />
              </div>
            ))}
          </div>
        )}
      </div>
    </TraceStep>
  )
}

function PlannerNativeToolCallsBlock({ data }: { data: PlannerFinalizedEvent }) {
  const nativeToolCalls = data.planner?.native_tool_calls ?? []
  if (nativeToolCalls.length <= 0) {
    return null
  }

  return (
    <TraceStep data-maisaka-trace-card="true" tone="tool">
      <div className="space-y-2">
        <div data-maisaka-trace-meta="true" className="flex items-center gap-2">
          <Globe2 className="h-4 w-4 text-sky-500" />
          <CardTitle className="text-sm font-medium">Provider 原生工具</CardTitle>
          <span className="text-muted-foreground text-xs opacity-65">推理区间</span>
          <EventTimestamp startedAt={data.planner_started_at} endedAt={data.planner_ended_at} />
          <Badge variant="secondary" className="ml-auto text-xs tabular-nums">
            {nativeToolCalls.length} 次
          </Badge>
        </div>
        <div className="space-y-2">
          {nativeToolCalls.map((toolCall, index) => (
            <div
              key={`${toolCall.call_id || toolCall.tool_type}-${index}`}
              className="bg-muted/20 space-y-1 rounded-md border px-2.5 py-2"
            >
              <div className="flex flex-wrap items-center gap-1.5">
                <span
                  className={cn(
                    'text-sm font-semibold',
                    toolCall.tool_type !== 'web_search' && 'font-mono'
                  )}
                >
                  {toolCall.tool_type === 'web_search' ? '联网搜索' : toolCall.tool_type}
                </span>
                {toolCall.action_type && (
                  <Badge variant="outline" className="text-xs">
                    {toolCall.action_type}
                  </Badge>
                )}
                {toolCall.status && (
                  <Badge variant="outline" className="text-xs">
                    {toolCall.status}
                  </Badge>
                )}
                {toolCall.source_count > 0 && (
                  <span className="text-muted-foreground ml-auto text-xs tabular-nums">
                    来源 {toolCall.source_count} 个
                  </span>
                )}
              </div>
              {toolCall.details.length > 0 ? (
                toolCall.details.map((detail, detailIndex) => (
                  <p
                    key={`${toolCall.call_id || index}-detail-${detailIndex}`}
                    className="text-foreground/80 text-xs break-words"
                  >
                    {detail}
                  </p>
                ))
              ) : (
                <p className="text-muted-foreground text-xs">供应商未返回查询详情。</p>
              )}
            </div>
          ))}
        </div>
      </div>
    </TraceStep>
  )
}

function ToolExecutionCard({ data }: { data: ToolExecutionEvent }) {
  return (
    <div className="flex items-start gap-3">
      <div
        className={cn(
          'mt-1 flex h-7 w-7 shrink-0 items-center justify-center rounded-full',
          data.success ? 'bg-teal-500/15 text-teal-500' : 'bg-red-500/15 text-red-500'
        )}
      >
        <Wrench className="h-3.5 w-3.5" />
      </div>
      <div className="min-w-0 flex-1">
        <div className="mb-1 flex flex-wrap items-center gap-2">
          <span className="font-mono text-sm font-medium">{data.tool_name}</span>
          <EventTimestamp timestamp={data.timestamp} durationMs={data.duration_ms} />
          {data.success ? (
            <CheckCircle2 className="h-3.5 w-3.5 text-teal-500" />
          ) : (
            <XCircle className="h-3.5 w-3.5 text-red-500" />
          )}
          <span className="text-muted-foreground text-xs">{formatMs(data.duration_ms)}</span>
        </div>
        {Object.keys(data.tool_args).length > 0 && (
          <div className="text-muted-foreground bg-muted/50 mb-1 rounded px-2 py-1 font-mono text-xs break-all whitespace-pre-wrap">
            {JSON.stringify(data.tool_args, null, 2)}
          </div>
        )}
        {data.result_summary && (
          <CollapsibleText
            text={data.result_summary}
            maxLines={3}
            className="text-muted-foreground"
          />
        )}
      </div>
    </div>
  )
}

// ─── 可折叠文本组件 ────────────────────────────────────────────

function CollapsibleText({
  text,
  maxLines = 4,
  className,
}: {
  text: string
  maxLines?: number
  className?: string
}) {
  const [expanded, setExpanded] = useState(false)
  const lines = text.split('\n')
  const needsCollapse = lines.length > maxLines

  if (!needsCollapse || expanded) {
    return (
      <div className="relative">
        <p className={cn('text-sm leading-relaxed wrap-break-word whitespace-pre-wrap', className)}>
          {text}
        </p>
        {needsCollapse && (
          <button
            onClick={() => setExpanded(false)}
            className="text-primary mt-1 flex items-center gap-0.5 text-xs hover:underline"
          >
            <ChevronDown className="h-3 w-3" /> 收起
          </button>
        )}
      </div>
    )
  }

  return (
    <div>
      <p className={cn('text-sm leading-relaxed wrap-break-word whitespace-pre-wrap', className)}>
        {lines.slice(0, maxLines).join('\n')}
      </p>
      <button
        onClick={() => setExpanded(true)}
        className="text-primary mt-1 flex items-center gap-0.5 text-xs hover:underline"
      >
        <ChevronRight className="h-3 w-3" /> 展开全部 ({lines.length} 行)
      </button>
    </div>
  )
}

// ─── 回复器响应卡片 ──────────────────────────────────────────

function ReplierResponseCard({ data }: { data: ReplierResponseEvent }) {
  return (
    <TraceStep data-maisaka-trace-card="true" tone="tool">
      <div className="space-y-2">
        <div data-maisaka-trace-meta="true" className="flex items-center gap-2">
          <Bot className="h-4 w-4 text-purple-500" />
          <CardTitle className="text-sm font-medium">回复器响应</CardTitle>
          <Badge variant="outline" className="ml-auto text-xs font-normal">
            {formatMs(data.duration_ms)}
          </Badge>
          {data.success ? (
            <Badge variant="secondary" className="gap-1 text-xs">
              <CheckCircle2 className="h-3 w-3" /> 成功
            </Badge>
          ) : (
            <Badge variant="destructive" className="gap-1 text-xs">
              <XCircle className="h-3 w-3" /> 失败
            </Badge>
          )}
          <EventTimestamp timestamp={data.timestamp} durationMs={data.duration_ms} />
        </div>
        {data.content && (
          <CollapsibleText text={data.content} maxLines={6} className="text-foreground/90" />
        )}
        <ModelReasoning text={data.reasoning} durationMs={data.duration_ms} />
        {(data.prompt_tokens > 0 || data.completion_tokens > 0) && (
          <div className="text-muted-foreground mt-1 flex gap-3 text-xs">
            {data.model_name && <span>{data.model_name}</span>}
            <span>输入: {data.prompt_tokens}</span>
            <span>输出: {data.completion_tokens}</span>
            <span>总计: {data.total_tokens}</span>
          </div>
        )}
      </div>
    </TraceStep>
  )
}

// 常规流程提示不占时间线行；实际消息、思考轮次和上下文裁切已有独立展示。
const HIDDEN_FLOW_STEPS = new Set([
  'planner.requested',
  'wait.completed',
  'cycle.finishing',
  'messages.merged',
  'cycle.started',
])

/** 普通流程节点用横线和右侧文字分隔，异常与轮次结果保留完整说明。 */
function FlowStepRow({
  title,
  detail,
  timestamp,
  warning = false,
  compact = false,
  twoLine = false,
}: {
  title: string
  detail: string
  timestamp: number
  warning?: boolean
  compact?: boolean
  twoLine?: boolean
}) {
  if (compact) {
    return (
      <div className="text-muted-foreground flex items-center gap-3 py-1 text-xs">
        <span aria-hidden="true" className="border-border/60 min-w-0 flex-1 border-t" />
        <span className="shrink-0" title={detail}>
          {title}
        </span>
      </div>
    )
  }
  return (
    <div
      className={cn(
        'rounded-md border px-3 py-2',
        warning ? 'border-amber-500/40 bg-amber-500/5' : 'bg-muted/30'
      )}
    >
      <div className={cn('flex items-center gap-2 text-xs', !twoLine && 'flex-wrap')}>
        {warning ? (
          <AlertCircle className="h-3.5 w-3.5 text-amber-500" />
        ) : (
          <Activity className="text-muted-foreground h-3.5 w-3.5" />
        )}
        <span
          className={cn('font-medium', twoLine && 'min-w-0 truncate')}
          title={twoLine ? title : undefined}
        >
          {title}
        </span>
        {twoLine ? (
          <span className="text-muted-foreground shrink-0 opacity-65">
            {formatTimestamp(timestamp)}
          </span>
        ) : (
          <EventTimestamp timestamp={timestamp} />
        )}
      </div>
      {detail && (
        <p
          className={cn(
            'text-muted-foreground mt-1 text-xs leading-5',
            twoLine ? 'truncate' : 'break-words whitespace-pre-wrap'
          )}
          title={twoLine ? detail : undefined}
        >
          {detail}
        </p>
      )}
    </div>
  )
}

// ─── 时间线入口渲染器 ──────────────────────────────────────────

function ContextTrimCard({
  data,
  open,
  onOpenChange,
}: {
  data: FlowStepEvent
  open: boolean
  onOpenChange: (open: boolean) => void
}) {
  const trim = data.trim
  const labels = {
    pending: '准备学习',
    running: '正在学习',
    waiting: '等待学习',
    completed: '已完成',
    no_results: '无成果',
    skipped: '已跳过',
    cancelled: '已取消',
    disabled: '未启用',
    failed: '失败',
  }
  const statusVariant = (status: keyof typeof labels) =>
    status === 'completed' ? 'success' : status === 'failed' ? 'destructive' : 'outline'
  return (
    <TraceRound
      label="上下文裁切"
      time={formatTimestamp(data.timestamp)}
      summary={
        trim && (
          <span className="inline-flex flex-wrap items-center gap-x-2.5 gap-y-0.5">
            <span>
              裁切 <strong className="tabular-nums">{trim.removed_count}</strong> 条
            </span>
            <span>
              保留 <strong className="tabular-nums">{trim.remaining_count}</strong> 条
            </span>
          </span>
        )
      }
      metrics={
        trim && (
          <Badge variant={statusVariant(trim.learning.status)}>
            {labels[trim.learning.status]}
          </Badge>
        )
      }
      open={open}
      onOpenChange={onOpenChange}
    >
      {!trim && <p className="text-muted-foreground text-xs leading-relaxed">{data.detail}</p>}
      {trim?.learning.detail && (
        <p className="text-muted-foreground mb-3 text-xs leading-relaxed">{trim.learning.detail}</p>
      )}
      {trim?.learning.learners.map((learner) => (
        <TraceStep
          key={learner.name}
          tone={
            learner.status === 'completed'
              ? 'success'
              : learner.status === 'failed'
                ? 'error'
                : learner.status === 'running'
                  ? 'tool'
                  : 'neutral'
          }
        >
          <div className="flex flex-wrap items-center gap-2 text-xs">
            <span className="font-medium">{learner.name}</span>
            <Badge variant={statusVariant(learner.status)}>{labels[learner.status]}</Badge>
            <span className="text-muted-foreground">{learner.detail}</span>
          </div>
          {learner.contents.length > 0 && (
            <div className="mt-2 text-xs leading-relaxed">
              <ul className="marker:text-muted-foreground list-disc space-y-1 pl-4">
                {learner.contents.slice(0, 3).map((content, index) => (
                  <li key={index} className="break-words">
                    {content}
                  </li>
                ))}
              </ul>
              {learner.contents.length > 3 && (
                <details className="mt-2">
                  <summary
                    className="text-muted-foreground hover:text-foreground cursor-pointer"
                    data-maisaka-expand
                  >
                    其余 {learner.contents.length - 3} 条
                  </summary>
                  <ul className="marker:text-muted-foreground mt-2 max-h-48 list-disc space-y-1 overflow-auto pl-4">
                    {learner.contents.slice(3).map((content, index) => (
                      <li key={index} className="break-words">
                        {content}
                      </li>
                    ))}
                  </ul>
                </details>
              )}
            </div>
          )}
        </TraceStep>
      ))}
    </TraceRound>
  )
}

function CollapsedPlannerToolSummary({
  data,
  isProgress,
}: {
  data: PlannerFinalizedEvent
  isProgress: boolean
}) {
  const results = new Map((data.tools ?? []).map((tool) => [tool.tool_call_id, tool]))
  const calls = new Map((data.planner?.tool_calls ?? []).map((tool) => [tool.id, tool.name]))
  for (const tool of results.values()) calls.set(tool.tool_call_id, tool.tool_name)

  if (calls.size === 0) return <>{isProgress ? '进行中' : data.final_state.end_detail}</>

  return (
    <span className="inline-flex max-w-full items-center gap-3 align-middle">
      {Array.from(calls, ([id, name]) => {
        const result = results.get(id)
        const running = isProgress && data.active_tool_call_id === id && !result
        const status = result
          ? result.success
            ? '执行成功'
            : '执行失败'
          : running
            ? '执行中'
            : isProgress
              ? '等待执行'
              : '无执行结果'
        return (
          <span
            key={id}
            className="inline-flex min-w-0 items-center gap-1.5"
            title={`${name}：${status}`}
          >
            <span
              role="img"
              aria-label={status}
              className={cn(
                'h-2 w-2 shrink-0 rounded-full',
                result
                  ? result.success
                    ? 'bg-emerald-500'
                    : 'bg-red-500'
                  : running
                    ? 'animate-pulse bg-amber-500'
                    : 'bg-muted-foreground/40'
              )}
            />
            <span className="truncate font-mono">{name}</span>
          </span>
        )
      })}
    </span>
  )
}

export const TimelineEventRenderer = memo(function TimelineEventRenderer({
  entry,
  onJumpToMessage,
  onOpenReasoning,
  messages,
  waitUntil,
  roundOpen,
  onRoundOpenChange,
  onToggleRound,
}: {
  roundOpen: boolean
  onRoundOpenChange?: (open: boolean) => void
  onToggleRound?: (entryId: string, open: boolean) => void
  entry: TimelineEntry
  waitUntil?: number
  messages?: Map<string, MonitorMessage>
  onJumpToMessage: (messageId: string) => void
  onOpenReasoning: (promptHtmlUri: string) => void
}) {
  const handleRoundOpenChange = useCallback(
    (open: boolean) => {
      if (onToggleRound) onToggleRound(entry.id, open)
      else onRoundOpenChange?.(open)
    },
    [entry.id, onRoundOpenChange, onToggleRound]
  )

  switch (entry.type) {
    case 'flow.step': {
      const data = entry.data as FlowStepEvent
      if (HIDDEN_FLOW_STEPS.has(data.step)) return null
      if (data.step === 'context.trimmed')
        return <ContextTrimCard data={data} open={roundOpen} onOpenChange={handleRoundOpenChange} />
      return (
        <FlowStepRow compact title={data.title} detail={data.detail} timestamp={data.timestamp} />
      )
    }
    case 'llm.retry': {
      const data = entry.data as LlmRetryEvent
      return (
        <FlowStepRow
          warning
          twoLine
          title={`模型请求重试 ${data.attempt}/${data.max_attempts} · ${data.model_name} · ${data.task_name}`}
          detail={`${data.retry_interval} 秒后重试 · ${data.reason.replace(/\s+/g, ' ')}`}
          timestamp={data.timestamp}
        />
      )
    }
    case 'llm.error': {
      const data = entry.data as LlmErrorEvent
      return (
        <FlowStepRow
          warning
          twoLine
          title={`模型请求失败 · ${data.model_name} · ${data.task_name}`}
          detail={data.message.replace(/\s+/g, ' ')}
          timestamp={data.timestamp}
        />
      )
    }
    case 'message.ingested':
      return (
        <MessageIngestedCard
          data={entry.data as MessageIngestedEvent}
          onJumpToMessage={onJumpToMessage}
        />
      )
    case 'message.sent':
      return (
        <MessageSentCard data={entry.data as MessageSentEvent} onJumpToMessage={onJumpToMessage} />
      )
    case 'timing_gate.result':
      return <TimingGateCard data={entry.data as TimingGateResultEvent} />
    case 'planner.response':
      return <PlannerResponseCard data={entry.data as PlannerResponseEvent} />
    case 'planner.finalized':
    case 'planner.progress': {
      const data = entry.data as PlannerFinalizedEvent
      if (data.private_screen_tool_names !== undefined) {
        return data.private_screen_tool_names.length > 0 ? (
          <div className="text-muted-foreground font-mono text-xs break-words">
            {data.private_screen_tool_names.join(' · ')}
          </div>
        ) : null
      }
      const endDetail = data.final_state.end_detail
      if (isPlannerInterrupted(data)) {
        return <PlannerInterruptedCard data={data} />
      }
      if (data.timing_gate?.result?.action === 'no_action') {
        return null
      }
      return (
        <TraceRound
          label={`第 ${data.cycle_id} 轮`}
          time={
            <EventTimestamp startedAt={data.planner_started_at} endedAt={data.planner_ended_at} />
          }
          summary={
            roundOpen ? (
              entry.type === 'planner.progress' ? (
                '进行中'
              ) : undefined
            ) : (
              <CollapsedPlannerToolSummary
                data={data}
                isProgress={entry.type === 'planner.progress'}
              />
            )
          }
          metrics={
            data.planner && (
              <span
                className="inline-flex items-center gap-2 tabular-nums"
                title={`Planner 输入 ${data.planner.prompt_tokens} + 输出 ${data.planner.completion_tokens} tokens`}
              >
                <span>{formatMs(data.planner.duration_ms)}</span>
                <span>{data.planner.prompt_tokens + data.planner.completion_tokens} tok</span>
              </span>
            )
          }
          active={entry.type === 'planner.progress'}
          open={roundOpen}
          onOpenChange={handleRoundOpenChange}
        >
          <PlannerFinalizedCard data={data} onOpenReasoning={onOpenReasoning} />
          <PlannerNativeToolCallsBlock data={data} />
          <PlannerToolCallsBlock
            messages={messages}
            onJumpToMessage={onJumpToMessage}
            data={data}
            isProgress={entry.type === 'planner.progress'}
            waitUntil={waitUntil}
            onOpenReasoning={onOpenReasoning}
          />
          {entry.type === 'planner.finalized' &&
            data.final_state.end_reason !== 'tool_pause:wait' &&
            endDetail && (
              <TraceStep tone={data.final_state.end_reason === 'cycle_error' ? 'error' : 'neutral'}>
                <div className="flex flex-wrap items-baseline gap-x-2 gap-y-1">
                  <span className="shrink-0">轮次结果</span>
                  <span className="text-muted-foreground text-xs">
                    {formatTimestamp(entry.timestamp)}
                  </span>
                  <p className="text-muted-foreground">{endDetail}</p>
                </div>
              </TraceStep>
            )}
        </TraceRound>
      )
    }
    case 'tool.execution':
      return <ToolExecutionCard data={entry.data as ToolExecutionEvent} />
    case 'replier.response':
      return <ReplierResponseCard data={entry.data as ReplierResponseEvent} />
    // planner.request, replier.request 和 session.start 通常不需要在 timeline 中主要展示
    default:
      return null
  }
})

// ─── 主组件 ─────────────────────────────────────────────────

interface MaisakaMonitorProps {
  sessionName?: string
  /** 打开推理详情后返回的地址；未提供时返回当前页面。 */
  reasoningReturnTo?: string
  /**
   * 手机端悬浮顶栏里的工具栏位置：提供时工具栏渲染到该元素中，
   * 时间线铺满到顶部并在内容顶部留出 `--observe-header-h` 的空间，内容从顶栏下方滚过。
   */
  floatingToolbarContainer?: HTMLElement | null
}

const activeToolElements = new Map<string, HTMLElement>()
const activeToolRefCallbacks = new Map<string, (element: HTMLElement | null) => void>()
const activeToolRegistryListeners = new Set<() => void>()

function notifyActiveToolRegistry() {
  for (const listener of activeToolRegistryListeners) listener()
}

function activeToolRef(toolCallId: string) {
  let callback = activeToolRefCallbacks.get(toolCallId)
  if (!callback) {
    callback = (element) => {
      const current = activeToolElements.get(toolCallId)
      if (element) {
        if (current === element) return
        activeToolElements.set(toolCallId, element)
      } else {
        if (activeToolRefCallbacks.get(toolCallId) === callback) {
          activeToolRefCallbacks.delete(toolCallId)
        }
        if (!current) return
        activeToolElements.delete(toolCallId)
      }
      notifyActiveToolRegistry()
    }
    activeToolRefCallbacks.set(toolCallId, callback)
  }
  return callback
}

/** 虚拟列表会卸载屏外工具；用回调 ref 登记当前工具，避免整棵时间线的 MutationObserver。 */
function useActiveToolVisible(viewport: HTMLDivElement | null, toolCallId?: string) {
  const [visibility, setVisibility] = useState<{ id?: string; visible: boolean }>({
    visible: false,
  })
  useLayoutEffect(() => {
    if (!viewport || !toolCallId) return
    let target: Element | null = null
    const update = (visible: boolean) =>
      setVisibility((current) =>
        current.id === toolCallId && current.visible === visible
          ? current
          : { id: toolCallId, visible }
      )
    const observer = new IntersectionObserver(
      ([entry]) => {
        if (entry.target === target) update(entry.isIntersecting)
      },
      { root: viewport }
    )
    const observeTarget = () => {
      const nextTarget = activeToolElements.get(toolCallId) ?? null
      if (nextTarget === target) return
      observer.disconnect()
      target = nextTarget
      if (target) {
        const bounds = target.getBoundingClientRect()
        const view = viewport.getBoundingClientRect()
        update(bounds.bottom > view.top && bounds.top < view.bottom)
        observer.observe(target)
      } else {
        update(false)
      }
    }
    observeTarget()
    activeToolRegistryListeners.add(observeTarget)
    return () => {
      observer.disconnect()
      activeToolRegistryListeners.delete(observeTarget)
    }
  }, [viewport, toolCallId])
  return visibility.id === toolCallId && visibility.visible
}

/** 距时间线顶部多近时开始拉取更早的一页 */
const HISTORY_LOAD_THRESHOLD_PX = 200

export const MaisakaMonitor = memo(function MaisakaMonitor({
  sessionName,
  reasoningReturnTo,
  floatingToolbarContainer,
}: MaisakaMonitorProps = {}) {
  const navigate = useNavigate()
  const { toast } = useToast()
  const {
    timeline,
    selectedSession,
    selectedStageStatus,
    clearTimeline,
    historyLoading,
    historyError,
    hasMoreHistory,
    loadOlderHistory,
  } = useMaisakaMonitorSession()
  const canAutoLoadHistory = hasMoreHistory && !historyLoading && historyError === undefined

  // 展开状态放在虚拟列表外，屏外轮次重新挂载时仍保留用户选择。
  const [roundExpansion, setRoundExpansion] = useState<{
    all: boolean
    entries: Record<string, boolean>
  }>({ all: true, entries: {} })
  const allRoundsExpanded = useMemo(
    () =>
      timeline
        .filter((entry) => {
          if (entry.type === 'planner.finalized' || entry.type === 'planner.progress') {
            return (entry.data as PlannerFinalizedEvent).private_screen_tool_names === undefined
          }
          return (
            entry.type === 'flow.step' && (entry.data as FlowStepEvent).step === 'context.trimmed'
          )
        })
        .every((entry) => roundExpansion.entries[entry.id] ?? roundExpansion.all),
    [roundExpansion, timeline]
  )
  const handleToggleRound = useCallback((entryId: string, open: boolean) => {
    setRoundExpansion((current) => ({
      ...current,
      entries: { ...current.entries, [entryId]: open },
    }))
  }, [])
  useEffect(() => {
    setRoundExpansion((current) => {
      const entryIds = Object.keys(current.entries)
      if (entryIds.length === 0) return current
      const liveIds = new Set(timeline.map((entry) => entry.id))
      let changed = false
      const nextEntries: Record<string, boolean> = {}
      for (const id of entryIds) {
        if (liveIds.has(id)) nextEntries[id] = current.entries[id]
        else changed = true
      }
      return changed ? { ...current, entries: nextEntries } : current
    })
  }, [timeline])
  const scrollRef = useRef<HTMLDivElement>(null)
  const [scrollViewport, setScrollViewport] = useState<HTMLDivElement | null>(null)
  const [timelineElement, setTimelineElement] = useState<HTMLDivElement | null>(null)
  const [timelineScrollMargin, setTimelineScrollMargin] = useState(0)
  const [autoScroll, setAutoScroll] = useState(true)
  const userScrollingRef = useRef(false)
  // 手动接管后，丢弃旧 scrollToIndex 的跨帧重试，直到下一次明确点击导航。
  const allowVirtualScrollRef = useRef(true)
  const [scrollIdleRevision, setScrollIdleRevision] = useState(0)
  const [focusedMessageId, setFocusedMessageId] = useState<string | null>(null)
  const focusTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const messageNavigationRef = useRef<string | null>(null)
  /** 程序化跳转滚动期间忽略滚动监听，防止自动跟随把视图拉回底部 */
  const revealScrollLockRef = useRef(false)
  const previousSelectedSessionRef = useRef<string | null | undefined>(undefined)

  const handleOpenReasoning = useCallback(
    (promptHtmlUri: string) => {
      const target = parsePromptHtmlReasoningTarget(promptHtmlUri)
      if (!target) return

      const params = new URLSearchParams({
        stage: target.stage,
        session: target.session,
        stem: target.stem,
        returnTo:
          reasoningReturnTo ??
          `${window.location.pathname}${window.location.search}${window.location.hash}`,
      })
      navigate({ to: `/reasoning-process?${params.toString()}` })
    },
    [navigate, reasoningReturnTo]
  )

  useEffect(
    () => () => {
      if (focusTimerRef.current !== null) {
        clearTimeout(focusTimerRef.current)
      }
    },
    []
  )

  useEffect(() => {
    const viewport = scrollRef.current?.querySelector(
      '[data-radix-scroll-area-viewport]'
    ) as HTMLDivElement | null
    setScrollViewport(viewport)
  }, [])

  useEffect(() => {
    if (!scrollViewport) return
    let touching = false
    let draggingScrollbar = false
    const scrollRoot = scrollRef.current
    let idleTimer: ReturnType<typeof setTimeout> | null = null
    const finishScroll = () => {
      if (touching || draggingScrollbar || !userScrollingRef.current) return
      userScrollingRef.current = false
      // 松手不等于滚动结束；惯性完全停止后才恢复底部跟随和触顶加载。
      const distance =
        scrollViewport.scrollHeight - scrollViewport.scrollTop - scrollViewport.clientHeight
      setAutoScroll(distance <= 2)
      setScrollIdleRevision((revision) => revision + 1)
    }
    const scheduleIdle = () => {
      if (idleTimer !== null) clearTimeout(idleTimer)
      idleTimer = setTimeout(finishScroll, 180)
    }
    const beginScroll = () => {
      messageNavigationRef.current = null
      userScrollingRef.current = true
      allowVirtualScrollRef.current = false
      revealScrollLockRef.current = false
      setAutoScroll(false)
      scheduleIdle()
    }
    const handleTouchStart = () => {
      touching = true
      beginScroll()
    }
    const handleTouchEnd = () => {
      touching = false
      scheduleIdle()
    }
    const handleNativeScroll = () => {
      if (userScrollingRef.current) scheduleIdle()
    }
    const handlePointerDown = (event: PointerEvent) => {
      if (!(event.target instanceof Element) || !event.target.closest('[data-dashboard-scrollbar]'))
        return
      draggingScrollbar = true
      beginScroll()
    }
    const handlePointerUp = () => {
      if (!draggingScrollbar) return
      draggingScrollbar = false
      scheduleIdle()
    }
    const handleKeyDown = (event: KeyboardEvent) => {
      // 输入框、工具按钮的键盘操作不属于时间线滚动。
      if (event.target !== scrollViewport || event.ctrlKey || event.metaKey || event.altKey) return
      if (['ArrowUp', 'ArrowDown', 'PageUp', 'PageDown', 'Home', 'End', ' '].includes(event.key))
        beginScroll()
    }
    scrollRoot?.addEventListener('pointerdown', handlePointerDown, true)
    document.addEventListener('pointerup', handlePointerUp)
    document.addEventListener('pointercancel', handlePointerUp)
    scrollViewport.addEventListener('keydown', handleKeyDown)
    scrollViewport.addEventListener('touchstart', handleTouchStart, { passive: true })
    scrollViewport.addEventListener('touchend', handleTouchEnd, { passive: true })
    scrollViewport.addEventListener('touchcancel', handleTouchEnd, { passive: true })
    scrollViewport.addEventListener('wheel', beginScroll, { passive: true })
    scrollViewport.addEventListener('scroll', handleNativeScroll, { passive: true })
    // 离散滚轮可能连续发出 scrollend，仍需等最后一次输入/滚动停稳。
    scrollViewport.addEventListener('scrollend', scheduleIdle)
    return () => {
      if (idleTimer !== null) clearTimeout(idleTimer)
      userScrollingRef.current = false
      scrollViewport.removeEventListener('touchstart', handleTouchStart)
      scrollViewport.removeEventListener('touchend', handleTouchEnd)
      scrollViewport.removeEventListener('touchcancel', handleTouchEnd)
      scrollViewport.removeEventListener('wheel', beginScroll)
      scrollViewport.removeEventListener('scroll', handleNativeScroll)
      scrollViewport.removeEventListener('scrollend', scheduleIdle)
      scrollViewport.removeEventListener('keydown', handleKeyDown)
      scrollRoot?.removeEventListener('pointerdown', handlePointerDown, true)
      document.removeEventListener('pointerup', handlePointerUp)
      document.removeEventListener('pointercancel', handlePointerUp)
    }
  }, [scrollViewport, selectedSession])

  const visibleTimelineEntries = useMemo(() => {
    const noReplyTimingGateCycles = new Set<string>()
    const visibleEntries: TimelineEntry[] = []

    for (const entry of timeline) {
      // 先排除常规提示行，避免虚拟列表为不显示的分隔提示保留空白高度。
      if (entry.type === 'flow.step') {
        const data = entry.data as FlowStepEvent
        if (HIDDEN_FLOW_STEPS.has(data.step)) {
          continue
        }
      }
      if (entry.type === 'timing_gate.result') {
        const data = entry.data as TimingGateResultEvent
        if (data.action === 'no_action') {
          noReplyTimingGateCycles.add(buildCycleKey(data.session_id, data.cycle_id))
        }
        visibleEntries.push(entry)
        continue
      }

      if (
        entry.type === 'planner.response' ||
        entry.type === 'planner.finalized' ||
        entry.type === 'planner.progress'
      ) {
        if (entry.type !== 'planner.response') {
          const privateToolNames = (entry.data as PlannerFinalizedEvent).private_screen_tool_names
          if (privateToolNames !== undefined) {
            if (privateToolNames.length > 0) visibleEntries.push(entry)
            continue
          }
        }
        const data = entry.data as PlannerResponseEvent | PlannerFinalizedEvent
        const cycleKey = buildCycleKey(data.session_id, data.cycle_id)
        if (
          entry.type === 'planner.finalized' &&
          isPlannerInterrupted(data as PlannerFinalizedEvent)
        ) {
          visibleEntries.push(entry)
          continue
        }
        if (noReplyTimingGateCycles.has(cycleKey)) {
          continue
        }
        visibleEntries.push(entry)
        continue
      }

      if (
        entry.type === 'message.ingested' ||
        entry.type === 'message.sent' ||
        entry.type === 'flow.step' ||
        entry.type === 'llm.retry' ||
        entry.type === 'llm.error' ||
        entry.type === 'tool.execution' ||
        entry.type === 'replier.response'
      ) {
        visibleEntries.push(entry)
      }
    }

    return visibleEntries
  }, [timeline])

  // 当前时间线里可放大的图片，按出现顺序排列，供大图预览切换上一张/下一张。
  const galleryImages = useMemo(() => {
    const images = new Map<string, GalleryImage>()
    for (const entry of visibleTimelineEntries) {
      if (!isMessageTimelineEntry(entry)) continue
      for (const media of (entry.data as MonitorMessage).media ?? []) {
        const image = toGalleryImage(media)
        if (image && !images.has(image.src)) images.set(image.src, image)
      }
    }
    return Array.from(images.values())
  }, [visibleTimelineEntries])

  const latestPlannerEntry = useMemo(() => {
    for (let index = timeline.length - 1; index >= 0; index -= 1) {
      const entry = timeline[index]
      if (entry.type === 'planner.progress' || entry.type === 'planner.finalized') return entry
    }
  }, [timeline])
  const latestPlannerSnapshot = latestPlannerEntry?.data as PlannerFinalizedEvent | undefined
  const privatePlanner = latestPlannerSnapshot?.private_screen_tool_names !== undefined
  const latestPlannerData = privatePlanner ? undefined : latestPlannerSnapshot
  const activeWaitUntil =
    !privatePlanner && selectedStageStatus?.agentState === 'wait'
      ? selectedStageStatus.waitUntil
      : undefined
  // 工具是否在执行由当前调用 ID 决定，不依赖工具名或阶段文案（Replyer 会覆盖阶段名称）。
  const activeToolCallId =
    selectedStageStatus?.agentState === 'wait'
      ? latestPlannerData?.tools.find((tool) => isWaitTool(tool.tool_name))?.tool_call_id
      : latestPlannerEntry?.type === 'planner.progress'
        ? latestPlannerData?.active_tool_call_id
        : undefined
  const executingTool = Boolean(activeToolCallId)
  const activeToolArgs =
    latestPlannerData?.planner?.tool_calls.find((tool) => tool.id === activeToolCallId)
      ?.arguments ??
    latestPlannerData?.tools.find((tool) => tool.tool_call_id === activeToolCallId)?.tool_args ??
    {}
  const activeToolVisible = useActiveToolVisible(scrollViewport, activeToolCallId)
  const {
    enabled: motionEnabled,
    profile: motionProfile,
    transitions: motionTransitions,
  } = useMotion()

  useLayoutEffect(() => {
    if (!scrollViewport || !timelineElement) return
    // 条目前还有内边距和历史提示，虚拟坐标必须包含这段真实偏移。
    const measureMargin = () =>
      setTimelineScrollMargin(
        timelineElement.getBoundingClientRect().top -
          scrollViewport.getBoundingClientRect().top +
          scrollViewport.scrollTop
      )
    measureMargin()
    const observer = new ResizeObserver(measureMargin)
    observer.observe(scrollViewport)
    observer.observe(timelineElement.parentElement!)
    return () => observer.disconnect()
  }, [scrollViewport, timelineElement])

  const getTimelineItemKey = useCallback(
    (index: number) => visibleTimelineEntries[index]?.id ?? index,
    [visibleTimelineEntries]
  )

  // TanStack Virtual 与 React Compiler 不兼容，保持现有虚拟列表实现
  // eslint-disable-next-line react-hooks/incompatible-library
  const timelineVirtualizer = useVirtualizer({
    count: visibleTimelineEntries.length,
    getScrollElement: () => scrollViewport,
    estimateSize: () => 140,
    getItemKey: getTimelineItemKey,
    overscan: 8,
    scrollMargin: timelineScrollMargin,
    scrollToFn: (offset, options, instance) => {
      // 这里只处理明确导航；手动接管后丢弃旧 scrollToIndex 的跨帧重试。
      if (!allowVirtualScrollRef.current || userScrollingRef.current) return
      elementScroll(offset, options, instance)
    },
  })
  useVirtualizerUnmountGuard(timelineVirtualizer)

  // 库负责测量，不再按缓存 scrollOffset 提前写滚动位置。
  // 行高与结构变化全部交给 TimelineScrollPosition 在 DOM 提交后一次性保位。
  timelineVirtualizer.shouldAdjustScrollPositionOnItemSizeChange = () => false
  const timelineVirtualizerRef = useRef(timelineVirtualizer)
  timelineVirtualizerRef.current = timelineVirtualizer

  useLayoutEffect(() => {
    // 推理更新会改变已挂载行的高度，但稳定的 ref 不会重新测量这些行。
    // 在绘制前更新尺寸，让保位组件在同一帧完成补偿，避免先显示旧高度再被 ResizeObserver 修正。
    // 只测量当前挂载的虚拟行；尺寸不变时虚拟列表不会触发更新。
    const virtualizer = timelineVirtualizerRef.current
    for (const element of virtualizer.elementsCache.values()) {
      if (element.isConnected) virtualizer.measureElement(element)
    }
  }, [roundExpansion, selectedStageStatus, visibleTimelineEntries])

  const messageEntryIndexes = useMemo(() => {
    const indexes = new Map<string, number>()
    visibleTimelineEntries.forEach((entry, index) => {
      if (entry.type !== 'message.ingested' && entry.type !== 'message.sent') {
        return
      }
      const data = entry.data as MessageIngestedEvent | MessageSentEvent
      if (data.message_id && !indexes.has(data.message_id)) {
        indexes.set(data.message_id, index)
      }
    })
    return indexes
  }, [visibleTimelineEntries])
  const visibleTimelineEntriesRef = useRef(visibleTimelineEntries)
  visibleTimelineEntriesRef.current = visibleTimelineEntries
  const messageEntryIndexesRef = useRef(messageEntryIndexes)
  messageEntryIndexesRef.current = messageEntryIndexes

  const previousMonitorMessagesRef = useRef<Map<string, MonitorMessage>>(new Map())
  const monitorMessages = useMemo(() => {
    const prev = previousMonitorMessagesRef.current
    let count = 0
    let same = true
    for (const entry of visibleTimelineEntries) {
      if (!isMessageTimelineEntry(entry)) continue
      const message = entry.data as MonitorMessage
      count += 1
      if (prev.get(message.message_id) !== message) {
        same = false
        break
      }
    }
    if (same && count === prev.size) {
      return prev
    }
    const messages = new Map<string, MonitorMessage>()
    visibleTimelineEntries.forEach((entry) => {
      if (isMessageTimelineEntry(entry)) {
        const message = entry.data as MonitorMessage
        messages.set(message.message_id, message)
      }
    })
    previousMonitorMessagesRef.current = messages
    return messages
  }, [visibleTimelineEntries])

  /** 滚动到指定时间线位置，并短暂高亮该条消息（供消息跳转与“查找上条”共用） */
  const revealTimelineMessage = useCallback((targetIndex: number, messageId: string) => {
    setAutoScroll(false)
    userScrollingRef.current = false
    allowVirtualScrollRef.current = true
    messageNavigationRef.current = messageId
    // 动态行高无法可靠平滑定位；即时跳转让虚拟列表测量并校正实际目标，期间禁止锚点补偿抢回位置。
    revealScrollLockRef.current = true
    setFocusedMessageId(messageId)
    timelineVirtualizerRef.current.scrollToIndex(targetIndex, {
      align: 'center',
      behavior: 'auto',
    })
    if (focusTimerRef.current !== null) {
      clearTimeout(focusTimerRef.current)
    }
    focusTimerRef.current = setTimeout(() => {
      setFocusedMessageId(null)
      revealScrollLockRef.current = false
      focusTimerRef.current = null
    }, 1800)
  }, [])

  const handleJumpToMessage = useCallback(
    (messageId: string) => {
      const targetIndex = messageEntryIndexesRef.current.get(messageId)
      if (targetIndex === undefined) {
        toast({
          title: '原始消息不在当前时间线',
          description: '该消息可能已被清除、尚未加载，或不属于当前聊天流。',
          variant: 'destructive',
        })
        return
      }

      revealTimelineMessage(targetIndex, messageId)
    },
    [revealTimelineMessage, toast]
  )

  /** 向上查找当前视口上方最近一条麦麦自己发送的消息并滚动过去 */
  const handleFindPreviousBotMessage = useCallback(() => {
    const viewportTop = scrollViewport?.scrollTop ?? 0
    // 按当前滚动偏移查找首行，避免使用过期的可见范围或视口上方的预渲染行。
    const firstVisibleIndex =
      timelineVirtualizerRef.current.getVirtualItemForOffset(viewportTop)?.index ?? 0
    // 连续点击从上次命中的消息继续，不因居中显示而跳过它上方仍在视口内的消息。
    const previousTargetIndex = messageNavigationRef.current
      ? messageEntryIndexesRef.current.get(messageNavigationRef.current)
      : undefined
    const entries = visibleTimelineEntriesRef.current

    for (let index = (previousTargetIndex ?? firstVisibleIndex) - 1; index >= 0; index -= 1) {
      const entry = entries[index]
      if (entry?.type !== 'message.sent') {
        continue
      }
      const data = entry.data as MessageSentEvent
      if (!data.message_id) {
        continue
      }
      revealTimelineMessage(index, data.message_id)
      return
    }

    toast({
      title: '上方没有更多麦麦发送的消息',
      description: '已经到达当前时间线里麦麦发送消息的最上方。',
    })
  }, [revealTimelineMessage, scrollViewport, toast])

  const scrollToBottom = useCallback(() => {
    messageNavigationRef.current = null
    userScrollingRef.current = false
    allowVirtualScrollRef.current = true
    revealScrollLockRef.current = false
    if (visibleTimelineEntries.length > 0) {
      timelineVirtualizer.scrollToIndex(visibleTimelineEntries.length - 1, {
        align: 'end',
        behavior: 'smooth',
      })
    } else {
      scrollViewport?.scrollTo({
        top: scrollViewport.scrollHeight,
        behavior: 'smooth',
      })
    }
    setAutoScroll(true)
  }, [scrollViewport, timelineVirtualizer, visibleTimelineEntries.length])

  const scrollToTop = useCallback(() => {
    messageNavigationRef.current = null
    userScrollingRef.current = false
    allowVirtualScrollRef.current = true
    setAutoScroll(false)
    revealScrollLockRef.current = true
    if (visibleTimelineEntries.length > 0) {
      timelineVirtualizer.scrollToIndex(0, { align: 'start', behavior: 'smooth' })
    } else {
      scrollViewport?.scrollTo({ top: 0, behavior: 'smooth' })
    }
  }, [scrollViewport, timelineVirtualizer, visibleTimelineEntries.length])

  const timelineTotalSize = timelineVirtualizer.getTotalSize()

  // 切换聊天流重置滚动模式；实际底部跟随统一由提交后的保位组件完成。
  useLayoutEffect(() => {
    if (previousSelectedSessionRef.current !== selectedSession) {
      previousSelectedSessionRef.current = selectedSession
      setRoundExpansion((current) =>
        Object.keys(current.entries).length === 0 ? current : { ...current, entries: {} }
      )
      messageNavigationRef.current = null
      userScrollingRef.current = false
      allowVirtualScrollRef.current = true
      revealScrollLockRef.current = false
      setAutoScroll(true)
    }
  }, [selectedSession])

  const handleScroll = useCallback(
    (e: React.UIEvent<HTMLDivElement>) => {
      const target =
        scrollViewport ?? e.currentTarget.querySelector('[data-radix-scroll-area-viewport]')
      if (!target || e.target !== target) return
      const { scrollTop, scrollHeight, clientHeight } = target as HTMLElement
      const distanceToBottom = scrollHeight - scrollTop - clientHeight

      // 消息定位期间由虚拟列表独占滚动，不能提前恢复锚点补偿或插入历史。
      if (revealScrollLockRef.current && messageNavigationRef.current !== null) return

      // 程序化跳转期间：平滑滚动的起始帧仍在底部阈值内，
      // 此时既不能重新开启自动跟随（会打断滚动并拉回底部），也不需要关闭
      if (revealScrollLockRef.current) {
        if (distanceToBottom < 80) return
        // 已经离开底部阈值，恢复正常判定
        revealScrollLockRef.current = false
      }

      // 布局补偿也会派发 scroll，不能据此切换跟随模式。
      // 是否恢复跟随由用户滚动结束时的 finishScroll 统一决定。

      // 滚到顶部附近时拉取更早的一页；插入后由下方的锚点补偿保持阅读位置。
      if (
        !userScrollingRef.current &&
        scrollTop < HISTORY_LOAD_THRESHOLD_PX &&
        canAutoLoadHistory
      ) {
        loadOlderHistory()
      }
    },
    [canAutoLoadHistory, loadOlderHistory, scrollViewport]
  )

  // 撑不满视口时继续加载；用户滑到顶部则等惯性结束再插入历史，避免中途改变滚动范围。
  useEffect(() => {
    if (
      !scrollViewport ||
      !canAutoLoadHistory ||
      userScrollingRef.current ||
      revealScrollLockRef.current
    )
      return
    if (
      scrollViewport.scrollHeight <= scrollViewport.clientHeight + HISTORY_LOAD_THRESHOLD_PX ||
      (scrollIdleRevision > 0 && scrollViewport.scrollTop < HISTORY_LOAD_THRESHOLD_PX)
    ) {
      loadOlderHistory()
    }
  }, [scrollViewport, canAutoLoadHistory, loadOlderHistory, timelineTotalSize, scrollIdleRevision])

  // 统计当前会话的各事件类型计数，以及上下文构成与缓存命中情况
  const stats = useMemo(() => {
    const currentStats: MonitorStats = {
      messages: 0,
      cycles: 0,
      toolCalls: 0,
      contextTokens: 0,
      messageImages: null,
      contextSections: [],
      totalPromptTokens: 0,
      totalCompletionTokens: 0,
      cacheHitRate: null,
    }
    let cacheHitTokens = 0
    let cacheMissTokens = 0
    // 最近一轮带上下文分段统计的请求
    let latestSections: MaisakaContextSection[] = []

    for (const entry of timeline) {
      if (entry.type === 'message.ingested' || entry.type === 'message.sent') {
        currentStats.messages += 1
        continue
      }
      if (entry.type === 'tool.execution') {
        currentStats.toolCalls += 1
        continue
      }
      if (entry.type !== 'planner.finalized') {
        continue
      }

      currentStats.cycles += 1
      const finalized = entry.data as PlannerFinalizedEvent
      if (finalized.private_screen_tool_names !== undefined) continue
      currentStats.toolCalls += finalized.tools?.length ?? 0
      const planner = finalized.planner
      if (!planner) {
        continue
      }

      currentStats.totalPromptTokens += planner.prompt_tokens
      currentStats.totalCompletionTokens += planner.completion_tokens
      cacheHitTokens += planner.prompt_cache_hit_tokens ?? 0
      cacheMissTokens += planner.prompt_cache_miss_tokens ?? 0
      // 以最近一轮真实请求代表当前上下文
      if (finalized.request?.context_sections?.length) {
        currentStats.contextTokens = planner.prompt_tokens
        latestSections = finalized.request.context_sections
      }
    }

    const cacheTotalTokens = cacheHitTokens + cacheMissTokens
    if (cacheTotalTokens > 0) {
      currentStats.cacheHitRate = (cacheHitTokens / cacheTotalTokens) * 100
    }

    const imageSection = latestSections.find((section) => section.key === 'message_images')
    if (imageSection || latestSections.some((section) => section.key === 'message_text')) {
      currentStats.messageImages = imageSection?.count ?? 0
    }
    const totalChars = latestSections.reduce((sum, section) => sum + section.chars, 0)
    if (totalChars > 0) {
      // 分段按字符占比排序；有图片时无法按此比例拆分输入 token。
      currentStats.contextSections = latestSections
        .filter((section) => section.chars > 0)
        .map((section) => ({
          key: section.key,
          chars: section.chars,
          percent: (section.chars / totalChars) * 100,
        }))
        .sort((a, b) => b.percent - a.percent)
    }

    return currentStats
  }, [timeline])
  const virtualItems = timelineVirtualizer.getVirtualItems()

  const stageStatusPanel = (
    <StageStatusPanel
      sessionName={sessionName}
      allExpanded={allRoundsExpanded}
      onToggleAll={() => {
        setAutoScroll(false)
        setRoundExpansion({ all: !allRoundsExpanded, entries: {} })
      }}
      autoScroll={autoScroll}
      sessionId={selectedSession}
      onClearTimeline={clearTimeline}
      onFindPreviousBotMessage={handleFindPreviousBotMessage}
      onScrollToTop={scrollToTop}
      onScrollToBottom={scrollToBottom}
      status={
        privatePlanner && selectedStageStatus?.waitUntil !== undefined
          ? { ...selectedStageStatus, waitUntil: undefined }
          : selectedStageStatus
      }
      hideStatus={executingTool}
    />
  )

  // 主时间线区域
  return (
    <ImageGalleryProvider images={galleryImages}>
      <div
        className={cn(
          'relative flex h-full min-h-0 min-w-0 flex-1 flex-col',
          floatingToolbarContainer && 'p-0 sm:p-0'
        )}
      >
        {/* 时间线；手机端工具栏放进悬浮顶栏 */}
        {floatingToolbarContainer
          ? createPortal(stageStatusPanel, floatingToolbarContainer)
          : stageStatusPanel}

        <DataPanel
          padding="none"
          data-conversation-screen="true"
          data-maisaka-timeline="true"
          data-maisaka-floating-header={floatingToolbarContainer ? 'true' : undefined}
          className={cn(
            'relative min-w-0 flex-1 overflow-hidden',
            'min-h-0',
            floatingToolbarContainer && 'rounded-none border-0 shadow-none'
          )}
        >
          <ScrollArea
            className="h-full"
            scrollbars="vertical"
            viewportClassName="!overflow-x-hidden [overflow-anchor:none]"
            ref={scrollRef}
            onScrollCapture={handleScroll}
            onClickCapture={(event) => {
              if (
                !(event.target instanceof Element) ||
                !event.target.closest('[data-maisaka-expand], [data-trace-round-trigger]') ||
                !scrollViewport
              )
                return
              // 用户主动展开内容后停止跟随底部，避免新消息把展开入口推离视野。
              setAutoScroll(false)
            }}
          >
            <TimelineScrollPosition
              viewport={scrollViewport}
              sessionId={selectedSession}
              positions={timelineVirtualizer.measurementsCache}
              getMode={() =>
                revealScrollLockRef.current
                  ? 'navigate'
                  : autoScroll && !userScrollingRef.current
                    ? 'follow'
                    : 'read'
              }
            >
              <div
                data-conversation-messages="true"
                className="min-w-0"
                style={
                  floatingToolbarContainer
                    ? { paddingTop: 'calc(var(--observe-header-h, 0px) + 0.5rem)' }
                    : undefined
                }
              >
                {/* 固定高度：文案切换不改变下方条目的位置，避免加载前后视口跳动。 */}
                {historyError !== undefined ? (
                  <div
                    role="alert"
                    className="text-destructive flex h-7 items-center justify-center gap-2 text-xs"
                  >
                    <span className="truncate">历史记录加载失败，{historyError}</span>
                    <Button variant="outline" size="sm" onClick={loadOlderHistory}>
                      重试
                    </Button>
                  </div>
                ) : (
                  visibleTimelineEntries.length > 0 && (
                    <p className="text-muted-foreground h-7 text-center text-xs">
                      {historyLoading
                        ? '正在加载更早的记录…'
                        : hasMoreHistory
                          ? '上滑加载更早的记录'
                          : '没有更早的记录了'}
                    </p>
                  )
                )}
                {visibleTimelineEntries.length === 0 ? (
                  <div className="text-muted-foreground flex flex-col items-center justify-center gap-3 py-20">
                    <Clock className="h-10 w-10 opacity-30" />
                    <p className="text-sm">等待 MaiSaka 推理事件…</p>
                    <p className="text-xs opacity-60">
                      当 MaiSaka 处理新消息时，推理过程会实时展示在这里
                    </p>
                  </div>
                ) : (
                  <div
                    ref={setTimelineElement}
                    className="relative min-w-0"
                    style={{ height: `${timelineTotalSize}px` }}
                  >
                    {virtualItems.map((virtualItem) => {
                      const entry = visibleTimelineEntries[virtualItem.index]
                      if (!entry) return null
                      const entryMessageId =
                        'message_id' in entry.data && typeof entry.data.message_id === 'string'
                          ? entry.data.message_id
                          : undefined
                      return (
                        <div
                          key={virtualItem.key}
                          ref={timelineVirtualizer.measureElement}
                          data-index={virtualItem.index}
                          className="absolute top-0 right-0 left-0 pb-3"
                          style={{
                            transform: `translateY(${virtualItem.start - timelineScrollMargin}px)`,
                          }}
                        >
                          <div
                            data-maisaka-message-id={entryMessageId}
                            data-jump-highlighted={
                              entryMessageId && focusedMessageId === entryMessageId
                                ? 'true'
                                : undefined
                            }
                            className={cn(
                              'rounded-md',
                              entryMessageId &&
                                focusedMessageId === entryMessageId &&
                                'bg-primary/5 ring-primary/55 ring-offset-background ring-2 ring-offset-2'
                            )}
                          >
                            <TimelineEventRenderer
                              messages={monitorMessages}
                              entry={entry}
                              roundOpen={roundExpansion.entries[entry.id] ?? roundExpansion.all}
                              onToggleRound={handleToggleRound}
                              waitUntil={
                                entry.id === latestPlannerEntry?.id ? activeWaitUntil : undefined
                              }
                              onJumpToMessage={handleJumpToMessage}
                              onOpenReasoning={handleOpenReasoning}
                            />
                          </div>
                        </div>
                      )
                    })}
                  </div>
                )}
              </div>
            </TimelineScrollPosition>
          </ScrollArea>
          {!privatePlanner && (
            <AnimatePresence>
              {executingTool && !activeToolVisible && selectedStageStatus && (
                <motion.div
                  key="current-tool-status"
                  initial={
                    motionEnabled ? { opacity: 0, y: motionProfile.distances.overlayY * 2 } : false
                  }
                  animate={{ opacity: 1, y: 0 }}
                  exit={
                    motionEnabled
                      ? {
                          opacity: 0,
                          y: motionProfile.distances.overlayY,
                          transition: motionTransitions.exit,
                        }
                      : undefined
                  }
                  transition={motionTransitions.overlay}
                  className="pointer-events-none absolute right-4 bottom-3 left-4 z-20 flex justify-center"
                >
                  <FloatingToolStatus
                    key={activeToolCallId}
                    status={selectedStageStatus}
                    args={activeToolArgs}
                  />
                </motion.div>
              )}
            </AnimatePresence>
          )}
        </DataPanel>
        {/* 上下文统计、子代理与事项共用的检查器右侧栏 */}
        <InspectorPanel stats={stats} sessionId={selectedSession} />
      </div>
    </ImageGalleryProvider>
  )
})
