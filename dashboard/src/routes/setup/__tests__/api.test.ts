// @vitest-environment node
import i18n from '@/i18n'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiError, authApi, backendApi } from '@/lib/http'

import {
  completeSetup,
  loadApiProviderSetupConfig,
  loadSetupBotConfig,
  loadModelSetupConfig,
  loadSetupStatus,
  saveBotBasicConfig,
  saveModelSetupConfig,
  savePersonalityConfig,
  updateAccessToken,
} from '../api'

vi.mock('@/lib/http', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/http')>()
  return {
    ...actual,
    authApi: {
      request: vi.fn(),
      get: vi.fn(),
      post: vi.fn(),
      put: vi.fn(),
      patch: vi.fn(),
      delete: vi.fn(),
    },
    backendApi: {
      request: vi.fn(),
      get: vi.fn(),
      post: vi.fn(),
      put: vi.fn(),
      patch: vi.fn(),
      delete: vi.fn(),
    },
  }
})

const authGetMock = vi.mocked(authApi.get)
const authPostMock = vi.mocked(authApi.post)
const getMock = vi.mocked(backendApi.get)
const postMock = vi.mocked(backendApi.post)

beforeEach(() => {
  authGetMock.mockReset()
  authPostMock.mockReset()
  getMock.mockReset()
  postMock.mockReset()
})

describe('loadSetupStatus', () => {
  it('通过认证实例读取设置状态（401 不跳转登录页）', async () => {
    const status = {
      is_first_setup: true,
      token_source: 'default',
      requires_custom_token: true,
    }
    authGetMock.mockResolvedValue(status)

    await expect(loadSetupStatus()).resolves.toBe(status)
    expect(authGetMock).toHaveBeenCalledWith('/api/webui/setup/status', {
      errorMessage: i18n.t('setupPage.errors.loadStatus'),
    })
  })

  it('后端失败时向上抛出 ApiError', async () => {
    authGetMock.mockRejectedValue(
      new ApiError(i18n.t('setupPage.errors.loadStatus'), { status: 503 })
    )

    await expect(loadSetupStatus()).rejects.toMatchObject({ status: 503 })
  })
})

describe('loadSetupBotConfig', () => {
  it('从一次读取中提取昵称和开关，保留空昵称和关闭状态', async () => {
    getMock.mockResolvedValue({
      success: true,
      config: {
        bot: { nickname: '', qq_account: '12345', platforms: ['telegram:88'] },
        chat: { reply_timing: { inevitable_at_reply: false } },
        desktop_pet: { enabled: false },
      },
    })

    await expect(loadSetupBotConfig()).resolves.toEqual({
      nickname: '',
      inevitable_at_reply: false,
      desktop_pet_enabled: false,
    })
    expect(getMock).toHaveBeenCalledTimes(1)
  })

  it('配置缺失或请求失败时向上抛出', async () => {
    getMock.mockResolvedValue({ success: true, config: {} })
    await expect(loadSetupBotConfig()).rejects.toThrow(i18n.t('setupPage.errors.loadBot'))

    getMock.mockRejectedValue(new ApiError(i18n.t('setupPage.errors.loadBot'), { status: 500 }))
    await expect(loadSetupBotConfig()).rejects.toMatchObject({ status: 500 })
  })
})

describe('loadApiProviderSetupConfig', () => {
  it('始终返回默认预设服务商配置', async () => {
    await expect(loadApiProviderSetupConfig()).resolves.toEqual({
      provider_name: 'DeepSeek',
      base_url: 'https://api.deepseek.com',
      api_key: '',
    })
    expect(getMock).not.toHaveBeenCalled()
  })
})

function mockModelConfig(config: Record<string, unknown> = {}) {
  getMock.mockResolvedValue({
    success: true,
    config: {
      _shared_catalog: { revision: 'catalog' },
      _task_revision: 'tasks',
      models: [],
      api_providers: [],
      ...config,
    },
  })
  postMock.mockResolvedValue({
    success: true,
    catalog_revision: 'new-catalog',
    task_revision: 'new-tasks',
  })
}

describe('loadModelSetupConfig', () => {
  it('读取 planner/replyer 模型的标识符、视觉与思考开关', async () => {
    mockModelConfig({
      models: [
        {
          model_identifier: 'deepseek-v4',
          name: 'planner-model',
          api_provider: 'DeepSeek',
          visual: true,
          extra_params: { thinking: { type: 'enabled' } },
        },
        {
          model_identifier: 'glm-5',
          name: 'replyer-model',
          api_provider: 'Zhipu',
          visual: false,
          extra_params: { enable_thinking: 'true' },
        },
      ],
      model_task_config: {
        planner: { model_list: ['planner-model'] },
        replyer: { model_list: ['replyer-model'] },
      },
    })

    await expect(loadModelSetupConfig()).resolves.toEqual({
      planner_model_name: 'planner-model',
      planner_model_identifier: 'deepseek-v4',
      planner_visual: true,
      planner_reasoning_effort: 'high',
      planner_thinking: true,
      replyer_model_name: 'replyer-model',
      replyer_model_identifier: 'glm-5',
      replyer_visual: false,
      replyer_reasoning_effort: 'high',
      replyer_thinking: true,
    })
  })

  it('无 extra_params 时按模型标识符推断思考开关，模型缺失时标识符回退到任务名', async () => {
    mockModelConfig({
      models: [
        {
          model_identifier: 'glm-5',
          name: 'planner-model',
          api_provider: 'Zhipu',
          extra_params: { enable_thinking: false },
        },
      ],
      model_task_config: {
        planner: { model_list: ['planner-model'] },
        // replyer 指向的模型不在 models 列表里
        replyer: { model_list: ['Deepseek-V4-Pro'] },
      },
    })

    await expect(loadModelSetupConfig()).resolves.toMatchObject({
      planner_model_identifier: 'glm-5',
      planner_thinking: false,
      replyer_model_name: 'Deepseek-V4-Pro',
      // 模型不存在时标识符回退到任务里配置的名称
      replyer_model_identifier: 'Deepseek-V4-Pro',
      replyer_visual: false,
      // 标识符包含 deepseek-v4-pro（大小写不敏感）时推断为开启思考
      replyer_thinking: true,
    })
  })

  it('模型配置为空时返回空名称与关闭的开关', async () => {
    mockModelConfig()

    await expect(loadModelSetupConfig()).resolves.toEqual({
      planner_model_name: '',
      planner_model_identifier: '',
      planner_visual: false,
      planner_reasoning_effort: 'high',
      planner_thinking: false,
      replyer_model_name: '',
      replyer_model_identifier: '',
      replyer_visual: false,
      replyer_reasoning_effort: 'high',
      replyer_thinking: false,
    })
  })

  it('thinking 非对象时回退解析 enable_thinking 字符串，读取失败则抛出', async () => {
    mockModelConfig({
      models: [
        {
          model_identifier: 'x',
          name: 'planner-model',
          extra_params: { thinking: ['not-an-object'], enable_thinking: 'TRUE' },
        },
      ],
      model_task_config: {
        planner: { model_list: ['planner-model'] },
        replyer: { model_list: [] },
      },
    })

    await expect(loadModelSetupConfig()).resolves.toMatchObject({
      planner_thinking: true,
      replyer_model_name: '',
      replyer_thinking: false,
    })

    getMock.mockRejectedValue(new ApiError(i18n.t('setupPage.errors.loadModel'), { status: 500 }))
    await expect(loadModelSetupConfig()).rejects.toMatchObject({ status: 500 })
  })
})

describe('saveBotBasicConfig / savePersonalityConfig', () => {
  it('从旧草稿中只提交昵称，保留已有账号和别名', async () => {
    postMock.mockResolvedValue({ success: true })
    const config = {
      platform: 'qq',
      qq_account: '12345',
      platforms: [],
      nickname: '麦麦',
      alias_names: [],
    }

    await saveBotBasicConfig(config)

    expect(postMock).toHaveBeenCalledWith('/api/webui/config/bot/section/bot', {
      body: { nickname: '麦麦' },
      errorMessage: i18n.t('setupPage.errors.saveBot'),
    })
  })

  it('只提交当前表单的三个人格字段', async () => {
    postMock.mockResolvedValue({ success: true })
    const config = {
      personality: '活泼开朗',
      behavior_style: '自然参与聊天',
      reply_style: '简短口语',
      multiple_reply_style: [],
      multiple_probability: 0.2,
    }

    await savePersonalityConfig(config)

    expect(postMock).toHaveBeenCalledWith('/api/webui/config/bot/section/personality', {
      body: { personality: '活泼开朗', behavior_style: '自然参与聊天', reply_style: '简短口语' },
      errorMessage: i18n.t('setupPage.errors.savePersonality'),
    })
  })
})

describe('saveModelSetupConfig', () => {
  const deepSeekProvider = {
    provider_name: ' DeepSeek ',
    base_url: ' https://api.deepseek.com ',
    api_key: ' sk-test ',
  }
  const setupConfig = {
    planner_model_name: '（表单里的名称会被标识符覆盖）',
    planner_model_identifier: ' deepseek-v4 ',
    planner_visual: true,
    planner_thinking: true,
    replyer_model_name: '',
    replyer_model_identifier: 'glm-5',
    replyer_visual: false,
    replyer_thinking: false,
  }

  it('测试 Replyer 时只保存当前模型并保留 Planner 的配置与任务分配', async () => {
    const planner = { name: 'glm-5', model_identifier: 'old-planner', api_provider: 'Existing' }
    const tasks = { planner: { model_list: ['glm-5'] }, replyer: { model_list: ['old-replyer'] } }
    mockModelConfig({ models: [planner], model_task_config: tasks })

    const names = await saveModelSetupConfig(setupConfig, deepSeekProvider, 'replyer')
    expect(names.replyer).toBe('glm-5-replyer')
    expect(getMock).toHaveBeenCalledTimes(1)
    expect(postMock).toHaveBeenCalledExactlyOnceWith('/api/webui/config/model', {
      query: { catalog_revision: 'catalog' },
      body: {
        api_providers: [expect.objectContaining({ name: 'DeepSeek' })],
        models: [
          planner,
          expect.objectContaining({ name: 'glm-5-replyer', model_identifier: 'glm-5' }),
        ],
      },
      errorMessage: expect.any(String),
    })
  })

  it('同时保存提供商和模型，用目录版本和分工版本校验正式提交', async () => {
    mockModelConfig({ web: { services: { custom: {} } } })

    await saveModelSetupConfig(setupConfig, deepSeekProvider)

    expect(getMock).toHaveBeenCalledTimes(1)
    expect(postMock).toHaveBeenCalledExactlyOnceWith('/api/webui/config/model', {
      query: { catalog_revision: 'catalog' },
      body: {
        _task_revision: 'tasks',
        api_providers: [
          {
            name: 'DeepSeek',
            base_url: 'https://api.deepseek.com',
            api_key: 'sk-test',
            client_type: 'openai',
            max_retry: 3,
            timeout: 120,
            retry_interval: 5,
          },
        ],
        models: [
          {
            price_in: 0,
            cache_price_in: 0,
            price_out: 0,
            force_stream_mode: false,
            // 开启思考：thinking enabled 且附带 reasoning_effort
            extra_params: { thinking: { type: 'enabled' }, reasoning_effort: 'high' },
            visual: true,
            model_identifier: 'deepseek-v4',
            model_type: 'llm',
            name: 'deepseek-v4',
            api_provider: 'DeepSeek',
          },
          {
            price_in: 0,
            cache_price_in: 0,
            price_out: 0,
            force_stream_mode: false,
            // 关闭思考：thinking disabled 且不携带 reasoning_effort
            extra_params: { thinking: { type: 'disabled' } },
            visual: false,
            model_identifier: 'glm-5',
            model_type: 'llm',
            name: 'glm-5',
            api_provider: 'DeepSeek',
          },
        ],
        model_task_config: {
          planner: { model_list: ['deepseek-v4'] },
          replyer: { model_list: ['glm-5'] },
          utils: { model_list: ['deepseek-v4'] },
        },
      },
      errorMessage: expect.any(String),
    })
  })

  it('未命中提供商模板时不写入厂商专属思考参数', async () => {
    mockModelConfig()
    await saveModelSetupConfig(setupConfig, {
      provider_name: 'CustomProvider',
      base_url: 'https://custom.example/v1',
      api_key: 'key',
    })

    const body = postMock.mock.calls[0][1]!.body as {
      models: Array<Record<string, unknown>>
    }
    expect(body.models[0]).toMatchObject({
      name: 'deepseek-v4',
      model_type: 'llm',
      extra_params: {},
    })
    expect(body.models[1]).toMatchObject({
      name: 'glm-5',
      model_type: 'llm',
      extra_params: {},
    })
  })

  it('已有同名模型时保留价格等既有字段并清理旧的 enable_thinking', async () => {
    const other = { name: 'Zhipu', base_url: 'https://zhipu.example', api_key: 'sk-z' }
    mockModelConfig({
      api_providers: [
        { name: 'DeepSeek', base_url: 'https://old.example', api_key: 'sk-old', timeout: 90 },
        other,
      ],
      models: [
        {
          model_identifier: 'deepseek-v4-old',
          name: 'deepseek-v4',
          api_provider: 'OldProvider',
          price_in: 2,
          price_out: 8,
          extra_params: { enable_thinking: true, temperature: 0.7 },
        },
      ],
      model_task_config: {
        planner: { model_list: ['deepseek-v4'], temperature: 0.3 },
        vlm: { model_list: ['vlm-model'] },
      },
    })

    await saveModelSetupConfig(setupConfig, deepSeekProvider)

    const body = postMock.mock.calls[0][1]!.body as {
      api_providers: Array<Record<string, unknown>>
      models: Array<Record<string, unknown>>
      model_task_config: Record<string, unknown>
    }
    expect(body.api_providers).toEqual([
      expect.objectContaining({
        name: 'DeepSeek',
        base_url: 'https://api.deepseek.com',
        api_key: 'sk-test',
        timeout: 90,
      }),
      other,
    ])
    // 既有模型被原位更新：保留价格、清理 enable_thinking、保留其他 extra_params
    expect(body.models[0]).toMatchObject({
      model_identifier: 'deepseek-v4',
      model_type: 'llm',
      name: 'deepseek-v4',
      api_provider: 'DeepSeek',
      price_in: 2,
      price_out: 8,
      extra_params: {
        temperature: 0.7,
        thinking: { type: 'enabled' },
        reasoning_effort: 'high',
      },
    })
    expect(body.models[0].extra_params).not.toHaveProperty('enable_thinking')
    // replyer 模型作为新模型追加
    expect(body.models[1]).toMatchObject({
      name: 'glm-5',
      model_type: 'llm',
      api_provider: 'DeepSeek',
    })
    // 只提交模型分配，保留服务端已有的温度和其他任务。
    expect(body.model_task_config).toEqual({
      planner: { model_list: ['deepseek-v4'] },
      replyer: { model_list: ['glm-5'] },
      utils: { model_list: ['deepseek-v4'] },
    })
  })

  it('读取模型配置失败时不提交保存', async () => {
    getMock.mockRejectedValue(new ApiError(i18n.t('setupPage.errors.loadModel'), { status: 500 }))

    await expect(saveModelSetupConfig(setupConfig, deepSeekProvider)).rejects.toBeInstanceOf(
      ApiError
    )
    expect(postMock).not.toHaveBeenCalled()
  })

  it('模型配置版本缺失时不提交供应商和模型', async () => {
    mockModelConfig({ _task_revision: undefined })
    await expect(saveModelSetupConfig(setupConfig, deepSeekProvider)).rejects.toBeInstanceOf(
      ApiError
    )
    expect(postMock).not.toHaveBeenCalled()
  })
})

describe('completeSetup', () => {
  it('调用标记设置完成接口', async () => {
    authPostMock.mockResolvedValue({ success: true })

    await completeSetup()

    expect(authPostMock).toHaveBeenCalledWith('/api/webui/setup/complete', {
      errorMessage: i18n.t('setupPage.errors.complete'),
    })
  })

  it('标记完成失败时向上抛出', async () => {
    authPostMock.mockRejectedValue(
      new ApiError(i18n.t('setupPage.errors.complete'), { status: 500 })
    )
    await expect(completeSetup()).rejects.toMatchObject({ status: 500 })
  })
})

describe('updateAccessToken', () => {
  it('通过认证实例提交新 Token', async () => {
    const result = { success: true, message: 'Token 已更新' }
    authPostMock.mockResolvedValue(result)

    await expect(updateAccessToken('new-token-123')).resolves.toBe(result)
    expect(authPostMock).toHaveBeenCalledWith('/api/webui/auth/update', {
      body: { new_token: 'new-token-123' },
      errorMessage: i18n.t('setupPage.errors.updateToken'),
    })
  })

  it('Token 不合法时向上抛出 ApiError', async () => {
    authPostMock.mockRejectedValue(
      new ApiError(i18n.t('setupPage.errors.updateToken'), { status: 400 })
    )

    await expect(updateAccessToken('bad')).rejects.toMatchObject({ status: 400 })
  })
})
