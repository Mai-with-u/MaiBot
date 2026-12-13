import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { ModelConfigPage } from '../model'
import { modelListCache } from '../model/constants'
import type { ModelInfo } from '../model/types'
import { WebSearchDialog } from '../webSearch/WebSearchDialog'
import * as configApi from '@/lib/config-api'
import * as configSearchNavigation from '@/lib/config-search-navigation'
import * as expressionApi from '@/lib/expression-api'
import * as memoryApi from '@/lib/memory-api'

const toastMock = vi.fn()
const routeState = vi.hoisted(() => ({ searchStr: '' }))
const tourState = vi.hoisted(() => ({ startTour: vi.fn() }))

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  localStorage.removeItem('maibot-model-task-guide-dismissed')
  modelListCache.clear()
})

vi.mock('@/hooks/use-toast', () => ({ useToast: () => ({ toast: toastMock }) }))
vi.mock('@tanstack/react-router', () => ({
  useNavigate: () => vi.fn(),
  useRouterState: ({
    select,
  }: {
    select: (state: { location: { searchStr: string } }) => string
  }) => select({ location: { searchStr: routeState.searchStr } }),
}))
vi.mock('@/lib/restart-context', () => ({
  RestartProvider: ({ children }: { children: React.ReactNode }) => children,
  useRestart: () => ({ isRestarting: false, triggerRestart: vi.fn() }),
}))
vi.mock('@/components/restart-overlay', () => ({ RestartOverlay: () => null }))
vi.mock('../model/components/TaskUsageStats', () => ({ TaskUsageStats: () => null }))

// 仅 stub useModelTour（页面只取 startTour/isRunning），保留 useModelAutoSave/useModelFetcher 真实
vi.mock('../model/hooks', async (importActual) => {
  const actual = await importActual<typeof import('../model/hooks')>()
  return {
    ...actual,
    useModelTour: () => ({ startTour: tourState.startTour, isRunning: false, stepIndex: 0 }),
  }
})

vi.mock('@/lib/config-api', () => ({
  getBotConfigCached: async () => ({ visual: { planner_mode: 'auto', replyer_mode: 'auto' } }),
  createModelConfigVersion: vi.fn(),
  deleteModelConfigVersion: vi.fn(),
  getModelConfigCached: vi.fn(),
  getModelConfig: vi.fn(),
  getModelConfigSchema: vi.fn(),
  getModelConfigVersions: vi.fn(),
  switchModelConfigVersion: vi.fn(),
  updateModelConfig: vi.fn(),
  testProviderConnection: vi.fn(),
  testModelCapability: vi.fn(),
  previewSpeech: vi.fn(),
  fetchProviderModels: vi.fn(),
  fetchModelClientTypes: vi.fn(),
}))

vi.mock('@/lib/expression-api', () => ({ getExpressionVectorBuildProgress: vi.fn() }))
vi.mock('@/lib/memory-api', () => ({ getMemoryRuntimeConfig: vi.fn() }))

vi.mock('../modelProvider/ProviderForm', async (importActual) => {
  const { ProviderForm } = await importActual<typeof import('../modelProvider/ProviderForm')>()
  return {
    ProviderForm: (props: React.ComponentProps<typeof ProviderForm>) =>
      props.fixedProtocol ? (
        <ProviderForm {...props} />
      ) : props.open ? (
        <div data-testid="provider-form">厂商表单</div>
      ) : null,
  }
})

function provider(
  name: string,
  extra: Partial<{ base_url: string; api_key: string; client_type: string }> = {}
) {
  return {
    name,
    base_url: 'https://api.openai.com/v1',
    api_key: 'sk-x',
    client_type: 'openai',
    ...extra,
  }
}

type ModelConfigFixture = ReturnType<typeof baseConfig> & { _warnings?: string[] }

function makeMockModelConfig(
  overrides: Partial<{
    models: ModelConfigFixture['models']
    api_providers: ModelConfigFixture['api_providers']
    model_task_config: ModelConfigFixture['model_task_config']
    _warnings: string[]
  }> = {}
): ModelConfigFixture {
  const base = baseConfig()
  return {
    ...base,
    ...overrides,
    models: overrides.models ?? base.models,
    api_providers: overrides.api_providers ?? base.api_providers,
    model_task_config: overrides.model_task_config ?? base.model_task_config,
  }
}

function useLoadedModelConfig(config: configApi.ModelConfigData, schema?: unknown) {
  vi.mocked(configApi.getModelConfigCached).mockResolvedValue(config)
  vi.mocked(configApi.getModelConfig).mockResolvedValue(config)
  if (schema !== undefined) {
    vi.mocked(configApi.getModelConfigSchema).mockResolvedValue(schema as never)
  }
}

function baseConfig() {
  return {
    _shared_catalog: { revision: 'catalog-1' },
    _task_revision: 'tasks-1',
    models: [
      { model_type: 'llm', name: 'gpt-4', model_identifier: 'gpt-4', api_provider: 'openai' },
    ],
    api_providers: [provider('openai')],
    model_task_config: {
      replyer: { model_list: ['gpt-4'] },
      embedding: { model_list: ['old-embed-model'] },
    },
  }
}

function baseSchema() {
  return {
    schema: {
      nested: {
        model_task_config: {
          fields: [{ name: 'embedding', type: 'object', advanced: false, description: '嵌入模型' }],
        },
      },
    },
  }
}

function ollamaAndOpenAiConfig() {
  return makeMockModelConfig({
    models: [
      { model_type: 'llm', name: 'gpt-4', model_identifier: 'gpt-4', api_provider: 'openai' },
      {
        model_type: 'llm',
        name: 'local-model',
        model_identifier: 'local-model',
        api_provider: 'ollama',
      },
    ],
    api_providers: [
      ...baseConfig().api_providers,
      provider('ollama', { base_url: 'http://127.0.0.1:11434/v1', api_key: 'local' }),
    ],
  })
}

function withEmbeddingModels(config = baseConfig()) {
  return {
    ...config,
    models: [
      ...config.models,
      ...['old-embed-model', 'new-embed-model', 'another-embed-model'].map((name) => ({
        model_type: 'embedding',
        name,
        model_identifier: name,
        api_provider: 'openai',
      })),
    ],
  }
}

function schemaWithTasks() {
  return {
    schema: {
      nested: {
        model_task_config: {
          fields: [
            { name: 'replyer', type: 'object', advanced: false, description: '回复' },
            { name: 'embedding', type: 'object', advanced: false, description: '嵌入模型' },
            { name: 'vlm', type: 'object', advanced: false, description: '视觉' },
            { name: 'voice', type: 'object', advanced: true, description: '语音' },
            { name: 'tts', type: 'object', advanced: true, description: '语音合成' },
          ],
        },
      },
    },
  }
}

function baseVersions() {
  return {
    success: true,
    active_version: {
      id: 'active',
      label: '默认配置',
      created_at: 1,
      modified_at: 1,
      size: 100,
      active: true,
      inner_config_version: '1.17.6',
      valid: true,
      error: null,
    },
    versions: [],
  }
}

function makeModels(count: number, provider = 'openai') {
  return Array.from({ length: count }, (_, index) => ({
    name: `model-${String(index).padStart(2, '0')}`,
    model_type: 'llm',
    model_identifier: `id-${index}`,
    api_provider: provider,
    price_in: 1,
    price_out: 2,
  }))
}

function getModelTable() {
  return screen.getByRole('table', { name: '模型列表' })
}

function expectTableHasModel(name: string) {
  expect(
    within(getModelTable()).getByRole('button', { name: `编辑模型 ${name}` })
  ).toBeInTheDocument()
}

function expectTableNotHasModel(name: string) {
  expect(
    within(getModelTable()).queryByRole('button', { name: `编辑模型 ${name}` })
  ).not.toBeInTheDocument()
}

function getModelListScroller() {
  return document.querySelector<HTMLElement>('[data-config-field-path="models"]')
}

function setScrollMetrics(
  element: HTMLElement,
  metrics: { scrollHeight: number; scrollTop: number; clientHeight: number }
) {
  Object.defineProperty(element, 'scrollHeight', {
    configurable: true,
    value: metrics.scrollHeight,
  })
  Object.defineProperty(element, 'scrollTop', { configurable: true, value: metrics.scrollTop })
  Object.defineProperty(element, 'clientHeight', {
    configurable: true,
    value: metrics.clientHeight,
  })
}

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

function deferred<T>() {
  let resolve!: (value: T | PromiseLike<T>) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

function clickLatestToastAction() {
  const payload = toastMock.mock.calls.at(-1)?.[0] as
    { action?: { props?: { onClick?: () => void } } } | undefined
  payload?.action?.props?.onClick?.()
}

function matchMediaStub(matches: (query: string) => boolean): typeof window.matchMedia {
  return ((query: string) => ({
    matches: matches(query),
    media: query,
    onchange: null,
    addListener: () => undefined,
    removeListener: () => undefined,
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
    dispatchEvent: () => false,
  })) as typeof window.matchMedia
}

function stubMatchMedia(matchesMinWidthLg: boolean) {
  const original = window.matchMedia
  window.matchMedia = matchMediaStub((query) => {
    if (query.includes('min-width: 1024px')) return matchesMinWidthLg
    return query.includes('min-width: 768px')
  })
  return () => {
    window.matchMedia = original
  }
}

function getModelIdentifierCombobox(container: HTMLElement) {
  return within(container).getByRole('button', { name: '展开列表' })
}

function clickDialogAction(container: HTMLElement, name: string) {
  const buttons = within(container).getAllByRole('button', { name })
  const labeled = buttons.find((button) => button.getAttribute('data-dashboard-button') === 'true')
  fireEvent.click(labeled ?? buttons[0])
}

function versionEntry(
  overrides: Partial<configApi.ModelConfigVersionInfo> &
    Pick<configApi.ModelConfigVersionInfo, 'id' | 'label'>
): configApi.ModelConfigVersionInfo {
  return {
    created_at: 1700000000,
    modified_at: 1700000000,
    size: 10,
    active: false,
    inner_config_version: '1.17.6',
    valid: true,
    error: null,
    ...overrides,
  }
}

function extraVersions() {
  return {
    ...baseVersions(),
    versions: [
      versionEntry({ id: 'v1', label: '夜间副本' }),
      versionEntry({
        id: 'v-invalid',
        label: '损坏副本',
        created_at: 0,
        modified_at: 0,
        valid: false,
        error: '解析失败',
      }),
    ],
  }
}

beforeEach(() => {
  routeState.searchStr = ''
  window.matchMedia = matchMediaStub((query) => query.includes('min-width: 768px'))
  window.history.replaceState(null, '', '/config/model')
  localStorage.removeItem('maibot-model-task-guide-dismissed')
  installPointerCaptureStub()
  vi.mocked(configApi.fetchModelClientTypes).mockResolvedValue([])
  useLoadedModelConfig(makeMockModelConfig())
  vi.mocked(configApi.getModelConfigSchema).mockResolvedValue(baseSchema().schema as never)
  vi.mocked(configApi.getModelConfigVersions).mockResolvedValue(baseVersions() as never)
  vi.mocked(expressionApi.getExpressionVectorBuildProgress).mockResolvedValue({
    status: 'running',
    completed: 40,
    total: 100,
    percent: 40,
  })
  vi.mocked(memoryApi.getMemoryRuntimeConfig).mockResolvedValue({
    success: true,
    embedding_fingerprint: { model: 'old-embed-model' },
    vector_rebuild_required: true,
  } as never)
  vi.mocked(configApi.createModelConfigVersion).mockResolvedValue({
    ...baseVersions().active_version,
    id: 'v1',
    label: '测试副本',
    active: false,
  } as never)
  vi.mocked(configApi.switchModelConfigVersion).mockResolvedValue(
    baseVersions().active_version as never
  )
  vi.mocked(configApi.deleteModelConfigVersion).mockResolvedValue(undefined as never)
  vi.mocked(configApi.updateModelConfig).mockResolvedValue({
    success: true,
    catalog_revision: 'catalog-1',
    task_revision: 'tasks-1',
  })
  vi.mocked(configApi.testProviderConnection).mockResolvedValue({
    network_ok: true,
    api_key_valid: true,
    latency_ms: 120,
    error: null,
    http_status: 200,
  } as never)
  vi.mocked(configApi.testModelCapability).mockResolvedValue({
    success: true,
    model_name: 'gpt-4',
    visual_tested: false,
    tool_call_ok: true,
    response: 'ok',
    reasoning: '',
    tool_calls: [],
    latency_ms: 100,
    error: null,
    prompt_tokens: 1,
    completion_tokens: 1,
    total_tokens: 2,
  } as never)
  vi.mocked(configApi.fetchProviderModels).mockResolvedValue([])
})

async function renderModelPage() {
  render(<ModelConfigPage />)
  // 等待初始加载完成（任意一个 tab 出现；深链打开抽屉时 Radix Dialog 会将背景 tab 标为 aria-hidden）
  await screen.findByRole('tab', { name: /^模型库/, hidden: true })
}

async function openConfigurationTab(user: ReturnType<typeof userEvent.setup>) {
  await user.click(screen.getByRole('tab', { name: /^模型库/ }))
  await screen.findByRole('table', { name: '模型列表' })
}

async function openAddModel(user: ReturnType<typeof userEvent.setup>) {
  await user.click(document.querySelector<HTMLButtonElement>('[data-tour="add-model-button"]')!)
  await user.click(screen.getByRole('menuitem', { name: '添加 LLM 模型' }))
}

async function openVersionAction(user: ReturnType<typeof userEvent.setup>, name: string) {
  await user.click(screen.getByRole('button', { name: '分工方案' }))
  await user.click(screen.getByRole('menuitem', { name }))
}

async function openTaskEditor(
  user: ReturnType<typeof userEvent.setup>,
  task: string,
  title: string
) {
  const selector = `[data-config-field-path="model_task_config.${task}"]`
  if (!document.querySelector(selector)) {
    await user.click(screen.getByRole('button', { name: /MORE/ }))
  }
  const card = document.querySelector<HTMLElement>(selector)!
  await user.click(within(card).getByRole('button', { name: /编辑|安排模型|设置/ }))
  return screen.findByRole('dialog', { name: new RegExp(title) })
}

async function selectTaskModel(
  user: ReturnType<typeof userEvent.setup>,
  editor: HTMLElement,
  name: string
) {
  await user.click(within(editor).getByRole('combobox', { name: '添加模型' }))
  await user.click(await screen.findByRole('option', { name: new RegExp(`^${name}`) }))
}

describe('ModelConfigPage 特征化', () => {
  const mediaPlugin: configApi.ModelClientType = {
    client_type: 'fixture.media',
    owner_plugin_id: 'fixture.plugin',
    version: '1',
    description: '',
    builtin: false,
    formats: {
      asr: {},
      tts: { 'deepseek-tts': { label: '插件朗读', voices: { soft: '轻声' } } },
      web: ['web_search'],
    },
  }

  it('同标识符的插件合成模板使用自己的账号和音色', async () => {
    const user = userEvent.setup()
    const config = {
      ...baseConfig(),
      models: [],
      api_providers: [
        {
          name: '官方账号',
          client_type: 'openai',
          api_key: 'a',
          base_url: 'https://api.deepseek.com',
        },
        {
          name: '插件账号',
          client_type: 'fixture.media',
          api_key: 'b',
          base_url: 'https://example.org',
        },
      ],
    }
    useLoadedModelConfig(config)
    vi.mocked(configApi.fetchModelClientTypes).mockResolvedValueOnce([mediaPlugin])
    await renderModelPage()
    await openConfigurationTab(user)
    await user.click(document.querySelector<HTMLButtonElement>('[data-tour="add-model-button"]')!)
    await user.click(screen.getByRole('menuitem', { name: '其他模型' }))
    fireEvent.click(await screen.findByRole('menuitem', { name: '语音合成模型' }))
    const dialog = within(await screen.findByRole('dialog', { name: '添加语音合成模型' }))
    await user.click(dialog.getByLabelText(/语音类型/))
    await user.click(await screen.findByRole('option', { name: 'fixture.media' }))
    await user.click(dialog.getByLabelText(/合成模型/))
    await user.click(await screen.findByRole('option', { name: /插件朗读/ }))
    expect(dialog.getByLabelText(/连接方式/)).toHaveTextContent('插件账号')
    expect(dialog.getByLabelText(/音色/)).toHaveTextContent('轻声')
    expect(dialog.getByRole('button', { name: '试听' })).toBeEnabled()
    await user.click(dialog.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(configApi.updateModelConfig).toHaveBeenCalled())
    expect(vi.mocked(configApi.updateModelConfig).mock.calls.at(-1)![0].models).toContainEqual(
      expect.objectContaining({
        model_identifier: 'deepseek-tts',
        model_type: 'tts',
        api_provider: '插件账号',
        extra_params: { voice_id: 'soft' },
      })
    )
  })

  it('从语音表单新建插件连接，保存后继续设置模型名称', async () => {
    const user = userEvent.setup()
    vi.mocked(configApi.fetchModelClientTypes).mockResolvedValue([mediaPlugin])
    await renderModelPage()
    await openConfigurationTab(user)
    await user.click(document.querySelector<HTMLButtonElement>('[data-tour="add-model-button"]')!)
    await user.click(screen.getByRole('menuitem', { name: '其他模型' }))
    fireEvent.click(await screen.findByRole('menuitem', { name: '语音合成模型' }))
    const form = within(await screen.findByRole('dialog', { name: '添加语音合成模型' }))
    await user.click(form.getByLabelText(/语音类型/))
    await user.click(await screen.findByRole('option', { name: 'fixture.media' }))
    expect(form.queryByLabelText(/合成模型/)).not.toBeInTheDocument()
    expect(form.getByRole('button', { name: '保存' })).toBeDisabled()
    await user.click(form.getByLabelText(/连接方式/))
    await user.click(await screen.findByRole('option', { name: /填写其他连接信息/ }))
    const connection = within(await screen.findByRole('dialog', { name: '添加提供商' }))
    await user.type(connection.getByLabelText(/基础 URL/), 'https://example.org/v1')
    await user.click(connection.getByRole('button', { name: '保存' }))
    await waitFor(() =>
      expect(screen.queryByRole('dialog', { name: '添加提供商' })).not.toBeInTheDocument()
    )
    expect(form.getByLabelText(/连接方式/)).toHaveTextContent('fixture.media')
    await user.click(form.getByLabelText(/合成模型/))
    await user.click(await screen.findByRole('option', { name: '插件朗读' }))
    expect(form.getByRole('button', { name: '试听' })).toBeEnabled()
    await user.clear(form.getByLabelText(/名称/))
    await user.type(form.getByLabelText(/名称/), '轻声朗读')
    await user.click(form.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(configApi.updateModelConfig).toHaveBeenCalled())
    expect(vi.mocked(configApi.updateModelConfig).mock.calls.at(-1)![0].models).toContainEqual(
      expect.objectContaining({
        name: '轻声朗读',
        api_provider: 'fixture.media',
        model_identifier: 'deepseek-tts',
      })
    )
  })

  it('可以保存由插件自行鉴权的联网服务', async () => {
    const user = userEvent.setup()
    const onSave = vi.fn().mockResolvedValue(undefined)
    vi.mocked(configApi.fetchModelClientTypes).mockResolvedValueOnce([mediaPlugin])
    render(
      <WebSearchDialog
        config={{ services: {}, preview_chars: 4000 }}
        models={[]}
        providers={[]}
        editingName={null}
        assignedService=""
        onClose={vi.fn()}
        onSave={onSave}
      />
    )
    await user.type(screen.getByLabelText('服务名称'), '插件搜索')
    await user.click(screen.getByLabelText('服务商'))
    await user.click(await screen.findByRole('option', { name: /fixture\.media/ }))
    await user.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() =>
      expect(onSave).toHaveBeenCalledWith(
        expect.objectContaining({
          services: {
            插件搜索: expect.objectContaining({
              adapter: 'plugin:fixture.plugin/fixture.media',
              api_key: '',
            }),
          },
        })
      )
    )
  })

  it('初始加载调用 getModelConfigCached + getModelConfigSchema 并渲染', async () => {
    await renderModelPage()
    expect(configApi.getModelConfigCached).toHaveBeenCalled()
    expect(configApi.getModelConfigSchema).toHaveBeenCalled()
    expect(screen.getByRole('tab', { name: /^模型库/ })).toBeInTheDocument()
  })

  it.each([true, false])('从模板保存 DeepSeek ASR（复用现有厂商 %s）', async (reuse) => {
    const user = userEvent.setup()
    const config = {
      ...baseConfig(),
      api_providers: reuse
        ? [
            {
              name: '语音账号',
              base_url: 'https://api.deepseek.com/v1/',
              api_key: 'saved-key',
              client_type: 'openai_responses',
            },
          ]
        : [],
      models: [],
    }
    useLoadedModelConfig(config)
    await renderModelPage()
    await openConfigurationTab(user)
    await user.click(document.querySelector<HTMLButtonElement>('[data-tour="add-model-button"]')!)
    await user.click(screen.getByRole('menuitem', { name: '其他模型' }))
    fireEvent.click(await screen.findByRole('menuitem', { name: '语音识别模型' }))
    const dialog = within(await screen.findByRole('dialog', { name: '添加语音识别' }))
    await user.click(dialog.getByLabelText(/语音类型/))
    await user.click(await screen.findByRole('option', { name: 'DeepSeek' }))
    if (!reuse) await user.type(dialog.getByLabelText(/API Key/), 'new-key')
    await user.click(dialog.getByLabelText(/识别模型/))
    await user.click(await screen.findByRole('option', { name: 'DeepSeek ASR' }))
    await user.click(dialog.getByRole('button', { name: '保存' }))
    const provider = reuse ? '语音账号' : 'DeepSeek'
    await waitFor(() => expect(configApi.updateModelConfig).toHaveBeenCalled())
    const saved = vi.mocked(configApi.updateModelConfig).mock.calls.at(-1)![0]
    expect(saved.models).toEqual([
      expect.objectContaining({
        name: 'DeepSeek ASR',
        model_identifier: 'deepseek-asr',
        model_type: 'asr',
        api_provider: provider,
      }),
    ])
    if (!reuse)
      expect(saved.api_providers).toEqual([
        expect.objectContaining({
          name: provider,
          base_url: 'https://api.deepseek.com',
          api_key: 'new-key',
        }),
      ])
  })

  it.each([
    ['DeepSeek TTS', 'deepseek-tts', 'DeepSeek', '海星', '暗潮（男声）', 'tide'],
    [
      'StepAudio 3 TTS',
      'stepaudio-3-tts',
      'StepFun',
      '自信男声',
      '气质温婉',
      'elegantgentle-female',
    ],
  ])(
    '从模型库试听 %s 并保存所选音色',
    async (label, identifier, provider, initial, selected, voice) => {
      const user = userEvent.setup()
      await renderModelPage()
      await openConfigurationTab(user)
      await user.click(document.querySelector<HTMLButtonElement>('[data-tour="add-model-button"]')!)
      await user.click(screen.getByRole('menuitem', { name: '其他模型' }))
      fireEvent.click(await screen.findByRole('menuitem', { name: '语音合成模型' }))
      const dialog = within(await screen.findByRole('dialog', { name: '添加语音合成模型' }))
      expect(dialog.queryByLabelText(/连接方式/)).not.toBeInTheDocument()
      await user.click(dialog.getByLabelText(/语音类型/))
      await user.click(await screen.findByRole('option', { name: new RegExp(provider) }))
      expect(dialog.queryByLabelText(/合成模型/)).not.toBeInTheDocument()
      await user.type(dialog.getByLabelText(/API Key/), 'test-key')
      await user.click(dialog.getByLabelText(/合成模型/))
      await user.click(await screen.findByRole('option', { name: label }))
      expect(dialog.getByLabelText(/音色/)).toHaveTextContent(initial)
      expect(dialog.getByRole('button', { name: '试听' })).toBeEnabled()
      await user.click(dialog.getByLabelText(/音色/))
      await user.click(await screen.findByRole('option', { name: selected }))
      vi.mocked(configApi.previewSpeech).mockResolvedValue(new Blob([], { type: 'audio/wav' }))
      vi.stubGlobal(
        'URL',
        class extends URL {
          static createObjectURL = vi.fn(() => 'blob:preview')
          static revokeObjectURL = vi.fn()
        }
      )
      const play = vi.spyOn(HTMLMediaElement.prototype, 'play').mockResolvedValue(undefined)
      const pause = vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(() => {})
      try {
        await user.click(dialog.getByRole('button', { name: '试听' }))
        expect(configApi.previewSpeech).toHaveBeenCalledWith(
          identifier,
          voice,
          { draft_api_key: 'test-key' },
          expect.any(AbortSignal)
        )
        expect(play).toHaveBeenCalledOnce()
        expect(configApi.updateModelConfig).not.toHaveBeenCalled()
        await user.click(dialog.getByRole('button', { name: '停止' }))
        await user.click(dialog.getByRole('button', { name: '试听' }))
        expect(configApi.previewSpeech).toHaveBeenCalledTimes(1)
        await user.click(dialog.getByLabelText(/音色/))
        await user.click(await screen.findByRole('option', { name: new RegExp(initial) }))
        await waitFor(() => expect(URL.revokeObjectURL).toHaveBeenCalledWith('blob:preview'))
        expect(dialog.getByRole('button', { name: '试听' })).toBeEnabled()
        await user.click(dialog.getByLabelText(/音色/))
        await user.click(await screen.findByRole('option', { name: selected }))
        await user.click(dialog.getByRole('button', { name: '保存' }))
      } finally {
        play.mockRestore()
        pause.mockRestore()
        vi.unstubAllGlobals()
      }
      await waitFor(() => expect(configApi.updateModelConfig).toHaveBeenCalled())
      const saved = vi.mocked(configApi.updateModelConfig).mock.calls.at(-1)![0]
      expect(saved.models).toContainEqual(
        expect.objectContaining({
          name: label,
          model_identifier: identifier,
          model_type: 'tts',
          api_provider: provider,
          extra_params: { voice_id: voice },
        })
      )
    }
  )

  it('从语音分工跳转到模型库添加语音识别模型', async () => {
    const user = userEvent.setup()
    const config = baseConfig()
    vi.mocked(configApi.getModelConfigCached).mockResolvedValue({
      ...config,
      model_task_config: { ...config.model_task_config, voice: { model_list: [] } },
    } as never)
    vi.mocked(configApi.getModelConfigSchema).mockResolvedValue(schemaWithTasks().schema as never)
    await renderModelPage()
    await user.click(screen.getByRole('tab', { name: /^分工/ }))
    await user.click(screen.getByRole('button', { name: /MORE/ }))
    const row = document.querySelector<HTMLElement>(
      '[data-config-field-path="model_task_config.voice"]'
    )!
    await user.click(within(row).getByRole('button', { name: /设置|安排模型|开启/ }))
    await user.click(screen.getByRole('button', { name: '添加语音识别模型' }))
    const form = within(await screen.findByRole('dialog', { name: '添加语音识别' }))
    await user.click(form.getByLabelText(/语音类型/))
    await user.click(await screen.findByRole('option', { name: 'OpenAI' }))
    await user.click(form.getByLabelText(/识别模型/))
    await user.click(await screen.findByRole('option', { name: 'OpenAI GPT Transcribe' }))
    await user.click(form.getByRole('button', { name: '保存' }))
    expect(await screen.findByRole('tab', { name: /^模型库/, selected: true })).toBeInTheDocument()
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  })

  it('语音合成分工只列出合成模型，并能打开模型库的添加卡片', async () => {
    const user = userEvent.setup()
    const config = baseConfig()
    vi.mocked(configApi.getModelConfigCached).mockResolvedValue({
      ...config,
      models: [
        ...config.models,
        {
          name: '朗读',
          model_type: 'tts',
          model_identifier: 'deepseek-tts',
          api_provider: 'openai',
        },
      ],
      model_task_config: { ...config.model_task_config, tts: { model_list: [] } },
    } as never)
    vi.mocked(configApi.getModelConfigSchema).mockResolvedValue(schemaWithTasks().schema as never)
    await renderModelPage()
    await user.click(screen.getByRole('button', { name: /MORE/ }))
    const row = document.querySelector<HTMLElement>(
      '[data-config-field-path="model_task_config.tts"]'
    )!
    await user.click(within(row).getByRole('button', { name: /设置|安排模型|开启/ }))
    await user.click(
      within(await screen.findByRole('dialog')).getByRole('combobox', { name: '添加模型' })
    )
    expect(await screen.findByRole('option', { name: /朗读/ })).toBeInTheDocument()
    expect(screen.queryByRole('option', { name: /gpt-4/ })).not.toBeInTheDocument()
    await user.keyboard('{Escape}')
    await user.click(screen.getByRole('button', { name: '添加语音合成模型' }))
    expect(await screen.findByRole('dialog', { name: '添加语音合成模型' })).toBeInTheDocument()
    expect(window.location.search).toBe('?tab=configuration')
  })

  it('加载失败只显示错误和重试，读取成功后开放编辑', async () => {
    const user = userEvent.setup()
    vi.mocked(configApi.getModelConfigCached).mockRejectedValueOnce(new Error('后端超时'))
    render(<ModelConfigPage />)
    expect(await screen.findByRole('alert')).toHaveTextContent('后端超时')
    expect(screen.queryByRole('tab', { name: /^模型库/ })).not.toBeInTheDocument()
    expect(configApi.updateModelConfig).not.toHaveBeenCalled()
    await user.click(screen.getByRole('button', { name: '重新加载' }))
    expect(await screen.findByRole('tab', { name: /^模型库/ })).toBeInTheDocument()
    expect(configApi.getModelConfigCached).toHaveBeenLastCalledWith(true)
  })

  it('加载未完成时展示加载状态', async () => {
    vi.mocked(configApi.getModelConfigCached).mockImplementation(() => new Promise(() => undefined))
    render(<ModelConfigPage />)
    expect(await screen.findByRole('status', { name: '加载中' })).toBeInTheDocument()
  })

  it('DeepSeek Responses 模型默认缓存，并在高级设置中映射思考与联网参数', async () => {
    const user = userEvent.setup()
    const deepSeekConfig = {
      ...baseConfig(),
      models: [],
      api_providers: [
        {
          name: '自定义名称',
          base_url: 'https://api.deepseek.com',
          api_key: 'sk-deepseek',
          client_type: 'openai_responses',
        },
      ],
    }
    useLoadedModelConfig(deepSeekConfig)

    await renderModelPage()
    await user.click(screen.getByRole('tab', { name: /^模型库/ }))
    await openAddModel(user)

    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByRole('heading', { name: '添加 LLM 模型' })).toBeInTheDocument()
    expect(within(dialog).queryByText('支持缓存')).not.toBeInTheDocument()
    fireEvent.change(within(dialog).getByLabelText(/模型标识符/), {
      target: { value: 'deepseek-v4-pro' },
    })
    const thinkingSwitch = within(dialog).getByRole('switch', { name: '启用思考' })
    const effortSelect = within(dialog).getByRole('combobox', { name: '思考力度' })
    const webSearchSwitch = within(dialog).getByRole('switch', { name: '启用联网搜索' })
    expect(thinkingSwitch).toBeChecked()
    expect(effortSelect).toBeEnabled()
    expect(webSearchSwitch).not.toBeChecked()

    await user.click(webSearchSwitch)
    await user.click(thinkingSwitch)
    expect(webSearchSwitch).toBeChecked()
    expect(thinkingSwitch).not.toBeChecked()
    expect(effortSelect).toBeDisabled()
    expect(within(dialog).getByText('已配置 2 个参数')).toBeInTheDocument()

    await user.click(within(dialog).getByRole('button', { name: '已配置 2 个参数' }))
    const extraParamsDialog = await screen.findByRole('dialog', { name: '编辑额外参数' })
    await user.click(within(extraParamsDialog).getByRole('tab', { name: 'JSON 编辑' }))
    const jsonEditor = within(extraParamsDialog).getByRole('textbox')
    expect((jsonEditor as HTMLTextAreaElement).value).toContain('"reasoning"')
    expect((jsonEditor as HTMLTextAreaElement).value).toContain('"effort": "none"')

    fireEvent.change(jsonEditor, {
      target: {
        value: JSON.stringify(
          {
            reasoning: { effort: 'max' },
            thinking: { type: 'disabled' },
            tools: [{ type: 'web_search' }],
          },
          null,
          2
        ),
      },
    })
    expect(within(extraParamsDialog).getByRole('button', { name: '保存' })).toBeDisabled()

    fireEvent.change(jsonEditor, {
      target: {
        value: JSON.stringify(
          {
            reasoning: { effort: 'max' },
            tools: [{ type: 'web_search' }],
          },
          null,
          2
        ),
      },
    })
    const saveExtraParamsButton = within(extraParamsDialog).getByRole('button', { name: '保存' })
    fireEvent.pointerDown(saveExtraParamsButton, { pointerType: 'touch' })
    // 内层弹窗打开时 Radix 会把外层弹窗标记为 aria-hidden，但外层不应被触摸事件卸载。
    expect(dialog).toBeInTheDocument()
    await user.click(saveExtraParamsButton)
    expect(within(dialog).getByRole('heading', { name: '添加 LLM 模型' })).toBeInTheDocument()
    expect(thinkingSwitch).toBeChecked()
    expect(effortSelect).toBeEnabled()
    expect(effortSelect).toHaveTextContent('最高')

    await user.click(within(dialog).getByRole('switch', { name: '高级设置' }))
    expect(within(dialog).queryByRole('switch', { name: '支持缓存' })).not.toBeInTheDocument()
    const sendTemperatureSwitch = within(dialog).getByRole('switch', {
      name: '发送 temperature 参数',
    })
    const customTemperatureSwitch = within(dialog).getByRole('switch', { name: '自定义模型温度' })
    expect(sendTemperatureSwitch).toBeChecked()
    await user.click(sendTemperatureSwitch)
    expect(customTemperatureSwitch).toBeDisabled()
    await user.click(sendTemperatureSwitch)
    expect(customTemperatureSwitch).toBeEnabled()

    await user.click(within(dialog).getByRole('button', { name: '已配置 2 个参数' }))
    const reopenedExtraParamsDialog = await screen.findByRole('dialog', {
      name: '编辑额外参数',
    })
    await user.click(within(reopenedExtraParamsDialog).getByRole('tab', { name: 'JSON 编辑' }))
    fireEvent.change(within(reopenedExtraParamsDialog).getByRole('textbox'), {
      target: { value: '' },
    })
    await user.click(within(reopenedExtraParamsDialog).getByRole('button', { name: '保存' }))

    expect(within(dialog).getByRole('heading', { name: '添加 LLM 模型' })).toBeInTheDocument()
    expect(within(dialog).getByText('未配置额外参数')).toBeInTheDocument()
  })

  describe('embedding 换模型警告', () => {
    beforeEach(() => {
      const config = withEmbeddingModels()
      useLoadedModelConfig(config)
    })

    it('显示表达库进度和记忆库重建状态', async () => {
      const user = userEvent.setup()
      await renderModelPage()
      await user.click(screen.getByRole('tab', { name: /^分工/ }))
      await openTaskEditor(user, 'embedding', '文本嵌入')

      expect(await screen.findByText('表达库构建')).toBeInTheDocument()
      expect(screen.getByText('后台补建中 · 40/100')).toBeInTheDocument()
      expect(screen.getByText('记忆库构建')).toBeInTheDocument()
      expect(screen.getByText('需要在长期记忆页重建向量')).toBeInTheDocument()
    })

    it('确认后应用选中的模型', async () => {
      const user = userEvent.setup()
      await renderModelPage()
      await user.click(screen.getByRole('tab', { name: /^分工/ }))
      const editor = await openTaskEditor(user, 'embedding', '文本嵌入')
      await selectTaskModel(user, editor, 'new-embed-model')
      expect(await screen.findByText('更换嵌入模型警告')).toBeInTheDocument()

      await user.click(screen.getByRole('button', { name: '确认更换' }))
      await waitFor(() =>
        expect(within(editor).getByRole('list', { name: '文本嵌入的模型顺序' })).toHaveTextContent(
          'new-embed-model'
        )
      )
    })

    it('取消则不应用变更', async () => {
      const user = userEvent.setup()
      await renderModelPage()
      await user.click(screen.getByRole('tab', { name: /^分工/ }))
      const editor = await openTaskEditor(user, 'embedding', '文本嵌入')
      await selectTaskModel(user, editor, 'new-embed-model')
      expect(await screen.findByText('更换嵌入模型警告')).toBeInTheDocument()

      await user.click(screen.getByRole('button', { name: '取消' }))
      await waitFor(() => expect(screen.queryByText('更换嵌入模型警告')).not.toBeInTheDocument())
      expect(within(editor).getByRole('list', { name: '文本嵌入的模型顺序' })).toHaveTextContent(
        'old-embed-model'
      )
    })
  })

  it('移动端由页面承载纵向滚动，子标签内容不被裁切', async () => {
    await renderModelPage()

    const page = document.querySelector('[data-model-config-page="true"]')
    expect(page?.parentElement).toHaveClass('overflow-y-auto', 'lg:overflow-hidden')
    expect(page).toHaveClass('min-h-full', 'lg:h-full', 'lg:overflow-hidden')

    const configurationPanel = screen.getByRole('tabpanel')
    expect(configurationPanel).toHaveClass('overflow-visible', 'lg:overflow-hidden')
  })

  it('模型改名时原子保存模型列表与任务引用', async () => {
    const user = userEvent.setup()
    await renderModelPage()

    await openConfigurationTab(user)
    await user.click(within(getModelTable()).getByRole('button', { name: '编辑模型 gpt-4' }))
    const nameInput = await screen.findByRole('textbox', { name: /^名称/ })
    await user.clear(nameInput)
    await user.type(nameInput, 'renamed-gpt-4')
    await user.click(screen.getByRole('button', { name: '保存' }))

    await waitFor(() => expect(configApi.updateModelConfig).toHaveBeenCalledTimes(1))
    const savedConfig = vi.mocked(configApi.updateModelConfig).mock.calls[0][0] as {
      models: { name: string }[]
      model_task_config: Record<string, { model_list: string[] }>
    }
    expect(savedConfig.models[0].name).toBe('renamed-gpt-4')
    expect(savedConfig.model_task_config.replyer.model_list).toEqual(['renamed-gpt-4'])
    expect(savedConfig.model_task_config.embedding.model_list).toEqual(['old-embed-model'])
  })

  it('分时价格保存零价、跨午夜和缓存价，回填后可删除所有时段', async () => {
    const user = userEvent.setup()
    const periods = [
      {
        start_time: '23:00',
        end_time: '07:00',
        price_in: 0.5,
        price_out: 1,
        cache_price_in: 0.1,
      },
    ]
    const timedConfig = {
      ...baseConfig(),
      models: [{ ...baseConfig().models[0], price_in: 2, price_out: 4, price_periods: periods }],
    }
    useLoadedModelConfig(timedConfig)
    await renderModelPage()
    await openConfigurationTab(user)
    expect(screen.getAllByText('1 个价格时段')).toHaveLength(1)
    expect(within(getModelTable()).getByRole('columnheader', { name: /^价格/ })).toBeInTheDocument()
    await user.click(within(getModelTable()).getByRole('button', { name: '编辑模型 gpt-4' }))
    const dialog = await screen.findByRole('dialog', { name: '编辑模型' })
    expect(within(dialog).getByLabelText('时段 1 开始时间')).toHaveAttribute('type', 'time')
    expect(within(dialog).getByLabelText('时段 1 开始时间')).toHaveValue('23:00')
    expect(within(dialog).getByText('次日')).toBeInTheDocument()
    for (const label of ['输入价格', '输出价格', '缓存价格']) {
      fireEvent.change(within(dialog).getByLabelText(`时段 1 ${label}`), { target: { value: '0' } })
    }
    // 缓存价格输入恒显示，不再依赖「支持缓存」开关
    expect(within(dialog).getByLabelText('时段 1 缓存价格')).toHaveValue(0)
    await user.click(within(dialog).getByRole('button', { name: '保存' }))

    await waitFor(() => expect(configApi.updateModelConfig).toHaveBeenCalledTimes(1))
    const saved = vi.mocked(configApi.updateModelConfig).mock.calls[0][0] as { models: ModelInfo[] }
    expect(saved.models[0]).toMatchObject({
      price_in: 2,
      price_out: 4,
      price_periods: [
        { start_time: '23:00', end_time: '07:00', price_in: 0, price_out: 0, cache_price_in: 0 },
      ],
    })
    await waitFor(() =>
      expect(screen.queryByRole('dialog', { name: '编辑模型' })).not.toBeInTheDocument()
    )
    await user.click(within(getModelTable()).getByRole('button', { name: '编辑模型 gpt-4' }))
    const reopened = await screen.findByRole('dialog', { name: '编辑模型' })
    expect(within(reopened).getByLabelText('时段 1 输入价格')).toHaveValue(0)
    await user.click(within(reopened).getByRole('button', { name: '删除时段 1' }))
    await user.click(within(reopened).getByRole('button', { name: '保存' }))
    await waitFor(() => expect(configApi.updateModelConfig).toHaveBeenCalledTimes(2))
    expect(configApi.updateModelConfig).toHaveBeenLastCalledWith(
      expect.objectContaining({
        models: [expect.objectContaining({ price_periods: [] })],
      }),
      'catalog-1'
    )
    expect(screen.queryByText('1 个价格时段')).not.toBeInTheDocument()
  })

  it('新增分时时段显示准确错误，跨午夜相邻可保存且缺失缓存价默认零', async () => {
    const user = userEvent.setup()
    await renderModelPage()
    await openConfigurationTab(user)
    await user.click(within(getModelTable()).getByRole('button', { name: '编辑模型 gpt-4' }))
    const dialog = await screen.findByRole('dialog', { name: '编辑模型' })
    const change = (label: string, value: string) => {
      fireEvent.change(within(dialog).getByLabelText(label), { target: { value } })
    }
    const save = () => user.click(within(dialog).getByRole('button', { name: '保存' }))
    await user.click(within(dialog).getByRole('button', { name: '添加时段' }))
    await save()
    expect(within(dialog).getByRole('alert')).toHaveTextContent('时段 1 的开始时间必须为 HH:MM')
    change('时段 1 开始时间', '23:00')
    change('时段 1 结束时间', '23:00')
    await save()
    expect(within(dialog).getByRole('alert')).toHaveTextContent('开始时间与结束时间不能相同')
    change('时段 1 结束时间', '07:00')
    change('时段 1 输入价格', '')
    await save()
    expect(within(dialog).getByRole('alert')).toHaveTextContent(
      '时段 1 的输入价格必须为非负有限数值'
    )
    change('时段 1 输入价格', '-1')
    await save()
    expect(within(dialog).getByRole('alert')).toHaveTextContent(
      '时段 1 的输入价格必须为非负有限数值'
    )
    change('时段 1 输入价格', '0')
    await user.click(within(dialog).getByRole('button', { name: '添加时段' }))
    change('时段 2 开始时间', '06:00')
    change('时段 2 结束时间', '09:00')
    await save()
    expect(within(dialog).getByRole('alert')).toHaveTextContent('时段 1 与时段 2 重叠')
    expect(configApi.updateModelConfig).not.toHaveBeenCalled()
    change('时段 2 开始时间', '07:00')
    expect(within(dialog).queryByRole('alert')).not.toBeInTheDocument()
    await save()
    await waitFor(() => expect(configApi.updateModelConfig).toHaveBeenCalledTimes(1))
    expect(configApi.updateModelConfig).toHaveBeenCalledWith(
      expect.objectContaining({
        models: [
          expect.objectContaining({
            price_periods: [
              {
                start_time: '23:00',
                end_time: '07:00',
                price_in: 0,
                price_out: 0,
                cache_price_in: 0,
              },
              {
                start_time: '07:00',
                end_time: '09:00',
                price_in: 0,
                price_out: 0,
                cache_price_in: 0,
              },
            ],
          }),
        ],
      }),
      'catalog-1'
    )
  })

  it('取消分时价格编辑不会污染原配置，再次打开恢复已保存时段', async () => {
    const user = userEvent.setup()
    const periods = [
      { start_time: '23:00', end_time: '07:00', price_in: 1, price_out: 2, cache_price_in: 0.3 },
    ]
    const timedConfig = {
      ...baseConfig(),
      models: [{ ...baseConfig().models[0], price_periods: periods }],
    }
    useLoadedModelConfig(timedConfig)
    await renderModelPage()
    await openConfigurationTab(user)
    await user.click(within(getModelTable()).getByRole('button', { name: '编辑模型 gpt-4' }))
    const dialog = await screen.findByRole('dialog', { name: '编辑模型' })
    fireEvent.change(within(dialog).getByLabelText('时段 1 开始时间'), {
      target: { value: '22:00' },
    })
    fireEvent.change(within(dialog).getByLabelText('时段 1 缓存价格'), { target: { value: '9' } })
    expect(periods[0]).toMatchObject({ start_time: '23:00', cache_price_in: 0.3 })
    await user.click(within(dialog).getByRole('button', { name: '添加时段' }))
    await user.click(within(dialog).getByRole('button', { name: '删除时段 1' }))
    await user.click(within(dialog).getByRole('button', { name: '取消' }))
    await waitFor(() =>
      expect(screen.queryByRole('dialog', { name: '编辑模型' })).not.toBeInTheDocument()
    )
    await user.click(within(getModelTable()).getByRole('button', { name: '编辑模型 gpt-4' }))
    const reopened = await screen.findByRole('dialog', { name: '编辑模型' })
    expect(within(reopened).getByLabelText('时段 1 开始时间')).toHaveValue('23:00')
    expect(within(reopened).getByLabelText('时段 1 缓存价格')).toHaveValue(0.3)
    expect(within(reopened).queryByLabelText('时段 2 开始时间')).not.toBeInTheDocument()
    expect(configApi.updateModelConfig).not.toHaveBeenCalled()
  })

  it('可切换时段仅工作日开关并配置及校验排除日期', async () => {
    const user = userEvent.setup()
    await renderModelPage()
    await openConfigurationTab(user)
    await user.click(within(getModelTable()).getByRole('button', { name: '编辑模型 gpt-4' }))
    const dialog = await screen.findByRole('dialog', { name: '编辑模型' })

    await user.click(within(dialog).getByRole('button', { name: '添加时段' }))
    fireEvent.change(within(dialog).getByLabelText('时段 1 开始时间'), { target: { value: '09:00' } })
    fireEvent.change(within(dialog).getByLabelText('时段 1 结束时间'), { target: { value: '12:00' } })
    fireEvent.change(within(dialog).getByLabelText('时段 1 输入价格'), { target: { value: '2' } })
    fireEvent.change(within(dialog).getByLabelText('时段 1 输出价格'), { target: { value: '8' } })
    fireEvent.change(within(dialog).getByLabelText('时段 1 缓存价格'), { target: { value: '0.04' } })
    await user.click(within(dialog).getByRole('switch', { name: '时段 1 仅工作日' }))

    const excludedInput = within(dialog).getByLabelText('排除日期')
    fireEvent.change(excludedInput, { target: { value: '2026-02-30' } })
    await user.click(within(dialog).getByRole('button', { name: '保存' }))
    expect(within(dialog).getByRole('alert')).toHaveTextContent('排除日期 "2026-02-30" 无效')
    expect(configApi.updateModelConfig).not.toHaveBeenCalled()

    fireEvent.change(excludedInput, { target: { value: '2026-10-02, 2026-10-01' } })
    expect(within(dialog).queryByRole('alert')).not.toBeInTheDocument()
    await user.click(within(dialog).getByRole('button', { name: '保存' }))

    await waitFor(() => expect(configApi.updateModelConfig).toHaveBeenCalledTimes(1))
    expect(configApi.updateModelConfig).toHaveBeenCalledWith(
      expect.objectContaining({
        models: [
          expect.objectContaining({
            price_periods: [
              {
                start_time: '09:00',
                end_time: '12:00',
                price_in: 2,
                price_out: 8,
                cache_price_in: 0.04,
                weekdays_only: true,
              },
            ],
            price_excluded_dates: ['2026-10-01', '2026-10-02'],
          }),
        ],
      }),
      'catalog-1'
    )
  })

  it('选择左侧厂商后只显示该厂商的模型，选择全部后恢复', async () => {
    const user = userEvent.setup()
    useLoadedModelConfig(ollamaAndOpenAiConfig())

    await renderModelPage()
    await openConfigurationTab(user)
    expectTableHasModel('gpt-4')
    expectTableHasModel('local-model')

    await user.click(screen.getByRole('button', { name: '筛选厂商 ollama' }))
    expectTableNotHasModel('gpt-4')
    expectTableHasModel('local-model')
    expect(screen.getByRole('heading', { name: 'ollama' })).toBeInTheDocument()
    expect(screen.getByText('客户端类型：openai')).toBeInTheDocument()

    await user.click(
      within(
        document.querySelector<HTMLElement>('[data-config-field-path="api_providers"]')!
      ).getByRole('button', { name: '全部' })
    )
    expectTableHasModel('gpt-4')
  })

  it('删除被模型引用的提供商触发级联确认，确认后连带移除关联模型', async () => {
    const user = userEvent.setup()
    await renderModelPage()
    await user.click(screen.getByRole('tab', { name: /^模型库/ }))
    await user.click(screen.getByRole('button', { name: '筛选厂商 openai' }))

    // 删除 openai（被 gpt-4 引用）→ 单删确认框
    await user.click(await screen.findByRole('button', { name: '删除厂商 openai' }))
    expect(await screen.findByText('确认删除提供商')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '删除' }))

    // 触发级联确认框
    expect(await screen.findByText('删除提供商会同时移除关联模型')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '确认删除' }))

    // 级联删除一次写入提供商、模型和分工。
    await waitFor(() => expect(configApi.updateModelConfig).toHaveBeenCalled())
    const savedConfig = vi.mocked(configApi.updateModelConfig).mock.calls.at(-1)?.[0] as {
      models?: { name: string }[]
    }
    expect(savedConfig.models?.some((m) => m.name === 'gpt-4')).toBe(false)
  })

  it('按视口只挂载桌面表格或移动端卡片其中一套', async () => {
    const user = userEvent.setup()
    await renderModelPage()
    await openConfigurationTab(user)

    const tableSurface = document.querySelector('[data-model-config-table-surface="true"]')
    expect(tableSurface).toHaveClass('hidden', 'md:block')
    expectTableHasModel('gpt-4')
    expect(document.querySelector('div.space-y-2\\.5.md\\:hidden')).not.toBeInTheDocument()

    cleanup()
    window.matchMedia = matchMediaStub(() => false)
    await renderModelPage()
    await user.click(screen.getByRole('tab', { name: /^模型库/ }))
    const cardList = document.querySelector('div.space-y-2\\.5.md\\:hidden')
    expect(cardList).toHaveClass('md:hidden')
    expect(cardList).toHaveTextContent('gpt-4')
    expect(
      within(cardList as HTMLElement).getByRole('button', { name: '编辑模型 gpt-4' })
    ).toBeInTheDocument()
    expect(
      document.querySelector('[data-model-config-table-surface="true"]')
    ).not.toBeInTheDocument()
  })

  it('空厂商与空模型时展示侧栏全部入口和双视图空态', async () => {
    const user = userEvent.setup()
    const emptyConfig = {
      ...baseConfig(),
      models: [],
      api_providers: [],
      model_task_config: {
        replyer: { model_list: [] },
        embedding: { model_list: [] },
      },
    }
    useLoadedModelConfig(emptyConfig)
    vi.mocked(configApi.getModelConfigSchema).mockResolvedValue(schemaWithTasks().schema as never)

    await renderModelPage()
    expect(screen.getByText('以下任务未配置模型')).toBeInTheDocument()
    expect(screen.getByText(/replyer、embedding 还未分配模型/)).toBeInTheDocument()

    await openConfigurationTab(user)
    expect(
      within(
        document.querySelector<HTMLElement>('[data-config-field-path="api_providers"]')!
      ).getByRole('button', { name: '全部' })
    ).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /筛选厂商/ })).not.toBeInTheDocument()
    expect(screen.getAllByText('暂无模型配置')).toHaveLength(1)
    expect(screen.queryByRole('heading', { name: 'openai' })).not.toBeInTheDocument()
  })

  it('空厂商时禁用添加 LLM 模型入口，编辑缺失提供商的模型时校验必填项', async () => {
    const user = userEvent.setup()
    const incompleteConfig = {
      ...baseConfig(),
      models: [
        {
          model_type: 'llm',
          name: 'broken-model',
          model_identifier: 'broken-id',
          api_provider: '',
        },
      ],
      api_providers: [],
      model_task_config: { embedding: { model_list: [] } },
    }
    useLoadedModelConfig(incompleteConfig)

    await renderModelPage()
    await openConfigurationTab(user)
    await user.click(document.querySelector<HTMLButtonElement>('[data-tour="add-model-button"]')!)
    expect(screen.getByRole('menuitem', { name: '添加 LLM 模型' })).toHaveAttribute(
      'aria-disabled',
      'true'
    )
    await user.click(screen.getByRole('menuitem', { name: '其他模型' }))
    expect(await screen.findByRole('menuitem', { name: '嵌入模型' })).toHaveAttribute(
      'aria-disabled',
      'true'
    )
    expect(screen.getByRole('menuitem', { name: '语音识别模型' })).not.toHaveAttribute(
      'aria-disabled',
      'true'
    )
    await user.keyboard('{Escape}')

    await user.click(within(getModelTable()).getByRole('button', { name: '编辑模型 broken-model' }))
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByRole('heading', { name: '编辑模型' })).toBeInTheDocument()
    await user.clear(within(dialog).getByRole('textbox', { name: /^名称/ }))
    await user.clear(within(dialog).getByLabelText(/模型标识符/))
    await user.click(within(dialog).getByRole('button', { name: '保存' }))

    expect(within(dialog).getByText('请输入模型名称')).toBeInTheDocument()
    expect(within(dialog).getByText('请选择 API 提供商')).toBeInTheDocument()
    expect(within(dialog).getByText('请输入模型标识符')).toBeInTheDocument()
    expect(configApi.updateModelConfig).not.toHaveBeenCalled()
  })

  it('在指定厂商下添加模型时默认选择该厂商', async () => {
    const user = userEvent.setup()
    const configWithTwoProviders = {
      ...baseConfig(),
      api_providers: [
        ...baseConfig().api_providers,
        {
          name: 'custom-provider',
          base_url: 'https://example.com/v1',
          api_key: 'sk-custom',
          client_type: 'openai',
        },
      ],
    }
    useLoadedModelConfig(configWithTwoProviders)

    await renderModelPage()
    await openConfigurationTab(user)
    await user.click(screen.getByRole('button', { name: '筛选厂商 custom-provider' }))
    await openAddModel(user)

    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByRole('combobox', { name: /^提供商/ })).toHaveTextContent(
      'custom-provider'
    )
  })

  it('搜索无匹配时当前视口的列表显示未找到，并给出结果计数', async () => {
    const user = userEvent.setup()
    await renderModelPage()
    await openConfigurationTab(user)

    await user.type(screen.getByRole('textbox', { name: '搜索模型' }), 'zzzz-missing')
    expect(screen.getByText('找到 0 个')).toBeInTheDocument()
    expect(screen.getAllByText('未找到匹配的模型')).toHaveLength(1)
  })

  it('模型列表首屏只展示 20 条，接近底部时再加载下一批', async () => {
    const user = userEvent.setup()
    const pagedConfig = {
      ...baseConfig(),
      models: makeModels(25),
    }
    useLoadedModelConfig(pagedConfig)

    await renderModelPage()
    await openConfigurationTab(user)

    expectTableHasModel('model-00')
    expectTableHasModel('model-19')
    expectTableNotHasModel('model-20')

    const scroller = getModelListScroller()
    expect(scroller).not.toBeNull()
    setScrollMetrics(scroller!, { scrollHeight: 1000, scrollTop: 0, clientHeight: 200 })
    fireEvent.scroll(scroller!)
    expectTableNotHasModel('model-20')

    setScrollMetrics(scroller!, { scrollHeight: 400, scrollTop: 220, clientHeight: 200 })
    fireEvent.scroll(scroller!)
    await waitFor(() => expectTableHasModel('model-20'))
    expectTableHasModel('model-24')
  })

  it('搜索会重置无限滚动窗口并只展示匹配项', async () => {
    const user = userEvent.setup()
    const pagedConfig = {
      ...baseConfig(),
      models: makeModels(25),
    }
    useLoadedModelConfig(pagedConfig)

    await renderModelPage()
    await openConfigurationTab(user)

    const scroller = getModelListScroller()!
    setScrollMetrics(scroller, { scrollHeight: 400, scrollTop: 220, clientHeight: 200 })
    fireEvent.scroll(scroller)
    await waitFor(() => expectTableHasModel('model-24'))

    fireEvent.change(screen.getByRole('textbox', { name: '搜索模型' }), {
      target: { value: 'model-24' },
    })
    expect(screen.getByText('找到 1 个')).toBeInTheDocument()
    expectTableHasModel('model-24')
    expectTableNotHasModel('model-00')
    expectTableNotHasModel('model-19')
  })

  it('无效模型引用可一键清理', async () => {
    const user = userEvent.setup()
    const invalidConfig = {
      ...baseConfig(),
      _warnings: ['replyer 引用了不存在的模型: ghost-model'],
      model_task_config: {
        replyer: { model_list: ['ghost-model'] },
        embedding: { model_list: ['old-embed-model'] },
      },
    }
    useLoadedModelConfig(invalidConfig)

    await renderModelPage()
    expect(screen.getByText('模型配置需要修正')).toBeInTheDocument()
    expect(screen.getByText(/引用了不存在的模型: ghost-model/)).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: '一键清理' }))
    await waitFor(() =>
      expect(screen.queryByRole('button', { name: '一键清理' })).not.toBeInTheDocument()
    )
    expect(toastMock).toHaveBeenCalledWith(
      expect.objectContaining({ title: '清理完成', description: '已删除所有无效的模型引用' })
    )
    await waitFor(
      () => {
        expect(configApi.updateModelConfig).toHaveBeenCalledWith(
          {
            model_task_config: expect.objectContaining({ replyer: { model_list: [] } }),
            _task_revision: 'tasks-1',
          },
          'catalog-1'
        )
        expect(screen.queryByText('模型配置需要修正')).not.toBeInTheDocument()
      },
      { timeout: 4000 }
    )
  })

  it('关闭使用提示后写入本地标记且不再展示', async () => {
    const user = userEvent.setup()
    await renderModelPage()
    expect(screen.getByText('把模型安排到对应的工作')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: '关闭使用提示' }))
    expect(screen.queryByText('把模型安排到对应的工作')).not.toBeInTheDocument()
    expect(localStorage.getItem('maibot-model-task-guide-dismissed')).toBe('true')

    cleanup()
    render(<ModelConfigPage />)
    await screen.findByRole('tab', { name: /^模型库/ })
    expect(screen.queryByText('把模型安排到对应的工作')).not.toBeInTheDocument()
  })

  it('切换标签会改写地址栏，URL tab 参数会决定初始标签', async () => {
    const user = userEvent.setup()
    await renderModelPage()

    await user.click(screen.getByRole('tab', { name: /^模型库/ }))
    expect(window.location.pathname + window.location.search).toBe(
      '/config/model?tab=configuration'
    )

    await user.click(screen.getByRole('tab', { name: /^分工/ }))
    expect(window.location.pathname + window.location.search).toBe('/config/model')

    cleanup()
    window.history.replaceState(null, '', '/config/model?tab=configuration')
    routeState.searchStr = '?tab=configuration'
    render(<ModelConfigPage />)
    await screen.findByRole('tab', { name: /^模型库/ })
    await waitFor(() =>
      expect(screen.getByRole('tab', { name: /^模型库/ })).toHaveAttribute('data-state', 'active')
    )
    expect(screen.queryByRole('button', { name: '分工方案' })).not.toBeInTheDocument()
  })

  it('保存并管理分工方案：空态、时间格式化、切换与删除', async () => {
    const user = userEvent.setup()
    const versions = {
      ...baseVersions(),
      versions: [
        versionEntry({ id: 'v1', label: '夜间副本' }),
        versionEntry({
          id: 'v2',
          label: '无时间副本',
          created_at: 0,
          modified_at: 0,
          valid: false,
          error: '解析失败',
        }),
      ],
    }
    vi.mocked(configApi.getModelConfigVersions).mockResolvedValue(versions as never)

    await renderModelPage()
    await openVersionAction(user, '保存当前分工方案')
    const createDialog = await screen.findByRole('dialog', { name: '保存分工方案' })
    await user.type(within(createDialog).getByLabelText('方案名称'), '备份-A')
    await user.click(within(createDialog).getByRole('button', { name: '保存方案' }))
    await waitFor(() => expect(configApi.createModelConfigVersion).toHaveBeenCalledWith('备份-A'))
    expect(screen.queryByRole('dialog', { name: '保存分工方案' })).not.toBeInTheDocument()

    await openVersionAction(user, '管理分工方案')
    const manageDialog = await screen.findByRole('dialog', { name: '分工方案' })
    expect(within(manageDialog).getByText('夜间副本')).toBeInTheDocument()
    expect(within(manageDialog).getByText('无时间副本')).toBeInTheDocument()
    expect(within(manageDialog).getByText('-')).toBeInTheDocument()
    expect(within(manageDialog).getByText('无效')).toBeInTheDocument()
    expect(within(manageDialog).getByText('解析失败')).toBeInTheDocument()
    expect(
      new Date(1700000000 * 1000).toLocaleString('zh-CN', {
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit',
      })
    ).toEqual(expect.any(String))
    expect(
      within(manageDialog).getByText(
        new Date(1700000000 * 1000).toLocaleString('zh-CN', {
          month: '2-digit',
          day: '2-digit',
          hour: '2-digit',
          minute: '2-digit',
        })
      )
    ).toBeInTheDocument()

    const switchButtons = within(manageDialog).getAllByRole('button', { name: '切换' })
    expect(switchButtons.some((button) => (button as HTMLButtonElement).disabled)).toBe(true)
    await user.click(switchButtons.find((button) => !(button as HTMLButtonElement).disabled)!)
    await waitFor(() => expect(configApi.switchModelConfigVersion).toHaveBeenCalledWith('v1'))

    const reopened = await screen.findByRole('dialog', { name: '分工方案' })
    await user.click(within(reopened).getByRole('button', { name: '删除方案 夜间副本' }))
    expect(await screen.findByText('删除分工方案')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '删除' }))
    await waitFor(() => expect(configApi.deleteModelConfigVersion).toHaveBeenCalledWith('v1'))
  })

  it('管理方案在没有任何未启用副本时展示空态', async () => {
    const user = userEvent.setup()
    await renderModelPage()
    await openVersionAction(user, '管理分工方案')
    expect(await screen.findByText('暂无其他分工方案')).toBeInTheDocument()
  })

  it('搜索字段参数会切到对应标签并滚动定位', async () => {
    const scrollSpy = vi.spyOn(configSearchNavigation, 'scrollToConfigSearchField')
    routeState.searchStr = '?field=models&tab=configuration'
    window.history.replaceState(null, '', '/config/model?field=models&tab=configuration')

    await renderModelPage()
    await waitFor(() => expect(scrollSpy).toHaveBeenCalledWith('models'))
    expect(screen.getByRole('tab', { name: /^模型库/ })).toHaveAttribute('data-state', 'active')
    scrollSpy.mockRestore()
  })

  it('任务搜索直接打开对应抽屉，其他任务仍可从面板编辑', async () => {
    const user = userEvent.setup()
    vi.mocked(configApi.getModelConfigSchema).mockResolvedValue(schemaWithTasks().schema as never)
    routeState.searchStr = '?field=model_task_config.vlm.model_list'
    window.history.replaceState(null, '', '/config/model?field=model_task_config.vlm.model_list')

    await renderModelPage()
    await waitFor(() =>
      expect(screen.getByRole('tab', { name: /^分工/, hidden: true })).toHaveAttribute(
        'data-state',
        'active'
      )
    )
    const visualEditor = await screen.findByRole('dialog', { name: /识图/ })
    expect(within(visualEditor).getByLabelText('温度')).toBeInTheDocument()
    expect(visualEditor.querySelector('[data-tour="task-model-select"]')).not.toBeNull()
    await user.keyboard('{Escape}')
    const voiceEditor = await openTaskEditor(user, 'voice', '语音')
    expect(within(voiceEditor).queryByLabelText('最大 Token')).not.toBeInTheDocument()
    expect(within(voiceEditor).getByLabelText('超时')).toBeInTheDocument()
  })

  it('宽屏类型筛选会清空隐藏模型的勾选', async () => {
    const user = userEvent.setup()
    await renderModelPage()
    await openConfigurationTab(user)
    await user.click(within(getModelTable()).getAllByRole('checkbox')[0])
    expect(await screen.findByRole('button', { name: /批量删除 \(1\)/ })).toBeInTheDocument()
    const filters = within(screen.getByRole('group', { name: '筛选模型' }))
    await user.click(filters.getByRole('button', { name: '嵌入' }))
    expect(screen.queryByRole('button', { name: /批量删除 \(1\)/ })).not.toBeInTheDocument()
    await user.click(filters.getByRole('button', { name: '全部' }))
    expect(within(getModelTable()).getAllByRole('checkbox')[0]).not.toBeChecked()
  })

  it('全选后可批量删除当前页模型', async () => {
    const user = userEvent.setup()
    await renderModelPage()
    await openConfigurationTab(user)

    const selectAll = within(getModelTable()).getAllByRole('checkbox')[0]
    await user.click(selectAll)
    const batchButton = await screen.findByRole('button', { name: /批量删除 \(1\)/ })
    await user.click(batchButton)
    expect(await screen.findByText('确认批量删除')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '批量删除' }))
    await waitFor(() =>
      expect(within(getModelTable()).queryByText('gpt-4')).not.toBeInTheDocument()
    )
    expect(screen.getAllByText('暂无模型配置')).toHaveLength(1)
  })

  it('确认删除单个模型后从列表移除', async () => {
    const user = userEvent.setup()
    await renderModelPage()
    await openConfigurationTab(user)

    await user.click(within(getModelTable()).getByRole('button', { name: '删除模型 gpt-4' }))
    expect(await screen.findByText('确认删除')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '删除' }))
    await waitFor(() =>
      expect(within(getModelTable()).queryByText('gpt-4')).not.toBeInTheDocument()
    )
  })

  it('schema 加载失败时功能分配不渲染任务卡片', async () => {
    const user = userEvent.setup()
    vi.mocked(configApi.getModelConfigSchema).mockRejectedValue(new Error('schema 不可用'))
    vi.mocked(configApi.getModelConfigVersions).mockRejectedValue(new Error('副本服务挂了'))

    await renderModelPage()
    await user.click(screen.getByRole('tab', { name: /^分工/ }))

    expect(screen.getByRole('tab', { name: /^分工/ })).toHaveAttribute('data-state', 'active')
    expect(screen.queryByText('模型类别')).not.toBeInTheDocument()
    expect(document.querySelector('[data-task-board]')).toBeNull()

    expect(screen.getByRole('button', { name: '分工方案' })).toHaveTextContent('默认配置')
  })

  it('空 embedding 首次分配不弹警告，Esc 关闭警告会放弃变更', async () => {
    const user = userEvent.setup()
    const emptyEmbeddingConfig = {
      ...withEmbeddingModels(),
      model_task_config: {
        replyer: { model_list: ['gpt-4'] },
        embedding: { model_list: [] },
      },
    }
    useLoadedModelConfig(emptyEmbeddingConfig)
    vi.mocked(configApi.getModelConfigSchema).mockResolvedValue(schemaWithTasks().schema as never)

    await renderModelPage()
    await user.click(screen.getByRole('tab', { name: /^分工/ }))
    const editor = await openTaskEditor(user, 'embedding', '文本嵌入')
    const modelOrder = within(editor).getByRole('list', { name: '文本嵌入的模型顺序' })
    expect(modelOrder).toBeEmptyDOMElement()
    await selectTaskModel(user, editor, 'new-embed-model')

    expect(screen.queryByText('更换嵌入模型警告')).not.toBeInTheDocument()
    expect(modelOrder).toHaveTextContent('new-embed-model')

    await selectTaskModel(user, editor, 'another-embed-model')
    expect(await screen.findByText('更换嵌入模型警告')).toBeInTheDocument()
    await user.keyboard('{Escape}')
    await waitFor(() => expect(screen.queryByText('更换嵌入模型警告')).not.toBeInTheDocument())
    expect(modelOrder).toHaveTextContent('new-embed-model')
  })

  it('通过顶部选择器切换草稿，失败时保留当前列表', async () => {
    const user = userEvent.setup()
    vi.mocked(configApi.getModelConfigVersions).mockResolvedValue(extraVersions() as never)
    vi.mocked(configApi.switchModelConfigVersion).mockRejectedValue(new Error('副本损坏'))

    await renderModelPage()
    await user.click(screen.getByRole('button', { name: '分工方案' }))
    expect(screen.getByRole('menuitemradio', { name: /损坏副本/ })).toHaveAttribute('data-disabled')
    await user.click(screen.getByRole('menuitemradio', { name: /夜间副本/ }))

    await waitFor(() => expect(configApi.switchModelConfigVersion).toHaveBeenCalledWith('v1'))
    expect(toastMock).toHaveBeenCalledWith(
      expect.objectContaining({
        title: '切换分工方案失败',
        description: '副本损坏',
        variant: 'destructive',
      })
    )
    await openConfigurationTab(user)
    expectTableHasModel('gpt-4')
  })

  it('tab=models / tab=providers / 厂商搜索字段都会落到模型设置', async () => {
    window.history.replaceState(null, '', '/config/model?tab=models')
    routeState.searchStr = '?tab=models'
    const { unmount: unmountModels } = render(<ModelConfigPage />)
    await screen.findByRole('tab', { name: /^模型库/ })
    await waitFor(() =>
      expect(screen.getByRole('tab', { name: /^模型库/ })).toHaveAttribute('data-state', 'active')
    )
    unmountModels()

    window.history.replaceState(null, '', '/config/model?tab=providers')
    routeState.searchStr = '?tab=providers'
    const { unmount: unmountProviders } = render(<ModelConfigPage />)
    await screen.findByRole('tab', { name: /^模型库/ })
    await waitFor(() =>
      expect(screen.getByRole('tab', { name: /^模型库/ })).toHaveAttribute('data-state', 'active')
    )
    unmountProviders()

    const scrollSpy = vi.spyOn(configSearchNavigation, 'scrollToConfigSearchField')
    window.history.replaceState(null, '', '/config/model?field=api_providers')
    routeState.searchStr = '?field=api_providers'
    render(<ModelConfigPage />)
    await waitFor(() => expect(scrollSpy).toHaveBeenCalledWith('api_providers'))
    expect(screen.getByRole('tab', { name: /^模型库/ })).toHaveAttribute('data-state', 'active')
    scrollSpy.mockRestore()
  })

  it('测试模型后可通过 toast 打开详情并关闭，失败详情展示错误与空返回', async () => {
    const user = userEvent.setup()
    vi.mocked(configApi.testModelCapability).mockResolvedValueOnce({
      success: true,
      model_name: 'gpt-4',
      visual_tested: true,
      tool_call_ok: true,
      response: 'hello',
      reasoning: 'chain',
      tool_calls: [{ name: 'ping' }],
      latency_ms: 2100,
      error: null,
      prompt_tokens: 3,
      completion_tokens: 5,
      total_tokens: 8,
    } as never)

    await renderModelPage()
    await openConfigurationTab(user)
    await user.click(within(getModelTable()).getByRole('button', { name: '测试模型 gpt-4' }))
    await waitFor(() => expect(toastMock).toHaveBeenCalled())
    act(() => clickLatestToastAction())

    const successDialog = await screen.findByRole('dialog', { name: '模型测试详情' })
    expect(within(successDialog).getByText('通过')).toBeInTheDocument()
    expect(within(successDialog).getByText('2.10s')).toBeInTheDocument()
    expect(within(successDialog).getByText('已返回测试工具调用')).toBeInTheDocument()
    expect(within(successDialog).getByText('已附加测试图片')).toBeInTheDocument()
    expect(within(successDialog).getByText('推理内容')).toBeInTheDocument()
    expect(within(successDialog).getByText('chain')).toBeInTheDocument()
    clickDialogAction(successDialog, '关闭')
    await waitFor(() =>
      expect(screen.queryByRole('dialog', { name: '模型测试详情' })).not.toBeInTheDocument()
    )

    vi.mocked(configApi.testModelCapability).mockResolvedValueOnce({
      success: false,
      model_name: 'gpt-4',
      visual_tested: false,
      tool_call_ok: false,
      response: '',
      reasoning: '',
      tool_calls: [],
      latency_ms: null,
      error: '上游 500',
      prompt_tokens: 0,
      completion_tokens: 0,
      total_tokens: 0,
    } as never)
    await user.click(within(getModelTable()).getByRole('button', { name: '测试模型 gpt-4' }))
    await waitFor(() =>
      expect(toastMock).toHaveBeenCalledWith(expect.objectContaining({ title: '工具调用未通过' }))
    )
    act(() => clickLatestToastAction())
    const failedDialog = await screen.findByRole('dialog', { name: '模型测试详情' })
    expect(within(failedDialog).getByText('未通过')).toBeInTheDocument()
    expect(within(failedDialog).getByText('-')).toBeInTheDocument()
    expect(within(failedDialog).getByText('未返回测试工具调用')).toBeInTheDocument()
    expect(within(failedDialog).getByText('未附加图片')).toBeInTheDocument()
    expect(within(failedDialog).getByText('完整错误信息')).toBeInTheDocument()
    expect(within(failedDialog).getByText('上游 500')).toBeInTheDocument()
    expect(within(failedDialog).getByText('（无文本返回）')).toBeInTheDocument()
  })

  it('无关联模型的厂商删除不走级联，取消删除则保持原样', async () => {
    const user = userEvent.setup()
    const configWithSpare = {
      ...baseConfig(),
      api_providers: [
        ...baseConfig().api_providers,
        {
          name: 'spare',
          base_url: 'https://spare.example/v1',
          api_key: 'sk-spare',
          client_type: 'openai',
        },
      ],
    }
    useLoadedModelConfig(configWithSpare)

    await renderModelPage()
    await openConfigurationTab(user)
    await user.click(screen.getByRole('button', { name: '筛选厂商 spare' }))
    await user.click(screen.getByRole('button', { name: '删除厂商 spare' }))
    expect(await screen.findByText('确认删除提供商')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '取消' }))
    expect(screen.queryByText('确认删除提供商')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: '筛选厂商 spare' })).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: '删除厂商 spare' }))
    await user.click(screen.getByRole('button', { name: '删除' }))
    await waitFor(() =>
      expect(toastMock).toHaveBeenCalledWith(expect.objectContaining({ title: '删除成功' }))
    )
    await waitFor(() =>
      expect(screen.queryByRole('button', { name: '筛选厂商 spare' })).not.toBeInTheDocument()
    )
    expect(screen.queryByText('删除提供商会同时移除关联模型')).not.toBeInTheDocument()
  })

  it('级联删除超过 8 个关联模型时展示剩余计数，取消后模型仍在', async () => {
    const user = userEvent.setup()
    const manyModelsConfig = {
      ...baseConfig(),
      models: makeModels(9),
    }
    useLoadedModelConfig(manyModelsConfig)

    await renderModelPage()
    await openConfigurationTab(user)
    await user.click(screen.getByRole('button', { name: '筛选厂商 openai' }))
    await user.click(screen.getByRole('button', { name: '删除厂商 openai' }))
    await user.click(await screen.findByRole('button', { name: '删除' }))

    expect(await screen.findByText('删除提供商会同时移除关联模型')).toBeInTheDocument()
    expect(screen.getByText('还有 1 个模型...')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '取消' }))
    await waitFor(() =>
      expect(screen.queryByText('删除提供商会同时移除关联模型')).not.toBeInTheDocument()
    )
    expectTableHasModel('model-00')
  })

  it('创建与管理方案对话框可取消，创建失败仍关闭弹窗', async () => {
    const user = userEvent.setup()
    vi.mocked(configApi.getModelConfigVersions).mockResolvedValue(extraVersions() as never)
    vi.mocked(configApi.createModelConfigVersion).mockRejectedValue(new Error('磁盘满'))

    await renderModelPage()
    await openVersionAction(user, '保存当前分工方案')
    const createDialog = await screen.findByRole('dialog', { name: '保存分工方案' })
    await user.click(within(createDialog).getByRole('button', { name: '取消' }))
    expect(screen.queryByRole('dialog', { name: '保存分工方案' })).not.toBeInTheDocument()

    await openVersionAction(user, '保存当前分工方案')
    const retryCreate = await screen.findByRole('dialog', { name: '保存分工方案' })
    await user.type(within(retryCreate).getByLabelText('方案名称'), '失败副本')
    await user.click(within(retryCreate).getByRole('button', { name: '保存方案' }))
    await waitFor(() =>
      expect(toastMock).toHaveBeenCalledWith(
        expect.objectContaining({ title: '创建分工方案失败', description: '磁盘满' })
      )
    )
    await waitFor(() =>
      expect(screen.queryByRole('dialog', { name: '保存分工方案' })).not.toBeInTheDocument()
    )

    await openVersionAction(user, '管理分工方案')
    const manageDialog = await screen.findByRole('dialog', { name: '分工方案' })
    await user.click(within(manageDialog).getByRole('button', { name: '删除方案 夜间副本' }))
    expect(await screen.findByText('删除分工方案')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '取消' }))
    await waitFor(() => expect(screen.queryByText('删除分工方案')).not.toBeInTheDocument())
    clickDialogAction(manageDialog, '关闭')
    await waitFor(() =>
      expect(screen.queryByRole('dialog', { name: '分工方案' })).not.toBeInTheDocument()
    )
  })

  it('切换副本过程中管理弹窗展示切换中', async () => {
    const user = userEvent.setup()
    const switchJob = deferred<never>()
    vi.mocked(configApi.getModelConfigVersions).mockResolvedValue(extraVersions() as never)
    vi.mocked(configApi.switchModelConfigVersion).mockImplementation(
      () => switchJob.promise as never
    )

    await renderModelPage()
    await openVersionAction(user, '管理分工方案')
    const manageDialog = await screen.findByRole('dialog', { name: '分工方案' })
    const switchButtons = within(manageDialog).getAllByRole('button', { name: '切换' })
    await user.click(switchButtons.find((button) => !(button as HTMLButtonElement).disabled)!)
    expect(await screen.findByText('切换中...')).toBeInTheDocument()
    switchJob.resolve(extraVersions().active_version as never)
    await waitFor(() =>
      expect(toastMock).toHaveBeenCalledWith(expect.objectContaining({ title: '分工方案已切换' }))
    )
  })

  it('DeepSeek Chat 模板写入 thinking 参数，Flash 支持原生联网搜索', async () => {
    const user = userEvent.setup()
    const deepSeekChatConfig = {
      ...baseConfig(),
      models: [],
      api_providers: [
        {
          name: 'deepseek-chat',
          base_url: 'https://api.deepseek.com',
          api_key: 'sk-deepseek',
          client_type: 'openai',
        },
      ],
    }
    useLoadedModelConfig(deepSeekChatConfig)

    await renderModelPage()
    await user.click(screen.getByRole('tab', { name: /^模型库/ }))
    await openAddModel(user)

    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText('写入 thinking.type')).toBeInTheDocument()
    const webSearchSwitch = within(dialog).getByRole('switch', { name: '启用联网搜索' })
    expect(webSearchSwitch).toBeDisabled()
    fireEvent.change(within(dialog).getByLabelText(/模型标识符/), {
      target: { value: 'deepseek-flash' },
    })
    await user.click(webSearchSwitch)
    expect(webSearchSwitch).toBeChecked()
    expect(within(dialog).getByText(/服务端搜索（deepseek_web_search）/)).toBeInTheDocument()

    await user.click(within(dialog).getByRole('combobox', { name: '思考力度' }))
    await user.click(screen.getByRole('option', { name: '低' }))
    expect(within(dialog).getByRole('combobox', { name: '思考力度' })).toHaveTextContent('低')
    await user.click(within(dialog).getByRole('switch', { name: '启用思考' }))
    expect(within(dialog).getByRole('combobox', { name: '思考力度' })).toBeDisabled()
  })

  it('编辑模型可改价格、视觉、缓存、温度、Token、额外参数，并拦截嵌套弹窗关闭', async () => {
    const user = userEvent.setup()
    const richConfig = {
      ...baseConfig(),
      models: [
        {
          name: 'gpt-4',
          model_type: 'llm',
          model_identifier: 'gpt-4',
          api_provider: 'openai',
          visual: true,
          cache_price_in: 0.4,
          force_stream_mode: false,
          temperature: 1.2,
          send_temperature: true,
          max_tokens: 2048,
          extra_params: { a: 1, b: 2, c: 3, d: 4 },
          price_in: 1,
          price_out: 2,
        },
      ],
    }
    useLoadedModelConfig(richConfig)

    await renderModelPage()
    await openConfigurationTab(user)
    await user.click(within(getModelTable()).getByRole('button', { name: '编辑模型 gpt-4' }))

    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByRole('heading', { name: '编辑模型' })).toBeInTheDocument()
    expect(within(dialog).getByText(/温度 > 1 会产生更随机/)).toBeInTheDocument()

    await user.click(within(dialog).getByRole('switch', { name: '视觉' }))
    fireEvent.change(within(dialog).getByLabelText('输入'), { target: { value: '' } })
    fireEvent.change(within(dialog).getByLabelText('输出'), { target: { value: '3.5' } })
    fireEvent.change(within(dialog).getByLabelText('缓存命中'), { target: { value: '' } })

    const temperatureInput = within(dialog).getByDisplayValue('1.2')
    fireEvent.change(temperatureInput, { target: { value: '0.55' } })
    expect((temperatureInput as HTMLInputElement).value).toBe('0.55')
    fireEvent.blur(temperatureInput, { target: { value: '-1' } })
    fireEvent.blur(temperatureInput, { target: { value: '9' } })
    fireEvent.blur(temperatureInput, { target: { value: '1.1' } })

    const slider = within(dialog).getByRole('slider')
    fireEvent.keyDown(slider, { key: 'ArrowRight' })

    fireEvent.change(within(dialog).getByDisplayValue('2048'), { target: { value: '4096' } })
    await user.click(within(dialog).getByRole('switch', { name: '自定义最大 Token' }))
    await user.click(within(dialog).getByRole('switch', { name: '自定义最大 Token' }))
    expect(within(dialog).getByDisplayValue('2048')).toBeInTheDocument()

    await user.click(within(dialog).getByRole('switch', { name: '高级设置' }))
    await user.click(within(dialog).getByRole('switch', { name: '强制流式输出模式' }))
    // 缓存价格输入恒显示，不再依赖「支持缓存」开关；上方已将其清空
    expect(within(dialog).queryByRole('switch', { name: '支持缓存' })).not.toBeInTheDocument()
    expect(within(dialog).getByLabelText('缓存命中')).toHaveValue(null)

    await user.click(within(dialog).getByRole('button', { name: '已配置 4 个参数' }))
    const extraDialog = await screen.findByRole('dialog', { name: '编辑额外参数' })
    fireEvent.click(within(dialog).getByRole('button', { name: '关闭', hidden: true }))
    expect(
      within(dialog).getByRole('heading', { name: '编辑模型', hidden: true })
    ).toBeInTheDocument()
    await user.click(within(extraDialog).getByRole('button', { name: '取消' }))
    expect(within(dialog).getByRole('heading', { name: '编辑模型' })).toBeInTheDocument()

    await user.click(within(dialog).getByRole('button', { name: '取消' }))
    await waitFor(() =>
      expect(screen.queryByRole('heading', { name: '编辑模型' })).not.toBeInTheDocument()
    )
  })

  it('自动获取模型列表可选中项，刷新失败后提示手动填写', async () => {
    const user = userEvent.setup()
    vi.mocked(configApi.fetchProviderModels).mockResolvedValue([
      { id: 'gpt-4', name: 'gpt-4' },
      { id: 'gpt-4o', name: 'GPT-4 Omni' },
    ] as never)

    await renderModelPage()
    await openConfigurationTab(user)
    await user.click(within(getModelTable()).getByRole('button', { name: '编辑模型 gpt-4' }))
    const dialog = await screen.findByRole('dialog')
    const identifierCombobox = getModelIdentifierCombobox(dialog)
    await waitFor(() => expect(identifierCombobox).not.toBeDisabled())
    await user.click(identifierCombobox)
    expect(await screen.findByRole('option', { name: /GPT-4 Omni/ })).toBeInTheDocument()
    await user.click(screen.getByRole('option', { name: 'gpt-4' }))
    expect(within(dialog).getByLabelText(/模型标识符/)).toHaveValue('gpt-4')
    await user.click(getModelIdentifierCombobox(dialog))
    await user.click(screen.getByRole('option', { name: /GPT-4 Omni/ }))
    expect(within(dialog).getByLabelText(/模型标识符/)).toHaveValue('gpt-4o')

    vi.mocked(configApi.fetchProviderModels).mockRejectedValueOnce(new Error('timeout'))
    await user.click(getModelIdentifierCombobox(dialog))
    await user.click(screen.getByRole('button', { name: '刷新列表' }))
    expect(await screen.findByText(/请求超时，请检查网络连接后重试/)).toBeInTheDocument()
    expect(screen.getByText(/可直接手动输入/)).toBeInTheDocument()
    fireEvent.change(within(dialog).getByLabelText(/模型标识符/), {
      target: { value: 'manual-model' },
    })
    expect(within(dialog).getByLabelText(/模型标识符/)).toHaveValue('manual-model')
  })

  it('提供商配置不完整时提示手动填写模型标识符', async () => {
    const user = userEvent.setup()
    const incompleteProviderConfig = {
      ...baseConfig(),
      api_providers: [
        {
          name: 'openai',
          base_url: '',
          api_key: 'sk-x',
          client_type: 'openai',
        },
      ],
    }
    vi.mocked(configApi.getModelConfigCached).mockImplementation(
      async () => incompleteProviderConfig as never
    )
    vi.mocked(configApi.getModelConfig).mockImplementation(
      async () => incompleteProviderConfig as never
    )

    await renderModelPage()
    await openConfigurationTab(user)
    await user.click(within(getModelTable()).getByRole('button', { name: '编辑模型 gpt-4' }))
    const keyDialog = await screen.findByRole('dialog')
    const identifier = within(keyDialog).getByLabelText(/模型标识符/)
    expect(identifier).toBeEnabled()
    fireEvent.change(identifier, { target: { value: 'manual-model' } })
    expect(identifier).toHaveValue('manual-model')
    expect(configApi.fetchProviderModels).not.toHaveBeenCalled()
  })

  it('添加模型时切换厂商会清空列表，重复名称会校验失败', async () => {
    const user = userEvent.setup()
    useLoadedModelConfig(ollamaAndOpenAiConfig())

    await renderModelPage()
    await openConfigurationTab(user)
    await openAddModel(user)
    const dialog = await screen.findByRole('dialog')
    await user.type(within(dialog).getByRole('textbox', { name: /^名称/ }), 'gpt-4')
    await user.type(within(dialog).getByLabelText(/模型标识符/), 'dup')
    await user.click(within(dialog).getByRole('button', { name: '保存' }))
    expect(within(dialog).getByText('模型名称已存在，请使用其他名称')).toBeInTheDocument()

    await user.clear(within(dialog).getByRole('textbox', { name: /^名称/ }))
    await user.type(within(dialog).getByRole('textbox', { name: /^名称/ }), 'fresh-model')
    expect(within(dialog).queryByText('模型名称已存在，请使用其他名称')).not.toBeInTheDocument()

    await user.click(within(dialog).getByRole('combobox', { name: /^提供商/ }))
    await user.click(screen.getByRole('option', { name: 'ollama' }))
    expect(within(dialog).getByRole('combobox', { name: /^提供商/ })).toHaveTextContent('ollama')
  })

  it('分工面板可展开进阶任务，空模型列表显示安排入口', async () => {
    const user = userEvent.setup()
    const emptyModelsConfig = {
      ...baseConfig(),
      models: [],
      model_task_config: {
        replyer: { model_list: [] },
        embedding: { model_list: [] },
        vlm: { model_list: [] },
        voice: { model_list: [] },
      },
    }
    useLoadedModelConfig(emptyModelsConfig)
    vi.mocked(configApi.getModelConfigSchema).mockResolvedValue(schemaWithTasks().schema as never)

    await renderModelPage()
    expect(screen.getByText('以下任务未配置模型')).toBeInTheDocument()
    await user.click(screen.getByRole('tab', { name: /^分工/ }))
    expect(screen.getAllByRole('button', { name: /安排模型/ })).toHaveLength(2)
    expect(screen.getByRole('button', { name: /MORE/ })).toHaveAttribute('aria-expanded', 'false')
    const editor = await openTaskEditor(user, 'voice', '语音')
    expect(within(editor).queryByLabelText('最大 Token')).not.toBeInTheDocument()
    await user.keyboard('{Escape}')
    await user.click(screen.getByRole('button', { name: /MORE/ }))
    expect(screen.queryByText('语音')).not.toBeInTheDocument()
  })

  it('取消删除单个模型与批量删除都不会改动列表', async () => {
    const user = userEvent.setup()
    await renderModelPage()
    await openConfigurationTab(user)

    await user.click(within(getModelTable()).getByRole('button', { name: '删除模型 gpt-4' }))
    expect(await screen.findByText('确认删除')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '取消' }))
    expectTableHasModel('gpt-4')

    await user.click(within(getModelTable()).getAllByRole('checkbox')[0])
    await user.click(await screen.findByRole('button', { name: /批量删除 \(1\)/ }))
    expect(await screen.findByText('确认批量删除')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '取消' }))
    expectTableHasModel('gpt-4')
  })

  it('大屏下按页面剩余高度约束模型布局，并响应 resize / visualViewport', async () => {
    const restoreMatchMedia = stubMatchMedia(true)
    const visualViewportListeners: Array<() => void> = []
    const originalVisualViewport = window.visualViewport
    Object.defineProperty(window, 'visualViewport', {
      configurable: true,
      value: {
        addEventListener: (_type: string, listener: () => void) => {
          visualViewportListeners.push(listener)
        },
        removeEventListener: (_type: string, listener: () => void) => {
          const index = visualViewportListeners.indexOf(listener)
          if (index >= 0) visualViewportListeners.splice(index, 1)
        },
      },
    })
    const originalGetRect = HTMLElement.prototype.getBoundingClientRect
    HTMLElement.prototype.getBoundingClientRect = function getBoundingClientRect() {
      if (this.getAttribute('data-model-config-page') === 'true') {
        return new DOMRect(0, 0, 1200, 900)
      }
      if (this.getAttribute('data-model-config-layout') === 'true') {
        return new DOMRect(0, 180, 1200, 0)
      }
      return originalGetRect.call(this)
    }

    try {
      const user = userEvent.setup()
      await renderModelPage()
      await openConfigurationTab(user)
      const layout = document.querySelector<HTMLElement>('[data-model-config-layout="true"]')
      expect(layout).not.toBeNull()
      await waitFor(() => expect(layout).toHaveStyle({ height: '720px' }))
      fireEvent(window, new Event('resize'))
      visualViewportListeners.forEach((listener) => listener())
      expect(layout).toHaveStyle({ height: '720px' })
    } finally {
      HTMLElement.prototype.getBoundingClientRect = originalGetRect
      restoreMatchMedia()
      Object.defineProperty(window, 'visualViewport', {
        configurable: true,
        value: originalVisualViewport,
      })
    }
  })

  it('点击新手引导入口会启动引导', async () => {
    const user = userEvent.setup()
    await renderModelPage()
    await user.click(screen.getByRole('button', { name: '跟着引导走一遍' }))
    expect(tourState.startTour).toHaveBeenCalled()
  })
})
