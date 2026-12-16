import { Card } from '@/components/ui/card'
import {
  ChevronLeft,
  Database,
  Eye,
  File,
  Folder,
  FolderOpen,
  HardDrive,
  Image,
  Loader2,
  RefreshCw,
  Sparkles,
  Trash2,
  Wrench,
} from 'lucide-react'
import { useCallback, useEffect, useRef, useState } from 'react'

import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
  AlertDialogTrigger,
} from '@/components/ui/alert-dialog'
import { CacheImageListPanel } from '@/components/local-cache-image-browser'
import {
  formatLocalCacheBytes,
  formatLocalCacheModifiedTime,
  formatLocalCacheCleanupDescription,
  LOCAL_CACHE_IMAGE_PAGE_SIZE,
  type ImageDateFilters,
} from '@/components/local-cache-image-utils'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { Skeleton } from '@/components/ui/skeleton'
import { useToast } from '@/hooks/use-toast'
import {
  cleanupLocalCache,
  deleteLocalCacheDataEntry,
  deleteLocalCacheImagesByDateRange,
  deleteLocalCacheImagesOlderThanRecentDays,
  deleteLocalCacheLogDirectory,
  deleteLocalCacheImage,
  getLocalCacheDataEntries,
  getLocalCacheDatabaseStats,
  getLocalCacheImages,
  getLocalCacheLogDirectories,
  getLocalCacheStats,
  previewLocalCacheDatabaseCleanup,
  vacuumLocalCacheDatabase,
  type CacheDirectoryStats,
  type DatabaseCleanupMode,
  type DatabaseCleanupPreviewResult,
  type DatabaseStorageStats,
  type LocalCacheCleanupResult,
  type LocalCacheDataEntry,
  type LocalCacheDataEntriesResponse,
  type LocalCacheImageItem,
  type LocalCacheImageListResponse,
  type LocalCacheImageTarget,
  type LocalCacheLogDirectoryItem,
  type LocalCacheLogDirectoryListResponse,
  type LocalCacheCleanupTarget,
  type LocalCacheStats,
} from '@/lib/system-api'

const DATABASE_KEEP_DAY_OPTIONS = [7, 30, 90, 180, 365]

function formatDatabaseCleanupToastDescription(result: LocalCacheCleanupResult): string {
  const perTable = result.removed_by_table
  if (!perTable || Object.keys(perTable).length === 0) {
    return formatLocalCacheCleanupDescription(result)
  }
  const entries = Object.entries(perTable)
  const removedRows = entries.reduce((total, [, count]) => total + count, 0)
  if (removedRows === 0) {
    return '本次清理删除 0 条数据。'
  }
  const detail = entries.map(([table, count]) => `${table} ${count} 条`).join('，')
  const base = formatLocalCacheCleanupDescription(result)
  const withoutPeriod = base.endsWith('。') ? base.slice(0, -1) : base
  return `${withoutPeriod}（${detail}）。`
}

function CacheIcon({ cacheKey }: { cacheKey: string }) {
  if (cacheKey === 'images') {
    return <Image className="text-primary h-4 w-4" />
  }
  if (cacheKey === 'emoji') {
    return <Sparkles className="text-primary h-4 w-4" />
  }
  return <HardDrive className="text-primary h-4 w-4" />
}

function getImageTarget(cacheKey: string): LocalCacheImageTarget | null {
  if (cacheKey === 'images' || cacheKey === 'emoji') {
    return cacheKey
  }
  return null
}

function LogDirectoryListPanel({
  cleanupDisabled,
  deletingPath,
  isLoading,
  list,
  onDelete,
  onRefresh,
}: {
  cleanupDisabled: boolean
  deletingPath: string | null
  isLoading: boolean
  list: LocalCacheLogDirectoryListResponse | null
  onDelete: (item: LocalCacheLogDirectoryItem) => void
  onRefresh: () => void
}) {
  const items = list?.data ?? []

  return (
    <Card className="p-4 sm:p-5">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <h4 className="text-sm font-semibold">日志文件夹</h4>
          <p className="text-muted-foreground mt-1 text-xs">
            共 {list?.total ?? 0} 个可清理位置，子目录统计包含其下级目录文件。
          </p>
        </div>
        <Button
          variant="outline"
          size="sm"
          onClick={onRefresh}
          disabled={isLoading}
          className="gap-2"
        >
          <RefreshCw className={`h-4 w-4 ${isLoading ? 'animate-spin' : ''}`} />
          刷新列表
        </Button>
      </div>

      {isLoading && !list ? (
        <div className="divide-border/60 border-border/60 mt-4 divide-y border-t">
          {Array.from({ length: 3 }).map((_, index) => (
            <div key={index} className="py-3">
              <Skeleton className="h-4 w-1/3" />
              <Skeleton className="mt-2 h-3 w-2/3" />
              <Skeleton className="mt-2 h-3 w-1/2" />
            </div>
          ))}
        </div>
      ) : items.length === 0 ? (
        <div className="text-muted-foreground mt-4 rounded-md border border-dashed p-8 text-center text-sm">
          暂无日志文件夹
        </div>
      ) : (
        <div className="divide-border/60 border-border/60 mt-4 divide-y border-t">
          {items.map((item) => {
            const deleting = deletingPath === item.relative_path
            const displayName = item.root_files_only ? item.name : item.relative_path
            return (
              <div
                key={item.root_files_only ? '__root_files__' : item.relative_path}
                data-log-directory-row="true"
                className="flex flex-col gap-3 py-3 sm:flex-row sm:items-center"
              >
                <div
                  className="flex min-w-0 flex-1 items-start gap-3"
                  style={{ paddingLeft: `${Math.min(item.depth, 5) * 12}px` }}
                >
                  <div className="bg-muted/70 mt-0.5 shrink-0 rounded-md p-2">
                    {item.root_files_only ? (
                      <HardDrive className="text-primary h-4 w-4" />
                    ) : (
                      <Folder className="text-primary h-4 w-4" />
                    )}
                  </div>
                  <div className="min-w-0 space-y-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="max-w-full truncate text-sm font-medium">{displayName}</span>
                      {item.root_files_only && <Badge variant="secondary">根目录</Badge>}
                      {item.file_count === 0 && <Badge variant="outline">空</Badge>}
                    </div>
                    <p className="text-muted-foreground text-xs break-all">{item.full_path}</p>
                    <div className="text-muted-foreground flex flex-wrap gap-x-4 gap-y-1 text-xs">
                      <span>{item.file_count} 个文件</span>
                      <span>{formatLocalCacheBytes(item.total_size)}</span>
                      <span>{formatLocalCacheModifiedTime(item.modified_time)}</span>
                    </div>
                  </div>
                </div>

                <AlertDialog>
                  <AlertDialogTrigger asChild>
                    <Button
                      variant="ghost"
                      size="sm"
                      className="text-destructive hover:text-destructive gap-2 self-end sm:self-center"
                      disabled={cleanupDisabled || deleting || item.file_count === 0}
                    >
                      {deleting ? (
                        <Loader2 className="h-4 w-4 animate-spin" />
                      ) : (
                        <Trash2 className="h-4 w-4" />
                      )}
                      清理
                    </Button>
                  </AlertDialogTrigger>
                  <AlertDialogContent>
                    <AlertDialogHeader>
                      <AlertDialogTitle>确认清理{displayName}？</AlertDialogTitle>
                      <AlertDialogDescription>
                        {item.root_files_only
                          ? '这会删除 logs 根目录下的日志文件，不会删除任何子文件夹。'
                          : '这会删除该日志文件夹中的所有文件，并清理其下的空子目录。'}
                        操作不可撤销。
                      </AlertDialogDescription>
                    </AlertDialogHeader>
                    <AlertDialogFooter>
                      <AlertDialogCancel>取消</AlertDialogCancel>
                      <AlertDialogAction onClick={() => onDelete(item)}>确认清理</AlertDialogAction>
                    </AlertDialogFooter>
                  </AlertDialogContent>
                </AlertDialog>
              </div>
            )
          })}
        </div>
      )}
    </Card>
  )
}

function DataDirectoryPanel({
  cleanupDisabled,
  deletingPath,
  isLoading,
  list,
  onBack,
  onDelete,
  onOpen,
  onRefresh,
}: {
  cleanupDisabled: boolean
  deletingPath: string | null
  isLoading: boolean
  list: LocalCacheDataEntriesResponse | null
  onBack: () => void
  onDelete: (item: LocalCacheDataEntry) => void
  onOpen: (relativePath: string) => void
  onRefresh: () => void
}) {
  const items = list?.data ?? []
  const currentLabel = list?.relative_path ? `data/${list.relative_path}` : 'data'

  return (
    <Card className="p-4 sm:p-5">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        <div className="min-w-0">
          <h4 className="text-sm font-semibold">data 文件管理</h4>
          <p className="text-muted-foreground mt-1 text-xs break-all">
            {currentLabel}，共 {list?.total ?? 0} 个条目 / {list?.file_count ?? 0} 个文件，占用{' '}
            {formatLocalCacheBytes(list?.total_size ?? 0)}
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
          <Button
            variant="outline"
            size="sm"
            onClick={onBack}
            disabled={isLoading || !list || list.relative_path === ''}
          >
            <ChevronLeft className="h-4 w-4" />
            上级
          </Button>
          <Button
            variant="outline"
            size="sm"
            onClick={onRefresh}
            disabled={isLoading}
            className="gap-2"
          >
            <RefreshCw className={`h-4 w-4 ${isLoading ? 'animate-spin' : ''}`} />
            刷新
          </Button>
        </div>
      </div>

      {isLoading && !list ? (
        <div className="divide-border/60 border-border/60 mt-4 divide-y border-t">
          {Array.from({ length: 4 }).map((_, index) => (
            <div key={index} className="py-3">
              <Skeleton className="h-4 w-1/3" />
              <Skeleton className="mt-2 h-3 w-2/3" />
              <Skeleton className="mt-2 h-3 w-1/2" />
            </div>
          ))}
        </div>
      ) : items.length === 0 ? (
        <div className="text-muted-foreground mt-4 rounded-md border border-dashed p-8 text-center text-sm">
          当前 data 目录为空
        </div>
      ) : (
        <div className="divide-border/60 border-border/60 mt-4 divide-y border-t">
          {items.map((item) => {
            const deleting = deletingPath === item.relative_path
            const isDirectory = item.kind === 'directory'
            return (
              <div
                key={item.relative_path}
                className="flex flex-col gap-3 py-3 sm:flex-row sm:items-center"
              >
                <div className="flex min-w-0 flex-1 items-start gap-3">
                  <div className="bg-muted/70 mt-0.5 shrink-0 rounded-md p-2">
                    {isDirectory ? (
                      <Folder className="text-primary h-4 w-4" />
                    ) : (
                      <File className="text-primary h-4 w-4" />
                    )}
                  </div>
                  <div className="min-w-0 space-y-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="max-w-full truncate text-sm font-medium">{item.name}</span>
                      <Badge variant={isDirectory ? 'secondary' : 'outline'}>
                        {isDirectory ? '文件夹' : '文件'}
                      </Badge>
                      {item.protected && <Badge variant="outline">受保护</Badge>}
                    </div>
                    <p className="text-muted-foreground text-xs break-all">
                      {item.relative_path || 'data'}
                    </p>
                    <div className="text-muted-foreground flex flex-wrap gap-x-4 gap-y-1 text-xs">
                      <span>{item.file_count} 个文件</span>
                      <span>{formatLocalCacheBytes(item.total_size)}</span>
                      <span>{formatLocalCacheModifiedTime(item.modified_time)}</span>
                    </div>
                    {item.protection_reason && (
                      <p className="text-muted-foreground text-xs">{item.protection_reason}</p>
                    )}
                  </div>
                </div>

                <div className="flex shrink-0 flex-wrap justify-end gap-2">
                  {isDirectory && (
                    <Button
                      variant="outline"
                      size="sm"
                      onClick={() => onOpen(item.relative_path)}
                      disabled={isLoading}
                    >
                      <FolderOpen className="h-4 w-4" />
                      打开
                    </Button>
                  )}
                  <AlertDialog>
                    <AlertDialogTrigger asChild>
                      <Button
                        variant="ghost"
                        size="sm"
                        className="text-destructive hover:text-destructive gap-2"
                        disabled={cleanupDisabled || deleting || item.protected}
                      >
                        {deleting ? (
                          <Loader2 className="h-4 w-4 animate-spin" />
                        ) : (
                          <Trash2 className="h-4 w-4" />
                        )}
                        删除
                      </Button>
                    </AlertDialogTrigger>
                    <AlertDialogContent>
                      <AlertDialogHeader>
                        <AlertDialogTitle>确认删除 {item.name}？</AlertDialogTitle>
                        <AlertDialogDescription className="break-words">
                          将删除 <span className="font-mono break-all">{item.relative_path}</span>
                          {isDirectory ? ' 及其包含的所有文件。' : '。'}操作不可撤销。
                        </AlertDialogDescription>
                      </AlertDialogHeader>
                      <AlertDialogFooter>
                        <AlertDialogCancel>取消</AlertDialogCancel>
                        <AlertDialogAction variant="destructive" onClick={() => onDelete(item)}>
                          确认删除
                        </AlertDialogAction>
                      </AlertDialogFooter>
                    </AlertDialogContent>
                  </AlertDialog>
                </div>
              </div>
            )
          })}
        </div>
      )}
    </Card>
  )
}

function DatabaseManagementPanel({
  cleanupDisabled,
  cleanupMode,
  databaseStats,
  isLoading,
  isVacuuming,
  keepDays,
  onCleanup,
  onKeepDaysChange,
  onModeChange,
  onRefresh,
  onToggleTable,
  onVacuum,
  onVacuumAfterCleanupChange,
  selectedTables,
  vacuumAfterCleanup,
}: {
  cleanupDisabled: boolean
  cleanupMode: DatabaseCleanupMode
  databaseStats: DatabaseStorageStats | null
  isLoading: boolean
  isVacuuming: boolean
  keepDays: number
  onCleanup: () => void
  onKeepDaysChange: (days: number) => void
  onModeChange: (mode: DatabaseCleanupMode) => void
  onRefresh: () => void
  onToggleTable: (table: string, checked: boolean) => void
  onVacuum: () => void
  onVacuumAfterCleanupChange: (checked: boolean) => void
  selectedTables: string[]
  vacuumAfterCleanup: boolean
}) {
  const tables = databaseStats?.tables ?? []
  const cleanableTables = tables.filter((table) => table.cleanup_supported)
  const totalDatabaseRows = tables.reduce((total, table) => total + table.rows, 0)
  const selectedRows = selectedTables.reduce(
    (total, tableName) => total + (tables.find((table) => table.name === tableName)?.rows ?? 0),
    0
  )
  const [cleanupDialogOpen, setCleanupDialogOpen] = useState(false)
  const [cleanupPreview, setCleanupPreview] = useState<{
    key: string
    result: DatabaseCleanupPreviewResult
  } | null>(null)
  const previewRequestIdRef = useRef(0)
  const previewKey =
    !cleanupDialogOpen || selectedTables.length === 0
      ? ''
      : `${cleanupMode}|${keepDays}|${selectedTables.join('\0')}`
  const visiblePreview = cleanupPreview?.key === previewKey ? cleanupPreview.result : null

  useEffect(() => {
    if (!previewKey) {
      previewRequestIdRef.current += 1
      return
    }

    const requestId = previewRequestIdRef.current + 1
    previewRequestIdRef.current = requestId
    const key = previewKey
    void previewLocalCacheDatabaseCleanup(selectedTables, {
      database_mode: cleanupMode,
      older_than_days: cleanupMode === 'older_than_days' ? keepDays : undefined,
    }).then(
      (result) => {
        if (previewRequestIdRef.current !== requestId) {
          return
        }
        setCleanupPreview({ key, result })
      },
      () => {
        if (previewRequestIdRef.current !== requestId) {
          return
        }
        setCleanupPreview(null)
      }
    )
  }, [cleanupDialogOpen, cleanupMode, keepDays, previewKey, selectedTables])

  return (
    <Card className="p-4 sm:p-6">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div>
          <h3 className="flex items-center gap-2 text-base font-semibold sm:text-lg">
            <Database className="h-5 w-5" />
            数据库管理
          </h3>
          <p className="text-muted-foreground mt-1 text-xs sm:text-sm">
            按表查看占用，清理可维护记录，并在需要释放磁盘空间时执行 VACUUM。
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
          <Button
            variant="outline"
            onClick={onRefresh}
            disabled={isLoading || cleanupDisabled}
            className="gap-2"
          >
            <RefreshCw className={`h-4 w-4 ${isLoading ? 'animate-spin' : ''}`} />
            刷新数据库
          </Button>
          <AlertDialog>
            <AlertDialogTrigger asChild>
              <Button
                variant="outline"
                className="gap-2"
                disabled={cleanupDisabled || isVacuuming || !databaseStats}
              >
                {isVacuuming ? (
                  <Loader2 className="h-4 w-4 animate-spin" />
                ) : (
                  <Wrench className="h-4 w-4" />
                )}
                VACUUM
              </Button>
            </AlertDialogTrigger>
            <AlertDialogContent>
              <AlertDialogHeader>
                <AlertDialogTitle>确认执行数据库 VACUUM？</AlertDialogTitle>
                <AlertDialogDescription>
                  VACUUM 会重建 SQLite
                  数据库以释放空闲页，数据库较大时可能需要等待一段时间，并需要额外临时磁盘空间。
                </AlertDialogDescription>
              </AlertDialogHeader>
              <AlertDialogFooter>
                <AlertDialogCancel>取消</AlertDialogCancel>
                <AlertDialogAction onClick={onVacuum}>确认执行</AlertDialogAction>
              </AlertDialogFooter>
            </AlertDialogContent>
          </AlertDialog>
          <AlertDialog open={cleanupDialogOpen} onOpenChange={setCleanupDialogOpen}>
            <AlertDialogTrigger asChild>
              <Button
                variant="outline"
                className="gap-2"
                disabled={cleanupDisabled || isLoading || cleanableTables.length === 0}
              >
                <Trash2 className="h-4 w-4" />
                清理记录
              </Button>
            </AlertDialogTrigger>
            <AlertDialogContent className="max-h-[85vh] max-w-2xl overflow-y-auto">
              <AlertDialogHeader>
                <AlertDialogTitle>选择数据库清理范围</AlertDialogTitle>
                <AlertDialogDescription>
                  默认不会勾选任何表。资源类表只展示不开放通用清理，避免误删表达、黑话、人物和会话数据。
                </AlertDialogDescription>
              </AlertDialogHeader>

              <div className="flex flex-wrap gap-3">
                <div className="min-w-[12rem] flex-1 space-y-1.5">
                  <span id="database-cleanup-mode-label" className="text-muted-foreground text-xs">
                    清理模式
                  </span>
                  <Select
                    value={cleanupMode}
                    onValueChange={(value) => onModeChange(value as DatabaseCleanupMode)}
                  >
                    <SelectTrigger aria-labelledby="database-cleanup-mode-label">
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value="older_than_days">仅清理较早记录</SelectItem>
                      <SelectItem value="all">清空所选表</SelectItem>
                    </SelectContent>
                  </Select>
                </div>
                <div className="space-y-1.5">
                  <span id="database-keep-days-label" className="text-muted-foreground text-xs">
                    保留最近
                  </span>
                  <Select
                    value={String(keepDays)}
                    onValueChange={(value) => onKeepDaysChange(Number(value))}
                    disabled={cleanupMode !== 'older_than_days'}
                  >
                    <SelectTrigger
                      aria-labelledby="database-keep-days-label"
                      className="w-36 sm:w-40"
                    >
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      {DATABASE_KEEP_DAY_OPTIONS.map((days) => (
                        <SelectItem key={days} value={String(days)}>
                          {days} 天
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </div>
              </div>

              <div className="flex cursor-pointer items-center gap-3 rounded-lg border p-3">
                <Checkbox
                  id="database-vacuum-after-cleanup"
                  checked={vacuumAfterCleanup}
                  onCheckedChange={(value) => onVacuumAfterCleanupChange(value === true)}
                />
                <label htmlFor="database-vacuum-after-cleanup" className="cursor-pointer text-sm">
                  清理完成后执行 VACUUM
                  <span className="text-muted-foreground mt-1 block text-xs">
                    删除记录后会产生空闲页，VACUUM 才能尽量把主数据库文件缩小。
                  </span>
                </label>
              </div>

              <div className="divide-border/60 divide-y overflow-hidden rounded-lg border">
                {cleanableTables.map((table) => {
                  const checked = selectedTables.includes(table.name)
                  const checkboxId = `database-cleanup-${table.name}`
                  return (
                    <label
                      key={table.name}
                      htmlFor={checkboxId}
                      className="hover:bg-muted/50 flex cursor-pointer items-start gap-3 p-3 transition-colors"
                    >
                      <Checkbox
                        id={checkboxId}
                        checked={checked}
                        onCheckedChange={(value) => onToggleTable(table.name, value === true)}
                        className="mt-0.5"
                      />
                      <span className="min-w-0 flex-1">
                        <span className="flex flex-wrap items-center gap-2">
                          <span className="text-sm font-medium">{table.label || table.name}</span>
                          <Badge variant="outline">{table.category}</Badge>
                        </span>
                        <span className="text-muted-foreground mt-1 block font-mono text-xs break-all">
                          {table.name}
                        </span>
                        <span className="text-muted-foreground mt-1 block text-xs">
                          {table.description}
                        </span>
                        <span className="text-muted-foreground mt-1 block text-xs">
                          当前 {table.rows} 条记录，占用 {formatLocalCacheBytes(table.size)}
                          {table.cleanup_date_column ? `，时间列 ${table.cleanup_date_column}` : ''}
                        </span>
                      </span>
                    </label>
                  )
                })}
              </div>

              <div className="bg-muted/50 text-muted-foreground rounded-md p-3 text-xs">
                {cleanupMode === 'older_than_days' && visiblePreview?.total_records === 0 ? (
                  `保留最近 ${keepDays} 天覆盖了全部现有记录，本次清理将删除 0 条数据；如需清空当前记录，请切换为「清空所选表」。`
                ) : (
                  <>
                    将清理 {selectedTables.length} 张表
                    {cleanupMode === 'older_than_days'
                      ? `，保留最近 ${keepDays} 天记录${visiblePreview ? `，预计删除 ${visiblePreview.total_records} 条记录` : ''}`
                      : `，预计删除 ${selectedRows} 条记录`}
                    。
                    {vacuumAfterCleanup
                      ? ' 清理后会执行 VACUUM。'
                      : ' 清理后不会立即缩小数据库文件。'}
                  </>
                )}
              </div>

              <AlertDialogFooter>
                <AlertDialogCancel>取消</AlertDialogCancel>
                <AlertDialogAction onClick={onCleanup} disabled={selectedTables.length === 0}>
                  确认清理
                </AlertDialogAction>
              </AlertDialogFooter>
            </AlertDialogContent>
          </AlertDialog>
        </div>
      </div>

      <div className="mt-4 grid grid-cols-2 gap-3 sm:grid-cols-5">
        <div>
          <div className="text-muted-foreground text-xs">总体大小</div>
          <div className="text-lg font-semibold">
            {formatLocalCacheBytes(databaseStats?.total_size ?? 0)}
          </div>
        </div>
        <div>
          <div className="text-muted-foreground text-xs">可回收空闲页</div>
          <div className="text-lg font-semibold">
            {formatLocalCacheBytes(databaseStats?.free_size ?? 0)}
          </div>
        </div>
        <div>
          <div className="text-muted-foreground text-xs">数据库文件</div>
          <div className="text-lg font-semibold">{databaseStats?.files.length ?? 0}</div>
        </div>
        <div>
          <div className="text-muted-foreground text-xs">数据表</div>
          <div className="text-lg font-semibold">{tables.length}</div>
        </div>
        <div>
          <div className="text-muted-foreground text-xs">总记录数</div>
          <div className="text-lg font-semibold">{totalDatabaseRows}</div>
        </div>
      </div>

      <div className="mt-4 overflow-hidden rounded-md border">
        <div className="bg-muted/50 text-muted-foreground grid grid-cols-[minmax(0,1fr)_90px_100px] gap-3 px-3 py-2 text-xs font-medium sm:grid-cols-[minmax(0,1fr)_120px_140px_90px]">
          <span>表名</span>
          <span className="text-right">记录数</span>
          <span className="text-right">表大小</span>
          <span className="hidden text-right sm:block">清理</span>
        </div>
        <div className="max-h-80 overflow-y-auto">
          {isLoading && !databaseStats ? (
            Array.from({ length: 6 }).map((_, index) => (
              <div
                key={index}
                className="grid grid-cols-[minmax(0,1fr)_90px_100px] gap-3 border-t px-3 py-2 sm:grid-cols-[minmax(0,1fr)_120px_140px_90px]"
              >
                <Skeleton className="h-4 w-2/3" />
                <Skeleton className="h-4 w-12 justify-self-end" />
                <Skeleton className="h-4 w-16 justify-self-end" />
                <Skeleton className="hidden h-4 w-12 justify-self-end sm:block" />
              </div>
            ))
          ) : tables.length === 0 ? (
            <div className="text-muted-foreground border-t p-6 text-center text-sm">
              数据库详情加载后会显示表统计
            </div>
          ) : (
            tables.map((table) => (
              <div
                key={table.name}
                className="grid grid-cols-[minmax(0,1fr)_90px_100px] gap-3 border-t px-3 py-2 text-sm sm:grid-cols-[minmax(0,1fr)_120px_140px_90px]"
              >
                <span
                  className="min-w-0 truncate font-mono text-xs"
                  title={table.description || table.name}
                >
                  {table.name}
                </span>
                <span className="text-muted-foreground text-right">{table.rows}</span>
                <span className="text-muted-foreground text-right">
                  {formatLocalCacheBytes(table.size)}
                </span>
                <span className="text-muted-foreground hidden text-right text-xs sm:block">
                  {table.cleanup_supported ? '可清理' : '仅查看'}
                </span>
              </div>
            ))
          )}
        </div>
      </div>
    </Card>
  )
}

function DirectoryCard({
  item,
  isBrowserOpen,
  isLogBrowserOpen,
  cleanupDisabled,
  onBrowse,
  onBrowseLogs,
  onCleanup,
}: {
  item: CacheDirectoryStats
  isBrowserOpen: boolean
  isLogBrowserOpen: boolean
  cleanupDisabled: boolean
  onBrowse: (target: LocalCacheImageTarget) => void
  onBrowseLogs: () => void
  onCleanup: (target: 'images' | 'emoji' | 'log_files') => void
}) {
  const imageTarget = getImageTarget(item.key)
  const isLogDirectory = item.key === 'logs'
  const cleanupTarget =
    item.key === 'images'
      ? 'images'
      : item.key === 'emoji'
        ? 'emoji'
        : item.key === 'logs'
          ? 'log_files'
          : null
  const cleanupDescription =
    cleanupTarget === 'log_files'
      ? '这会删除 logs 目录中的日志文件。操作不可撤销。'
      : '这会删除对应目录中的文件，并移除数据库里的相关记录。操作不可撤销。'
  const cleanupLabel = cleanupTarget === 'images' || cleanupTarget === 'emoji' ? '全部删除' : '清理'

  return (
    <Card className="p-4">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div className="min-w-0 space-y-2">
          <div className="flex items-center gap-2">
            <CacheIcon cacheKey={item.key} />
            <h4 className="font-semibold">{item.label}</h4>
          </div>
          <p className="text-muted-foreground text-xs break-all">{item.path}</p>
        </div>
        <div className="flex flex-wrap gap-2">
          {imageTarget && (
            <Button
              variant={isBrowserOpen ? 'default' : 'outline'}
              size="sm"
              className="gap-2"
              onClick={() => onBrowse(imageTarget)}
            >
              <Eye className="h-4 w-4" />
              {isBrowserOpen ? '收起列表' : '浏览图片'}
            </Button>
          )}
          {isLogDirectory && (
            <Button
              variant={isLogBrowserOpen ? 'default' : 'outline'}
              size="sm"
              className="gap-2"
              onClick={onBrowseLogs}
            >
              <FolderOpen className="h-4 w-4" />
              {isLogBrowserOpen ? '收起文件夹' : '浏览文件夹'}
            </Button>
          )}
          {cleanupTarget && (
            <AlertDialog>
              <AlertDialogTrigger asChild>
                <Button variant="outline" size="sm" className="gap-2" disabled={cleanupDisabled}>
                  <Trash2 className="h-4 w-4" />
                  {cleanupLabel}
                </Button>
              </AlertDialogTrigger>
              <AlertDialogContent>
                <AlertDialogHeader>
                  <AlertDialogTitle>
                    确认{cleanupLabel}
                    {item.label}？
                  </AlertDialogTitle>
                  <AlertDialogDescription>{cleanupDescription}</AlertDialogDescription>
                </AlertDialogHeader>
                <AlertDialogFooter>
                  <AlertDialogCancel>取消</AlertDialogCancel>
                  <AlertDialogAction onClick={() => onCleanup(cleanupTarget)}>
                    确认{cleanupLabel}
                  </AlertDialogAction>
                </AlertDialogFooter>
              </AlertDialogContent>
            </AlertDialog>
          )}
        </div>
      </div>

      <div className="mt-4 grid grid-cols-2 gap-3 sm:grid-cols-4">
        <div>
          <div className="text-muted-foreground text-xs">文件数</div>
          <div className="text-lg font-semibold">{item.file_count}</div>
        </div>
        <div>
          <div className="text-muted-foreground text-xs">占用空间</div>
          <div className="text-lg font-semibold">{formatLocalCacheBytes(item.total_size)}</div>
        </div>
        <div>
          <div className="text-muted-foreground text-xs">数据库记录</div>
          <div className="text-lg font-semibold">{item.db_records}</div>
        </div>
        <div>
          <div className="text-muted-foreground text-xs">目录状态</div>
          <div className="text-lg font-semibold">{item.exists ? '存在' : '未创建'}</div>
        </div>
      </div>
    </Card>
  )
}

export function LocalCacheTab() {
  const { toast } = useToast()
  const [stats, setStats] = useState<LocalCacheStats | null>(null)
  const [isLoading, setIsLoading] = useState(false)
  const [cleanupTarget, setCleanupTarget] = useState<LocalCacheCleanupTarget | null>(null)
  const [databaseStats, setDatabaseStats] = useState<DatabaseStorageStats | null>(null)
  const [loadingDatabaseStats, setLoadingDatabaseStats] = useState(false)
  const [isVacuuming, setIsVacuuming] = useState(false)
  const [selectedDatabaseTables, setSelectedDatabaseTables] = useState<string[]>([])
  const [databaseCleanupMode, setDatabaseCleanupMode] =
    useState<DatabaseCleanupMode>('older_than_days')
  const [databaseKeepDays, setDatabaseKeepDays] = useState(90)
  const [vacuumAfterCleanup, setVacuumAfterCleanup] = useState(true)
  const [browserTarget, setBrowserTarget] = useState<LocalCacheImageTarget | null>(null)
  const [isLogBrowserOpen, setIsLogBrowserOpen] = useState(false)
  const [imageLists, setImageLists] = useState<
    Record<LocalCacheImageTarget, LocalCacheImageListResponse | null>
  >({
    images: null,
    emoji: null,
  })
  const [imagePages, setImagePages] = useState<Record<LocalCacheImageTarget, number>>({
    images: 1,
    emoji: 1,
  })
  const [imageDateFilters, setImageDateFilters] = useState<
    Record<LocalCacheImageTarget, ImageDateFilters>
  >({
    images: { endDate: '', startDate: '' },
    emoji: { endDate: '', startDate: '' },
  })
  const [loadingImageTarget, setLoadingImageTarget] = useState<LocalCacheImageTarget | null>(null)
  const [deletingImageKey, setDeletingImageKey] = useState<string | null>(null)
  const [logDirectories, setLogDirectories] = useState<LocalCacheLogDirectoryListResponse | null>(
    null
  )
  const [loadingLogDirectories, setLoadingLogDirectories] = useState(false)
  const [deletingLogPath, setDeletingLogPath] = useState<string | null>(null)
  const [dataEntries, setDataEntries] = useState<LocalCacheDataEntriesResponse | null>(null)
  const [dataRelativePath, setDataRelativePath] = useState('')
  const [loadingDataEntries, setLoadingDataEntries] = useState(false)
  const [deletingDataPath, setDeletingDataPath] = useState<string | null>(null)
  const mountedRef = useRef(true)
  const imageListRequestIdRef = useRef<Record<LocalCacheImageTarget, number>>({
    images: 0,
    emoji: 0,
  })
  const logDirectoriesRequestIdRef = useRef(0)
  const databaseStatsRequestIdRef = useRef(0)
  const dataEntriesRequestIdRef = useRef(0)
  const statsRequestIdRef = useRef(0)

  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
    }
  }, [])

  const refreshImageList = useCallback(
    async (
      target: LocalCacheImageTarget,
      page: number,
      filters: ImageDateFilters = imageDateFilters[target]
    ) => {
      const requestId = ++imageListRequestIdRef.current[target]
      setLoadingImageTarget(target)
      try {
        const result = await getLocalCacheImages({
          target,
          page,
          page_size: LOCAL_CACHE_IMAGE_PAGE_SIZE,
          start_date: filters.startDate || undefined,
          end_date: filters.endDate || undefined,
        })
        if (!mountedRef.current || imageListRequestIdRef.current[target] !== requestId) return
        setImageLists((current) => ({ ...current, [target]: result }))
      } catch (error) {
        if (!mountedRef.current || imageListRequestIdRef.current[target] !== requestId) return
        toast({
          title: '获取图片列表失败',
          description: error instanceof Error ? error.message : '请稍后重试',
          variant: 'destructive',
        })
      } finally {
        if (mountedRef.current && imageListRequestIdRef.current[target] === requestId) {
          setLoadingImageTarget((current) => (current === target ? null : current))
        }
      }
    },
    [imageDateFilters, toast]
  )

  const refreshLogDirectories = useCallback(async () => {
    const requestId = ++logDirectoriesRequestIdRef.current
    setLoadingLogDirectories(true)
    try {
      const result = await getLocalCacheLogDirectories()
      if (!mountedRef.current || logDirectoriesRequestIdRef.current !== requestId) return
      setLogDirectories(result)
    } catch (error) {
      if (!mountedRef.current || logDirectoriesRequestIdRef.current !== requestId) return
      toast({
        title: '获取日志文件夹失败',
        description: error instanceof Error ? error.message : '请稍后重试',
        variant: 'destructive',
      })
    } finally {
      if (mountedRef.current && logDirectoriesRequestIdRef.current === requestId) {
        setLoadingLogDirectories(false)
      }
    }
  }, [toast])

  const refreshDatabaseStats = useCallback(async () => {
    const requestId = ++databaseStatsRequestIdRef.current
    setLoadingDatabaseStats(true)
    try {
      const result = await getLocalCacheDatabaseStats()
      if (!mountedRef.current || databaseStatsRequestIdRef.current !== requestId) return
      setDatabaseStats(result)
    } catch (error) {
      if (!mountedRef.current || databaseStatsRequestIdRef.current !== requestId) return
      toast({
        title: '获取数据库统计失败',
        description: error instanceof Error ? error.message : '请稍后重试',
        variant: 'destructive',
      })
    } finally {
      if (mountedRef.current && databaseStatsRequestIdRef.current === requestId) {
        setLoadingDatabaseStats(false)
      }
    }
  }, [toast])

  const refreshDataEntries = useCallback(
    async (relativePath: string) => {
      const requestId = ++dataEntriesRequestIdRef.current
      setLoadingDataEntries(true)
      try {
        const result = await getLocalCacheDataEntries(relativePath)
        if (!mountedRef.current || dataEntriesRequestIdRef.current !== requestId) return
        setDataEntries(result)
        setDataRelativePath(result.relative_path)
      } catch (error) {
        if (!mountedRef.current || dataEntriesRequestIdRef.current !== requestId) return
        toast({
          title: '获取 data 目录失败',
          description: error instanceof Error ? error.message : '请稍后重试',
          variant: 'destructive',
        })
      } finally {
        if (mountedRef.current && dataEntriesRequestIdRef.current === requestId) {
          setLoadingDataEntries(false)
        }
      }
    },
    [toast]
  )

  const refreshStats = useCallback(async () => {
    const requestId = ++statsRequestIdRef.current
    setIsLoading(true)
    try {
      const result = await getLocalCacheStats()
      if (!mountedRef.current || statsRequestIdRef.current !== requestId) return
      setStats(result)
    } catch (error) {
      if (!mountedRef.current || statsRequestIdRef.current !== requestId) return
      toast({
        title: '获取本地缓存失败',
        description: error instanceof Error ? error.message : '请稍后重试',
        variant: 'destructive',
      })
    } finally {
      if (mountedRef.current && statsRequestIdRef.current === requestId) {
        setIsLoading(false)
      }
    }
  }, [toast])

  const handleBrowseImages = (target: LocalCacheImageTarget) => {
    setBrowserTarget(target)
    void refreshImageList(target, imagePages[target])
  }

  const handleBrowseLogs = () => {
    const nextOpen = !isLogBrowserOpen
    setIsLogBrowserOpen(nextOpen)
    if (nextOpen) {
      void refreshLogDirectories()
    }
  }

  const handleImagePageChange = (target: LocalCacheImageTarget, page: number) => {
    setImagePages((current) => ({ ...current, [target]: page }))
    void refreshImageList(target, page)
  }

  const handleImageListRefresh = (target: LocalCacheImageTarget) => {
    void refreshImageList(target, imagePages[target])
  }

  const handleImageDateFilterChange = (
    target: LocalCacheImageTarget,
    filters: ImageDateFilters
  ) => {
    setImageDateFilters((current) => ({ ...current, [target]: filters }))
  }

  const handleImageDateFilterSubmit = (
    target: LocalCacheImageTarget,
    filters = imageDateFilters[target]
  ) => {
    setImagePages((current) => ({ ...current, [target]: 1 }))
    void refreshImageList(target, 1, filters)
  }

  const handleImageDateFilterClear = (target: LocalCacheImageTarget) => {
    const nextFilters = { endDate: '', startDate: '' }
    setImageDateFilters((current) => ({ ...current, [target]: nextFilters }))
    setImagePages((current) => ({ ...current, [target]: 1 }))
    void refreshImageList(target, 1, nextFilters)
  }

  const handleDirectoryCleanup = async (target: 'images' | 'emoji' | 'log_files') => {
    setCleanupTarget(target)
    try {
      const result = await cleanupLocalCache(target)
      await refreshStats()
      if (target === 'images' || target === 'emoji') {
        setImagePages((current) => ({ ...current, [target]: 1 }))
        if (browserTarget === target) {
          await refreshImageList(target, 1)
        }
      }
      if (target === 'log_files' && isLogBrowserOpen) {
        await refreshLogDirectories()
      }
      void refreshDatabaseStats()
      toast({
        title: result.message,
        description: formatLocalCacheCleanupDescription(result),
      })
    } catch (error) {
      toast({
        title: '清理失败',
        description: error instanceof Error ? error.message : '请稍后重试',
        variant: 'destructive',
      })
    } finally {
      setCleanupTarget(null)
    }
  }

  const handleDeleteLogDirectory = async (item: LocalCacheLogDirectoryItem) => {
    setDeletingLogPath(item.relative_path)
    try {
      const result = await deleteLocalCacheLogDirectory(item.relative_path)
      await refreshStats()
      await refreshLogDirectories()
      toast({
        title: result.message,
        description: formatLocalCacheCleanupDescription(result),
      })
    } catch (error) {
      toast({
        title: '清理日志文件夹失败',
        description: error instanceof Error ? error.message : '请稍后重试',
        variant: 'destructive',
      })
    } finally {
      setDeletingLogPath(null)
    }
  }

  const handleDeleteCacheImagesByDateRange = async (target: LocalCacheImageTarget) => {
    const filters = imageDateFilters[target]
    setCleanupTarget(target)
    try {
      const result = await deleteLocalCacheImagesByDateRange(
        target,
        filters.startDate,
        filters.endDate
      )
      setImagePages((current) => ({ ...current, [target]: 1 }))
      await refreshStats()
      await refreshImageList(target, 1, filters)
      void refreshDatabaseStats()
      toast({
        title: result.message,
        description: formatLocalCacheCleanupDescription(result),
      })
    } catch (error) {
      toast({
        title: '按日期删除失败',
        description: error instanceof Error ? error.message : '请稍后重试',
        variant: 'destructive',
      })
    } finally {
      setCleanupTarget(null)
    }
  }

  const handleDeleteCacheImagesOlderThanRecentDays = async (
    target: LocalCacheImageTarget,
    days: 1 | 7 | 30
  ) => {
    setCleanupTarget(target)
    try {
      const result = await deleteLocalCacheImagesOlderThanRecentDays(target, days)
      setImagePages((current) => ({ ...current, [target]: 1 }))
      await refreshStats()
      await refreshImageList(target, 1)
      void refreshDatabaseStats()
      toast({
        title: result.message,
        description: formatLocalCacheCleanupDescription(result),
      })
    } catch (error) {
      toast({
        title: '清理旧缓存失败',
        description: error instanceof Error ? error.message : '请稍后重试',
        variant: 'destructive',
      })
    } finally {
      setCleanupTarget(null)
    }
  }

  const handleDeleteCacheImage = async (
    target: LocalCacheImageTarget,
    item: LocalCacheImageItem
  ) => {
    const itemKey = `${target}:${item.relative_path}`
    setDeletingImageKey(itemKey)
    try {
      const result = await deleteLocalCacheImage(target, item.relative_path)
      const remainingTotal = Math.max(0, (imageLists[target]?.total ?? 1) - 1)
      const nextPage = Math.max(
        1,
        Math.min(imagePages[target], Math.ceil(remainingTotal / LOCAL_CACHE_IMAGE_PAGE_SIZE) || 1)
      )

      setImagePages((current) => ({ ...current, [target]: nextPage }))
      await refreshStats()
      await refreshImageList(target, nextPage)
      void refreshDatabaseStats()
      toast({
        title: result.message,
        description: formatLocalCacheCleanupDescription(result),
      })
    } catch (error) {
      toast({
        title: '删除图片失败',
        description: error instanceof Error ? error.message : '请稍后重试',
        variant: 'destructive',
      })
    } finally {
      setDeletingImageKey(null)
    }
  }

  const handleDatabaseCleanup = async () => {
    setCleanupTarget('database_logs')
    try {
      const result = await cleanupLocalCache('database_logs', selectedDatabaseTables, {
        database_mode: databaseCleanupMode,
        older_than_days: databaseCleanupMode === 'older_than_days' ? databaseKeepDays : undefined,
        vacuum_after_cleanup: vacuumAfterCleanup,
      })
      setSelectedDatabaseTables([])
      await refreshStats()
      await refreshDatabaseStats()
      toast({
        title: result.message,
        description: formatDatabaseCleanupToastDescription(result),
      })
    } catch (error) {
      toast({
        title: '数据库清理失败',
        description: error instanceof Error ? error.message : '请稍后重试',
        variant: 'destructive',
      })
    } finally {
      setCleanupTarget(null)
    }
  }

  const handleDatabaseVacuum = async () => {
    setIsVacuuming(true)
    try {
      const result = await vacuumLocalCacheDatabase()
      await refreshStats()
      await refreshDatabaseStats()
      toast({
        title: result.message,
        description: `释放 ${formatLocalCacheBytes(result.reclaimed_bytes)}，当前数据库占用 ${formatLocalCacheBytes(result.database_size_after)}。`,
      })
    } catch (error) {
      toast({
        title: '数据库 VACUUM 失败',
        description: error instanceof Error ? error.message : '请稍后重试',
        variant: 'destructive',
      })
    } finally {
      setIsVacuuming(false)
    }
  }

  const handleOpenDataPath = (relativePath: string) => {
    void refreshDataEntries(relativePath)
  }

  const handleBackDataPath = () => {
    if (!dataEntries || dataEntries.relative_path === '') {
      return
    }
    void refreshDataEntries(dataEntries.parent_path ?? '')
  }

  const handleDeleteDataEntry = async (item: LocalCacheDataEntry) => {
    setDeletingDataPath(item.relative_path)
    try {
      const result = await deleteLocalCacheDataEntry(item.relative_path)
      await refreshStats()
      await refreshDataEntries(dataRelativePath)
      toast({
        title: result.message,
        description: formatLocalCacheCleanupDescription(result),
      })
    } catch (error) {
      toast({
        title: '删除 data 条目失败',
        description: error instanceof Error ? error.message : '请稍后重试',
        variant: 'destructive',
      })
    } finally {
      setDeletingDataPath(null)
    }
  }

  const toggleDatabaseTable = (table: string, checked: boolean) => {
    setSelectedDatabaseTables((current) => {
      if (checked) {
        return current.includes(table) ? current : [...current, table]
      }
      return current.filter((item) => item !== table)
    })
  }

  useEffect(() => {
    void refreshStats()
    void refreshDatabaseStats()
    void refreshDataEntries('')
  }, [refreshDataEntries, refreshDatabaseStats, refreshStats])

  const imageBrowserCleanupDisabled =
    cleanupTarget !== null || isLoading || loadingImageTarget !== null || deletingImageKey !== null
  const dataCleanupDisabled =
    cleanupTarget !== null || isLoading || loadingDataEntries || deletingDataPath !== null
  const databaseCleanupDisabled =
    cleanupTarget !== null || isLoading || loadingDatabaseStats || isVacuuming
  const browserTargetLabel = browserTarget === 'images' ? '图片缓存' : '表情包缓存'
  const visibleCacheDirectories = (stats?.directories ?? []).filter((item) => item.key !== 'emoji')

  const handleRefreshAll = () => {
    void refreshStats()
    void refreshDatabaseStats()
    void refreshDataEntries(dataRelativePath)
  }

  return (
    <div className="space-y-4 sm:space-y-6">
      <div className="flex justify-end">
        <Button
          variant="outline"
          onClick={handleRefreshAll}
          disabled={isLoading || loadingDatabaseStats || loadingDataEntries}
          className="gap-2"
        >
          <RefreshCw className={`h-4 w-4 ${isLoading ? 'animate-spin' : ''}`} />
          刷新
        </Button>
      </div>

      <div className="grid gap-4 lg:grid-cols-2">
        {visibleCacheDirectories.map((item) => {
          const imageTarget = getImageTarget(item.key)
          const isBrowserOpen = imageTarget !== null && browserTarget === imageTarget
          const cleanupDisabled =
            cleanupTarget !== null ||
            isLoading ||
            loadingImageTarget !== null ||
            deletingImageKey !== null ||
            loadingLogDirectories ||
            deletingLogPath !== null

          return (
            <div key={item.key} className={`space-y-3 ${imageTarget ? '' : 'lg:col-span-2'}`}>
              <DirectoryCard
                item={item}
                isBrowserOpen={isBrowserOpen}
                isLogBrowserOpen={item.key === 'logs' && isLogBrowserOpen}
                cleanupDisabled={cleanupDisabled}
                onBrowse={handleBrowseImages}
                onBrowseLogs={handleBrowseLogs}
                onCleanup={handleDirectoryCleanup}
              />
              {item.key === 'logs' && isLogBrowserOpen && (
                <LogDirectoryListPanel
                  list={logDirectories}
                  isLoading={loadingLogDirectories}
                  deletingPath={deletingLogPath}
                  cleanupDisabled={cleanupDisabled}
                  onRefresh={refreshLogDirectories}
                  onDelete={handleDeleteLogDirectory}
                />
              )}
            </div>
          )
        })}
      </div>

      <Dialog
        open={browserTarget !== null}
        onOpenChange={(open) => !open && setBrowserTarget(null)}
      >
        <DialogContent className="[--dialog-width:72rem]">
          <DialogHeader>
            <DialogTitle>{browserTargetLabel}浏览</DialogTitle>
            <DialogDescription>
              按日期浏览缓存文件，支持单个删除、区间删除和清理最近指定天数以外的数据。
            </DialogDescription>
          </DialogHeader>
          <DialogBody>
            {browserTarget && (
              <CacheImageListPanel
                target={browserTarget}
                list={imageLists[browserTarget]}
                filters={imageDateFilters[browserTarget]}
                isLoading={loadingImageTarget === browserTarget}
                deletingKey={deletingImageKey}
                cleanupDisabled={imageBrowserCleanupDisabled}
                onRefresh={handleImageListRefresh}
                onPageChange={handleImagePageChange}
                onDelete={handleDeleteCacheImage}
                onDeleteAll={handleDirectoryCleanup}
                onFilterChange={handleImageDateFilterChange}
                onFilterSubmit={handleImageDateFilterSubmit}
                onFilterClear={handleImageDateFilterClear}
                onDeleteDateRange={handleDeleteCacheImagesByDateRange}
                onDeleteOlderThanRecentDays={handleDeleteCacheImagesOlderThanRecentDays}
              />
            )}
          </DialogBody>
        </DialogContent>
      </Dialog>

      <DataDirectoryPanel
        list={dataEntries}
        isLoading={loadingDataEntries}
        deletingPath={deletingDataPath}
        cleanupDisabled={dataCleanupDisabled}
        onRefresh={() => void refreshDataEntries(dataRelativePath)}
        onBack={handleBackDataPath}
        onOpen={handleOpenDataPath}
        onDelete={handleDeleteDataEntry}
      />

      <DatabaseManagementPanel
        databaseStats={databaseStats}
        isLoading={loadingDatabaseStats}
        isVacuuming={isVacuuming}
        cleanupDisabled={databaseCleanupDisabled}
        selectedTables={selectedDatabaseTables}
        cleanupMode={databaseCleanupMode}
        keepDays={databaseKeepDays}
        vacuumAfterCleanup={vacuumAfterCleanup}
        onRefresh={refreshDatabaseStats}
        onVacuum={handleDatabaseVacuum}
        onCleanup={handleDatabaseCleanup}
        onToggleTable={toggleDatabaseTable}
        onModeChange={setDatabaseCleanupMode}
        onKeepDaysChange={setDatabaseKeepDays}
        onVacuumAfterCleanupChange={setVacuumAfterCleanup}
      />
    </div>
  )
}
