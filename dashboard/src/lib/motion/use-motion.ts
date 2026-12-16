import { useContext } from 'react'
import { MotionGlobalConfig } from 'motion/react'

import { DEFAULT_DASHBOARD_STYLE, type DashboardStyle } from '@/lib/theme/tokens'
import { MotionContext, type MotionRuntime } from './context'
import { buildMotionTransitions, getMotionProfile, scaleDuration } from './profiles'

export function createMotionRuntime(
  style: DashboardStyle,
  speedScale: number,
  enableAnimations: boolean,
  reduced: boolean
): MotionRuntime {
  const profile = getMotionProfile(style)
  const enabled = enableAnimations && !reduced && speedScale > 0
  const transitions = buildMotionTransitions(profile, speedScale, enabled)

  return {
    style,
    enabled,
    reduced,
    speedScale,
    profile,
    transitions,
    staggerDelay: (index: number) => {
      if (!enabled || index <= 0) return 0
      const clamped = Math.min(index, profile.distances.maxStaggerItems)
      return scaleDuration(clamped * profile.distances.stagger, speedScale, enabled)
    },
    duration: (seconds: number) => scaleDuration(seconds, speedScale, enabled),
  }
}

const DEFAULT_MOTION_RUNTIME: MotionRuntime = Object.freeze(
  createMotionRuntime(DEFAULT_DASHBOARD_STYLE, 1, true, false)
)
const SKIPPED_MOTION_RUNTIME: MotionRuntime = Object.freeze(
  createMotionRuntime(DEFAULT_DASHBOARD_STYLE, 1, true, true)
)

/**
 * 读取当前风格与用户偏好对应的统一动效运行时。
 * 在 `<MotionProvider>` 外（如独立组件单测）仅返回静态默认运行时，不挂载额外上下文或全局监听。
 */
export function useMotion(): MotionRuntime {
  return (
    useContext(MotionContext) ??
    (MotionGlobalConfig.skipAnimations === true ? SKIPPED_MOTION_RUNTIME : DEFAULT_MOTION_RUNTIME)
  )
}
