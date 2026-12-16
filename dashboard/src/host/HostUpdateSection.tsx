import { useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { Alert, AlertDescription } from '@/components/ui/alert'
import {
  Card,
  CardContent,
  CardDescription,
  CardFooter,
  CardHeader,
  CardTitle,
} from '@/components/ui/card'
import { Button } from '@/components/ui/button'
import { applyHostUpdate, checkHostUpdate, getHostUpdate } from './api'
import type { HostUpdateCheck, HostUpdateStatus } from './api'

interface RestartingUpdate {
  previousFinishedAt: number | null | undefined
  targetCommit: string
}

function isHostUpdateCompleted(
  result: HostUpdateStatus,
  restarting: RestartingUpdate
): boolean {
  if (
    restarting.previousFinishedAt !== undefined &&
    result.last_result !== null &&
    result.last_result.finished_at !== restarting.previousFinishedAt
  ) {
    return true
  }
  if (!restarting.targetCommit) {
    return false
  }
  return (
    result.local.commit === restarting.targetCommit ||
    result.last_result?.to_commit === restarting.targetCommit ||
    result.last_result?.to_version === restarting.targetCommit
  )
}

export function HostUpdateSection() {
  const { t, i18n } = useTranslation()
  const [status, setStatus] = useState<HostUpdateStatus | null>(null)
  const [check, setCheck] = useState<HostUpdateCheck | null>(null)
  const [busy, setBusy] = useState(false)
  const [restarting, setRestarting] = useState<RestartingUpdate | null>(null)
  const [error, setError] = useState('')
  useEffect(() => {
    let active = true
    const refresh = async () => {
      try {
        const result = await getHostUpdate()
        if (!active) return
        setStatus(result)
        setError('')
        if (restarting && isHostUpdateCompleted(result, restarting)) {
          setRestarting(null)
          setCheck(null)
        }
      } catch (reason) {
        if (active && !restarting) setError(String(reason))
      }
    }
    void refresh()
    const timer = restarting ? setInterval(() => void refresh(), 5000) : undefined
    return () => {
      active = false
      clearInterval(timer)
    }
  }, [restarting])
  async function run(apply: boolean) {
    setBusy(true)
    setError('')
    let updateRequested = false
    try {
      if (apply && check?.latest_commit) {
        const baseline = status ?? (await getHostUpdate().catch(() => null))
        const previousFinishedAt = baseline ? (baseline.last_result?.finished_at ?? null) : undefined
        await applyHostUpdate(check.latest_commit)
        updateRequested = true
        setRestarting({ previousFinishedAt, targetCommit: check.latest_commit })
      } else setCheck(await checkHostUpdate())
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason))
    } finally {
      if (!updateRequested) {
        try {
          setStatus(await getHostUpdate())
        } catch (reason) {
          setError(
            (current) => current || (reason instanceof Error ? reason.message : String(reason))
          )
        }
      }
      setBusy(false)
    }
  }
  return (
    <Card>
      <CardHeader>
        <CardTitle>{t('hostOperations.update')}</CardTitle>
        <CardDescription>{t('hostOperations.updateHint')}</CardDescription>
      </CardHeader>
      <CardContent className="space-y-3">
        {status && (
          <p className="text-sm">
            {status.local.version}
            {check?.latest_version && ` → ${check.latest_version}`}
          </p>
        )}
        {check?.latest_commit && (
          <code className="block text-xs break-all">{check.latest_commit}</code>
        )}
        {check?.blocker_messages.map((message) => (
          <Alert key={message}>
            <AlertDescription>{message}</AlertDescription>
          </Alert>
        ))}
        {check && !check.can_apply && !check.blocker_messages.length && (
          <p className="text-sm">{t('hostOperations.current')}</p>
        )}
        {!restarting && status?.last_result && (
          <div role="status" className="space-y-1 text-sm">
            <p className="text-muted-foreground">
              {t('hostOperations.lastUpdateTime', {
                started: new Date(status.last_result.started_at * 1000).toLocaleString(
                  i18n.language
                ),
                finished: new Date(status.last_result.finished_at * 1000).toLocaleString(
                  i18n.language
                ),
              })}
            </p>
            <p>
              {status.last_result.success
                ? t('hostOperations.updated')
                : `${status.last_result.error} ${status.last_result.rollback_error}`}
            </p>
          </div>
        )}
        {error && (
          <Alert variant="destructive">
            <AlertDescription>{error}</AlertDescription>
          </Alert>
        )}
        {restarting !== null && <p role="status">{t('hostOperations.restarting')}</p>}
      </CardContent>
      <CardFooter className="flex-wrap gap-2">
        <Button
          variant="outline"
          disabled={busy || restarting !== null || status?.busy}
          onClick={() => void run(false)}
        >
          {t(busy ? 'hostOperations.working' : 'hostOperations.check')}
        </Button>
        {check?.can_apply && (
          <Button
            disabled={busy || restarting !== null || status?.busy}
            onClick={() => void run(true)}
          >
            {t('hostOperations.apply')}
          </Button>
        )}
      </CardFooter>
    </Card>
  )
}
