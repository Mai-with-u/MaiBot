import { beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiError, backendApi } from '@/lib/http'

import {
  applyBestMemoryTuningProfile,
  cancelMemoryImportTask,
  correctMemoryProfileEvidence,
  createMemoryFact,
  createMemoryLpmmConvertImport,
  createMemoryLpmmOpenieImport,
  createMemoryMaibotMigrationImport,
  createMemoryPasteImport,
  createMemoryRawScanImport,
  createMemoryTemporalBackfillImport,
  createMemoryTuningTask,
  createMemoryUploadImport,
  deleteMemoryProfileAliases,
  deleteMemoryProfileOverride,
  executeMemoryCorrection,
  executeMemoryDelete,
  freezeMemory,
  getMemoryConfig,
  getMemoryConfigRaw,
  getMemoryConfigSchema,
  getMemoryCorrectionPlan,
  getMemoryCorrectionPlans,
  getMemoryDeleteOperation,
  getMemoryDeleteOperations,
  getMemoryEpisode,
  getMemoryEpisodeStatus,
  getMemoryEpisodes,
  getMemoryFeedbackCorrection,
  getMemoryFeedbackCorrections,
  getMemoryGraph,
  getMemoryGraphEdgeDetail,
  getMemoryGraphNodeDetail,
  getMemoryGraphParagraphDetail,
  getMemoryGraphSearch,
  getMemoryImportChatTargets,
  getMemoryImportGuide,
  getMemoryImportPathAliases,
  getMemoryImportSettings,
  getMemoryImportTask,
  getMemoryImportTaskChunks,
  getMemoryImportTasks,
  getMemoryProfileAliases,
  getMemoryProfileEvidence,
  getMemoryProfiles,
  getMemoryRecordContext,
  getMemoryRecycleBin,
  getMemoryRuntimeConfig,
  getMemorySources,
  getMemoryTimeline,
  getMemoryTuningProfile,
  getMemoryTuningReport,
  getMemoryTuningTasks,
  previewMemoryCorrection,
  previewMemoryDelete,
  processMemoryEpisodePending,
  protectMemory,
  queryMemoryProfile,
  rebuildMemoryEpisodes,
  rebuildMemoryRuntimeVectors,
  refreshMemoryRuntimeSelfCheck,
  reinforceMemory,
  resolveMemoryImportPath,
  restoreMaintainedMemory,
  restoreMemoryDelete,
  restoreMemoryFact,
  retractMemoryFact,
  retryMemoryImportTask,
  rollbackMemoryCorrectionPlan,
  rollbackMemoryFeedbackCorrection,
  searchMemoryProfiles,
  searchMemoryRecords,
  setMemoryProfileAliases,
  setMemoryProfileOverride,
  updateMemoryConfig,
  updateMemoryConfigRaw,
  updateMemoryFact,
} from '../memory-api'

vi.mock('@/lib/http', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/http')>()
  return {
    ...actual,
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

const methodMocks = {
  GET: vi.mocked(backendApi.get),
  POST: vi.mocked(backendApi.post),
  PUT: vi.mocked(backendApi.put),
  PATCH: vi.mocked(backendApi.patch),
  DELETE: vi.mocked(backendApi.delete),
} as const

type MethodName = keyof typeof methodMocks

/** 记忆 API 的统一路径前缀 */
const BASE = '/api/webui/memory'

/**
 * 拆解 backendApi.{get,post,put,patch,delete} 的调用参数，
 * 构造等价的 URLSearchParams 以便沿用语义断言。
 */
function parseRequestCall(method: MethodName, index: number = 0): {
  method: string
  pathname: string
  search: URLSearchParams
  body: unknown
} {
  const mock = methodMocks[method]
  expect(mock.mock.calls.length).toBeGreaterThan(index)
  const [path, options] = mock.mock.calls[index]
  const [pathname = '', inlineSearch = ''] = path.split('?')
  const search = new URLSearchParams(inlineSearch)
  if (options?.query) {
    for (const [key, value] of Object.entries(options.query)) {
      const values = Array.isArray(value) ? value : [value]
      for (const item of values) {
        if (item === undefined || item === null) continue
        search.append(key, String(item))
      }
    }
  }
  return { method, pathname, search, body: options?.body }
}

type QueryCheck =
  | { kind: 'exact'; value: Record<string, string> }
  | { kind: 'includes'; value: Record<string, string>; absent?: string[] }
  | { kind: 'absent'; keys: string[] }

type BodyCheck =
  | { kind: 'exact'; value: unknown; absent?: string[] }
  | { kind: 'containing'; value: Record<string, unknown>; absent?: string[] }
  | { kind: 'form'; files: string[]; payload: unknown }

interface ApiCase {
  name: string
  call: () => Promise<unknown>
  method: MethodName
  pathname?: string
  query?: QueryCheck
  body?: BodyCheck
  response?: unknown
  returnsSame?: boolean
  reject?: { message: string; status: number; instance?: boolean }
}

type ExpectSpec = {
  q?: Record<string, string>
  qi?: Record<string, string>
  qa?: string[]
  b?: unknown
  ba?: string[]
  partial?: boolean
  same?: unknown
  reject?: readonly [string, number, boolean?]
  form?: { files: string[]; payload: unknown }
}

function s(
  name: string,
  method: MethodName,
  path: string,
  call: () => Promise<unknown>,
  spec: ExpectSpec = {}
): ApiCase {
  if (spec.reject) {
    const [message, status, instance] = spec.reject
    return { name, method, call, reject: { message, status, instance: Boolean(instance) } }
  }
  let query: QueryCheck | undefined
  if (spec.q) query = { kind: 'exact', value: spec.q }
  else if (spec.qi) query = { kind: 'includes', value: spec.qi, absent: spec.qa }
  else if (spec.qa) query = { kind: 'absent', keys: spec.qa }
  let body: BodyCheck | undefined
  if (spec.form) body = { kind: 'form', files: spec.form.files, payload: spec.form.payload }
  else if (spec.partial) {
    body = { kind: 'containing', value: spec.b as Record<string, unknown>, absent: spec.ba }
  } else if (spec.b !== undefined || spec.ba) {
    body = { kind: 'exact', value: spec.b, absent: spec.ba }
  }
  return {
    name,
    call,
    method,
    pathname: `${BASE}${path}`,
    query,
    body,
    ...(spec.same !== undefined ? { response: spec.same, returnsSame: true } : {}),
  }
}

function testApi(title: string, cases: ApiCase[]) {
  describe(title, () => {
    it.each(cases)('$name', runApiCase)
  })
}

async function runApiCase(row: ApiCase) {
  const mock = methodMocks[row.method]
  if (row.reject) {
    mock.mockRejectedValue(new ApiError(row.reject.message, { status: row.reject.status }))
    if (row.reject.instance) await expect(row.call()).rejects.toBeInstanceOf(ApiError)
    await expect(row.call()).rejects.toMatchObject({ status: row.reject.status })
    return
  }
  const response = row.response ?? { success: true }
  mock.mockResolvedValue(response)
  const result = await row.call()
  if (row.returnsSame) expect(result).toBe(response)
  const parsed = parseRequestCall(row.method)
  expect(parsed.method).toBe(row.method)
  expect(parsed.pathname).toBe(row.pathname)
  if (!row.query || row.query.kind === 'exact') {
    expect(Object.fromEntries(parsed.search.entries())).toEqual(
      row.query?.kind === 'exact' ? row.query.value : {}
    )
  } else if (row.query.kind === 'includes') {
    for (const [key, value] of Object.entries(row.query.value)) {
      expect(parsed.search.get(key)).toBe(value)
    }
    for (const key of row.query.absent ?? []) expect(parsed.search.has(key)).toBe(false)
  } else {
    for (const key of row.query.keys) expect(parsed.search.has(key)).toBe(false)
  }
  if (row.body?.kind === 'exact') {
    expect(parsed.body).toEqual(row.body.value)
    for (const key of row.body.absent ?? []) expect(parsed.body).not.toHaveProperty(key)
  } else if (row.body?.kind === 'containing') {
    expect(parsed.body).toEqual(expect.objectContaining(row.body.value))
    for (const key of row.body.absent ?? []) expect(parsed.body).not.toHaveProperty(key)
  } else if (row.body?.kind === 'form') {
    expect(parsed.body).toBeInstanceOf(FormData)
    const form = parsed.body as FormData
    const uploaded = form.getAll('files')
    expect(uploaded).toHaveLength(row.body.files.length)
    row.body.files.forEach((name, index) => expect((uploaded[index] as File).name).toBe(name))
    expect(JSON.parse(String(form.get('payload_json')))).toEqual(row.body.payload)
  } else {
    expect(parsed.body).toBeUndefined()
  }
}

beforeEach(() => {
  Object.values(methodMocks).forEach((mock) => mock.mockReset())
})

const graphResponse = { success: true, nodes: [], edges: [], total_nodes: 0, total_edges: 0 }
const importMetaResponse = { success: true }
const importCreateResponse = { success: true, task: { task_id: 't1' } }
const importCreatePayload = { chat_id: 'chat-1', text: '导入内容' }
const factPayload = {
  scope_type: 'person' as const,
  scope_id: 'person-1',
  fact_key: 'favorite_drink',
  value_text: '咖啡',
}
const deletePreviewPayload = { mode: 'source', selector: { source: 'doc.txt' }, reason: '误导入' }
const deletePreviewResponse = {
  success: true,
  mode: 'source',
  selector: 's',
  counts: {},
  sources: [],
  items: [],
  item_count: 0,
}
const resolvePathPayload = { alias: 'data', relative_path: 'a.txt', must_exist: true }
const uploadPayload = { input_mode: 'text', file_concurrency: 2 }
const profileOverridePayload = {
  person_id: 'p1',
  override_text: '他是素食主义者',
  updated_by: 'webui',
}
const aliasPayload = {
  person_id: 'p/1',
  aliases: ['张三', '小张'],
  updated_by: 'webui',
  source: 'webui',
}
const aliasBody = { aliases: ['张三', '小张'], updated_by: 'webui', source: 'webui' }
const correctionRollbackPayload = { requested_by: 'webui', reason: '误操作' }
const feedbackRollbackPayload = { requested_by: 'webui', reason: '误判' }
const executeCorrectionPayload = { plan_id: 'plan-1', confirmed: true }
const tuningCreatePayload = { mode: 'quick', sample_size: 20 }
const importPost = { b: importCreatePayload, same: importCreateResponse }

// prettier-ignore
testApi('权威记忆查询', [
  s('searchMemoryRecords 透传类型、状态和上限', 'GET', '/records/search', () => searchMemoryRecords({ query: '小明 咖啡', types: ['paragraph', 'fact'], limit: 24, includeInactive: true }), { q: { query: '小明 咖啡', types: 'paragraph,fact', limit: '24', include_inactive: 'true' } }),
  s('getMemoryRecordContext 编码记录 ID 并携带关联上限', 'GET', '/records/paragraph/hash%2F01', () => getMemoryRecordContext('paragraph', 'hash/01', 36), { q: { limit: '36' } }),
  s('createMemoryFact 写入结构化事实', 'POST', '/facts', () => createMemoryFact(factPayload), { b: factPayload }),
  s('updateMemoryFact 不允许通过 PATCH 改写事实归属', 'PATCH', '/facts/fact%2F1', () => updateMemoryFact('fact/1', { scope_type: 'person', scope_id: 'person-1', fact_key: 'favorite_drink', value_text: '绿茶', valid_to: null }), { partial: true, b: { fact_key: 'favorite_drink', value_text: '绿茶', valid_to: null }, ba: ['scope_type', 'scope_id'] }),
  s('retractMemoryFact 使用独立状态接口', 'POST', '/facts/fact-1/retract', () => retractMemoryFact('fact-1', '信息失效'), { b: { reason: '信息失效', requested_by: 'knowledge_base' } }),
  s('restoreMemoryFact 使用独立状态接口', 'POST', '/facts/fact-1/restore', () => restoreMemoryFact('fact-1', '信息重新有效'), { b: { reason: '信息重新有效', requested_by: 'knowledge_base' } }),
])

// prettier-ignore
testApi('图谱查询', [
  s('getMemoryGraph 默认以 limit=120 GET 图谱并原样返回载荷', 'GET', '/graph', () => getMemoryGraph(), { q: { limit: '120' }, same: graphResponse }),
  s('getMemoryGraph 透传自定义 limit', 'GET', '/graph', () => getMemoryGraph(30), { q: { limit: '30' } }),
  s('getMemoryGraphSearch 对查询词做 URL 编码且默认 limit=50', 'GET', '/graph/search', () => getMemoryGraphSearch('麦麦 测试'), { q: { query: '麦麦 测试', limit: '50' } }),
  s('getMemoryGraphNodeDetail 默认关系/段落/证据图上限为 20/20/80', 'GET', '/graph/node-detail', () => getMemoryGraphNodeDetail('实体A'), { q: { node_id: '实体A', relation_limit: '20', paragraph_limit: '20', evidence_node_limit: '80' } }),
  s('getMemoryGraphNodeDetail 透传自定义上限', 'GET', '/graph/node-detail', () => getMemoryGraphNodeDetail('n1', { relationLimit: 5, paragraphLimit: 6, evidenceNodeLimit: 7 }), { qi: { relation_limit: '5', paragraph_limit: '6', evidence_node_limit: '7' } }),
  s('getMemoryGraphEdgeDetail 携带 source/target 与默认上限', 'GET', '/graph/edge-detail', () => getMemoryGraphEdgeDetail('张三', '李四'), { q: { source: '张三', target: '李四', paragraph_limit: '20', evidence_node_limit: '80' } }),
  s('getMemoryGraphParagraphDetail 携带段落哈希与默认证据图上限', 'GET', '/graph/paragraph-detail', () => getMemoryGraphParagraphDetail('hash-01'), { q: { paragraph_hash: 'hash-01', evidence_node_limit: '80' } }),
  s('后端异常时向上抛出 ApiError', 'GET', '/graph', () => getMemoryGraph(), { reject: ['获取记忆图谱失败', 502, true] }),
])

// prettier-ignore
testApi('记忆删除', [
  s('previewMemoryDelete 以 POST 提交删除请求体到预览接口', 'POST', '/delete/preview', () => previewMemoryDelete(deletePreviewPayload), { b: deletePreviewPayload, same: deletePreviewResponse }),
  s('executeMemoryDelete 以 POST 提交删除请求体到执行接口', 'POST', '/delete/execute', () => executeMemoryDelete({ mode: 'entity', selector: '张三' }), { b: { mode: 'entity', selector: '张三' } }),
  s('executeMemoryDelete 后端 500 时向上抛出 ApiError', 'POST', '/delete/execute', () => executeMemoryDelete({ mode: 'entity', selector: 'x' }), { reject: ['删除失败', 500] }),
  s('restoreMemoryDelete 以 POST 提交恢复请求体', 'POST', '/delete/restore', () => restoreMemoryDelete({ operation_id: 'op-1', reason: '恢复误删' }), { b: { operation_id: 'op-1', reason: '恢复误删' } }),
  s('getMemoryDeleteOperations 默认 limit=20 且不携带 mode', 'GET', '/delete/operations', () => getMemoryDeleteOperations(), { q: { limit: '20' } }),
  s('getMemoryDeleteOperations 空白 mode 不追加参数', 'GET', '/delete/operations', () => getMemoryDeleteOperations(10, '   '), { q: { limit: '10' } }),
  s('getMemoryDeleteOperations 非空 mode 追加', 'GET', '/delete/operations', () => getMemoryDeleteOperations(10, 'source'), { q: { mode: 'source', limit: '10' } }),
  s('getMemoryDeleteOperation 对操作 ID 做 URL 编码', 'GET', '/delete/operations/op%2F01', () => getMemoryDeleteOperation('op/01')),
])

// prettier-ignore
testApi('记忆修正', [
  s('previewMemoryCorrection 显式传入 undefined limit 时会从请求体中剔除该键', 'POST', '/corrections/preview', () => previewMemoryCorrection({ request_text: '张三不再喜欢喝咖啡', limit: undefined }), { partial: true, b: { request_text: '张三不再喜欢喝咖啡' }, ba: ['limit'] }),
  s('previewMemoryCorrection 带 limit 时原样保留', 'POST', '/corrections/preview', () => previewMemoryCorrection({ request_text: '修正', limit: 8, scope: 'memory' }), { b: { request_text: '修正', limit: 8, scope: 'memory' } }),
  s('executeMemoryCorrection 以 POST 提交执行请求体', 'POST', '/corrections/execute', () => executeMemoryCorrection(executeCorrectionPayload), { b: executeCorrectionPayload }),
  s('getMemoryCorrectionPlans 默认仅携带 limit=50', 'GET', '/corrections/plans', () => getMemoryCorrectionPlans(), { q: { limit: '50' } }),
  s('getMemoryCorrectionPlans 对 status/scope 去除首尾空白后追加，全空白则跳过', 'GET', '/corrections/plans', () => getMemoryCorrectionPlans({ limit: 5, status: ' executed ', scope: '   ' }), { q: { limit: '5', status: 'executed' } }),
  s('getMemoryCorrectionPlan 对计划 ID 做 URL 编码', 'GET', '/corrections/plans/plan%231', () => getMemoryCorrectionPlan('plan#1')),
  s('rollbackMemoryCorrectionPlan 以 POST 提交回滚请求到编码后的路径', 'POST', '/corrections/plans/plan%2F1/rollback', () => rollbackMemoryCorrectionPlan('plan/1', correctionRollbackPayload), { b: correctionRollbackPayload }),
])

// prettier-ignore
testApi('反馈修正', [
  s('getMemoryFeedbackCorrections 默认仅携带 limit=50', 'GET', '/feedback-corrections', () => getMemoryFeedbackCorrections(), { q: { limit: '50' } }),
  s('getMemoryFeedbackCorrections 把 rollbackStatus 映射为 rollback_status 并去除空白', 'GET', '/feedback-corrections', () => getMemoryFeedbackCorrections({ limit: 10, status: 'completed', rollbackStatus: ' rolled_back ', query: ' 咖啡 ' }), { q: { limit: '10', status: 'completed', rollback_status: 'rolled_back', query: '咖啡' } }),
  s('getMemoryFeedbackCorrection 按任务 ID 拼接路径', 'GET', '/feedback-corrections/42', () => getMemoryFeedbackCorrection(42), { same: { success: true, task: null } }),
  s('rollbackMemoryFeedbackCorrection 以 POST 提交回滚请求体', 'POST', '/feedback-corrections/42/rollback', () => rollbackMemoryFeedbackCorrection(42, feedbackRollbackPayload), { b: feedbackRollbackPayload }),
])

// prettier-ignore
testApi('来源与时间线', [
  s('getMemorySources 以 GET 读取来源列表', 'GET', '/sources', () => getMemorySources(), { same: { success: true, items: [], count: 0 } }),
  s('getMemoryTimeline 默认仅携带 chat_id 与 limit=100', 'GET', '/timeline', () => getMemoryTimeline({ chatId: 'chat-1' }), { q: { chat_id: 'chat-1', limit: '100' } }),
  s('getMemoryTimeline 追加时间范围并清洗 types（去空白、丢弃空项）', 'GET', '/timeline', () => getMemoryTimeline({ chatId: 'chat-1', timeStart: 1700000000, timeEnd: 1700003600, types: [' paragraph ', '  ', 'episode'], limit: 30 }), { qi: { time_start: '1700000000', time_end: '1700003600', types: 'paragraph,episode', limit: '30' } }),
  s('getMemoryTimeline types 全为空白时不追加 types 参数', 'GET', '/timeline', () => getMemoryTimeline({ chatId: 'chat-1', types: ['  ', ''] }), { qa: ['types'] }),
])

// prettier-ignore
testApi('情景记忆', [
  s('getMemoryEpisodes 默认参数全部以空字符串占位且 limit=20', 'GET', '/episodes', () => getMemoryEpisodes(), { q: { query: '', limit: '20', source: '', person_id: '', platform: '', user_id: '' } }),
  s('getMemoryEpisodes 有时间范围时追加 time_start/time_end', 'GET', '/episodes', () => getMemoryEpisodes({ query: '旅行', personId: 'p1', timeStart: 100, timeEnd: 200 }), { qi: { query: '旅行', person_id: 'p1', time_start: '100', time_end: '200' } }),
  s('getMemoryEpisode 对情景 ID 做 URL 编码', 'GET', '/episodes/ep%2001', () => getMemoryEpisode('ep 01')),
  s('rebuildMemoryEpisodes 以 POST 提交重建范围', 'POST', '/episodes/rebuild', () => rebuildMemoryEpisodes({ all: true }), { b: { all: true } }),
  s('getMemoryEpisodeStatus 默认 limit=20', 'GET', '/episodes/status', () => getMemoryEpisodeStatus(), { q: { limit: '20' } }),
  s('processMemoryEpisodePending 以 POST 提交处理参数', 'POST', '/episodes/process-pending', () => processMemoryEpisodePending({ limit: 5, max_retry: 2 }), { b: { limit: 5, max_retry: 2 } }),
])

// prettier-ignore
testApi('人物画像', [
  s('getMemoryProfiles 默认 limit=50', 'GET', '/profiles', () => getMemoryProfiles(), { q: { limit: '50' } }),
  s('searchMemoryProfiles 把驼峰选项映射为下划线参数并以空串补位', 'GET', '/profiles/search', () => searchMemoryProfiles({ personKeyword: '麦麦', platform: 'qq' }), { q: { person_id: '', person_keyword: '麦麦', platform: 'qq', user_id: '', limit: '50' } }),
  s('queryMemoryProfile 默认 limit=12 且 force_refresh=false', 'GET', '/profiles/query', () => queryMemoryProfile({ personId: 'p1' }), { qi: { person_id: 'p1', limit: '12', force_refresh: 'false' } }),
  s('queryMemoryProfile forceRefresh=true 时序列化为字符串 true', 'GET', '/profiles/query', () => queryMemoryProfile({ personKeyword: '张三', forceRefresh: true }), { qi: { force_refresh: 'true' } }),
  s('setMemoryProfileOverride 以 POST 提交人工覆写内容', 'POST', '/profiles/override', () => setMemoryProfileOverride(profileOverridePayload), { b: profileOverridePayload }),
  s('deleteMemoryProfileOverride 以 DELETE 删除编码后的人物覆写', 'DELETE', '/profiles/override/p%2F1', () => deleteMemoryProfileOverride('p/1')),
  s('getMemoryProfileAliases 按 person_id 编码路径', 'GET', '/profiles/p%2F1/aliases', () => getMemoryProfileAliases('p/1')),
  s('setMemoryProfileAliases 提交完整集合且请求体不含 person_id', 'PUT', '/profiles/p%2F1/aliases', () => setMemoryProfileAliases(aliasPayload), { b: aliasBody }),
  s('deleteMemoryProfileAliases 按 person_id 编码路径', 'DELETE', '/profiles/p%2F1/aliases', () => deleteMemoryProfileAliases('p/1')),
  s('getMemoryProfileEvidence 路径编码 personId 且默认 limit=12、force_refresh=false', 'GET', '/profiles/p%201/evidence', () => getMemoryProfileEvidence({ personId: 'p 1' }), { q: { limit: '12', force_refresh: 'false' } }),
  s('correctMemoryProfileEvidence 缺省字段回填默认值且请求体不含 person_id', 'POST', '/profiles/p1/evidence/correct', () => correctMemoryProfileEvidence({ person_id: 'p1', evidence_type: 'paragraph', hash: 'h1' }), { b: { evidence_type: 'paragraph', hash: 'h1', requested_by: 'knowledge_base', reason: 'profile_evidence_correction', refresh: true, limit: 12 }, ba: ['person_id'] }),
  s('correctMemoryProfileEvidence 显式字段覆盖默认值', 'POST', '/profiles/p1/evidence/correct', () => correctMemoryProfileEvidence({ person_id: 'p1', evidence_type: 'relation', hash: 'h2', requested_by: 'webui', reason: '证据有误', refresh: false, limit: 3 }), { b: { evidence_type: 'relation', hash: 'h2', requested_by: 'webui', reason: '证据有误', refresh: false, limit: 3 } }),
])

// prettier-ignore
testApi('记忆维护', [
  s('getMemoryRecycleBin 默认 limit=50', 'GET', '/maintenance/recycle-bin', () => getMemoryRecycleBin(), { q: { limit: '50' } }),
  s('restoreMaintainedMemory 以 POST 提交 target 到 /api/webui/memory/maintenance/restore', 'POST', '/maintenance/restore', () => restoreMaintainedMemory('relation:hash-1'), { b: { target: 'relation:hash-1' } }),
  s('reinforceMemory 以 POST 提交 target 到 /api/webui/memory/maintenance/reinforce', 'POST', '/maintenance/reinforce', () => reinforceMemory('relation:hash-1'), { b: { target: 'relation:hash-1' } }),
  s('freezeMemory 以 POST 提交 target 到 /api/webui/memory/maintenance/freeze', 'POST', '/maintenance/freeze', () => freezeMemory('relation:hash-1'), { b: { target: 'relation:hash-1' } }),
  s('protectMemory 未传 hours 时请求体不含 hours 键', 'POST', '/maintenance/protect', () => protectMemory('t1'), { b: { target: 't1' }, ba: ['hours'] }),
  s('protectMemory 传入 hours=0 时也会携带（不能被当作缺省丢弃）', 'POST', '/maintenance/protect', () => protectMemory('t1', 0), { b: { target: 't1', hours: 0 } }),
])

// prettier-ignore
testApi('运行时状态', [
  s('getMemoryRuntimeConfig 以 GET 读取运行时配置', 'GET', '/runtime/config', () => getMemoryRuntimeConfig(), { same: { success: true, runtime_ready: true } }),
  s('refreshMemoryRuntimeSelfCheck 以 POST 触发自检且不带请求体', 'POST', '/runtime/self-check/refresh', () => refreshMemoryRuntimeSelfCheck()),
  s('rebuildMemoryRuntimeVectors 缺省时提交空对象请求体', 'POST', '/runtime/vectors/rebuild', () => rebuildMemoryRuntimeVectors(), { b: {} }),
  s('rebuildMemoryRuntimeVectors 透传重建参数', 'POST', '/runtime/vectors/rebuild', () => rebuildMemoryRuntimeVectors({ dry_run: true, batch_size: 64, include_relations: null }), { b: { dry_run: true, batch_size: 64, include_relations: null } }),
])

// prettier-ignore
testApi('记忆配置', [
  s('getMemoryConfigSchema 以 GET 读取 schema', 'GET', '/config/schema', () => getMemoryConfigSchema()),
  s('getMemoryConfig 以 GET 读取配置', 'GET', '/config', () => getMemoryConfig()),
  s('getMemoryConfigRaw 以 GET 读取原文', 'GET', '/config/raw', () => getMemoryConfigRaw()),
  s('updateMemoryConfig 以 PUT 提交包装后的 config 对象', 'PUT', '/config', () => updateMemoryConfig({ auto_save: true }), { b: { config: { auto_save: true } } }),
  s('updateMemoryConfigRaw 以 PUT 提交原文字符串', 'PUT', '/config/raw', () => updateMemoryConfigRaw('auto_save = true'), { b: { config: 'auto_save = true' } }),
  s('updateMemoryConfigRaw 配置非法时向上抛出 ApiError', 'PUT', '/config/raw', () => updateMemoryConfigRaw('==='), { reject: ['配置格式错误', 400, true] }),
])

// prettier-ignore
testApi('记忆导入', [
  s('getMemoryImportGuide 以 GET 读取 /api/webui/memory/import/guide', 'GET', '/import/guide', () => getMemoryImportGuide(), { same: importMetaResponse }),
  s('getMemoryImportSettings 以 GET 读取 /api/webui/memory/import/settings', 'GET', '/import/settings', () => getMemoryImportSettings(), { same: importMetaResponse }),
  s('getMemoryImportPathAliases 以 GET 读取 /api/webui/memory/import/path-aliases', 'GET', '/import/path-aliases', () => getMemoryImportPathAliases(), { same: importMetaResponse }),
  s('getMemoryImportChatTargets 以 GET 读取 /api/webui/memory/import/chat-targets', 'GET', '/import/chat-targets', () => getMemoryImportChatTargets(), { same: importMetaResponse }),
  s('resolveMemoryImportPath 以 POST 提交路径解析请求', 'POST', '/import/resolve-path', () => resolveMemoryImportPath(resolvePathPayload), { b: resolvePathPayload }),
  s('getMemoryImportTasks 默认 limit=20', 'GET', '/import/tasks', () => getMemoryImportTasks(), { q: { limit: '20' } }),
  s('getMemoryImportTask 编码任务 ID 且默认不含分块', 'GET', '/import/tasks/task%201', () => getMemoryImportTask('task 1'), { q: { include_chunks: 'false' } }),
  s('getMemoryImportTask includeChunks=true 时序列化为字符串 true', 'GET', '/import/tasks/t1', () => getMemoryImportTask('t1', true), { q: { include_chunks: 'true' } }),
  s('getMemoryImportTaskChunks 编码任务/文件 ID 且默认 offset=0、limit=50', 'GET', '/import/tasks/t1/chunks/f%2F1', () => getMemoryImportTaskChunks('t1', 'f/1'), { q: { offset: '0', limit: '50' } }),
  s('createMemoryUploadImport 以 FormData 携带全部文件与 payload_json', 'POST', '/import/upload', () => createMemoryUploadImport([new File(['第一段'], 'a.txt', { type: 'text/plain' }), new File(['第二段'], 'b.txt', { type: 'text/plain' })], uploadPayload), { form: { files: ['a.txt', 'b.txt'], payload: uploadPayload } }),
  s('createMemoryUploadImport 文件超限时向上抛出 ApiError', 'POST', '/import/upload', () => createMemoryUploadImport([], {}), { reject: ['文件过大', 413] }),
  s('createMemoryPasteImport 以 POST 提交 payload 到 /api/webui/memory/import/paste', 'POST', '/import/paste', () => createMemoryPasteImport(importCreatePayload), importPost),
  s('createMemoryRawScanImport 以 POST 提交 payload 到 /api/webui/memory/import/raw-scan', 'POST', '/import/raw-scan', () => createMemoryRawScanImport(importCreatePayload), importPost),
  s('createMemoryLpmmOpenieImport 以 POST 提交 payload 到 /api/webui/memory/import/lpmm-openie', 'POST', '/import/lpmm-openie', () => createMemoryLpmmOpenieImport(importCreatePayload), importPost),
  s('createMemoryLpmmConvertImport 以 POST 提交 payload 到 /api/webui/memory/import/lpmm-convert', 'POST', '/import/lpmm-convert', () => createMemoryLpmmConvertImport(importCreatePayload), importPost),
  s('createMemoryTemporalBackfillImport 以 POST 提交 payload 到 /api/webui/memory/import/temporal-backfill', 'POST', '/import/temporal-backfill', () => createMemoryTemporalBackfillImport(importCreatePayload), importPost),
  s('createMemoryMaibotMigrationImport 以 POST 提交 payload 到 /api/webui/memory/import/maibot-migration', 'POST', '/import/maibot-migration', () => createMemoryMaibotMigrationImport(importCreatePayload), importPost),
  s('cancelMemoryImportTask 以 POST 请求编码后的取消路径且不带请求体', 'POST', '/import/tasks/t%231/cancel', () => cancelMemoryImportTask('t#1')),
  s('retryMemoryImportTask 缺省时提交空对象', 'POST', '/import/tasks/t1/retry', () => retryMemoryImportTask('t1'), { b: {} }),
  s('retryMemoryImportTask 带 overrides 时原样透传', 'POST', '/import/tasks/t1/retry', () => retryMemoryImportTask('t1', { overrides: { chunk_concurrency: 4 } }), { b: { overrides: { chunk_concurrency: 4 } } }),
])

// prettier-ignore
testApi('检索调参', [
  s('getMemoryTuningProfile 以 GET 读取调参画像', 'GET', '/retrieval_tuning/profile', () => getMemoryTuningProfile(), { same: { success: true, profile: {} } }),
  s('getMemoryTuningTasks 默认 limit=20', 'GET', '/retrieval_tuning/tasks', () => getMemoryTuningTasks(), { q: { limit: '20' } }),
  s('createMemoryTuningTask 以 POST 提交任务参数', 'POST', '/retrieval_tuning/tasks', () => createMemoryTuningTask(tuningCreatePayload), { b: tuningCreatePayload }),
  s('applyBestMemoryTuningProfile 缺省时提交空对象到编码后的路径', 'POST', '/retrieval_tuning/tasks/task%2F9/apply-best', () => applyBestMemoryTuningProfile('task/9'), { b: {} }),
  s('applyBestMemoryTuningProfile 透传 persist/validate 参数', 'POST', '/retrieval_tuning/tasks/t1/apply-best', () => applyBestMemoryTuningProfile('t1', { persist: true, validate: false }), { b: { persist: true, validate: false } }),
  s('getMemoryTuningReport 默认 format=md', 'GET', '/retrieval_tuning/tasks/t1/report', () => getMemoryTuningReport('t1'), { q: { format: 'md' } }),
  s('getMemoryTuningReport 可切换为 json', 'GET', '/retrieval_tuning/tasks/t%201/report', () => getMemoryTuningReport('t 1', 'json'), { q: { format: 'json' } }),
])
