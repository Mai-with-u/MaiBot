import { Download, Plus, Wrench } from 'lucide-react'
import { AnimatePresence, motion } from 'motion/react'
import { useEffect, useMemo, useState } from 'react'

import { MotionHoldButton } from '@/components/motion'
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from '@/components/ui/alert-dialog'
import { Button } from '@/components/ui/button'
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
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { Textarea } from '@/components/ui/textarea'
import { useTheme } from '@/components/use-theme'
import { useToast } from '@/hooks/use-toast'
import { useMotion } from '@/lib/motion'
import {
  clearPersonalityImport,
  parsePersonalityImport,
  PERSONALITY_IMPORT_EVENT,
  PERSONALITY_IMPORT_EXAMPLE,
  readPersonalityImport,
  type PersonalityProfile as Profile,
} from '@/lib/personality-import'

function snapshot(values: Record<string, unknown>, name: string): Profile {
  return {
    name,
    personality: values.personality as string,
    behavior_style: values.behavior_style as string,
    reply_style: values.reply_style as string,
    group_chat_prompt: values.group_chat_prompt as string,
    private_chat_prompts: values.private_chat_prompts as string,
    multiple_reply_style: values.multiple_reply_style as string[],
    multiple_probability: values.multiple_probability as number,
  }
}

export function PersonalityProfiles({
  values,
  onChange,
}: {
  values: Record<string, unknown>
  onChange: (values: Record<string, unknown>) => void
}) {
  const [panel, setPanel] = useState<'create' | 'manage' | 'import' | null>(() =>
    readPersonalityImport() !== null ? 'import' : null
  )
  const [importText, setImportText] = useState(() => readPersonalityImport() ?? '')
  const [draft, setDraft] = useState<Profile | null>(null)
  const [originalName, setOriginalName] = useState<string | null>(null)
  const [confirmDelete, setConfirmDelete] = useState(false)
  const [confirmMarket, setConfirmMarket] = useState(false)
  const { toast } = useToast()
  const { enabled: motionEnabled, transitions } = useMotion()
  const { themeConfig, resolvedTheme } = useTheme()
  const profiles = (values.profiles ?? []) as Profile[]
  const selected = profiles.find((profile) => profile.name === values.selected_profile)

  const imported = useMemo(() => {
    if (!importText.trim()) return { profile: null, error: '' }
    try {
      return { profile: parsePersonalityImport(importText), error: '' }
    } catch (error) {
      return { profile: null, error: (error as Error).message }
    }
  }, [importText])

  useEffect(() => {
    const receive = () => {
      setImportText(readPersonalityImport() ?? '')
      setDraft(null)
      setOriginalName(null)
      setConfirmDelete(false)
      setPanel('import')
    }
    window.addEventListener(PERSONALITY_IMPORT_EVENT, receive)
    return () => window.removeEventListener(PERSONALITY_IMPORT_EVENT, receive)
  }, [])

  const closePanel = () => {
    clearPersonalityImport()
    setPanel(null)
  }

  const editProfile = (profile: Profile) => {
    // 当前人设可能在主表单中有新编辑，管理卡片应展示这份最新内容。
    setDraft(profile.name === selected?.name ? snapshot(values, profile.name) : { ...profile })
    setOriginalName(profile.name)
    setConfirmDelete(false)
  }

  const createProfile = () => {
    setDraft(snapshot(values, ''))
    setOriginalName(null)
    setConfirmDelete(false)
    setPanel('create')
  }

  const switchTo = (nextName: string) => {
    const target = profiles.find((profile) => profile.name === nextName)
    if (!target || nextName === selected?.name) return
    // 切换前把当前编辑写回原人设；未入库的内容自动留一份，避免第一次切换丢失。
    let nextProfiles: Profile[]
    if (selected) {
      nextProfiles = profiles.map((profile) =>
        profile.name === selected.name ? snapshot(values, selected.name) : profile
      )
    } else {
      let backupName = '切换前人设'
      let suffix = 2
      while (profiles.some((profile) => profile.name === backupName))
        backupName = '切换前人设 ' + suffix++
      nextProfiles = [...profiles, snapshot(values, backupName)]
    }
    const { name: targetName, ...settings } = target
    onChange({ ...values, ...settings, profiles: nextProfiles, selected_profile: targetName })
  }

  const saveProfile = () => {
    if (!draft) return
    const name = draft.name.trim()
    if (
      !name ||
      profiles.some((profile) => profile.name === name && profile.name !== originalName)
    ) {
      toast({ title: '请输入未使用的人设名称', variant: 'destructive' })
      return
    }
    if (
      !Number.isFinite(draft.multiple_probability) ||
      draft.multiple_probability < 0 ||
      draft.multiple_probability > 1
    ) {
      toast({ title: '备用表达风格概率应在 0 到 1 之间', variant: 'destructive' })
      return
    }
    const saved = {
      ...draft,
      name,
      multiple_reply_style: draft.multiple_reply_style.filter((style) => style.trim()),
    }
    const nextProfiles =
      originalName === null
        ? [...profiles, saved]
        : profiles.map((profile) => (profile.name === originalName ? saved : profile))
    const { name: savedName, ...settings } = saved
    // 修改正在使用的人设时同步主表单；编辑其他备选人设不改变当前生效内容。
    onChange(
      originalName !== null && originalName === selected?.name
        ? { ...values, ...settings, profiles: nextProfiles, selected_profile: savedName }
        : { ...values, profiles: nextProfiles }
    )
    closePanel()
  }

  const deleteProfile = () => {
    onChange({
      ...values,
      profiles: profiles.filter((profile) => profile.name !== originalName),
      selected_profile: originalName === selected?.name ? '' : values.selected_profile,
    })
    setDraft(null)
    setOriginalName(null)
    setConfirmDelete(false)
  }

  const openMarket = () => {
    const url = new URL('https://maiprompt.top/')
    url.hash = new URLSearchParams({
      'maibot-webui-origin': window.location.origin,
      appearance: themeConfig.dashboardStyle,
      theme: resolvedTheme,
    }).toString()
    window.open(url.href, '_blank', 'noopener,noreferrer')
  }

  return (
    <>
      <div className="flex min-w-0 flex-wrap items-center gap-2">
        <Label htmlFor="personality-profile" className="shrink-0">
          当前人设
        </Label>
        <Select value={selected?.name ?? ''} onValueChange={switchTo}>
          <SelectTrigger id="personality-profile" className="min-w-[10rem] flex-1">
            <SelectValue placeholder="当前人设（未命名）" />
          </SelectTrigger>
          <SelectContent>
            {profiles.length === 0 && (
              <div className="text-muted-foreground px-2 py-3 text-sm">
                暂无备选人设，点击“新建”添加
              </div>
            )}
            {profiles.map((profile) => (
              <SelectItem key={profile.name} value={profile.name}>
                {profile.name}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <Button
          type="button"
          size="sm"
          variant="outline"
          className="shrink-0"
          onClick={() => {
            setDraft(null)
            setOriginalName(null)
            setConfirmDelete(false)
            setImportText('')
            setPanel('import')
          }}
        >
          <Download className="mr-1 h-4 w-4" />
          导入
        </Button>
        <Button type="button" size="sm" className="shrink-0" onClick={createProfile}>
          <Plus className="mr-1 h-4 w-4" />
          新建
        </Button>
        <Button
          type="button"
          size="icon"
          variant="outline"
          className="shrink-0"
          aria-label="管理人设"
          title="管理人设"
          onClick={() => {
            const first = selected ?? profiles[0]
            if (first) editProfile(first)
            else {
              setDraft(null)
              setOriginalName(null)
              setConfirmDelete(false)
            }
            setPanel('manage')
          }}
        >
          <Wrench className="h-4 w-4" />
        </Button>
      </div>

      <Dialog
        open={panel !== null}
        onOpenChange={(open) => {
          if (!open) closePanel()
        }}
      >
        <DialogContent
          className="[--dialog-width:44rem]"
          {...(panel === 'import' ? { 'aria-describedby': undefined } : {})}
        >
          <DialogHeader>
            <DialogTitle>
              {panel === 'import' ? '导入人设' : panel === 'create' ? '新建人设' : '管理人设'}
            </DialogTitle>
            {panel !== 'import' && (
              <DialogDescription>
                {panel === 'create'
                  ? '编辑完成后保存到人设库，可在下拉框中切换。'
                  : '选择人设查看或修改，保存当前使用的人设会同步生效。'}
              </DialogDescription>
            )}
          </DialogHeader>
          <DialogBody>
            <div className="space-y-4">
              {panel === 'import' && (
                <div className="space-y-3">
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    onClick={() => setConfirmMarket(true)}
                  >
                    浏览人设市场
                  </Button>
                  <Textarea
                    id="personality-import-text"
                    aria-label="人设 JSON"
                    rows={12}
                    value={importText}
                    onChange={(event) => setImportText(event.target.value)}
                    placeholder={PERSONALITY_IMPORT_EXAMPLE}
                  />
                  {imported.error && (
                    <p role="alert" className="text-destructive text-sm">
                      {imported.error}
                    </p>
                  )}
                  {imported.profile && (
                    <div className="space-y-2 rounded-md border p-3">
                      <p className="font-medium">已解析：{imported.profile.name}</p>
                      <p className="text-muted-foreground text-sm break-words whitespace-pre-wrap">
                        {imported.profile.personality}
                      </p>
                      {profiles.some((profile) => profile.name === imported.profile?.name) && (
                        <p className="text-destructive text-sm">
                          已有同名人设，请在下一步修改名称。
                        </p>
                      )}
                    </div>
                  )}
                </div>
              )}
              {panel === 'manage' && (
                <div className="flex flex-wrap items-center gap-2">
                  {profiles.length > 0 && (
                    <PillNav
                      ariaLabel="选择人设"
                      variant="pill"
                      size="xs"
                      scrollable
                      value={originalName ?? ''}
                      options={profiles.map((profile) => ({
                        value: profile.name,
                        label: `${profile.name}${selected?.name === profile.name ? ' · 使用中' : ''}`,
                      }))}
                      onChange={(name) => {
                        const target = profiles.find((profile) => profile.name === name)
                        if (target) editProfile(target)
                      }}
                    />
                  )}
                  <Button type="button" size="xs" variant="outline" onClick={createProfile}>
                    <Plus className="mr-1 h-3.5 w-3.5" />
                    新建
                  </Button>
                </div>
              )}
              {!draft && panel !== 'import' && (
                <p className="text-muted-foreground py-6 text-center text-sm">
                  暂无选中的人设，选择已有的人设或新建一套。
                </p>
              )}
              {draft && (
                <>
                  <div className="space-y-2">
                    <Label htmlFor="profile-name">人设名称</Label>
                    <Input
                      id="profile-name"
                      placeholder="为这套人设起个名字"
                      value={draft.name}
                      onChange={(event) => setDraft({ ...draft, name: event.target.value })}
                    />
                  </div>
                  {(
                    [
                      ['personality', '人格设定'],
                      ['behavior_style', '行为风格'],
                      ['reply_style', '表达风格'],
                      ['group_chat_prompt', '群聊提示词'],
                      ['private_chat_prompts', '私聊提示词'],
                    ] as const
                  ).map(([field, label]) => (
                    <div key={field} className="space-y-2">
                      <Label htmlFor={'profile-' + field}>{label}</Label>
                      <Textarea
                        id={'profile-' + field}
                        rows={3}
                        value={draft[field]}
                        onChange={(event) => setDraft({ ...draft, [field]: event.target.value })}
                      />
                    </div>
                  ))}
                  <div className="space-y-2">
                    <Label htmlFor="profile-alternate">备用表达风格（每行一条）</Label>
                    <Textarea
                      id="profile-alternate"
                      rows={3}
                      value={draft.multiple_reply_style.join('\n')}
                      onChange={(event) =>
                        setDraft({ ...draft, multiple_reply_style: event.target.value.split('\n') })
                      }
                    />
                  </div>
                  <div className="space-y-2">
                    <Label htmlFor="profile-probability">备用表达风格触发概率</Label>
                    <Input
                      id="profile-probability"
                      type="number"
                      min={0}
                      max={1}
                      step={0.1}
                      value={
                        Number.isNaN(draft.multiple_probability) ? '' : draft.multiple_probability
                      }
                      onChange={(event) =>
                        setDraft({ ...draft, multiple_probability: event.target.valueAsNumber })
                      }
                    />
                  </div>
                </>
              )}
            </div>
          </DialogBody>
          <AnimatePresence mode="wait" initial={false}>
            {confirmDelete ? (
              <motion.div
                key="confirm-delete"
                initial={motionEnabled ? { opacity: 0, y: 4 } : false}
                animate={{ opacity: 1, y: 0 }}
                exit={motionEnabled ? { opacity: 0, y: -4 } : undefined}
                transition={transitions.fast}
                className="flex flex-wrap items-center justify-end gap-2"
              >
                <p className="mr-auto text-sm">删除“{originalName}”？当前生效的设定会保留。</p>
                <Button type="button" variant="outline" onClick={() => setConfirmDelete(false)}>
                  取消
                </Button>
                <MotionHoldButton
                  variant="destructive"
                  holdingLabel="继续按住确认删除…"
                  onComplete={deleteProfile}
                >
                  长按确认删除
                </MotionHoldButton>
              </motion.div>
            ) : (
              <motion.div
                key="default-actions"
                initial={motionEnabled ? { opacity: 0, y: 4 } : false}
                animate={{ opacity: 1, y: 0 }}
                exit={motionEnabled ? { opacity: 0, y: -4 } : undefined}
                transition={transitions.fast}
                className="flex items-center justify-end gap-2"
              >
                {originalName !== null && (
                  <Button
                    type="button"
                    variant="destructive"
                    className="mr-auto"
                    onClick={() => setConfirmDelete(true)}
                  >
                    删除人设
                  </Button>
                )}
                <Button type="button" variant="outline" onClick={closePanel}>
                  取消
                </Button>
                {panel === 'import' && (
                  <Button
                    type="button"
                    disabled={!imported.profile}
                    onClick={() => {
                      if (!imported.profile) return
                      setDraft(imported.profile)
                      setOriginalName(null)
                      setConfirmDelete(false)
                      setPanel('create')
                    }}
                  >
                    继续编辑
                  </Button>
                )}
                {draft && (
                  <Button type="button" onClick={saveProfile}>
                    {panel === 'create' ? '创建人设' : '保存修改'}
                  </Button>
                )}
              </motion.div>
            )}
          </AnimatePresence>
        </DialogContent>
      </Dialog>
      <AlertDialog open={confirmMarket} onOpenChange={setConfirmMarket}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>前往人设市场</AlertDialogTitle>
            <AlertDialogDescription>
              即将打开社区提供的人设市场！你可以自由分享和使用大家的人设。如遇到问题，请提交 issue
              至{' '}
              <a
                href="https://github.com/Natural-Selectionn/maibot-prompt-market"
                target="_blank"
                rel="noopener noreferrer"
                className="underline"
              >
                https://github.com/Natural-Selectionn/maibot-prompt-market
              </a>
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>取消</AlertDialogCancel>
            <AlertDialogAction onClick={openMarket}>确认前往</AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  )
}
