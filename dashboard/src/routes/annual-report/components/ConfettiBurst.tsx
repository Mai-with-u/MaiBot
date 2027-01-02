import { useEffect, useRef, type RefObject } from 'react'

import { prefersReducedMotion } from '../spring-engine'

interface ConfettiPiece {
  x: number
  y: number
  vx: number
  vy: number
  rot: number
  vr: number
  size: number
  color: string
  life: number
}

interface ConfettiBurstProps {
  /** 每当此数字递增时触发一次彩带喷发 */
  triggerKey: number
  /** 故事画框容器引用，用于读取宽高 */
  frameRef: RefObject<HTMLElement | null>
}

const CONFETTI_COLORS = ['#d4ff00', '#ff4da6', '#2233ff', '#ff5a1f', '#ffffff'] as const

/**
 * 舞台顶部彩带喷发层：在进入海报工坊或盖章揭晓时轻快散落，支持 reduced-motion 降级。
 */
export function ConfettiBurst({ triggerKey, frameRef }: ConfettiBurstProps) {
  const canvasRef = useRef<HTMLCanvasElement | null>(null)

  useEffect(() => {
    if (triggerKey <= 0 || prefersReducedMotion()) {
      return
    }
    const canvas = canvasRef.current
    const frame = frameRef.current
    if (!canvas || !frame) {
      return
    }
    const ctx = canvas.getContext('2d')
    if (!ctx) {
      return
    }

    const w = frame.clientWidth || 380
    const h = frame.clientHeight || 680
    canvas.width = w * 2
    canvas.height = h * 2
    ctx.setTransform(2, 0, 0, 2, 0, 0)

    const pieces: ConfettiPiece[] = Array.from({ length: 28 }, () => ({
      x: w * 0.5 + (Math.random() - 0.5) * 60,
      y: 95,
      vx: (Math.random() - 0.5) * 340,
      vy: -160 - Math.random() * 220,
      rot: Math.random() * Math.PI * 2,
      vr: (Math.random() - 0.5) * 10,
      size: 6 + Math.random() * 5,
      color: CONFETTI_COLORS[Math.floor(Math.random() * CONFETTI_COLORS.length)],
      life: 1,
    }))

    let raf = 0
    let prev = typeof performance !== 'undefined' ? performance.now() : Date.now()

    const step = (now: number) => {
      const dt = Math.min((now - prev) / 1000, 0.032)
      prev = now
      ctx.clearRect(0, 0, w, h)
      let alive = 0
      for (const piece of pieces) {
        if (piece.life <= 0) continue
        piece.vy += 580 * dt
        piece.vx *= 0.99
        piece.x += piece.vx * dt
        piece.y += piece.vy * dt
        piece.rot += piece.vr * dt
        piece.life -= dt * 0.72
        if (piece.life > 0 && piece.y < h + 20) {
          alive += 1
          ctx.save()
          ctx.globalAlpha = Math.max(0, piece.life)
          ctx.translate(piece.x, piece.y)
          ctx.rotate(piece.rot)
          ctx.fillStyle = piece.color
          ctx.fillRect(-piece.size / 2, -piece.size / 2, piece.size, piece.size)
          ctx.restore()
        }
      }
      if (alive > 0) {
        raf = requestAnimationFrame(step)
      } else {
        ctx.clearRect(0, 0, w, h)
        raf = 0
      }
    }

    raf = requestAnimationFrame(step)
    return () => {
      if (raf !== 0) {
        cancelAnimationFrame(raf)
      }
      ctx.clearRect(0, 0, w, h)
    }
  }, [triggerKey, frameRef])

  return <canvas ref={canvasRef} className="confetti-layer" aria-hidden="true" />
}
