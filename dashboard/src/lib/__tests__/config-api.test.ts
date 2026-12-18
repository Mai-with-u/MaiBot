import { beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiError } from '@/lib/http'

const backendApi = vi.hoisted(() => ({
  delete: vi.fn(),
  get: vi.fn(),
  patch: vi.fn(),
  post: vi.fn(),
}))

vi.mock('@/lib/http', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/http')>()),
  backendApi,
}))

async function loadConfigApi() {
  return await import('../config-api')
}

const modelConfig = {
  models: [],
  api_providers: [],
  _shared_catalog: { revision: 'catalog' },
  _task_revision: 'tasks',
}

describe('config-api', () => {
  beforeEach(() => {
    // 模块内有 schema / 配置数据缓存，逐用例重置模块获得干净状态
    vi.resetModules()
  })

  describe('响应解包', () => {
    it('getBotConfig 解包 config 字段', async () => {
      backendApi.get.mockResolvedValue({
        success: true,
        config: { bot: { nickname: '麦麦' } },
      })
      const api = await loadConfigApi()

      await expect(api.getBotConfig()).resolves.toEqual({ bot: { nickname: '麦麦' } })
      expect(backendApi.get).toHaveBeenCalledWith('/api/webui/config/bot', {
        cache: 'no-store',
        errorMessage: '获取配置失败',
      })
    })

    it('getModelConfig 解包模型配置', async () => {
      backendApi.get.mockResolvedValue({ success: true, config: modelConfig })
      const api = await loadConfigApi()

      await expect(api.getModelConfig()).resolves.toEqual(modelConfig)
    })

    it('模型配置业务失败时释放缓存，重试可读取合法目录', async () => {
      const api = await loadConfigApi()
      backendApi.get
        .mockResolvedValueOnce({ success: false, message: '模型配置暂不可用' })
        .mockResolvedValueOnce({ success: true, config: modelConfig })
      await expect(api.getModelConfigCached()).rejects.toThrow('模型配置暂不可用')
      await expect(api.getModelConfigCached()).resolves.toEqual(modelConfig)
    })

    it('模型保存失败时抛错，成功时返回最新版本号', async () => {
      const api = await loadConfigApi()
      backendApi.post
        .mockResolvedValueOnce({ success: false, message: '目录冲突' })
        .mockResolvedValueOnce({ success: true, catalog_revision: 'c2', task_revision: 't2' })
      await expect(api.updateModelConfig({ models: [] }, 'c1')).rejects.toThrow('目录冲突')
      await expect(api.updateModelConfig({ models: [] }, 'c1')).resolves.toEqual({
        success: true,
        catalog_revision: 'c2',
        task_revision: 't2',
      })
    })

    it('业务返回 success=false 时抛错', async () => {
      backendApi.get.mockResolvedValue({ success: false, message: '配置读取失败' })
      const api = await loadConfigApi()

      await expect(api.getBotConfig()).rejects.toThrow('配置读取失败')
    })
  })

  it('原文编辑读取和保存遵循 requireSuccess 契约并携带版本参数', async () => {
    backendApi.get
      .mockResolvedValueOnce({ success: false, message: '读取失败' })
      .mockResolvedValueOnce({ success: true, content: '[bot]', revision: 'v1' })
    backendApi.post
      .mockResolvedValueOnce({ success: false, message: '版本冲突' })
      .mockResolvedValueOnce({ success: true, revision: 'v2' })
    const api = await loadConfigApi()
    await expect(api.getBotConfigRaw()).rejects.toThrow('读取失败')
    await expect(api.getBotConfigRaw()).resolves.toEqual({ content: '[bot]', revision: 'v1' })
    await expect(api.updateBotConfigRaw('[bot]', 'v1')).rejects.toThrow('版本冲突')
    await expect(api.updateBotConfigRaw('[bot]', 'v1')).resolves.toEqual({
      success: true,
      revision: 'v2',
    })
    expect(backendApi.post).toHaveBeenCalledWith('/api/webui/config/bot/raw', {
      query: { revision: 'v1' },
      body: { raw_content: '[bot]' },
      errorMessage: '更新配置失败',
    })
  })

  describe('schema 缓存', () => {
    it('同一 schema 的并发/后续请求复用缓存 Promise', async () => {
      backendApi.get.mockResolvedValue({ success: true, schema: { fields: [] } })
      const api = await loadConfigApi()

      const schemas = await Promise.all([api.getBotConfigSchema(), api.getBotConfigSchema()])
      expect(schemas[0]).toEqual({ fields: [] })
      expect(schemas[1]).toBe(schemas[0])
      await expect(api.getConfigSectionSchema('bot')).resolves.toEqual({ fields: [] })

      // bot schema 与 section schema 是不同缓存键，各请求一次
      expect(backendApi.get).toHaveBeenCalledTimes(2)
      expect(backendApi.get).toHaveBeenCalledWith('/api/webui/config/schema/bot', {
        cache: 'no-store',
        errorMessage: '获取配置架构失败',
      })
      expect(backendApi.get).toHaveBeenCalledWith('/api/webui/config/schema/section/bot', {
        cache: 'no-store',
        errorMessage: '获取配置架构失败',
      })
    })

    it('业务失败的响应不进入缓存，重试可恢复', async () => {
      backendApi.get
        .mockResolvedValueOnce({ success: false, message: '生成架构失败' })
        .mockResolvedValueOnce({ success: true, schema: { fields: [] } })
      const api = await loadConfigApi()

      await expect(api.getBotConfigSchema()).rejects.toThrow('生成架构失败')
      await expect(api.getBotConfigSchema()).resolves.toEqual({ fields: [] })
    })

    it('HTTP 层瞬时失败后释放缓存，后端恢复时可以重新读取', async () => {
      backendApi.get
        .mockRejectedValueOnce(new ApiError('获取配置架构失败', { status: 503 }))
        .mockResolvedValueOnce({ success: true, schema: { fields: [] } })
      const api = await loadConfigApi()

      await expect(api.getModelConfigSchema()).rejects.toThrow('获取配置架构失败')
      await expect(api.getModelConfigSchema()).resolves.toEqual({ fields: [] })
      expect(backendApi.get).toHaveBeenCalledTimes(2)
    })

    it('网络层瞬时失败（无 status）后剔除缓存并允许重试', async () => {
      backendApi.get
        .mockRejectedValueOnce(new ApiError('网络请求失败'))
        .mockResolvedValueOnce({ success: true, schema: { fields: [] } })
      const api = await loadConfigApi()

      await expect(api.getBotConfigSchema()).rejects.toThrow('网络请求失败')
      await expect(api.getBotConfigSchema()).resolves.toEqual({ fields: [] })
      expect(backendApi.get).toHaveBeenCalledTimes(2)
    })
  })

  describe('配置数据缓存与失效', () => {
    it('配置数据的 HTTP 失败也会释放缓存，允许立即重试', async () => {
      backendApi.get
        .mockRejectedValueOnce(new ApiError('服务暂不可用', { status: 503 }))
        .mockResolvedValueOnce({ success: true, config: { bot: { nickname: '麦麦' } } })
      const api = await loadConfigApi()

      await expect(api.getBotConfigCached()).rejects.toThrow('服务暂不可用')
      await expect(api.getBotConfigCached()).resolves.toEqual({ bot: { nickname: '麦麦' } })
      expect(backendApi.get).toHaveBeenCalledTimes(2)
    })

    it('旧请求迟到的失败不会清除更新配置后创建的新缓存', async () => {
      let rejectFirstRequest!: (reason: Error) => void
      const firstRequest = new Promise<unknown>((_resolve, reject) => {
        rejectFirstRequest = reject
      })
      backendApi.get
        .mockReturnValueOnce(firstRequest)
        .mockResolvedValueOnce({ success: true, config: { bot: { nickname: '新名字' } } })
      backendApi.post.mockResolvedValue({ success: true })
      const api = await loadConfigApi()
      const oldRequest = api.getBotConfigCached()
      const rejected = expect(oldRequest).rejects.toThrow('旧请求失败')

      await api.updateBotConfig({ bot: { nickname: '新名字' } })
      await api.getBotConfigCached()
      rejectFirstRequest(new ApiError('旧请求失败', { status: 503 }))
      await rejected

      await expect(api.getBotConfigCached()).resolves.toEqual({ bot: { nickname: '新名字' } })
      expect(backendApi.get).toHaveBeenCalledTimes(2)
    })

    it('getBotConfigCached 复用缓存，updateBotConfig 后失效并派发更新事件', async () => {
      backendApi.get.mockResolvedValue({ success: true, config: { bot: {} } })
      backendApi.post.mockResolvedValue({ success: true })
      const api = await loadConfigApi()

      await api.getBotConfigCached()
      await api.getBotConfigCached()
      expect(backendApi.get).toHaveBeenCalledTimes(1)

      const events: Event[] = []
      const handler = (event: Event) => {
        events.push(event)
      }
      window.addEventListener(api.BOT_CONFIG_UPDATED_EVENT, handler)

      try {
        await api.updateBotConfig({ bot: { nickname: '麦麦' } })
      } finally {
        window.removeEventListener(api.BOT_CONFIG_UPDATED_EVENT, handler)
      }

      expect(events).toHaveLength(1)
      expect(backendApi.post).toHaveBeenCalledWith('/api/webui/config/bot', {
        body: { bot: { nickname: '麦麦' } },
        errorMessage: '更新配置失败',
      })

      // 缓存已失效，再次读取会重新请求
      await api.getBotConfigCached()
      expect(backendApi.get).toHaveBeenCalledTimes(2)
    })

    it('updateModelConfig 只失效 model 缓存，不影响 bot 缓存', async () => {
      backendApi.get.mockResolvedValue({ success: true, config: modelConfig })
      backendApi.post.mockResolvedValue({
        success: true,
        catalog_revision: 'c2',
        task_revision: 't2',
      })
      const api = await loadConfigApi()

      await api.getBotConfigCached()
      await api.getModelConfigCached()
      expect(backendApi.get).toHaveBeenCalledTimes(2)

      await api.updateModelConfig({ api_providers: [] }, 'catalog')

      await api.getBotConfigCached()
      await api.getModelConfigCached()
      // bot 命中缓存，model 重新请求
      expect(backendApi.get).toHaveBeenCalledTimes(3)
      expect(backendApi.get).toHaveBeenLastCalledWith('/api/webui/config/model', {
        cache: 'no-store',
        errorMessage: '获取配置失败',
      })
    })

    it('updateBotConfigSection 提交节数据并派发更新事件', async () => {
      backendApi.post.mockResolvedValue({ success: true })
      const api = await loadConfigApi()

      const events: Event[] = []
      const handler = (event: Event) => {
        events.push(event)
      }
      window.addEventListener(api.BOT_CONFIG_UPDATED_EVENT, handler)

      try {
        await api.updateBotConfigSection('personality', { style: '活泼' })
      } finally {
        window.removeEventListener(api.BOT_CONFIG_UPDATED_EVENT, handler)
      }

      expect(backendApi.post).toHaveBeenCalledWith('/api/webui/config/bot/section/personality', {
        body: { style: '活泼' },
        errorMessage: '更新配置失败',
      })
      expect(events).toHaveLength(1)
    })
  })

  describe('分工方案', () => {
    const versionInfo = {
      id: 'v1',
      label: '备份一',
      created_at: 1,
      modified_at: 2,
      size: 3,
      active: false,
      inner_config_version: null,
      valid: true,
      error: null,
    }

    it('createModelConfigVersion 返回 version 字段', async () => {
      backendApi.post.mockResolvedValue({ version: versionInfo })
      const api = await loadConfigApi()

      await expect(api.createModelConfigVersion('备份一')).resolves.toEqual(versionInfo)
      expect(backendApi.post).toHaveBeenCalledWith('/api/webui/config/model/versions', {
        body: { label: '备份一' },
        errorMessage: '创建分工方案失败',
      })
    })

    it('switchModelConfigVersion 对副本 ID 做 URL 编码并归档当前配置', async () => {
      backendApi.post.mockResolvedValue({ version: versionInfo })
      const api = await loadConfigApi()

      await expect(api.switchModelConfigVersion('v 1')).resolves.toEqual(versionInfo)
      expect(backendApi.post).toHaveBeenCalledWith(
        '/api/webui/config/model/versions/v%201/activate',
        { body: { archive_current: true }, errorMessage: '切换分工方案失败' }
      )
    })

    it('updateModelConfigVersionLabel 通过 PATCH 更新名称', async () => {
      backendApi.patch.mockResolvedValue({ version: versionInfo })
      const api = await loadConfigApi()

      await expect(api.updateModelConfigVersionLabel('v1', '新名字')).resolves.toEqual(versionInfo)
      expect(backendApi.patch).toHaveBeenCalledWith('/api/webui/config/model/versions/v1', {
        body: { label: '新名字' },
        errorMessage: '更新分工方案失败',
      })
    })

    it('deleteModelConfigVersion 调用 DELETE', async () => {
      backendApi.delete.mockResolvedValue(undefined)
      const api = await loadConfigApi()

      await api.deleteModelConfigVersion('v1')
      expect(backendApi.delete).toHaveBeenCalledWith('/api/webui/config/model/versions/v1', {
        errorMessage: '删除分工方案失败',
      })
    })
  })

  describe('模型列表与客户端类型', () => {
    it('fetchProviderModels 使用默认解析器与端点，并解包 models 字段', async () => {
      backendApi.get.mockResolvedValue({
        models: [{ id: 'm1', name: 'model-1' }],
      })
      const api = await loadConfigApi()

      await expect(api.fetchProviderModels('deepseek')).resolves.toEqual([
        { id: 'm1', name: 'model-1' },
      ])
      expect(backendApi.get).toHaveBeenCalledWith('/api/webui/models/list', {
        query: { provider_name: 'deepseek', parser: 'openai', endpoint: '/models' },
        errorMessage: '获取模型列表失败',
      })
    })

    it('fetchProviderModels 支持数组响应，非法响应返回空数组', async () => {
      backendApi.get.mockResolvedValueOnce([{ id: 'm2', name: 'model-2' }])
      const api = await loadConfigApi()
      await expect(api.fetchProviderModels('x', 'gemini', '/v1/models')).resolves.toEqual([
        { id: 'm2', name: 'model-2' },
      ])

      backendApi.get.mockResolvedValueOnce({ unexpected: true })
      await expect(api.fetchProviderModels('x')).resolves.toEqual([])
    })

    it('fetchModelClientTypes 解包 client_types 字段', async () => {
      const clientType = {
        client_type: 'openai',
        owner_plugin_id: null,
        version: '1.0.0',
        description: '内置',
        builtin: true,
      }
      backendApi.get.mockResolvedValue({ client_types: [clientType] })
      const api = await loadConfigApi()

      await expect(api.fetchModelClientTypes()).resolves.toEqual([clientType])
    })

    it('testProviderConnection / testModelCapability 透传后端结果', async () => {
      const connectionResult = {
        network_ok: true,
        api_key_valid: true,
        latency_ms: 12,
        error: null,
        http_status: 200,
      }
      backendApi.post.mockResolvedValue(connectionResult)
      const api = await loadConfigApi()

      await expect(api.testProviderConnection('deepseek')).resolves.toEqual(connectionResult)
      expect(backendApi.post).toHaveBeenCalledWith('/api/webui/models/test-connection-by-name', {
        query: { provider_name: 'deepseek' },
        errorMessage: '测试提供商连接失败',
      })

      await api.testModelCapability('model-1')
      expect(backendApi.post).toHaveBeenLastCalledWith('/api/webui/models/test-model', {
        body: { model_name: 'model-1' },
        errorMessage: '测试模型能力失败',
      })
    })
  })
})
