import { useCallback, useEffect, useRef, useState } from 'react'

import { useToast } from '@/hooks/use-toast'
import {
  cancelDataExportJob,
  createDataExportJob,
  createDataImportJob,
  deleteDataExport,
  downloadDataExport,
  getDataExportHistory,
  getDataTransferJob,
  type DataExportOptions,
  type DataImportOptions,
  type DataTransferJob,
} from '@/lib/data-transfer-api'
import { ApiError } from '@/lib/http'

export interface DataTransferViewModel {
  exportOptions: DataExportOptions
  setExportOption: (key: keyof DataExportOptions, checked: boolean) => void
  exportJob: DataTransferJob | null
  exportCreating: boolean
  exportCancelling: boolean
  exportHistory: DataTransferJob[]
  historyError: string | null
  historyLoading: boolean
  importFile: File | null
  setImportFile: (file: File | null) => void
  importOptions: DataImportOptions
  setImportOption: (key: keyof DataImportOptions, checked: boolean) => void
  importJob: DataTransferJob | null
  importUploading: boolean
  importUploadProgress: number
  createExport: () => void | Promise<void>
  cancelExport: () => void | Promise<void>
  refreshHistory: () => void | Promise<void>
  downloadExport: (job: DataTransferJob) => void | Promise<void>
  deleteExport: (job: DataTransferJob) => void | Promise<void>
  createImport: () => void | Promise<void>
  reportFileError: (message: string) => void
}

const POLL_INTERVAL_MS = 1200
const MAX_POLL_RETRIES = 5
const MAX_POLL_BACKOFF_MS = 10_000

function isPermanentPollingError(error: unknown): boolean {
  return (
    error instanceof ApiError &&
    (error.status === 404 || error.status === 401 || error.status === 403)
  )
}

function getPollingErrorMessage(error: unknown): string {
  return error instanceof Error && error.message.trim()
    ? error.message
    : '无法读取数据迁移任务状态'
}

export function isTransferJobRunning(
  job: DataTransferJob | null
): job is DataTransferJob & { status: 'pending' | 'running' } {
  return job?.status === 'pending' || job?.status === 'running'
}

/** 每个任务只保留一个请求，换任务或离开页面后旧请求不再写回状态。 */
function useTransferJobPolling(
  job: DataTransferJob | null,
  onUpdate: (job: DataTransferJob) => void,
  onError: (message: string) => void,
  onTerminalFailure: (jobId: string, message: string) => void
) {
  const jobId = job?.job_id
  const running = isTransferJobRunning(job)
  useEffect(() => {
    if (!jobId || !running) return
    let cancelled = false
    let timerId: number
    let consecutiveFailures = 0
    let lastToastMessage: string | null = null

    const poll = async () => {
      let continuePolling = true
      let nextDelay = POLL_INTERVAL_MS
      try {
        const latest = await getDataTransferJob(jobId)
        if (cancelled) return
        consecutiveFailures = 0
        lastToastMessage = null
        onUpdate(latest)
        continuePolling = isTransferJobRunning(latest)
      } catch (error) {
        if (cancelled) return
        const message = getPollingErrorMessage(error)
        if (message !== lastToastMessage) {
          lastToastMessage = message
          onError(message)
        }
        consecutiveFailures += 1
        if (isPermanentPollingError(error) || consecutiveFailures >= MAX_POLL_RETRIES) {
          continuePolling = false
          onTerminalFailure(jobId, message)
        } else {
          nextDelay = Math.min(MAX_POLL_BACKOFF_MS, POLL_INTERVAL_MS * 2 ** consecutiveFailures)
        }
      }
      if (!cancelled && continuePolling) {
        timerId = window.setTimeout(() => void poll(), nextDelay)
      }
    }
    timerId = window.setTimeout(() => void poll(), POLL_INTERVAL_MS)
    return () => {
      cancelled = true
      window.clearTimeout(timerId)
    }
  }, [jobId, running, onUpdate, onError, onTerminalFailure])
}

export function useDataTransfer(): DataTransferViewModel {
  const { toast } = useToast()
  const mounted = useRef(false)
  const historyRequest = useRef(0)
  const [exportOptions, setExportOptions] = useState<DataExportOptions>({
    include_plugins: false,
    include_logs: false,
  })
  const [exportJob, setExportJob] = useState<DataTransferJob | null>(null)
  const [exportCreating, setExportCreating] = useState(false)
  const [exportCancelling, setExportCancelling] = useState(false)
  const [exportHistory, setExportHistory] = useState<DataTransferJob[]>([])
  const [historyError, setHistoryError] = useState<string | null>(null)
  const [historyLoading, setHistoryLoading] = useState(false)
  const [importFile, setImportFile] = useState<File | null>(null)
  const [importOptions, setImportOptions] = useState<DataImportOptions>({
    import_config: true,
    import_data: true,
    import_plugins: false,
    import_logs: false,
  })
  const [importJob, setImportJob] = useState<DataTransferJob | null>(null)
  const [importUploading, setImportUploading] = useState(false)
  const [importUploadProgress, setImportUploadProgress] = useState(0)

  useEffect(() => {
    mounted.current = true
    return () => {
      mounted.current = false
    }
  }, [])

  const refreshHistory = useCallback(async () => {
    const request = ++historyRequest.current
    setHistoryLoading(true)
    try {
      const history = await getDataExportHistory()
      if (!mounted.current || request !== historyRequest.current) return
      setExportHistory(history)
      setHistoryError(null)
    } catch (error) {
      if (!mounted.current || request !== historyRequest.current) return
      setHistoryError(error instanceof Error ? error.message : '获取导出历史失败')
    } finally {
      if (mounted.current && request === historyRequest.current) setHistoryLoading(false)
    }
  }, [])

  useEffect(() => {
    void refreshHistory()
  }, [refreshHistory])

  const reportJobFailure = useCallback(
    (job: DataTransferJob) => {
      if (job.status === 'failed')
        toast({
          title: job.kind === 'export' ? '导出失败' : '导入失败',
          description: job.error || job.message,
          variant: 'destructive',
        })
    },
    [toast]
  )
  const updateExportJob = useCallback(
    (job: DataTransferJob) => {
      setExportJob(job)
      if (!isTransferJobRunning(job)) {
        setExportCancelling(false)
        void refreshHistory()
      }
      if (job.status === 'cancelled') toast({ title: job.message })
      reportJobFailure(job)
    },
    [refreshHistory, reportJobFailure, toast]
  )
  const updateImportJob = useCallback(
    (job: DataTransferJob) => {
      setImportJob(job)
      reportJobFailure(job)
    },
    [reportJobFailure]
  )
  const failExportJob = useCallback((jobId: string, errorMessage: string) => {
    setExportCancelling(false)
    setExportJob((current) => {
      if (!current || current.job_id !== jobId || !isTransferJobRunning(current)) {
        return current
      }
      return {
        ...current,
        status: 'failed',
        error: errorMessage,
      }
    })
  }, [])
  const failImportJob = useCallback((jobId: string, errorMessage: string) => {
    setImportJob((current) => {
      if (!current || current.job_id !== jobId || !isTransferJobRunning(current)) {
        return current
      }
      return {
        ...current,
        status: 'failed',
        error: errorMessage,
      }
    })
  }, [])
  const reportPollingError = useCallback(
    (message: string) => {
      toast({
        title: '任务进度刷新失败',
        description: message,
        variant: 'destructive',
      })
    },
    [toast]
  )
  useTransferJobPolling(exportJob, updateExportJob, reportPollingError, failExportJob)
  useTransferJobPolling(importJob, updateImportJob, reportPollingError, failImportJob)

  const createExport = async () => {
    if (exportCreating || isTransferJobRunning(exportJob)) return
    setExportCreating(true)
    try {
      const job = await createDataExportJob(exportOptions)
      if (!mounted.current) return
      setExportJob(job)
      if (!isTransferJobRunning(job)) {
        void refreshHistory()
      }
      toast({ title: '已开始导出 MaiBot 数据' })
    } catch (error) {
      if (mounted.current)
        toast({
          title: '创建导出任务失败',
          description: error instanceof Error ? error.message : '无法创建导出任务',
          variant: 'destructive',
        })
    } finally {
      if (mounted.current) setExportCreating(false)
    }
  }

  const cancelExport = async () => {
    if (!isTransferJobRunning(exportJob) || exportCancelling) return
    // 取消请求只登记意图，继续轮询直到宿主完成清理并尝试恢复 Bot。
    setExportCancelling(true)
    try {
      await cancelDataExportJob(exportJob.job_id)
    } catch (error) {
      if (!mounted.current) return
      setExportCancelling(false)
      toast({
        title: '取消导出失败',
        description: error instanceof Error ? error.message : '无法取消当前导出任务',
        variant: 'destructive',
      })
    }
  }

  const downloadExport = async (job: DataTransferJob) => {
    try {
      await downloadDataExport(job)
      // 下载会延长服务端保留时间，刷新后展示新的到期时间。
      if (mounted.current) await refreshHistory()
    } catch (error) {
      if (mounted.current)
        toast({
          title: '下载失败',
          description: error instanceof Error ? error.message : '无法下载导出文件',
          variant: 'destructive',
        })
    }
  }

  const deleteExport = async (job: DataTransferJob) => {
    try {
      await deleteDataExport(job.job_id)
      if (!mounted.current) return
      setExportJob((current) => (current?.job_id === job.job_id ? null : current))
      await refreshHistory()
      if (mounted.current) toast({ title: '已删除导出记录和压缩包' })
    } catch (error) {
      if (mounted.current)
        toast({
          title: '删除失败',
          description: error instanceof Error ? error.message : '无法删除',
          variant: 'destructive',
        })
    }
  }

  const createImport = async () => {
    if (importUploading || isTransferJobRunning(importJob)) return
    if (!importFile) {
      toast({ title: '请选择要导入的压缩包', variant: 'destructive' })
      return
    }
    if (!Object.values(importOptions).some(Boolean)) {
      toast({ title: '请至少选择一个导入范围', variant: 'destructive' })
      return
    }
    setImportJob(null)
    setImportUploading(true)
    setImportUploadProgress(0)
    try {
      const job = await createDataImportJob(importFile, importOptions, (progress) => {
        if (mounted.current) setImportUploadProgress(progress)
      })
      if (!mounted.current) return
      updateImportJob(job)
      if (isTransferJobRunning(job)) toast({ title: '已开始导入 MaiBot 数据' })
    } catch (error) {
      if (mounted.current)
        toast({
          title: '创建导入任务失败',
          description: error instanceof Error ? error.message : '无法上传或导入数据包',
          variant: 'destructive',
        })
    } finally {
      if (mounted.current) setImportUploading(false)
    }
  }

  return {
    exportOptions,
    setExportOption: (key, checked) =>
      setExportOptions((current) => ({ ...current, [key]: checked })),
    exportJob,
    exportCreating,
    exportCancelling,
    exportHistory,
    historyError,
    historyLoading,
    importFile,
    setImportFile,
    importOptions,
    setImportOption: (key, checked) =>
      setImportOptions((current) => ({ ...current, [key]: checked })),
    importJob,
    importUploading,
    importUploadProgress,
    createExport,
    cancelExport,
    refreshHistory,
    downloadExport,
    deleteExport,
    createImport,
    reportFileError: (message) =>
      toast({ title: '无法选择数据包', description: message, variant: 'destructive' }),
  }
}
