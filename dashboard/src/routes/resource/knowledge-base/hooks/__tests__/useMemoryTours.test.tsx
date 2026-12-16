import type { ReactNode } from 'react'

import { cleanup, renderHook } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { TourContext } from '@/components/tour/tour-context'
import {
  MEMORY_CONSOLE_OVERVIEW_TOUR_ID,
  MEMORY_CORRECTION_GUIDE_TOUR_ID,
  MEMORY_DELETE_GUIDE_TOUR_ID,
  MEMORY_IMPORT_GUIDE_TOUR_ID,
  MEMORY_TOUR_DEFINITIONS,
  MEMORY_TUNING_GUIDE_TOUR_ID,
} from '@/components/tour/tours/memory-console-tours'
import type { TourContextType, TourState } from '@/components/tour/types'

import { useMemoryTours } from '../useMemoryTours'

function makeContextFunctions() {
  return {
    registerTour: vi.fn(),
    unregisterTour: vi.fn(),
    startTour: vi.fn(),
    stopTour: vi.fn(),
    goToStep: vi.fn(),
    nextStep: vi.fn(),
    prevStep: vi.fn(),
    getCurrentSteps: vi.fn(() => []),
    handleJoyrideCallback: vi.fn(),
    isTourCompleted: vi.fn(() => false),
    markTourCompleted: vi.fn(),
    resetTourCompleted: vi.fn(),
  }
}

function setup(initialState: TourState) {
  const contextFunctions = makeContextFunctions()
  const switchMemoryTab = vi.fn()
  const setInspectionMode = vi.fn()
  const closeTransientUi = vi.fn()
  let state = initialState

  const wrapper = ({ children }: { children: ReactNode }) => {
    const value: TourContextType = {
      ...contextFunctions,
      state,
      tours: new Map(),
    }
    return <TourContext.Provider value={value}>{children}</TourContext.Provider>
  }

  const view = renderHook(
    () =>
      useMemoryTours({
        switchMemoryTab,
        setInspectionMode,
        closeTransientUi,
      }),
    { wrapper }
  )

  return {
    ...view,
    contextFunctions,
    switchMemoryTab,
    setInspectionMode,
    closeTransientUi,
    setState(nextState: Partial<TourState>) {
      state = { ...state, ...nextState }
      view.rerender()
    },
  }
}

const idleState: TourState = { activeTourId: null, stepIndex: 0, isRunning: false }

afterEach(() => {
  cleanup()
})

describe('useMemoryTours', () => {
  it('挂载时注册全部记忆引导，并在卸载时注销', () => {
    const view = setup(idleState)

    for (const [tourId, steps] of MEMORY_TOUR_DEFINITIONS) {
      expect(view.contextFunctions.registerTour).toHaveBeenCalledWith(tourId, steps)
    }

    view.unmount()
    for (const [tourId] of MEMORY_TOUR_DEFINITIONS) {
      expect(view.contextFunctions.unregisterTour).toHaveBeenCalledWith(tourId)
    }
  })

  it('启动概览前关闭临时界面并切到记忆查询', () => {
    const view = setup(idleState)

    view.result.current.startOverviewTour()

    expect(view.closeTransientUi).toHaveBeenCalledOnce()
    expect(view.switchMemoryTab).toHaveBeenCalledWith('records')
    expect(view.contextFunctions.startTour).toHaveBeenCalledWith(MEMORY_CONSOLE_OVERVIEW_TOUR_ID)
  })

  it('四个专项入口切换到正确面板后启动对应引导', () => {
    const view = setup(idleState)

    view.result.current.startImportTour()
    expect(view.switchMemoryTab).toHaveBeenLastCalledWith('import')
    expect(view.contextFunctions.startTour).toHaveBeenLastCalledWith(MEMORY_IMPORT_GUIDE_TOUR_ID)

    view.result.current.startCorrectionTour()
    expect(view.setInspectionMode).toHaveBeenLastCalledWith('correction')
    expect(view.switchMemoryTab).toHaveBeenLastCalledWith('inspection')
    expect(view.contextFunctions.startTour).toHaveBeenLastCalledWith(
      MEMORY_CORRECTION_GUIDE_TOUR_ID
    )

    view.result.current.startDeleteTour()
    expect(view.switchMemoryTab).toHaveBeenLastCalledWith('delete')
    expect(view.contextFunctions.startTour).toHaveBeenLastCalledWith(MEMORY_DELETE_GUIDE_TOUR_ID)

    view.result.current.startTuningTour()
    expect(view.setInspectionMode).toHaveBeenLastCalledWith('tuning')
    expect(view.switchMemoryTab).toHaveBeenLastCalledWith('inspection')
    expect(view.contextFunctions.startTour).toHaveBeenLastCalledWith(MEMORY_TUNING_GUIDE_TOUR_ID)
  })

  it('概览步骤推进时切换一级标签和检修模式', () => {
    const view = setup({
      activeTourId: MEMORY_CONSOLE_OVERVIEW_TOUR_ID,
      stepIndex: 3,
      isRunning: true,
    })

    expect(view.switchMemoryTab).toHaveBeenCalledWith('graph')

    view.setState({ stepIndex: 9 })
    expect(view.setInspectionMode).toHaveBeenCalledWith('correction')
    expect(view.switchMemoryTab).toHaveBeenLastCalledWith('inspection')

    view.setState({ stepIndex: 11 })
    expect(view.switchMemoryTab).toHaveBeenLastCalledWith('inspection')
    expect(view.setInspectionMode).toHaveBeenLastCalledWith('feedback')
  })

  it('专项引导推进时不自动改变业务页面状态', () => {
    const view = setup({
      activeTourId: MEMORY_IMPORT_GUIDE_TOUR_ID,
      stepIndex: 0,
      isRunning: true,
    })
    view.switchMemoryTab.mockClear()
    view.setInspectionMode.mockClear()

    view.setState({ stepIndex: 4 })

    expect(view.switchMemoryTab).not.toHaveBeenCalled()
    expect(view.setInspectionMode).not.toHaveBeenCalled()
  })
})
