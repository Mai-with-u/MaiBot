import { useState } from 'react'
import { useMutation } from '@tanstack/react-query'
import { RefreshCw } from 'lucide-react'
import { useTranslation } from 'react-i18next'

import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Switch } from '@/components/ui/switch'
import { useToast } from '@/hooks/use-toast'
import { updateBotConfigSection } from '@/lib/config-api'
import { refreshEmojiLibrary } from '@/lib/emoji-api'

interface Props {
  maxCount: number
  autoRegister: boolean
  replaceWhenFull: boolean
  checkInterval?: number
  onSaved: () => Promise<unknown>
  onRefreshed?: () => Promise<unknown> | void
}

export function EmojiQuickSettings({
  maxCount,
  autoRegister,
  replaceWhenFull,
  checkInterval,
  onSaved,
  onRefreshed,
}: Props) {
  const { t } = useTranslation()
  const [limit, setLimit] = useState<string>()
  const [intervalValue, setIntervalValue] = useState<string>()
  const [register, setRegister] = useState<boolean>()
  const [replace, setReplace] = useState<boolean>()
  const { toast } = useToast()
  const number = limit === undefined ? maxCount : Number(limit)
  const limitValid = limit !== '' && Number.isSafeInteger(number) && number >= 0
  const intervalNumber = intervalValue === undefined ? checkInterval : Number(intervalValue)
  const intervalValid =
    checkInterval == null ||
    (intervalValue !== '' &&
      intervalNumber !== undefined &&
      Number.isSafeInteger(intervalNumber) &&
      intervalNumber >= 0)
  const valid = limitValid && intervalValid
  const patch: {
    max_reg_num?: number
    check_interval?: number
    steal_emoji?: boolean
    do_replace?: boolean
  } = {}
  if (limit !== undefined && number !== maxCount) patch.max_reg_num = number
  if (
    checkInterval != null &&
    intervalValue !== undefined &&
    intervalNumber !== undefined &&
    intervalNumber !== checkInterval
  ) {
    patch.check_interval = intervalNumber
  }
  if (register !== undefined && register !== autoRegister) patch.steal_emoji = register
  if (replace !== undefined && replace !== replaceWhenFull) patch.do_replace = replace
  const dirty = Object.keys(patch).length > 0
  const save = useMutation({
    mutationFn: () => updateBotConfigSection('emoji', patch),
    onSuccess: async () => {
      await onSaved()
      setLimit(undefined)
      setIntervalValue(undefined)
      setRegister(undefined)
      setReplace(undefined)
      toast({ title: '表情包设置已保存' })
    },
    meta: { suppressErrorToast: true },
  })
  const refresh = useMutation({
    mutationFn: () => refreshEmojiLibrary(),
    onSuccess: async (result) => {
      await onRefreshed?.()
      const partialBackfill = result.index_backfill_ok === false
      const summaryDescription = t('emojiMaintenance.refreshSuccessDescription', {
        registered: result.registered_count,
        removed: result.removed_count,
        available: result.available_count,
        defaultValue:
          '刷新完成：新注册 {{registered}} 个，清理失效记录 {{removed}} 条，当前可用 {{available}} 个',
      })
      toast({
        title: partialBackfill
          ? t('emojiMaintenance.refreshPartialTitle', {
              defaultValue: '表情包库已刷新（索引待重试）',
            })
          : t('emojiMaintenance.refreshSuccessTitle', {
              defaultValue: '表情包库已刷新',
            }),
        description: partialBackfill
          ? `${summaryDescription}${t('emojiMaintenance.refreshBackfillWarning', {
              defaultValue: '；向量索引补算失败，可稍后重试',
            })}`
          : summaryDescription,
      })
    },
    meta: { suppressErrorToast: true },
  })
  const actionError = save.error ?? refresh.error

  return (
    <form
      aria-label="表情包快速设置"
      className="space-y-2 border-t pt-3"
      onSubmit={(event) => {
        event.preventDefault()
        if (dirty && valid && !save.isPending) {
          if (!refresh.isPending) refresh.reset()
          save.mutate()
        }
      }}
    >
      <div className="flex items-center justify-between gap-2">
        <h3 className="text-muted-foreground text-xs">快速设置</h3>
        {dirty && (
          <Button type="submit" size="xs" variant="outline" disabled={!valid || save.isPending}>
            {save.isPending ? '保存中…' : '保存'}
          </Button>
        )}
      </div>
      <fieldset disabled={save.isPending} className="min-w-0 space-y-2">
        <div className="flex items-center justify-between gap-2">
          <Label htmlFor="emoji-max-registered">最大注册数量</Label>
          <Input
            id="emoji-max-registered"
            controlSize="sm"
            type="number"
            min={0}
            step={1}
            className="w-20"
            value={limit ?? maxCount}
            onChange={(event) => setLimit(event.target.value)}
          />
        </div>
        {checkInterval != null && (
          <div className="space-y-1">
            <div className="flex items-center justify-between gap-2">
              <Label
                htmlFor="emoji-check-interval"
                title={t('emojiMaintenance.checkIntervalTitle', {
                  defaultValue: '每隔多少分钟检查一次表情库状态；0 表示关闭自动检查',
                })}
              >
                {t('emojiMaintenance.checkIntervalLabel', {
                  defaultValue: '检查间隔（分钟）',
                })}
              </Label>
              <Input
                id="emoji-check-interval"
                controlSize="sm"
                type="number"
                min={0}
                step={1}
                className="w-20"
                value={intervalValue ?? checkInterval}
                onChange={(event) => setIntervalValue(event.target.value)}
              />
            </div>
            <p className="text-muted-foreground text-[11px]">
              {t('emojiMaintenance.checkIntervalHint', {
                defaultValue: '0 表示关闭自动检查',
              })}
            </p>
          </div>
        )}
        <div className="flex items-center justify-between gap-2">
          <Label htmlFor="emoji-auto-register">自动注册</Label>
          <Switch
            id="emoji-auto-register"
            checked={register ?? autoRegister}
            onCheckedChange={setRegister}
          />
        </div>
        <div className="flex items-center justify-between gap-2">
          <Label htmlFor="emoji-replace-when-full">满额后替换旧表情</Label>
          <Switch
            id="emoji-replace-when-full"
            checked={replace ?? replaceWhenFull}
            onCheckedChange={setReplace}
          />
        </div>
      </fieldset>
      <Button
        type="button"
        size="sm"
        variant="outline"
        className="w-full"
        disabled={refresh.isPending || save.isPending}
        onClick={() => {
          save.reset()
          refresh.mutate()
        }}
      >
        <RefreshCw className={refresh.isPending ? 'animate-spin' : undefined} />
        {refresh.isPending
          ? t('emojiMaintenance.refreshing', { defaultValue: '刷新中…' })
          : t('emojiMaintenance.refreshButton', { defaultValue: '刷新表情库' })}
      </Button>
      {!valid && <p className="text-destructive text-xs">请输入非负整数</p>}
      {actionError && (
        <p role="alert" className="text-destructive text-xs">
          {actionError.message}
        </p>
      )}
    </form>
  )
}
