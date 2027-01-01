import { cleanup, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { installPluginFromGit } from '@/lib/plugin-api'

import { GitInstallDialog } from '../GitInstallDialog'

vi.mock('@/lib/plugin-api', () => ({
  installPluginFromGit: vi.fn(),
}))

function renderDialog() {
  const onInstalled = vi.fn(async () => undefined)
  render(<GitInstallDialog open onOpenChange={vi.fn()} onInstalled={onInstalled} />)
  return onInstalled
}

describe('GitInstallDialog 从 Git 仓库安装', () => {
  afterEach(() => {
    cleanup()
    vi.clearAllMocks()
  })

  it.each(['/tmp/local-plugin', 'git@github.com:example/demo.git'])(
    '拒绝非 HTTP/HTTPS 仓库地址：%s',
    async (badUrl) => {
      const user = userEvent.setup()
      renderDialog()

      await user.type(screen.getByLabelText('Git 仓库地址'), badUrl)
      await user.click(screen.getByRole('button', { name: '安装插件' }))

      expect(screen.getByRole('alert')).toHaveTextContent('仅支持 http:// 或 https://')
      expect(installPluginFromGit).not.toHaveBeenCalled()
    }
  )

  it('默认不传分支且 overwrite=false', async () => {
    const user = userEvent.setup()
    vi.mocked(installPluginFromGit).mockResolvedValue({ success: true, message: '安装成功' })
    const onInstalled = renderDialog()

    await user.type(
      screen.getByLabelText('Git 仓库地址'),
      'https://github.com/example/demo.git'
    )
    await user.click(screen.getByRole('button', { name: '安装插件' }))

    await waitFor(() => expect(onInstalled).toHaveBeenCalledTimes(1))
    expect(installPluginFromGit).toHaveBeenCalledWith('https://github.com/example/demo.git', {
      branch: undefined,
      overwrite: false,
    })
  })

  it('支持指定分支并勾选覆盖更新', async () => {
    const user = userEvent.setup()
    vi.mocked(installPluginFromGit).mockResolvedValue({ success: true, message: '更新成功' })
    renderDialog()

    await user.type(
      screen.getByLabelText('Git 仓库地址'),
      'https://github.com/example/demo.git'
    )
    await user.type(screen.getByLabelText('分支名称（可选）'), 'dev')
    await user.click(screen.getByRole('checkbox', { name: '若插件已安装，直接覆盖更新' }))
    await user.click(screen.getByRole('button', { name: '安装插件' }))

    await waitFor(() => expect(installPluginFromGit).toHaveBeenCalledTimes(1))
    expect(installPluginFromGit).toHaveBeenCalledWith('https://github.com/example/demo.git', {
      branch: 'dev',
      overwrite: true,
    })
  })
})
