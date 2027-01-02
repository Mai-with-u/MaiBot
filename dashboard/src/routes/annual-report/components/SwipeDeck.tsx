import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'

import type { AnnualReportResponse } from '@/lib/annual-report-api'

import {
  createSpring,
  playMicroTick,
  prefersReducedMotion,
  setSpringTarget,
  stopSpring,
  type SpringInstance,
} from '../spring-engine'

export interface SocialDeckCard {
  id: string
  tag: string
  name: string
  masked: string
  meta: string
  sub: string
  accent: string
}

interface CardSprings {
  rawIdx: number
  x: SpringInstance
  y: SpringInstance
  rot: SpringInstance
  scale: SpringInstance
  bright: SpringInstance
  op: SpringInstance
}

function getDeckTransform(depth: number) {
  switch (depth) {
    case 0:
      return { x: 0, y: 0, rot: 0, scale: 1, bright: 1, op: 1 }
    case 1:
      return { x: 18, y: -12, rot: 4.4, scale: 0.945, bright: 0.88, op: 0.98 }
    case 2:
      return { x: -17, y: -22, rot: -4.2, scale: 0.89, bright: 0.74, op: 0.92 }
    case 3:
      return { x: 11, y: -31, rot: 2.8, scale: 0.84, bright: 0.6, op: 0.82 }
    case 4:
      return { x: -7, y: -38, rot: -2.0, scale: 0.79, bright: 0.48, op: 0.65 }
    default:
      return { x: 0, y: -42, rot: 0, scale: 0.76, bright: 0.4, op: 0 }
  }
}

interface SwipeDeckProps {
  social: AnnualReportResponse['social']
  privacy: boolean
  soundEnabled: boolean
  isActive?: boolean
  onKeep: (card: SocialDeckCard) => void
}

/**
 * 暗房扇形堆叠甩卡组件：通过多卡彩色露头、抓握把手与首次轻微弹性试探，直观传递「可左右拖动、后方还有多张」。
 */
export function SwipeDeck({
  social,
  privacy,
  soundEnabled,
  isActive = false,
  onKeep,
}: SwipeDeckProps) {
  const { t } = useTranslation()

  const cards = useMemo<SocialDeckCard[]>(() => {
    const items: SocialDeckCard[] = []
    const group1 = social.top_groups[0]
    if (group1) {
      items.push({
        id: 'group-1',
        tag: t('annualReport.chapters.social.topGroupTag', {
          defaultValue: '#{{rank}} 常驻群聊',
          rank: 1,
        }),
        name: group1.name,
        masked: t('annualReport.privacy.groupFallback', {
          defaultValue: '群聊 {{index}}',
          index: 1,
        }),
        meta: t('annualReport.chapters.social.groupMeta', {
          defaultValue: '{{platform}} · 共 {{messages}} 条消息 · 回复 {{replies}} 次',
          platform: group1.platform,
          messages: group1.message_count.toLocaleString('en-US'),
          replies: group1.bot_reply_count.toLocaleString('en-US'),
        }),
        sub: '热聊现场天天都有新故事',
        accent: '#d4ff00',
      })
    }

    const friend1 = social.top_friends[0]
    if (friend1) {
      items.push({
        id: 'friend-1',
        tag: t('annualReport.chapters.social.topFriendTag', {
          defaultValue: '#{{rank}} 挚友伙伴',
          rank: 1,
        }),
        name: friend1.name,
        masked: t('annualReport.privacy.friendFallback', {
          defaultValue: '好友 {{index}}',
          index: 1,
        }),
        meta: t('annualReport.chapters.social.friendMeta', {
          defaultValue: '{{platforms}} · 共同互动 {{count}} 次',
          platforms: friend1.platforms.join(' + ') || '常聊平台',
          count: friend1.interaction_count.toLocaleString('en-US'),
        }),
        sub: '无论换到哪个窗口说话，一眼就能认出这位老熟人',
        accent: '#ff4da6',
      })
    }

    const group2 = social.top_groups[1]
    if (group2) {
      items.push({
        id: 'group-2',
        tag: t('annualReport.chapters.social.topGroupTag', {
          defaultValue: '#{{rank}} 常驻群聊',
          rank: 2,
        }),
        name: group2.name,
        masked: t('annualReport.privacy.groupFallback', {
          defaultValue: '群聊 {{index}}',
          index: 2,
        }),
        meta: t('annualReport.chapters.social.groupMeta', {
          defaultValue: '{{platform}} · 共 {{messages}} 条消息 · 回复 {{replies}} 次',
          platform: group2.platform,
          messages: group2.message_count.toLocaleString('en-US'),
          replies: group2.bot_reply_count.toLocaleString('en-US'),
        }),
        sub: '热闹插话与夜晚接梗从不缺席',
        accent: '#2233ff',
      })
    }

    const private1 = social.top_private_chats[0]
    if (private1) {
      items.push({
        id: 'private-1',
        tag: t('annualReport.chapters.social.topPrivateTag', {
          defaultValue: '#{{rank}} 一对一私聊',
          rank: 1,
        }),
        name: private1.name,
        masked: t('annualReport.privacy.privateFallback', {
          defaultValue: '好友 {{index}} 的私聊',
          index: 1,
        }),
        meta: t('annualReport.chapters.social.groupMeta', {
          defaultValue: '{{platform}} · 共 {{messages}} 条消息 · 回复 {{replies}} 次',
          platform: private1.platform,
          messages: private1.message_count.toLocaleString('en-US'),
          replies: private1.bot_reply_count.toLocaleString('en-US'),
        }),
        sub: '安静倾听与长文接话都在这里发生',
        accent: '#ff5a1f',
      })
    }

    items.push({
      id: 'social-map',
      tag: t('annualReport.chapters.social.socialMapTag', { defaultValue: '年度社交版图' }),
      name: t('annualReport.chapters.social.mapTitle', {
        defaultValue: '活跃在 {{platforms}} 个平台',
        platforms: Math.max(1, social.active_platforms.length),
      }),
      masked: t('annualReport.chapters.social.mapTitle', {
        defaultValue: '活跃在 {{platforms}} 个平台',
        platforms: Math.max(1, social.active_platforms.length),
      }),
      meta: t('annualReport.chapters.social.mapMeta', {
        defaultValue: '{{groups}} 个群聊 · {{privates}} 个私聊 · 新结识 {{friends}} 位朋友',
        groups: social.total_groups,
        privates: social.total_private_chats,
        friends: social.new_friends_count,
      }),
      sub: '圈子慢慢变大，老朋友一直还在身边',
      accent: '#22c55e',
    })

    if (social.top_nickname_changer) {
      const changer = social.top_nickname_changer
      const maskedFriend = t('annualReport.privacy.friendFallback', {
        defaultValue: '好友 {{index}}',
        index: 1,
      })
      items.push({
        id: 'nickname-changer',
        tag: t('annualReport.chapters.social.nicknameTag', { defaultValue: '年度百变马甲王' }),
        name: `${changer.name} · ${changer.alias_count}`,
        masked: `${maskedFriend} · ${changer.alias_count}`,
        meta: t('annualReport.chapters.social.nicknameMeta', {
          defaultValue: '换过 {{count}} 个群名片，麦麦每次都稳稳认出',
          count: changer.alias_count,
        }),
        sub: '名字与头衔再怎么换，老朋友的语气始终不变',
        accent: '#d4ff00',
      })
    } else if (social.top_friends[1]) {
      const friend2 = social.top_friends[1]
      items.push({
        id: 'friend-2',
        tag: t('annualReport.chapters.social.topFriendTag', {
          defaultValue: '#{{rank}} 挚友伙伴',
          rank: 2,
        }),
        name: friend2.name,
        masked: t('annualReport.privacy.friendFallback', {
          defaultValue: '好友 {{index}}',
          index: 2,
        }),
        meta: t('annualReport.chapters.social.friendMeta', {
          defaultValue: '{{platforms}} · 共同互动 {{count}} 次',
          platforms: friend2.platforms.join(' + ') || '常聊平台',
          count: friend2.interaction_count.toLocaleString('en-US'),
        }),
        sub: '细水长流式陪伴，每次出现都有话聊',
        accent: '#d4ff00',
      })
    }

    return items
  }, [social, t])

  const [deckOrder, setDeckOrder] = useState<number[]>(() => cards.map((_, idx) => idx))
  const [hasInteracted, setHasInteracted] = useState(false)

  const cardsKey = useMemo(
    () => cards.map((card) => `${card.id}:${card.name}:${card.meta}`).join('|'),
    [cards]
  )
  const [prevCardsKey, setPrevCardsKey] = useState(cardsKey)
  if (cardsKey !== prevCardsKey) {
    setPrevCardsKey(cardsKey)
    setDeckOrder(cards.map((_, idx) => idx))
  }

  const stageRef = useRef<HTMLDivElement | null>(null)
  const cardElsRef = useRef<Array<HTMLElement | null>>([])
  const keepStampRefs = useRef<Array<HTMLDivElement | null>>([])
  const skipStampRefs = useRef<Array<HTMLDivElement | null>>([])
  const springsRef = useRef<CardSprings[]>([])
  const orderRef = useRef<number[]>(deckOrder)
  const flingTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const peekTimersRef = useRef<Array<ReturnType<typeof setTimeout>>>([])
  const hasInteractedRef = useRef(false)
  const hasPeekedRef = useRef(false)
  const isActiveRef = useRef(isActive)

  useEffect(() => {
    orderRef.current = deckOrder
  }, [deckOrder])

  const clearPeekTimers = useCallback(() => {
    if (peekTimersRef.current.length === 0) return
    peekTimersRef.current.forEach((timer) => clearTimeout(timer))
    peekTimersRef.current = []
  }, [])

  const markInteracted = useCallback(() => {
    clearPeekTimers()
    if (!hasInteractedRef.current) {
      hasInteractedRef.current = true
      setHasInteracted(true)
    }
  }, [clearPeekTimers])

  const applyTargets = useCallback((order: number[], immediate: boolean) => {
    order.forEach((rawIdx, depth) => {
      const sp = springsRef.current[rawIdx]
      const cardEl = cardElsRef.current[rawIdx]
      if (!sp || !cardEl) return
      const tf = getDeckTransform(depth)
      cardEl.style.zIndex = String(20 - depth)
      cardEl.style.pointerEvents = isActiveRef.current && depth === 0 ? 'auto' : 'none'
      setSpringTarget(sp.x, tf.x, immediate)
      setSpringTarget(sp.y, tf.y, immediate)
      setSpringTarget(sp.rot, tf.rot, immediate)
      setSpringTarget(sp.scale, tf.scale, immediate)
      setSpringTarget(sp.bright, tf.bright, immediate)
      setSpringTarget(sp.op, tf.op, immediate)
    })
  }, [])

  useEffect(() => {
    isActiveRef.current = isActive
    applyTargets(orderRef.current, true)
  }, [isActive, applyTargets])

  useEffect(() => {
    const nextSprings: CardSprings[] = cards.map((_, rawIdx) => {
      const sp: CardSprings = {
        rawIdx,
        x: createSpring(0, 280, 20),
        y: createSpring(0, 280, 20),
        rot: createSpring(0, 280, 20),
        scale: createSpring(1, 260, 22),
        bright: createSpring(1, 260, 22),
        op: createSpring(1, 260, 22),
      }
      const updateVisual = () => {
        const cardEl = cardElsRef.current[rawIdx]
        if (!cardEl) return
        cardEl.style.transform = `translate3d(${sp.x.x.toFixed(2)}px, ${sp.y.x.toFixed(2)}px, 0) rotate(${sp.rot.x.toFixed(2)}deg) scale(${sp.scale.x.toFixed(4)})`
        cardEl.style.opacity = sp.op.x.toFixed(3)
        cardEl.style.filter = `brightness(${Math.max(0.25, sp.bright.x).toFixed(3)})`
      }
      sp.x.onUpdate = updateVisual
      sp.y.onUpdate = updateVisual
      sp.rot.onUpdate = updateVisual
      sp.scale.onUpdate = updateVisual
      sp.bright.onUpdate = updateVisual
      sp.op.onUpdate = updateVisual
      return sp
    })

    springsRef.current = nextSprings
    const initialOrder = cards.map((_, idx) => idx)
    orderRef.current = initialOrder
    applyTargets(initialOrder, true)

    return () => {
      clearPeekTimers()
      if (flingTimerRef.current) {
        clearTimeout(flingTimerRef.current)
        flingTimerRef.current = null
      }
      nextSprings.forEach((sp) => {
        stopSpring(sp.x)
        stopSpring(sp.y)
        stopSpring(sp.rot)
        stopSpring(sp.scale)
        stopSpring(sp.bright)
        stopSpring(sp.op)
      })
      springsRef.current = []
    }
  }, [cards, applyTargets, clearPeekTimers])

  // 首次进入第 4 章且用户未交互时，用一次轻微物理试探晃动暗示可左右拖出与后方叠层
  useEffect(() => {
    clearPeekTimers()
    if (!isActive || hasInteractedRef.current || hasPeekedRef.current || cards.length <= 1 || prefersReducedMotion()) {
      return
    }
    hasPeekedRef.current = true
    const t1 = setTimeout(() => {
      if (hasInteractedRef.current) return
      const currentOrder = orderRef.current
      const topSp = springsRef.current[currentOrder[0]]
      const nextSp = springsRef.current[currentOrder[1]]
      if (!topSp) return
      setSpringTarget(topSp.x, 26, false)
      setSpringTarget(topSp.rot, 3.2, false)
      if (nextSp) {
        const tf1 = getDeckTransform(1)
        setSpringTarget(nextSp.x, tf1.x - 6, false)
        setSpringTarget(nextSp.rot, tf1.rot - 1.2, false)
      }
    }, 420)
    const t2 = setTimeout(() => {
      if (hasInteractedRef.current) return
      const currentOrder = orderRef.current
      const topSp = springsRef.current[currentOrder[0]]
      const nextSp = springsRef.current[currentOrder[1]]
      if (!topSp) return
      setSpringTarget(topSp.x, -18, false)
      setSpringTarget(topSp.rot, -2.2, false)
      if (nextSp) {
        const tf1 = getDeckTransform(1)
        setSpringTarget(nextSp.x, tf1.x, false)
        setSpringTarget(nextSp.rot, tf1.rot, false)
      }
    }, 660)
    const t3 = setTimeout(() => {
      if (hasInteractedRef.current) return
      applyTargets(orderRef.current, false)
    }, 900)
    peekTimersRef.current = [t1, t2, t3]

    return () => {
      clearPeekTimers()
      applyTargets(orderRef.current, true)
    }
  }, [isActive, cards.length, applyTargets, clearPeekTimers])

  const flingCard = useCallback(
    (isKeep: boolean) => {
      markInteracted()
      const currentOrder = orderRef.current
      if (currentOrder.length === 0) return
      const topRaw = currentOrder[0]
      const sp = springsRef.current[topRaw]
      const card = cards[topRaw]
      if (!sp || !card) return

      playMicroTick(soundEnabled, isKeep ? 780 : 420, 0.05)
      if (isKeep) {
        onKeep(card)
      }

      if (currentOrder.length <= 1) {
        setSpringTarget(sp.x, isKeep ? 28 : -28, false)
        if (flingTimerRef.current) clearTimeout(flingTimerRef.current)
        flingTimerRef.current = setTimeout(() => applyTargets(currentOrder, false), 120)
        return
      }

      const dir = isKeep ? 1 : -1
      sp.x.k = 360
      sp.x.d = 26
      sp.rot.k = 360
      sp.rot.d = 26
      setSpringTarget(sp.x, dir * 440, false)
      setSpringTarget(sp.rot, dir * 20, false)
      setSpringTarget(sp.op, 0, false)

      if (flingTimerRef.current) clearTimeout(flingTimerRef.current)
      flingTimerRef.current = setTimeout(
        () => {
          const rotated = [...currentOrder.slice(1), topRaw]
          orderRef.current = rotated
          setDeckOrder(rotated)
          const backTf = getDeckTransform(rotated.length - 1)
          setSpringTarget(sp.x, backTf.x, true)
          setSpringTarget(sp.rot, backTf.rot, true)
          setSpringTarget(sp.y, backTf.y - 12, true)
          setSpringTarget(sp.scale, backTf.scale, true)
          setSpringTarget(sp.op, 0, true)
          applyTargets(rotated, false)
        },
        prefersReducedMotion() ? 10 : 185
      )
    },
    [applyTargets, cards, markInteracted, onKeep, soundEnabled]
  )

  useEffect(() => {
    const stage = stageRef.current
    if (!stage || cards.length === 0) return

    let dragging = false
    let startX = 0
    let startY = 0
    let grabSign = 1
    let lastDx = 0
    let lastMoveTs = 0
    let vx = 0

    const onPointerDown = (e: PointerEvent) => {
      if (!isActiveRef.current) return
      const topRaw = orderRef.current[0]
      const topEl = cardElsRef.current[topRaw]
      const topSp = springsRef.current[topRaw]
      if (!topEl || !topSp || !(e.target instanceof Node) || !topEl.contains(e.target)) {
        return
      }
      markInteracted()
      dragging = true
      const rect = topEl.getBoundingClientRect()
      const midY = rect.top + rect.height / 2
      grabSign = e.clientY < midY ? 1 : -1
      startX = e.clientX
      startY = e.clientY
      lastDx = 0
      vx = 0
      lastMoveTs = typeof performance !== 'undefined' ? performance.now() : Date.now()
      topSp.x.k = 900
      topSp.x.d = 50
      topSp.y.k = 900
      topSp.y.d = 50
      topSp.rot.k = 900
      topSp.rot.d = 50
      try {
        stage.setPointerCapture(e.pointerId)
      } catch {
        // 测试环境可能未完整实现 pointer capture
      }
    }

    const onPointerMove = (e: PointerEvent) => {
      if (!dragging) return
      const currentOrder = orderRef.current
      const topRaw = currentOrder[0]
      const topSp = springsRef.current[topRaw]
      if (!topSp) return

      const dx = e.clientX - startX
      const dy = e.clientY - startY
      const now = typeof performance !== 'undefined' ? performance.now() : Date.now()
      const dt = Math.max(now - lastMoveTs, 8)
      vx = (dx - lastDx) / dt
      lastDx = dx
      lastMoveTs = now

      setSpringTarget(topSp.x, dx, true)
      setSpringTarget(topSp.y, dy * 0.35, true)
      setSpringTarget(topSp.rot, Math.max(-16, Math.min(16, dx * 0.055 * grabSign)), true)

      const keepStamp = keepStampRefs.current[topRaw]
      const skipStamp = skipStampRefs.current[topRaw]
      if (keepStamp) keepStamp.style.opacity = String(Math.max(0, Math.min(1, (dx - 18) / 70)))
      if (skipStamp) skipStamp.style.opacity = String(Math.max(0, Math.min(1, (-dx - 18) / 70)))

      const dragP = Math.max(0, Math.min(1, Math.abs(dx) / 145))
      for (let depth = 1; depth < currentOrder.length; depth += 1) {
        const bgSp = springsRef.current[currentOrder[depth]]
        if (!bgSp) continue
        const cur = getDeckTransform(depth)
        const next = getDeckTransform(depth - 1)
        setSpringTarget(bgSp.x, cur.x + (next.x - cur.x) * dragP, true)
        setSpringTarget(bgSp.y, cur.y + (next.y - cur.y) * dragP, true)
        setSpringTarget(bgSp.rot, cur.rot + (next.rot - cur.rot) * dragP, true)
        setSpringTarget(bgSp.scale, cur.scale + (next.scale - cur.scale) * dragP, true)
        setSpringTarget(bgSp.bright, cur.bright + (next.bright - cur.bright) * dragP, true)
        setSpringTarget(bgSp.op, cur.op + (next.op - cur.op) * dragP, true)
      }
    }

    const releaseDrag = () => {
      if (!dragging) return
      dragging = false
      const currentOrder = orderRef.current
      const topRaw = currentOrder[0]
      const topSp = springsRef.current[topRaw]
      if (!topSp) return

      const keepStamp = keepStampRefs.current[topRaw]
      const skipStamp = skipStampRefs.current[topRaw]
      if (keepStamp) keepStamp.style.opacity = '0'
      if (skipStamp) skipStamp.style.opacity = '0'

      if (Math.abs(topSp.x.x) > 90 || Math.abs(vx) > 0.55) {
        flingCard(topSp.x.x >= 0)
      } else {
        topSp.x.k = 280
        topSp.x.d = 18
        topSp.y.k = 280
        topSp.y.d = 18
        topSp.rot.k = 280
        topSp.rot.d = 18
        applyTargets(currentOrder, false)
      }
    }

    stage.addEventListener('pointerdown', onPointerDown)
    stage.addEventListener('pointermove', onPointerMove)
    stage.addEventListener('pointerup', releaseDrag)
    stage.addEventListener('pointercancel', releaseDrag)
    return () => {
      stage.removeEventListener('pointerdown', onPointerDown)
      stage.removeEventListener('pointermove', onPointerMove)
      stage.removeEventListener('pointerup', releaseDrag)
      stage.removeEventListener('pointercancel', releaseDrag)
    }
  }, [applyTargets, cards.length, flingCard, markInteracted])

  if (cards.length === 0) {
    return (
      <div className="deck-stage flex items-center justify-center">
        <div className="rounded-2xl border border-white/15 bg-[#191919] p-5 text-center">
          <p className="text-sm font-bold text-zinc-200">
            {t('annualReport.states.moduleEmpty', {
              defaultValue: '这一部分今年暂时还是空白，等明年一起写满。',
            })}
          </p>
        </div>
      </div>
    )
  }

  const activeRaw = deckOrder[0] ?? 0
  const activeIdx = activeRaw + 1

  return (
    <div className="flex min-h-0 flex-1 flex-col justify-between gap-2 pt-2">
      <div
        ref={stageRef}
        className="deck-stage reveal-item d-2 my-auto"
        aria-label={t('annualReport.chapters.social.title', { defaultValue: '麦麦去过的主场' })}
      >
        {cards.length > 1 && (
          <>
            <div
              aria-hidden="true"
              className={`deck-edge-cue deck-edge-cue-left pointer-events-none absolute left-0 top-1/2 z-30 -translate-y-1/2 transition-opacity duration-300 ${
                hasInteracted ? 'opacity-25' : 'opacity-75'
              }`}
            >
              <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.4" strokeLinecap="round" strokeLinejoin="round">
                <path d="M13 17l-5-5 5-5" />
                <path d="M19 17l-5-5 5-5" opacity="0.45" />
              </svg>
            </div>
            <div
              aria-hidden="true"
              className={`deck-edge-cue deck-edge-cue-right pointer-events-none absolute right-0 top-1/2 z-30 -translate-y-1/2 transition-opacity duration-300 ${
                hasInteracted ? 'opacity-25' : 'opacity-75'
              }`}
            >
              <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.4" strokeLinecap="round" strokeLinejoin="round">
                <path d="M11 17l5-5-5-5" />
                <path d="M5 17l5-5-5-5" opacity="0.45" />
              </svg>
            </div>
          </>
        )}

        {cards.map((item, rawIdx) => {
          const displayName = privacy ? item.masked : item.name
          const isFront = rawIdx === activeRaw
          return (
            <article
              key={item.id}
              ref={(el) => {
                cardElsRef.current[rawIdx] = el
              }}
              className="deck-card"
            >
              <div
                aria-hidden="true"
                className="pointer-events-none absolute inset-x-0 top-0 h-[3px]"
                style={{ backgroundColor: item.accent }}
              />
              <div
                aria-hidden="true"
                className="pointer-events-none mx-auto -mt-1.5 mb-1 h-1 w-10 rounded-full bg-white/25"
              />
              {isFront && cards.length > 1 && (
                <>
                  <span
                    aria-hidden="true"
                    className="pointer-events-none absolute top-1/2 left-1.5 h-8 w-1 -translate-y-1/2 rounded-full bg-white/15"
                  />
                  <span
                    aria-hidden="true"
                    className="pointer-events-none absolute top-1/2 right-1.5 h-8 w-1 -translate-y-1/2 rounded-full bg-white/15"
                  />
                </>
              )}

              <div className="flex items-center justify-between gap-2">
                <span className="font-mono-tech rounded-full bg-white/10 px-2.5 py-1 text-xs font-bold text-white">
                  {item.tag}
                </span>
                <span
                  className="h-3 w-3 rounded-full"
                  style={{ backgroundColor: item.accent }}
                />
              </div>
              <div className="my-auto space-y-2 px-1">
                <h3 className="text-2xl leading-tight font-black tracking-tight text-white">
                  {displayName}
                </h3>
                <p
                  className="font-mono-tech text-xs font-bold"
                  style={{ color: item.accent }}
                >
                  {item.meta}
                </p>
              </div>
              <div className="flex items-center justify-between gap-2 border-t border-white/12 pt-3">
                <p className="text-xs leading-snug text-zinc-300">{item.sub}</p>
              </div>

              <div
                ref={(el) => {
                  keepStampRefs.current[rawIdx] = el
                }}
                aria-hidden="true"
                className="sticker-hard pointer-events-none absolute top-5 right-5 flex h-9 w-9 rotate-[10deg] items-center justify-center bg-[#d4ff00] text-[#0b0b0b] opacity-0"
              >
                <svg width="18" height="18" viewBox="0 0 24 24" fill="currentColor">
                  <path d="M12 2.5l2.9 6 6.6.9-4.8 4.6 1.2 6.5L12 17.4l-5.9 3.1 1.2-6.5L2.5 9.4l6.6-.9L12 2.5z" />
                </svg>
              </div>
              <div
                ref={(el) => {
                  skipStampRefs.current[rawIdx] = el
                }}
                aria-hidden="true"
                className="sticker-hard pointer-events-none absolute top-5 left-5 flex h-9 w-9 -rotate-[10deg] items-center justify-center bg-[#ff5a1f] text-[#0b0b0b] opacity-0"
              >
                <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.8" strokeLinecap="round" strokeLinejoin="round">
                  <path d="M19 12H5" />
                  <path d="M12 19l-7-7 7-7" />
                </svg>
              </div>
            </article>
          )
        })}
      </div>

      <div className="reveal-item d-3 flex shrink-0 items-center justify-between gap-2 pt-1">
        <button
          type="button"
          onClick={() => flingCard(false)}
          className="btn-press cursor-pointer rounded-full border border-white/20 bg-white/5 px-4 py-2 text-xs font-bold text-white"
        >
          {t('annualReport.chapters.social.btnSkip', { defaultValue: '← 下一张' })}
        </button>

        <div
          className="flex items-center gap-1.5"
          aria-label={`${activeIdx} / ${cards.length}`}
        >
          {cards.map((item, idx) => {
            const active = idx === activeRaw
            return (
              <span
                key={item.id}
                aria-hidden="true"
                className="h-1.5 rounded-full transition-all duration-300"
                style={{
                  width: active ? '20px' : '6px',
                  backgroundColor: active ? item.accent : 'rgba(255, 255, 255, 0.28)',
                }}
              />
            )
          })}
        </div>

        <button
          type="button"
          onClick={() => flingCard(true)}
          className="btn-press cursor-pointer rounded-full bg-[#d4ff00] px-4 py-2 text-xs font-black text-[#0b0b0b]"
        >
          {t('annualReport.chapters.social.btnKeep', { defaultValue: '留念这张 ★' })}
        </button>
      </div>
    </div>
  )
}
