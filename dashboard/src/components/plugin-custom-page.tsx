import { useNavigate } from '@tanstack/react-router'
import { useCallback, useEffect, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'

import { Alert, AlertDescription } from '@/components/ui/alert'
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
import { Card } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { backendApi } from '@/lib/http'
import { readPluginPageState } from '@/lib/plugin-api-arguments'
import { customPageDocument, parseCustomPageRequest } from '@/lib/plugin-custom-page'
import { pluginPageFonts, readPluginPageTheme } from '@/lib/plugin-page-theme'
import type { PluginPageContext, PluginPageFont } from '@/lib/plugin-page-theme'
import {
  getCachedCustomPageDocument,
  getCustomPageDocument,
  invalidateCustomPageDocuments,
  invokePluginWebUI,
  refreshPluginWebUI,
  uploadPluginWebUI,
} from '@/lib/plugin-webui'
import type { CustomPage, WebUIPage } from '@/lib/plugin-webui'
import { USER_DATA_MIGRATION_ENABLED } from '@/lib/release-features'
import { prepareUploadImage } from '@/lib/upload-image'

const REQUESTS_PER_SECOND = 60
const REQUEST_BURST = 600

interface CustomPageProps {
  pluginId: string
  page: CustomPage
  pages: WebUIPage[]
  embedded?: boolean
  initialState?: Record<string, string>
  searchStr?: string
}

export function PluginCustomPage(props: CustomPageProps) {
  const [generation, setGeneration] = useState(0)
  return (
    <CustomPageSession
      key={generation}
      {...props}
      onReload={() => setGeneration((value) => value + 1)}
    />
  )
}

function CustomPageSession({
  pluginId,
  page,
  pages,
  embedded = false,
  initialState,
  searchStr,
  onReload,
}: CustomPageProps & { onReload: () => void }) {
  const { t, i18n } = useTranslation()
  const navigate = useNavigate()
  const frame = useRef<HTMLIFrameElement>(null)
  const port = useRef<MessagePort | null>(null)
  const controller = useRef<AbortController | null>(null)
  const loaded = useRef(false)
  const connected = useRef(false)
  const [pageState] = useState(() => initialState ?? readPluginPageState(searchStr))
  // getRandomValues also works on public HTTP deployments where randomUUID is unavailable.
  const [nonce] = useState(() =>
    Array.from(crypto.getRandomValues(new Uint32Array(4)), (value) =>
      value.toString(16).padStart(8, '0')
    ).join('')
  )
  const probes = useRef<HTMLDivElement>(null)
  const themeFonts = useRef(new Map<string, PluginPageFont>())
  const context = useRef<PluginPageContext>({
    theme: 'light',
    language: i18n.language,
    dashboardStyle: 'modern',
    styles: '',
  })
  const [cachedDocument] = useState(() =>
    getCachedCustomPageDocument(pluginId, page.id, page.document_revision)
  )
  const [source, setSource] = useState<string | null>(() =>
    cachedDocument !== null ? customPageDocument(cachedDocument, nonce) : null
  )
  const [height, setHeight] = useState(384)
  const [error, setError] = useState<string | null>(null)
  const [stopped, setStopped] = useState(false)
  const [reloading, setReloading] = useState(false)
  const [confirmation, setConfirmation] = useState<string | null>(null)
  const confirm = useRef<((accepted: boolean) => void) | null>(null)
  const fillsViewport = page.layout === 'viewport'

  const updateViewport = useCallback(() => {
    if (!frame.current || !port.current) return
    const bounds = frame.current.getBoundingClientRect()
    port.current.postMessage({
      type: 'viewport',
      top: Math.max(0, -bounds.top),
      height: Math.max(1, Math.min(bounds.bottom, window.innerHeight) - Math.max(0, bounds.top)),
    })
  }, [])

  useEffect(() => {
    const iframe = frame.current
    if (!iframe) return
    let scheduled = 0
    const schedule = () => {
      if (!scheduled) {
        scheduled = requestAnimationFrame(() => {
          scheduled = 0
          updateViewport()
        })
      }
    }
    const observer = new ResizeObserver(schedule)
    observer.observe(iframe)
    window.addEventListener('scroll', schedule, true)
    window.addEventListener('resize', schedule)
    return () => {
      observer.disconnect()
      cancelAnimationFrame(scheduled)
      window.removeEventListener('scroll', schedule, true)
      window.removeEventListener('resize', schedule)
    }
  }, [source, stopped, updateViewport])

  useEffect(() => {
    let scheduled = 0
    let disposed = false
    const update = () => {
      scheduled = 0
      if (!probes.current) return
      const snapshot = readPluginPageTheme(probes.current, i18n.language)
      if (JSON.stringify(snapshot) !== JSON.stringify(context.current)) {
        context.current = snapshot
        port.current?.postMessage({ type: 'context', context: snapshot })
      }
      void pluginPageFonts(snapshot.styles)
        .then((fonts) => {
          if (disposed) return
          const added = fonts.filter((font) => !themeFonts.current.has(font.id))
          for (const font of added) themeFonts.current.set(font.id, font)
          if (added.length) port.current?.postMessage({ type: 'fonts', fonts: added })
        })
        .catch((error) => {
          if (!disposed) setError(String(error))
        })
    }
    const schedule = () => {
      if (!scheduled) scheduled = requestAnimationFrame(update)
    }
    update()
    const observer = new MutationObserver(schedule)
    observer.observe(document.documentElement, { attributes: true })
    window.addEventListener('resize', schedule)
    document.fonts?.addEventListener('loadingdone', schedule)
    return () => {
      disposed = true
      observer.disconnect()
      cancelAnimationFrame(scheduled)
      window.removeEventListener('resize', schedule)
      document.fonts?.removeEventListener('loadingdone', schedule)
    }
  }, [i18n.language])

  useEffect(() => {
    const operation = new AbortController()
    controller.current = operation
    if (cachedDocument === null) {
      void getCustomPageDocument(pluginId, page.id, page.document_revision, operation.signal)
        .then((document) => {
          if (operation.signal.aborted) return
          setSource(customPageDocument(document, nonce))
        })
        .catch((error) => {
          if (!operation.signal.aborted) setError(String(error))
        })
    }
    return () => {
      operation.abort()
      port.current?.close()
      port.current = null
      confirm.current?.(false)
      confirm.current = null
    }
  }, [cachedDocument, pluginId, page.id, page.document_revision, nonce])

  const reload = async () => {
    setReloading(true)
    setError(null)
    try {
      await backendApi.post(
        `/api/webui/plugins/runtime/webui/${encodeURIComponent(pluginId)}/reload`,
        {}
      )
      invalidateCustomPageDocuments(pluginId)
      await refreshPluginWebUI(true)
      onReload()
    } catch (error) {
      setError(String(error))
      setReloading(false)
    }
  }

  const stop = useCallback((reason: string) => {
    setError(reason)
    controller.current?.abort()
    port.current?.close()
    port.current = null
    confirm.current?.(false)
    confirm.current = null
    setConfirmation(null)
    setStopped(true)
  }, [])

  const connect = useCallback(() => {
    // A navigated frame must never receive a new authenticated bridge.
    if (connected.current) return
    connected.current = true
    if (!frame.current?.contentWindow || !controller.current) return
    const channel = new MessageChannel()
    port.current = channel.port1
    const signal = controller.current.signal
    let inflight = 0
    let tokens = REQUEST_BURST
    let refill = performance.now()
    let layoutTokens = 100
    let layoutRefill = refill
    const ids = new Set<number>()
    const operations = new Map<number, AbortController>()
    channel.port1.onmessage = async (event) => {
      if (signal.aborted) return
      const now = performance.now()
      if (event.data?.type === 'layout') {
        if (page.layout !== 'document') return
        layoutTokens = Math.min(100, layoutTokens + (now - layoutRefill) / 50)
        layoutRefill = now
        if (layoutTokens < 1) {
          stop(t('pluginWebUI.customStopLayoutRate'))
          return
        }
        layoutTokens -= 1
        const nextHeight = event.data.height
        if (Number.isSafeInteger(nextHeight) && nextHeight > 0 && nextHeight <= 30000)
          setHeight(nextHeight)
        else {
          stop(t('pluginWebUI.customStopHeight'))
        }
        return
      }
      tokens = Math.min(REQUEST_BURST, tokens + ((now - refill) * REQUESTS_PER_SECOND) / 1000)
      refill = now
      // Flooding closes this page's bridge instead of growing a queue in the host.
      if (tokens < 1) {
        stop(
          t('pluginWebUI.customStopRequestRate', {
            rate: REQUESTS_PER_SECOND,
            burst: REQUEST_BURST,
          })
        )
        return
      }
      tokens -= 1
      if (event.data?.kind === 'cancel' && Number.isSafeInteger(event.data.id)) {
        operations.get(event.data.id)?.abort()
        return
      }
      let id: number | undefined =
        Number.isSafeInteger(event.data?.id) && event.data.id > 0 ? event.data.id : undefined
      try {
        const request = parseCustomPageRequest(event.data, page)
        id = request.id
        if (ids.has(id)) {
          stop(t('pluginWebUI.customStopDuplicateId'))
          return
        }
        if (inflight >= 2) throw new Error('Concurrency limit reached')
        ids.add(id)
        inflight += 1
        // Cancellation owns the whole request, including confirmation and image preparation.
        const operation = new AbortController()
        operations.set(id, operation)
        const abort = () => operation.abort()
        signal.addEventListener('abort', abort, { once: true })
        try {
          if (request.kind === 'navigate') {
            if (!pages.some((target) => target.id === request.name))
              throw new Error('Page is not declared by this plugin')
            if (
              USER_DATA_MIGRATION_ENABLED &&
              pluginId === 'Mai-with-u.qq-adapter' &&
              request.name === 'group-mappings' &&
              request.args.view === 'injection'
            ) {
              channel.port1.postMessage({ id, result: null })
              void navigate({
                to: '/data-transfer',
                search: {
                  tab: 'user-migration',
                  ...(typeof request.args.source === 'string'
                    ? { source: request.args.source }
                    : {}),
                  ...(typeof request.args.target === 'string'
                    ? { target: request.args.target }
                    : {}),
                  ...(request.args.fromMapping === true ? { fromMapping: true } : {}),
                },
              })
              return
            }
            channel.port1.postMessage({ id, result: null })
            void navigate({
              to: '/extensions/$pluginId/$pageId',
              params: { pluginId, pageId: request.name },
              search: Object.keys(request.args).length ? { state: request.args } : {},
            })
            return
          }
          const binding =
            request.kind === 'uploads'
              ? page.actions[page.uploads![request.name].action]
              : page[request.kind][request.name]
          if (request.kind !== 'queries' && binding.confirmation) {
            if (confirm.current) throw new Error('Another confirmation is open')
            const accepted = await new Promise<boolean>((resolve) => {
              const cancel = () => finish(false)
              const timer = window.setTimeout(cancel, 45000)
              const finish = (accepted: boolean) => {
                window.clearTimeout(timer)
                operation.signal.removeEventListener('abort', cancel)
                confirm.current = null
                setConfirmation(null)
                resolve(accepted)
              }
              confirm.current = finish
              operation.signal.addEventListener('abort', cancel, { once: true })
              setConfirmation(binding.confirmation)
            })
            if (!accepted || operation.signal.aborted) throw new Error('Action cancelled')
          }
          let result: unknown
          if (request.kind === 'uploads') {
            const upload = page.uploads[request.name]
            const prepared = upload.image_max_edge
              ? await prepareUploadImage(request.file!, upload.image_max_edge)
              : { file: request.file! }
            if (operation.signal.aborted) throw new DOMException('Upload cancelled', 'AbortError')
            if (prepared.file.size > 20 * 1024 * 1024) throw new Error('File exceeds 20 MiB')
            result = await uploadPluginWebUI(
              pluginId,
              page.id,
              request.name,
              prepared.file,
              request.args,
              (percent) => {
                if (!operation.signal.aborted)
                  channel.port1.postMessage({ id, type: 'progress', percent })
              },
              operation.signal,
              !!binding.confirmation
            )
          } else
            result = await invokePluginWebUI(
              pluginId,
              page.id,
              request.kind,
              request.name,
              request.args,
              request.kind === 'actions' && !!binding.confirmation,
              operation.signal
            )
          if (!operation.signal.aborted) channel.port1.postMessage({ id, result })
        } finally {
          signal.removeEventListener('abort', abort)
          operations.delete(id)
          inflight -= 1
          ids.delete(id)
        }
      } catch (error) {
        if (!signal.aborted && id !== undefined)
          channel.port1.postMessage({ id, error: String(error) })
      }
    }
    // srcdoc has an opaque origin; a dedicated transferred port carries only this page's calls.
    frame.current.contentWindow.postMessage(
      {
        type: 'maibot:connect',
        context: context.current,
        page: { id: page.id, layout: page.layout, state: pageState },
        fonts: Array.from(themeFonts.current.values()),
      },
      '*',
      [channel.port2]
    )
    updateViewport()
  }, [navigate, page, pages, pageState, pluginId, stop, t, updateViewport])

  useEffect(() => {
    if (!source) return
    const timer = window.setTimeout(() => {
      if (!connected.current) {
        stop(t('pluginWebUI.customStopTimeout'))
      }
    }, 10000)
    return () => window.clearTimeout(timer)
  }, [source, stop, t])

  useEffect(() => {
    const ready = (event: MessageEvent) => {
      if (
        event.source === frame.current?.contentWindow &&
        event.origin === 'null' &&
        event.data?.type === 'maibot:ready' &&
        event.data.nonce === nonce
      )
        connect()
    }
    window.addEventListener('message', ready)
    return () => window.removeEventListener('message', ready)
  }, [connect, nonce])

  function resolveConfirmation(accepted: boolean) {
    confirm.current?.(accepted)
    confirm.current = null
    setConfirmation(null)
  }

  return (
    <div
      data-plugin-viewport={fillsViewport || undefined}
      className={fillsViewport ? 'flex h-full min-h-0 flex-col gap-3 p-4' : 'space-y-3 p-4'}
    >
      <div
        ref={probes}
        aria-hidden="true"
        inert
        className="pointer-events-none invisible fixed top-0 -left-[10000px]"
        data-dashboard-main="true"
      >
        <Button data-theme-probe="button" variant="outline">
          Button
        </Button>
        <Button data-theme-probe="primary">Primary</Button>
        <Button data-theme-probe="danger" variant="destructive">
          Danger
        </Button>
        <Card data-theme-probe="card">Card</Card>
        <Input data-theme-probe="input" tabIndex={-1} />
        <span data-theme-probe="muted" className="text-muted-foreground">
          Text
        </span>
        <div data-theme-probe="background" className="bg-background" />
        <div data-theme-probe="soft" className="bg-muted" />
      </div>
      {!embedded && (
        <div className="flex items-center justify-between gap-3">
          <h1 className="text-lg font-semibold">{page.title}</h1>
          <div className="flex gap-2">
            <Button
              variant="outline"
              onClick={() => stop(t('pluginWebUI.customStopManual'))}
              disabled={stopped}
            >
              {t('pluginWebUI.customStop')}
            </Button>
            <Button variant="outline" onClick={() => void reload()} disabled={reloading}>
              {t('pluginWebUI.customReload')}
            </Button>
          </div>
        </div>
      )}
      {!embedded && page.description && (
        <p className="text-muted-foreground text-sm">{page.description}</p>
      )}
      {error && (
        <Alert variant="destructive">
          <AlertDescription>
            {error}
            {embedded && (
              <Button variant="outline" onClick={() => void reload()} disabled={reloading}>
                重试
              </Button>
            )}
          </AlertDescription>
        </Alert>
      )}
      {!source && !error && !stopped && <p>{t('pluginWebUI.loading')}</p>}
      {stopped ? (
        <p>{t('pluginWebUI.customStopped')}</p>
      ) : (
        source && (
          <iframe
            ref={frame}
            title={page.title}
            sandbox="allow-scripts allow-forms"
            referrerPolicy="no-referrer"
            allow="camera 'none'; microphone 'none'; geolocation 'none'; clipboard-read 'none'; clipboard-write 'none'"
            srcDoc={source}
            onLoad={() => {
              if (loaded.current) stop(t('pluginWebUI.customStopNavigation'))
              loaded.current = true
            }}
            style={fillsViewport ? undefined : { height, minHeight: 384 }}
            className={
              fillsViewport ? 'block min-h-0 w-full flex-1 border-0' : 'block w-full border-0'
            }
          />
        )
      )}
      <AlertDialog
        open={confirmation !== null}
        onOpenChange={(open) => {
          if (!open) resolveConfirmation(false)
        }}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t('pluginWebUI.confirmTitle')}</AlertDialogTitle>
            <AlertDialogDescription className="whitespace-pre-line">
              {confirmation}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{t('pluginWebUI.cancel')}</AlertDialogCancel>
            <AlertDialogAction onClick={() => resolveConfirmation(true)}>
              {t('pluginWebUI.confirm')}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  )
}
