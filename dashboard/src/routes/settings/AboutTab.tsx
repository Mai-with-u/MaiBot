import { Card } from '@/components/ui/card'
import { useTranslation } from 'react-i18next'

import { Button } from '@/components/ui/button'
import { ScrollArea } from '@/components/ui/scroll-area'

import { APP_NAME, APP_VERSION } from '@/lib/version'

import { LibraryItem } from './LibraryItem'

export function AboutTab() {
  const { t } = useTranslation()

  return (
    <div className="space-y-4 sm:space-y-6">
      {/* GitHub 开源地址 */}
      <Card className="p-4 sm:p-6">
        <div className="flex items-start gap-3 sm:gap-4">
          <div className="bg-primary/10 shrink-0 rounded-lg p-2 sm:p-3">
            <svg
              className="text-primary h-6 w-6 sm:h-8 sm:w-8"
              fill="currentColor"
              viewBox="0 0 24 24"
              aria-hidden="true"
            >
              <path
                fillRule="evenodd"
                d="M12 2C6.477 2 2 6.484 2 12.017c0 4.425 2.865 8.18 6.839 9.504.5.092.682-.217.682-.483 0-.237-.008-.868-.013-1.703-2.782.605-3.369-1.343-3.369-1.343-.454-1.158-1.11-1.466-1.11-1.466-.908-.62.069-.608.069-.608 1.003.07 1.531 1.032 1.531 1.032.892 1.53 2.341 1.088 2.91.832.092-.647.35-1.088.636-1.338-2.22-.253-4.555-1.113-4.555-4.951 0-1.093.39-1.988 1.029-2.688-.103-.253-.446-1.272.098-2.65 0 0 .84-.27 2.75 1.026A9.564 9.564 0 0112 6.844c.85.004 1.705.115 2.504.337 1.909-1.296 2.747-1.027 2.747-1.027.546 1.379.202 2.398.1 2.651.64.7 1.028 1.595 1.028 2.688 0 3.848-2.339 4.695-4.566 4.943.359.309.678.92.678 1.855 0 1.338-.012 2.419-.012 2.747 0 .268.18.58.688.482A10.019 10.019 0 0022 12.017C22 6.484 17.522 2 12 2z"
                clipRule="evenodd"
              />
            </svg>
          </div>
          <div className="min-w-0 flex-1">
            <h3 className="text-foreground mb-2 text-base font-semibold sm:text-lg">
              {t('settings.about.openSource')}
            </h3>
            <p className="text-muted-foreground mb-3 text-sm sm:text-base">
              {t('settings.about.openSourceDesc')}
            </p>
            <Button asChild>
              <a
                href="https://github.com/Mai-with-u/MaiBot"
                target="_blank"
                rel="noopener noreferrer"
              >
                <svg className="h-4 w-4" fill="currentColor" viewBox="0 0 24 24" aria-hidden="true">
                  <path
                    fillRule="evenodd"
                    d="M12 2C6.477 2 2 6.484 2 12.017c0 4.425 2.865 8.18 6.839 9.504.5.092.682-.217.682-.483 0-.237-.008-.868-.013-1.703-2.782.605-3.369-1.343-3.369-1.343-.454-1.158-1.11-1.466-1.11-1.466-.908-.62.069-.608.069-.608 1.003.07 1.531 1.032 1.531 1.032.892 1.53 2.341 1.088 2.91.832.092-.647.35-1.088.636-1.338-2.22-.253-4.555-1.113-4.555-4.951 0-1.093.39-1.988 1.029-2.688-.103-.253-.446-1.272.098-2.65 0 0 .84-.27 2.75 1.026A9.564 9.564 0 0112 6.844c.85.004 1.705.115 2.504.337 1.909-1.296 2.747-1.027 2.747-1.027.546 1.379.202 2.398.1 2.651.64.7 1.028 1.595 1.028 2.688 0 3.848-2.339 4.695-4.566 4.943.359.309.678.92.678 1.855 0 1.338-.012 2.419-.012 2.747 0 .268.18.58.688.482A10.019 10.019 0 0022 12.017C22 6.484 17.522 2 12 2z"
                    clipRule="evenodd"
                  />
                </svg>
                {t('settings.about.visitGitHub')}
                <svg className="h-4 w-4" fill="none" viewBox="0 0 24 24" stroke="currentColor">
                  <path
                    strokeLinecap="round"
                    strokeLinejoin="round"
                    strokeWidth={2}
                    d="M10 6H6a2 2 0 00-2 2v10a2 2 0 002 2h10a2 2 0 002-2v-4M14 4h6m0 0v6m0-6L10 14"
                  />
                </svg>
              </a>
            </Button>
          </div>
        </div>
      </Card>

      {/* 应用信息 */}
      <Card className="p-4 sm:p-6">
        <h3 className="mb-3 text-base font-semibold sm:mb-4 sm:text-lg">
          {t('settings.about.aboutApp')} {APP_NAME}
        </h3>
        <div className="text-muted-foreground space-y-2 text-xs sm:text-sm">
          <p>
            {t('settings.about.version')} {APP_VERSION}
          </p>
          <p>{t('settings.about.appDesc')}</p>
        </div>
      </Card>

      {/* 作者信息 */}
      <Card className="p-4 sm:p-6">
        <h3 className="mb-3 text-base font-semibold sm:mb-4 sm:text-lg">
          {t('settings.about.author')}
        </h3>
        <div className="space-y-3">
          <div className="space-y-1">
            <p className="text-sm font-medium">{t('settings.about.maimaiCore')}</p>
            <p className="text-muted-foreground text-xs sm:text-sm">Mai-with-u</p>
          </div>
          <div className="space-y-1">
            <p className="text-sm font-medium">WebUI</p>
            <p className="text-muted-foreground text-xs sm:text-sm">
              Mai-with-u{' '}
              <a
                href="https://github.com/DrSmoothl"
                target="_blank"
                rel="noopener noreferrer"
                className="text-primary underline"
              >
                @MotricSeven
              </a>
            </p>
          </div>
        </div>
      </Card>

      {/* 技术栈 */}
      <Card className="p-4 sm:p-6">
        <h3 className="mb-3 text-base font-semibold sm:mb-4 sm:text-lg">
          {t('settings.about.techStack')}
        </h3>
        <div className="text-muted-foreground grid grid-cols-1 gap-3 text-xs sm:grid-cols-2 sm:text-sm">
          <div className="space-y-1.5">
            <p className="text-foreground font-medium">{t('settings.about.frontendFramework')}</p>
            <ul className="list-inside list-disc space-y-0.5">
              <li>React 19.2.0</li>
              <li>TypeScript 5.7.2</li>
              <li>Vite 6.0.7</li>
              <li>TanStack Router 1.94.2</li>
            </ul>
          </div>
          <div className="space-y-1.5">
            <p className="text-foreground font-medium">{t('settings.about.uiComponents')}</p>
            <ul className="list-inside list-disc space-y-0.5">
              <li>shadcn/ui</li>
              <li>Radix UI</li>
              <li>Tailwind CSS 4.2.1</li>
              <li>Lucide Icons</li>
            </ul>
          </div>
          <div className="space-y-1.5">
            <p className="text-foreground font-medium">{t('settings.about.backend')}</p>
            <ul className="list-inside list-disc space-y-0.5">
              <li>Python 3.12+</li>
              <li>FastAPI</li>
              <li>Uvicorn</li>
              <li>WebSocket</li>
            </ul>
          </div>
          <div className="space-y-1.5">
            <p className="text-foreground font-medium">{t('settings.about.buildTool')}</p>
            <ul className="list-inside list-disc space-y-0.5">
              <li>Bun / npm</li>
              <li>ESLint 9.17.0</li>
            </ul>
          </div>
        </div>
      </Card>

      {/* 开源感谢 */}
      <Card className="p-4 sm:p-6">
        <h3 className="mb-3 text-base font-semibold sm:mb-4 sm:text-lg">
          {t('settings.about.openSourceThanks')}
        </h3>
        <p className="text-muted-foreground mb-3 text-xs sm:text-sm">
          {t('settings.about.openSourceThanksDesc')}
        </p>
        <ScrollArea className="h-[300px] sm:h-[400px]">
          <div className="space-y-4 pr-4">
            {/* UI 框架 */}
            <div className="space-y-2">
              <p className="text-foreground text-sm font-medium">
                {t('settings.about.uiFrameworkGroup')}
              </p>
              <div className="grid gap-2 text-xs sm:text-sm">
                <LibraryItem
                  name="React"
                  description={t('settings.about.lib.react')}
                  license="MIT"
                />
                <LibraryItem
                  name="shadcn/ui"
                  description={t('settings.about.lib.shadcn')}
                  license="MIT"
                />
                <LibraryItem
                  name="Radix UI"
                  description={t('settings.about.lib.radix')}
                  license="MIT"
                />
                <LibraryItem
                  name="Tailwind CSS"
                  description={t('settings.about.lib.tailwind')}
                  license="MIT"
                />
                <LibraryItem
                  name="Lucide React"
                  description={t('settings.about.lib.lucide')}
                  license="ISC"
                />
                <LibraryItem
                  name="Iconify React"
                  description={t('settings.about.lib.iconifyReact')}
                  license="MIT"
                />
                <LibraryItem
                  name="Streamline Sharp"
                  description={t('settings.about.lib.streamlineSharp')}
                  license="CC BY 4.0"
                />
                <LibraryItem
                  name="Streamline Block"
                  description={t('settings.about.lib.streamlineBlock')}
                  license="CC BY 4.0"
                />
              </div>
            </div>

            {/* 路由与状态 */}
            <div className="space-y-2">
              <p className="text-foreground text-sm font-medium">
                {t('settings.about.routingStateGroup')}
              </p>
              <div className="grid gap-2 text-xs sm:text-sm">
                <LibraryItem
                  name="TanStack Router"
                  description={t('settings.about.lib.tanstackRouter')}
                  license="MIT"
                />
                <LibraryItem
                  name="Zustand"
                  description={t('settings.about.lib.zustand')}
                  license="MIT"
                />
              </div>
            </div>

            {/* 表单与验证 */}
            <div className="space-y-2">
              <p className="text-foreground text-sm font-medium">{t('settings.about.formGroup')}</p>
              <div className="grid gap-2 text-xs sm:text-sm">
                <LibraryItem
                  name="React Hook Form"
                  description={t('settings.about.lib.reactHookForm')}
                  license="MIT"
                />
                <LibraryItem name="Zod" description={t('settings.about.lib.zod')} license="MIT" />
              </div>
            </div>

            {/* 工具库 */}
            <div className="space-y-2">
              <p className="text-foreground text-sm font-medium">
                {t('settings.about.utilsGroup')}
              </p>
              <div className="grid gap-2 text-xs sm:text-sm">
                <LibraryItem name="clsx" description={t('settings.about.lib.clsx')} license="MIT" />
                <LibraryItem
                  name="tailwind-merge"
                  description={t('settings.about.lib.tailwindMerge')}
                  license="MIT"
                />
                <LibraryItem
                  name="class-variance-authority"
                  description={t('settings.about.lib.cva')}
                  license="Apache-2.0"
                />
                <LibraryItem
                  name="date-fns"
                  description={t('settings.about.lib.dateFns')}
                  license="MIT"
                />
              </div>
            </div>

            {/* 动画 */}
            <div className="space-y-2">
              <p className="text-foreground text-sm font-medium">
                {t('settings.about.animationGroup')}
              </p>
              <div className="grid gap-2 text-xs sm:text-sm">
                <LibraryItem
                  name="Framer Motion"
                  description={t('settings.about.lib.framerMotion')}
                  license="MIT"
                />
                <LibraryItem name="vaul" description={t('settings.about.lib.vaul')} license="MIT" />
              </div>
            </div>

            {/* 后端相关 */}
            <div className="space-y-2">
              <p className="text-foreground text-sm font-medium">
                {t('settings.about.backendGroup')}
              </p>
              <div className="grid gap-2 text-xs sm:text-sm">
                <LibraryItem
                  name="FastAPI"
                  description={t('settings.about.lib.fastapi')}
                  license="MIT"
                />
                <LibraryItem
                  name="Uvicorn"
                  description={t('settings.about.lib.uvicorn')}
                  license="BSD-3-Clause"
                />
                <LibraryItem
                  name="Pydantic"
                  description={t('settings.about.lib.pydantic')}
                  license="MIT"
                />
                <LibraryItem
                  name="python-multipart"
                  description={t('settings.about.lib.pythonMultipart')}
                  license="Apache-2.0"
                />
              </div>
            </div>

            {/* 开发工具 */}
            <div className="space-y-2">
              <p className="text-foreground text-sm font-medium">
                {t('settings.about.devToolsGroup')}
              </p>
              <div className="grid gap-2 text-xs sm:text-sm">
                <LibraryItem
                  name="TypeScript"
                  description={t('settings.about.lib.typescript')}
                  license="Apache-2.0"
                />
                <LibraryItem name="Vite" description={t('settings.about.lib.vite')} license="MIT" />
                <LibraryItem
                  name="ESLint"
                  description={t('settings.about.lib.eslint')}
                  license="MIT"
                />
              </div>
            </div>
          </div>
        </ScrollArea>
      </Card>

      {/* 许可证 */}
      <Card className="p-4 sm:p-6">
        <h3 className="mb-3 text-base font-semibold sm:mb-4 sm:text-lg">
          {t('settings.about.openSourceLicense')}
        </h3>
        <div className="space-y-3">
          <div className="bg-primary/5 border-primary/20 rounded-lg border p-3 sm:p-4">
            <div className="flex items-start gap-2 sm:gap-3">
              <div className="mt-0.5 shrink-0">
                <div className="bg-primary/10 rounded-md px-2 py-1">
                  <span className="text-primary text-xs font-bold sm:text-sm">GPLv3</span>
                </div>
              </div>
              <div className="min-w-0 flex-1">
                <p className="text-foreground mb-1 text-sm font-semibold sm:text-base">
                  MaiBot WebUI
                </p>
                <p className="text-muted-foreground text-xs sm:text-sm">
                  {t('settings.about.licenseDesc')}
                </p>
              </div>
            </div>
          </div>
          <p className="text-muted-foreground text-xs sm:text-sm">
            {t('settings.about.licenseDeps')}
          </p>
        </div>
      </Card>
    </div>
  )
}
