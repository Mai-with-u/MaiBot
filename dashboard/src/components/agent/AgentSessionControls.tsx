import { SlidersHorizontal } from 'lucide-react'
import { useTranslation } from 'react-i18next'

import { Button } from '@/components/ui/button'
import { type AgentSessionSummary } from '@/lib/agent-api'

interface AgentSessionControlsProps {
  session: AgentSessionSummary
  disabled: boolean
  onChangeMode: (scopeKey: string, modeId: string) => void
  onChangeConfig: (scopeKey: string, configId: string, value: string | boolean) => void
}

export function AgentSessionControls({
  session,
  disabled,
  onChangeMode,
  onChangeConfig,
}: AgentSessionControlsProps) {
  const { t } = useTranslation()
  const hasModes = Boolean(session.modes && session.modes.available_modes.length > 1)
  const configOptions = session.config_options ?? []

  if (!hasModes && configOptions.length === 0) return null

  return (
    <div
      role="region"
      aria-label={t('chat.agent.sessionControls')}
      className="bg-muted/5 flex flex-wrap items-center gap-3 border-b px-5 py-2 text-xs"
    >
      <SlidersHorizontal
        aria-hidden="true"
        className="text-muted-foreground size-3.5 shrink-0"
      />
      {hasModes && session.modes && (
        <label className="flex items-center gap-1.5">
          <span className="text-muted-foreground">{t('chat.agent.sessionMode')}</span>
          <select
            aria-label={t('chat.agent.sessionMode')}
            disabled={disabled}
            value={session.modes.current_mode_id}
            onChange={(event) => onChangeMode(session.scope_key, event.target.value)}
            className="bg-background border-input h-7 rounded-md border px-2 text-xs"
          >
            {session.modes.current_mode_id &&
              !session.modes.available_modes.some(
                (mode) => mode.id === session.modes?.current_mode_id
              ) && (
                <option value={session.modes.current_mode_id}>
                  {session.modes.current_mode_id}
                </option>
              )}
            {session.modes.available_modes.map((mode) => (
              <option key={mode.id} value={mode.id}>
                {mode.name}
              </option>
            ))}
          </select>
        </label>
      )}
      {configOptions.map((option) =>
        option.type === 'boolean' ? (
          <Button
            key={option.id}
            type="button"
            size="sm"
            variant={option.current_value ? 'default' : 'outline'}
            disabled={disabled}
            aria-pressed={Boolean(option.current_value)}
            onClick={() => onChangeConfig(session.scope_key, option.id, !option.current_value)}
          >
            {option.name}
          </Button>
        ) : (
          option.options &&
          option.options.length > 0 && (
            <label key={option.id} className="flex items-center gap-1.5">
              <span className="text-muted-foreground">{option.name}</span>
              <select
                aria-label={option.name}
                disabled={disabled}
                value={String(option.current_value)}
                onChange={(event) =>
                  onChangeConfig(session.scope_key, option.id, event.target.value)
                }
                className="bg-background border-input h-7 rounded-md border px-2 text-xs"
              >
                {!option.options.some((choice) => choice.value === String(option.current_value)) && (
                  <option value={String(option.current_value)}>
                    {String(option.current_value) || '—'}
                  </option>
                )}
                {option.options.map((choice) => (
                  <option key={choice.value} value={choice.value}>
                    {choice.name}
                  </option>
                ))}
              </select>
            </label>
          )
        )
      )}
      <span className="text-muted-foreground ml-auto text-[11px]">
        {t('chat.agent.sessionControlsTempHint')}
      </span>
    </div>
  )
}
