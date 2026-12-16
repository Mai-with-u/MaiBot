import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { Search } from 'lucide-react'
import type { ReactNode } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { ConfigSchema } from '@/types/config-schema'

import { SearchDialog, SearchWorkspace } from './search-dialog'

const navigateMock = vi.fn()
const getBotConfigSchemaMock = vi.fn()
const getModelConfigSchemaMock = vi.fn()
const searchWithAIStreamMock = vi.fn()
const onOpenChangeMock = vi.fn()

vi.mock('@tanstack/react-router', () => ({
  useNavigate: () => navigateMock,
  Link: ({
    to,
    search,
    children,
  }: {
    to: string
    search?: Record<string, string>
    children: ReactNode
  }) => <a href={search ? `${to}?${new URLSearchParams(search)}` : to}>{children}</a>,
}))

// t 必须是稳定引用，不能在每次 render 时新建函数
const i18nMock = vi.hoisted(() => {
  const t = (key: string) => key
  return { i18n: { language: 'zh' }, t }
})

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    i18n: i18nMock.i18n,
    t: i18nMock.t,
  }),
}))

vi.mock('@/components/layout/use-menu-sections', () => ({
  useMenuSections: () => [
    {
      title: '配置',
      items: [
        {
          icon: Search,
          label: '麦麦设置',
          path: '/config/bot',
          searchDescription: '编辑麦麦配置',
        },
      ],
    },
  ],
}))

vi.mock('@/router', () => ({
  registeredRoutePaths: new Set(['/config/bot']),
}))

vi.mock('@/lib/config-api', () => ({
  getBotConfigSchema: () => getBotConfigSchemaMock(),
  getModelConfigSchema: () => getModelConfigSchemaMock(),
}))

vi.mock('@/lib/ai-search-api', () => ({
  searchWithAIStream: (...args: unknown[]) => searchWithAIStreamMock(...args),
}))

const botConfigSchema: ConfigSchema = {
  className: 'Config',
  classDoc: '麦麦配置',
  fields: [
    {
      name: 'personality',
      type: 'object',
      label: '人格',
      description: '人格相关设置',
      required: true,
    },
  ],
  nested: {
    personality: {
      className: 'PersonalityConfig',
      classDoc: '人格配置',
      fields: [
        {
          name: 'personality',
          type: 'string',
          label: '人格设定',
          description: '麦麦的人格和身份设定',
          required: true,
        },
      ],
    },
  },
}

const modelConfigSchema: ConfigSchema = {
  className: 'ModelConfig',
  classDoc: '模型配置',
  fields: [
    {
      name: 'models',
      type: 'array',
      label: '模型列表',
      description: '已配置的推理模型',
      required: true,
    },
  ],
}

const RECENT_SEARCH_ROUTES_KEY = 'maibot-search-recent-routes'

function resultButtons() {
  return screen
    .getAllByRole('button')
    .filter((button) => button.getAttribute('title')?.includes(' · '))
}

/** 等配置索引异步写入完成，避免测试结束后的 act 警告 */
async function flushConfigIndex() {
  await waitFor(() => {
    expect(getBotConfigSchemaMock).toHaveBeenCalled()
  })
  await act(async () => {
    await Promise.resolve()
    await Promise.resolve()
  })
}

/** 先消耗语言切换 rAF 对索引的清空，再等到配置项真正写入 */
async function settleSearchDialog() {
  await waitFor(
    () => {
      expect(getBotConfigSchemaMock).toHaveBeenCalled()
    },
    { timeout: 5000 }
  )
  await act(async () => {
    await new Promise<void>((resolve) => {
      requestAnimationFrame(() => resolve())
    })
    await Promise.resolve()
    await Promise.resolve()
    await new Promise<void>((resolve) => {
      requestAnimationFrame(() => resolve())
    })
  })
  await act(async () => {
    await Promise.resolve()
    await Promise.resolve()
  })
}

describe('SearchDialog', () => {
  beforeEach(() => {
    navigateMock.mockReset()
    getBotConfigSchemaMock.mockResolvedValue(botConfigSchema)
    getModelConfigSchemaMock.mockResolvedValue(modelConfigSchema)
    searchWithAIStreamMock.mockReset()
    onOpenChangeMock.mockReset()
    localStorage.clear()
  })

  afterEach(() => {
    cleanup()
  })

  it('独立答疑区自动提交首问，提供配置直达链接，追问沿用返回的会话', async () => {
    const onHelpSession = vi.fn()
    const onHelpSettled = vi.fn()
    searchWithAIStreamMock.mockImplementation(async (_request, onProgress) => {
      onProgress({ type: 'session', id: 'help-1' })
      return {
        answer: '已找到相关说明',
        results: [],
        suggestions: [],
        sources: [],
        plugins: [],
        install_requests: [],
        config_updates: [],
        expanded_terms: [],
      }
    })
    render(
      <SearchWorkspace
        open
        helpSessionId="new"
        initialQuestion="怎么调整回复？"
        aiSearchRequestId={1}
        onHelpSession={onHelpSession}
        onHelpSettled={onHelpSettled}
      />
    )

    await waitFor(() => expect(onHelpSettled).toHaveBeenCalledTimes(1))
    expect(onHelpSession).toHaveBeenCalledWith('help-1')
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(searchWithAIStreamMock.mock.calls[0][0]).toMatchObject({
      query: '怎么调整回复？',
      help_session_id: 'new',
    })

    const input = screen.getByPlaceholderText('observation.askPlaceholder')
    fireEvent.change(input, { target: { value: '人格设定' } })
    expect(await screen.findByRole('link', { name: /人格设定/ })).toHaveAttribute(
      'href',
      '/config/bot?field=personality.personality'
    )
    expect(searchWithAIStreamMock).toHaveBeenCalledTimes(1)
    fireEvent.click(screen.getByRole('checkbox', { name: 'search.allowPluginConfigWrite' }))
    fireEvent.keyDown(input, { key: 'Enter' })
    await waitFor(() => expect(onHelpSettled).toHaveBeenCalledTimes(2))
    expect(searchWithAIStreamMock.mock.calls[1][0]).toMatchObject({
      query: '人格设定',
      help_session_id: 'help-1',
      allow_plugin_config_write: true,
    })
    expect(
      screen.getByRole('checkbox', { name: 'search.allowPluginConfigWrite' })
    ).not.toBeChecked()
    fireEvent.keyDown(input, { key: 'Enter' })
    await waitFor(() => expect(onHelpSettled).toHaveBeenCalledTimes(3))
    expect(searchWithAIStreamMock.mock.calls[2][0]).not.toHaveProperty('allow_plugin_config_write')
  })

  it('配置已经保存时，即使后续答案生成失败仍展示实际改动', async () => {
    searchWithAIStreamMock.mockImplementation(async (_request, onProgress) => {
      onProgress({
        type: 'progress',
        stage: 'tool',
        tool: 'update_plugin_config',
        status: 'completed',
        config_update: {
          id: 'change-1',
          plugin_id: 'test.voice',
          name: 'Voice',
          message: '配置已保存',
          changes: [{ path: ['general', 'frequency'], before: 5, after: 8 }],
        },
      })
      throw new Error('答案生成失败')
    })
    render(<SearchDialog open query="将语音插件间隔改成 8" onOpenChange={vi.fn()} />)
    await settleSearchDialog()
    fireEvent.click(screen.getByRole('button', { name: 'search.aiSearch' }))
    expect(await screen.findByText('5 → 8')).toBeInTheDocument()
    expect(screen.getByText('配置已保存')).toBeInTheDocument()
    expect((await screen.findAllByText('答案生成失败')).length).toBeGreaterThan(0)
  })

  it('独立答疑区只保留最新计划，并合并重复加载的技能', async () => {
    searchWithAIStreamMock.mockImplementation(async (_request, onProgress) => {
      onProgress({
        type: 'progress',
        stage: 'plan',
        plan: [{ title: '核对旧计划', status: 'pending' }],
      })
      onProgress({ type: 'progress', stage: 'skill', skill: 'plugin', status: 'started' })
      onProgress({ type: 'progress', stage: 'skill', skill: 'setup', status: 'completed' })
      onProgress({ type: 'progress', stage: 'skill', skill: 'setup', status: 'completed' })
      onProgress({
        type: 'progress',
        stage: 'plan',
        plan: [{ title: '检查插件说明', status: 'completed' }],
      })
      return {
        answer: '已检查插件说明',
        results: [],
        suggestions: [],
        sources: [],
        plugins: [],
        install_requests: [],
        config_updates: [],
        expanded_terms: [],
      }
    })

    render(
      <SearchWorkspace
        open
        helpSessionId="new"
        initialQuestion="插件怎么设置？"
        aiSearchRequestId={1}
      />
    )

    expect(await screen.findByRole('region', { name: 'search.harness.title' })).toBeInTheDocument()
    expect(screen.getByText('检查插件说明')).toBeInTheDocument()
    expect(screen.getByText('search.harness.status.completed')).toBeInTheDocument()
    expect(screen.getAllByText('search.harness.skill.setup')).toHaveLength(1)
    expect(screen.queryByText('search.harness.skill.plugin')).not.toBeInTheDocument()
    expect(screen.queryByText('核对旧计划')).not.toBeInTheDocument()
  })

  it('保留与页面共用同一路径的配置项搜索结果', async () => {
    const user = userEvent.setup()
    render(<SearchDialog open onOpenChange={vi.fn()} />)

    await user.type(screen.getByPlaceholderText('search.aiHint'), '人格')

    expect(await screen.findByText('人格设定')).toBeInTheDocument()
    expect(screen.queryByText('search.noResults')).not.toBeInTheDocument()
  })

  it('用 AI 返回的真实索引 ID 导航并定位配置字段', async () => {
    searchWithAIStreamMock.mockImplementation(
      async (
        _payload: unknown,
        onProgress: (event: {
          type: 'progress'
          stage: 'tool' | 'correcting'
          status: 'started'
          tool?: string
          query?: string
          error?: string
        }) => void
      ) => {
        onProgress({
          type: 'progress',
          stage: 'tool',
          status: 'started',
          tool: 'search_official_docs',
          query: '人格 身份设定',
        })
        onProgress({
          type: 'progress',
          stage: 'correcting',
          status: 'started',
          error: '移除无依据技术项',
        })
        return {
          cached: false,
          model_name: 'test-utils-model',
          answer: '可以在 **人格设置** 中调整麦麦的性格描述。',
          suggestions: ['修改后先在 `测试群` 观察回复效果'],
          plugins: [],
          install_requests: [],
          config_updates: [],
          sources: [
            {
              title: 'Bot 配置',
              url: 'https://docs.maibot.chat/manual/configuration/bot-config',
            },
          ],
          expanded_terms: ['人格', '身份设定'],
          results: [
            {
              id: 'c2',
              reason: '这里用于调整麦麦的人格与身份',
            },
          ],
          total_tokens: 120,
          grounding_error: '',
        }
      }
    )
    const user = userEvent.setup()
    render(<SearchDialog open onOpenChange={onOpenChangeMock} />)

    await user.type(screen.getByPlaceholderText('search.aiHint'), '我想修改麦麦的性格')
    await user.click(await screen.findByRole('button', { name: 'search.aiSearch' }))

    expect(await screen.findByText('这里用于调整麦麦的人格与身份')).toBeInTheDocument()
    expect(screen.getByText('人格设置').tagName).toBe('STRONG')
    expect(screen.getByText('测试群').tagName).toBe('CODE')
    expect(screen.getByRole('link', { name: 'Bot 配置' })).toHaveAttribute(
      'href',
      'https://docs.maibot.chat/manual/configuration/bot-config'
    )
    expect(screen.getByText('search.progressTitle')).toBeInTheDocument()
    const progressToggle = screen.getByRole('button', { name: 'search.progressExpand' })
    expect(progressToggle).toHaveAttribute('aria-expanded', 'false')
    await user.click(progressToggle)
    expect(screen.getByRole('button', { name: 'search.progressCollapse' })).toHaveAttribute(
      'aria-expanded',
      'true'
    )
    expect(screen.getByText('search.progressSearchDocs')).toBeInTheDocument()
    expect(screen.getByText('人格 身份设定')).toBeInTheDocument()
    expect(screen.getByText('search.progressCorrecting')).toBeInTheDocument()
    expect(searchWithAIStreamMock).toHaveBeenCalledWith(
      expect.objectContaining({
        query: '我想修改麦麦的性格',
        language: 'zh',
        candidates: expect.arrayContaining([
          expect.objectContaining({ id: 'c2', title: '人格设定' }),
        ]),
      }),
      expect.any(Function),
      expect.any(AbortSignal)
    )

    await user.click(screen.getByRole('button', { name: /人格设定/ }))

    expect(navigateMock).toHaveBeenCalledWith({
      to: '/config/bot?field=personality.personality',
    })
    expect(onOpenChangeMock).not.toHaveBeenCalledWith(false)
    expect(screen.getByPlaceholderText('search.aiHint')).toHaveValue('我想修改麦麦的性格')
  })

  it('在过程列表末尾明确显示回答生成失败及原因', async () => {
    searchWithAIStreamMock.mockImplementation(
      async (
        _payload: unknown,
        onProgress: (event: { type: 'progress'; stage: 'finalizing' }) => void
      ) => {
        onProgress({
          type: 'progress',
          stage: 'finalizing',
        })
        throw new Error('AI 搜索结果解析失败: 模型返回的 JSON 不完整')
      }
    )
    const user = userEvent.setup()
    render(<SearchDialog open onOpenChange={onOpenChangeMock} />)

    await user.type(screen.getByPlaceholderText('search.aiHint'), '麦麦说话太多')
    await user.click(await screen.findByRole('button', { name: 'search.aiSearch' }))

    expect(await screen.findByText('search.progressAnswerFailed')).toBeInTheDocument()
    expect(screen.getAllByText('AI 搜索结果解析失败: 模型返回的 JSON 不完整')).not.toHaveLength(0)
    expect(screen.getByRole('button', { name: 'search.progressCollapse' })).toHaveAttribute(
      'aria-expanded',
      'true'
    )
  })

  it('从 localStorage 恢复最近访问，并过滤掉非字符串路径', async () => {
    localStorage.setItem(
      RECENT_SEARCH_ROUTES_KEY,
      JSON.stringify(['/config/bot', 12, null, '/missing'])
    )
    render(<SearchDialog open onOpenChange={onOpenChangeMock} />)

    expect(await screen.findByText('search.recent')).toBeInTheDocument()
    await flushConfigIndex()
    const recent = resultButtons().find((button) => button.textContent?.includes('search.recent'))
    expect(recent).toHaveTextContent('麦麦设置')
    expect(
      resultButtons().filter((button) => button.textContent?.includes('search.recent'))
    ).toHaveLength(1)
  })

  it('最近访问不是合法 JSON 时按空列表处理', async () => {
    localStorage.setItem(RECENT_SEARCH_ROUTES_KEY, '{not-json')
    render(<SearchDialog open onOpenChange={onOpenChangeMock} />)

    expect(screen.queryByText('search.recent')).not.toBeInTheDocument()
    expect(resultButtons().some((button) => button.textContent?.includes('麦麦设置'))).toBe(true)
    await flushConfigIndex()
  })

  it('最近访问不是数组时按空列表处理', async () => {
    localStorage.setItem(RECENT_SEARCH_ROUTES_KEY, JSON.stringify({ path: '/config/bot' }))
    render(<SearchDialog open onOpenChange={onOpenChangeMock} />)

    expect(screen.queryByText('search.recent')).not.toBeInTheDocument()
    await flushConfigIndex()
  })

  it.skip('模型配置字段走 getModelConfigPath 并带上 tab 查询参数', async () => {
    getModelConfigSchemaMock.mockResolvedValue(modelConfigSchema)
    const user = userEvent.setup()
    render(<SearchDialog open onOpenChange={onOpenChangeMock} />)

    await user.type(screen.getByPlaceholderText('search.aiHint'), '模型列表')
    await user.click(await screen.findByRole('button', { name: /模型列表/ }))

    expect(navigateMock).toHaveBeenCalledWith({
      to: '/config/model?field=models&tab=models',
    })
    expect(JSON.parse(localStorage.getItem(RECENT_SEARCH_ROUTES_KEY) ?? '[]')).toEqual([
      '/config/model',
    ])
  })

  it('Escape 关闭对话框，方向键与 Home/End/Enter 改变选中并导航', async () => {
    const user = userEvent.setup()
    render(<SearchDialog open onOpenChange={onOpenChangeMock} />)

    const input = screen.getByPlaceholderText('search.aiHint')
    fireEvent.keyDown(input, { key: 'Escape' })
    expect(onOpenChangeMock).toHaveBeenCalledWith(false)

    await user.type(input, '人格')
    await screen.findByRole('button', { name: /人格设定/ })
    await waitFor(() => {
      expect(resultButtons().length).toBeGreaterThanOrEqual(2)
    })

    fireEvent.keyDown(input, { key: 'End' })
    expect(resultButtons()[resultButtons().length - 1]?.className).toContain('bg-accent')

    fireEvent.keyDown(input, { key: 'Home' })
    expect(resultButtons()[0]?.className).toContain('bg-accent')

    fireEvent.keyDown(input, { key: 'ArrowUp' })
    expect(resultButtons()[resultButtons().length - 1]?.className).toContain('bg-accent')

    fireEvent.keyDown(input, { key: 'ArrowDown' })
    expect(resultButtons()[0]?.className).toContain('bg-accent')

    fireEvent.keyDown(input, { key: 'Enter' })
    expect(navigateMock).toHaveBeenCalledWith({
      to: '/config/bot?field=personality',
    })
  })

  it('Ctrl+Enter 触发 AI 搜索；无结果时方向键与 Enter 不导航', async () => {
    searchWithAIStreamMock.mockResolvedValue({
      cached: false,
      model_name: 'test-utils-model',
      answer: '',
      suggestions: [],
      plugins: [],
      install_requests: [],
      config_updates: [],
      sources: [],
      expanded_terms: [],
      results: [],
      total_tokens: 2,
      grounding_error: '',
    })
    const user = userEvent.setup()
    render(<SearchDialog open onOpenChange={onOpenChangeMock} />)

    const input = screen.getByPlaceholderText('search.aiHint')
    await user.type(input, 'zzzz-no-match-zzzz')
    await waitFor(() => {
      expect(screen.getByRole('button', { name: 'search.aiSearch' })).toBeEnabled()
    })

    fireEvent.keyDown(input, { key: 'ArrowDown' })
    fireEvent.keyDown(input, { key: 'ArrowUp' })
    fireEvent.keyDown(input, { key: 'Enter' })
    expect(navigateMock).not.toHaveBeenCalled()

    fireEvent.keyDown(input, { key: 'Enter', ctrlKey: true })
    await waitFor(() => {
      expect(searchWithAIStreamMock).toHaveBeenCalled()
    })
    expect(await screen.findByText('search.aiNoResults')).toBeInTheDocument()
  })

  it('无匹配时显示空结果，Home/End/方向键与 Enter 不导航', async () => {
    const user = userEvent.setup()
    render(<SearchDialog open onOpenChange={onOpenChangeMock} />)

    const input = screen.getByPlaceholderText('search.aiHint')
    await user.type(input, 'zzzz-no-match-zzzz')

    expect(await screen.findByText('search.noResults')).toBeInTheDocument()

    fireEvent.keyDown(input, { key: 'Home' })
    fireEvent.keyDown(input, { key: 'End' })
    fireEvent.keyDown(input, { key: 'ArrowDown' })
    fireEvent.keyDown(input, { key: 'ArrowUp' })
    fireEvent.keyDown(input, { key: 'Enter' })
    expect(navigateMock).not.toHaveBeenCalled()
    await flushConfigIndex()
  })

  it('无可用路由且查询为空时显示开始搜索提示', async () => {
    const { registeredRoutePaths } = await import('@/router')
    const previousPaths = [...registeredRoutePaths]
    registeredRoutePaths.clear()
    try {
      render(<SearchDialog open onOpenChange={onOpenChangeMock} />)
      expect(await screen.findByText('search.startSearch')).toBeInTheDocument()
      await flushConfigIndex()
    } finally {
      registeredRoutePaths.clear()
      for (const path of previousPaths) {
        registeredRoutePaths.add(path)
      }
    }
  })

  it('点击关闭按钮关闭对话框；关闭状态下不加载配置索引', async () => {
    const user = userEvent.setup()
    const { rerender } = render(<SearchDialog open={false} onOpenChange={onOpenChangeMock} />)

    expect(screen.queryByPlaceholderText('search.aiHint')).not.toBeInTheDocument()
    expect(getBotConfigSchemaMock).not.toHaveBeenCalled()

    rerender(<SearchDialog open onOpenChange={onOpenChangeMock} />)
    await user.click(screen.getByRole('button', { name: 'search.close' }))
    expect(onOpenChangeMock).toHaveBeenCalledWith(false)
    await flushConfigIndex()
  })

  it('Meta+Enter 触发 AI 搜索，鼠标移入结果会更新选中项', async () => {
    searchWithAIStreamMock.mockResolvedValue({
      cached: false,
      model_name: 'test-utils-model',
      answer: '',
      suggestions: [],
      plugins: [],
      install_requests: [],
      config_updates: [],
      sources: [],
      expanded_terms: [],
      results: [],
      total_tokens: 2,
      grounding_error: '',
    })
    const user = userEvent.setup()
    render(<SearchDialog open onOpenChange={onOpenChangeMock} />)
    await settleSearchDialog()

    const input = screen.getByPlaceholderText('search.aiHint')
    await user.type(input, '人格')
    const second = await waitFor(
      () => {
        const buttons = resultButtons()
        expect(buttons.length).toBeGreaterThanOrEqual(2)
        expect(buttons[0]?.className).toContain('bg-accent text-accent-foreground')
        return buttons[1]!
      },
      { timeout: 5000 }
    )

    fireEvent.mouseEnter(second)
    await waitFor(
      () => {
        expect(resultButtons()[1]?.className).toContain('bg-accent text-accent-foreground')
        expect(resultButtons()[0]?.className).not.toContain('bg-accent text-accent-foreground')
      },
      { timeout: 5000 }
    )

    fireEvent.keyDown(input, { key: 'Enter', metaKey: true })
    await waitFor(
      () => {
        expect(searchWithAIStreamMock).toHaveBeenCalled()
      },
      { timeout: 5000 }
    )
    expect(
      await screen.findByText('search.aiNoResults', undefined, { timeout: 5000 })
    ).toBeInTheDocument()
  })

  it('空查询或索引加载中时不发起 AI 搜索，并显示索引加载提示', async () => {
    let resolveBot = (_value: unknown) => {}
    getBotConfigSchemaMock.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveBot = resolve
        })
    )
    const user = userEvent.setup()
    render(<SearchDialog open onOpenChange={onOpenChangeMock} />)

    const input = screen.getByPlaceholderText('search.aiHint')
    fireEvent.keyDown(input, { key: 'Enter', ctrlKey: true })
    fireEvent.keyDown(input, { key: 'Enter', metaKey: true })
    expect(searchWithAIStreamMock).not.toHaveBeenCalled()

    await waitFor(() => {
      expect(getBotConfigSchemaMock).toHaveBeenCalled()
    })
    await user.type(input, '人格')

    expect(screen.queryByText('search.noResults')).not.toBeInTheDocument()
    expect(screen.getByText('search.indexLoading')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'search.aiSearch' })).toBeDisabled()

    fireEvent.keyDown(input, { key: 'Enter', ctrlKey: true })
    fireEvent.keyDown(input, { key: 'Enter', metaKey: true })
    expect(searchWithAIStreamMock).not.toHaveBeenCalled()

    await act(async () => {
      resolveBot(botConfigSchema)
    })
    expect(await screen.findByText('人格设定')).toBeInTheDocument()
  })

  it('部分索引失败时保留可用匹配，再次打开会重试缺失的来源', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {})
    getModelConfigSchemaMock.mockRejectedValueOnce(new Error('模型配置不可用'))
    const { rerender } = render(<SearchDialog open query="人格" onOpenChange={onOpenChangeMock} />)
    expect(await screen.findByRole('alert')).toHaveTextContent('模型配置不可用')
    expect(screen.getByText('人格设定')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'search.aiSearch' })).toBeDisabled()
    expect(getModelConfigSchemaMock).toHaveBeenCalledTimes(1)

    rerender(<SearchDialog open={false} onOpenChange={onOpenChangeMock} />)
    rerender(<SearchDialog open query="模型列表" onOpenChange={onOpenChangeMock} />)
    expect(await screen.findByText('模型列表')).toBeInTheDocument()
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    expect(getModelConfigSchemaMock).toHaveBeenCalledTimes(2)
  })

  it('索引读取抛错时显示失败来源，重试成功后再执行待提交的问题', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {})
    getBotConfigSchemaMock.mockImplementationOnce(() => {
      throw new Error('索引读取超时')
    })
    searchWithAIStreamMock.mockResolvedValue({ results: [], answer: '已找到' })
    const user = userEvent.setup()
    render(
      <SearchDialog open query="人格设定" aiSearchRequestId={1} onOpenChange={onOpenChangeMock} />
    )
    expect(await screen.findByRole('alert')).toHaveTextContent('Bot 配置 · 索引读取超时')
    expect(screen.queryByText('search.noResults')).not.toBeInTheDocument()
    fireEvent.keyDown(screen.getByPlaceholderText('search.aiHint'), { key: 'Enter', ctrlKey: true })
    expect(searchWithAIStreamMock).not.toHaveBeenCalled()
    await user.click(screen.getByRole('button', { name: 'common.retry' }))
    await waitFor(() => expect(searchWithAIStreamMock).toHaveBeenCalledTimes(1))
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it('卸载时丢弃尚未完成的配置索引结果', async () => {
    let resolveBot = (_value: unknown) => {}
    getBotConfigSchemaMock.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveBot = resolve
        })
    )
    const { unmount } = render(<SearchDialog open onOpenChange={onOpenChangeMock} />)
    await waitFor(() => {
      expect(getBotConfigSchemaMock).toHaveBeenCalled()
    })

    unmount()
    await act(async () => {
      resolveBot(botConfigSchema)
      await Promise.resolve()
    })
  })

  it('索引加载中提前关闭对话框会立即复位加载状态，不会在后续状态滞留 loading', async () => {
    let resolveBot = (_value: unknown) => {}
    getBotConfigSchemaMock.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveBot = resolve
        })
    )
    const { rerender } = render(<SearchDialog open onOpenChange={onOpenChangeMock} />)
    await waitFor(() => {
      expect(getBotConfigSchemaMock).toHaveBeenCalledTimes(1)
    })

    // 提前关闭触发 cleanup 复位 loading
    rerender(<SearchDialog open={false} onOpenChange={onOpenChangeMock} />)
    await act(async () => {
      resolveBot(botConfigSchema)
      await Promise.resolve()
    })

    // 再次打开可正常加载并显示索引结果（不卡 loading）
    getBotConfigSchemaMock.mockResolvedValueOnce(botConfigSchema)
    rerender(<SearchDialog open query="人格设定" onOpenChange={onOpenChangeMock} />)
    expect(await screen.findByText('人格设定')).toBeInTheDocument()
    expect(screen.queryByText('search.indexLoading')).not.toBeInTheDocument()
  })

  it('从主程序与模型配置建立索引，选项描述可被搜索', async () => {
    const modelSchema: ConfigSchema = {
      className: 'ModelConfig',
      classDoc: '',
      fields: [
        {
          name: 'models',
          type: 'select',
          label: '模型列表',
          description: '',
          required: true,
          options: ['gpt', 'claude'],
          'x-option-descriptions': {
            gpt: 'OpenAI',
            claude: 'Anthropic',
          },
        },
      ],
    }
    getBotConfigSchemaMock.mockResolvedValue(botConfigSchema)
    getModelConfigSchemaMock.mockResolvedValue(modelSchema)
    const user = userEvent.setup()
    render(<SearchDialog open onOpenChange={onOpenChangeMock} />)
    await settleSearchDialog()

    const input = screen.getByPlaceholderText('search.aiHint')
    await user.type(input, '人格设定')
    expect(await screen.findByText('人格设定', undefined, { timeout: 5000 })).toBeInTheDocument()

    await user.clear(input)
    await user.type(input, 'OpenAI')
    expect(await screen.findByText('模型列表', undefined, { timeout: 5000 })).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: /模型列表/ }))

    expect(navigateMock).toHaveBeenCalledWith({
      to: '/config/model?field=models&tab=models',
    })
    expect(JSON.parse(localStorage.getItem(RECENT_SEARCH_ROUTES_KEY) ?? '[]')).toEqual([
      '/config/model',
    ])
  })

  it('按分类名与路径片段匹配并排序搜索结果', async () => {
    const user = userEvent.setup()
    render(<SearchDialog open onOpenChange={onOpenChangeMock} />)
    await settleSearchDialog()

    const input = screen.getByPlaceholderText('search.aiHint')
    await user.type(input, '配置')
    await waitFor(
      () => {
        expect(resultButtons().length).toBeGreaterThan(0)
      },
      { timeout: 5000 }
    )
    expect(resultButtons().some((button) => button.textContent?.includes('麦麦设置'))).toBe(true)

    await user.clear(input)
    await user.type(input, 'config')
    await waitFor(
      () => {
        expect(
          resultButtons().some((button) => button.getAttribute('title')?.includes('/config/bot'))
        ).toBe(true)
      },
      { timeout: 5000 }
    )
    await flushConfigIndex()
  })

  it('点击已在最近访问中的页面会去重并保留最近顺序', async () => {
    localStorage.setItem(
      RECENT_SEARCH_ROUTES_KEY,
      JSON.stringify(['/config/bot', '/gone', '/a', '/b', '/c', '/d', '/e', '/f'])
    )
    const user = userEvent.setup()
    render(<SearchDialog open onOpenChange={onOpenChangeMock} />)

    await user.click(await screen.findByRole('button', { name: /麦麦设置/ }))

    expect(navigateMock).toHaveBeenCalledWith({ to: '/config/bot' })
    expect(JSON.parse(localStorage.getItem(RECENT_SEARCH_ROUTES_KEY) ?? '[]')).toEqual([
      '/config/bot',
      '/gone',
      '/a',
      '/b',
      '/c',
      '/d',
      '/e',
      '/f',
    ])
    await flushConfigIndex()
  })

  it('AI 进度覆盖规划、缓存、工具完成/失败与标题目标详情', async () => {
    searchWithAIStreamMock.mockImplementation(
      async (
        _payload: unknown,
        onProgress: (event: {
          type: 'progress'
          stage: string
          status?: string
          round?: number
          tool?: string
          query?: string
          targets?: string[]
          titles?: string[]
          count?: number
          error?: string
        }) => void
      ) => {
        onProgress({ type: 'progress', stage: 'start', status: 'started' })
        onProgress({ type: 'progress', stage: 'planning', status: 'started' })
        onProgress({ type: 'progress', stage: 'cache_hit', status: 'completed' })
        onProgress({
          type: 'progress',
          stage: 'tool',
          status: 'started',
          tool: 'search_webui_index',
          query: '索引查询',
        })
        onProgress({
          type: 'progress',
          stage: 'tool',
          status: 'completed',
          tool: 'search_webui_index',
          count: 2,
          titles: ['文档A', '文档B'],
        })
        onProgress({
          type: 'progress',
          stage: 'tool',
          status: 'failed',
          tool: 'read_official_docs',
          error: '读取失败',
        })
        onProgress({
          type: 'progress',
          stage: 'tool',
          status: 'started',
          tool: 'read_official_docs',
          targets: ['目标1', '目标2'],
        })
        onProgress({ type: 'progress', stage: 'tool', status: 'started' })
        onProgress({ type: 'progress', stage: 'completed', status: 'completed' })
        return {
          cached: true,
          model_name: 'test-utils-model',
          answer: '',
          suggestions: [],
          plugins: [],
          install_requests: [],
          config_updates: [],
          sources: [],
          expanded_terms: ['性格'],
          results: [
            { id: 'missing-id', reason: '幽灵结果' },
            { id: 'c2', reason: '' },
          ],
          total_tokens: 2,
          grounding_error: '',
        }
      }
    )
    const user = userEvent.setup()
    render(<SearchDialog open onOpenChange={onOpenChangeMock} />)
    await settleSearchDialog()

    await user.type(screen.getByPlaceholderText('search.aiHint'), '性格')
    await user.click(await screen.findByRole('button', { name: 'search.aiSearch' }))

    expect(await screen.findByText('search.progressStart')).toBeInTheDocument()
    expect(screen.getByText('search.progressPlanning')).toBeInTheDocument()
    expect(screen.getByText('search.progressCacheHit')).toBeInTheDocument()
    // 同一工具的「开始」紧跟「完成」时合成一步，只保留结果标题
    expect(screen.queryByText('search.progressSearchWebui')).not.toBeInTheDocument()
    expect(screen.getByText('search.progressCompleted')).toBeInTheDocument()
    expect(screen.getByText('search.progressFailed')).toBeInTheDocument()
    expect(screen.getByText('search.progressReadDocs')).toBeInTheDocument()
    expect(screen.getByText('search.progressTool')).toBeInTheDocument()
    expect(screen.getByText('search.progressAnswerCompleted')).toBeInTheDocument()
    expect(screen.getByText('文档A、文档B')).toBeInTheDocument()
    expect(screen.getByText('目标1、目标2')).toBeInTheDocument()
    expect(screen.getByText('读取失败')).toBeInTheDocument()
    expect(screen.getByText('索引查询')).toBeInTheDocument()
    expect(screen.getByText('search.aiUnderstood')).toBeInTheDocument()
    expect(screen.queryByText('幽灵结果')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: /人格设定/ })).toBeInTheDocument()
  })

  it('非 Error 异常显示通用失败文案；已有 failed 进度不再重复追加', async () => {
    searchWithAIStreamMock.mockImplementation(
      async (
        _payload: unknown,
        onProgress: (event: {
          type: 'progress'
          stage: 'failed'
          status: 'failed'
          error: string
        }) => void
      ) => {
        onProgress({
          type: 'progress',
          stage: 'failed',
          status: 'failed',
          error: 'already-failed',
        })
        throw 'not-an-error'
      }
    )
    const user = userEvent.setup()
    render(<SearchDialog open onOpenChange={onOpenChangeMock} />)
    await settleSearchDialog()

    await user.type(screen.getByPlaceholderText('search.aiHint'), '麦麦说话太多')
    await user.click(await screen.findByRole('button', { name: 'search.aiSearch' }))

    expect(await screen.findByText('search.progressAnswerFailed')).toBeInTheDocument()
    expect(screen.getByText('already-failed')).toBeInTheDocument()
    expect(screen.getByText('search.aiFailed')).toBeInTheDocument()
    expect(screen.getAllByText('search.progressAnswerFailed')).toHaveLength(1)
  })

  it('输入变化会中止进行中的 AI 搜索并丢弃迟到结果', async () => {
    searchWithAIStreamMock.mockImplementation(
      async (
        _payload: unknown,
        onProgress: (event: { type: 'progress'; stage: 'start' }) => void,
        signal: AbortSignal
      ) => {
        onProgress({ type: 'progress', stage: 'start' })
        await new Promise<void>((resolve) => {
          if (signal.aborted) {
            resolve()
            return
          }
          signal.addEventListener('abort', () => resolve(), { once: true })
        })
        return {
          cached: false,
          model_name: 'test-utils-model',
          answer: '不该出现的回答',
          suggestions: ['不该出现的建议'],
          plugins: [],
          install_requests: [],
          config_updates: [],
          sources: [],
          expanded_terms: [],
          results: [{ id: 'c0', reason: '迟到推荐' }],
          total_tokens: 2,
          grounding_error: '',
        }
      }
    )
    const user = userEvent.setup()
    render(<SearchDialog open onOpenChange={onOpenChangeMock} />)
    await settleSearchDialog()

    const input = screen.getByPlaceholderText('search.aiHint')
    await user.type(input, '性格')
    await user.click(await screen.findByRole('button', { name: 'search.aiSearch' }))
    expect(await screen.findByText('search.aiSearching')).toBeInTheDocument()
    expect(screen.getByText('search.progressStart')).toBeInTheDocument()

    fireEvent.change(input, { target: { value: '性格x' } })

    await waitFor(() => {
      expect(screen.queryByText('search.aiSearching')).not.toBeInTheDocument()
    })
    expect(screen.queryByText('不该出现的回答')).not.toBeInTheDocument()
    expect(screen.queryByText('不该出现的建议')).not.toBeInTheDocument()
    expect(screen.queryByText('迟到推荐')).not.toBeInTheDocument()
  })
})
