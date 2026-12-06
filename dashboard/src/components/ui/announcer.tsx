import type { MutableRefObject, ReactNode } from 'react'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'

import { AnnouncerContext } from './announcer-context'
import type { Politeness } from './announcer-context'

interface AnnouncerState {
  polite: string
  assertive: string
}

type AnnounceFn = (message: string, politeness?: Politeness) => void

/** 高频播报只更新这块叶子，不让 AnnouncerProvider 带着 children 一起重渲染。 */
function AnnouncerLiveRegion({ announceRef }: { announceRef: MutableRefObject<AnnounceFn | null> }) {
  const [messages, setMessages] = useState<AnnouncerState>({ polite: '', assertive: '' })
  // 用于清空 -> 重新设置，触发屏幕阅读器重新朗读相同消息
  const politeTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const assertiveTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)

  const announce = useCallback((message: string, politeness: Politeness = 'polite') => {
    if (politeness === 'assertive') {
      // 先清空，再填入，确保屏幕阅读器重新朗读
      setMessages((prev: AnnouncerState) => ({ ...prev, assertive: '' }))
      if (assertiveTimerRef.current) clearTimeout(assertiveTimerRef.current)
      assertiveTimerRef.current = setTimeout(() => {
        setMessages((prev: AnnouncerState) => ({ ...prev, assertive: message }))
      }, 50)
    } else {
      setMessages((prev: AnnouncerState) => ({ ...prev, polite: '' }))
      if (politeTimerRef.current) clearTimeout(politeTimerRef.current)
      politeTimerRef.current = setTimeout(() => {
        setMessages((prev: AnnouncerState) => ({ ...prev, polite: message }))
      }, 50)
    }
  }, [])

  useEffect(() => {
    announceRef.current = announce
    return () => {
      if (announceRef.current === announce) announceRef.current = null
      if (politeTimerRef.current) clearTimeout(politeTimerRef.current)
      if (assertiveTimerRef.current) clearTimeout(assertiveTimerRef.current)
    }
  }, [announce, announceRef])

  return (
    <>
      {/* aria-live 区域：视觉隐藏，屏幕阅读器可读 */}
      <div
        aria-live="polite"
        aria-atomic="true"
        className="sr-only"
      >
        {messages.polite}
      </div>
      <div
        aria-live="assertive"
        aria-atomic="true"
        className="sr-only"
      >
        {messages.assertive}
      </div>
    </>
  )
}

/**
 * AnnouncerProvider — 在应用根部挂载两个 aria-live 区域
 *
 * 将此组件包裹在应用根节点，所有子组件即可通过 useAnnounce() 播报消息。
 * aria-live 区域视觉上隐藏（sr-only），不影响布局。
 */
export function AnnouncerProvider({ children }: { children: ReactNode }) {
  const announceRef = useRef<AnnounceFn | null>(null)
  const announce = useCallback<AnnounceFn>((message, politeness) => {
    announceRef.current?.(message, politeness)
  }, [])
  const value = useMemo(() => ({ announce }), [announce])

  return (
    <AnnouncerContext.Provider value={value}>
      {children}
      <AnnouncerLiveRegion announceRef={announceRef} />
    </AnnouncerContext.Provider>
  )
}
