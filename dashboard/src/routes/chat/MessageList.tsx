import { ConversationAvatar, MessageBubble, MessageNotice } from '@/components/ui/conversation'
import { DataPanel } from '@/components/ui/surface'
import { defaultRangeExtractor, useVirtualizer, type Range } from '@tanstack/react-virtual'
import { Bot, Sparkles, User } from 'lucide-react'
import {
  type ReactNode,
  type SyntheticEvent,
  memo,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from 'react'
import { useTranslation } from 'react-i18next'

import { Avatar, AvatarFallback, AvatarImage } from '@/components/ui/avatar'
import { ScrollArea } from '@/components/ui/scroll-area'
import { useResolvedAvatarUrl } from '@/lib/avatar-url'
import { ImageGalleryProvider, type GalleryImage } from '@/components/image-gallery'
import { useVirtualizerUnmountGuard } from '@/lib/use-virtualizer-unmount-guard'
import { cn } from '@/lib/utils'

import { useLocalBotAvatarUrl } from './local-bot-avatar'
import { ChatScrollContext, type ChatScrollContextValue } from './ChatScrollContext'
import { RenderMessageContent } from './MessageRenderer'
import type { ChatMessage, ChatRuntimeStatus } from './types'

interface MessageListProps {
  messages: ChatMessage[]
  isLoadingHistory: boolean
  botDisplayName: string
  /** 机器人 QQ 号；存在时通过 WebUI 头像缓存接口加载 bot 头像。 */
  botQq?: string
  localBotAvatar?: boolean
  userName: string
  userAvatarPlatform?: string
  userAvatarId?: string
  userAvatarVersion?: number
  language: string
  runtimeStatus?: ChatRuntimeStatus | null
}

interface ScrollAnchor {
  messageId: string
  offsetTop: number
}

interface BubbleAvatarProps {
  type: 'user' | 'bot'
  visible: boolean
  /** 头像 URL（可选）；加载失败时自动 fallback 到默认 SVG 图标。 */
  imageUrl?: string
}

function BubbleAvatar({ type, visible, imageUrl }: BubbleAvatarProps) {
  return (
    <div className="h-8 w-8 shrink-0 sm:h-9 sm:w-9">
      {visible && (
        <Avatar className="ring-border/60 h-full w-full ring-1">
          {imageUrl ? <AvatarImage src={imageUrl} alt="" className="object-cover" /> : null}
          <AvatarFallback
            className={cn(
              'text-xs',
              type === 'user'
                ? 'bg-secondary text-secondary-foreground'
                : 'bg-primary-gradient text-primary-foreground'
            )}
          >
            {type === 'user' ? <User className="h-4 w-4" /> : <Bot className="h-4 w-4" />}
          </AvatarFallback>
        </Avatar>
      )}
    </div>
  )
}

function EmptyState({ botName }: { botName: string }) {
  const { t } = useTranslation()
  return (
    <div className="flex h-full flex-col items-center justify-center gap-3 px-6 py-16 text-center">
      <div className="bg-primary-gradient text-primary-foreground relative flex h-16 w-16 items-center justify-center rounded-2xl shadow-lg">
        <Sparkles className="h-7 w-7" />
      </div>
      <div className="space-y-1">
        <h2 className="text-base font-semibold sm:text-lg">
          {t('chat.message.empty', { bot: botName })}
        </h2>
        <p className="text-muted-foreground text-xs sm:text-sm">{t('chat.message.emptyHint')}</p>
      </div>
    </div>
  )
}

function RuntimeStatusIndicator({
  botDisplayName,
  status,
}: {
  botDisplayName: string
  status: ChatRuntimeStatus
}) {
  const { t } = useTranslation()
  const errorDetail =
    status.kind === 'error' ? (status.detail || '').replace(/\s+/g, ' ').trim() : ''
  const visibleErrorDetail =
    errorDetail.length > 120 ? `${errorDetail.slice(0, 120)}...` : errorDetail
  const retryText = status.retry
    ? t('chat.activity.retrySuffix', {
        attempt: status.retry.attempt,
        max: status.retry.maxAttempts,
      })
    : ''
  const label = t(`chat.activity.${status.kind}`, {
    bot: botDisplayName,
    retry: retryText,
  })
  const displayText =
    visibleErrorDetail && status.kind === 'error' ? `${label}: ${visibleErrorDetail}` : label

  return (
    <div className="mt-3 flex w-full items-end gap-2 sm:gap-3">
      <BubbleAvatar type="bot" visible={false} />
      <div
        className={cn(
          'flex max-w-[80%] items-center gap-2 rounded-2xl rounded-bl-md px-3.5 py-2 text-xs sm:max-w-[70%]',
          status.kind === 'error'
            ? 'border-destructive/30 bg-destructive/10 text-destructive border'
            : 'bg-muted/70 text-muted-foreground'
        )}
        role="status"
        aria-live="polite"
      >
        <span className="flex h-4 items-center gap-1" aria-hidden="true">
          <span
            className={cn(
              'h-1.5 w-1.5 animate-pulse rounded-full',
              status.kind === 'error' ? 'bg-destructive/80' : 'bg-primary/70'
            )}
          />
          <span
            className={cn(
              'h-1.5 w-1.5 animate-pulse rounded-full [animation-delay:150ms]',
              status.kind === 'error' ? 'bg-destructive/70' : 'bg-primary/60'
            )}
          />
          <span
            className={cn(
              'h-1.5 w-1.5 animate-pulse rounded-full [animation-delay:300ms]',
              status.kind === 'error' ? 'bg-destructive/60' : 'bg-primary/50'
            )}
          />
        </span>
        <span className="min-w-0 truncate" title={errorDetail || undefined}>
          {displayText}
        </span>
      </div>
    </div>
  )
}

/**
 * 聊天消息列表：支持连续同发送者消息分组、富文本与系统/错误信息样式。
 */
export const MessageList = memo(function MessageList({
  messages: incomingMessages,
  isLoadingHistory,
  botDisplayName,
  botQq,
  localBotAvatar = false,
  userName,
  userAvatarPlatform,
  userAvatarId,
  userAvatarVersion,
  language,
  runtimeStatus,
}: MessageListProps) {
  const { t } = useTranslation()
  // 历史数据可能包含同一消息的重复存储记录。按消息身份合并后再进行分组、
  // 定位和测量，避免不同高度的行共用虚拟列表缓存而持续触发更新。
  const messages = useMemo(
    () => Array.from(new Map(incomingMessages.map((message) => [message.id, message])).values()),
    [incomingMessages]
  )
  // 当前会话里的图片与表情，按出现顺序排列，供大图预览切换上一张/下一张。
  const galleryImages = useMemo(() => {
    const images = new Map<string, GalleryImage>()
    for (const message of messages) {
      if (message.message_type !== 'rich') continue
      for (const segment of message.segments ?? []) {
        if (segment.type !== 'image' && segment.type !== 'emoji') continue
        const src = String(segment.data)
        if (!images.has(src)) {
          images.set(src, {
            src,
            alt: segment.type === 'emoji' ? t('chat.media.emoji') : t('chat.media.image'),
          })
        }
      }
    }
    return Array.from(images.values())
  }, [messages, t])

  const viewportRef = useRef<HTMLDivElement>(null)
  const endRef = useRef<HTMLDivElement>(null)
  const messageRefs = useRef<Map<string, HTMLDivElement>>(new Map())
  const isNearBottomRef = useRef(true)
  const highlightFrameRef = useRef<number | null>(null)
  const highlightTimerRef = useRef<number | null>(null)
  const highlightedElementRef = useRef<HTMLDivElement | null>(null)
  const scrollAnchorsRef = useRef<ScrollAnchor[]>([])
  const scrollFrameRef = useRef<number | null>(null)
  const [playingMessageIds, setPlayingMessageIds] = useState<Set<string>>(() => new Set())

  const captureScrollAnchors = useCallback(() => {
    const viewport = viewportRef.current
    if (!viewport || isNearBottomRef.current) {
      scrollAnchorsRef.current = []
      return
    }

    const mounted = Array.from(messageRefs.current.entries())
      .map(([messageId, element]) => ({ messageId, element, index: Number(element.dataset.index) }))
      .filter((item) => Number.isFinite(item.index))
      .sort((left, right) => left.index - right.index)
    if (mounted.length === 0) {
      scrollAnchorsRef.current = []
      return
    }

    const viewportRect = viewport.getBoundingClientRect()
    let low = 0
    let high = mounted.length - 1
    let found = -1
    let foundRect: DOMRect | null = null
    while (low <= high) {
      const mid = (low + high) >>> 1
      const rect = mounted[mid].element.getBoundingClientRect()
      if (rect.bottom <= viewportRect.top) {
        low = mid + 1
      } else if (rect.top >= viewportRect.bottom) {
        high = mid - 1
      } else {
        found = mid
        foundRect = rect
        high = mid - 1
      }
    }
    if (found < 0 || !foundRect) {
      scrollAnchorsRef.current = []
      return
    }
    scrollAnchorsRef.current = [
      {
        messageId: mounted[found].messageId,
        offsetTop: foundRect.top - viewportRect.top,
      },
    ]
  }, [])

  useEffect(() => {
    const viewport = viewportRef.current
    if (!viewport) {
      return
    }

    const updateNearBottom = () => {
      if (scrollFrameRef.current !== null) return
      scrollFrameRef.current = window.requestAnimationFrame(() => {
        scrollFrameRef.current = null
        const distanceFromBottom =
          viewport.scrollHeight - viewport.scrollTop - viewport.clientHeight
        isNearBottomRef.current = distanceFromBottom <= 80
        captureScrollAnchors()
      })
    }
    // 新会话挂载时视口天然位于顶部，但首次展示应由下方 effect 自动定位到最新消息。
    // 此后只根据用户的真实滚动更新跟随状态，避免初始位置阻断首次到底部定位。
    viewport.addEventListener('scroll', updateNearBottom, { passive: true })
    return () => {
      viewport.removeEventListener('scroll', updateNearBottom)
      if (scrollFrameRef.current !== null) {
        window.cancelAnimationFrame(scrollFrameRef.current)
        scrollFrameRef.current = null
      }
    }
  }, [captureScrollAnchors])

  const messageIndexById = useMemo(
    () => new Map(messages.map((message, index) => [message.id, index])),
    [messages]
  )
  const rangeExtractor = useCallback(
    (range: Range) => {
      const indexes = new Set(defaultRangeExtractor(range))
      for (const messageId of playingMessageIds) {
        const index = messageIndexById.get(messageId)
        if (index !== undefined) {
          indexes.add(index)
        }
      }
      return Array.from(indexes).sort((left, right) => left - right)
    },
    [messageIndexById, playingMessageIds]
  )

  // TanStack Virtual 与 React Compiler 不兼容，保持现有虚拟列表实现
  // eslint-disable-next-line react-hooks/incompatible-library
  const rowVirtualizer = useVirtualizer({
    count: messages.length,
    getScrollElement: () => viewportRef.current,
    estimateSize: () => 96,
    getItemKey: (index) => messages[index]?.id ?? index,
    overscan: 8,
    rangeExtractor,
  })
  useVirtualizerUnmountGuard(rowVirtualizer)
  const virtualListSize = rowVirtualizer.getTotalSize()

  useLayoutEffect(() => {
    // 用户不在底部时，任何列表变化（加载历史、收到新消息、虚拟行重新测量）都必须
    // 保持当前可见消息相对视口的位置，避免内容高度变化造成视觉跳动。
    if (isNearBottomRef.current || messages.length === 0) {
      return
    }

    const anchor = scrollAnchorsRef.current.find((candidate) =>
      messageIndexById.has(candidate.messageId)
    )
    const viewport = viewportRef.current
    const target = anchor ? messageRefs.current.get(anchor.messageId) : null
    if (!anchor || !viewport || !target) {
      return
    }

    const viewportTop = viewport.getBoundingClientRect().top
    const offsetDelta = target.getBoundingClientRect().top - viewportTop - anchor.offsetTop
    if (Number.isFinite(offsetDelta) && Math.abs(offsetDelta) >= 0.5) {
      viewport.scrollTop += offsetDelta
    }
    captureScrollAnchors()
  }, [captureScrollAnchors, messageIndexById, messages, virtualListSize])

  useEffect(() => {
    if (!isNearBottomRef.current) {
      return
    }

    const frameId = window.requestAnimationFrame(() => {
      const viewport = viewportRef.current
      if (!viewport) {
        return
      }
      viewport.scrollTo({
        top: viewport.scrollHeight,
        behavior: 'auto',
      })
    })
    return () => window.cancelAnimationFrame(frameId)
  }, [messages, runtimeStatus, virtualListSize])

  useEffect(() => {
    return () => {
      if (highlightFrameRef.current !== null) {
        window.cancelAnimationFrame(highlightFrameRef.current)
      }
      if (highlightTimerRef.current !== null) {
        window.clearTimeout(highlightTimerRef.current)
      }
    }
  }, [])

  const scrollToMessage = useCallback(
    (messageId: string) => {
      const messageIndex = messageIndexById.get(messageId)
      if (messageIndex === undefined) {
        return false
      }

      rowVirtualizer.scrollToIndex(messageIndex, { align: 'center' })
      highlightedElementRef.current?.classList.remove('chat-message-flash')
      if (highlightFrameRef.current !== null) {
        window.cancelAnimationFrame(highlightFrameRef.current)
      }
      if (highlightTimerRef.current !== null) {
        window.clearTimeout(highlightTimerRef.current)
      }

      let attempts = 0
      const highlight = () => {
        const target = messageRefs.current.get(messageId)
        if (!target && attempts < 5) {
          attempts += 1
          highlightFrameRef.current = window.requestAnimationFrame(highlight)
          return
        }
        highlightFrameRef.current = null
        if (!target) {
          return
        }

        highlightedElementRef.current = target
        target.classList.add('chat-message-flash')
        highlightTimerRef.current = window.setTimeout(() => {
          target.classList.remove('chat-message-flash')
          if (highlightedElementRef.current === target) {
            highlightedElementRef.current = null
          }
          highlightTimerRef.current = null
        }, 1600)
      }
      highlightFrameRef.current = window.requestAnimationFrame(highlight)
      return true
    },
    [messageIndexById, rowVirtualizer]
  )

  const scrollContextValue = useMemo<ChatScrollContextValue>(
    () => ({ scrollToMessage }),
    [scrollToMessage]
  )

  const timeFormatter = useMemo(
    () =>
      new Intl.DateTimeFormat(language || 'zh-CN', {
        hour: '2-digit',
        minute: '2-digit',
      }),
    [language]
  )
  const formatTime = (timestamp: number) => timeFormatter.format(new Date(timestamp * 1000))

  const botAvatarUrl = useLocalBotAvatarUrl(botQq, localBotAvatar)
  const userAvatarUrl = useResolvedAvatarUrl(
    userAvatarPlatform,
    userAvatarId,
    'user',
    userAvatarVersion
  )

  const { measureElement } = rowVirtualizer
  const setMessageRowRef = useCallback(
    (node: HTMLDivElement | null) => {
      if (!node) {
        measureElement(null)
        return
      }
      measureElement(node)
      const messageId = node.dataset.messageId
      if (messageId) {
        messageRefs.current.set(messageId, node)
      }
      return () => {
        if (messageId && messageRefs.current.get(messageId) === node) {
          messageRefs.current.delete(messageId)
        }
        measureElement(null)
      }
    },
    [measureElement]
  )

  const handlePlayCapture = useCallback((event: SyntheticEvent<HTMLDivElement>) => {
    const messageId = event.currentTarget.dataset.messageId
    if (!messageId) return
    setPlayingMessageIds((current) => {
      if (current.has(messageId)) return current
      const next = new Set(current)
      next.add(messageId)
      return next
    })
  }, [])

  const handlePauseCapture = useCallback((event: SyntheticEvent<HTMLDivElement>) => {
    const messageId = event.currentTarget.dataset.messageId
    if (!messageId) return
    setPlayingMessageIds((current) => {
      if (!current.has(messageId)) return current
      const next = new Set(current)
      next.delete(messageId)
      return next
    })
  }, [])

  const isEmpty = messages.length === 0 && !isLoadingHistory

  return (
    <ImageGalleryProvider images={galleryImages}>
      <DataPanel padding="none" data-conversation-screen="true">
        <ScrollArea
          className="h-full w-full"
          contentClassName="!block w-full min-w-0"
          scrollbars="vertical"
          viewportRef={viewportRef}
          viewportClassName="[&>div]:!block [&>div]:!min-w-0 [&>div]:w-full"
        >
          {isEmpty ? (
            <EmptyState botName={botDisplayName} />
          ) : (
            <ChatScrollContext.Provider value={scrollContextValue}>
              <div data-conversation-messages="true" className="flex min-w-0 flex-col gap-1">
                <div className="relative w-full" style={{ height: `${virtualListSize}px` }}>
                  {rowVirtualizer.getVirtualItems().map((virtualRow) => {
                    const index = virtualRow.index
                    const message = messages[index]
                    if (!message) {
                      return null
                    }

                    const previous = messages[index - 1]
                    const sameGroup = Boolean(
                      previous &&
                      previous.type === message.type &&
                      (previous.sender?.user_id ?? previous.sender?.name) ===
                        (message.sender?.user_id ?? message.sender?.name)
                    )
                    let rowContent: ReactNode
                    let spacingClass = 'py-2'

                    // 系统消息：作为分隔条
                    if (message.type === 'system') {
                      rowContent = <MessageNotice>{message.content}</MessageNotice>
                    } else if (message.type === 'error') {
                      // 错误消息
                      rowContent = (
                        <div className="flex justify-center">
                          <div className="bg-destructive/10 text-destructive border-destructive/30 rounded-full border px-3 py-1 text-xs">
                            {message.content}
                          </div>
                        </div>
                      )
                    } else {
                      const isUser = message.type === 'user'
                      const bubbleType: 'user' | 'bot' = isUser ? 'user' : 'bot'
                      const senderName = message.sender?.name || (isUser ? userName : botDisplayName)
                      spacingClass = index === 0 ? 'pb-0.5' : sameGroup ? 'py-0.5' : 'pt-3 pb-0.5'
                      rowContent = (
                        <MessageBubble
                          name={senderName}
                          time={formatTime(message.timestamp)}
                          outgoing={isUser}
                          showMeta={!sameGroup}
                          avatar={
                            !sameGroup && (
                              <ConversationAvatar
                                name={senderName}
                                bot={!isUser}
                                src={bubbleType === 'bot' ? botAvatarUrl : userAvatarUrl}
                              />
                            )
                          }
                        >
                          <RenderMessageContent message={message} />
                        </MessageBubble>
                      )
                    }

                    return (
                      <div
                        key={message.id}
                        ref={setMessageRowRef}
                        data-index={virtualRow.index}
                        data-message-id={message.id}
                        className={cn('absolute top-0 left-0 w-full', spacingClass)}
                        style={{ transform: `translateY(${virtualRow.start}px)` }}
                        onPlayCapture={handlePlayCapture}
                        onPauseCapture={handlePauseCapture}
                      >
                        {rowContent}
                      </div>
                    )
                  })}
                </div>
                {runtimeStatus && (
                  <RuntimeStatusIndicator botDisplayName={botDisplayName} status={runtimeStatus} />
                )}
                <div ref={endRef} />
                {/* 用于读屏 / 避免悬空 */}
                <span className="sr-only" aria-live="polite">
                  {messages.length > 0 ? t('chat.sidebar.subtitle', { count: messages.length }) : ''}
                </span>
              </div>
            </ChatScrollContext.Provider>
          )}
        </ScrollArea>
      </DataPanel>
    </ImageGalleryProvider>
  )
})
