import { useEffect, useState } from 'react'
import { USER_DATA_MIGRATION_ENABLED } from '@/lib/release-features'
import { BotUnavailable } from '@/components/bot-unavailable'
import { UserDataInjection } from '@/components/user-data-injection'
import { useHostRuntime } from '@/host/state'
import { useNavigate, useSearch } from '@tanstack/react-router'
import { useTranslation } from 'react-i18next'

import { ScrollArea } from '@/components/ui/scroll-area'
import { Separator } from '@/components/ui/separator'
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { useFeatureFlags } from '@/hooks/use-feature-flags'
import { DataTransferWorkspace } from '@/routes/data-transfer/DataTransferWorkspace'
import { useDataTransfer } from '@/routes/data-transfer/useDataTransfer'
import { ChatMigrationWorkspace } from '@/routes/data-transfer/ChatMigrationWorkspace'
import { FilesPage } from '@/routes/files'
import { LocalCacheTab } from '@/routes/settings/LocalCacheTab'

export function DataTransferPage() {
  const runtime = useHostRuntime()
  return (
    <BotDataTransferPage
      key={runtime.selected_bot_id}
      botAvailable={!runtime.host || runtime.selected_bot_running}
    />
  )
}

function BotDataTransferPage({ botAvailable }: { botAvailable: boolean }) {
  const { t } = useTranslation()
  const {
    tab = 'transfer',
    source,
    target,
    fromMapping,
  } = useSearch({ from: '/protected/data-transfer' })
  const navigate = useNavigate()
  const { flags } = useFeatureFlags()
  const viewModel = useDataTransfer()
  const [cacheOpen, setCacheOpen] = useState(
    () => typeof window !== 'undefined' && window.location.hash === '#local-cache'
  )
  const [hasOpenedLocalCache, setHasOpenedLocalCache] = useState(cacheOpen)

  useEffect(() => {
    const syncHashOpen = () => {
      if (window.location.hash === '#local-cache') {
        setCacheOpen(true)
        setHasOpenedLocalCache(true)
      }
    }
    syncHashOpen()
    window.addEventListener('hashchange', syncHashOpen)
    window.addEventListener('popstate', syncHashOpen)
    return () => {
      window.removeEventListener('hashchange', syncHashOpen)
      window.removeEventListener('popstate', syncHashOpen)
    }
  }, [tab])

  if (!botAvailable && tab !== 'transfer') return <BotUnavailable />

  const pageTabs = (
    <TabsList aria-label={t('sidebar.menu.dataTransfer')} className="shrink-0">
      <TabsTrigger value="transfer">{t('dataManagement.transfer')}</TabsTrigger>
      <TabsTrigger value="chat-migration" disabled={!botAvailable}>
        聊天迁移
      </TabsTrigger>
      {USER_DATA_MIGRATION_ENABLED && (
        <TabsTrigger value="user-migration" disabled={!botAvailable}>
          用户数据灌注
        </TabsTrigger>
      )}
      {(flags?.files || tab === 'files') && (
        <TabsTrigger value="files" disabled={!botAvailable}>
          {t('files.title')}
        </TabsTrigger>
      )}
    </TabsList>
  )
  return (
    // 手机端让各子页面内容自然展开，交给工作区统一滚动。
    <ScrollArea
      className="h-full max-lg:h-auto max-lg:overflow-visible max-lg:[&>[data-dashboard-scrollbar]]:hidden"
      viewportClassName="max-lg:h-auto max-lg:!overflow-visible max-lg:overscroll-auto"
      scrollbars="vertical"
    >
      <div className="mx-auto w-full max-w-6xl space-y-6 p-4 sm:p-6">
        <Tabs
          value={tab === 'user-migration' && !USER_DATA_MIGRATION_ENABLED ? 'transfer' : tab}
          onValueChange={(value) => {
            if (
              value !== 'transfer' &&
              value !== 'files' &&
              value !== 'chat-migration' &&
              value !== 'user-migration'
            )
              return
            void navigate({
              to: '/data-transfer',
              search: { tab: value === 'transfer' ? undefined : value },
            })
          }}
          className="min-w-0"
        >
          <TabsContent
            value="transfer"
            forceMount
            className="mt-0 space-y-6 data-[state=inactive]:hidden"
          >
            <DataTransferWorkspace
              viewModel={viewModel}
              headerActions={tab === 'transfer' ? pageTabs : undefined}
            />
            {botAvailable && (
              <>
                <Separator variant="groove" />
                <details
                  id="local-cache"
                  className="group"
                  open={cacheOpen}
                  onToggle={(event) => {
                    const nextOpen = event.currentTarget.open
                    setCacheOpen(nextOpen)
                    if (nextOpen) {
                      setHasOpenedLocalCache(true)
                    }
                  }}
                >
                  <summary className="cursor-pointer py-2 text-sm font-medium">
                    本地缓存管理
                  </summary>
                  <div className="pt-4">
                    {tab === 'transfer' && hasOpenedLocalCache ? <LocalCacheTab /> : null}
                  </div>
                </details>
              </>
            )}
          </TabsContent>
          <TabsContent value="chat-migration" className="mt-0">
            <ChatMigrationWorkspace headerActions={pageTabs} />
          </TabsContent>
          {USER_DATA_MIGRATION_ENABLED && (
            <TabsContent value="user-migration" className="mt-0 space-y-4">
              {pageTabs}
              <UserDataInjection
                initialSource={source}
                initialTarget={target}
                fromMapping={fromMapping}
              />
            </TabsContent>
          )}
          <TabsContent value="files" className="mt-0">
            <FilesPage headerActions={pageTabs} />
          </TabsContent>
        </Tabs>
      </div>
    </ScrollArea>
  )
}
