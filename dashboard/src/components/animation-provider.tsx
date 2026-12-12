import { useEffect, useMemo, useSyncExternalStore } from 'react'
import type { ReactNode } from 'react'
import { AnimationContext } from '@/lib/animation-context'
import { getSetting, setSetting } from '@/lib/settings-manager'

function subscribe(listener: () => void) {
  window.addEventListener('maibot-settings-change', listener)
  return () => window.removeEventListener('maibot-settings-change', listener)
}

const getEnableAnimations = () => getSetting('enableAnimations')
const setEnableAnimations = (enabled: boolean) => setSetting('enableAnimations', enabled)

export function AnimationProvider({ children }: { children: ReactNode }) {
  const enableAnimations = useSyncExternalStore(subscribe, getEnableAnimations)

  useEffect(() => {
    document.documentElement.classList.toggle('no-animations', !enableAnimations)
  }, [enableAnimations])

  const value = useMemo(() => ({ enableAnimations, setEnableAnimations }), [enableAnimations])

  return <AnimationContext value={value}>{children}</AnimationContext>
}
