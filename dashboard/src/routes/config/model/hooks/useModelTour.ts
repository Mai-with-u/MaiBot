/**
 * 模型配置页面 Tour 引导 Hook
 */
import { useCallback, useEffect, useLayoutEffect, useRef } from 'react'
import { useNavigate } from '@tanstack/react-router'

import { useTour } from '@/components/tour'
import {
  MODEL_ASSIGNMENT_TOUR_ID,
  STEP_ROUTE_MAP,
  modelAssignmentTourSteps,
} from '@/components/tour/tours/model-assignment-tour'

interface UseModelTourOptions {
  /** 打开模型编辑对话框回调 */
  onOpenEditDialog?: () => void
  /** 关闭模型编辑对话框回调 */
  onCloseEditDialog?: () => void
  /** 打开提供商编辑对话框回调 */
  onOpenProviderDialog?: () => void
  /** 关闭提供商编辑对话框回调 */
  onCloseProviderDialog?: () => void
  /** 切换到模型厂商设置标签页 */
  onOpenProvidersTab?: () => void
  /** 切换到添加模型标签页 */
  onOpenModelsTab?: () => void
  /** 切换到模型分配标签页 */
  onOpenTasksTab?: () => void
  /** 打开或关闭引导使用的任务编辑抽屉 */
  onOpenTaskEditor?: () => void
  onCloseTaskEditor?: () => void
}

interface UseModelTourReturn {
  /** 开始引导 */
  startTour: () => void
  /** 结束引导并关闭引导控制的抽屉 */
  stopTour: () => void
  /** Tour 是否正在运行 */
  isRunning: boolean
  /** 当前步骤索引 */
  stepIndex: number
}

export function useModelTour(options: UseModelTourOptions = {}): UseModelTourReturn {
  const navigate = useNavigate()
  const { registerTour, startTour: startTourFn, stopTour, state: tourState, goToStep } = useTour()
  const prevTourStepRef = useRef(tourState.stepIndex)
  const taskEditorActiveRef = useRef(false)
  const callbacksRef = useRef(options)
  const stepIndexRef = useRef(tourState.stepIndex)
  const timersRef = useRef<Set<ReturnType<typeof setTimeout>>>(new Set())

  useLayoutEffect(() => {
    callbacksRef.current = options
    stepIndexRef.current = tourState.stepIndex
  })

  const clearTourTimers = useCallback(() => {
    for (const timerId of timersRef.current) {
      clearTimeout(timerId)
    }
    timersRef.current.clear()
  }, [])

  const scheduleStep = useCallback(
    (nextStep: number) => {
      const timerId = setTimeout(() => {
        timersRef.current.delete(timerId)
        goToStep(nextStep)
      }, 300)
      timersRef.current.add(timerId)
    },
    [goToStep]
  )

  useEffect(() => clearTourTimers, [clearTourTimers])

  const didClickTourTarget = useCallback((event: MouseEvent, selector: string) => {
    const target = event.target instanceof Element ? event.target : null
    if (target?.closest(selector)) {
      return true
    }

    const element = document.querySelector(selector)
    if (!element) {
      return false
    }

    const rect = element.getBoundingClientRect()
    return (
      event.clientX >= rect.left &&
      event.clientX <= rect.right &&
      event.clientY >= rect.top &&
      event.clientY <= rect.bottom
    )
  }, [])

  useEffect(() => {
    registerTour(MODEL_ASSIGNMENT_TOUR_ID, modelAssignmentTourSteps)
  }, [registerTour])

  useEffect(() => {
    if (tourState.activeTourId !== MODEL_ASSIGNMENT_TOUR_ID || !tourState.isRunning) {
      return
    }

    const targetRoute = STEP_ROUTE_MAP[tourState.stepIndex]
    if (targetRoute && window.location.pathname !== targetRoute) {
      navigate({ to: targetRoute })
    }
  }, [tourState.stepIndex, tourState.activeTourId, tourState.isRunning, navigate])

  useEffect(() => {
    const callbacks = callbacksRef.current
    const taskEditorActive =
      tourState.activeTourId === MODEL_ASSIGNMENT_TOUR_ID &&
      tourState.isRunning &&
      tourState.stepIndex === 19
    if (taskEditorActive !== taskEditorActiveRef.current) {
      taskEditorActiveRef.current = taskEditorActive
      if (taskEditorActive) callbacks.onOpenTaskEditor?.()
      else callbacks.onCloseTaskEditor?.()
    }

    if (tourState.activeTourId !== MODEL_ASSIGNMENT_TOUR_ID || !tourState.isRunning) {
      return
    }

    const prevStep = prevTourStepRef.current
    const currentStep = tourState.stepIndex

    if (currentStep <= 2) {
      callbacks.onOpenProvidersTab?.()
    }

    if (prevStep >= 3 && prevStep <= 9 && currentStep < 3) {
      callbacks.onCloseProviderDialog?.()
    }

    if (prevStep <= 2 && currentStep >= 3 && currentStep <= 9) {
      callbacks.onOpenProviderDialog?.()
    }

    if (currentStep === 10 || currentStep === 11) {
      callbacks.onCloseProviderDialog?.()
      callbacks.onOpenModelsTab?.()
    }

    if (prevStep >= 12 && prevStep <= 17 && currentStep < 12) {
      callbacks.onCloseEditDialog?.()
    }

    if (prevStep <= 11 && currentStep >= 12 && currentStep <= 17) {
      callbacks.onOpenEditDialog?.()
    }

    if (currentStep === 19) {
      callbacks.onOpenTasksTab?.()
    }

    prevTourStepRef.current = currentStep
  }, [tourState.stepIndex, tourState.activeTourId, tourState.isRunning])

  useEffect(() => {
    if (tourState.activeTourId !== MODEL_ASSIGNMENT_TOUR_ID || !tourState.isRunning) return

    const handleTourClick = (event: MouseEvent) => {
      const currentStep = stepIndexRef.current
      const callbacks = callbacksRef.current

      if (currentStep === 1 && didClickTourTarget(event, '[data-tour="providers-tab-trigger"]')) {
        callbacks.onOpenProvidersTab?.()
        scheduleStep(2)
      } else if (
        currentStep === 2 &&
        didClickTourTarget(event, '[data-tour="add-provider-button"]')
      ) {
        scheduleStep(3)
      } else if (
        currentStep === 9 &&
        didClickTourTarget(event, '[data-tour="provider-cancel-button"]')
      ) {
        callbacks.onCloseProviderDialog?.()
        scheduleStep(10)
      } else if (
        currentStep === 10 &&
        didClickTourTarget(event, '[data-tour="models-tab-trigger"]')
      ) {
        callbacks.onOpenModelsTab?.()
        scheduleStep(11)
      } else if (
        currentStep === 11 &&
        didClickTourTarget(event, '[data-tour="add-model-button"]')
      ) {
        callbacks.onOpenEditDialog?.()
        scheduleStep(12)
      } else if (
        currentStep === 17 &&
        didClickTourTarget(event, '[data-tour="model-cancel-button"]')
      ) {
        callbacks.onCloseEditDialog?.()
        scheduleStep(18)
      } else if (
        currentStep === 18 &&
        didClickTourTarget(event, '[data-tour="tasks-tab-trigger"]')
      ) {
        callbacks.onOpenTasksTab?.()
        scheduleStep(19)
      }
    }

    document.addEventListener('click', handleTourClick, true)
    return () => {
      document.removeEventListener('click', handleTourClick, true)
      clearTourTimers()
    }
  }, [
    tourState.activeTourId,
    tourState.isRunning,
    didClickTourTarget,
    scheduleStep,
    clearTourTimers,
  ])

  const handleStartTour = useCallback(() => {
    callbacksRef.current.onOpenProvidersTab?.()
    startTourFn(MODEL_ASSIGNMENT_TOUR_ID)
  }, [startTourFn])

  const handleStopTour = useCallback(() => {
    clearTourTimers()
    stopTour()
  }, [clearTourTimers, stopTour])

  return {
    startTour: handleStartTour,
    stopTour: handleStopTour,
    isRunning: tourState.isRunning && tourState.activeTourId === MODEL_ASSIGNMENT_TOUR_ID,
    stepIndex: tourState.stepIndex,
  }
}
