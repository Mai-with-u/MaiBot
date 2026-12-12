import type { ComponentProps } from 'react'

import type { ModelListItem } from '@/lib/config-api'
import type { ModelInfo } from '../../types'

import { cleanup, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { BatchAddModelsDialog } from '../BatchAddModelsDialog'

function installPointerCaptureStub() {
  if (!Element.prototype.hasPointerCapture) {
    Element.prototype.hasPointerCapture = () => false
  }
  if (!Element.prototype.setPointerCapture) {
    Element.prototype.setPointerCapture = () => undefined
  }
  if (!Element.prototype.releasePointerCapture) {
    Element.prototype.releasePointerCapture = () => undefined
  }
}

function makeModel(name: string, provider: string, identifier = name): ModelInfo {
  return {
    name,
    model_identifier: identifier,
    model_type: 'llm',
    api_provider: provider,
    price_in: 0,
    price_out: 0,
  }
}

const availableModels: ModelListItem[] = [
  { id: 'gpt-4o', name: 'GPT-4o' },
  { id: 'deepseek-chat', name: 'DeepSeek' },
  { id: 'claude-3', name: 'Claude 3' },
  { id: 'claude-haiku', name: 'Haiku' },
  { id: 'llama-3', name: 'Llama' },
]

const existingModels = [makeModel('gpt-4o', 'openai'), makeModel('deepseek-chat', 'deepseek')]

type DialogProps = ComponentProps<typeof BatchAddModelsDialog>

function renderDialog(overrides: Partial<DialogProps> = {}) {
  installPointerCaptureStub()
  const onConfirm: DialogProps['onConfirm'] = vi.fn()
  const props: DialogProps = {
    open: true,
    onOpenChange: vi.fn(),
    providerName: 'openai',
    existingModels,
    availableModels,
    loading: false,
    error: null,
    onRefresh: vi.fn(),
    onConfirm,
    ...overrides,
  }
  render(<BatchAddModelsDialog {...props} />)
  return props
}

afterEach(() => cleanup())

describe('BatchAddModelsDialog', () => {
  it('同厂商已有模型标记已存在并禁用，不同厂商的同名标识符仍可勾选', async () => {
    const user = userEvent.setup()
    renderDialog()

    expect(screen.getAllByText(/^已存在$/)).toHaveLength(1)
    expect(screen.getByRole('checkbox', { name: 'gpt-4o' })).toBeDisabled()
    expect(screen.getByRole('checkbox', { name: 'gpt-4o' })).not.toBeChecked()

    const otherProvider = screen.getByRole('checkbox', { name: 'deepseek-chat' })
    expect(otherProvider).toBeEnabled()
    await user.click(otherProvider)
    expect(otherProvider).toBeChecked()
    expect(screen.getByText('已选 1 个')).toBeInTheDocument()
  })

  it('搜索后全选当前筛选只选中匹配且未添加的模型', async () => {
    const user = userEvent.setup()
    renderDialog()

    await user.type(screen.getByRole('textbox', { name: '搜索模型' }), 'claude')
    expect(screen.queryByRole('checkbox', { name: 'llama-3' })).not.toBeInTheDocument()
    expect(screen.queryByRole('checkbox', { name: 'gpt-4o' })).not.toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: '全选当前筛选 (2)' }))
    expect(screen.getByText('已选 2 个')).toBeInTheDocument()

    await user.clear(screen.getByRole('textbox', { name: '搜索模型' }))
    expect(screen.getByRole('checkbox', { name: 'claude-3' })).toBeChecked()
    expect(screen.getByRole('checkbox', { name: 'claude-haiku' })).toBeChecked()
    expect(screen.getByRole('checkbox', { name: 'llama-3' })).not.toBeChecked()
    expect(screen.getByRole('checkbox', { name: 'deepseek-chat' })).not.toBeChecked()
    expect(screen.getByRole('checkbox', { name: 'gpt-4o' })).toBeDisabled()
    expect(screen.getByRole('checkbox', { name: 'gpt-4o' })).not.toBeChecked()
  })

  it('添加所选只提交一次，失败时保留勾选并允许重试', async () => {
    const user = userEvent.setup()
    let resolveConfirm: (value: { added: number; skipped: number }) => void = () => {}
    let rejectConfirm: (reason?: unknown) => void = () => {}
    const onConfirm = vi.fn(
      () =>
        new Promise<{ added: number; skipped: number }>((resolve, reject) => {
          resolveConfirm = resolve
          rejectConfirm = reject
        })
    )
    const onOpenChange = vi.fn()
    renderDialog({ onConfirm, onOpenChange })

    await user.click(screen.getByRole('checkbox', { name: 'deepseek-chat' }))
    await user.click(screen.getByRole('checkbox', { name: 'claude-3' }))
    const submit = screen.getByRole('button', { name: '添加所选' })
    await user.click(submit)

    expect(onConfirm).toHaveBeenCalledTimes(1)
    expect(onConfirm).toHaveBeenCalledWith([
      { model_identifier: 'deepseek-chat', name: 'DeepSeek', model_type: 'llm' },
      { model_identifier: 'claude-3', name: 'Claude 3', model_type: 'llm' },
    ])
    expect(submit).toBeDisabled()
    submit.click()
    expect(onConfirm).toHaveBeenCalledTimes(1)

    rejectConfirm(new Error('保存失败'))
    expect(await screen.findByText('保存失败')).toBeInTheDocument()
    expect(screen.getByRole('checkbox', { name: 'deepseek-chat' })).toBeChecked()
    expect(screen.getByRole('checkbox', { name: 'claude-3' })).toBeChecked()
    expect(onOpenChange).not.toHaveBeenCalled()
    expect(screen.getByRole('button', { name: '添加所选' })).toBeEnabled()

    await user.click(screen.getByRole('button', { name: '添加所选' }))
    expect(onConfirm).toHaveBeenCalledTimes(2)
    resolveConfirm({ added: 2, skipped: 0 })
    expect(await screen.findByText('新增 2 个，跳过已存在 0 个')).toBeInTheDocument()
    expect(onOpenChange).toHaveBeenCalledWith(false)
  })
})
