import { useEffect, useMemo, useState } from 'react'

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

import { Alert, AlertDescription } from '@/components/ui/alert'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { DraftNumberInput } from '@/components/ui/draft-number-input'
import { Input } from '@/components/ui/input'
import { KeyValueEditor } from '@/components/ui/key-value-editor'
import { ScrollArea } from '@/components/ui/scroll-area'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { Switch } from '@/components/ui/switch'
import { Textarea } from '@/components/ui/textarea'
import { ThinkingIllustration } from '@/components/ui/thinking-illustration'
import { DynamicConfigForm } from '@/components/dynamic-form'
import { useTheme } from '@/components/use-theme'
import { useToast } from '@/hooks/use-toast'
import { getBotConfig, getBotConfigSchema, updateBotConfigSection } from '@/lib/config-api'
import { fieldHooks } from '@/lib/field-hooks'
import type { FieldHookComponent } from '@/lib/field-hooks'
import { ApiError } from '@/lib/http'
import { generateId } from '@/lib/id'
import {
  getMCPStatus,
  testMCPConnection,
  type MCPConnectionTestResponse,
  type MCPStatusResponse,
} from '@/lib/mcp-api'
import type { ConfigSchema } from '@/types/config-schema'
import {
  AlertCircle,
  ArrowLeft,
  CheckCircle2,
  ChevronRight,
  Copy,
  Info,
  Loader2,
  Plus,
  RefreshCw,
  Save,
  Server,
  Settings2,
  TestTube2,
  Trash2,
} from 'lucide-react'

type ConfigSectionData = Record<string, unknown>
type MCPTransport = 'stdio' | 'streamable_http' | 'sse'

interface MCPAuthorization {
  mode: 'none' | 'bearer'
  bearer_token: string
}

interface MCPServerConfig {
  name: string
  enabled: boolean
  transport: MCPTransport
  command: string
  args: string[]
  env: Record<string, unknown>
  url: string
  headers: Record<string, unknown>
  http_timeout_seconds: number
  read_timeout_seconds: number
  authorization: MCPAuthorization
}

type MCPServerDraft = Partial<Omit<MCPServerConfig, 'authorization'>> & {
  _uuid: string
  authorization?: Partial<MCPAuthorization>
}
type MCPSection = ConfigSectionData & {
  servers: MCPServerDraft[]
  client?: { roots?: { items?: MCPRootConfig[] } }
}
type MCPSnapshot = { mcp: MCPSection; revision: string }
type MCPDraft = { base: MCPSnapshot; mcp: MCPSection }

interface MCPRootConfig {
  enabled?: boolean
  uri?: string
  name?: string
}

const DEFAULT_MCP_SERVER: MCPServerConfig = {
  name: '',
  enabled: true,
  transport: 'stdio',
  command: '',
  args: [],
  env: {},
  url: '',
  headers: {},
  http_timeout_seconds: 30,
  read_timeout_seconds: 300,
  authorization: {
    mode: 'none',
    bearer_token: '',
  },
}

function isRecord(value: unknown): value is ConfigSectionData {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

// TOML 允许省略有默认值的字段。只在展示和校验时补齐，保留原始草稿。
function serverFields(server: MCPServerDraft) {
  return {
    ...DEFAULT_MCP_SERVER,
    ...server,
    authorization: { ...DEFAULT_MCP_SERVER.authorization, ...server.authorization },
  }
}

function readMCPServer(value: unknown, index: number): MCPServerDraft {
  const path = `mcp.servers[${index}]`
  if (!isRecord(value)) throw new Error(`${path} 必须是对象`)
  if (value.authorization !== undefined && !isRecord(value.authorization)) {
    throw new Error(`${path}.authorization 必须是对象`)
  }
  const draft = { ...value, _uuid: generateId() }
  const server = serverFields(draft)
  if (!['stdio', 'streamable_http', 'sse'].includes(server.transport)) {
    throw new Error(`${path}.transport 不支持该传输方式`)
  }
  if (!['none', 'bearer'].includes(server.authorization.mode)) {
    throw new Error(`${path}.authorization.mode 不支持该认证方式`)
  }
  if (
    typeof server.name !== 'string' ||
    typeof server.enabled !== 'boolean' ||
    typeof server.command !== 'string' ||
    typeof server.url !== 'string' ||
    typeof server.authorization.bearer_token !== 'string' ||
    typeof server.http_timeout_seconds !== 'number' ||
    typeof server.read_timeout_seconds !== 'number'
  ) {
    throw new Error(`${path} 字段类型错误，请检查 MCP 服务配置`)
  }
  if (!Array.isArray(server.args) || server.args.some((arg) => typeof arg !== 'string')) {
    throw new Error(`${path}.args 必须是字符串数组`)
  }
  if (!isRecord(server.env) || !isRecord(server.headers)) {
    throw new Error(`${path} 的 env 和 headers 必须是对象`)
  }
  return draft
}

const MCP_CONFIG_KEY = ['mcp-settings', 'config'] as const

async function loadMCPConfig(): Promise<MCPSnapshot> {
  const { mcp, _section_revisions } = await getBotConfig()
  const revision = _section_revisions?.mcp
  if (!isRecord(mcp) || !revision) {
    throw new Error('缺少 MCP 配置或版本，请重新加载')
  }
  const { servers = [], client = {} } = mcp
  if (mcp.enable !== undefined && typeof mcp.enable !== 'boolean') {
    throw new Error('mcp.enable 必须是布尔值')
  }
  if (!Array.isArray(servers)) throw new Error('mcp.servers 必须是数组')
  if (!isRecord(client)) throw new Error('mcp.client 必须是对象')
  const { roots = {} } = client
  if (!isRecord(roots)) throw new Error('mcp.client.roots 必须是对象')
  const { items = [] } = roots
  if (!Array.isArray(items)) throw new Error('mcp.client.roots.items 必须是数组')
  items.forEach((root, index) => {
    if (
      !isRecord(root) ||
      (root.enabled !== undefined && typeof root.enabled !== 'boolean') ||
      (root.uri !== undefined && typeof root.uri !== 'string') ||
      (root.name !== undefined && typeof root.name !== 'string')
    ) {
      throw new Error(`mcp.client.roots.items[${index}] 格式错误`)
    }
  })
  return { mcp: { ...mcp, servers: servers.map(readMCPServer) }, revision }
}

// 分节接口递归合并对象，数组仅在内容变化时整项替换。
function changedFields(before: ConfigSectionData, after: ConfigSectionData): ConfigSectionData {
  const changes: ConfigSectionData = {}
  for (const [key, value] of Object.entries(after)) {
    const previous = before[key]
    if (previous === value) continue
    if (isRecord(value) && isRecord(previous)) {
      const nested = changedFields(previous, value)
      if (Object.keys(nested).length) changes[key] = nested
    } else if (!Array.isArray(value) || JSON.stringify(value) !== JSON.stringify(previous)) {
      changes[key] = value
    }
  }
  return changes
}

function validateMCPServer(
  server: MCPServerConfig,
  servers: MCPServerDraft[],
  index: number,
  includeDisabled = false
): string[] {
  const errors: string[] = []
  if (server.http_timeout_seconds <= 0 || server.read_timeout_seconds <= 0) {
    errors.push('超时时间必须大于 0')
  }
  for (const [label, map] of [
    ['环境变量', server.env],
    ['请求 Headers', server.headers],
  ] as const) {
    if (
      Object.values(map).some((value) => typeof value !== 'string' && typeof value !== 'number')
    ) {
      errors.push(`${label}必须使用字符串或数字作为值`)
    }
  }
  if (!server.enabled && !includeDisabled) return errors
  const name = server.name.trim()
  if (!name) {
    errors.push('请填写服务名称')
  } else if (
    servers.some(
      (item, itemIndex) =>
        itemIndex !== index && item.enabled !== false && item.name?.trim() === name
    )
  ) {
    errors.push('服务名称必须唯一')
  }

  if (server.transport === 'stdio' && !server.command.trim()) {
    errors.push('stdio 模式必须填写启动命令')
  }
  if (server.transport !== 'stdio') {
    if (!server.url.trim()) {
      errors.push('远程传输必须填写服务 URL')
    } else {
      try {
        const url = new URL(server.url)
        if (!['http:', 'https:'].includes(url.protocol)) {
          errors.push('服务 URL 必须使用 http 或 https')
        }
      } catch {
        errors.push('服务 URL 格式不正确')
      }
    }
  }
  if (server.authorization.mode === 'bearer' && !server.authorization.bearer_token.trim()) {
    errors.push('Bearer 认证必须填写 Token')
  }
  return errors
}

const MCPRootItemsEditor: FieldHookComponent = ({ value, onChange }) => {
  const roots = (value ?? []) as MCPRootConfig[]

  const updateRoot = (index: number, patch: Partial<MCPRootConfig>) => {
    onChange?.(roots.map((root, rootIndex) => (rootIndex === index ? { ...root, ...patch } : root)))
  }

  return (
    <div className="space-y-3">
      <div className="flex items-center justify-between gap-3">
        <div>
          <p className="text-sm font-medium">允许访问的 Roots</p>
          <p className="text-muted-foreground text-xs">只向 MCP 服务暴露确实需要访问的目录。</p>
        </div>
        <Button
          type="button"
          size="sm"
          variant="outline"
          onClick={() => onChange?.([...roots, { enabled: false, uri: '', name: '' }])}
        >
          <Plus className="mr-1 h-4 w-4" />
          添加 Root
        </Button>
      </div>
      {roots.length === 0 ? (
        <div className="text-muted-foreground rounded-md border border-dashed p-4 text-center text-xs">
          尚未暴露任何 Root。
        </div>
      ) : (
        roots.map(({ enabled = true, name = '', uri = '' }, index) => (
          <div
            key={`${uri}-${index}`}
            className="bg-muted/20 grid gap-2 rounded-md border p-3 md:grid-cols-[auto_1fr_1fr_auto]"
          >
            <Switch
              checked={enabled}
              onCheckedChange={(enabled) => updateRoot(index, { enabled })}
              aria-label={`启用 Root ${index + 1}`}
            />
            <Input
              value={name}
              onChange={(event) => updateRoot(index, { name: event.target.value })}
              placeholder="显示名称，例如 project"
            />
            <Input
              value={uri}
              onChange={(event) => updateRoot(index, { uri: event.target.value })}
              placeholder="file:///path/to/project"
              aria-invalid={enabled && !uri.trim()}
            />
            <Button
              type="button"
              size="icon"
              variant="ghost"
              className="text-destructive hover:text-destructive"
              onClick={() => onChange?.(roots.filter((_, rootIndex) => rootIndex !== index))}
              title="删除 Root"
            >
              <Trash2 className="h-4 w-4" />
            </Button>
            {enabled && !uri.trim() && (
              <p className="text-destructive text-xs md:col-start-3">启用的 Root 必须填写 URI</p>
            )}
          </div>
        ))
      )}
    </div>
  )
}

function updateNestedValue(
  target: ConfigSectionData = {},
  [key, ...rest]: string[],
  value: unknown
): ConfigSectionData {
  return {
    ...target,
    [key]: rest.length ? updateNestedValue(target[key] as ConfigSectionData, rest, value) : value,
  }
}

function MCPServersBlockEditor({
  servers,
  onChange,
  runtimeStatus,
}: {
  servers: MCPServerDraft[]
  onChange: (servers: MCPServerDraft[]) => void
  runtimeStatus?: MCPStatusResponse
}) {
  type TestState = { testing: boolean; result?: MCPConnectionTestResponse; error?: string }
  const [testStates, setTestStates] = useState<Record<string, TestState>>({})

  const clearTest = (key: string) => {
    if (testStates[key]) {
      setTestStates(({ [key]: _removed, ...remaining }) => remaining)
    }
  }

  const updateServer = (index: number, patch: Partial<MCPServerDraft>) => {
    clearTest(servers[index]._uuid)
    onChange(
      servers.map((server, serverIndex) =>
        serverIndex === index ? { ...server, ...patch } : server
      )
    )
  }

  const updateAuthorization = (index: number, patch: Partial<MCPAuthorization>) => {
    updateServer(index, { authorization: { ...servers[index].authorization, ...patch } })
  }

  const addServer = () => {
    onChange([
      ...servers,
      {
        ...DEFAULT_MCP_SERVER,
        _uuid: generateId(),
        name: `mcp-server-${servers.length + 1}`,
      },
    ])
  }

  const duplicateServer = (index: number) => {
    const server = servers[index]
    const nextServer = {
      ...server,
      _uuid: generateId(),
      name: `${server.name || 'mcp-server'}-copy`,
    }
    onChange([...servers.slice(0, index + 1), nextServer, ...servers.slice(index + 1)])
  }

  const removeServer = (index: number) => {
    clearTest(servers[index]._uuid)
    onChange(servers.filter((_, serverIndex) => serverIndex !== index))
  }

  const testServer = async ({ _uuid: key, ...payload }: ReturnType<typeof serverFields>) => {
    const pending = { testing: true }
    setTestStates((current) => ({ ...current, [key]: pending }))
    let outcome: TestState
    try {
      // 连接测试直接接收字符串映射，配置分节接口会自行转换数字。
      for (const field of ['env', 'headers'] as const) {
        payload[field] = Object.fromEntries(
          Object.entries(payload[field]).map(([name, value]) => [name, String(value)])
        )
      }
      outcome = { testing: false, result: await testMCPConnection(payload) }
    } catch (error) {
      outcome = { testing: false, error: error instanceof Error ? error.message : '连接测试失败' }
    }
    // 编辑、删除或重新测试后，迟到的结果不再属于当前配置。
    setTestStates((current) =>
      current[key] === pending ? { ...current, [key]: outcome } : current
    )
  }

  return (
    <Card>
      <CardHeader className="space-y-3">
        <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
          <div className="space-y-1">
            <div className="flex items-center gap-2">
              <Server className="text-muted-foreground h-5 w-5" />
              <CardTitle className="text-lg">MCP 服务</CardTitle>
              <Badge variant="secondary" className="text-xs">
                {servers.length} 个
              </Badge>
            </div>
            <CardDescription>连接本地或远程工具服务，保存后即可供麦麦调用。</CardDescription>
          </div>
          <Button type="button" size="sm" onClick={addServer}>
            <Plus className="mr-1 h-4 w-4" />
            添加服务
          </Button>
        </div>
      </CardHeader>
      <CardContent className="space-y-3">
        {servers.length === 0 ? (
          <div className="bg-muted/20 text-muted-foreground rounded-lg border border-dashed px-4 py-8 text-center text-sm">
            尚未配置 MCP 服务。添加一个服务后，MaiSaka 可以调用它暴露的工具。
          </div>
        ) : (
          servers.map((draft, index) => {
            const server = serverFields(draft)
            const key = server._uuid
            const errors = validateMCPServer(server, servers, index)
            const testErrors = server.enabled
              ? errors
              : validateMCPServer(server, servers, index, true)
            const testState = testStates[key]
            const currentStatus = runtimeStatus?.servers.find((item) => item.name === server.name)

            return (
              <div
                key={key}
                className="border-border/60 bg-muted/20 space-y-4 rounded-md border p-4"
              >
                <div className="space-y-3">
                  <div className="flex flex-col gap-3 md:flex-row md:items-center md:justify-between">
                    <div className="flex min-w-0 flex-1 items-center gap-3">
                      <Switch
                        checked={server.enabled}
                        onCheckedChange={(enabled) => updateServer(index, { enabled })}
                      />
                      <div className="min-w-0 flex-1">
                        <Input
                          value={server.name}
                          onChange={(event) => updateServer(index, { name: event.target.value })}
                          placeholder="服务名称，必须唯一"
                          className="h-8 font-medium"
                        />
                      </div>
                      <Badge
                        variant={server.enabled ? 'default' : 'secondary'}
                        className="shrink-0 text-xs"
                      >
                        {server.enabled ? '启用' : '禁用'}
                      </Badge>
                      {currentStatus && (
                        <Badge
                          variant={currentStatus.connected ? 'secondary' : 'destructive'}
                          className="shrink-0 text-xs"
                          title={currentStatus.error || undefined}
                        >
                          {currentStatus.connected
                            ? `已连接 · ${currentStatus.tool_count} 工具`
                            : '连接异常'}
                        </Badge>
                      )}
                    </div>
                    <div className="flex shrink-0 items-center gap-2">
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        disabled={testState?.testing || testErrors.length > 0}
                        onClick={() => void testServer(server)}
                        title={testErrors[0] || '测试连接并发现工具'}
                      >
                        {testState?.testing ? (
                          <Loader2 className="mr-1 h-4 w-4 animate-spin" />
                        ) : (
                          <TestTube2 className="mr-1 h-4 w-4" />
                        )}
                        测试
                      </Button>
                      <Button
                        type="button"
                        variant="ghost"
                        size="icon"
                        className="h-8 w-8"
                        onClick={() => duplicateServer(index)}
                        title="复制服务"
                      >
                        <Copy className="h-4 w-4" />
                      </Button>
                      <Button
                        type="button"
                        variant="ghost"
                        size="icon"
                        className="text-destructive hover:text-destructive h-8 w-8"
                        onClick={() => removeServer(index)}
                        title="删除服务"
                      >
                        <Trash2 className="h-4 w-4" />
                      </Button>
                    </div>
                  </div>
                </div>
                <div className="space-y-4">
                  <div className="grid gap-3 md:grid-cols-[12rem_1fr]">
                    <div className="space-y-1.5">
                      <span className="text-muted-foreground text-xs font-medium">传输方式</span>
                      <Select
                        value={server.transport}
                        onValueChange={(transport) =>
                          updateServer(index, { transport: transport as MCPTransport })
                        }
                      >
                        <SelectTrigger>
                          <SelectValue />
                        </SelectTrigger>
                        <SelectContent>
                          <SelectItem value="stdio">本地命令（stdio）</SelectItem>
                          <SelectItem value="streamable_http">远程 HTTP</SelectItem>
                          <SelectItem value="sse">旧版 SSE</SelectItem>
                        </SelectContent>
                      </Select>
                    </div>
                    {server.transport === 'stdio' ? (
                      <div className="space-y-1.5">
                        <span className="text-muted-foreground text-xs font-medium">启动命令</span>
                        <Input
                          value={server.command}
                          onChange={(event) => updateServer(index, { command: event.target.value })}
                          placeholder="例如 uvx、npx、python"
                        />
                      </div>
                    ) : (
                      <div className="space-y-1.5">
                        <span className="text-muted-foreground text-xs font-medium">服务 URL</span>
                        <Input
                          value={server.url}
                          onChange={(event) => updateServer(index, { url: event.target.value })}
                          placeholder="https://example.com/mcp"
                        />
                      </div>
                    )}
                  </div>

                  {server.transport === 'stdio' ? (
                    <div className="grid gap-3 lg:grid-cols-2">
                      <div className="space-y-1.5">
                        <span className="text-muted-foreground text-xs font-medium">命令参数</span>
                        <Textarea
                          value={server.args.join('\n')}
                          onChange={(event) =>
                            updateServer(index, {
                              args: event.target.value
                                .split('\n')
                                .map((line) => line.trim())
                                .filter((line) => line.length > 0),
                            })
                          }
                          rows={4}
                          placeholder="每行一个参数"
                        />
                      </div>
                      <div className="space-y-1.5">
                        <span className="text-muted-foreground text-xs font-medium">环境变量</span>
                        <KeyValueEditor
                          value={server.env}
                          onChange={(env) => updateServer(index, { env })}
                        />
                      </div>
                    </div>
                  ) : (
                    <div className="space-y-3">
                      <div className="grid gap-3 md:grid-cols-2">
                        <div className="space-y-1.5">
                          <span className="text-muted-foreground text-xs font-medium">
                            认证模式
                          </span>
                          <Select
                            value={server.authorization.mode}
                            onValueChange={(mode) =>
                              updateAuthorization(index, { mode: mode as MCPAuthorization['mode'] })
                            }
                          >
                            <SelectTrigger>
                              <SelectValue />
                            </SelectTrigger>
                            <SelectContent>
                              <SelectItem value="none">none</SelectItem>
                              <SelectItem value="bearer">bearer</SelectItem>
                            </SelectContent>
                          </Select>
                        </div>
                        {server.authorization.mode === 'bearer' && (
                          <div className="space-y-1.5">
                            <span className="text-muted-foreground text-xs font-medium">
                              Bearer Token
                            </span>
                            <Input
                              type="password"
                              value={server.authorization.bearer_token}
                              onChange={(event) =>
                                updateAuthorization(index, { bearer_token: event.target.value })
                              }
                              placeholder="HTTP Bearer Token"
                            />
                          </div>
                        )}
                      </div>
                      <div className="space-y-1.5">
                        <span className="text-muted-foreground text-xs font-medium">
                          请求 Headers
                        </span>
                        <KeyValueEditor
                          value={server.headers}
                          onChange={(headers) => updateServer(index, { headers })}
                        />
                      </div>
                    </div>
                  )}

                  <div
                    className={`grid gap-3 ${server.transport === 'stdio' ? '' : 'md:grid-cols-2'}`}
                  >
                    {server.transport !== 'stdio' && (
                      <div className="space-y-1.5">
                        <span className="text-muted-foreground text-xs font-medium">
                          HTTP 请求超时（秒）
                        </span>
                        <DraftNumberInput
                          min={0.1}
                          step={0.1}
                          value={server.http_timeout_seconds}
                          onValueChange={(http_timeout_seconds) =>
                            updateServer(index, { http_timeout_seconds })
                          }
                        />
                      </div>
                    )}
                    <div className="space-y-1.5">
                      <span className="text-muted-foreground text-xs font-medium">
                        会话读取超时（秒）
                      </span>
                      <DraftNumberInput
                        min={0.1}
                        step={0.1}
                        value={server.read_timeout_seconds}
                        onValueChange={(read_timeout_seconds) =>
                          updateServer(index, { read_timeout_seconds })
                        }
                      />
                    </div>
                  </div>

                  {errors.length > 0 && (
                    <div className="border-destructive/40 bg-destructive/5 text-destructive rounded-md border px-3 py-2 text-xs">
                      {errors.join('；')}
                    </div>
                  )}

                  {(testState?.result || testState?.error) && (
                    <div
                      className={`rounded-md border px-3 py-2 text-xs ${
                        testState.result?.success
                          ? 'border-emerald-500/40 bg-emerald-500/5 text-emerald-700 dark:text-emerald-300'
                          : 'border-destructive/40 bg-destructive/5 text-destructive'
                      }`}
                    >
                      {testState.result?.success ? (
                        <div className="space-y-1">
                          <div className="flex items-center gap-1 font-medium">
                            <CheckCircle2 className="h-4 w-4" />
                            连接成功
                            {testState.result.protocol_version &&
                              ` · 协议 ${testState.result.protocol_version}`}
                            {` · 发现 ${testState.result.tools.length} 个工具`}
                          </div>
                          {testState.result.tools.length > 0 && (
                            <p className="text-muted-foreground">
                              {testState.result.tools
                                .map((tool) => tool.title || tool.name)
                                .join('、')}
                            </p>
                          )}
                        </div>
                      ) : (
                        <div className="flex items-center gap-1">
                          <AlertCircle className="h-4 w-4" />
                          {testState.result?.error || testState.error}
                        </div>
                      )}
                    </div>
                  )}
                </div>
              </div>
            )
          })
        )}
      </CardContent>
    </Card>
  )
}

export function MCPExtensionList({
  searchQuery,
  onEdit,
}: {
  searchQuery: string
  onEdit: () => void
}) {
  const { themeConfig } = useTheme()
  const config = useQuery({ queryKey: MCP_CONFIG_KEY, queryFn: loadMCPConfig })
  const status = useQuery({
    queryKey: ['mcp-status'],
    queryFn: getMCPStatus,
    refetchInterval: 5_000,
    refetchIntervalInBackground: false,
  })
  const mcp = config.data?.mcp
  const servers = mcp?.servers.map(serverFields) ?? []
  const query = searchQuery.trim().toLowerCase()
  const visible = servers.filter((server) =>
    `${server.name} MCP ${server.transport}`.toLowerCase().includes(query)
  )

  return (
    <section aria-labelledby="mcp-extension-heading">
      <div className="text-muted-foreground flex items-center justify-between gap-2 border-b px-2 pb-1.5 text-xs font-medium">
        <div className="text-muted-foreground flex items-center gap-2 text-xs font-medium">
          <span className="h-2 w-2 rounded-full bg-sky-500" aria-hidden="true" />
          <h2 id="mcp-extension-heading">MCP 服务</h2>
          <span>{servers.length}</span>
        </div>
        <Button variant="ghost" size="sm" onClick={onEdit}>
          <Settings2 className="mr-1 h-4 w-4" />
          管理服务
        </Button>
      </div>
      {config.isPending ? (
        <p className="text-muted-foreground px-2 py-4 text-sm">正在加载 MCP 服务…</p>
      ) : config.isError ? (
        <Alert variant="destructive">
          <AlertDescription>
            加载 MCP 配置失败：{config.error.message}
            <Button variant="ghost" size="sm" onClick={() => void config.refetch()}>
              重试
            </Button>
          </AlertDescription>
        </Alert>
      ) : visible.length === 0 ? (
        <p className="text-muted-foreground px-2 py-4 text-sm">
          {query ? '没有匹配的 MCP 服务' : '尚未添加 MCP 服务，点击「管理服务」连接更多工具。'}
        </p>
      ) : (
        <div className="divide-border/80 divide-y">
          {visible.map((server) => {
            const runtime = status.data?.servers.find((item) => item.name === server.name)
            const enabled = mcp?.enable !== false && server.enabled
            const statusLabel = !enabled
              ? '已禁用'
              : status.isError
                ? '状态获取失败'
                : runtime?.connected
                  ? '已连接'
                  : runtime?.error
                    ? '连接异常'
                    : '未连接'
            const dotClassName = !enabled
              ? 'bg-muted-foreground/45'
              : status.isError || runtime?.error
                ? 'bg-red-500'
                : runtime?.connected
                  ? 'bg-emerald-500'
                  : 'bg-slate-500'
            return (
              <div
                key={server._uuid}
                data-plugin-list-item="true"
                role="button"
                tabIndex={0}
                onClick={onEdit}
                onKeyDown={(event) => {
                  if (event.key === 'Enter' || event.key === ' ') {
                    event.preventDefault()
                    onEdit()
                  }
                }}
                className={`hover:bg-muted/55 focus-visible:bg-muted/55 relative flex cursor-pointer flex-col justify-between gap-2 py-2.5 transition-colors duration-150 ease-out focus-visible:outline-none sm:min-h-0 sm:flex-row sm:items-center sm:gap-3 sm:px-2 sm:py-3 ${!enabled ? 'opacity-70' : ''}`}
              >
                <div className="flex min-w-0 items-start gap-3 sm:items-center">
                  <span
                    className={`mt-4 flex-shrink-0 sm:mt-0 ${themeConfig.dashboardStyle === 'future-retro' ? 'h-12 w-2' : 'h-2.5 w-2.5 rounded-full'} ${dotClassName}`}
                    title={statusLabel}
                    aria-label={statusLabel}
                  />
                  <div className="flex w-12 flex-shrink-0 flex-col items-center gap-1 sm:w-10">
                    <div className="bg-muted flex h-12 w-12 items-center justify-center rounded-lg sm:h-10 sm:w-10">
                      <Server className="text-muted-foreground h-5 w-5" />
                    </div>
                    <span className="text-muted-foreground text-xs leading-none">MCP</span>
                  </div>
                  <div className="min-w-0 flex-1 space-y-2 sm:space-y-1">
                    <div className="flex min-w-0 flex-wrap items-center gap-2">
                      <h3 className="min-w-0 text-sm leading-snug font-medium break-words sm:truncate sm:text-base">
                        {server.name}
                      </h3>
                      <Badge variant="outline" className="flex-shrink-0 text-xs">
                        MCP
                      </Badge>
                      {enabled && (status.isError || runtime?.error) && (
                        <Badge variant="outline" className="text-destructive flex-shrink-0 text-xs">
                          {statusLabel}
                        </Badge>
                      )}
                    </div>
                    <p className="text-muted-foreground line-clamp-2 text-sm leading-relaxed sm:truncate sm:leading-normal">
                      {server.transport === 'stdio' ? '本地工具服务' : '远程工具服务'} ·{' '}
                      {server.transport}
                      {runtime?.connected ? ` · ${runtime.tool_count} 个工具` : ''}
                    </p>
                  </div>
                </div>
                <div className="flex items-center justify-end gap-2 border-t pt-2 sm:flex-shrink-0 sm:border-t-0 sm:pt-0">
                  <span className="text-muted-foreground text-xs">{statusLabel}</span>
                  <ChevronRight className="text-muted-foreground h-4 w-4" />
                </div>
              </div>
            )
          })}
        </div>
      )}
    </section>
  )
}

function omitSchemaField(schema: ConfigSchema, name: string) {
  const { [name]: _omitted, ...nested } = schema.nested ?? {}
  return { ...schema, fields: schema.fields.filter((field) => field.name !== name), nested }
}

export function MCPSettingsPage({ onBack }: { onBack?: () => void }) {
  const [advancedVisible, setAdvancedVisible] = useState(false)
  const { toast } = useToast()
  const queryClient = useQueryClient()
  const statusQuery = useQuery({
    queryKey: ['mcp-status'],
    queryFn: getMCPStatus,
    refetchInterval: 5_000,
    refetchIntervalInBackground: false,
  })

  useEffect(() => {
    fieldHooks.register('mcp.client.roots.items', MCPRootItemsEditor, 'replace')
    return () => fieldHooks.unregister('mcp.client.roots.items')
  }, [])

  const config = useQuery({ queryKey: MCP_CONFIG_KEY, queryFn: loadMCPConfig })
  const schema = useQuery({ queryKey: ['mcp-settings', 'schema'], queryFn: getBotConfigSchema })
  const mcpSchema = schema.data?.nested?.mcp

  // 首次编辑固定配置和版本。字段说明与连接状态独立刷新，不参与草稿初始化。
  const [draft, setDraft] = useState<MCPDraft>()
  const base = draft?.base ?? config.data
  const mcpConfig = draft?.mcp ?? base?.mcp
  const changes = useMemo(() => {
    if (!draft) return {}
    const patch = changedFields(draft.base.mcp, draft.mcp)
    if (patch.servers) {
      // 仅编辑器使用 _uuid 追踪连接测试。
      patch.servers = draft.mcp.servers.map(({ _uuid, ...server }) => server)
    }
    return patch
  }, [draft])
  const hasUnsavedChanges = Object.keys(changes).length > 0

  const saveMutation = useMutation({
    mutationFn: async ({
      base,
      mcp,
      patch,
    }: MCPDraft & { patch: ConfigSectionData }): Promise<MCPSnapshot> => {
      const { revision } = await updateBotConfigSection(
        'mcp',
        patch,
        '保存 MCP 配置失败',
        base.revision
      )
      if (!revision) throw new Error('保存结果缺少 MCP 配置版本，请重新加载')
      return { mcp, revision }
    },
    meta: { errorTitle: '保存失败' },
    onSuccess: (saved) => {
      queryClient.setQueryData(MCP_CONFIG_KEY, saved)
      // 保存期间可以继续输入，只更新提交过的基准。
      setDraft((current) =>
        current && current.mcp !== saved.mcp ? { ...current, base: saved } : undefined
      )
      toast({
        title: '保存成功',
        description: 'MCP 设置已保存，主程序会自动重载发生变化的连接。',
      })
      window.setTimeout(() => {
        void queryClient.invalidateQueries({ queryKey: ['mcp-status'] })
      }, 1_500)
    },
  })
  const saving = saveMutation.isPending
  const conflict =
    saveMutation.error instanceof ApiError && saveMutation.error.status === 409
      ? saveMutation.error
      : null
  const reload = async () => {
    const result = await config.refetch()
    if (result.isSuccess) {
      setDraft(undefined)
      saveMutation.reset()
    }
  }

  const formSchema = useMemo<ConfigSchema | null>(() => {
    if (!mcpSchema) return null
    const mcp = omitSchemaField(mcpSchema, 'servers')
    if (mcp.nested.client) {
      mcp.nested.client = omitSchemaField(mcp.nested.client, 'elicitation')
    }
    return { className: 'MCPSettings', classDoc: 'MCP 设置', fields: [], nested: { mcp } }
  }, [mcpSchema])

  const mcpServers = mcpConfig?.servers ?? []
  const mcpRoots = mcpConfig?.client?.roots?.items ?? []
  const hasValidationErrors =
    mcpServers.some(
      (server, index) => validateMCPServer(serverFields(server), mcpServers, index).length > 0
    ) || mcpRoots.some((root) => root.enabled !== false && !root.uri?.trim())

  return (
    <ScrollArea className="h-full">
      <div className="space-y-4 p-4 sm:space-y-6 sm:p-6">
        {onBack && (
          <Button
            variant="ghost"
            size="sm"
            onClick={() => {
              if (!hasUnsavedChanges || window.confirm('MCP 设置尚未保存，确定放弃修改并返回？'))
                onBack()
            }}
          >
            <ArrowLeft className="mr-2 h-4 w-4" />
            返回插件扩展
          </Button>
        )}
        <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
          <div className="min-w-0">
            <h1 className="text-xl font-bold sm:text-2xl md:text-3xl">MCP 设置</h1>
          </div>
          <div className="flex gap-2">
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={() => setAdvancedVisible((visible) => !visible)}
            >
              <Settings2 className="mr-1 h-4 w-4" />
              {advancedVisible ? '收起高级设置' : '高级设置'}
            </Button>
            <Button
              onClick={() => draft && saveMutation.mutate({ ...draft, patch: changes })}
              disabled={saving || !!conflict || !hasUnsavedChanges || hasValidationErrors}
              size="sm"
              className="w-28"
            >
              <Save className="h-4 w-4" strokeWidth={2} fill="none" />
              <span className="ml-1 text-xs sm:text-sm">
                {saving ? '应用中' : hasUnsavedChanges ? '保存并应用' : '已应用'}
              </span>
            </Button>
          </div>
        </div>

        <Alert>
          {statusQuery.isFetching ? (
            <RefreshCw className="h-4 w-4 animate-spin" />
          ) : (
            <Info className="h-4 w-4" />
          )}
          <AlertDescription>
            MCP 连接由所有聊天流共享；保存后会自动热重载共享连接，无需重启麦麦。
            {statusQuery.data?.initialized && (
              <span className="ml-1">
                当前已连接 {statusQuery.data.server_count} 个服务，共 {statusQuery.data.tool_count}{' '}
                个工具。
              </span>
            )}
          </AlertDescription>
        </Alert>

        {config.isPending && (
          <div className="flex h-64 items-center justify-center">
            <ThinkingIllustration size="lg" />
          </div>
        )}

        {config.isError && (
          <Alert variant="destructive">
            <AlertDescription>
              {config.error instanceof Error ? config.error.message : '加载配置失败'}
              {!conflict && (
                <Button variant="ghost" size="sm" onClick={() => void config.refetch()}>
                  重试
                </Button>
              )}
            </AlertDescription>
          </Alert>
        )}

        {conflict && (
          <Alert variant="destructive">
            <AlertDescription>
              {conflict.message}
              <Button variant="ghost" size="sm" disabled={config.isFetching} onClick={reload}>
                放弃修改并重新加载
              </Button>
            </AlertDescription>
          </Alert>
        )}

        {base && mcpConfig && (
          <MCPServersBlockEditor
            servers={mcpServers}
            runtimeStatus={statusQuery.data}
            onChange={(servers) => setDraft({ base, mcp: { ...mcpConfig, servers } })}
          />
        )}

        {base && mcpConfig && formSchema && (
          <DynamicConfigForm
            schema={formSchema}
            values={{ mcp: mcpConfig }}
            onChange={(fieldPath, value) => {
              const [, ...restPath] = fieldPath.split('.')
              const nextConfig = updateNestedValue(mcpConfig, restPath, value)
              setDraft({ base, mcp: nextConfig as MCPSection })
            }}
            hooks={fieldHooks}
            advancedVisible={advancedVisible}
          />
        )}

        {schema.isError && (
          <Alert variant="destructive">
            <AlertDescription>
              加载 MCP 设置字段失败：{schema.error.message}
              <Button variant="ghost" size="sm" onClick={() => void schema.refetch()}>
                重试
              </Button>
            </AlertDescription>
          </Alert>
        )}

        {schema.isSuccess && !formSchema && (
          <Alert>
            <Info className="h-4 w-4" />
            <AlertDescription>当前配置 schema 中没有找到 MCP 设置。</AlertDescription>
          </Alert>
        )}
      </div>
    </ScrollArea>
  )
}
