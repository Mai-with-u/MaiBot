/**
 * usePendingOperation —— 「submit 待定 → 对话框确认 → 执行」同构流程的通用缓冲。
 *
 * 取代散落各页的 `pendingXxxRef + dialogOpen` 双 state：
 * 预览/校验完成后 submit(operation) 暂存待定操作并进入等待态（驱动确认对话框），
 * confirm() 执行注入的 onConfirm（执行成功后清空待定、关闭对话框），cancel() 放弃。
 *
 * 仅负责待定操作的生命周期；预览数据、执行结果等业务态仍由调用方（领域 hook）持有。
 */
import { useCallback, useRef, useState } from 'react'

export interface UsePendingOperationOptions<T> {
  /** 确认时执行的操作；自行处理成功/失败提示。抛错则保留待定态（对话框不关闭）。 */
  onConfirm: (operation: T) => void | Promise<void>
}

export interface UsePendingOperationResult<T> {
  /** 当前待定操作，无则为 null */
  pending: T | null
  /** 是否处于等待确认态（pending 非空），驱动确认对话框开关 */
  isWaiting: boolean
  /** onConfirm 是否执行中 */
  isConfirming: boolean
  /** 暂存一个待定操作并进入等待态 */
  submit: (operation: T) => void
  /**
   * 确认执行；成功后清空待定，失败保留待定态。
   * 可选传入 transform，把确认对话框内补充的信息合并进待定操作后再执行（不改动原始待定值）。
   */
  confirm: (transform?: (operation: T) => T) => Promise<void>
  /** 放弃待定操作 */
  cancel: () => void
}

export function usePendingOperation<T>(
  options: UsePendingOperationOptions<T>
): UsePendingOperationResult<T> {
  const { onConfirm } = options
  const [pending, setPending] = useState<T | null>(null)
  const [isConfirming, setIsConfirming] = useState(false)
  const confirmingRef = useRef(false)
  const pendingRef = useRef<T | null>(null)
  const pendingTokenRef = useRef(0)

  const submit = useCallback((operation: T) => {
    pendingTokenRef.current += 1
    pendingRef.current = operation
    setPending(operation)
  }, [])

  const cancel = useCallback(() => {
    pendingTokenRef.current += 1
    pendingRef.current = null
    setPending(null)
  }, [])

  const confirm = useCallback(
    async (transform?: (operation: T) => T) => {
      const target = pendingRef.current
      if (confirmingRef.current || target === null) {
        return
      }
      const token = pendingTokenRef.current
      confirmingRef.current = true
      setIsConfirming(true)
      try {
        await onConfirm(transform ? transform(target) : target)
        // 执行成功且待定目标未切换才清空待定、关闭对话框；失败或已切换目标则保留
        if (pendingTokenRef.current === token && Object.is(pendingRef.current, target)) {
          pendingRef.current = null
          setPending((current) => (Object.is(current, target) ? null : current))
        }
      } finally {
        confirmingRef.current = false
        setIsConfirming(false)
      }
    },
    [onConfirm]
  )

  return {
    pending,
    isWaiting: pending !== null,
    isConfirming,
    submit,
    confirm,
    cancel,
  }
}
