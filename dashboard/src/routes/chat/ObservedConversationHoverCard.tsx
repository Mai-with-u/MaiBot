import { useQuery } from '@tanstack/react-query'
import { useEffect, useRef, useState, type ReactNode } from 'react'

import { Popover, PopoverAnchor, PopoverContent } from '@/components/ui/popover'
import { getChatStreamDetail } from '@/lib/chat-management-api'

import { isFocusFlowId } from './observed-sessions'

export function ObservedConversationHoverCard({
  sessionId,
  name,
  platform,
  targetId,
  isGroupChat,
  status,
  preview,
  children,
}: {
  sessionId: string
  name: string
  platform?: string
  targetId?: string | null
  isGroupChat?: boolean
  status: ReactNode
  preview: string
  children: ReactNode
}) {
  const isFocus = isFocusFlowId(sessionId)
  const [open, setOpen] = useState(false)
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined)
  const clearTimer = () => clearTimeout(timer.current)
  const schedule = (nextOpen: boolean) => {
    clearTimer()
    timer.current = setTimeout(() => setOpen(nextOpen), nextOpen ? 350 : 200)
  }
  useEffect(() => () => clearTimeout(timer.current), [])

  // 只有真实聊天流有学习规则和查看频率；共享流展示组级状态，不查询聊天配置。
  const detail = useQuery({
    queryKey: ['chat-stream-detail', sessionId],
    queryFn: () => getChatStreamDetail(sessionId),
    enabled: open && !isFocus,
    staleTime: 0,
    refetchInterval: open && !isFocus ? 30_000 : false,
  })

  return (
    <Popover
      open={open}
      onOpenChange={(value) => {
        clearTimer()
        setOpen(value)
      }}
    >
      <PopoverAnchor asChild>
        <div
          data-conversation-hover-anchor="true"
          onPointerEnter={(event) => {
            if (event.pointerType === 'mouse') schedule(true)
          }}
          onPointerLeave={() => schedule(false)}
          onFocus={() => schedule(true)}
          onBlur={(event) => {
            if (!event.currentTarget.contains(event.relatedTarget)) schedule(false)
          }}
          onClickCapture={() => {
            clearTimer()
            setOpen(false)
          }}
        >
          {children}
        </div>
      </PopoverAnchor>
      <PopoverContent
        side="right"
        align="start"
        sideOffset={12}
        collisionPadding={12}
        aria-label={`${name}的聊天流信息`}
        className="w-80 max-w-[calc(100vw-1.5rem)] space-y-3 text-xs"
        onOpenAutoFocus={(event) => event.preventDefault()}
        onCloseAutoFocus={(event) => event.preventDefault()}
        onPointerEnter={clearTimer}
        onPointerLeave={() => schedule(false)}
        onFocus={clearTimer}
        onBlur={(event) => {
          if (!event.currentTarget.contains(event.relatedTarget)) schedule(false)
        }}
      >
        <div className="space-y-1">
          <p className="text-sm font-semibold break-words">{name}</p>
          <p className="text-muted-foreground break-all">
            {isFocus ? (
              'Focus 共享流'
            ) : (
              <>
                {platform ? `${platform} · ` : ''}
                {isGroupChat ? '群聊' : '私聊'}
                {targetId ? ` · ${targetId}` : ''}
              </>
            )}
          </p>
          <div>{status}</div>
        </div>
        {isFocus ? (
          <p className="text-muted-foreground">
            组内消息统一进入同一个 Planner，由工具选择回复目标。
          </p>
        ) : detail.isError ? (
          <p role="alert" className="text-destructive">
            聊天流信息加载失败，请重新悬停重试。
          </p>
        ) : detail.data ? (
          <dl className="space-y-2 border-y py-3">
            {(['expression', 'jargon'] as const).map((kind) => (
              <div key={kind} className="flex items-center justify-between gap-3">
                <dt className="text-muted-foreground">{kind === 'expression' ? '表达' : '黑话'}</dt>
                <dd>
                  学习{detail.data[kind].learn ? '开启' : '关闭'}
                  {' · '}使用{detail.data[kind].use ? '开启' : '关闭'}
                </dd>
              </div>
            ))}
            <div className="flex items-center justify-between gap-3">
              <dt className="text-muted-foreground">当前查看频率</dt>
              <dd className="font-medium">{detail.data.talk_frequency.effective_value_label}</dd>
            </div>
          </dl>
        ) : (
          <p role="status" className="text-muted-foreground">
            正在加载学习状态和查看频率…
          </p>
        )}
        <div className="space-y-1">
          <p className="text-muted-foreground">最近消息</p>
          <p className="line-clamp-3 break-words">{preview}</p>
        </div>
      </PopoverContent>
    </Popover>
  )
}
