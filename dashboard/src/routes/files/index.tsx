import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { useState, type ReactNode } from 'react'
import { useTranslation } from 'react-i18next'

import { useFeatureFlags } from '@/hooks/use-feature-flags'
import { useHostRuntime } from '@/host/state'

import { Button } from '@/components/ui/button'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { PageFrame } from '@/components/ui/surface'
import {
  downloadFile,
  listFileChats,
  listFiles,
  readFileText,
  removeFile,
  sendFile,
  uploadFile,
} from '@/lib/files-api'
import type { FileText, StoredFile } from '@/lib/files-api'

const ALL_CHATS_VALUE = '__all__'
const bytes = (size: number) => `${(size / 1024 ** 2).toFixed(2)} MiB`

export function FilesPage({ headerActions }: { headerActions?: ReactNode }) {
  const { t } = useTranslation()
  const { flags, error: configError } = useFeatureFlags()
  const filesEnabled = flags?.files === true
  const { selected_bot_id } = useHostRuntime()
  const queryClient = useQueryClient()
  const filesKey = ['files', selected_bot_id]
  const [chat, setChat] = useState('')
  const [offset, setOffset] = useState(0)
  const [busy, setBusy] = useState(false)
  const [actionError, setActionError] = useState('')
  const [notice, setNotice] = useState('')
  const [preview, setPreview] = useState<{ file: StoredFile; content: FileText }>()
  const [encoding, setEncoding] = useState('utf-8-sig')
  const { data, error: listError } = useQuery({
    queryKey: [...filesKey, 'list', chat, offset],
    queryFn: ({ signal }) => listFiles(chat || undefined, offset, signal),
    enabled: filesEnabled,
  })
  const { data: chats = [], error: chatsError } = useQuery({
    queryKey: [...filesKey, 'chats'],
    queryFn: ({ signal }) => listFileChats(signal),
    enabled: filesEnabled,
  })
  const error = actionError || listError?.message || chatsError?.message
  const refresh = () => queryClient.invalidateQueries({ queryKey: filesKey })

  async function run(action: () => Promise<unknown>, changesFiles = false) {
    setBusy(true)
    setActionError('')
    setNotice('')
    try {
      await action()
      if (changesFiles) await queryClient.invalidateQueries({ queryKey: [...filesKey, 'list'] })
    } catch (e) {
      setActionError(String(e))
    } finally {
      setBusy(false)
    }
  }
  async function showText(file: StoredFile, start = 0) {
    setPreview({ file, content: await readFileText(file.file_ref, start, encoding) })
  }
  function changePage(nextOffset: number) {
    setPreview(undefined)
    setOffset(nextOffset)
  }
  const pageHeader = (
    <div className="flex items-center justify-between gap-4">
      <h1 className="min-w-0 text-xl font-semibold">{t('files.title')}</h1>
      {headerActions}
    </div>
  )
  if (!filesEnabled)
    return (
      <PageFrame className="space-y-3 p-4">
        {pageHeader}
        <p role={configError ? 'alert' : 'status'}>
          {configError || t(flags ? 'files.disabled' : 'common.loading')}
        </p>
        {flags && (
          <Link to="/config/bot" className="underline">
            {t('files.openSettings')}
          </Link>
        )}
      </PageFrame>
    )
  return (
    <PageFrame className="space-y-4 p-4">
      {pageHeader}
      <p className="text-muted-foreground text-sm">{t('files.description')}</p>
      {data && (
        <p className="text-sm">
          {t('files.storage')}: {bytes(data.usage.used_bytes)} / {bytes(data.usage.max_bytes)} ·{' '}
          {t('files.reserved')}: {bytes(data.usage.reserved_bytes)} · {t('files.maximum')}:{' '}
          {bytes(data.usage.max_file_bytes)}
        </p>
      )}
      <div className="flex flex-wrap items-center gap-2">
        <Select
          disabled={busy}
          value={chat || ALL_CHATS_VALUE}
          onValueChange={(value) => {
            setChat(value === ALL_CHATS_VALUE ? '' : value)
            changePage(0)
          }}
        >
          <SelectTrigger aria-label={t('files.chat')} className="w-auto max-w-full min-w-[10rem]">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value={ALL_CHATS_VALUE}>{t('files.allChats')}</SelectItem>
            {chats.map((item) => (
              <SelectItem key={item.session_id} value={item.session_id}>
                {item.name}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <Button disabled={busy} variant="outline" onClick={() => run(refresh)}>
          {t('files.refresh')}
        </Button>
        <div className="flex items-center gap-2 text-sm">
          <label htmlFor="files-encoding-select">{t('files.encoding')}</label>
          <Select value={encoding} onValueChange={setEncoding}>
            <SelectTrigger id="files-encoding-select" className="w-[8.5rem]">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {['utf-8-sig', 'utf-8', 'utf-16', 'gb18030'].map((value) => (
                <SelectItem key={value} value={value}>
                  {value}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </div>
        <label className="text-sm">
          {t('files.upload')}
          <input
            className="block max-w-full"
            type="file"
            disabled={busy || !chat}
            onChange={(e) => {
              const file = e.target.files?.[0]
              e.target.value = ''
              if (file) void run(() => uploadFile(file, chat), true)
            }}
          />
        </label>
      </div>
      {!chat && <p className="text-muted-foreground text-sm">{t('files.chooseChat')}</p>}
      {error && (
        <p role="alert" className="text-destructive whitespace-pre-wrap">
          {error}
        </p>
      )}
      {notice && <p role="status">{notice}</p>}
      <div className="space-y-2">
        {data?.items.map((file) => (
          <article key={file.file_ref} className="space-y-2 rounded border p-3">
            <div className="font-medium break-all">
              {file.name}{' '}
              <span className="text-muted-foreground font-normal">{bytes(file.size)}</span>
            </div>
            <p className="text-muted-foreground text-sm">
              {t(`files.state.${file.state}`, { defaultValue: file.state })} ·{' '}
              {t(file.origin === 'remote' ? 'files.remote' : 'files.original')} ·{' '}
              {file.chats?.map((c) => c.name).join('、')}
            </p>
            {file.error && <p className="text-destructive text-sm">{file.error}</p>}
            <div className="flex flex-wrap gap-2">
              <Button
                size="sm"
                variant="outline"
                disabled={busy}
                onClick={() => run(() => downloadFile(file), file.state !== 'ready')}
              >
                {t('files.download')}
              </Button>
              {/\.(txt|md|markdown|csv|json)$/i.test(file.name) && (
                <Button
                  size="sm"
                  variant="outline"
                  disabled={busy}
                  onClick={() => run(() => showText(file), file.state !== 'ready')}
                >
                  {t('files.read')}
                </Button>
              )}
              <Select
                value=""
                disabled={busy}
                onValueChange={(target) => {
                  if (
                    target &&
                    window.confirm(
                      t('files.confirmSend', {
                        name: chats.find((c) => c.session_id === target)?.name,
                      })
                    )
                  ) {
                    void run(async () => {
                      const result = await sendFile(file.file_ref, target)
                      setNotice(t(`files.delivery.${result.status}`))
                    }, true)
                  }
                }}
              >
                <SelectTrigger
                  controlSize="sm"
                  aria-label={t('files.sendTo')}
                  className="w-auto max-w-full min-w-[7.5rem]"
                >
                  <SelectValue placeholder={t('files.sendTo')} />
                </SelectTrigger>
                <SelectContent>
                  {chats.map((c) => (
                    <SelectItem key={c.session_id} value={c.session_id}>
                      {c.name}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
              {file.origin === 'remote' && file.state === 'ready' && (
                <Button
                  size="sm"
                  variant="outline"
                  disabled={busy}
                  onClick={() => run(() => removeFile(file.file_ref, true), true)}
                >
                  {t('files.clearCache')}
                </Button>
              )}
              <Button
                size="sm"
                variant="destructive"
                disabled={busy}
                onClick={() => {
                  if (window.confirm(t('files.confirmDelete', { name: file.name })))
                    void run(() => removeFile(file.file_ref, false), true)
                }}
              >
                {t('files.delete')}
              </Button>
            </div>
          </article>
        ))}
      </div>
      {data?.items.length === 0 && <p>{t('files.empty')}</p>}
      <div className="flex gap-2">
        <Button
          disabled={busy || offset === 0}
          variant="outline"
          onClick={() => changePage(offset - 50)}
        >
          {t('files.previous')}
        </Button>
        <Button
          disabled={busy || (data?.items.length ?? 0) < 50}
          variant="outline"
          onClick={() => changePage(offset + 50)}
        >
          {t('files.next')}
        </Button>
      </div>
      {preview && (
        <section className="space-y-2 rounded border p-3">
          <h2 className="font-semibold break-all">{preview.file.name}</h2>
          <p className="text-sm">
            {preview.content.offset}–{preview.content.next_offset} /{' '}
            {preview.content.total_characters}
          </p>
          <Button
            variant="outline"
            disabled={busy}
            onClick={() => run(() => showText(preview.file))}
          >
            {t('files.refresh')}
          </Button>
          <pre className="bg-muted max-h-96 overflow-auto p-3 text-sm break-all whitespace-pre-wrap">
            {preview.content.text}
          </pre>
          <Button
            variant="outline"
            disabled={busy || preview.content.next_offset >= preview.content.total_characters}
            onClick={() => run(() => showText(preview.file, preview.content.next_offset))}
          >
            {t('files.next')}
          </Button>
          <Button variant="ghost" onClick={() => setPreview(undefined)}>
            {t('files.close')}
          </Button>
        </section>
      )}
    </PageFrame>
  )
}
