import { useTranslation } from 'react-i18next'

import { BotUnavailable } from '@/components/bot-unavailable'
import { useAuthGuard } from '@/hooks/use-auth'
import { canOpenBotPage, useHostRuntime } from '@/host/state'

import { AnnualReportPage } from './index'

/**
 * 2026 年度总结独立全屏入口：不挂载侧边栏和顶栏，仅保留认证守卫与 Bot 运行态检查。
 */
export function AnnualReportStandalonePage() {
  const { t } = useTranslation()
  const { checking } = useAuthGuard()
  const runtime = useHostRuntime()

  if (checking) {
    return (
      <div className="flex min-h-dvh w-full items-center justify-center bg-[#0a0a0a] text-sm text-[#9a9a9a]">
        {t('common.loading', { defaultValue: '正在加载...' })}
      </div>
    )
  }

  if (!canOpenBotPage('/annual-report', runtime)) {
    return (
      <div className="bg-background flex min-h-dvh w-full items-center justify-center p-4">
        <BotUnavailable />
      </div>
    )
  }

  return (
    <main
      id="main-content"
      data-dashboard-shell="annual-report"
      data-dashboard-main="true"
      tabIndex={-1}
      className="min-h-dvh w-full outline-none"
    >
      <AnnualReportPage />
    </main>
  )
}
