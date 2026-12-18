'use client'

import { useState, useEffect, useCallback, useMemo, useRef } from 'react'
import { AlertCircle, Check } from 'lucide-react'
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { Textarea } from '@/components/ui/textarea'
import { cn } from '@/lib/utils'
import { NestedKeyValueEditor } from './nested-key-value-editor'

interface KeyValueEditorProps {
  value: Record<string, unknown>
  onChange: (value: Record<string, unknown>) => void
  onValidationChange?: (error: string | null) => void
  className?: string
  placeholder?: string
}

// 验证 JSON 字符串
function validateJson(jsonStr: string): {
  valid: boolean
  error?: string
  parsed?: Record<string, unknown>
} {
  if (!jsonStr.trim()) {
    return { valid: true, parsed: {} }
  }
  try {
    const parsed = JSON.parse(jsonStr)
    if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) {
      return { valid: false, error: '必须是一个 JSON 对象 {}' }
    }
    // 支持任意 JSON 值类型（包括嵌套对象和数组）
    return { valid: true, parsed: parsed as Record<string, unknown> }
  } catch {
    return { valid: false, error: 'JSON 格式错误' }
  }
}

export function KeyValueEditor({
  value,
  onChange,
  onValidationChange,
  className,
  placeholder = '添加额外参数...',
}: KeyValueEditorProps) {
  const [mode, setMode] = useState<'list' | 'json'>('list')

  const initialJsonText = useMemo(
    () => (Object.keys(value || {}).length > 0 ? JSON.stringify(value, null, 2) : ''),
    [value]
  )

  const [editingJsonText, setEditingJsonText] = useState(initialJsonText)
  const [jsonError, setJsonError] = useState<string | null>(null)
  const [listError, setListError] = useState<string | null>(null)
  const lastEmittedValueRef = useRef<Record<string, unknown> | null>(null)
  const lastEmittedJsonRef = useRef<string | null>(null)
  const prevIncomingJsonRef = useRef<string>(JSON.stringify(value || {}))

  useEffect(() => {
    onValidationChange?.(mode === 'json' ? jsonError : listError)
  }, [jsonError, listError, mode, onValidationChange])

  // 当外部 value 真正重置时才同步文本，忽略自身编辑回流与未变化的重渲染
  useEffect(() => {
    const incomingJson = JSON.stringify(value || {})
    if (value === lastEmittedValueRef.current || incomingJson === lastEmittedJsonRef.current) {
      lastEmittedValueRef.current = null
      lastEmittedJsonRef.current = null
      prevIncomingJsonRef.current = incomingJson
      return
    }
    if (incomingJson === prevIncomingJsonRef.current) {
      return
    }
    prevIncomingJsonRef.current = incomingJson
    setEditingJsonText(initialJsonText)
    setJsonError(null)
  }, [value, initialJsonText])

  // JSON 预览数据
  const previewData = useMemo(() => {
    const validation = validateJson(editingJsonText)
    if (validation.valid && validation.parsed) {
      return { success: true, data: validation.parsed }
    }
    return { success: false, data: {} }
  }, [editingJsonText])

  // 切换模式时同步数据
  const handleModeChange = useCallback(
    (newMode: string) => {
      const targetMode = newMode as 'list' | 'json'
      if (targetMode === 'json' && mode === 'list') {
        // 从列表模式切换到 JSON 模式：将当前value转换为JSON
        setEditingJsonText(Object.keys(value || {}).length > 0 ? JSON.stringify(value, null, 2) : '')
        setJsonError(null)
      }
      setMode(targetMode)
    },
    [mode, value]
  )

  const handleListChange = useCallback(
    (nextValue: Record<string, unknown>) => {
      lastEmittedValueRef.current = nextValue
      lastEmittedJsonRef.current = JSON.stringify(nextValue)
      onChange(nextValue)
    },
    [onChange]
  )

  // JSON 文本变化
  const handleJsonChange = useCallback(
    (text: string) => {
      setEditingJsonText(text)
      const validation = validateJson(text)
      if (validation.valid && validation.parsed) {
        setJsonError(null)
        lastEmittedValueRef.current = validation.parsed
        lastEmittedJsonRef.current = JSON.stringify(validation.parsed)
        onChange(validation.parsed)
      } else {
        setJsonError(validation.error || 'JSON 格式错误')
      }
    },
    [onChange]
  )

  return (
    <div className={cn('flex h-full flex-col', className)}>
      <Tabs value={mode} onValueChange={handleModeChange} className="flex w-full flex-1 flex-col">
        <TabsList className="bg-muted/60 h-8 w-fit p-0.5">
          <TabsTrigger
            value="list"
            className="data-[state=active]:bg-background h-7 px-3 text-xs data-[state=active]:shadow-sm"
          >
            可视化编辑
          </TabsTrigger>
          <TabsTrigger
            value="json"
            className="data-[state=active]:bg-background h-7 px-3 text-xs data-[state=active]:shadow-sm"
          >
            JSON 编辑
          </TabsTrigger>
        </TabsList>

        {/* 可视化编辑模式（嵌套键值对） */}
        <TabsContent
          value="list"
          className="mt-2 flex flex-1 flex-col overflow-hidden data-[state=inactive]:hidden data-[state=inactive]:h-0"
        >
          <NestedKeyValueEditor
            value={value}
            onChange={handleListChange}
            onValidationChange={setListError}
            placeholder={placeholder}
          />
        </TabsContent>

        {/* JSON 编辑模式 - 左右分栏 */}
        <TabsContent
          value="json"
          className="mt-2 flex flex-1 flex-col overflow-hidden data-[state=inactive]:hidden data-[state=inactive]:h-0"
        >
          <div className="grid flex-1 grid-cols-1 gap-3 overflow-hidden md:grid-cols-2">
            {/* 左侧：JSON 编辑器 */}
            <div className="flex flex-col gap-2 overflow-hidden">
              <div className="flex items-center justify-between">
                <span className="text-muted-foreground text-xs">编辑</span>
                {jsonError ? (
                  <div className="text-destructive flex items-center gap-1 text-xs">
                    <AlertCircle className="h-3 w-3" />
                    <span className="max-w-[150px] truncate">{jsonError}</span>
                  </div>
                ) : (
                  editingJsonText.trim() && (
                    <div className="flex items-center gap-1 text-xs text-green-600 dark:text-green-400">
                      <Check className="h-3 w-3" />
                      <span>有效</span>
                    </div>
                  )
                )}
              </div>
              <Textarea
                value={editingJsonText}
                onChange={(e) => handleJsonChange(e.target.value)}
                placeholder={'{\n  "key": "value"\n}'}
                className={cn(
                  'flex-1 resize-none font-mono text-sm',
                  jsonError && 'border-destructive focus-visible:ring-destructive'
                )}
              />
              <p className="text-muted-foreground text-xs">
                支持任意 JSON 类型（包括嵌套对象和数组）
              </p>
            </div>

            {/* 右侧：预览 */}
            <div className="flex flex-col gap-2 overflow-hidden">
              <span className="text-muted-foreground text-xs">预览</span>
              <div className="bg-muted/30 flex-1 overflow-auto rounded-md border p-3">
                {previewData.success && Object.keys(previewData.data).length > 0 ? (
                  <pre className="font-mono text-xs break-words whitespace-pre-wrap">
                    {JSON.stringify(previewData.data, null, 2)}
                  </pre>
                ) : previewData.success ? (
                  <div className="text-muted-foreground flex h-full items-center justify-center text-sm">
                    暂无参数
                  </div>
                ) : (
                  <div className="text-destructive flex h-full items-center justify-center text-sm">
                    JSON 格式错误
                  </div>
                )}
              </div>
              <p className="text-muted-foreground text-xs">实时预览解析结果</p>
            </div>
          </div>
        </TabsContent>
      </Tabs>
    </div>
  )
}
