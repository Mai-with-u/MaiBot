import { useEffect, useMemo, useRef, useState } from 'react'
import { RefreshCw } from 'lucide-react'

import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { ScrollArea } from '@/components/ui/scroll-area'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { toast } from '@/hooks/use-toast'
import type { ModelListItem } from '@/lib/config-api'

import type { ModelInfo } from '../types'

type BatchAddModelItem = {
  model_identifier: string
  name: string
  model_type: ModelInfo['model_type']
}

const MODEL_TYPE_OPTIONS: Array<{ value: ModelInfo['model_type']; label: string }> = [
  { value: 'llm', label: 'LLM' },
  { value: 'embedding', label: '嵌入' },
  { value: 'image_embedding', label: '多模态嵌入' },
  { value: 'asr', label: '语音识别' },
  { value: 'tts', label: '语音合成' },
]

interface BatchAddModelsDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  providerName: string
  existingModels: ModelInfo[]
  availableModels: ModelListItem[]
  loading: boolean
  error: string | null
  onRefresh: () => void
  onConfirm: (items: BatchAddModelItem[]) => Promise<{ added: number; skipped: number }>
}

export function BatchAddModelsDialog({
  open,
  onOpenChange,
  providerName,
  existingModels,
  availableModels,
  loading,
  error,
  onRefresh,
  onConfirm,
}: BatchAddModelsDialogProps) {
  const [query, setQuery] = useState('')
  const [selected, setSelected] = useState<Set<string>>(() => new Set())
  const [modelType, setModelType] = useState<ModelInfo['model_type']>('llm')
  const [submitting, setSubmitting] = useState(false)
  const [submitError, setSubmitError] = useState<string | null>(null)
  const [successMessage, setSuccessMessage] = useState<string | null>(null)
  const submittingRef = useRef(false)

  useEffect(() => {
    if (open) return
    setQuery('')
    setSelected(new Set())
    setModelType('llm')
    setSubmitting(false)
    setSubmitError(null)
    setSuccessMessage(null)
    submittingRef.current = false
  }, [open])

  const existingIds = useMemo(() => {
    const ids = new Set<string>()
    for (const model of existingModels) {
      if (model.api_provider === providerName) ids.add(model.model_identifier)
    }
    return ids
  }, [existingModels, providerName])

  const filteredModels = useMemo(() => {
    const keyword = query.trim().toLowerCase()
    if (!keyword) return availableModels
    return availableModels.filter(
      (model) =>
        model.id.toLowerCase().includes(keyword) || model.name.toLowerCase().includes(keyword)
    )
  }, [availableModels, query])

  const existingCount = availableModels.filter((model) => existingIds.has(model.id)).length
  const selectableFiltered = filteredModels.filter((model) => !existingIds.has(model.id))

  const toggleSelected = (modelId: string, checked: boolean) => {
    if (existingIds.has(modelId) || submittingRef.current) return
    setSelected((current) => {
      const next = new Set(current)
      if (checked) next.add(modelId)
      else next.delete(modelId)
      return next
    })
  }

  const selectFiltered = () => {
    if (submittingRef.current) return
    setSelected((current) => {
      const next = new Set(current)
      for (const model of selectableFiltered) next.add(model.id)
      return next
    })
  }

  const clearSelected = () => {
    if (submittingRef.current) return
    setSelected(new Set())
  }

  const handleConfirm = async () => {
    if (submittingRef.current || selected.size === 0) return
    const items = availableModels
      .filter((model) => selected.has(model.id) && !existingIds.has(model.id))
      .map((model) => ({
        model_identifier: model.id,
        name: model.name.trim() || model.id,
        model_type: modelType,
      }))
    if (items.length === 0) return

    submittingRef.current = true
    setSubmitting(true)
    setSubmitError(null)
    setSuccessMessage(null)
    try {
      const result = await onConfirm(items)
      const message = `新增 ${result.added} 个，跳过已存在 ${result.skipped} 个`
      setSuccessMessage(message)
      toast({ title: message })
      onOpenChange(false)
    } catch (caught) {
      const message = caught instanceof Error && caught.message ? caught.message : '批量添加失败'
      setSubmitError(message)
    } finally {
      submittingRef.current = false
      setSubmitting(false)
    }
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="flex max-h-[85vh] max-w-lg flex-col gap-4">
        <DialogHeader>
          <DialogTitle>批量添加模型</DialogTitle>
          <DialogDescription>
            从 {providerName} 获取模型列表，勾选后一次性添加。已在该厂商下配置的模型不会重复添加。
          </DialogDescription>
        </DialogHeader>

        <div className="flex flex-wrap items-center gap-2">
          <Input
            aria-label="搜索模型"
            placeholder="搜索 ID 或名称"
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            controlSize="sm"
            className="min-w-[12rem] flex-1"
            disabled={submitting}
          />
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={onRefresh}
            disabled={loading || submitting}
          >
            <RefreshCw className={loading ? 'animate-spin' : undefined} aria-hidden="true" />
            刷新
          </Button>
          <Select
            value={modelType}
            onValueChange={(value) => setModelType(value as ModelInfo['model_type'])}
            disabled={submitting}
          >
            <SelectTrigger aria-label="默认模型类型" className="w-36" controlSize="sm">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {MODEL_TYPE_OPTIONS.map((option) => (
                <SelectItem key={option.value} value={option.value}>
                  {option.label}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </div>

        <div className="flex flex-wrap items-center justify-between gap-2">
          <p className="text-muted-foreground text-xs">
            共 {availableModels.length} 个模型，其中 {existingCount} 个已存在
          </p>
          <div className="flex gap-2">
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={selectFiltered}
              disabled={submitting || selectableFiltered.length === 0}
            >
              全选当前筛选 ({selectableFiltered.length})
            </Button>
            <Button
              type="button"
              variant="ghost"
              size="sm"
              onClick={clearSelected}
              disabled={submitting || selected.size === 0}
            >
              取消全选
            </Button>
          </div>
        </div>

        <ScrollArea className="h-72 rounded-md border">
          {loading && availableModels.length === 0 ? (
            <p className="text-muted-foreground px-3 py-6 text-center text-sm">正在获取模型列表</p>
          ) : filteredModels.length === 0 ? (
            <p className="text-muted-foreground px-3 py-6 text-center text-sm">
              {error ? error : '没有匹配的模型'}
            </p>
          ) : (
            <div className="flex flex-col">
              {filteredModels.map((model) => {
                const exists = existingIds.has(model.id)
                return (
                  <div
                    key={model.id}
                    className="flex items-center gap-3 border-b px-3 py-2 last:border-b-0"
                  >
                    <Checkbox
                      aria-label={model.id}
                      checked={!exists && selected.has(model.id)}
                      disabled={exists || submitting}
                      onCheckedChange={(checked) => toggleSelected(model.id, checked === true)}
                    />
                    <div className="min-w-0 flex-1">
                      <div className="truncate text-sm">{model.id}</div>
                      {model.name && model.name !== model.id && (
                        <div className="text-muted-foreground truncate text-xs">{model.name}</div>
                      )}
                    </div>
                    {exists && <Badge variant="secondary">已存在</Badge>}
                  </div>
                )
              })}
            </div>
          )}
        </ScrollArea>

        {error && availableModels.length > 0 && (
          <p role="alert" className="text-destructive text-sm">
            {error}
          </p>
        )}
        {submitError && (
          <p role="alert" className="text-destructive text-sm">
            {submitError}
          </p>
        )}
        {successMessage && <p className="text-sm">{successMessage}</p>}

        <DialogFooter className="flex-row items-center justify-between gap-2 sm:justify-between">
          <span className="text-muted-foreground text-sm">已选 {selected.size} 个</span>
          <div className="flex gap-2">
            <Button
              type="button"
              variant="outline"
              onClick={() => onOpenChange(false)}
              disabled={submitting}
            >
              取消
            </Button>
            <Button
              type="button"
              onClick={() => void handleConfirm()}
              disabled={submitting || selected.size === 0}
              aria-busy={submitting}
            >
              添加所选
            </Button>
          </div>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
