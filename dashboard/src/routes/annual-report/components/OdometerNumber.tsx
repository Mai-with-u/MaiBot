import { useEffect, useMemo, useRef } from 'react'

import {
  createSpring,
  prefersReducedMotion,
  setSpringTarget,
  stopSpring,
  type SpringInstance,
} from '../spring-engine'

interface OdometerNumberProps {
  /** 要展示的数字或已格式化字符串（支持千分位逗号和小数点） */
  value: number | string
  /** 外部容器类名 */
  className?: string
  /** 当该值变化时重新触发滚轮动画 */
  animateKey?: string | number
}

const DRUM_DIGITS = Array.from({ length: 20 }, (_, idx) => idx % 10)

/**
 * 机械滚轮数字组件：每位数字拥有独立弹簧滚轮，高速滚动时带纵向拉伸与轻微动态模糊。
 */
export function OdometerNumber({ value, className, animateKey }: OdometerNumberProps) {
  const formatted = useMemo(() => {
    if (typeof value === 'number') {
      return Number.isFinite(value) ? value.toLocaleString('en-US') : '0'
    }
    return String(value)
  }, [value])

  const chars = useMemo(() => formatted.split(''), [formatted])
  const drumRefs = useRef<Array<HTMLSpanElement | null>>([])

  useEffect(() => {
    const reduced = prefersReducedMotion()
    const springs: SpringInstance[] = []
    const timers: ReturnType<typeof setTimeout>[] = []
    let digitIdx = 0

    chars.forEach((ch, charIdx) => {
      if (ch < '0' || ch > '9') {
        return
      }
      const drumEl = drumRefs.current[charIdx]
      if (!drumEl) {
        return
      }
      const targetDigit = Number.parseInt(ch, 10)
      const targetStep = 10 + targetDigit
      const startStep = reduced ? targetStep : targetDigit
      const myOrder = digitIdx
      digitIdx += 1

      const spring = createSpring(startStep, 175, 22, (val, vel) => {
        const speed = Math.abs(vel)
        const stretch = reduced ? 1 : 1 + Math.min(speed * 0.008, 0.14)
        const blur = reduced ? 0 : Math.min(speed * 0.045, 2.2)
        drumEl.style.transform = `translate3d(0, ${(-val * 1.08).toFixed(4)}em, 0) scaleY(${stretch.toFixed(4)})`
        drumEl.style.filter = blur > 0.18 ? `blur(${blur.toFixed(2)}px)` : 'none'
      })

      spring.onUpdate?.(spring.x, 0)
      springs.push(spring)

      if (!reduced) {
        const timer = setTimeout(() => {
          setSpringTarget(spring, targetStep, false)
        }, myOrder * 55 + 40)
        timers.push(timer)
      }
    })

    return () => {
      timers.forEach((timer) => clearTimeout(timer))
      springs.forEach((spring) => stopSpring(spring))
    }
  }, [chars, animateKey])

  return (
    <div className={className} aria-label={formatted}>
      <span className="sr-only">{formatted}</span>
      <div className="odo-wrap" aria-hidden="true">
        {chars.map((ch, idx) => {
          if (ch >= '0' && ch <= '9') {
            return (
              <span key={`d-${idx}`} className="odo-col">
                <span
                  ref={(el) => {
                    drumRefs.current[idx] = el
                  }}
                  className="odo-drum"
                >
                  {DRUM_DIGITS.map((num, cellIdx) => (
                    <span key={cellIdx} className="odo-digit">
                      {num}
                    </span>
                  ))}
                </span>
              </span>
            )
          }
          return (
            <span key={`s-${idx}`} className="odo-sep">
              {ch}
            </span>
          )
        })}
      </div>
    </div>
  )
}
