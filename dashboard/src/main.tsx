import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClientProvider } from '@tanstack/react-query'
import { RouterProvider } from '@tanstack/react-router'

import './index.css'
import './styles/motion.css'
import './styles/controls.css'
import './styles/millennium.css'
import './styles/modern.css'
import './styles/surfaces.css'
import './styles/data-browser.css'
import './styles/workspace.css'
import './styles/management.css'
import './styles/conversation.css'
import './styles/mobile.css'
import './styles/desktop-embedded.css'
import { ElectronShell } from './components/electron/electron-shell'
import { AnnouncerProvider } from './components/ui/announcer'
import { AssetStoreProvider } from './components/asset-provider'
import { MotionProvider } from './components/motion'
import { RestartOverlay } from './components/restart-overlay'
import { ThemeProvider } from './components/theme-provider'
import { TourProvider } from './components/tour/tour-provider'
import { LazyTourRenderer } from './components/tour/lazy-tour-renderer'
import { BootErrorScreen } from './components/boot-error-screen'
import { ErrorBoundary } from './components/error-boundary'
import { installMillenniumIconStyle } from './components/ui/millennium-icon-set'
import { Toaster } from './components/ui/toaster'
import { CodeUpdateConfirmation } from './components/code-update-confirmation'
import { applyDesktopEmbedding } from './lib/desktop-host'
import { RestartProvider } from './lib/restart-context'
import { isElectron } from './lib/runtime'
import { queryClient } from './lib/query'
import { router } from './router'
import { bootstrapHostRuntime } from './host/api'
import { HostRuntimeObserver, HostVersionCompatibility } from './host/HostRuntimeObserver'

installMillenniumIconStyle()
applyDesktopEmbedding()

function initI18n(): Promise<unknown> {
  return import('./i18n')
}

const root = createRoot(document.getElementById('root')!)
void Promise.all([initI18n(), bootstrapHostRuntime()])
  .then(() =>
    root.render(
      <StrictMode>
        <ErrorBoundary>
          <QueryClientProvider client={queryClient}>
            <AnnouncerProvider>
              <AssetStoreProvider>
                <ThemeProvider defaultTheme="system">
                  <HostRuntimeObserver />
                  <HostVersionCompatibility />
                  <MotionProvider>
                    <RestartProvider>
                      <TourProvider>
                        {isElectron() && <ElectronShell />}
                        <RouterProvider router={router} />
                        <LazyTourRenderer />
                        <Toaster />
                        <CodeUpdateConfirmation />
                        <RestartOverlay />
                      </TourProvider>
                    </RestartProvider>
                  </MotionProvider>
                </ThemeProvider>
              </AssetStoreProvider>
            </AnnouncerProvider>
          </QueryClientProvider>
        </ErrorBoundary>
      </StrictMode>
    )
  )
  .catch((error: unknown) => {
    root.render(
      <BootErrorScreen message={error instanceof Error ? error.message : String(error)} />
    )
  })
