/* eslint-disable react-refresh/only-export-components -- 本模块同时导出提示解析纯函数、常量与交互式提示组件。 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Check, Copy, Info } from 'lucide-react'

import { MotionIconSwap } from '@/components/motion'
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover'
import type { FieldHintDisplay } from '@/lib/plugin-api/types'
import { cn } from '@/lib/utils'

export type { FieldHintDisplay } from '@/lib/plugin-api/types'

/** 对象子字段提示保留在控件下方的最大字数（不含换行、路径与显式复制文本） */
export const ITEM_INLINE_HINT_MAX_LENGTH = 36

const HOVER_OPEN_DELAY_MS = 150
const HOVER_CLOSE_DELAY_MS = 180
const COPY_FEEDBACK_DURATION_MS = 1800
const COPY_ERROR_DURATION_MS = 2500

const WINDOWS_DRIVE_PATH_PATTERN = /^[A-Za-z]:[\\/][^，。；！？\r\n]+$/
const UNC_PATH_PATTERN = /^\\\\[^\\/\s]+\\[^，。；！？\r\n]+$/
const UNIX_PATH_PATTERN = /^~?\/(?:[^/\s]+\/)+[^\s]*$/
const BACKTICK_LINE_PATTERN = /^`([^`\r\n]+)`$/

export type HintSegment =
  | {
      kind: 'text'
      text: string
    }
  | {
      kind: 'copy'
      text: string
      isPath: boolean
      label?: string
    }

export interface ParsedHintSegments {
  segments: HintSegment[]
  hasCopyable: boolean
}

export interface ResolveFieldHintDisplayOptions {
  hint?: string
  hintDisplay?: FieldHintDisplay
  copyText?: string
  context: 'field' | 'item'
}

export interface RichHintContentProps {
  hint?: string
  copyText?: string
  copyLabel?: string
  variant?: 'inline' | 'popover'
  className?: string
}

export interface FieldHintPopoverProps {
  label: string
  hint?: string
  copyText?: string
  copyLabel?: string
  side?: 'top' | 'right' | 'bottom' | 'left'
  align?: 'start' | 'center' | 'end'
  className?: string
}

/**
 * 判断单行文本是否为适合独立复制的路径（Windows 盘符、UNC 或 Unix 绝对/家目录路径）。
 */
export function isCopyablePathLine(line: string): boolean {
  const trimmed = line.trim()
  if (!trimmed) return false
  return (
    WINDOWS_DRIVE_PATH_PATTERN.test(trimmed) ||
    UNC_PATH_PATTERN.test(trimmed) ||
    UNIX_PATH_PATTERN.test(trimmed)
  )
}

/**
 * 提取整行被反引号包裹的可复制内容（例如 `` `D:\path\to\dir` ``）。
 */
export function extractBacktickCopyLine(line: string): string | null {
  const trimmed = line.trim()
  const match = BACKTICK_LINE_PATTERN.exec(trimmed)
  if (!match) return null
  const inner = match[1].trim()
  return inner || null
}

/**
 * 将提示文本与显式 copyText 解析为普通文本段落和可点击复制段落。
 */
export function parseHintSegments(
  hint?: string,
  copyText?: string,
  copyLabel?: string
): ParsedHintSegments {
  const segments: HintSegment[] = []
  let textLines: string[] = []

  const flushText = () => {
    if (textLines.length === 0) return
    const joined = textLines.join('\n').trim()
    if (joined) {
      segments.push({ kind: 'text', text: joined })
    }
    textLines = []
  }

  if (hint) {
    for (const rawLine of hint.split(/\r?\n/)) {
      const trimmed = rawLine.trim()
      const backtickContent = extractBacktickCopyLine(trimmed)
      if (backtickContent) {
        flushText()
        segments.push({
          kind: 'copy',
          text: backtickContent,
          isPath: isCopyablePathLine(backtickContent),
        })
        continue
      }

      if (trimmed && isCopyablePathLine(trimmed)) {
        flushText()
        segments.push({
          kind: 'copy',
          text: trimmed,
          isPath: true,
        })
        continue
      }

      if (!trimmed && textLines.length === 0) {
        continue
      }
      textLines.push(rawLine)
    }
    flushText()
  }

  const normalizedCopyText = copyText?.trim()
  const normalizedCopyLabel = copyLabel?.trim() || undefined
  if (normalizedCopyText) {
    const existingCopySegment = segments.find(
      (segment): segment is Extract<HintSegment, { kind: 'copy' }> =>
        segment.kind === 'copy' && segment.text === normalizedCopyText
    )
    if (existingCopySegment) {
      if (normalizedCopyLabel) {
        existingCopySegment.label = normalizedCopyLabel
      }
    } else {
      segments.push({
        kind: 'copy',
        text: normalizedCopyText,
        isPath: isCopyablePathLine(normalizedCopyText),
        label: normalizedCopyLabel,
      })
    }
  }

  return {
    segments,
    hasCopyable: segments.some((segment) => segment.kind === 'copy'),
  }
}

/**
 * 解析字段提示的最终展示模式：
 * - 显式指定 `hint_display` 时始终以其为准；
 * - 顶层字段默认 `inline`；
 * - 对象数组子字段默认对短单行用 `inline`，多行、超 36 字、含独立路径或显式 `copyText` 时收进 `popover`。
 */
export function resolveFieldHintDisplay({
  hint,
  hintDisplay,
  copyText,
  context,
}: ResolveFieldHintDisplayOptions): FieldHintDisplay {
  if (hintDisplay === 'inline' || hintDisplay === 'popover') {
    return hintDisplay
  }
  if (context === 'field') {
    return 'inline'
  }

  const normalizedHint = hint?.trim() ?? ''
  const normalizedCopyText = copyText?.trim() ?? ''
  if (normalizedCopyText.length > 0) {
    return 'popover'
  }
  if (normalizedHint.includes('\n')) {
    return 'popover'
  }
  if (parseHintSegments(hint).hasCopyable) {
    return 'popover'
  }
  if (normalizedHint.length > ITEM_INLINE_HINT_MAX_LENGTH) {
    return 'popover'
  }
  return 'inline'
}

/**
 * 将文本复制到剪贴板；在非 HTTPS 局域网等环境中自动降级到 `execCommand('copy')`。
 */
export async function copyTextToClipboard(text: string): Promise<boolean> {
  if (
    typeof navigator !== 'undefined' &&
    navigator.clipboard &&
    typeof navigator.clipboard.writeText === 'function'
  ) {
    try {
      await navigator.clipboard.writeText(text)
      return true
    } catch {
      /* 非 HTTPS 或权限受限时尝试 execCommand 降级 */
    }
  }

  if (typeof document === 'undefined' || !document.body) {
    return false
  }

  const textarea = document.createElement('textarea')
  textarea.value = text
  textarea.readOnly = true
  textarea.setAttribute('aria-hidden', 'true')
  textarea.setAttribute('data-clipboard-helper', 'true')
  textarea.style.position = 'fixed'
  textarea.style.top = '-9999px'
  textarea.style.left = '-9999px'
  textarea.style.opacity = '0'

  document.body.appendChild(textarea)
  try {
    textarea.focus({ preventScroll: true })
    textarea.select()
    textarea.setSelectionRange(0, text.length)
    return typeof document.execCommand === 'function' ? document.execCommand('copy') : false
  } catch {
    return false
  } finally {
    textarea.remove()
  }
}

function CopyableHintBlock({
  text,
  isPath,
  label,
}: {
  text: string
  isPath: boolean
  label?: string
}) {
  const [status, setStatus] = useState<'idle' | 'copied' | 'error'>('idle')
  const timerRef = useRef<number | null>(null)

  useEffect(
    () => () => {
      if (timerRef.current !== null) {
        window.clearTimeout(timerRef.current)
      }
    },
    []
  )

  const idleLabel = label?.trim() || (isPath ? '点击路径复制' : '点击复制')
  const feedbackLabel =
    status === 'copied'
      ? '已复制'
      : status === 'error'
        ? '复制失败，请手动选中复制'
        : idleLabel

  const handleCopy = async () => {
    const ok = await copyTextToClipboard(text)
    if (timerRef.current !== null) {
      window.clearTimeout(timerRef.current)
    }
    if (ok) {
      setStatus('copied')
      timerRef.current = window.setTimeout(() => setStatus('idle'), COPY_FEEDBACK_DURATION_MS)
    } else {
      setStatus('error')
      timerRef.current = window.setTimeout(() => setStatus('idle'), COPY_ERROR_DURATION_MS)
    }
  }

  return (
    <button
      type="button"
      data-copy-text={text}
      data-copy-status={status}
      aria-label={`复制 ${text}`}
      title={feedbackLabel}
      onClick={(event) => {
        event.stopPropagation()
        void handleCopy()
      }}
      className={cn(
        'group/copy bg-muted/60 hover:bg-muted border-border/70 hover:border-primary/40 focus-visible:ring-ring/50',
        'w-full cursor-pointer rounded-lg border px-2.5 py-2 text-left transition-colors outline-none focus-visible:ring-2'
      )}
    >
      <span className="text-primary decoration-primary/40 block font-mono text-xs leading-relaxed break-all underline underline-offset-2">
        {text}
      </span>
      <span
        aria-live="polite"
        className={cn(
          'mt-1 inline-flex items-center gap-1 text-[11px] leading-none transition-colors',
          status === 'copied'
            ? 'text-emerald-600 dark:text-emerald-400'
            : status === 'error'
              ? 'text-destructive'
              : 'text-muted-foreground group-hover/copy:text-foreground'
        )}
      >
        <MotionIconSwap
          iconKey={status === 'copied' ? 'copied' : 'copy'}
          className="inline-flex shrink-0 items-center justify-center"
        >
          {status === 'copied' ? <Check className="size-3" /> : <Copy className="size-3" />}
        </MotionIconSwap>
        <span>{feedbackLabel}</span>
      </span>
    </button>
  )
}

/**
 * 富文本字段提示内容：支持普通多行文本与可一键复制的独立路径/命令块。
 */
export function RichHintContent({
  hint,
  copyText,
  copyLabel,
  variant = 'inline',
  className,
}: RichHintContentProps) {
  const { segments, hasCopyable } = useMemo(
    () => parseHintSegments(hint, copyText, copyLabel),
    [hint, copyText, copyLabel]
  )

  if (segments.length === 0) {
    return null
  }

  if (variant === 'inline' && !hasCopyable && segments.length === 1 && segments[0].kind === 'text') {
    return (
      <p
        className={cn(
          'text-muted-foreground text-xs leading-relaxed whitespace-pre-line [overflow-wrap:anywhere]',
          className
        )}
      >
        {segments[0].text}
      </p>
    )
  }

  return (
    <div className={cn('space-y-2', className)}>
      {segments.map((segment, index) =>
        segment.kind === 'text' ? (
          <p
            key={`text-${index}`}
            className={cn(
              'text-xs leading-relaxed whitespace-pre-line [overflow-wrap:anywhere]',
              variant === 'popover' ? 'text-popover-foreground/90' : 'text-muted-foreground'
            )}
          >
            {segment.text}
          </p>
        ) : (
          <CopyableHintBlock
            key={`copy-${index}-${segment.text}`}
            text={segment.text}
            isPath={segment.isPath}
            label={segment.label}
          />
        )
      )}
    </div>
  )
}

/**
 * 字段标签旁的可交互提示浮层触发器：
 * 支持悬停延迟展开（鼠标滑入浮层内不关闭，便于点击复制路径）、点击固定/收起及 Esc/外部点击关闭。
 */
export function FieldHintPopover({
  label,
  hint,
  copyText,
  copyLabel,
  side = 'top',
  align = 'start',
  className,
}: FieldHintPopoverProps) {
  const [open, setOpen] = useState(false)
  const [pinned, setPinned] = useState(false)
  const openTimerRef = useRef<number | null>(null)
  const closeTimerRef = useRef<number | null>(null)

  const clearTimers = useCallback(() => {
    if (openTimerRef.current !== null) {
      window.clearTimeout(openTimerRef.current)
      openTimerRef.current = null
    }
    if (closeTimerRef.current !== null) {
      window.clearTimeout(closeTimerRef.current)
      closeTimerRef.current = null
    }
  }, [])

  useEffect(() => clearTimers, [clearTimers])

  const hasContent = Boolean(hint?.trim() || copyText?.trim())
  if (!hasContent) {
    return null
  }

  const handleTriggerPointerEnter = (pointerType: string) => {
    if (pointerType === 'touch') return
    if (closeTimerRef.current !== null) {
      window.clearTimeout(closeTimerRef.current)
      closeTimerRef.current = null
    }
    if (!open && openTimerRef.current === null) {
      openTimerRef.current = window.setTimeout(() => {
        openTimerRef.current = null
        setOpen(true)
      }, HOVER_OPEN_DELAY_MS)
    }
  }

  const handlePointerLeaveToClose = (pointerType: string) => {
    if (pointerType === 'touch') return
    if (openTimerRef.current !== null) {
      window.clearTimeout(openTimerRef.current)
      openTimerRef.current = null
    }
    if (!pinned) {
      if (closeTimerRef.current !== null) {
        window.clearTimeout(closeTimerRef.current)
      }
      closeTimerRef.current = window.setTimeout(() => {
        closeTimerRef.current = null
        setOpen(false)
      }, HOVER_CLOSE_DELAY_MS)
    }
  }

  const handleContentPointerEnter = (pointerType: string) => {
    if (pointerType === 'touch') return
    if (closeTimerRef.current !== null) {
      window.clearTimeout(closeTimerRef.current)
      closeTimerRef.current = null
    }
  }

  return (
    <Popover
      open={open}
      onOpenChange={(nextOpen) => {
        clearTimers()
        if (!nextOpen) {
          setPinned(false)
          setOpen(false)
        } else {
          setOpen(true)
        }
      }}
    >
      <PopoverTrigger asChild>
        <button
          type="button"
          aria-label={`${label}说明`}
          data-dashboard-info-trigger="true"
          data-pinned={pinned ? 'true' : 'false'}
          onPointerEnter={(event) => handleTriggerPointerEnter(event.pointerType)}
          onPointerLeave={(event) => handlePointerLeaveToClose(event.pointerType)}
          onClick={(event) => {
            event.preventDefault()
            event.stopPropagation()
            clearTimers()
            if (pinned) {
              setPinned(false)
              setOpen(false)
            } else {
              setPinned(true)
              setOpen(true)
            }
          }}
          className={cn(
            'focus-visible:outline-ring inline-flex size-[18px] shrink-0 items-center justify-center rounded-full transition-colors focus-visible:outline-2 focus-visible:outline-offset-2',
            pinned || open
              ? 'bg-primary/10 text-primary'
              : 'text-muted-foreground hover:text-foreground',
            className
          )}
        >
          <Info aria-hidden="true" className="size-3.5" />
        </button>
      </PopoverTrigger>
      <PopoverContent
        side={side}
        align={align}
        sideOffset={6}
        onOpenAutoFocus={(event) => {
          if (!pinned) {
            event.preventDefault()
          }
        }}
        onFocusOutside={(event) => {
          const target = event.target as HTMLElement | null
          if (target?.closest?.('[data-clipboard-helper="true"]')) {
            event.preventDefault()
          }
        }}
        onPointerEnter={(event) => handleContentPointerEnter(event.pointerType)}
        onPointerLeave={(event) => handlePointerLeaveToClose(event.pointerType)}
        className="border-border/80 max-h-72 w-80 max-w-[min(22rem,calc(100vw-2rem))] overflow-y-auto rounded-xl p-3 shadow-lg"
      >
        <RichHintContent
          hint={hint}
          copyText={copyText}
          copyLabel={copyLabel}
          variant="popover"
        />
      </PopoverContent>
    </Popover>
  )
}
