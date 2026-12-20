/**
 * 重启遮罩层组件
 *
 * 挂载于应用顶层 RestartProvider 内，用于显示重启状态并阻止用户操作。
 */

import { createPortal } from 'react-dom'
import { useTranslation } from 'react-i18next'
import { AlertCircle, CheckCircle2, Loader2, RefreshCw, RotateCcw } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { useRestart, type RestartStatus } from '@/lib/restart-context'

interface StatusConfig {
  icon: React.ReactNode
  title: string
  description: string
  tip: string
}

const getStatusConfig = (
  status: RestartStatus,
  checkAttempts: number,
  maxAttempts: number,
  t: (key: string, opts?: Record<string, unknown>) => string
): StatusConfig => {
  const configs: Record<RestartStatus, StatusConfig> = {
    idle: {
      icon: null,
      title: '',
      description: '',
      tip: '',
    },
    restarting: {
      icon: <Loader2 className="text-primary h-16 w-16 animate-spin" />,
      title: t('restart.restarting'),
      description: t('restart.restartingDesc'),
      tip: t('restart.restartingTip'),
    },
    checking: {
      icon: <Loader2 className="text-primary h-16 w-16 animate-spin" />,
      title: t('restart.checking'),
      description: t('restart.checkingDesc', { current: checkAttempts, max: maxAttempts }),
      tip: t('restart.checkingTip'),
    },
    success: {
      icon: <CheckCircle2 className="h-16 w-16 text-green-500" />,
      title: t('restart.success'),
      description: t('restart.successDesc'),
      tip: t('restart.successTip'),
    },
    failed: {
      icon: <AlertCircle className="text-destructive h-16 w-16" />,
      title: t('restart.failed'),
      description: t('restart.failedDesc'),
      tip: t('restart.failedTip'),
    },
  }
  return configs[status]
}

function formatTime(seconds: number): string {
  const mins = Math.floor(seconds / 60)
  const secs = seconds % 60
  return `${mins}:${secs.toString().padStart(2, '0')}`
}

export function RestartOverlay() {
  const { state, isRestarting, retryHealthCheck } = useRestart()
  const { t } = useTranslation()

  if (!isRestarting) return null

  const { status, elapsedTime, checkAttempts, maxAttempts } = state
  const config = getStatusConfig(status, checkAttempts, maxAttempts, t)

  // 避开页面动画容器的 transform 和滚动裁剪，让遮罩始终相对视口定位。
  return createPortal(
    <div className="bg-background/95 fixed inset-0 z-50 flex items-center justify-center backdrop-blur-sm">
      <BackgroundAnimation />

      <div className="relative z-10 mx-4 w-full max-w-md space-y-8">
        {/* 图标和状态 */}
        <div className="flex flex-col items-center space-y-4">
          <div className="relative">
            {config.icon}
            {/* 脉冲动画 */}
            {(status === 'restarting' || status === 'checking') && (
              <div className="bg-primary/20 absolute inset-0 animate-ping rounded-full" />
            )}
          </div>
          <h2 className="text-2xl font-bold">{config.title}</h2>
          <p className="text-muted-foreground text-center">{config.description}</p>
          {status !== 'failed' && status !== 'idle' && (
            <p className="text-muted-foreground text-sm tabular-nums">
              {t('restart.elapsed')} {formatTime(elapsedTime)}
            </p>
          )}
        </div>

        {/* 提示信息 */}
        <div className="bg-muted/50 rounded-lg p-4">
          <p className="text-muted-foreground text-sm">{config.tip}</p>
        </div>

        {/* 失败时的操作按钮 */}
        {status === 'failed' && (
          <div className="flex gap-2">
            <Button onClick={() => window.location.reload()} variant="default" className="flex-1">
              <RefreshCw className="mr-2 h-4 w-4" />
              {t('restart.refreshPage')}
            </Button>
            <Button onClick={retryHealthCheck} variant="secondary" className="flex-1">
              <RotateCcw className="mr-2 h-4 w-4" />
              {t('restart.retryCheck')}
            </Button>
          </div>
        )}
      </div>
    </div>,
    document.body
  )
}

function BackgroundAnimation() {
  return (
    <div className="pointer-events-none absolute inset-0 overflow-hidden">
      {/* 渐变圆环 */}
      <div className="absolute top-1/2 left-1/2 h-[600px] w-[600px] -translate-x-1/2 -translate-y-1/2">
        <div className="border-primary/10 absolute inset-0 animate-[ping_3s_ease-in-out_infinite] rounded-full border" />
        <div className="border-primary/10 absolute inset-8 animate-[ping_3s_ease-in-out_infinite_0.5s] rounded-full border" />
        <div className="border-primary/10 absolute inset-16 animate-[ping_3s_ease-in-out_infinite_1s] rounded-full border" />
      </div>

      {/* 浮动粒子 */}
      <div className="bg-primary/20 absolute top-1/4 left-1/4 h-2 w-2 animate-bounce rounded-full" />
      <div className="bg-primary/15 absolute top-3/4 right-1/4 h-3 w-3 animate-bounce rounded-full delay-150" />
      <div className="bg-primary/20 absolute top-1/2 right-1/3 h-2 w-2 animate-bounce rounded-full delay-300" />
    </div>
  )
}
