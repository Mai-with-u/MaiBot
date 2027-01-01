import type { ReactNode } from 'react'

import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { Markdown } from '../markdown'
import { SkipNav } from '../skip-nav'
import { Toaster } from '../toaster'

const { toastState, mobileState } = vi.hoisted(() => ({
  toastState: { toasts: [] as Array<Record<string, unknown>> },
  mobileState: { value: false },
}))

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}))

vi.mock('@/components/markdown-renderer', () => ({
  MarkdownRenderer: ({
    content,
    className,
    untrusted,
  }: {
    content: string
    className?: string
    untrusted?: boolean
  }) => (
    <article
      data-testid="markdown-renderer"
      className={className}
      data-untrusted={untrusted ? 'true' : undefined}
    >
      {content}
    </article>
  ),
}))

vi.mock('@/hooks/use-toast', () => ({
  useToasts: () => toastState,
}))

vi.mock('@/hooks/use-media-query', () => ({
  useIsMobile: () => mobileState.value,
}))

vi.mock('@/components/ui/toast', () => ({
  ToastProvider: ({
    children,
    swipeDirection,
  }: {
    children: ReactNode
    swipeDirection: string
  }) => (
    <div data-testid="toast-provider" data-swipe={swipeDirection}>
      {children}
    </div>
  ),
  Toast: ({
    children,
    duration,
    variant,
  }: {
    children: ReactNode
    duration: number
    variant?: string
  }) => (
    <div data-testid="toast" data-duration={String(duration)} data-variant={variant}>
      {children}
    </div>
  ),
  ToastTitle: ({ children }: { children: ReactNode }) => <strong>{children}</strong>,
  ToastDescription: ({ children }: { children: ReactNode }) => <span>{children}</span>,
  ToastClose: () => <button type="button">关闭</button>,
  ToastViewport: () => <div data-testid="toast-viewport" />,
}))

afterEach(() => cleanup())

beforeEach(() => {
  toastState.toasts = []
  mobileState.value = false
})

describe('小型 UI 模块', () => {
  it('SkipNav 指向主内容并使用无障碍翻译键', () => {
    render(<SkipNav />)
    expect(screen.getByRole('link', { name: 'a11y.skipToContent' })).toHaveAttribute(
      'href',
      '#main-content'
    )
  })

  it('Markdown 把文本、样式与 untrusted 标记完整交给 MarkdownRenderer', () => {
    const { rerender } = render(<Markdown className="prose-test"># 标题</Markdown>)
    expect(screen.getByTestId('markdown-renderer')).toHaveClass('prose-test')
    expect(screen.getByTestId('markdown-renderer')).toHaveTextContent('# 标题')
    expect(screen.getByTestId('markdown-renderer')).not.toHaveAttribute('data-untrusted')

    rerender(
      <Markdown className="prose-test" untrusted>
        # 标题
      </Markdown>
    )
    expect(screen.getByTestId('markdown-renderer')).toHaveAttribute('data-untrusted', 'true')
  })
})

describe('Toaster', () => {
  it('桌面端使用右滑，并给普通、危险和自定义提示设置对应时长', () => {
    toastState.toasts = [
      { id: 'default', title: '普通提示', description: '四秒', variant: 'default' },
      { id: 'danger', title: '危险提示', variant: 'destructive' },
      { id: 'custom', title: '自定义提示', duration: 1234 },
    ]
    render(<Toaster />)

    expect(screen.getByTestId('toast-provider')).toHaveAttribute('data-swipe', 'right')
    expect(screen.getAllByTestId('toast').map((toast) => toast.dataset.duration)).toEqual([
      '4000',
      '7500',
      '1234',
    ])
    expect(screen.getByText('四秒')).toBeInTheDocument()
  })

  it('移动端使用上滑方向且始终渲染视口', () => {
    mobileState.value = true
    render(<Toaster />)
    expect(screen.getByTestId('toast-provider')).toHaveAttribute('data-swipe', 'up')
    expect(screen.getByTestId('toast-viewport')).toBeInTheDocument()
  })
})
