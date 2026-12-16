import { cleanup, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { backendApi } from '@/lib/http'

import { ZipInstallDialog } from '../ZipInstallDialog'

vi.mock('@/lib/http', () => ({
  backendApi: { post: vi.fn() },
}))

function renderDialog() {
  const onInstalled = vi.fn(async () => undefined)
  render(<ZipInstallDialog open onOpenChange={vi.fn()} onInstalled={onInstalled} />)
  return onInstalled
}

async function selectZip(user: ReturnType<typeof userEvent.setup>) {
  const file = new File(['zip-bytes'], 'plugin.zip', { type: 'application/zip' })
  await user.upload(screen.getByLabelText('插件 ZIP 文件'), file)
}

function postedOverwrite(): FormDataEntryValue | null {
  const options = vi.mocked(backendApi.post).mock.calls[0]?.[1] as { body?: unknown } | undefined
  const body = options?.body
  expect(body).toBeInstanceOf(FormData)
  return (body as FormData).get('overwrite')
}

describe('ZipInstallDialog 覆盖更新', () => {
  afterEach(() => {
    cleanup()
    vi.clearAllMocks()
  })

  it('默认发送 overwrite=false', async () => {
    const user = userEvent.setup()
    vi.mocked(backendApi.post).mockResolvedValue({ message: '安装成功' })
    const onInstalled = renderDialog()

    await selectZip(user)
    await user.click(screen.getByRole('button', { name: '安装插件' }))

    await waitFor(() => expect(onInstalled).toHaveBeenCalledTimes(1))
    expect(postedOverwrite()).toBe('false')
  })

  it('勾选覆盖更新后发送 overwrite=true', async () => {
    const user = userEvent.setup()
    vi.mocked(backendApi.post).mockResolvedValue({ message: '更新成功' })
    renderDialog()

    const checkbox = screen.getByRole('checkbox', { name: '若插件已安装，直接覆盖更新' })
    expect(checkbox).not.toBeChecked()
    await user.click(checkbox)
    expect(checkbox).toBeChecked()
    await selectZip(user)
    await user.click(screen.getByRole('button', { name: '安装插件' }))

    await waitFor(() => expect(backendApi.post).toHaveBeenCalledTimes(1))
    expect(postedOverwrite()).toBe('true')
  })
})
