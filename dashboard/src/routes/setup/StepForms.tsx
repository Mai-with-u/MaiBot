import { Eye, EyeOff, Maximize2 } from 'lucide-react'
import { AnimatePresence, motion } from 'motion/react'
import { useMemo, useState } from 'react'
import { useTranslation } from 'react-i18next'

import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from '@/components/ui/dialog'
import { PasswordInput } from '@/components/ui/password-input'
import { StatusLight } from '@/components/ui/status-light'
import { Label } from '@/components/ui/label'
import { HelpTooltip } from '@/components/ui/help-tooltip'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { Slider } from '@/components/ui/slider'
import { Switch } from '@/components/ui/switch'
import { Textarea } from '@/components/ui/textarea'
import { InfoTooltip } from '@/components/ui/info-tooltip'
import { useMotion } from '@/lib/motion'
import { validateToken } from '@/lib/token-validator'
import { cn } from '@/lib/utils'
import type { ModelListItem } from '@/lib/config-api'
import {
  findTemplateByBaseUrl,
  PROVIDER_TEMPLATES,
  resolveThinkingFormatForModel,
} from '../config/providerTemplates'

import { PERSONALITY_PRESETS } from './personalityPresets'
import { SetupFlip } from './SetupFlip'
import type {
  ApiProviderSetupConfig,
  BotBasicConfig,
  ModelSetupConfig,
  PersonalityConfig,
} from './types'

interface CustomTokenFormProps {
  token: string
  onChange: (token: string) => void
  confirmation: string
  onConfirmationChange: (confirmation: string) => void
}

export function CustomTokenForm({
  token,
  onChange,
  confirmation,
  onConfirmationChange,
}: CustomTokenFormProps) {
  const { t } = useTranslation()
  const tokenValidation = useMemo(() => validateToken(token), [token])
  const mismatch = confirmation.length > 0 && confirmation !== token

  return (
    <div className="space-y-6">
      <Label htmlFor="custom-token" className="sr-only">
        {t('setupPage.forms.customToken.label')}
      </Label>
      <PasswordInput
        id="custom-token"
        controlSize="lg"
        placeholder={t('setupPage.forms.customToken.placeholder')}
        value={token}
        onChange={(event) => onChange(event.target.value)}
        showLabel={t('setupPage.forms.customToken.show')}
        hideLabel={t('setupPage.forms.customToken.hide')}
        autoComplete="new-password"
        aria-describedby="custom-token-requirements"
        className="text-base sm:text-lg md:text-xl"
      />
      <ul
        id="custom-token-requirements"
        aria-label={t('setupPage.forms.customToken.requirements')}
        className="grid grid-cols-2 gap-2.5 sm:grid-cols-4"
      >
        {tokenValidation.rules.map((rule) => (
          <li
            key={rule.id}
            className={cn(
              'border-border flex min-h-11 items-center justify-center gap-2 rounded-[var(--surface-radius)] border-2 px-2 py-2 text-sm font-semibold',
              rule.passed ? 'text-foreground' : 'text-muted-foreground'
            )}
          >
            <StatusLight
              status={rule.passed ? 'on' : 'off'}
              glow={false}
              label={t(
                rule.passed
                  ? 'setupPage.forms.customToken.met'
                  : 'setupPage.forms.customToken.unmet'
              )}
            />
            <span>{t(`setupPage.forms.customToken.rules.${rule.id}`)}</span>
          </li>
        ))}
      </ul>
      <Label htmlFor="confirm-custom-token" className="sr-only">
        {t('setupPage.forms.customToken.confirmation')}
      </Label>
      <PasswordInput
        id="confirm-custom-token"
        controlSize="lg"
        placeholder={t('setupPage.forms.customToken.confirmation')}
        value={confirmation}
        onChange={(event) => onConfirmationChange(event.target.value)}
        showLabel={t('setupPage.forms.customToken.show')}
        hideLabel={t('setupPage.forms.customToken.hide')}
        autoComplete="new-password"
        aria-invalid={mismatch}
        aria-describedby={mismatch ? 'custom-token-mismatch' : undefined}
        className="text-base sm:text-lg md:text-xl"
      />
      {mismatch && (
        <p id="custom-token-mismatch" className="text-destructive text-sm" role="alert">
          {t('setupPage.forms.customToken.mismatch')}
        </p>
      )}
    </div>
  )
}

interface BotBasicFormProps {
  config: BotBasicConfig
  onChange: (config: BotBasicConfig) => void
}

export function BotBasicForm({ config, onChange }: BotBasicFormProps) {
  const { t } = useTranslation()

  return (
    <div className="space-y-6">
      <div className="space-y-3">
        <Label htmlFor="nickname">{t('setupPage.forms.botBasic.nickname.label')}</Label>
        <Input
          id="nickname"
          placeholder={t('setupPage.forms.botBasic.nickname.placeholder')}
          value={config.nickname}
          onChange={(e) => onChange({ ...config, nickname: e.target.value })}
        />
      </div>
    </div>
  )
}

// ====== 步骤2：人格配置 ======
interface PersonalityFormProps {
  config: PersonalityConfig
  onChange?: (config: PersonalityConfig) => void
}

export function PersonalityPresetSelect({
  config,
  onChange,
  presetId,
}: {
  config: PersonalityConfig
  presetId: string
  onChange: (config: PersonalityConfig, presetId: string) => void
}) {
  const { t } = useTranslation()
  const presets = [
    {
      id: 'default',
      name: t('setupPage.forms.personality.presets.default'),
      personality: t('setupPage.defaults.personality.personality'),
      behavior_style: t('setupPage.defaults.personality.behaviorStyle'),
      reply_style: t('setupPage.defaults.personality.replyStyle'),
    },
    ...PERSONALITY_PRESETS,
  ]

  return (
    <div className="flex items-center justify-end gap-3">
      <Label htmlFor="personality-preset" className="shrink-0">
        {t('setupPage.forms.personality.presets.label')}
      </Label>
      <Select
        value={presetId}
        onValueChange={(id) => {
          const preset = presets.find((item) => item.id === id)
          if (!preset) return
          onChange(
            {
              ...config,
              personality: preset.personality,
              behavior_style: preset.behavior_style,
              reply_style: preset.reply_style,
            },
            id
          )
        }}
      >
        <SelectTrigger id="personality-preset" className="w-48">
          <SelectValue placeholder={t('setupPage.forms.personality.presets.default')} />
        </SelectTrigger>
        <SelectContent>
          {presets.map((preset) => (
            <SelectItem key={preset.id} value={preset.id}>
              {preset.name}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
    </div>
  )
}

export function PersonalityForm({ config, onChange }: PersonalityFormProps) {
  const { t } = useTranslation()
  const { enabled, transitions } = useMotion()
  const fields = [
    { key: 'personality', translation: 'personality' },
    { key: 'behavior_style', translation: 'behaviorStyle' },
    { key: 'reply_style', translation: 'replyStyle' },
  ] as const
  const [focusedField, setFocusedField] = useState<(typeof fields)[number]['key'] | null>(null)

  return (
    <div
      className={
        onChange
          ? 'grid grid-cols-1 gap-4 md:grid-cols-2'
          : 'custom-scrollbar focus-visible:outline-ring h-[min(20rem,45dvh)] space-y-4 overflow-y-auto pr-2 focus-visible:outline-2 focus-visible:outline-offset-2'
      }
      role={onChange ? undefined : 'region'}
      aria-label={onChange ? undefined : t('setupPage.steps.personality.templateTitle')}
      tabIndex={onChange ? undefined : 0}
    >
      {fields.map(({ key, translation }) => {
        const label = t(`setupPage.forms.personality.${translation}.label`)
        const description = t(`setupPage.forms.personality.${translation}.description`)
        if (!onChange) {
          return (
            <section key={key} className="space-y-1">
              <div className="flex items-center gap-2">
                <h2 className="text-sm font-medium">{label}</h2>
                <InfoTooltip content={description} label={description} />
              </div>
              <p className="text-sm leading-relaxed break-words whitespace-pre-wrap">
                {config[key]}
              </p>
            </section>
          )
        }
        const placeholder = t(`setupPage.forms.personality.${translation}.placeholder`)
        const isFocused = focusedField === key
        return (
          <div
            key={key}
            className={cn('min-w-0 space-y-1', key === 'reply_style' && 'md:col-span-2')}
          >
            <div className="flex items-center justify-between gap-2">
              <AnimatePresence initial={false} mode="wait">
                <motion.div
                  key={isFocused ? 'description' : 'label'}
                  className="flex min-w-0 items-center gap-2"
                  initial={enabled ? { opacity: 0, y: 3 } : false}
                  animate={{ opacity: 1, y: 0 }}
                  exit={enabled ? { opacity: 0, y: -3 } : undefined}
                  transition={transitions.fast}
                >
                  <Label htmlFor={key} className="leading-snug">
                    <span className="sr-only">{label}</span>
                    <span aria-hidden="true">{isFocused ? description : label}</span>
                  </Label>
                  {!isFocused && <InfoTooltip content={description} label={description} />}
                </motion.div>
              </AnimatePresence>
              <Dialog>
                <DialogTrigger asChild>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon"
                    className="size-7 shrink-0"
                    aria-label={t('setupPage.forms.personality.expand', { field: label })}
                    title={t('setupPage.forms.personality.expand', { field: label })}
                  >
                    <Maximize2 className="size-4" />
                  </Button>
                </DialogTrigger>
                <DialogContent className="[--dialog-width:48rem]">
                  <DialogHeader>
                    <DialogTitle>{label}</DialogTitle>
                    <DialogDescription>{description}</DialogDescription>
                  </DialogHeader>
                  <Textarea
                    hideScrollbarWhenIdle
                    autoResize={false}
                    className="h-[min(50dvh,28rem)] min-h-32 resize-none overflow-y-auto"
                    aria-label={label}
                    placeholder={placeholder}
                    value={config[key]}
                    onChange={(e) => onChange({ ...config, [key]: e.target.value })}
                  />
                </DialogContent>
              </Dialog>
            </div>
            <Textarea
              hideScrollbarWhenIdle
              id={key}
              autoResize={false}
              className="h-[104px] resize-none overflow-y-auto"
              placeholder={placeholder}
              value={config[key]}
              onFocus={() => setFocusedField(key)}
              onBlur={() => setFocusedField(null)}
              onChange={(e) => onChange({ ...config, [key]: e.target.value })}
              rows={3}
            />
          </div>
        )
      })}
    </div>
  )
}

// ====== 步骤3：API 提供商配置 ======
interface ApiProviderSetupFormProps {
  config: ApiProviderSetupConfig
  onChange: (config: ApiProviderSetupConfig) => void
  initialCustomMode?: boolean
}

export function ApiProviderSetupForm({
  config,
  onChange,
  initialCustomMode = false,
}: ApiProviderSetupFormProps) {
  const { t } = useTranslation()
  const { duration } = useMotion()
  const [showApiKey, setShowApiKey] = useState(false)
  const [customMode, setCustomMode] = useState(initialCustomMode)
  const [selectedPreset, setSelectedPreset] = useState('deepseek')
  const apiKeyToggleLabel = showApiKey
    ? t('setupPage.forms.apiProvider.apiKey.hide')
    : t('setupPage.forms.apiProvider.apiKey.show')
  const providerPresets = PROVIDER_TEMPLATES.filter(
    (template) => template.id !== 'custom' && template.id !== 'mai_replier'
  )
  const providerSignature = `${config.provider_name}\0${config.base_url}`
  const [appliedProviderSignature, setAppliedProviderSignature] = useState<string | null>(null)
  if (appliedProviderSignature !== providerSignature) {
    setAppliedProviderSignature(providerSignature)
    if (config.provider_name || config.base_url) {
      const matched = providerPresets.find(
        (template) =>
          template.name === config.provider_name && template.base_url === config.base_url
      )
      if (matched) {
        setSelectedPreset(matched.id)
        setCustomMode(false)
      } else {
        setCustomMode(true)
      }
    }
  }

  const selectPreset = (presetId: string) => {
    const preset = providerPresets.find((template) => template.id === presetId)
    if (!preset) return
    setSelectedPreset(preset.id)
    onChange({
      ...config,
      provider_name: preset.name,
      base_url: preset.base_url,
      api_key: '',
    })
  }

  const switchToCustom = () => {
    onChange({ provider_name: '', base_url: '', api_key: '' })
    setCustomMode(true)
  }

  const switchToPreset = () => {
    selectPreset(selectedPreset)
    setCustomMode(false)
  }

  return (
    <div className="space-y-4">
      <div className="space-y-2">
        <Label>{t('setupPage.forms.apiProvider.providerName.label')}</Label>
        {/* 提供商字段绕水平轴切换，切换按钮留在右侧。 */}
        <div className="flex items-center gap-2">
          <div className="min-w-0 flex-1">
            <SetupFlip
              viewKey={customMode ? 'custom' : 'preset'}
              direction={customMode ? 1 : -1}
              className="flex gap-2"
            >
              {!customMode ? (
                <Select value={selectedPreset} onValueChange={selectPreset}>
                  <SelectTrigger
                    aria-label={t('setupPage.forms.apiProvider.presetSelect')}
                    className="h-11 min-w-0 flex-1"
                  >
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent position="popper" collisionPadding={12}>
                    {providerPresets.map((preset) => (
                      <SelectItem key={preset.id} value={preset.id}>
                        {preset.display_name}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              ) : (
                <>
                  <Input
                    id="provider_name"
                    className="h-11 min-w-0 flex-1"
                    placeholder={t('setupPage.forms.apiProvider.providerName.placeholder')}
                    value={config.provider_name}
                    onChange={(e) => onChange({ ...config, provider_name: e.target.value })}
                  />
                  <Input
                    aria-label={t('setupPage.forms.apiProvider.baseUrl.label')}
                    className="h-11 min-w-0 flex-1 font-mono"
                    placeholder="https://api.example.com/v1"
                    value={config.base_url}
                    onChange={(e) => onChange({ ...config, base_url: e.target.value })}
                  />
                </>
              )}
            </SetupFlip>
          </div>
          <motion.div
            initial={false}
            animate={{ width: customMode ? 64 : 80 }}
            transition={{ duration: duration(0.2), ease: 'linear' }}
            className="shrink-0"
          >
            <Button
              type="button"
              size="sm"
              variant="outline"
              className="h-11 w-full"
              onClick={customMode ? switchToPreset : switchToCustom}
            >
              {customMode
                ? t('setupPage.forms.apiProvider.usePreset')
                : t('setupPage.forms.apiProvider.useCustom')}
            </Button>
          </motion.div>
        </div>
      </div>

      <div className="space-y-2">
        <Label htmlFor="api_key">{t('setupPage.forms.apiProvider.apiKey.label')}</Label>
        <div className="relative">
          <Input
            id="api_key"
            type={showApiKey ? 'text' : 'password'}
            placeholder="sk-..."
            value={config.api_key}
            onChange={(e) => onChange({ ...config, api_key: e.target.value })}
            className="pr-10 font-mono"
          />
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="absolute top-1/2 right-2 h-7 w-7 -translate-y-1/2 rounded-md border-0 p-0 hover:bg-transparent"
            onClick={() => setShowApiKey(!showApiKey)}
            aria-label={apiKeyToggleLabel}
            title={apiKeyToggleLabel}
          >
            {showApiKey ? (
              <EyeOff className="text-muted-foreground h-4 w-4" />
            ) : (
              <Eye className="text-muted-foreground h-4 w-4" />
            )}
          </Button>
        </div>
      </div>
    </div>
  )
}

// ====== 步骤4：基础模型配置 ======
interface ModelSetupFormProps {
  role?: 'planner' | 'replyer'
  config: ModelSetupConfig
  onChange: (config: ModelSetupConfig) => void
  models?: ModelListItem[]
  fetchStatus?: 'idle' | 'loading' | 'success' | 'error'
  fetchError?: string
  providerBaseUrl?: string
}

export function ModelSetupForm({
  role,
  config,
  onChange,
  models = [],
  fetchStatus = 'idle',
  fetchError = '',
  providerBaseUrl = '',
}: ModelSetupFormProps) {
  const { t } = useTranslation()

  const { enabled, transitions } = useMotion()
  const providerTemplate = findTemplateByBaseUrl(providerBaseUrl)
  const supportsThinkingSwitch = (identifier: string): boolean => {
    if (!identifier.trim()) return false
    if (providerTemplate?.id === 'deepseek') return true
    const format = resolveThinkingFormatForModel(providerTemplate, identifier)
    return (
      format?.kind === 'enable_thinking' ||
      (format?.kind === 'thinking_type' && format.canDisable === true)
    )
  }

  const inferThinkingEnabled = (modelIdentifier: string) => {
    const normalizedIdentifier = modelIdentifier.trim().toLowerCase()
    return normalizedIdentifier.includes('deepseek-v4-pro')
  }

  const renderThinkingEffort = (role: 'planner' | 'replyer') => {
    const efforts = ['low', 'high', 'max'] as const
    const labels = efforts.map((effort) => t(`setupPage.forms.modelSetup.effort.${effort}`))
    const selected = efforts.indexOf(config[`${role}_reasoning_effort`] ?? 'high')
    return (
      <AnimatePresence initial={false}>
        {providerTemplate?.id === 'deepseek' && config[`${role}_thinking`] && (
          <motion.div
            key={`${role}-effort`}
            initial={enabled ? { height: 0, opacity: 0 } : false}
            animate={{ height: 'auto', opacity: 1 }}
            exit={enabled ? { height: 0, opacity: 0 } : undefined}
            transition={transitions.collapse}
            className="overflow-hidden"
          >
            <div className="space-y-3 px-2 pt-1 pb-2">
              <Label htmlFor={`${role}_reasoning_effort`} className="flex justify-between text-sm">
                <span>{t('setupPage.forms.modelSetup.effort.label')}</span>
                <span>{labels[selected]}</span>
              </Label>
              <Slider
                id={`${role}_reasoning_effort`}
                aria-label={t('setupPage.forms.modelSetup.effort.label')}
                min={0}
                max={2}
                step={1}
                value={[selected]}
                onValueChange={([value]) =>
                  onChange({
                    ...config,
                    [`${role}_reasoning_effort`]: efforts[value],
                  })
                }
              />
              <div
                className="text-muted-foreground flex justify-between text-xs"
                aria-hidden="true"
              >
                {labels.map((label) => (
                  <span key={label}>{label}</span>
                ))}
              </div>
            </div>
          </motion.div>
        )}
      </AnimatePresence>
    )
  }

  const renderModelInput = (role: 'planner' | 'replyer') => {
    const identifier = config[`${role}_model_identifier`]
    const changeModel = (value: string) =>
      onChange({
        ...config,
        [`${role}_model_identifier`]: value,
        [`${role}_model_name`]: value,
        [`${role}_thinking`]:
          providerTemplate?.id === 'deepseek' ? role === 'replyer' : inferThinkingEnabled(value),
        [`${role}_reasoning_effort`]: 'high',
      })
    const label = t(`setupPage.forms.modelSetup.${role}.identifier.label`)
    return (
      <div className="flex min-w-0 items-center gap-2">
        <Input
          id={`${role}_model_identifier`}
          placeholder={t('setupPage.forms.modelSetup.identifierPlaceholder')}
          value={identifier}
          onChange={(event) => changeModel(event.target.value)}
          className="min-w-0 flex-1 font-mono"
        />
        <Select value={identifier} onValueChange={changeModel}>
          <SelectTrigger
            disabled={models.length === 0}
            aria-label={`${label} · ${t('setupPage.forms.modelSetup.pickFromList')}`}
            className="w-auto shrink-0 gap-2"
          >
            {t('setupPage.forms.modelSetup.pickFromList')}
          </SelectTrigger>
          <SelectContent
            position="popper"
            align="end"
            collisionPadding={12}
            className="max-w-[calc(100vw-24px)] font-mono"
          >
            {models.map((model) => (
              <SelectItem key={model.id} value={model.id}>
                {model.id}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </div>
    )
  }

  return (
    <div className="space-y-4">
      {fetchStatus === 'loading' && (
        <p role="status" className="text-muted-foreground text-sm">
          {t('setupPage.forms.modelSetup.fetching')}
        </p>
      )}
      {fetchStatus === 'error' && (
        <p role="alert" className="text-destructive text-sm">
          {t('setupPage.forms.modelSetup.fetchFailed', { error: fetchError })}
        </p>
      )}
      <div className={cn('grid min-w-0 gap-4', !role && 'md:grid-cols-2')}>
        {(role ? [role] : (['planner', 'replyer'] as const)).map((item) => (
          <div key={item} className="min-w-0 space-y-3">
            <div className="space-y-2">
              <Label
                htmlFor={`${item}_model_identifier`}
                className={role ? 'sr-only' : 'flex items-center gap-1'}
              >
                {t(`setupPage.forms.modelSetup.${item}.identifier.label`)}
                {!role && (
                  <HelpTooltip
                    content={t(`setupPage.forms.modelSetup.${item}.identifier.description`)}
                    side="right"
                  />
                )}
              </Label>
              {renderModelInput(item)}
            </div>

            {supportsThinkingSwitch(config[`${item}_model_identifier`]) && (
              <div>
                <div className="bg-muted/40 flex items-center justify-between gap-4 rounded-md p-2">
                  <Label htmlFor={`${item}_thinking`} className="text-sm font-medium">
                    {t('setupPage.forms.modelSetup.enableThinking')}
                  </Label>
                  <Switch
                    id={`${item}_thinking`}
                    checked={config[`${item}_thinking`]}
                    onCheckedChange={(checked) =>
                      onChange({ ...config, [`${item}_thinking`]: checked })
                    }
                  />
                </div>
                {renderThinkingEffort(item)}
              </div>
            )}
          </div>
        ))}
      </div>
    </div>
  )
}
