import { act, render, screen } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

// 模块级 startupCheck 会缓存第一次检查；每个用例重置模块后再动态导入。
const hostApiMocks = vi.hoisted(() => ({
  checkHostUpdate: vi.fn(),
  getHostUpdate: vi.fn(),
}))

vi.mock('@/host/api', () => ({
  HOST_UPDATE_CHECK_EVENT: 'maibot-host-update-check',
  checkHostUpdate: hostApiMocks.checkHostUpdate,
  getHostUpdate: hostApiMocks.getHostUpdate,
}))

vi.mock('@/lib/desktop-host', () => ({
  isDesktopEmbedded: () => false,
}))

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}))

vi.mock('@/host/HostUpdateSection', () => ({
  HostUpdateSection: () => null,
}))

interface PackageCheck {
  local: { version: string; commit: null; deployment_type: string }
  latest_commit: string
  latest_version: string
  behind: number
  update_available: boolean
  can_apply: boolean
  blocker_messages: string[]
}

function packageCheck(updateAvailable: boolean): PackageCheck {
  const latest = updateAvailable ? '1.5.0' : '1.4.9'
  return {
    local: { version: '1.4.9', commit: null, deployment_type: 'package' },
    latest_commit: latest,
    latest_version: latest,
    behind: updateAvailable ? 1 : 0,
    update_available: updateAvailable,
    can_apply: false,
    blocker_messages: [],
  }
}

function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>((next) => {
    resolve = next
  })
  return { promise, resolve }
}

async function renderButton() {
  vi.resetModules()
  const { SidebarUpdateButton } = await import('../SidebarUpdateButton')
  return render(<SidebarUpdateButton />)
}

function yellowDot(button: HTMLElement) {
  return button.querySelector('[data-update-dot="true"], .bg-amber-500, .bg-yellow-400')
}

describe('SidebarUpdateButton', () => {
  beforeEach(() => {
    localStorage.clear()
    localStorage.setItem('maibot-always-show-update-button', 'true')
  })

  async function showCheck(updateAvailable: boolean) {
    const check = deferred<PackageCheck>()
    const current = deferred<{ local: { version: string } }>()
    hostApiMocks.checkHostUpdate.mockReturnValue(check.promise)
    hostApiMocks.getHostUpdate.mockReturnValue(current.promise)
    await renderButton()
    await act(async () => {
      current.resolve({ local: { version: '1.4.9' } })
      check.resolve(packageCheck(updateAvailable))
    })
  }

  it('PyPI 同版本不显示更新黄点', async () => {
    await showCheck(false)

    const button = screen.getByRole('button', { name: /V1\.4\.9/ })
    expect(button.textContent).toContain('V1.4.9')
    expect(yellowDot(button)).toBeNull()
  })

  it('PyPI 有新版本时显示目标版本和黄点', async () => {
    await showCheck(true)

    const button = screen.getByRole('button', { name: /V1\.5\.0/ })
    expect(button.textContent).toContain('V1.5.0')
    expect(button.querySelector('[data-update-dot="true"]')).not.toBeNull()
  })
})
