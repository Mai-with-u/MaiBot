import { useTranslation } from 'react-i18next'

import type { FieldHookComponentProps } from '@/lib/field-hooks'

export function AgentConnectionSettings({ children, parentValues }: FieldHookComponentProps) {
  const { t } = useTranslation()
  return (
    <div className="space-y-3">
      {children}
      {parentValues?.connection === 'dsh' && (
        <details className="rounded-lg border p-3 text-sm">
          <summary className="cursor-pointer font-medium">{t('chat.agent.dshSetup')}</summary>
          <ol className="text-muted-foreground mt-3 list-decimal space-y-2 pl-5">
            <li>
              {t('chat.agent.dshInstall')}{' '}
              <code className="select-all">npm install -g @deepseek-ai/dsh</code>
            </li>
            <li>
              {t('chat.agent.dshModel')} <code className="select-all">dsh web</code>
            </li>
            <li>{t('chat.agent.dshEnable')}</li>
          </ol>
          <p className="text-muted-foreground mt-3">
            {t('chat.agent.dshCommand')} <code>dsh --profile acp</code>
          </p>
        </details>
      )}
      {parentValues?.connection === 'dsh_desktop' && (
        <details open className="rounded-lg border p-3 text-sm">
          <summary className="cursor-pointer font-medium">{t('chat.agent.desktopSetup')}</summary>
          <p className="text-muted-foreground mt-3">{t('chat.agent.desktopInstall')}</p>
          <code className="mt-2 block overflow-x-auto text-xs select-all">
            dsh plugin --profile desktop add
            https://github.com/SengokuCola/dsh-maibot-bridge/releases/download/v0.1.1/dsh-maibot-bridge-0.1.1.tgz
          </code>
          <p className="text-muted-foreground mt-3">{t('chat.agent.desktopConnect')}</p>
        </details>
      )}
    </div>
  )
}

export function AgentCustomArgs({ children, parentValues }: FieldHookComponentProps) {
  return parentValues?.connection === 'custom' ? children : null
}

export function AgentACPField({ children, parentValues, fieldPath }: FieldHookComponentProps) {
  if (
    parentValues?.connection === 'dsh_desktop' &&
    ['agent.acp_command', 'agent.acp_env', 'agent.session_scope', 'agent.max_chat_sessions', 'agent.max_concurrent_turns'].includes(fieldPath)
  )
    return null
  return children
}

export function AgentDesktopField({ children, parentValues }: FieldHookComponentProps) {
  return parentValues?.connection === 'dsh_desktop' ? children : null
}
