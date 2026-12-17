import { DataPagination } from '@/components/ui/data-pagination'
/**
 * 表达方式审核器弹窗组件
 *
 * 功能：
 * 1. 分页显示待审核/已通过的表达方式
 * 2. 支持单条通过/拒绝
 * 3. 支持批量操作
 * 4. 冲突检测（防止与并发审核操作冲突）
 */

import { type ReactNode, useCallback, useEffect, useRef, useState } from 'react'
import { animate, motion, type MotionValue, useMotionValue, useTransform } from 'motion/react'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Badge } from '@/components/ui/badge'
import { ShortcutKbd } from '@/components/ui/kbd'
import { ScrollArea } from '@/components/ui/scroll-area'
import { VirtualList } from '@/components/ui/virtual-list'
import { Checkbox } from '@/components/ui/checkbox'
import { Tabs, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { ThinkingIllustration } from '@/components/ui/thinking-illustration'
import { toast } from '@/hooks/use-toast'
import {
  CheckCircle2,
  XCircle,
  Clock,
  Search,
  RefreshCw,
  User,
  AlertCircle,
  List,
  Zap,
  X,
  Ban,
} from 'lucide-react'
import { useMotion } from '@/lib/motion'
import { cn } from '@/lib/utils'
import {
  getReviewStats,
  getReviewList,
  batchReviewExpressions,
  getChatList,
} from '@/lib/expression-api'
import type { Expression, ReviewStats, ChatInfo, BatchReviewItem } from '@/types/expression'

interface ExpressionReviewerProps {
  open?: boolean
  onOpenChange?: (open: boolean) => void
  embedded?: boolean
  className?: string
  mode?: 'list' | 'quick'
  onReviewed?: () => void
}

const MAX_RECENT_QUICK_EXCLUDED_IDS = 60
const QUICK_PAGE_SIZE = 20

function appendBoundedIds(existing: number[], incoming: number[], limit: number): number[] {
  if (incoming.length === 0) return existing.slice(-limit)
  const next = existing.slice()
  const seen = new Set(next)
  for (const id of incoming) {
    if (seen.has(id)) continue
    seen.add(id)
    next.push(id)
  }
  return next.length > limit ? next.slice(-limit) : next
}

function getBehindCardBaseStyle(index: number) {
  const randomRotate = (index * 7) % 5
  const randomX = (index * 13) % 7
  return {
    scale: 1 - index * 0.05,
    translateY: index * 12,
    rotate: (index % 2 === 0 ? 1 : -1) * (index * 2) + randomRotate,
    translateX: (index % 2 === 0 ? -1 : 1) * (index * 4) + randomX,
  }
}

function QuickCardBody({
  expr,
  reviewBadge,
  chatName,
  formattedTime,
}: {
  expr: Expression
  reviewBadge: ReactNode
  chatName: string
  formattedTime: string
}) {
  return (
    <>
      <div className="min-h-0 flex-1 space-y-3 overflow-hidden">
        <div className="flex items-center justify-between">
          <span className="text-muted-foreground font-mono text-sm">#{expr.id}</span>
          <div className="flex items-center gap-2">{reviewBadge}</div>
        </div>
        <div className="space-y-1.5">
          <div className="text-muted-foreground text-xs font-medium">情景</div>
          <div
            data-quick-review-situation="true"
            className="bg-muted/30 border-border/50 rounded-lg border p-3"
          >
            <p className="line-clamp-3 text-base leading-relaxed font-medium break-words sm:text-lg">
              {expr.situation}
            </p>
          </div>
        </div>
        <div className="min-h-0 space-y-1.5">
          <div className="text-muted-foreground text-xs font-medium">风格</div>
          <div className="flex max-h-24 flex-wrap gap-2 overflow-y-auto pr-1">
            {expr.style.split(/[,，]/).map((s, i) => (
              <Badge key={i} variant="secondary" className="font-normal">
                {s.trim()}
              </Badge>
            ))}
          </div>
        </div>
      </div>
      <div className="text-muted-foreground mt-3 flex shrink-0 items-center justify-between gap-3 border-t pt-3 text-xs">
        <div className="flex min-w-0 items-center gap-2">
          <div className="bg-primary/10 text-primary flex h-6 w-6 items-center justify-center rounded-full">
            <User className="h-3 w-3" />
          </div>
          <span title={chatName} className="truncate font-medium">
            {chatName}
          </span>
        </div>
        <span className="shrink-0 tabular-nums">{formattedTime}</span>
      </div>
    </>
  )
}

function BehindQuickCard({
  expr,
  index,
  cardX,
  reviewBadge,
  chatName,
  formattedTime,
}: {
  expr: Expression
  index: number
  cardX: MotionValue<number>
  reviewBadge: ReactNode
  chatName: string
  formattedTime: string
}) {
  const base = getBehindCardBaseStyle(index)
  const target = getBehindCardBaseStyle(index - 1)
  const progress = useTransform(cardX, (x) => Math.min(Math.abs(x) / 200, 1))
  const transform = useTransform(progress, (p) => {
    const currentScale = base.scale + (target.scale - base.scale) * p
    const currentTranslateY = base.translateY + (target.translateY - base.translateY) * p
    const currentRotate = base.rotate + (target.rotate - base.rotate) * p
    const currentTranslateX = base.translateX + (target.translateX - base.translateX) * p
    return `translate3d(${currentTranslateX}px, ${currentTranslateY}px, 0) scale(${currentScale}) rotate(${currentRotate}deg)`
  })
  const filter = useTransform(progress, (p) => `blur(${Math.max(0, index * 1.5 - p)}px)`)

  return (
    <motion.div
      role="option"
      id={`quick-expr-${expr.id}`}
      aria-selected={false}
      data-quick-review-card="behind"
      className="bg-card flex h-full min-h-0 flex-col overflow-hidden rounded-xl border p-5 shadow-xl select-none sm:p-6"
      style={{
        zIndex: 5 - index,
        position: 'absolute',
        width: '100%',
        opacity: 1 - index * 0.15,
        transform,
        filter,
        pointerEvents: 'none',
      }}
    >
      <QuickCardBody
        expr={expr}
        reviewBadge={reviewBadge}
        chatName={chatName}
        formattedTime={formattedTime}
      />
    </motion.div>
  )
}

export function ExpressionReviewer({
  open = true,
  onOpenChange = () => undefined,
  embedded = false,
  className,
  mode,
  onReviewed,
}: ExpressionReviewerProps) {
  // 审核模式：list（列表模式）或 quick（快速审核模式）
  const [internalReviewMode, setInternalReviewMode] = useState<'list' | 'quick'>('list')
  const reviewMode = mode ?? internalReviewMode
  const showModeSwitcher = mode === undefined
  const [stats, setStats] = useState<ReviewStats | null>(null)
  const [expressions, setExpressions] = useState<Expression[]>([])

  // 快速审核模式状态
  const [quickFilterType, setQuickFilterType] = useState<'unchecked' | 'passed'>('unchecked')
  const [quickExpressions, setQuickExpressions] = useState<Expression[]>([])
  const quickExpressionsRef = useRef<Expression[]>([])
  const quickExcludedIdsRef = useRef<number[]>([])
  const quickReviewedIdsRef = useRef<Set<number>>(new Set())
  const quickPageRef = useRef(1)
  const [quickCurrentIndex, setQuickCurrentIndex] = useState(0)
  const [quickLoading, setQuickLoading] = useState(false)
  const quickLoadingRef = useRef(false)
  const [quickTotal, setQuickTotal] = useState(0)
  const [quickHasMore, setQuickHasMore] = useState(true)
  const [isAnimating, setIsAnimating] = useState(false)
  const isAnimatingRef = useRef(false)
  const mountedRef = useRef(true)
  const timersRef = useRef<Set<ReturnType<typeof setTimeout>>>(new Set())
  const statsRequestIdRef = useRef(0)
  const listRequestIdRef = useRef(0)
  const chatNamesRequestIdRef = useRef(0)
  const quickRequestIdRef = useRef(0)
  const {
    enabled: motionEnabled,
    profile: motionProfile,
    transitions: motionTransitions,
    duration: motionDuration,
  } = useMotion()
  const cardX = useMotionValue(0)
  const cardOpacity = useMotionValue(1)
  const cardRotate = useMotionValue(0)
  const leftBadgeOpacity = useTransform(cardX, (x) => (x < -50 ? 1 : 0))
  const leftBadgeScale = useTransform(cardX, (x) => (x < -50 ? 1.1 : 1))
  const rightBadgeOpacity = useTransform(cardX, (x) => (x > 50 ? 1 : 0))
  const rightBadgeScale = useTransform(cardX, (x) => (x > 50 ? 1.1 : 1))
  const invalidLeftOpacity = useTransform(cardX, (x) => (x < -10 ? 1 : 0))
  const invalidRightOpacity = useTransform(cardX, (x) => (x > 10 ? 1 : 0))
  const invalidAnyOpacity = useTransform(cardX, (x) => (Math.abs(x) > 10 ? 1 : 0))
  const [conflictId, setConflictId] = useState<number | null>(null)
  const cardRef = useRef<HTMLDivElement>(null)
  const dragStartRef = useRef<{ x: number; y: number } | null>(null)
  const isDraggingRef = useRef(false)

  const setAnimatingState = useCallback((next: boolean) => {
    isAnimatingRef.current = next
    setIsAnimating(next)
  }, [])

  const scheduleTimer = useCallback((callback: () => void, delayMs: number) => {
    const timerId = setTimeout(() => {
      timersRef.current.delete(timerId)
      if (!mountedRef.current) return
      callback()
    }, delayMs)
    timersRef.current.add(timerId)
    return timerId
  }, [])

  const clearAllTimers = useCallback(() => {
    for (const timerId of timersRef.current) {
      clearTimeout(timerId)
    }
    timersRef.current.clear()
  }, [])

  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
      clearAllTimers()
      cardX.stop()
      cardRotate.stop()
      cardOpacity.stop()
    }
  }, [cardOpacity, cardRotate, cardX, clearAllTimers])

  const setCardTransformImmediate = useCallback(
    (x: number, rotate: number, opacity: number) => {
      cardX.jump(x)
      cardRotate.jump(rotate)
      cardOpacity.jump(opacity)
    },
    [cardOpacity, cardRotate, cardX]
  )

  const animateCardTransform = useCallback(
    (x: number, rotate: number, opacity: number) => {
      if (!motionEnabled) {
        setCardTransformImmediate(x, rotate, opacity)
        return
      }
      animate(cardX, x, motionTransitions.spring)
      animate(cardRotate, rotate, motionTransitions.spring)
      animate(cardOpacity, opacity, motionTransitions.spring)
    },
    [
      cardOpacity,
      cardRotate,
      cardX,
      motionEnabled,
      motionTransitions.spring,
      setCardTransformImmediate,
    ]
  )

  useEffect(() => {
    quickExpressionsRef.current = quickExpressions
  }, [quickExpressions])
  const [loading, setLoading] = useState(false)
  const [total, setTotal] = useState(0)
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(20)
  const [filterType, setFilterType] = useState<'unchecked' | 'passed' | 'all'>('unchecked')
  const [search, setSearch] = useState('')
  const [searchInput, setSearchInput] = useState('')
  const [selectedIds, setSelectedIds] = useState<Set<number>>(new Set())
  const [processingIds, setProcessingIds] = useState<Set<number>>(new Set())
  const [chatNameMap, setChatNameMap] = useState<Map<string, string>>(new Map())

  // 加载统计数据
  const loadStats = useCallback(async () => {
    const requestId = ++statsRequestIdRef.current
    try {
      const result = await getReviewStats()
      if (!mountedRef.current || statsRequestIdRef.current !== requestId) return
      setStats(result)
    } catch (error) {
      console.error('加载统计失败:', error)
    }
  }, [])

  // 加载列表
  const loadList = useCallback(async () => {
    const requestId = ++listRequestIdRef.current
    try {
      setLoading(true)
      const result = await getReviewList({
        page,
        page_size: pageSize,
        filter_type: filterType,
        search: search || undefined,
      })
      if (!mountedRef.current || listRequestIdRef.current !== requestId) return
      setExpressions(result.data)
      setTotal(result.total)
    } catch (error) {
      if (!mountedRef.current || listRequestIdRef.current !== requestId) return
      toast({
        title: '加载失败',
        description: error instanceof Error ? error.message : '无法加载列表',
        variant: 'destructive',
      })
    } finally {
      if (mountedRef.current && listRequestIdRef.current === requestId) {
        setLoading(false)
      }
    }
  }, [page, pageSize, filterType, search])

  // 加载聚天名称映射
  const loadChatNames = useCallback(async () => {
    const requestId = ++chatNamesRequestIdRef.current
    try {
      const result = await getChatList()
      if (!mountedRef.current || chatNamesRequestIdRef.current !== requestId) return
      const nameMap = new Map<string, string>()
      result.forEach((chat: ChatInfo) => {
        nameMap.set(chat.chat_id, chat.chat_name)
      })
      setChatNameMap(nameMap)
    } catch (error) {
      console.error('加载聚天名称失败:', error)
    }
  }, [])

  // 快速审核模式 - 加载数据
  const loadQuickList = useCallback(
    async (resetIndex = true, append = false) => {
      if (append && quickLoadingRef.current) return

      const requestId = ++quickRequestIdRef.current
      const isPassedMode = quickFilterType === 'passed'
      const requestPage = isPassedMode ? (append ? quickPageRef.current + 1 : 1) : 1
      try {
        quickLoadingRef.current = true
        setQuickLoading(true)
        const excludedIds = isPassedMode
          ? []
          : append
            ? appendBoundedIds(
                quickExcludedIdsRef.current,
                quickExpressionsRef.current.map((e) => e.id),
                MAX_RECENT_QUICK_EXCLUDED_IDS
              )
            : []
        const result = await getReviewList({
          page: requestPage,
          page_size: QUICK_PAGE_SIZE,
          filter_type: quickFilterType,
          order: isPassedMode ? 'latest' : 'random',
          exclude_ids: excludedIds.length > 0 ? excludedIds : undefined,
        })
        if (!mountedRef.current || quickRequestIdRef.current !== requestId) return

        if (isPassedMode) {
          quickPageRef.current = requestPage
        }

        if (append) {
          const existingIds = new Set(quickExpressionsRef.current.map((e) => e.id))
          const newItems = result.data.filter(
            (e: Expression) => !existingIds.has(e.id) && !quickReviewedIdsRef.current.has(e.id)
          )

          setQuickExpressions((prev) => [...prev, ...newItems])
          if (isPassedMode) {
            setQuickTotal(result.total)
            setQuickHasMore(result.data.length > 0 && requestPage * QUICK_PAGE_SIZE < result.total)
          } else {
            quickExcludedIdsRef.current = appendBoundedIds(
              quickExcludedIdsRef.current,
              newItems.map((expr: Expression) => expr.id),
              MAX_RECENT_QUICK_EXCLUDED_IDS
            )
            const excludedSet = new Set(excludedIds)
            const excludedLoadedCount = quickExpressionsRef.current.filter((e) =>
              excludedSet.has(e.id)
            ).length
            setQuickTotal(excludedLoadedCount + result.total)
            setQuickHasMore(newItems.length > 0 && result.total > newItems.length)
          }
        } else {
          quickReviewedIdsRef.current.clear()
          quickExcludedIdsRef.current = isPassedMode
            ? []
            : appendBoundedIds(
                [],
                result.data.map((expr: Expression) => expr.id),
                MAX_RECENT_QUICK_EXCLUDED_IDS
              )
          setQuickExpressions(result.data)
          setQuickTotal(result.total)
          setQuickHasMore(
            isPassedMode
              ? result.data.length > 0 && requestPage * QUICK_PAGE_SIZE < result.total
              : result.total > result.data.length
          )
        }

        if (resetIndex) {
          setQuickCurrentIndex(0)
        }
      } catch (error) {
        if (!mountedRef.current || quickRequestIdRef.current !== requestId) return
        toast({
          title: '加载失败',
          description: error instanceof Error ? error.message : '无法加载列表',
          variant: 'destructive',
        })
      } finally {
        if (mountedRef.current && quickRequestIdRef.current === requestId) {
          quickLoadingRef.current = false
          setQuickLoading(false)
        }
      }
    },
    [quickFilterType]
  )

  // 快速审核模式 - 切换筛选或审核模式时重置并清理定时器
  useEffect(() => {
    clearAllTimers()
    setAnimatingState(false)
    setCardTransformImmediate(0, 0, 1)
    setConflictId(null)
    if (reviewMode === 'quick') {
      quickRequestIdRef.current += 1
      quickLoadingRef.current = false
      setQuickLoading(false)
      quickPageRef.current = 1
      quickExcludedIdsRef.current = []
      quickReviewedIdsRef.current.clear()
      setQuickCurrentIndex(0)
      setQuickHasMore(true)
      setQuickExpressions([])
    }
  }, [clearAllTimers, quickFilterType, reviewMode, setAnimatingState, setCardTransformImmediate])

  // 快速审核模式 - 加载数据
  useEffect(() => {
    if (open && reviewMode === 'quick') {
      loadQuickList()
    }
  }, [open, reviewMode, quickFilterType, loadQuickList])

  // 获取当前卡片允许的滑动方向
  const getAllowedDirections = useCallback(
    (expr: Expression | undefined) => {
      if (!expr) return { left: false, right: false }

      if (quickFilterType === 'passed') {
        // 已通过：只能左滑改为拒绝
        return { left: true, right: false }
      }
      // 待浏览：左拒绝，右通过
      return { left: true, right: true }
    },
    [quickFilterType]
  )

  // 快速审核 - 执行审核操作
  const handleQuickReview = useCallback(
    async (approved: boolean) => {
      const currentExpr = quickExpressions[quickCurrentIndex]
      if (!currentExpr || isAnimatingRef.current) return

      const directions = getAllowedDirections(currentExpr)
      if ((!approved && !directions.left) || (approved && !directions.right)) {
        return
      }

      const requestIdAtStart = quickRequestIdRef.current
      const filterAtStart = quickFilterType
      setAnimatingState(true)
      animateCardTransform(approved ? 400 : -400, approved ? 20 : -20, 0)

      try {
        const result = await batchReviewExpressions([
          {
            id: currentExpr.id,
            approved,
            require_unchecked: filterAtStart === 'unchecked',
          },
        ])
        if (!mountedRef.current || quickRequestIdRef.current !== requestIdAtStart) return

        if (result.results[0]?.success) {
          toast({
            title: approved ? '已通过' : '已删除',
            description: `表达方式 #${currentExpr.id} ${approved ? '已通过' : '已删除'}`,
          })

          // 从列表中移除当前项
          const finishRemoval = () => {
            if (quickRequestIdRef.current !== requestIdAtStart) return
            setCardTransformImmediate(0, 0, 1)
            setAnimatingState(false)

            const stillExists = quickExpressionsRef.current.some((e) => e.id === currentExpr.id)
            if (!stillExists) return

            quickReviewedIdsRef.current.add(currentExpr.id)
            if (filterAtStart === 'unchecked') {
              quickExcludedIdsRef.current = appendBoundedIds(
                quickExcludedIdsRef.current,
                [currentExpr.id],
                MAX_RECENT_QUICK_EXCLUDED_IDS
              )
            }
            setQuickExpressions((prev) => prev.filter((e) => e.id !== currentExpr.id))
            setQuickTotal((prev) => Math.max(0, prev - 1))

            // 刷新统计
            loadStats()
            onReviewed?.()
          }

          const exitDelayMs = Math.round(motionDuration(0.3) * 1000)
          if (exitDelayMs <= 0) {
            finishRemoval()
          } else {
            scheduleTimer(finishRemoval, exitDelayMs)
          }
        } else {
          // 冲突处理
          setConflictId(currentExpr.id)
          toast({
            title: '数据冲突',
            description: '该条目已被后台任务处理，正在刷新数据...',
            variant: 'destructive',
          })

          // 播放冲突动画后刷新
          scheduleTimer(() => {
            setConflictId(null)
            setCardTransformImmediate(0, 0, 1)
            setAnimatingState(false)
            loadQuickList(false) // 重新加载当前页
            loadStats()
          }, 1500)
        }
      } catch (error) {
        if (!mountedRef.current) return
        toast({
          title: '操作失败',
          description: error instanceof Error ? error.message : '未知错误',
          variant: 'destructive',
        })
        setCardTransformImmediate(0, 0, 1)
        setAnimatingState(false)
      }
    },
    [
      animateCardTransform,
      getAllowedDirections,
      loadQuickList,
      loadStats,
      motionDuration,
      onReviewed,
      quickCurrentIndex,
      quickExpressions,
      quickFilterType,
      scheduleTimer,
      setAnimatingState,
      setCardTransformImmediate,
      toast,
    ]
  )

  // 拖拽开始
  const handleDragStart = useCallback(
    (clientX: number, clientY: number) => {
      if (isAnimatingRef.current) return
      dragStartRef.current = { x: clientX, y: clientY }
      isDraggingRef.current = false
    },
    []
  )

  // 触发无效操作动画
  const triggerInvalidAnimation = useCallback(
    (direction: 'left' | 'right') => {
      if (isAnimatingRef.current) return
      if (!motionEnabled) {
        setCardTransformImmediate(0, 0, 1)
        return
      }
      setAnimatingState(true)
      // 模拟向该方向移动一点
      cardX.jump(direction === 'left' ? -30 : 30)

      const nudgeHoldMs = Math.round(motionDuration(0.15) * 1000)
      const recoverMs = Math.round(motionDuration(0.3) * 1000)
      scheduleTimer(() => {
        animate(cardX, 0, motionTransitions.snappy)
        scheduleTimer(() => {
          setAnimatingState(false)
        }, recoverMs)
      }, nudgeHoldMs)
    },
    [
      cardX,
      motionDuration,
      motionEnabled,
      motionTransitions.snappy,
      scheduleTimer,
      setAnimatingState,
      setCardTransformImmediate,
    ]
  )

  // 拖拽移动
  const handleDragMove = useCallback(
    (clientX: number) => {
      if (!dragStartRef.current || isAnimatingRef.current) return

      const deltaX = clientX - dragStartRef.current.x
      const currentExpr = quickExpressions[quickCurrentIndex]
      const directions = getAllowedDirections(currentExpr)

      // 检查方向限制
      if (deltaX < 0 && !directions.left) {
        cardX.jump(deltaX * 0.2) // 提供阻力反馈
        return
      }
      if (deltaX > 0 && !directions.right) {
        cardX.jump(deltaX * 0.2)
        return
      }

      isDraggingRef.current = true
      setCardTransformImmediate(deltaX, deltaX * 0.05, Math.max(0, 1 - Math.abs(deltaX) / 500))
    },
    [cardX, getAllowedDirections, quickCurrentIndex, quickExpressions, setCardTransformImmediate]
  )

  // 拖拽结束
  const handleDragEnd = useCallback(() => {
    if (!dragStartRef.current) return

    const threshold = 100
    const currentX = cardX.get()
    const currentExpr = quickExpressions[quickCurrentIndex]
    const directions = getAllowedDirections(currentExpr)
    const approved = currentX > 0
    const canSubmit = Math.abs(currentX) > threshold && (approved ? directions.right : directions.left)

    if (canSubmit) {
      handleQuickReview(approved)
    } else {
      // 回弹
      animateCardTransform(0, 0, 1)
    }

    dragStartRef.current = null
    isDraggingRef.current = false
  }, [animateCardTransform, cardX, getAllowedDirections, handleQuickReview, quickCurrentIndex, quickExpressions])

  // 鼠标事件处理
  const handleMouseDown = useCallback(
    (e: React.MouseEvent) => {
      handleDragStart(e.clientX, e.clientY)
    },
    [handleDragStart]
  )

  const handleMouseMove = useCallback(
    (e: React.MouseEvent) => {
      if (dragStartRef.current) {
        e.preventDefault()
        handleDragMove(e.clientX)
      }
    },
    [handleDragMove]
  )

  const handleMouseUp = useCallback(() => {
    handleDragEnd()
  }, [handleDragEnd])

  const handleMouseLeave = useCallback(() => {
    if (dragStartRef.current) {
      handleDragEnd()
    }
  }, [handleDragEnd])

  // 触摸事件处理
  const handleTouchStart = useCallback(
    (e: React.TouchEvent) => {
      const touch = e.touches[0]
      handleDragStart(touch.clientX, touch.clientY)
    },
    [handleDragStart]
  )

  const handleTouchMove = useCallback(
    (e: React.TouchEvent) => {
      const touch = e.touches[0]
      handleDragMove(touch.clientX)
    },
    [handleDragMove]
  )

  const handleTouchEnd = useCallback(() => {
    handleDragEnd()
  }, [handleDragEnd])

  // 键盘事件处理
  useEffect(() => {
    if (!open || reviewMode !== 'quick') return

    const handleKeyDown = (e: KeyboardEvent) => {
      // 只处理方向键
      if (!['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown'].includes(e.key)) return

      // 阻止事件继续传播，避免被 Tabs 组件捕获
      e.preventDefault()
      e.stopPropagation()
      e.stopImmediatePropagation()

      if (isAnimatingRef.current || quickLoading) return

      const currentExpr = quickExpressions[quickCurrentIndex]
      const directions = getAllowedDirections(currentExpr)

      if (e.key === 'ArrowLeft') {
        if (directions.left) {
          handleQuickReview(false) // 拒绝
        } else {
          triggerInvalidAnimation('left')
        }
      } else if (e.key === 'ArrowRight') {
        if (directions.right) {
          handleQuickReview(true) // 通过
        } else {
          triggerInvalidAnimation('right')
        }
      } else if (e.key === 'ArrowDown') {
        // 跳过当前项
        if (quickCurrentIndex < quickExpressions.length - 1) {
          setQuickCurrentIndex((prev) => prev + 1)
        }
      } else if (e.key === 'ArrowUp') {
        // 返回上一项
        if (quickCurrentIndex > 0) {
          setQuickCurrentIndex((prev) => prev - 1)
        }
      }
    }

    // 使用 capture 模式，在事件到达 Tabs 之前拦截
    window.addEventListener('keydown', handleKeyDown, true)
    return () => window.removeEventListener('keydown', handleKeyDown, true)
  }, [
    open,
    reviewMode,
    quickExpressions,
    quickCurrentIndex,
    quickLoading,
    getAllowedDirections,
    handleQuickReview,
    triggerInvalidAnimation,
  ])

  // 动态加载更多数据 - 当接近列表末尾时自动加载
  useEffect(() => {
    if (!open || reviewMode !== 'quick' || quickLoading) return

    // 距离末尾还有5个或更少时，且还有更多数据时，自动加载
    const remaining = quickExpressions.length - quickCurrentIndex - 1

    if (quickExpressions.length > 0 && remaining <= 5 && quickHasMore) {
      loadQuickList(false, true) // 追加模式
    }
  }, [
    open,
    reviewMode,
    quickCurrentIndex,
    quickExpressions.length,
    quickHasMore,
    quickLoading,
    loadQuickList,
  ])

  // 修正删除最后一张卡片后的索引
  useEffect(() => {
    if (quickLoading) return

    const maxIndex = Math.max(0, quickExpressions.length - 1)
    if (quickCurrentIndex > maxIndex) {
      setQuickCurrentIndex(maxIndex)
    }
  }, [quickExpressions.length, quickCurrentIndex, quickLoading])

  // 初始加载：拆分元信息与列表请求，避免翻页重复拉取全量聊天列表与统计
  useEffect(() => {
    if (!open) {
      clearAllTimers()
      setAnimatingState(false)
      return
    }
    void loadStats()
  }, [open, loadStats, clearAllTimers, setAnimatingState])

  useEffect(() => {
    if (!open || reviewMode !== 'list') return
    void loadChatNames()
  }, [open, reviewMode, loadChatNames])

  useEffect(() => {
    if (!open || reviewMode !== 'list') return
    void loadList()
  }, [open, reviewMode, loadList])

  // 列表加载时清空选择
  useEffect(() => {
    setSelectedIds(new Set())
  }, [expressions])

  const handleFilterTypeChange = (nextFilterType: typeof filterType) => {
    setFilterType(nextFilterType)
    setPage(1)
    setSelectedIds(new Set())
  }

  // 搜索处理
  const handleSearch = () => {
    setSearch(searchInput)
    setPage(1)
    setSelectedIds(new Set())
  }

  // 获取聊天名称
  const getChatName = (expression: Expression): string => {
    return expression.chat_name || chatNameMap.get(expression.chat_id) || expression.chat_id
  }

  // 单条审核
  const handleReview = async (id: number, approved: boolean) => {
    try {
      setProcessingIds((prev) => new Set(prev).add(id))

      const result = await batchReviewExpressions([
        { id, approved, require_unchecked: filterType === 'unchecked' },
      ])

      if (result.results[0]?.success) {
        toast({
          title: approved ? '已通过' : '已删除',
          description: `表达方式 #${id} ${approved ? '已通过' : '已删除'}`,
        })
        // 刷新列表和统计
        loadList()
        loadStats()
        onReviewed?.()
      } else {
        toast({
          title: '操作失败',
          description: result.results[0]?.message || '未知错误',
          variant: 'destructive',
        })
      }
    } catch (error) {
      toast({
        title: '操作失败',
        description: error instanceof Error ? error.message : '未知错误',
        variant: 'destructive',
      })
    } finally {
      setProcessingIds((prev) => {
        const next = new Set(prev)
        next.delete(id)
        return next
      })
    }
  }

  // 批量审核
  const handleBatchReview = async (approved: boolean) => {
    if (selectedIds.size === 0) {
      toast({
        title: '请选择',
        description: '请先选择要审核的表达方式',
        variant: 'destructive',
      })
      return
    }

    try {
      setLoading(true)

      const items: BatchReviewItem[] = Array.from(selectedIds).map((id) => ({
        id,
        approved,
        require_unchecked: filterType === 'unchecked',
      }))

      const result = await batchReviewExpressions(items)

      toast({
        title: '批量审核完成',
        description: `成功 ${result.succeeded} 条，失败 ${result.failed} 条`,
        variant: result.failed > 0 ? 'destructive' : 'default',
      })

      // 清空选择并刷新
      setSelectedIds(new Set())
      loadList()
      loadStats()
      onReviewed?.()
    } catch (error) {
      toast({
        title: '批量审核失败',
        description: error instanceof Error ? error.message : '未知错误',
        variant: 'destructive',
      })
    } finally {
      setLoading(false)
    }
  }

  // 全选/取消全选
  const handleSelectAll = () => {
    if (selectedIds.size === expressions.length) {
      setSelectedIds(new Set())
    } else {
      setSelectedIds(new Set(expressions.map((e) => e.id)))
    }
  }

  // 切换选择
  const toggleSelect = (id: number) => {
    setSelectedIds((prev) => {
      const next = new Set(prev)
      if (next.has(id)) {
        next.delete(id)
      } else {
        next.add(id)
      }
      return next
    })
  }

  // 格式化时间
  const formatTime = (timestamp: number | null) => {
    if (!timestamp) return '-'
    return new Date(timestamp * 1000).toLocaleString('zh-CN', {
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
    })
  }

  // 获取审核状态标签
  const getReviewBadge = (expr: Expression) => {
    const modifier = expr.modified_by?.toLowerCase()

    if (expr.checked && modifier === 'user') {
      return (
        <Badge variant="default" className="gap-1 bg-green-600 whitespace-nowrap">
          <User className="h-3 w-3" />
          人工通过
        </Badge>
      )
    }
    return null
  }

  const renderListHeaderTitle = () => {
    if (embedded) {
      return null
    }
    return <DialogTitle className="text-lg sm:text-xl">表达方式审核</DialogTitle>
  }

  const renderListHeaderDescription = () => {
    const description =
      '审核麦麦学习到的表达方式。通过人工审核的项目才会被使用（可在配置中调整），不通过的项目会被直接删除。'
    if (embedded) {
      return null
    }
    return <DialogDescription className="text-xs sm:text-sm">{description}</DialogDescription>
  }

  const handleReviewModeChange = (nextMode: 'list' | 'quick') => {
    if (mode === undefined) {
      setInternalReviewMode(nextMode)
    }
  }

  /** 不超过此条数时保持原列表 DOM。jsdom 行高为 0，虚拟列表测不出可视区。 */
  const virtualExpressions = expressions.length > 50

  const renderSelectableExpression = (expr: Expression, virtual = false) => (
                  <div
                    key={expr.id}
                    className={cn(
                      'rounded-lg border p-2.5 transition-colors sm:p-3',
                      virtual && 'mb-2',
                      selectedIds.has(expr.id) && 'bg-accent border-primary',
                      processingIds.has(expr.id) && 'opacity-50'
                    )}
                  >
                    <div className="flex items-start gap-2 sm:gap-3">
                      {/* 选择框 */}
                      <Checkbox
                        checked={selectedIds.has(expr.id)}
                        onCheckedChange={() => toggleSelect(expr.id)}
                        disabled={processingIds.has(expr.id)}
                        className="mt-1"
                      />

                      {/* 内容 */}
                      <div className="min-w-0 flex-1 space-y-1.5">
                        <div className="grid gap-2 sm:grid-cols-2 sm:items-start">
                          {/* 情景 */}
                          <div className="min-w-0">
                            <span className="text-muted-foreground text-xs">情景：</span>
                            <p className="text-sm font-medium break-words">{expr.situation}</p>
                          </div>

                          {/* 风格 */}
                          <div className="min-w-0">
                            <span className="text-muted-foreground text-xs">风格：</span>
                            <p className="text-muted-foreground text-sm break-words">
                              {expr.style}
                            </p>
                          </div>
                        </div>

                        {/* 元信息 */}
                        <div className="text-muted-foreground flex flex-wrap items-center gap-x-2.5 gap-y-1 text-xs">
                          <span className="tabular-nums">#{expr.id}</span>
                          <span title={getChatName(expr)} className="max-w-24 truncate sm:max-w-32">
                            {getChatName(expr)}
                          </span>
                          <span className="tabular-nums">{formatTime(expr.create_date)}</span>
                          <div className="flex items-center gap-1">{getReviewBadge(expr)}</div>
                        </div>
                      </div>

                      {/* 操作按钮 */}
                      <div className="flex shrink-0 items-center gap-1">
                        {filterType === 'unchecked' ? (
                          <>
                            <Button
                              size="sm"
                              variant="outline"
                              className="h-8 w-8 border-green-600 p-0 text-green-600 hover:bg-green-50 hover:text-green-700"
                              onClick={() => handleReview(expr.id, true)}
                              disabled={processingIds.has(expr.id)}
                              title="通过"
                            >
                              <CheckCircle2 className="h-4 w-4" />
                            </Button>
                            <Button
                              size="sm"
                              variant="outline"
                              className="h-8 w-8 border-red-600 p-0 text-red-600 hover:bg-red-50 hover:text-red-700"
                              onClick={() => handleReview(expr.id, false)}
                              disabled={processingIds.has(expr.id)}
                              title="拒绝"
                            >
                              <XCircle className="h-4 w-4" />
                            </Button>
                          </>
                        ) : filterType === 'passed' ? (
                          <Button
                            size="sm"
                            variant="outline"
                            className="h-8 w-8 border-red-600 p-0 text-red-600 hover:bg-red-50 hover:text-red-700"
                            onClick={() => handleReview(expr.id, false)}
                            disabled={processingIds.has(expr.id)}
                            title="改为拒绝"
                          >
                            <XCircle className="h-4 w-4" />
                          </Button>
                        ) : (
                          // all 模式下显示两个按钮
                          <>
                            {expr.checked ? (
                              <Button
                                size="sm"
                                variant="outline"
                                className="h-8 w-8 border-red-600 p-0 text-red-600 hover:bg-red-50 hover:text-red-700"
                                onClick={() => handleReview(expr.id, false)}
                                disabled={processingIds.has(expr.id)}
                                title="改为拒绝"
                              >
                                <XCircle className="h-4 w-4" />
                              </Button>
                            ) : (
                              <>
                                <Button
                                  size="sm"
                                  variant="outline"
                                  className="h-8 w-8 border-green-600 p-0 text-green-600 hover:bg-green-50 hover:text-green-700"
                                  onClick={() => handleReview(expr.id, true)}
                                  disabled={processingIds.has(expr.id)}
                                  title="通过"
                                >
                                  <CheckCircle2 className="h-4 w-4" />
                                </Button>
                                <Button
                                  size="sm"
                                  variant="outline"
                                  className="h-8 w-8 border-red-600 p-0 text-red-600 hover:bg-red-50 hover:text-red-700"
                                  onClick={() => handleReview(expr.id, false)}
                                  disabled={processingIds.has(expr.id)}
                                  title="拒绝"
                                >
                                  <XCircle className="h-4 w-4" />
                                </Button>
                              </>
                            )}
                          </>
                        )}
                      </div>
                    </div>
                  </div>
  )

  const reviewerContent = (
    <div
      className={cn(
        'flex min-h-0 flex-col overflow-hidden',
        embedded ? 'bg-card h-full rounded-lg border' : 'h-full',
        // 手机上嵌入页面时直接铺在页面上，不再套一层卡片框
        embedded && 'max-lg:rounded-none max-lg:border-0 max-lg:bg-transparent',
        className
      )}
    >
      {/* 浏览器标签页风格的模式切换器 */}
      {showModeSwitcher && (
        <div className="bg-muted/30 flex shrink-0 items-end px-2 pt-2">
          {/* 列表模式标签 */}
          <button
            onClick={() => handleReviewModeChange('list')}
            className={cn(
              'group relative flex items-center gap-2 rounded-t-lg px-4 py-2 text-sm font-medium transition-colors',
              'hover:bg-background/50',
              reviewMode === 'list'
                ? 'bg-background text-foreground border-border border border-b-0 shadow-sm'
                : 'text-muted-foreground hover:text-foreground'
            )}
          >
            <List className="h-4 w-4" />
            <span>列表模式</span>
            {reviewMode === 'list' && (
              <span className="bg-background absolute right-0 bottom-0 left-0 h-[2px]" />
            )}
          </button>

          {/* 快速审核标签 */}
          <button
            onClick={() => handleReviewModeChange('quick')}
            className={cn(
              'group relative flex items-center gap-2 rounded-t-lg px-4 py-2 text-sm font-medium transition-colors',
              'hover:bg-background/50',
              reviewMode === 'quick'
                ? 'bg-background text-foreground border-border border border-b-0 shadow-sm'
                : 'text-muted-foreground hover:text-foreground'
            )}
          >
            <Zap className="h-4 w-4" />
            <span>精选</span>
            <Badge variant="secondary" className="ml-1 h-5 px-1.5 text-xs">
              新
            </Badge>
            {reviewMode === 'quick' && (
              <span className="bg-background absolute right-0 bottom-0 left-0 h-[2px]" />
            )}
          </button>

          {/* 右侧空白区域和关闭按钮 */}
          <div className="border-border flex-1 border-b" />
          {!embedded && (
            <button
              onClick={() => onOpenChange(false)}
              className="text-muted-foreground hover:text-foreground hover:bg-muted mb-[1px] rounded-lg p-2 transition-colors"
            >
              <X className="h-4 w-4" />
            </button>
          )}
        </div>
      )}

      {/* 列表模式内容 */}
      {reviewMode === 'list' && (
        <>
          <DialogHeader
            className={cn(
              'shrink-0 border-b px-4 sm:px-6',
              embedded ? 'py-2' : 'pt-4 pb-3 sm:pt-6'
            )}
          >
            {renderListHeaderTitle()}
            {renderListHeaderDescription()}
          </DialogHeader>

          {/* 筛选和操作栏 */}
          <div className="shrink-0 border-b px-4 py-3 sm:px-6">
            <div className="flex flex-col gap-2 md:flex-row md:items-center">
              <Tabs
                value={filterType}
                onValueChange={(v) => handleFilterTypeChange(v as typeof filterType)}
                className="w-full md:w-[24rem] md:shrink-0"
              >
                <TabsList className="grid w-full grid-cols-3">
                  <TabsTrigger value="unchecked" className="gap-1 px-1 text-xs sm:px-3 sm:text-sm">
                    <Clock className="h-3 w-3 sm:h-4 sm:w-4" />
                    <span className="hidden sm:inline">待审核</span>
                    <span className="sm:hidden">待审</span>
                    <span className="hidden sm:inline">({stats?.unchecked ?? 0})</span>
                  </TabsTrigger>
                  <TabsTrigger value="passed" className="gap-1 px-1 text-xs sm:px-3 sm:text-sm">
                    <CheckCircle2 className="h-3 w-3 sm:h-4 sm:w-4" />
                    <span className="hidden sm:inline">已通过</span>
                    <span className="sm:hidden">通过</span>
                    <span className="hidden sm:inline">({stats?.passed ?? 0})</span>
                  </TabsTrigger>
                  <TabsTrigger value="all" className="gap-1 px-1 text-xs sm:px-3 sm:text-sm">
                    <span>全部</span>
                    <span className="hidden sm:inline">({stats?.total ?? 0})</span>
                  </TabsTrigger>
                </TabsList>
              </Tabs>

              <div className="flex min-w-0 flex-col items-stretch gap-2 sm:flex-row sm:items-center md:flex-1">
                <div className="relative flex-1">
                  <Search className="text-muted-foreground absolute top-1/2 left-3 h-4 w-4 -translate-y-1/2" />
                  <Input
                    placeholder="搜索情景或风格..."
                    value={searchInput}
                    onChange={(e) => setSearchInput(e.target.value)}
                    onKeyDown={(e) => e.key === 'Enter' && handleSearch()}
                    className="pl-9"
                  />
                </div>
                <div className="flex items-center gap-2">
                  <Button variant="outline" size="icon" onClick={handleSearch}>
                    <Search className="h-4 w-4" />
                  </Button>
                  <Button
                    variant="outline"
                    size="icon"
                    onClick={() => {
                      loadList()
                      loadStats()
                    }}
                    disabled={loading}
                  >
                    <RefreshCw className={cn('h-4 w-4', loading && 'animate-spin')} />
                  </Button>
                </div>

                {/* 批量操作按钮 */}
                {selectedIds.size > 0 && (
                  <div className="flex w-full items-center gap-2 sm:w-auto">
                    {filterType === 'unchecked' ? (
                      // 待审核：显示批量通过和批量拒绝
                      <>
                        <Button
                          variant="default"
                          size="sm"
                          className="flex-1 bg-green-600 hover:bg-green-700 sm:flex-none"
                          onClick={() => handleBatchReview(true)}
                          disabled={loading}
                        >
                          <CheckCircle2 className="mr-1 h-4 w-4" />
                          <span className="hidden sm:inline">批量通过</span>
                          <span className="sm:hidden">通过</span>({selectedIds.size})
                        </Button>
                        <Button
                          variant="destructive"
                          size="sm"
                          className="flex-1 sm:flex-none"
                          onClick={() => handleBatchReview(false)}
                          disabled={loading}
                        >
                          <XCircle className="mr-1 h-4 w-4" />
                          <span className="hidden sm:inline">批量拒绝</span>
                          <span className="sm:hidden">拒绝</span>({selectedIds.size})
                        </Button>
                      </>
                    ) : filterType === 'passed' ? (
                      // 已通过：只显示批量改为拒绝
                      <Button
                        variant="destructive"
                        size="sm"
                        className="flex-1 sm:flex-none"
                        onClick={() => handleBatchReview(false)}
                        disabled={loading}
                      >
                        <XCircle className="mr-1 h-4 w-4" />
                        <span className="hidden sm:inline">批量改为拒绝</span>
                        <span className="sm:hidden">改为拒绝</span>({selectedIds.size})
                      </Button>
                    ) : (
                      // 全部：显示两个按钮
                      <>
                        <Button
                          variant="default"
                          size="sm"
                          className="flex-1 bg-green-600 hover:bg-green-700 sm:flex-none"
                          onClick={() => handleBatchReview(true)}
                          disabled={loading}
                        >
                          <CheckCircle2 className="mr-1 h-4 w-4" />
                          <span className="hidden sm:inline">批量通过</span>
                          <span className="sm:hidden">通过</span>({selectedIds.size})
                        </Button>
                        <Button
                          variant="destructive"
                          size="sm"
                          className="flex-1 sm:flex-none"
                          onClick={() => handleBatchReview(false)}
                          disabled={loading}
                        >
                          <XCircle className="mr-1 h-4 w-4" />
                          <span className="hidden sm:inline">批量拒绝</span>
                          <span className="sm:hidden">拒绝</span>({selectedIds.size})
                        </Button>
                      </>
                    )}
                  </div>
                )}
              </div>
            </div>
          </div>

          {/* 列表区域。弹窗本身是定高滚动容器；超过 50 条才换成虚拟列表。 */}
          {virtualExpressions ? (
            <div className="flex min-h-0 flex-1 flex-col px-4 sm:px-6">
              <div className="shrink-0 py-2">
                <div className="bg-muted/50 flex items-center justify-between rounded-lg px-3 py-2">
                  <div className="flex items-center gap-2">
                    <Checkbox
                      checked={selectedIds.size === expressions.length && expressions.length > 0}
                      onCheckedChange={handleSelectAll}
                    />
                    <span className="text-muted-foreground text-sm">
                      {selectedIds.size === expressions.length && expressions.length > 0
                        ? `已全选当前页 (${expressions.length} 条)`
                        : `全选当前页 (${expressions.length} 条)`}
                    </span>
                  </div>
                  {selectedIds.size > 0 && (
                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={() => setSelectedIds(new Set())}
                      className="h-7 text-xs"
                    >
                      取消选择
                    </Button>
                  )}
                </div>
              </div>
              <VirtualList
                className="pb-2"
                items={expressions}
                getKey={(expr) => String(expr.id)}
                estimateSize={() => 108}
                renderItem={(expr) => renderSelectableExpression(expr, true)}
              />
            </div>
          ) : (
            <ScrollArea className="flex-1 px-4 sm:px-6">
              {loading && expressions.length === 0 ? (
                <div className="flex h-40 items-center justify-center">
                  <RefreshCw className="text-muted-foreground h-6 w-6 animate-spin" />
                </div>
              ) : expressions.length === 0 ? (
                <div className="text-muted-foreground flex h-40 flex-col items-center justify-center">
                  <AlertCircle className="mb-2 h-8 w-8" />
                  <p>没有找到表达方式</p>
                </div>
              ) : (
                <div className="space-y-2 py-2">
                  {/* 全选 */}
                  {expressions.length > 0 && (
                    <div className="bg-muted/50 flex items-center justify-between rounded-lg px-3 py-2">
                      <div className="flex items-center gap-2">
                        <Checkbox
                          checked={selectedIds.size === expressions.length && expressions.length > 0}
                          onCheckedChange={handleSelectAll}
                        />
                        <span className="text-muted-foreground text-sm">
                          {selectedIds.size === expressions.length && expressions.length > 0
                            ? `已全选当前页 (${expressions.length} 条)`
                            : `全选当前页 (${expressions.length} 条)`}
                        </span>
                      </div>
                      {selectedIds.size > 0 && (
                        <Button
                          variant="ghost"
                          size="sm"
                          onClick={() => setSelectedIds(new Set())}
                          className="h-7 text-xs"
                        >
                          取消选择
                        </Button>
                      )}
                    </div>
                  )}

                  {/* 表达方式列表 */}
                  {expressions.map((expr) => renderSelectableExpression(expr))}
                </div>
              )}
            </ScrollArea>
          )}

          {/* 公共分页处理首尾页、省略页码与跳转。 */}
          <DataPagination
            total={total}
            page={page}
            pageSize={pageSize}
            onPageChange={setPage}
            disabled={loading}
            onPageSizeChange={(size) => {
              setPageSize(size)
              setPage(1)
            }}
          />
        </>
      )}

      {/* 快速审核模式内容 */}
      {reviewMode === 'quick' && (
        <div className="flex flex-1 flex-col overflow-hidden">
          {/* 顶部筛选 */}
          <div className="shrink-0 border-b px-4 py-3 sm:px-6">
            <div className="flex flex-col gap-2 sm:flex-row sm:items-center">
              <Tabs
                value={quickFilterType}
                onValueChange={(v) => setQuickFilterType(v as typeof quickFilterType)}
                className="w-full sm:flex-1"
              >
                <TabsList className="grid w-full grid-cols-2">
                  <TabsTrigger value="unchecked" className="gap-1 text-xs sm:text-sm">
                    <Clock className="h-3 w-3 sm:h-4 sm:w-4" />
                    <span>待浏览</span>
                    <span className="hidden sm:inline">({stats?.unchecked ?? 0})</span>
                  </TabsTrigger>
                  <TabsTrigger value="passed" className="gap-1 text-xs sm:text-sm">
                    <CheckCircle2 className="h-3 w-3 sm:h-4 sm:w-4" />
                    <span className="hidden sm:inline">已通过</span>
                    <span className="sm:hidden">通过</span>
                    <span className="hidden sm:inline">({stats?.passed ?? 0})</span>
                  </TabsTrigger>
                </TabsList>
              </Tabs>
              <Button
                variant="outline"
                size="sm"
                className="w-full sm:w-auto"
                onClick={() => {
                  loadQuickList()
                  loadStats()
                }}
                disabled={quickLoading}
              >
                <RefreshCw className={cn('mr-1 h-4 w-4', quickLoading && 'animate-spin')} />
                刷新
              </Button>
            </div>
          </div>

          {/* 卡片区域 */}
          <div className="relative flex min-h-0 flex-1 flex-col items-center justify-center gap-3 overflow-hidden p-3 sm:p-4">
            {quickLoading && quickExpressions.length === 0 ? (
              <div className="flex flex-col items-center justify-center">
                <ThinkingIllustration size="lg" />
              </div>
            ) : quickExpressions.length === 0 ? (
              <div className="flex flex-col items-center justify-center text-center">
                <div className="bg-muted/50 mb-6 flex h-20 w-20 items-center justify-center rounded-full">
                  <CheckCircle2 className="h-10 w-10 text-green-500" />
                </div>
                <h3 className="mb-2 text-xl font-semibold">全部审核完成！</h3>
                <p className="text-muted-foreground">当前筛选条件下没有待处理的项目</p>
              </div>
            ) : (
              <>
                {/* 进度提示 */}
                <div className="text-muted-foreground shrink-0 text-sm font-medium">
                  {Math.min(quickCurrentIndex + 1, Math.max(quickTotal, quickExpressions.length))} /{' '}
                  {Math.max(quickTotal, quickExpressions.length)}
                </div>

                {/* 方向提示 (仅针对当前卡片) */}
                <div className="pointer-events-none absolute inset-x-4 top-1/2 z-40 flex -translate-y-1/2 justify-between">
                  {(() => {
                    const currentExpr = quickExpressions[quickCurrentIndex]
                    const directions = getAllowedDirections(currentExpr)
                    return (
                      <>
                        <motion.div
                          style={
                            directions.left
                              ? { opacity: leftBadgeOpacity, scale: leftBadgeScale }
                              : { opacity: 0 }
                          }
                          className={cn(
                            'flex items-center gap-2 rounded-lg bg-red-500/20 px-4 py-2 text-red-500',
                            !directions.left && 'invisible'
                          )}
                        >
                          <XCircle className="h-8 w-8" />
                          <span className="hidden text-lg font-bold sm:inline">拒绝</span>
                        </motion.div>
                        <motion.div
                          style={
                            directions.right
                              ? { opacity: rightBadgeOpacity, scale: rightBadgeScale }
                              : { opacity: 0 }
                          }
                          className={cn(
                            'flex items-center gap-2 rounded-lg bg-green-500/20 px-4 py-2 text-green-500',
                            !directions.right && 'invisible'
                          )}
                        >
                          <span className="hidden text-lg font-bold sm:inline">通过</span>
                          <CheckCircle2 className="h-8 w-8" />
                        </motion.div>
                      </>
                    )
                  })()}
                </div>

                {/* 堆叠卡片 */}
                <div
                  className="relative flex max-h-[560px] min-h-[320px] w-full max-w-md flex-1 items-center justify-center"
                  role="listbox"
                  tabIndex={0}
                  aria-label="待浏览的表达方式"
                  aria-activedescendant={
                    quickExpressions[quickCurrentIndex]
                      ? `quick-expr-${quickExpressions[quickCurrentIndex].id}`
                      : undefined
                  }
                >
                  {quickExpressions
                    .slice(quickCurrentIndex, quickCurrentIndex + 5)
                    .reverse()
                    .map((expr, reverseIndex, array) => {
                      const index = array.length - 1 - reverseIndex // 0 is current, 1 is next...
                      const isCurrent = index === 0
                      const reviewBadge = getReviewBadge(expr)
                      const chatName = getChatName(expr)
                      const formattedTime = formatTime(expr.create_date)

                      if (!isCurrent) {
                        return (
                          <BehindQuickCard
                            key={expr.id}
                            expr={expr}
                            index={index}
                            cardX={cardX}
                            reviewBadge={reviewBadge}
                            chatName={chatName}
                            formattedTime={formattedTime}
                          />
                        )
                      }

                      const directions = getAllowedDirections(expr)
                      const invalidOpacity =
                        !directions.left && !directions.right
                          ? invalidAnyOpacity
                          : !directions.left
                            ? invalidLeftOpacity
                            : !directions.right
                              ? invalidRightOpacity
                              : 0

                      return (
                        <motion.div
                          key={expr.id}
                          ref={cardRef}
                          role="option"
                          id={`quick-expr-${expr.id}`}
                          aria-selected={true}
                          data-quick-review-card="current"
                          className={cn(
                            'bg-card flex h-full min-h-0 flex-col overflow-hidden rounded-xl border p-5 shadow-xl select-none sm:p-6',
                            'ring-border/50 shadow-2xl ring-1 active:cursor-grabbing',
                            // 冲突动效
                            conflictId === expr.id && 'bg-orange-50/10 ring-4 ring-orange-500/50'
                          )}
                          style={{
                            zIndex: 5,
                            position: 'absolute',
                            width: '100%',
                            cursor: 'grab',
                            x: cardX,
                            rotate: cardRotate,
                            opacity: cardOpacity,
                          }}
                          onMouseDown={handleMouseDown}
                          onMouseMove={handleMouseMove}
                          onMouseUp={handleMouseUp}
                          onMouseLeave={handleMouseLeave}
                          onTouchStart={handleTouchStart}
                          onTouchMove={handleTouchMove}
                          onTouchEnd={handleTouchEnd}
                        >
                          {/* 冲突提示遮罩 */}
                          {conflictId === expr.id && (
                            <motion.div
                              initial={motionEnabled ? { opacity: 0 } : false}
                              animate={{ opacity: 1 }}
                              transition={motionTransitions.fast}
                              className="bg-background/80 absolute inset-0 z-50 flex flex-col items-center justify-center rounded-xl backdrop-blur-sm"
                            >
                              <div className="relative">
                                {motionEnabled && (
                                  <div className="absolute inset-0 animate-ping rounded-full bg-orange-500/20" />
                                )}
                                <RefreshCw
                                  className={cn(
                                    'relative mb-4 h-16 w-16 text-orange-500',
                                    motionEnabled && 'animate-spin'
                                  )}
                                />
                              </div>
                              <motion.h3
                                initial={
                                  motionEnabled
                                    ? { opacity: 0, y: motionProfile.distances.listItemY }
                                    : false
                                }
                                animate={{ opacity: 1, y: 0 }}
                                transition={motionTransitions.normal}
                                className="text-foreground text-xl font-bold"
                              >
                                数据已更新
                              </motion.h3>
                              <motion.p
                                initial={
                                  motionEnabled
                                    ? { opacity: 0, y: motionProfile.distances.listItemY }
                                    : false
                                }
                                animate={{ opacity: 1, y: 0 }}
                                transition={{
                                  ...motionTransitions.normal,
                                  delay: motionEnabled ? motionDuration(0.06) : 0,
                                }}
                                className="text-muted-foreground mt-2"
                              >
                                后台任务已处理此条目
                              </motion.p>
                            </motion.div>
                          )}
                          {/* 无效操作提示 */}
                          {(!directions.left || !directions.right) && (
                            <motion.div
                              style={{ opacity: invalidOpacity }}
                              className="pointer-events-none absolute inset-0 z-20 flex items-center justify-center"
                            >
                              <div className="bg-background/80 border-border rounded-full border p-4 shadow-lg backdrop-blur-sm">
                                <Ban className="text-muted-foreground h-12 w-12" />
                              </div>
                            </motion.div>
                          )}
                          <QuickCardBody
                            expr={expr}
                            reviewBadge={reviewBadge}
                            chatName={chatName}
                            formattedTime={formattedTime}
                          />
                        </motion.div>
                      )
                    })}
                </div>

                {/* 操作按钮（移动端） */}
                <div
                  data-quick-review-actions="true"
                  className="z-50 flex shrink-0 items-center gap-8 sm:hidden"
                >
                  {(() => {
                    const currentExpr = quickExpressions[quickCurrentIndex]
                    const directions = getAllowedDirections(currentExpr)
                    return (
                      <>
                        <Button
                          variant="outline"
                          size="lg"
                          aria-label="拒绝"
                          data-quick-review-action="reject"
                          className={cn(
                            'h-16 w-16 rounded-full border-2 shadow-lg transition-colors active:scale-95',
                            !directions.left
                              ? 'cursor-not-allowed opacity-30'
                              : 'hover:border-red-200 hover:bg-red-50 hover:text-red-600'
                          )}
                          onClick={() => directions.left && handleQuickReview(false)}
                          disabled={!directions.left || isAnimating}
                        >
                          <XCircle className="h-8 w-8" />
                        </Button>
                        <Button
                          variant="outline"
                          size="lg"
                          aria-label="通过"
                          data-quick-review-action="approve"
                          className={cn(
                            'h-16 w-16 rounded-full border-2 shadow-lg transition-colors active:scale-95',
                            !directions.right
                              ? 'cursor-not-allowed opacity-30'
                              : 'hover:border-green-200 hover:bg-green-50 hover:text-green-600'
                          )}
                          onClick={() => directions.right && handleQuickReview(true)}
                          disabled={!directions.right || isAnimating}
                        >
                          <CheckCircle2 className="h-8 w-8" />
                        </Button>
                      </>
                    )
                  })()}
                </div>
              </>
            )}
          </div>

          {/* 底部快捷键提示（桌面端） */}
          <div className="text-muted-foreground hidden shrink-0 flex-wrap items-center justify-center gap-x-5 gap-y-2 border-t px-4 py-2 text-xs sm:flex">
            <div className="flex items-center gap-1">
              <ShortcutKbd size="sm" keys={['left']} />
              <span>拒绝</span>
            </div>
            <div className="flex items-center gap-1">
              <ShortcutKbd size="sm" keys={['right']} />
              <span>通过</span>
            </div>
            <div className="flex items-center gap-1">
              <ShortcutKbd size="sm" keys={['up']} />
              <span>上一条</span>
            </div>
            <div className="flex items-center gap-1">
              <ShortcutKbd size="sm" keys={['down']} />
              <span>下一条</span>
            </div>
            <span className="text-muted-foreground/50">|</span>
            <span>拖拽卡片滑动审核</span>
          </div>
        </div>
      )}
    </div>
  )

  if (embedded) {
    return reviewerContent
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        // 手机上铺满整屏，避开状态栏
        className="flex h-[90vh] w-[95vw] max-w-5xl flex-col p-0 max-sm:h-[100dvh] max-sm:max-h-none max-sm:rounded-none max-sm:pt-[env(safe-area-inset-top)] max-sm:pb-[env(safe-area-inset-bottom)] sm:h-[85vh] sm:w-full"
        hideCloseButton
      >
        {reviewerContent}
      </DialogContent>
    </Dialog>
  )
}
