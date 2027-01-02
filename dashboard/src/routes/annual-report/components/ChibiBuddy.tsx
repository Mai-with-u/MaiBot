import { useEffect, useRef, useState, type MouseEvent } from 'react'
import { useTranslation } from 'react-i18next'

import { BUDDY_LINES, CHIBI_POSE_SRC, type ChibiPose } from '../chibi-constants'
import {
  createSpring,
  playMicroTick,
  prefersReducedMotion,
  setSpringTarget,
  stopSpring,
} from '../spring-engine'

export interface ChibiSpeechBubbleState {
  visible: boolean
  text: string
  topPx: number
  alignRight: boolean
  offsetPx: number
}

interface ChibiBuddyProps {
  pose: ChibiPose
  slideIndex: number
  sizeClassName?: string
  className?: string
  ariaLabel?: string
  soundEnabled: boolean
  showChibi: boolean
  /** 当外部交互（如留念卡片）触发额外跳跃动作时递增此令牌 */
  hopToken?: number
  /** 当前章激活时触发入场弹性 pop */
  enterToken?: number
  onPoke?: (anchorEl: HTMLButtonElement, message: string) => void
}

/**
 * Q版麦麦贴纸伙伴：支持章切换弹性出场、点击挤压拉伸回弹与临时换表情。
 */
export function ChibiBuddy({
  pose,
  slideIndex,
  sizeClassName = 'w-[78px] h-[78px]',
  className = '',
  ariaLabel,
  soundEnabled,
  showChibi,
  hopToken = 0,
  enterToken = 0,
  onPoke,
}: ChibiBuddyProps) {
  const { t } = useTranslation()
  const btnRef = useRef<HTMLButtonElement | null>(null)
  const imgRef = useRef<HTMLImageElement | null>(null)
  const pokeRestoreTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const tickTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const prevPoseRef = useRef<ChibiPose>(pose)
  const [pokedPose, setPokedPose] = useState<ChibiPose | null>(null)

  const activePose = pokedPose ?? pose
  const src = CHIBI_POSE_SRC[activePose]
  const baseSizeMatch = sizeClassName.match(/w-\[(\d+)px\]/)
  const baseSizePx = baseSizeMatch ? Number(baseSizeMatch[1]) : 78

  useEffect(() => {
    return () => {
      if (pokeRestoreTimerRef.current) clearTimeout(pokeRestoreTimerRef.current)
      if (tickTimerRef.current) clearTimeout(tickTimerRef.current)
    }
  }, [])

  // 姿势自然切换（如昼夜滑块切到夜晚/热聊）时的弹性 pop
  useEffect(() => {
    if (prevPoseRef.current === pose) {
      return
    }
    prevPoseRef.current = pose
    const imgEl = imgRef.current
    if (!imgEl || prefersReducedMotion()) {
      return
    }
    const spring = createSpring(0.76, 360, 16, (val) => {
      imgEl.style.transform = `scale(${val.toFixed(3)})`
    })
    spring.onUpdate?.(0.76, 0)
    setSpringTarget(spring, 1, false)
    return () => stopSpring(spring)
  }, [pose])

  // 章节入场弹性 pop
  useEffect(() => {
    if (enterToken <= 0 || !showChibi) {
      return
    }
    const imgEl = imgRef.current
    if (!imgEl || prefersReducedMotion()) {
      return
    }
    const spring = createSpring(0.84, 320, 16, (val) => {
      const lift = (1 - val) * 18
      imgEl.style.transform = `translate3d(0, ${lift.toFixed(2)}px, 0) scale(${val.toFixed(3)})`
    })
    spring.onUpdate?.(0.84, 0)
    setSpringTarget(spring, 1, false)
    return () => stopSpring(spring)
  }, [enterToken, showChibi])

  // 外部跳跃（如卡片留念）
  useEffect(() => {
    if (hopToken <= 0 || !showChibi) {
      return
    }
    const imgEl = imgRef.current
    if (!imgEl || prefersReducedMotion()) {
      return
    }
    const spring = createSpring(-14, 340, 14, (val) => {
      imgEl.style.transform = `translate3d(0, ${val.toFixed(2)}px, 0)`
    })
    spring.onUpdate?.(-14, 0)
    setSpringTarget(spring, 0, false)
    return () => stopSpring(spring)
  }, [hopToken, showChibi])

  const handleClick = (event: MouseEvent<HTMLButtonElement>) => {
    event.stopPropagation()
    if (!showChibi || !btnRef.current) {
      return
    }
    playMicroTick(soundEnabled, 820, 0.055)
    if (tickTimerRef.current) clearTimeout(tickTimerRef.current)
    tickTimerRef.current = setTimeout(() => {
      playMicroTick(soundEnabled, 1040, 0.045)
    }, 55)

    const imgEl = imgRef.current
    if (imgEl && !prefersReducedMotion()) {
      const sx = createSpring(1.22, 360, 14, (val) => {
        const sy = Math.max(0.76, 2 - val)
        const hopY = -Math.max(0, (1.18 - val) * 44)
        imgEl.style.transform = `translate3d(0, ${hopY.toFixed(2)}px, 0) scaleX(${val.toFixed(3)}) scaleY(${sy.toFixed(3)})`
      })
      setSpringTarget(sx, 1, false)
    }

    const tempPose: ChibiPose = pose === 'meme' ? 'cheer' : 'meme'
    setPokedPose(tempPose)
    if (pokeRestoreTimerRef.current) clearTimeout(pokeRestoreTimerRef.current)
    pokeRestoreTimerRef.current = setTimeout(() => {
      setPokedPose(null)
    }, 1250)

    const fallbackLine = BUDDY_LINES[slideIndex] ?? BUDDY_LINES[0]
    const localizedLine = t(`annualReport.chibi.pokeLines.${slideIndex}`, {
      defaultValue: fallbackLine,
    })
    onPoke?.(btnRef.current, localizedLine)
  }

  return (
    <button
      ref={btnRef}
      type="button"
      onClick={handleClick}
      className={`chibi-buddy-btn chibi-zone chibi-sticker-idle active:scale-[0.96] ${className}`}
      aria-label={ariaLabel ?? t('annualReport.chibi.pokeHint', { defaultValue: '戳一戳麦麦小人' })}
    >
      <img
        ref={imgRef}
        src={src}
        alt=""
        className={`chibi-sticker block ${sizeClassName}`}
        style={{
          width: `calc(${baseSizePx}px * var(--chibi-scale, 1))`,
          height: `calc(${baseSizePx}px * var(--chibi-scale, 1))`,
        }}
        draggable={false}
      />
    </button>
  )
}

interface ChibiSpeechBubbleProps {
  bubble: ChibiSpeechBubbleState
  showChibi: boolean
}

/** 贴纸气泡组件，由父级舞台统一坐标锚定 */
export function ChibiSpeechBubble({ bubble, showChibi }: ChibiSpeechBubbleProps) {
  const visible = showChibi && bubble.visible
  return (
    <div
      role="status"
      aria-live="polite"
      className={`chibi-speech ${visible ? 'is-visible' : ''}`}
      style={{
        top: `${bubble.topPx}px`,
        left: bubble.alignRight ? 'auto' : `${bubble.offsetPx}px`,
        right: bubble.alignRight ? `${bubble.offsetPx}px` : 'auto',
      }}
    >
      {bubble.text}
    </div>
  )
}
