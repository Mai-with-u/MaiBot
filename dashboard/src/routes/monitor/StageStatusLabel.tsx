import { useEffect, useState } from 'react'

import { MotionThinkingText } from '@/components/motion'
import type { StageStatusInfo } from './use-maisaka-monitor'

export function StageStatusLabel({ status }: { status: StageStatusInfo }) {
  const waitUntil = status.agentState === 'wait' ? status.waitUntil : undefined

  // 使用后端的等待截止时间，刷新或重新进入页面后仍显示真实剩余时间。
  if (waitUntil !== undefined) {
    return <WaitCountdown key={waitUntil} waitUntil={waitUntil} />
  }
  const idle = status.stage === '等待消息' || !status.stage
  const text = status.stage === '等待消息' ? '空闲' : status.stage || '未知阶段'
  return <MotionThinkingText text={text} active={!idle} />
}

function WaitCountdown({ waitUntil }: { waitUntil: number }) {
  const [now, setNow] = useState(() => Date.now() / 1000)

  useEffect(() => {
    if (waitUntil <= Date.now() / 1000) return
    const timer = window.setInterval(() => {
      const next = Date.now() / 1000
      setNow(next)
      if (waitUntil <= next) window.clearInterval(timer)
    }, 1000)
    return () => window.clearInterval(timer)
  }, [waitUntil])

  return <>等待({Math.max(0, Math.ceil(waitUntil - now))}s)</>
}
