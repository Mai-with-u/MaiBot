/**
 * ProfileSearchPanel —— 记忆查询 → 「人物画像」子视图。
 *
 * 只负责检索与查看：查询卡与人物列表占据整行，精确/模糊两种查询方式合成一个切换按钮，
 * 切换时输入区做纵向滚动过渡；点击候选项从右侧滑入画像详情覆盖面板（快照文本、
 * 覆写与自动画像切换、原始响应），详情不再常驻占位。
 * 支撑证据的纠错、别名维护、画像覆写属于检修动作，在记忆检修的 ProfileMaintenancePanel。
 */
import { ArrowLeftRight, ChevronDown, Loader2, RefreshCw, Search, UserRound } from 'lucide-react'
import { AnimatePresence, motion } from 'motion/react'
import { memo, type ReactNode } from 'react'

import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardHeader } from '@/components/ui/card'
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from '@/components/ui/collapsible'
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { PillNav } from '@/components/ui/pill-nav'
import { ScrollArea } from '@/components/ui/scroll-area'
import { Textarea } from '@/components/ui/textarea'
import { ThinkingIllustration } from '@/components/ui/thinking-illustration'
import { useMotion } from '@/lib/motion'
import { cn } from '@/lib/utils'

import { describeProfileIdentity, formatMemoryTime } from '../profile-utils'
import type { UseMemoryProfileConsoleResult } from '../hooks/useMemoryProfileConsole'

export interface ProfileSearchPanelProps {
  profile: UseMemoryProfileConsoleResult
  searchModeTabs?: ReactNode
}

export const ProfileSearchPanel = memo(function ProfileSearchPanel({
  profile,
  searchModeTabs,
}: ProfileSearchPanelProps) {
  const {
    queryMode,
    setQueryMode,
    queryPlatform,
    setQueryPlatform,
    queryUserId,
    setQueryUserId,
    queryKeyword,
    setQueryKeyword,
    submitQuery,
    loadProfiles,
    loading,
    querying,
    profileListMode,
    profiles,
    selectProfile,
    selectedPersonId,
    selectedProfile,
    queryResult,
    currentProfileEvidence,
    displayedProfileText,
    showAutoProfile,
    setShowAutoProfile,
    showRawProfilePayload,
    setShowRawProfilePayload,
    detailOpen,
    setDetailOpen,
  } = profile
  // 跟随统一动效配置：关闭动效或系统「减少动态效果」开启时跳过滚动过渡，直接切换
  const { enabled: motionEnabled, transitions: motionTransitions } = useMotion()

  const detailPersonLabel =
    selectedProfile?.person_name || selectedPersonId || String(queryResult?.person_id ?? '')

  return (
    <div className="flex min-h-0 flex-1 flex-col gap-2 overflow-hidden">
      {/* 查询栏放在列表卡之外（与文字记录一致），滚动时列表边框不会被带走 */}
      <div className="shrink-0 space-y-3">
        {/* 精确/模糊合成一个无文字切换按钮，放在输入框同一行末尾；
              点一次换成另一种，再点一次换回来。
              切换效果是纵向滚动：输入区在 overflow-hidden 的窗口里滚动，不做淡入淡出。
              popLayout 让退场内容立刻脱离文档流，容器高度由新内容决定，不会先塌再长。 */}
        {/* 精确/模糊合成一个无文字切换按钮：按钮固定在行尾不参与滚动，
              只有左侧输入区在 overflow-hidden 的窗口里纵向滚动。
              popLayout 让退场内容脱离文档流，容器高度始终由新内容决定，不会先塌再长。 */}
        <form
          className="flex min-w-0 flex-wrap items-center gap-3"
          onSubmit={(event) => {
            event.preventDefault()
            void submitQuery()
          }}
        >
          {searchModeTabs}
          <div className="relative min-w-[12rem] flex-1 overflow-hidden">
            <AnimatePresence initial={false} mode="popLayout">
              <motion.div
                key={queryMode}
                className="flex w-full items-end gap-3"
                initial={motionEnabled ? { y: '100%' } : false}
                animate={{ y: 0 }}
                exit={motionEnabled ? { y: '-100%' } : undefined}
                transition={motionTransitions.normal}
              >
                {queryMode === 'exact' ? (
                  <>
                    {/* 平台 + 账号两个定位条件；匹配到的人物直接看下方结果列表 */}
                    <div className="min-w-0 flex-1">
                      <Label htmlFor="profile-platform" className="sr-only">
                        平台
                      </Label>
                      <Input
                        id="profile-platform"
                        className="h-9"
                        value={queryPlatform}
                        onChange={(event) => setQueryPlatform(event.target.value)}
                        placeholder="例如 qq、telegram、webui"
                      />
                    </div>
                    <div className="min-w-0 flex-1">
                      <Label htmlFor="profile-user-id" className="sr-only">
                        用户账号
                      </Label>
                      <Input
                        id="profile-user-id"
                        className="h-9"
                        value={queryUserId}
                        onChange={(event) => setQueryUserId(event.target.value)}
                        placeholder="输入平台侧 user_id"
                      />
                    </div>
                  </>
                ) : (
                  <div className="relative min-w-0 flex-1">
                    {/* 关键词由后端解析：姓名、平台昵称、群名片与 person_id 都走这一个入口 */}
                    <Label htmlFor="profile-keyword" className="sr-only">
                      人物关键词
                    </Label>
                    <Search className="text-muted-foreground pointer-events-none absolute top-1/2 left-3 h-4 w-4 -translate-y-1/2" />
                    <Input
                      id="profile-keyword"
                      className="h-9 pl-9"
                      value={queryKeyword}
                      onChange={(event) => setQueryKeyword(event.target.value)}
                      placeholder="人物名称、群名片或 person_id"
                    />
                  </div>
                )}
              </motion.div>
            </AnimatePresence>
          </div>
          <Button
            type="button"
            variant="outline"
            size="icon"
            className="h-9 w-9 shrink-0"
            aria-label={queryMode === 'exact' ? '切换为模糊查询' : '切换为精确查询'}
            title={
              queryMode === 'exact'
                ? '当前精确查询（按平台与用户账号定位），点击切换为模糊查询'
                : '当前模糊查询（按关键词检索），点击切换为精确查询'
            }
            onClick={() => setQueryMode(queryMode === 'exact' ? 'fuzzy' : 'exact')}
          >
            <ArrowLeftRight className="h-4 w-4" />
          </Button>
          <div className="flex shrink-0 flex-wrap items-end gap-2">
            <Button type="submit" className="h-9" disabled={querying}>
              <Search className="mr-2 h-4 w-4" />
              查询
            </Button>
            <Button
              type="button"
              size="icon"
              className="h-9 w-9"
              title="查看画像库"
              aria-label="查看画像库"
              onClick={() => void loadProfiles()}
              disabled={loading}
            >
              <RefreshCw className={cn('h-4 w-4', loading && 'animate-spin')} />
            </Button>
          </div>
        </form>

        {querying ? (
          <div className="text-muted-foreground flex items-center gap-2 text-sm">
            <Loader2 className="h-4 w-4 animate-spin" />
            正在查询人物画像
          </div>
        ) : null}
      </div>

      <Card className="flex min-h-0 flex-1 flex-col overflow-hidden">
        <CardHeader className="mb-0! shrink-0 flex-row items-center justify-end space-y-0 border-b-0! shadow-none!">
          <span className="text-muted-foreground text-xs">人物画像 {profiles.length}</span>
        </CardHeader>
        <div className="flex min-h-0 flex-1 flex-col px-3 pb-3 sm:px-4 sm:pb-4">
          <ScrollArea
            aria-label="人物画像列表"
            data-memory-delete-screen="true"
            className="bg-background h-[60dvh] min-h-0 flex-none rounded-lg border lg:h-auto lg:flex-1"
          >
            <CardContent className="space-y-2 border-0! pt-3 shadow-none!">
              {loading ? (
                <div className="text-muted-foreground flex h-40 items-center justify-center text-sm">
                  <ThinkingIllustration size="sm" className="mx-auto" />
                </div>
              ) : profiles.length > 0 ? (
                profiles.map((item) => (
                  <button
                    key={item.person_id}
                    type="button"
                    data-memory-record-row="true"
                    data-profile-person-row="true"
                    className={cn(
                      'hover:bg-muted/60 focus-visible:ring-ring flex w-full min-w-0 items-start gap-3 rounded-md border px-3 py-2.5 text-left transition focus-visible:ring-2 focus-visible:outline-none',
                      selectedPersonId === item.person_id && 'bg-primary/5'
                    )}
                    onClick={() => selectProfile(item.person_id)}
                  >
                    <span className="mt-0.5 flex w-12 flex-none flex-col items-center gap-1">
                      <span className="bg-muted flex h-7 w-7 items-center justify-center rounded-md">
                        <UserRound className="h-3.5 w-3.5" />
                      </span>
                      <span className="text-muted-foreground text-xs font-medium whitespace-nowrap">
                        画像
                      </span>
                    </span>
                    <span className="min-w-0 flex-1">
                      <span className="block text-sm font-medium break-words">
                        {item.person_name || item.person_id}
                      </span>
                      {describeProfileIdentity(item).length > 0 ? (
                        <span className="text-muted-foreground mt-1 line-clamp-2 block text-xs leading-relaxed">
                          {describeProfileIdentity(item).join(' · ')}
                        </span>
                      ) : null}
                      <span className="text-muted-foreground mt-1.5 flex flex-wrap items-center gap-x-2 gap-y-1 text-xs">
                        <span>版本 {Number(item.profile_version ?? 0)}</span>
                        <span>{formatMemoryTime(item.updated_at)}</span>
                        {item.has_manual_override ? (
                          <Badge variant="secondary">画像覆写</Badge>
                        ) : null}
                        {item.source_note && !item.source_note.startsWith('sdk_memory_kernel.') ? (
                          <Badge variant="outline">{item.source_note}</Badge>
                        ) : null}
                      </span>
                    </span>
                  </button>
                ))
              ) : (
                <div className="text-muted-foreground flex h-40 items-center justify-center text-sm">
                  {profileListMode === 'search' ? '没有匹配的人物画像' : '还没有人物画像快照'}
                </div>
              )}
            </CardContent>
          </ScrollArea>
        </div>
      </Card>

      {/* 画像详情从右侧滑入覆盖页面，关闭后保留列表的选择与滚动位置。 */}
      <Dialog modal={false} open={detailOpen} onOpenChange={setDetailOpen}>
        <DialogContent
          side="right"
          hideOverlay
          className="[--dialog-width:36rem]"
          onInteractOutside={(event) => {
            // 焦点移出不关闭非模态浮层，否则先点卡片再切换人物会先关闭、再重新播放入场动画。
            // 点击另一人物时直接切换详情；其他外部点击保持默认的关闭行为。
            const originalEvent = event.detail.originalEvent
            const target = originalEvent.target
            if (
              originalEvent.type === 'focusin' ||
              (target instanceof Element && target.closest('[data-profile-person-row="true"]'))
            ) {
              event.preventDefault()
            }
          }}
        >
          <DialogHeader className="space-y-1 pr-6 text-left">
            <DialogTitle className="text-sm">画像详情</DialogTitle>
            <DialogDescription>
              {detailPersonLabel
                ? `当前展示人物：${detailPersonLabel}`
                : '展示当前快照、查询结果、支撑证据和原始响应。'}
            </DialogDescription>
          </DialogHeader>
          <DialogBody contentClassName="space-y-4">
            {querying ? (
              <div className="text-muted-foreground flex items-center gap-2 text-sm">
                <Loader2 className="h-4 w-4 animate-spin" />
                正在查询人物画像
              </div>
            ) : null}
            {selectedProfile || queryResult ? (
              <>
                <div className="flex flex-wrap gap-2">
                  <Badge variant="outline">
                    {selectedPersonId || String(queryResult?.person_id ?? '未选择')}
                  </Badge>
                  {selectedProfile?.expires_at ? (
                    <Badge variant="secondary">
                      过期时间 {formatMemoryTime(selectedProfile.expires_at)}
                    </Badge>
                  ) : null}
                  {currentProfileEvidence?.has_manual_override ? (
                    <Badge variant="secondary">当前展示使用画像覆写</Badge>
                  ) : null}
                </div>
                {currentProfileEvidence?.has_manual_override ? (
                  <PillNav<'override' | 'auto'>
                    variant="segmented"
                    size="xs"
                    ariaLabel="画像来源"
                    value={showAutoProfile ? 'auto' : 'override'}
                    onChange={(mode) => setShowAutoProfile(mode === 'auto')}
                    options={[
                      { value: 'override', label: '画像覆写' },
                      { value: 'auto', label: '自动画像' },
                    ]}
                  />
                ) : null}
                <Textarea
                  value={displayedProfileText}
                  readOnly
                  className="min-h-[180px]"
                  placeholder="当前没有画像文本"
                />
                <div className="text-muted-foreground text-sm">
                  待确认事实{' '}
                  {currentProfileEvidence?.uncertain_fact_count ??
                    queryResult?.uncertain_fact_count ??
                    0}{' '}
                  条；画像正文只展示摘要。
                </div>

                {/* 证据纠错与刷新属于检修动作，已移到记忆检修 → 画像维护 */}
                <div className="text-muted-foreground rounded-lg border border-dashed px-3 py-2 text-xs">
                  支撑证据 {currentProfileEvidence?.evidence_count ?? 0} 条；纠错与刷新入口在
                  「记忆检修 → 画像维护」。
                </div>

                <Collapsible
                  open={showRawProfilePayload}
                  onOpenChange={setShowRawProfilePayload}
                  className="bg-muted/10 rounded-lg border"
                >
                  <CollapsibleTrigger asChild>
                    <Button variant="ghost" className="flex h-10 w-full justify-between px-3">
                      <span>原始响应 JSON</span>
                      <ChevronDown
                        className={cn(
                          'h-4 w-4 transition-transform',
                          showRawProfilePayload && 'rotate-180'
                        )}
                      />
                    </Button>
                  </CollapsibleTrigger>
                  <CollapsibleContent className="border-t">
                    <pre className="max-h-72 overflow-auto p-3 text-xs break-words whitespace-pre-wrap">
                      {JSON.stringify(
                        currentProfileEvidence ?? queryResult ?? selectedProfile ?? {},
                        null,
                        2
                      )}
                    </pre>
                  </CollapsibleContent>
                </Collapsible>
              </>
            ) : (
              <div className="bg-muted/20 text-muted-foreground rounded-lg border border-dashed p-6 text-center text-sm">
                选择一个人物或执行查询后查看详情。
              </div>
            )}
          </DialogBody>
        </DialogContent>
      </Dialog>
    </div>
  )
})
