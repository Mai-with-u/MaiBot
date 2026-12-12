import { ShieldAlert } from 'lucide-react'
import { useTranslation } from 'react-i18next'

import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { type AgentPendingPermission, type AgentPermissionDecision } from '@/lib/agent-api'

interface AgentPermissionCardsProps {
  permissions: AgentPendingPermission[]
  disabled?: boolean
  busyRequestIds?: ReadonlySet<string>
  resolveScopeLabel: (scopeKey: string, chatName: string) => string
  onRespond: (requestId: string, decision: AgentPermissionDecision, optionId?: string) => void
}

const VALID_DECISIONS = new Set<AgentPermissionDecision>([
  'allow_once',
  'allow_always',
  'reject_once',
  'reject_always',
])

export function AgentPermissionCards({
  permissions,
  disabled = false,
  busyRequestIds,
  resolveScopeLabel,
  onRespond,
}: AgentPermissionCardsProps) {
  const { t } = useTranslation()

  if (permissions.length === 0) return null

  const decisionLabel = (kind: AgentPermissionDecision): string => {
    if (kind === 'allow_once') return t('chat.agent.allowOnce')
    if (kind === 'allow_always') return t('chat.agent.allowAlways')
    if (kind === 'reject_always') return t('chat.agent.rejectAlways')
    return t('chat.agent.rejectOnce')
  }

  return (
    <div
      role="region"
      aria-label={t('chat.agent.permissionRequests')}
      className="space-y-2"
    >
      {permissions.map((perm) => {
        const label = resolveScopeLabel(perm.scope_key, perm.chat_name)
        const supportedOptions = perm.options.filter(
          (opt): opt is { option_id: string; kind: AgentPermissionDecision; name: string } =>
            Boolean(opt.option_id) && VALID_DECISIONS.has(opt.kind as AgentPermissionDecision)
        )
        const hasNonPersistentReject = supportedOptions.some((opt) => opt.kind === 'reject_once')
        const cardBusy = Boolean(disabled || busyRequestIds?.has(perm.request_id))
        let primaryAssigned = false
        return (
          <div
            key={perm.request_id}
            data-agent-permission={perm.request_id}
            className="rounded-lg border border-amber-500/40 bg-amber-500/5 px-3 py-2.5 text-xs"
          >
            <div className="flex flex-wrap items-center gap-2">
              <ShieldAlert aria-hidden="true" className="size-4 shrink-0 text-amber-500" />
              <span className="font-medium">{t('chat.agent.permissionTitle')}</span>
              <Badge variant="outline">{label}</Badge>
              <Badge variant="secondary" className="font-mono text-[11px]">
                {perm.tool_kind}
              </Badge>
              {(perm.within_workspace === false || perm.paths_unknown) && (
                <Badge variant="destructive" className="text-[11px]">
                  {t('chat.agent.outsideWorkspace')}
                </Badge>
              )}
              <span className="min-w-0 flex-1 truncate font-medium">{perm.title}</span>
            </div>
            {perm.detail && (
              <p className="text-muted-foreground mt-1.5 break-all font-mono text-[11px]">
                {perm.detail}
              </p>
            )}
            {perm.changed_paths.length > 0 && (
              <p className="text-muted-foreground mt-1 truncate font-mono text-[11px]">
                {perm.changed_paths.slice(0, 4).join(', ')}
                {perm.changed_paths.length > 4
                  ? ` (+${perm.changed_paths.length - 4})`
                  : ''}
              </p>
            )}
            <div className="mt-2 flex flex-wrap items-center gap-2">
              {supportedOptions.map((opt) => {
                const isAllow = opt.kind === 'allow_once' || opt.kind === 'allow_always'
                const usePrimary = isAllow && !primaryAssigned
                if (usePrimary) primaryAssigned = true
                const baseLabel = decisionLabel(opt.kind)
                const showName = Boolean(opt.name && opt.name !== opt.kind)
                return (
                  <Button
                    key={opt.option_id}
                    type="button"
                    size="sm"
                    variant={usePrimary ? 'default' : 'outline'}
                    disabled={cardBusy}
                    title={opt.name || opt.kind}
                    onClick={() => onRespond(perm.request_id, opt.kind, opt.option_id)}
                  >
                    {baseLabel}
                    {showName ? ` (${opt.name})` : ''}
                  </Button>
                )
              })}
              {!hasNonPersistentReject && (
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  disabled={cardBusy}
                  onClick={() => onRespond(perm.request_id, 'reject_once')}
                >
                  {t('chat.agent.rejectOnce')}
                </Button>
              )}
            </div>
          </div>
        )
      })}
    </div>
  )
}
