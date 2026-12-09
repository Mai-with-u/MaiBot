import { useEffect, useState } from 'react'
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
import { Progress } from '@/components/ui/progress'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { Tabs, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { AlertCircle, CheckCircle2, Download, Loader2 } from 'lucide-react'

import { PluginSettingsDialog } from './PluginSettingsDialog'
import type { PluginInfo, PluginLoadProgress } from './types'
import { getPluginProgressDetail } from './types'

interface InstallDialogProps {
  open: boolean
  plugin: PluginInfo | null
  loadProgress: PluginLoadProgress | null
  onOpenChange: (open: boolean) => void
  onDependenciesChanged: () => void
  onInstall: (target: string) => void
}

export function InstallDialog({
  open,
  plugin,
  loadProgress,
  onOpenChange,
  onInstall,
  onDependenciesChanged,
}: InstallDialogProps) {
  const [sourceSettingsOpen, setSourceSettingsOpen] = useState(false)
  const [selectedBranch, setSelectedBranch] = useState('main')
  const [customBranch, setCustomBranch] = useState('')
  const [branchInputMode, setBranchInputMode] = useState<'preset' | 'custom'>('preset')
  const [showAdvancedOptions, setShowAdvancedOptions] = useState(false)
  const [releaseSelection, setReleaseSelection] = useState<{
    pluginId: string
    version: string
  } | null>(null)
  const releaseCatalog = plugin?.releases
  const isReleaseInstall = releaseCatalog?.mode === 'releases'
  // 每个插件默认使用推荐版本，切换插件时不沿用其他插件的版本选择。
  const selectedVersion =
    releaseSelection?.pluginId === plugin?.id
      ? (releaseSelection?.version ?? '')
      : (releaseCatalog?.recommended_version ?? '')
  const selectedRelease = releaseCatalog?.versions.find(
    (release) => release.version === selectedVersion
  )
  const canInstallRelease =
    !releaseCatalog?.sync_error && !!selectedRelease?.compatible && !selectedRelease.yanked
  const installProgress =
    loadProgress?.operation === 'install' && loadProgress.plugin_id === plugin?.id
      ? loadProgress
      : null
  const [lastInstallProgress, setLastInstallProgress] = useState<PluginLoadProgress | null>(null)
  const displayedProgress = installProgress ?? lastInstallProgress
  const isInstalling = displayedProgress?.stage === 'loading'
  const installFinished =
    displayedProgress?.stage === 'success' || displayedProgress?.stage === 'error'
  const progressDetail = displayedProgress ? getPluginProgressDetail(displayedProgress) : null

  useEffect(() => {
    if (!installProgress) {
      return
    }
    const timer = window.setTimeout(() => setLastInstallProgress(installProgress), 0)
    return () => window.clearTimeout(timer)
  }, [installProgress])

  useEffect(() => {
    if (open) {
      return
    }
    const timer = window.setTimeout(() => {
      setLastInstallProgress(null)
      setSourceSettingsOpen(false)
    }, 0)
    return () => window.clearTimeout(timer)
  }, [open])

  useEffect(() => {
    const timer = window.setTimeout(() => setLastInstallProgress(null), 0)
    return () => window.clearTimeout(timer)
  }, [plugin?.id])

  const handleInstall = () => {
    if (isReleaseInstall) {
      if (canInstallRelease) onInstall(selectedVersion)
      return
    }
    const branch = branchInputMode === 'custom' ? customBranch : selectedBranch

    if (!branch || branch.trim() === '') {
      return
    }

    onInstall(branch)
  }

  return (
    <Dialog
      open={open}
      onOpenChange={(nextOpen) => {
        if (!nextOpen && isInstalling) {
          return
        }
        onOpenChange(nextOpen)
      }}
    >
      <DialogContent
        preventOutsideClose={isInstalling}
        hideCloseButton={isInstalling}
        className="data-[state=closed]:animate-none data-[state=open]:animate-none"
        overlayClassName="data-[state=open]:animate-none data-[state=closed]:animate-none"
      >
        <DialogHeader>
          <DialogTitle>安装插件</DialogTitle>
          <DialogDescription>安装 {plugin?.manifest.name}</DialogDescription>
        </DialogHeader>

        <div className="space-y-4">
          {/* 基本信息 */}
          <div>
            <p className="text-muted-foreground text-sm">
              版本:{' '}
              {isReleaseInstall ? selectedRelease?.version || '未选择' : plugin?.manifest.version}
            </p>
            <p className="text-muted-foreground text-sm">
              作者:{' '}
              {typeof plugin?.manifest.author === 'string'
                ? plugin.manifest.author
                : plugin?.manifest.author?.name}
            </p>
          </div>

          {isReleaseInstall ? (
            <div className="space-y-2">
              <label htmlFor="plugin-install-version" className="text-sm font-medium">
                安装版本
              </label>
              <Select
                value={selectedVersion || undefined}
                disabled={isInstalling}
                onValueChange={(version) => {
                  if (plugin) setReleaseSelection({ pluginId: plugin.id, version })
                }}
              >
                <SelectTrigger id="plugin-install-version">
                  <SelectValue placeholder="选择兼容版本" />
                </SelectTrigger>
                <SelectContent>
                  {releaseCatalog.versions.map((release) => (
                    <SelectItem
                      key={release.version}
                      value={release.version}
                      disabled={release.yanked || !release.compatible}
                    >
                      v{release.version}
                      {release.version === releaseCatalog.recommended_version ? '（推荐）' : ''}
                      {release.prerelease ? '（预发布）' : ''}
                      {release.yanked ? '（已撤回）' : !release.compatible ? '（不兼容）' : ''}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
              {!canInstallRelease && (
                <p className="text-destructive text-sm">请选择可用的兼容版本</p>
              )}
            </div>
          ) : (
            <>
              {/* 高级选项开关 */}
              <div className="flex items-center space-x-2">
                <Checkbox
                  id="advanced-options"
                  checked={showAdvancedOptions}
                  onCheckedChange={(checked) => setShowAdvancedOptions(checked as boolean)}
                />
                <label
                  htmlFor="advanced-options"
                  className="text-sm leading-none font-medium peer-disabled:cursor-not-allowed peer-disabled:opacity-70"
                >
                  高级选项
                </label>
              </div>

              {/* 高级选项内容 */}
              {showAdvancedOptions && (
                <div className="space-y-4 rounded-lg border p-4">
                  <div className="space-y-2">
                    {/* eslint-disable-next-line jsx-a11y/label-has-associated-control -- section heading above Tabs, not a form label */}
                    <label className="text-sm font-medium">分支选择</label>

                    <Tabs
                      value={branchInputMode}
                      onValueChange={(value) => setBranchInputMode(value as 'preset' | 'custom')}
                    >
                      <TabsList className="grid w-full grid-cols-2">
                        <TabsTrigger value="preset" className="text-xs">
                          预设分支
                        </TabsTrigger>
                        <TabsTrigger value="custom" className="text-xs">
                          自定义分支
                        </TabsTrigger>
                      </TabsList>

                      {/* 预设分支选择 */}
                      {branchInputMode === 'preset' && (
                        <div className="mt-3">
                          <Select value={selectedBranch} onValueChange={setSelectedBranch}>
                            <SelectTrigger>
                              <SelectValue placeholder="选择分支" />
                            </SelectTrigger>
                            <SelectContent>
                              <SelectItem value="main">main (默认)</SelectItem>
                              <SelectItem value="master">master</SelectItem>
                              <SelectItem value="dev">dev (开发版)</SelectItem>
                              <SelectItem value="develop">develop</SelectItem>
                              <SelectItem value="beta">beta (测试版)</SelectItem>
                              <SelectItem value="stable">stable (稳定版)</SelectItem>
                            </SelectContent>
                          </Select>
                        </div>
                      )}

                      {/* 自定义分支输入 */}
                      {branchInputMode === 'custom' && (
                        <div className="mt-3 space-y-2">
                          <input
                            type="text"
                            className="border-input bg-background ring-offset-background placeholder:text-muted-foreground focus-visible:ring-ring flex h-10 w-full rounded-md border px-3 py-2 text-sm file:border-0 file:bg-transparent file:text-sm file:font-medium focus-visible:ring-2 focus-visible:ring-offset-2 focus-visible:outline-none disabled:cursor-not-allowed disabled:opacity-50"
                            placeholder="输入分支名称，例如: feature/new-feature"
                            value={customBranch}
                            onChange={(e) => setCustomBranch(e.target.value)}
                          />
                          <p className="text-muted-foreground text-xs">
                            输入 Git 分支名称、标签或提交哈希
                          </p>
                        </div>
                      )}
                    </Tabs>
                  </div>
                </div>
              )}

              {!showAdvancedOptions && (
                <p className="text-muted-foreground text-sm">将从默认分支 (main) 安装插件</p>
              )}
            </>
          )}

          {displayedProgress && (
            <div
              className={`space-y-3 rounded-lg border p-3 ${
                displayedProgress.stage === 'success'
                  ? 'border-green-200 bg-green-50 dark:border-green-900 dark:bg-green-950/20'
                  : displayedProgress.stage === 'error'
                    ? 'border-red-200 bg-red-50 dark:border-red-900 dark:bg-red-950/20'
                    : 'bg-muted/50'
              }`}
            >
              <div className="flex items-center justify-between gap-3">
                <div className="flex min-w-0 items-center gap-2">
                  {displayedProgress.stage === 'loading' ? (
                    <Loader2 className="h-4 w-4 shrink-0 animate-spin" />
                  ) : displayedProgress.stage === 'success' ? (
                    <CheckCircle2 className="h-4 w-4 shrink-0 text-green-600" />
                  ) : (
                    <AlertCircle className="h-4 w-4 shrink-0 text-red-600" />
                  )}
                  <span
                    className={`text-sm font-medium ${
                      displayedProgress.stage === 'success'
                        ? 'text-green-700 dark:text-green-300'
                        : displayedProgress.stage === 'error'
                          ? 'text-red-700 dark:text-red-300'
                          : ''
                    }`}
                  >
                    {displayedProgress.stage === 'loading' && '正在安装'}
                    {displayedProgress.stage === 'success' && '安装完成'}
                    {displayedProgress.stage === 'error' && '安装失败'}
                  </span>
                </div>
                {displayedProgress.stage !== 'error' && (
                  <span
                    className={`shrink-0 text-sm font-medium ${
                      displayedProgress.stage === 'success'
                        ? 'text-green-700 dark:text-green-300'
                        : ''
                    }`}
                  >
                    {displayedProgress.progress}%
                  </span>
                )}
              </div>
              {displayedProgress.stage !== 'error' && (
                <Progress
                  value={displayedProgress.progress}
                  className={`h-2 ${displayedProgress.stage === 'success' ? '[&>div]:bg-green-500' : ''}`}
                />
              )}
              <p
                className={`text-sm break-words ${
                  displayedProgress.stage === 'success'
                    ? 'text-green-600 dark:text-green-400'
                    : displayedProgress.stage === 'error'
                      ? 'text-red-600 dark:text-red-400'
                      : 'text-muted-foreground'
                }`}
              >
                {displayedProgress.stage === 'error'
                  ? displayedProgress.error || displayedProgress.message || '操作失败'
                  : displayedProgress.message}
              </p>
              <div className="text-muted-foreground grid grid-cols-2 gap-2 text-xs">
                <div>插件 ID：{displayedProgress.plugin_id || plugin?.id}</div>
                <div>分支：{branchInputMode === 'custom' ? customBranch : selectedBranch}</div>
              </div>
              {progressDetail && (
                <div className="text-muted-foreground text-xs break-words">{progressDetail}</div>
              )}
            </div>
          )}
        </div>

        <DialogFooter>
          <Button variant="outline" onClick={() => onOpenChange(false)} disabled={isInstalling}>
            {installFinished ? '关闭' : '取消'}
          </Button>
          {displayedProgress?.stage === 'error' && (
            <Button variant="outline" onClick={() => setSourceSettingsOpen(true)}>
              打开下载源设置
            </Button>
          )}
          {displayedProgress?.stage !== 'success' && (
            <Button
              onClick={handleInstall}
              disabled={isInstalling || (isReleaseInstall && !canInstallRelease)}
            >
              {isInstalling ? (
                <Loader2 className="mr-2 h-4 w-4 animate-spin" />
              ) : (
                <Download className="mr-2 h-4 w-4" />
              )}
              {isInstalling ? '安装中' : displayedProgress?.stage === 'error' ? '重试' : '安装'}
            </Button>
          )}
        </DialogFooter>
        {sourceSettingsOpen && (
          <PluginSettingsDialog
            onDependenciesChanged={onDependenciesChanged}
            onClose={() => setSourceSettingsOpen(false)}
            onSaved={() => setSourceSettingsOpen(false)}
          />
        )}
      </DialogContent>
    </Dialog>
  )
}
