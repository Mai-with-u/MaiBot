import { useCallback, useEffect } from 'react'

import { useTour } from '@/components/tour'
import {
  MEMORY_CONSOLE_OVERVIEW_TOUR_ID,
  MEMORY_CORRECTION_GUIDE_TOUR_ID,
  MEMORY_DELETE_GUIDE_TOUR_ID,
  MEMORY_IMPORT_GUIDE_TOUR_ID,
  MEMORY_TOUR_DEFINITIONS,
  MEMORY_TUNING_GUIDE_TOUR_ID,
} from '@/components/tour/tours/memory-console-tours'

type MemoryTourTab =
  | 'records'
  | 'graph'
  | 'timeline'
  | 'import'
  | 'profiles'
  | 'inspection'
  | 'delete'

type MemoryInspectionMode = 'maintenance' | 'correction' | 'tuning' | 'episodes' | 'feedback'

interface UseMemoryToursOptions {
  switchMemoryTab: (tab: MemoryTourTab) => void
  setInspectionMode: (mode: MemoryInspectionMode) => void
  closeTransientUi: () => void
}

interface MemoryOverviewStepView {
  tab: MemoryTourTab
  inspectionMode?: MemoryInspectionMode
}

const OVERVIEW_STEP_VIEW_MAP: Partial<Record<number, MemoryOverviewStepView>> = {
  2: { tab: 'records' },
  3: { tab: 'graph' },
  4: { tab: 'timeline' },
  5: { tab: 'import' },
  6: { tab: 'inspection', inspectionMode: 'episodes' },
  7: { tab: 'profiles' },
  8: { tab: 'inspection', inspectionMode: 'correction' },
  9: { tab: 'inspection', inspectionMode: 'correction' },
  10: { tab: 'delete' },
  11: { tab: 'inspection', inspectionMode: 'feedback' },
}

export function useMemoryTours({
  switchMemoryTab,
  setInspectionMode,
  closeTransientUi,
}: UseMemoryToursOptions) {
  const { registerTour, startTour, state, unregisterTour } = useTour()

  useEffect(() => {
    for (const [tourId, steps] of MEMORY_TOUR_DEFINITIONS) {
      registerTour(tourId, steps)
    }

    return () => {
      for (const [tourId] of MEMORY_TOUR_DEFINITIONS) {
        unregisterTour(tourId)
      }
    }
  }, [registerTour, unregisterTour])

  useEffect(() => {
    if (!state.isRunning || state.activeTourId !== MEMORY_CONSOLE_OVERVIEW_TOUR_ID) {
      return
    }

    const targetView = OVERVIEW_STEP_VIEW_MAP[state.stepIndex]
    if (!targetView) {
      return
    }

    if (targetView.inspectionMode) {
      setInspectionMode(targetView.inspectionMode)
    }
    switchMemoryTab(targetView.tab)
  }, [setInspectionMode, state.activeTourId, state.isRunning, state.stepIndex, switchMemoryTab])

  const prepareTour = useCallback(
    (tab: MemoryTourTab, inspectionMode?: MemoryInspectionMode) => {
      closeTransientUi()
      if (inspectionMode) {
        setInspectionMode(inspectionMode)
      }
      switchMemoryTab(tab)
    },
    [closeTransientUi, setInspectionMode, switchMemoryTab]
  )

  const startOverviewTour = useCallback(() => {
    prepareTour('records')
    startTour(MEMORY_CONSOLE_OVERVIEW_TOUR_ID)
  }, [prepareTour, startTour])

  const startImportTour = useCallback(() => {
    prepareTour('import')
    startTour(MEMORY_IMPORT_GUIDE_TOUR_ID)
  }, [prepareTour, startTour])

  const startCorrectionTour = useCallback(() => {
    prepareTour('inspection', 'correction')
    startTour(MEMORY_CORRECTION_GUIDE_TOUR_ID)
  }, [prepareTour, startTour])

  const startDeleteTour = useCallback(() => {
    prepareTour('delete')
    startTour(MEMORY_DELETE_GUIDE_TOUR_ID)
  }, [prepareTour, startTour])

  const startTuningTour = useCallback(() => {
    prepareTour('inspection', 'tuning')
    startTour(MEMORY_TUNING_GUIDE_TOUR_ID)
  }, [prepareTour, startTour])

  return {
    startOverviewTour,
    startImportTour,
    startCorrectionTour,
    startDeleteTour,
    startTuningTour,
  }
}
