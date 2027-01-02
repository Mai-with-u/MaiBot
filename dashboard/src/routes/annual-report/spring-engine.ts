/**
 * 轻量弹簧物理引擎与微交互音效工具。
 *
 * 仅在存在未收敛弹簧时驱动 requestAnimationFrame，收敛后立即停帧，
 * 并在 prefers-reduced-motion 下直接落位，避免空转耗电。
 */

export type SpringUpdateCallback = (value: number, velocity: number) => void

export interface SpringInstance {
  x: number
  v: number
  t: number
  k: number
  d: number
  onUpdate: SpringUpdateCallback | null
}

const activeSprings = new Set<SpringInstance>()
let rafId = 0
let lastTickMs = 0

/** 检测用户系统是否开启了减少动态效果偏好。 */
export function prefersReducedMotion(): boolean {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
    return false
  }
  try {
    return window.matchMedia('(prefers-reduced-motion: reduce)').matches
  } catch {
    return false
  }
}

function stepSpring(spring: SpringInstance, dt: number): boolean {
  const force = -spring.k * (spring.x - spring.t) - spring.d * spring.v
  spring.v += force * dt
  spring.x += spring.v * dt
  return Math.abs(spring.v) > 0.008 || Math.abs(spring.x - spring.t) > 0.008
}

function tickAll(now: number): void {
  const rawDt = (now - lastTickMs) / 1000
  lastTickMs = now
  const dt = Math.min(Math.max(rawDt, 0.001), 0.032)
  const subSteps = 2
  const subDt = dt / subSteps

  for (const spring of Array.from(activeSprings)) {
    let stillActive = true
    for (let i = 0; i < subSteps; i += 1) {
      stillActive = stepSpring(spring, subDt)
    }
    if (!stillActive) {
      spring.x = spring.t
      spring.v = 0
      activeSprings.delete(spring)
    }
    spring.onUpdate?.(spring.x, spring.v)
  }

  if (activeSprings.size > 0) {
    rafId = requestAnimationFrame(tickAll)
  } else {
    rafId = 0
  }
}

function ensureTick(): void {
  if (rafId !== 0 || typeof requestAnimationFrame !== 'function') {
    return
  }
  lastTickMs = typeof performance !== 'undefined' ? performance.now() : Date.now()
  rafId = requestAnimationFrame(tickAll)
}

/** 创建一个欠阻尼/临界阻尼弹簧实例。 */
export function createSpring(
  initialValue: number,
  stiffness = 240,
  damping = 22,
  onUpdate: SpringUpdateCallback | null = null
): SpringInstance {
  return {
    x: initialValue,
    v: 0,
    t: initialValue,
    k: stiffness,
    d: damping,
    onUpdate,
  }
}

/** 设置弹簧目标值；若需立即归位或开启减少动态效果则直接落位。 */
export function setSpringTarget(
  spring: SpringInstance,
  target: number,
  immediate = false
): void {
  spring.t = target
  if (immediate || prefersReducedMotion() || typeof requestAnimationFrame !== 'function') {
    spring.x = target
    spring.v = 0
    activeSprings.delete(spring)
    spring.onUpdate?.(spring.x, spring.v)
    return
  }
  activeSprings.add(spring)
  ensureTick()
}

/** 停止并注销弹簧实例，防止组件卸载后继续驱动 DOM。 */
export function stopSpring(spring: SpringInstance): void {
  activeSprings.delete(spring)
  spring.onUpdate = null
  if (activeSprings.size === 0 && rafId !== 0 && typeof cancelAnimationFrame === 'function') {
    cancelAnimationFrame(rafId)
    rafId = 0
  }
}

let sharedAudioCtx: AudioContext | null = null

/** 播放可选的轻触合成提示音（默认关闭，仅用户显式开启后发声）。 */
export function playMicroTick(enabled: boolean, freq = 620, durationSec = 0.045): void {
  if (!enabled || typeof window === 'undefined') {
    return
  }
  try {
    const AudioCtx =
      window.AudioContext ||
      (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext
    if (!AudioCtx) {
      return
    }
    if (!sharedAudioCtx) {
      sharedAudioCtx = new AudioCtx()
    }
    if (sharedAudioCtx.state === 'suspended') {
      void sharedAudioCtx.resume()
    }
    const osc = sharedAudioCtx.createOscillator()
    const gain = sharedAudioCtx.createGain()
    osc.type = 'triangle'
    osc.frequency.setValueAtTime(freq, sharedAudioCtx.currentTime)
    gain.gain.setValueAtTime(0.035, sharedAudioCtx.currentTime)
    gain.gain.exponentialRampToValueAtTime(0.0008, sharedAudioCtx.currentTime + durationSec)
    osc.connect(gain)
    gain.connect(sharedAudioCtx.destination)
    osc.start()
    osc.stop(sharedAudioCtx.currentTime + durationSec)
  } catch {
    // 部分浏览器限制自动播放音频时静默忽略
  }
}
