import { useSyncExternalStore } from 'react'

import { getSetting, setSetting } from '@/lib/settings-manager'

export type AnimationSettings = {
  enableAnimations: boolean
  setEnableAnimations: (enable: boolean) => void
}

function subscribe(listener: () => void) {
  window.addEventListener('maibot-settings-change', listener)
  return () => window.removeEventListener('maibot-settings-change', listener)
}

const getEnableAnimations = () => getSetting('enableAnimations')
const setEnableAnimations = (enabled: boolean) => setSetting('enableAnimations', enabled)

export const useAnimation = (): AnimationSettings => {
  const enableAnimations = useSyncExternalStore(subscribe, getEnableAnimations)
  return { enableAnimations, setEnableAnimations }
}
