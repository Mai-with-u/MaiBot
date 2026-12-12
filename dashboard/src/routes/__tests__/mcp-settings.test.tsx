import type { ReactNode } from 'react'

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { MCPSettingsPage } from '../mcp-settings'
import * as configApi from '@/lib/config-api'
import { fieldHooks } from '@/lib/field-hooks'
import { ApiError } from '@/lib/http/errors'
import * as mcpApi from '@/lib/mcp-api'
import type { MCPConnectionTestResponse, MCPServerStatus } from '@/lib/mcp-api'
import type { ConfigSchema } from '@/types/config-schema'

afterEach(() => {
  cleanup()
  fieldHooks.clear()
  vi.clearAllMocks()
})

vi.mock('@/hooks/use-toast', () => ({ useToast: () => ({ toast: vi.fn() }) }))
vi.mock('@/lib/restart-context', () => ({
  RestartProvider: ({ children }: { children: ReactNode }) => <>{children}</>,
  useRestart: () => ({ isRestarting: false, triggerRestart: vi.fn() }),
}))
vi.mock('@/components/restart-overlay', () => ({ RestartOverlay: () => null }))

// 保留 edit-field 以驱动脏跟踪，同时把页面注册的 Roots hook 渲染出来
vi.mock('@/components/dynamic-form', async () => {
  const { fieldHooks: hooks } = await import('@/lib/field-hooks')

  return {
    DynamicConfigForm: ({
      onChange,
      values,
    }: {
      onChange: (path: string, value: unknown) => void
      values?: Record<string, unknown>
    }) => {
      const Hook = hooks.get('mcp.client.roots.items')?.component
      const mcp =
        values?.mcp && typeof values.mcp === 'object' && !Array.isArray(values.mcp)
          ? (values.mcp as Record<string, unknown>)
          : {}
      const client =
        mcp.client && typeof mcp.client === 'object' && !Array.isArray(mcp.client)
          ? (mcp.client as Record<string, unknown>)
          : {}
      const roots =
        client.roots && typeof client.roots === 'object' && !Array.isArray(client.roots)
          ? (client.roots as Record<string, unknown>)
          : {}

      return (
        <div>
          <button type="button" onClick={() => onChange('mcp.enable', true)}>
            edit-field
          </button>
          {Hook ? (
            <Hook
              fieldPath="mcp.client.roots.items"
              value={roots.items}
              onChange={(next) => onChange('mcp.client.roots.items', next)}
            />
          ) : null}
        </div>
      )
    },
  }
})

vi.mock('@/lib/config-api', () => ({
  getBotConfig: vi.fn(),
  getBotConfigSchema: vi.fn(),
  updateBotConfigSection: vi.fn(),
}))
vi.mock('@/lib/mcp-api', () => ({
  getMCPStatus: vi.fn(),
  testMCPConnection: vi.fn(),
}))

// Radix Select 在 jsdom 下需要 PointerCapture
if (!Element.prototype.hasPointerCapture) {
  Element.prototype.hasPointerCapture = () => false
}
if (!Element.prototype.setPointerCapture) {
  Element.prototype.setPointerCapture = () => {}
}
if (!Element.prototype.releasePointerCapture) {
  Element.prototype.releasePointerCapture = () => {}
}

function makeWrapper(
  queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
) {
  return ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  )
}

function makeServer(overrides: Record<string, unknown> = {}) {
  return {
    name: 'demo',
    enabled: true,
    transport: 'stdio',
    command: 'uvx',
    args: [],
    env: {},
    url: '',
    headers: {},
    http_timeout_seconds: 30,
    read_timeout_seconds: 300,
    authorization: { mode: 'none', bearer_token: '' },
    ...overrides,
  }
}

function makeRuntimeServer(overrides: Partial<MCPServerStatus> = {}): MCPServerStatus {
  return {
    name: 'demo',
    transport: 'stdio',
    connected: true,
    protocol_version: '2024-11-05',
    tool_count: 0,
    error: '',
    ...overrides,
  }
}

function mockMcpConfig(mcp: Record<string, unknown>, revision = 'v1') {
  vi.mocked(configApi.getBotConfig).mockResolvedValue({
    mcp,
    _section_revisions: { mcp: revision },
  })
}

function renderPage() {
  render(<MCPSettingsPage />, { wrapper: makeWrapper() })
}

beforeEach(() => {
  mockMcpConfig({ enable: false, servers: [] })
  vi.mocked(configApi.getBotConfigSchema).mockResolvedValue({
    nested: { mcp: { className: 'MCP', classDoc: 'MCP 设置', fields: [], nested: {} } },
  } as never)
  vi.mocked(configApi.updateBotConfigSection).mockResolvedValue({ revision: 'v2' })
  vi.mocked(mcpApi.getMCPStatus).mockResolvedValue({
    initialized: true,
    server_count: 0,
    tool_count: 0,
    servers: [],
  })
  vi.mocked(mcpApi.testMCPConnection).mockReset()
})

describe('MCPSettingsPage 特征化', () => {
  it('初始加载 config + schema 并渲染（未改动时按钮为「已应用」）', async () => {
    renderPage()
    await waitFor(() => expect(configApi.getBotConfig).toHaveBeenCalled())
    expect(configApi.getBotConfigSchema).toHaveBeenCalled()
    expect(await screen.findByRole('button', { name: '已应用' })).toBeDisabled()
    expect(
      screen.getByText('尚未配置 MCP 服务。添加一个服务后，MaiSaka 可以调用它暴露的工具。')
    ).toBeInTheDocument()
  })

  it('编辑字段后脏跟踪翻转，保存按钮变为「保存并应用」', async () => {
    const user = userEvent.setup()
    renderPage()
    await user.click(await screen.findByText('edit-field'))
    expect(await screen.findByRole('button', { name: '保存并应用' })).toBeEnabled()
  })

  it('后台刷新不改变草稿基于的配置和版本', async () => {
    const client = new QueryClient()
    mockMcpConfig({ servers: [makeServer()] })
    render(<MCPSettingsPage />, { wrapper: makeWrapper(client) })
    const command = await screen.findByDisplayValue('uvx')
    fireEvent.change(command, { target: { value: 'mine' } })
    mockMcpConfig({ servers: [makeServer({ command: 'theirs' })] }, 'v3')
    await act(async () => client.invalidateQueries({ queryKey: ['mcp-settings', 'config'] }))
    expect(configApi.getBotConfig).toHaveBeenCalledTimes(2)
    expect(screen.getByDisplayValue('mine')).toBe(command)
    fireEvent.click(screen.getByRole('button', { name: '保存并应用' }))
    await waitFor(() => expect(configApi.updateBotConfigSection).toHaveBeenCalled())
    expect(vi.mocked(configApi.updateBotConfigSection).mock.calls[0][3]).toBe('v1')
  })

  it('保存携带 MCP 节版本，后续保存沿用新版本且不覆盖保存期间的编辑', async () => {
    const user = userEvent.setup()
    const save = vi.mocked(configApi.updateBotConfigSection)
    let finish!: (response: { revision: string }) => void
    save.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finish = resolve
        })
    )
    mockMcpConfig({ servers: [makeServer()] })
    renderPage()
    const command = await screen.findByDisplayValue('uvx')
    fireEvent.change(command, { target: { value: 'first' } })
    await user.click(screen.getByRole('button', { name: '保存并应用' }))
    expect(save.mock.calls[0][3]).toBe('v1')
    fireEvent.change(command, { target: { value: 'second' } })
    finish({ revision: 'v2' })
    await user.click(await screen.findByRole('button', { name: '保存并应用' }))
    expect(save.mock.calls[1][3]).toBe('v2')
    expect(save.mock.calls[1][1]).toMatchObject({ servers: [{ command: 'second' }] })
    expect(await screen.findByRole('button', { name: '已应用' })).toBeDisabled()
    expect(configApi.getBotConfig).toHaveBeenCalledTimes(1)
    expect(configApi.getBotConfigSchema).toHaveBeenCalledTimes(1)
  })

  it('冲突时保留草稿，主动重载后使用最新版本', async () => {
    const user = userEvent.setup()
    const save = vi.mocked(configApi.updateBotConfigSection)
    save.mockRejectedValueOnce(new ApiError('配置节已改变', { status: 409 }))
    mockMcpConfig({ servers: [makeServer()] })
    renderPage()
    fireEvent.change(await screen.findByDisplayValue('uvx'), { target: { value: 'mine' } })
    await user.click(screen.getByRole('button', { name: '保存并应用' }))
    expect(await screen.findByText('配置节已改变')).toBeInTheDocument()
    expect(screen.getByDisplayValue('mine')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '保存并应用' })).toBeDisabled()
    vi.mocked(configApi.getBotConfig).mockRejectedValueOnce(new Error('重新读取失败'))
    await user.click(screen.getByRole('button', { name: '放弃修改并重新加载' }))
    expect(await screen.findByText('重新读取失败')).toBeInTheDocument()
    expect(screen.getByDisplayValue('mine')).toBeInTheDocument()
    mockMcpConfig({ servers: [makeServer({ command: 'theirs' })] }, 'v3')
    await user.click(screen.getByRole('button', { name: '放弃修改并重新加载' }))
    fireEvent.change(await screen.findByDisplayValue('theirs'), { target: { value: 'merged' } })
    await user.click(screen.getByRole('button', { name: '保存并应用' }))
    expect(save.mock.calls[1][3]).toBe('v3')
  })

  it('编辑旧版 SSE 服务时保留 transport，不会静默改写为 stdio', async () => {
    mockMcpConfig({
      enable: true,
      servers: [
        {
          name: 'legacy-sse',
          enabled: true,
          transport: 'sse',
          command: '',
          args: [],
          env: {},
          url: 'https://example.com/sse',
          headers: {},
          http_timeout_seconds: 30,
          read_timeout_seconds: 300,
          authorization: { mode: 'none', bearer_token: '' },
        },
      ],
    })
    const user = userEvent.setup()
    renderPage()

    await user.click((await screen.findAllByRole('switch'))[0])
    await user.click(await screen.findByRole('button', { name: '保存并应用' }))

    await waitFor(() => expect(configApi.updateBotConfigSection).toHaveBeenCalled())
    const savedConfig = vi.mocked(configApi.updateBotConfigSection).mock.calls[0][1] as {
      servers: Array<{ transport: string }>
    }
    expect(savedConfig.servers[0].transport).toBe('sse')
  })

  it('新增但未填写命令的启用服务会阻止保存', async () => {
    const user = userEvent.setup()
    renderPage()

    await user.click(await screen.findByRole('button', { name: '添加服务' }))

    expect(await screen.findByText('stdio 模式必须填写启动命令')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '保存并应用' })).toBeDisabled()
  })
})

describe('MCPSettingsPage 连接状态与工具列表', () => {
  it('运行时已连接时展示服务数，空工具列表显示 0 工具', async () => {
    mockMcpConfig({ servers: [makeServer({ name: 'weather' })] })
    vi.mocked(mcpApi.getMCPStatus).mockResolvedValue({
      initialized: true,
      server_count: 1,
      tool_count: 0,
      servers: [makeRuntimeServer({ name: 'weather', connected: true, tool_count: 0 })],
    })

    renderPage()

    expect(await screen.findByText('已连接 · 0 工具')).toBeInTheDocument()
    expect(screen.getByText(/当前已连接 1 个服务，共\s*0\s*个工具/)).toBeInTheDocument()
  })

  it('运行时未连接时显示连接异常', async () => {
    mockMcpConfig({ servers: [makeServer({ name: 'weather' })] })
    vi.mocked(mcpApi.getMCPStatus).mockResolvedValue({
      initialized: true,
      server_count: 0,
      tool_count: 0,
      servers: [
        makeRuntimeServer({
          name: 'weather',
          connected: false,
          tool_count: 0,
          error: 'handshake failed',
        }),
      ],
    })

    renderPage()

    const badge = await screen.findByText('连接异常')
    expect(badge).toHaveAttribute('title', 'handshake failed')
    expect(screen.queryByText(/已连接 ·/)).not.toBeInTheDocument()
  })

  it('未初始化时不展示已连接服务摘要', async () => {
    vi.mocked(mcpApi.getMCPStatus).mockResolvedValue({
      initialized: false,
      server_count: 2,
      tool_count: 5,
      servers: [],
    })

    renderPage()

    await screen.findByRole('button', { name: '已应用' })
    expect(screen.queryByText(/当前已连接/)).not.toBeInTheDocument()
  })

  it('禁用服务相当于断开配置，无效项不再阻止保存', async () => {
    const user = userEvent.setup()
    mockMcpConfig({
      servers: [makeServer({ name: 'broken', command: '' })],
    })
    renderPage()

    expect(await screen.findByText('stdio 模式必须填写启动命令')).toBeInTheDocument()
    // 载入即无效时草稿未脏，保存按钮仍是「已应用」
    expect(screen.getByRole('button', { name: '已应用' })).toBeDisabled()

    await user.click(screen.getAllByRole('switch')[0])
    expect(screen.getByText('禁用')).toBeInTheDocument()
    expect(screen.queryByText('stdio 模式必须填写启动命令')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: '保存并应用' })).toBeEnabled()

    await user.click(screen.getByRole('button', { name: '保存并应用' }))
    await waitFor(() => expect(configApi.updateBotConfigSection).toHaveBeenCalled())
    const saved = vi.mocked(configApi.updateBotConfigSection).mock.calls[0][1] as {
      servers: Array<{ enabled: boolean; name: string }>
    }
    expect(saved.servers[0]).toMatchObject({ name: 'broken', enabled: false })
    expect(saved.servers[0]).not.toHaveProperty('_uuid')
  })
})

describe('MCPSettingsPage 远程 URL 校验', () => {
  it('空 URL、非法协议与格式错误分别提示，并禁用测试', async () => {
    mockMcpConfig({
      servers: [
        makeServer({
          name: 'remote',
          transport: 'streamable_http',
          command: '',
          url: '',
        }),
      ],
    })
    renderPage()

    const urlInput = await screen.findByPlaceholderText('https://example.com/mcp')
    const testButton = screen.getByRole('button', { name: '测试' })

    expect(screen.getByText('远程传输必须填写服务 URL')).toBeInTheDocument()
    expect(testButton).toBeDisabled()
    expect(testButton).toHaveAttribute('title', '远程传输必须填写服务 URL')

    fireEvent.change(urlInput, { target: { value: 'not-a-url' } })
    expect(await screen.findByText('服务 URL 格式不正确')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '测试' })).toBeDisabled()

    fireEvent.change(urlInput, { target: { value: 'ftp://example.com/mcp' } })
    expect(await screen.findByText('服务 URL 必须使用 http 或 https')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '测试' })).toBeDisabled()

    fireEvent.change(urlInput, { target: { value: 'https://example.com/mcp' } })
    await waitFor(() => {
      expect(screen.queryByText('服务 URL 必须使用 http 或 https')).not.toBeInTheDocument()
      expect(screen.queryByText('服务 URL 格式不正确')).not.toBeInTheDocument()
      expect(screen.queryByText('远程传输必须填写服务 URL')).not.toBeInTheDocument()
    })
    expect(screen.getByRole('button', { name: '测试' })).toBeEnabled()
    expect(screen.getByRole('button', { name: '测试' })).toHaveAttribute(
      'title',
      '测试连接并发现工具'
    )
  })

  it('切换到远程 HTTP 后要求填写 URL', async () => {
    const user = userEvent.setup()
    mockMcpConfig({ servers: [makeServer({ name: 'local', command: 'uvx' })] })
    renderPage()

    await screen.findByDisplayValue('local')
    await user.click(screen.getByRole('combobox'))
    await user.click(await screen.findByRole('option', { name: '远程 HTTP' }))

    expect(await screen.findByPlaceholderText('https://example.com/mcp')).toBeInTheDocument()
    expect(screen.getByText('远程传输必须填写服务 URL')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '测试' })).toBeDisabled()
  })
})

describe('MCPSettingsPage 测试连接', () => {
  it('修改配置后不展示旧的连接测试结果，迟到的返回也不能覆盖新测试', async () => {
    mockMcpConfig({ servers: [makeServer()] })
    let finish!: (result: MCPConnectionTestResponse) => void
    const success = { success: true, error: '', protocol_version: '2024-11-05', tools: [] }
    vi.mocked(mcpApi.testMCPConnection)
      .mockResolvedValueOnce(success)
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            finish = resolve
          })
      )
      .mockResolvedValueOnce({ ...success, success: false, error: '当前命令失败' })
    renderPage()
    const command = await screen.findByDisplayValue('uvx')
    const test = screen.getByRole('button', { name: '测试' })
    fireEvent.click(test)
    expect(await screen.findByText(/连接成功/)).toBeInTheDocument()
    fireEvent.change(command, { target: { value: 'next' } })
    expect(screen.queryByText(/连接成功/)).not.toBeInTheDocument()
    fireEvent.click(test)
    fireEvent.change(command, { target: { value: 'last' } })
    fireEvent.click(test)
    expect(await screen.findByText('当前命令失败')).toBeInTheDocument()
    await act(async () => finish(success))
    expect(screen.getByText('当前命令失败')).toBeInTheDocument()
  })

  it('连接成功且工具列表为空时只展示发现 0 个工具', async () => {
    const user = userEvent.setup()
    mockMcpConfig({ servers: [makeServer({ name: 'weather' })] })
    let resolveTest!: (value: MCPConnectionTestResponse) => void
    vi.mocked(mcpApi.testMCPConnection).mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveTest = resolve
        })
    )

    renderPage()
    const testButton = await screen.findByRole('button', { name: '测试' })
    await user.click(testButton)

    expect(screen.getByRole('button', { name: '测试' })).toBeDisabled()

    resolveTest({
      success: true,
      error: '',
      protocol_version: '2024-11-05',
      tools: [],
    })

    expect(await screen.findByText(/连接成功/)).toBeInTheDocument()
    expect(screen.getByText(/协议 2024-11-05/)).toBeInTheDocument()
    expect(screen.getByText(/发现 0 个工具/)).toBeInTheDocument()
    await waitFor(() => expect(mcpApi.testMCPConnection).toHaveBeenCalledTimes(1))
    const payload = vi.mocked(mcpApi.testMCPConnection).mock.calls[0][0]
    expect(payload).not.toHaveProperty('_uuid')
    expect(payload).toEqual(
      expect.objectContaining({
        name: 'weather',
        transport: 'stdio',
        command: 'uvx',
      })
    )
  })

  it('连接成功时按 title 或 name 列出工具', async () => {
    const user = userEvent.setup()
    mockMcpConfig({ servers: [makeServer({ name: 'weather' })] })
    vi.mocked(mcpApi.testMCPConnection).mockResolvedValue({
      success: true,
      error: '',
      protocol_version: '',
      tools: [
        { name: 'search', title: '搜索', description: '', read_only: null, destructive: null },
        { name: 'lookup', title: '', description: '', read_only: null, destructive: null },
      ],
    })

    renderPage()
    await user.click(await screen.findByRole('button', { name: '测试' }))

    expect(await screen.findByText(/发现 2 个工具/)).toBeInTheDocument()
    expect(screen.getByText('搜索、lookup')).toBeInTheDocument()
    expect(screen.queryByText(/协议 /)).not.toBeInTheDocument()
  })

  it('测试返回失败时展示接口错误', async () => {
    const user = userEvent.setup()
    mockMcpConfig({ servers: [makeServer({ name: 'weather' })] })
    vi.mocked(mcpApi.testMCPConnection).mockResolvedValue({
      success: false,
      error: '远程拒绝连接',
      protocol_version: '',
      tools: [],
    })

    renderPage()
    await user.click(await screen.findByRole('button', { name: '测试' }))

    expect(await screen.findByText('远程拒绝连接')).toBeInTheDocument()
    expect(screen.queryByText(/连接成功/)).not.toBeInTheDocument()
  })

  it('测试抛出 Error 时展示 message，非 Error 回退为连接测试失败', async () => {
    const user = userEvent.setup()
    mockMcpConfig({
      servers: [
        makeServer({ name: 'alpha', command: 'uvx' }),
        makeServer({ name: 'beta', command: 'npx' }),
      ],
    })
    vi.mocked(mcpApi.testMCPConnection)
      .mockRejectedValueOnce(new Error('网络中断'))
      .mockRejectedValueOnce('timeout')

    renderPage()
    const testButtons = await screen.findAllByRole('button', { name: '测试' })
    await user.click(testButtons[0])
    expect(await screen.findByText('网络中断')).toBeInTheDocument()

    await user.click(testButtons[1])
    expect(await screen.findByText('连接测试失败')).toBeInTheDocument()
  })
})

describe('MCPSettingsPage 服务编辑与校验', () => {
  it('空名称与启用服务重名会阻止保存和测试', async () => {
    mockMcpConfig({
      servers: [
        makeServer({ name: 'dup', command: 'uvx' }),
        makeServer({ name: 'dup', command: 'npx' }),
      ],
    })
    renderPage()

    expect(await screen.findAllByText('服务名称必须唯一')).toHaveLength(2)
    expect(screen.getByRole('button', { name: '已应用' })).toBeDisabled()
    expect(screen.getAllByRole('button', { name: '测试' })[0]).toBeDisabled()

    fireEvent.change(screen.getAllByPlaceholderText('服务名称，必须唯一')[0], {
      target: { value: '' },
    })
    expect(await screen.findByText('请填写服务名称')).toBeInTheDocument()
    expect(screen.queryByText('服务名称必须唯一')).not.toBeInTheDocument()
  })

  it('Bearer 认证缺少 Token 时提示并禁用测试', async () => {
    const user = userEvent.setup()
    mockMcpConfig({
      servers: [
        makeServer({
          name: 'remote',
          transport: 'streamable_http',
          command: '',
          url: 'https://example.com/mcp',
          authorization: { mode: 'bearer', bearer_token: '' },
        }),
      ],
    })
    renderPage()

    expect(await screen.findByText('Bearer 认证必须填写 Token')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '测试' })).toBeDisabled()

    fireEvent.change(screen.getByPlaceholderText('HTTP Bearer Token'), {
      target: { value: 'secret-token' },
    })
    await waitFor(() => {
      expect(screen.queryByText('Bearer 认证必须填写 Token')).not.toBeInTheDocument()
    })
    expect(screen.getByRole('button', { name: '测试' })).toBeEnabled()

    await user.click(screen.getByRole('button', { name: '测试' }))
    await waitFor(() => expect(mcpApi.testMCPConnection).toHaveBeenCalled())
    expect(vi.mocked(mcpApi.testMCPConnection).mock.calls[0][0]).toEqual(
      expect.objectContaining({
        authorization: { mode: 'bearer', bearer_token: 'secret-token' },
      })
    )
  })

  it('复制服务会插入 copy 名称，删除后回到空列表', async () => {
    const user = userEvent.setup()
    mockMcpConfig({ servers: [makeServer({ name: 'weather' })] })
    renderPage()

    await screen.findByDisplayValue('weather')
    await user.click(screen.getByTitle('复制服务'))

    expect(await screen.findByDisplayValue('weather-copy')).toBeInTheDocument()
    expect(screen.getByText('2 个')).toBeInTheDocument()

    const deleteButtons = screen.getAllByTitle('删除服务')
    await user.click(deleteButtons[1])
    await user.click(deleteButtons[0])

    expect(
      await screen.findByText('尚未配置 MCP 服务。添加一个服务后，MaiSaka 可以调用它暴露的工具。')
    ).toBeInTheDocument()
    expect(screen.getByText('0 个')).toBeInTheDocument()
  })

  it('兼容已有数字环境变量，连接测试按字符串映射提交', async () => {
    mockMcpConfig({
      servers: [
        makeServer({
          name: 'mapped',
          env: { FOO: 'bar', COUNT: 2 },
          headers: { 'X-Trace': '1' },
        }),
      ],
    })

    renderPage()

    expect(await screen.findByDisplayValue('mapped')).toBeInTheDocument()
    expect(screen.getByDisplayValue('FOO')).toBeInTheDocument()
    expect(screen.getByDisplayValue('bar')).toBeInTheDocument()
    expect(screen.getByDisplayValue('COUNT')).toBeInTheDocument()
    expect(screen.getByDisplayValue('2')).toBeInTheDocument()
    vi.mocked(mcpApi.testMCPConnection).mockResolvedValueOnce({
      success: true,
      error: '',
      protocol_version: '',
      tools: [],
    })
    fireEvent.click(screen.getByRole('button', { name: '测试' }))
    expect(await screen.findByText(/连接成功/)).toBeInTheDocument()
    expect(mcpApi.testMCPConnection).toHaveBeenCalledWith(
      expect.objectContaining({ env: { FOO: 'bar', COUNT: '2' } })
    )
  })
})

describe('MCPSettingsPage Roots 编辑器', () => {
  it('可添加、启用、填写并删除 Root，缺 URI 时阻止保存', async () => {
    const user = userEvent.setup()
    renderPage()

    expect(await screen.findByText('尚未暴露任何 Root。')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '添加 Root' }))

    expect(screen.queryByText('尚未暴露任何 Root。')).not.toBeInTheDocument()
    await user.type(screen.getByPlaceholderText('显示名称，例如 project'), 'project')
    await user.click(screen.getByRole('switch', { name: '启用 Root 1' }))

    expect(screen.getByText('启用的 Root 必须填写 URI')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '保存并应用' })).toBeDisabled()

    fireEvent.change(screen.getByPlaceholderText('file:///path/to/project'), {
      target: { value: 'file:///tmp/proj' },
    })
    await waitFor(() => {
      expect(screen.queryByText('启用的 Root 必须填写 URI')).not.toBeInTheDocument()
    })
    expect(screen.getByRole('button', { name: '保存并应用' })).toBeEnabled()

    await user.click(screen.getByTitle('删除 Root'))
    expect(screen.getByText('尚未暴露任何 Root。')).toBeInTheDocument()
  })

  it('修改 Root 只发送 items 并保留已有字段和缺省写法', async () => {
    const root = { uri: 'file:///ok', name: 'ok', extra: 'keep' }
    mockMcpConfig({
      client: { roots: { enable: true, items: [root] }, client_name: 'example' },
      servers: [makeServer()],
    })
    renderPage()
    fireEvent.change(await screen.findByDisplayValue('ok'), { target: { value: 'next' } })
    fireEvent.click(screen.getByRole('button', { name: '保存并应用' }))
    await waitFor(() =>
      expect(configApi.updateBotConfigSection).toHaveBeenCalledWith(
        'mcp',
        { client: { roots: { items: [{ ...root, name: 'next' }] } } },
        '保存 MCP 配置失败',
        'v1'
      )
    )
  })
})

describe('MCPSettingsPage 加载与 schema', () => {
  it('缺少 MCP 节版本时提示重载，避免盲写', async () => {
    vi.mocked(configApi.getBotConfig).mockResolvedValue({ mcp: { servers: [] } })
    renderPage()
    expect(await screen.findByText('缺少 MCP 配置或版本，请重新加载')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '添加服务' })).not.toBeInTheDocument()
  })

  it('schema 迟到时服务列表已可编辑，加载完成后不重置草稿', async () => {
    mockMcpConfig({ servers: [makeServer()] })
    let finish!: (schema: ConfigSchema) => void
    vi.mocked(configApi.getBotConfigSchema).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finish = resolve
        })
    )
    renderPage()
    const command = await screen.findByDisplayValue('uvx')
    fireEvent.change(command, { target: { value: 'npx' } })
    expect(screen.queryByText(/没有找到 MCP 设置/)).not.toBeInTheDocument()
    finish({ className: 'root', classDoc: '', fields: [], nested: { mcp: schemaNode() } })
    expect(await screen.findByText('edit-field')).toBeInTheDocument()
    expect(screen.getByDisplayValue('npx')).toBe(command)
    expect(screen.getByRole('button', { name: '保存并应用' })).toBeEnabled()
  })

  it('schema 请求失败单独重试，不重拉配置或重置新增服务', async () => {
    vi.mocked(configApi.getBotConfigSchema).mockRejectedValueOnce(new Error('字段加载中断'))
    renderPage()
    expect(await screen.findByText(/字段加载中断/)).toBeInTheDocument()
    fireEvent.click(await screen.findByRole('button', { name: '添加服务' }))
    fireEvent.click(screen.getByRole('button', { name: '重试' }))
    expect(await screen.findByText('edit-field')).toBeInTheDocument()
    expect(screen.getByDisplayValue('mcp-server-1')).toBeInTheDocument()
    expect(configApi.getBotConfig).toHaveBeenCalledTimes(1)
  })

  it('配置加载失败时展示错误并支持重试', async () => {
    const user = userEvent.setup()
    vi.mocked(configApi.getBotConfig).mockRejectedValueOnce(new Error('后端不可用'))

    renderPage()

    expect(await screen.findByText('后端不可用')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '重试' }))

    expect(await screen.findByRole('button', { name: '已应用' })).toBeInTheDocument()
    expect(screen.getByText(/尚未配置 MCP 服务/)).toBeInTheDocument()
  })

  it('schema 中没有 mcp 节时提示当前配置 schema 中没有找到 MCP 设置', async () => {
    vi.mocked(configApi.getBotConfigSchema).mockResolvedValue({ nested: {} } as never)

    renderPage()

    expect(await screen.findByText('当前配置 schema 中没有找到 MCP 设置。')).toBeInTheDocument()
    expect(screen.queryByText('尚未暴露任何 Root。')).not.toBeInTheDocument()
  })
})

function schemaField(name: string) {
  return {
    name,
    type: 'string' as const,
    label: name,
    description: '',
    required: false,
  }
}

function schemaNode(overrides: Record<string, unknown> = {}) {
  return {
    className: 'Node',
    classDoc: '',
    fields: [],
    nested: {},
    ...overrides,
  }
}

describe('MCPSettingsPage 规范化与表单编辑', () => {
  it.each([
    [{ servers: {} }, 'mcp.servers 必须是数组'],
    [{ servers: [null] }, 'mcp.servers[0] 必须是对象'],
    [{ servers: [{ transport: 'invalid' }] }, 'mcp.servers[0].transport'],
    [{ servers: [{ authorization: { mode: 'invalid' } }] }, 'mcp.servers[0].authorization.mode'],
    [{ servers: [{ args: [null] }] }, 'mcp.servers[0].args'],
    [{ servers: [{ env: [] }] }, 'env 和 headers'],
    [{ client: { roots: { items: ['invalid'] } } }, 'mcp.client.roots.items[0]'],
  ] as const)('现有配置错误时提示字段并停止编辑 %s', async (mcp, field) => {
    mockMcpConfig(mcp)
    renderPage()
    expect(await screen.findByText(field, { exact: false })).toBeInTheDocument()
    expect(screen.queryByText('edit-field')).not.toBeInTheDocument()
    expect(screen.queryByText('添加服务')).not.toBeInTheDocument()
  })

  it('服务修改后还原，仅提交开关，不写入服务列表', async () => {
    mockMcpConfig({ enable: false, servers: [{ name: 'first', command: 'cmd' }] })
    renderPage()
    const input = await screen.findByDisplayValue('cmd')
    fireEvent.change(input, { target: { value: 'edited' } })
    fireEvent.change(input, { target: { value: 'cmd' } })
    expect(screen.getByRole('button', { name: '已应用' })).toBeDisabled()
    fireEvent.click(screen.getByText('edit-field'))
    fireEvent.click(screen.getByRole('button', { name: '保存并应用' }))
    await waitFor(() =>
      expect(configApi.updateBotConfigSection).toHaveBeenCalledWith(
        'mcp',
        { enable: true },
        '保存 MCP 配置失败',
        'v1'
      )
    )
  })

  it('编辑服务时保留其他服务的原始字段和缺省写法', async () => {
    const first = { name: 'first', command: 'cmd' }
    const second = { name: 'second', command: 'uvx', authorization: { extra: 'keep' } }
    mockMcpConfig({ enable: true, servers: [first, second] })
    renderPage()
    fireEvent.change(await screen.findByDisplayValue('cmd'), { target: { value: 'edited' } })
    fireEvent.click(screen.getByRole('button', { name: '保存并应用' }))
    await waitFor(() =>
      expect(configApi.updateBotConfigSection).toHaveBeenCalledWith(
        'mcp',
        { servers: [{ ...first, command: 'edited' }, second] },
        '保存 MCP 配置失败',
        'v1'
      )
    )
  })

  it('可编辑启动命令、参数、环境变量和读取超时，清空后失焦保留原值', async () => {
    mockMcpConfig({
      servers: [
        makeServer({
          name: 'local',
          command: 'uvx',
          args: ['one'],
          env: { FOO: 'bar' },
          read_timeout_seconds: 300,
        }),
      ],
    })
    renderPage()

    const commandInput = await screen.findByDisplayValue('uvx')
    fireEvent.change(commandInput, { target: { value: 'npx' } })
    expect(screen.getByDisplayValue('npx')).toBeInTheDocument()

    const argsArea = screen.getByPlaceholderText('每行一个参数') as HTMLTextAreaElement
    fireEvent.change(argsArea, { target: { value: 'one\n\n  two  \n' } })
    expect(argsArea.value).toBe('one\ntwo')

    fireEvent.change(screen.getByDisplayValue('bar'), { target: { value: 'baz' } })
    expect(screen.getByDisplayValue('baz')).toBeInTheDocument()

    const timeoutInput = screen.getByDisplayValue('300')
    fireEvent.change(timeoutInput, { target: { value: '' } })
    fireEvent.blur(timeoutInput)
    expect(timeoutInput).toHaveValue(300)

    expect(await screen.findByRole('button', { name: '保存并应用' })).toBeEnabled()
  })

  it('远程服务可切换认证、编辑 Headers 与 HTTP 超时', async () => {
    const user = userEvent.setup()
    mockMcpConfig({
      servers: [
        makeServer({
          name: 'remote',
          transport: 'streamable_http',
          command: '',
          url: 'https://example.com/mcp',
          headers: { 'X-Trace': '1' },
          http_timeout_seconds: 30,
          read_timeout_seconds: 300,
        }),
      ],
    })
    renderPage()

    await screen.findByDisplayValue('remote')
    fireEvent.change(screen.getByDisplayValue('1'), { target: { value: '2' } })
    expect(screen.getByDisplayValue('2')).toBeInTheDocument()

    const timeout = screen.getByDisplayValue('30')
    fireEvent.change(timeout, { target: { value: '0' } })
    expect(screen.getByText('超时时间必须大于 0')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '保存并应用' })).toBeDisabled()
    fireEvent.change(timeout, { target: { value: '10' } })

    fireEvent.change(screen.getByDisplayValue('300'), { target: { value: '12' } })
    expect(screen.getByDisplayValue('12')).toBeInTheDocument()

    const comboboxes = screen.getAllByRole('combobox')
    await user.click(comboboxes[1])
    await user.click(await screen.findByRole('option', { name: 'bearer' }))

    expect(await screen.findByPlaceholderText('HTTP Bearer Token')).toBeInTheDocument()
    expect(screen.getByText('Bearer 认证必须填写 Token')).toBeInTheDocument()

    fireEvent.change(screen.getByPlaceholderText('HTTP Bearer Token'), {
      target: { value: 'secret' },
    })
    await waitFor(() => {
      expect(screen.queryByText('Bearer 认证必须填写 Token')).not.toBeInTheDocument()
    })
    expect(screen.getByRole('button', { name: '保存并应用' })).toBeEnabled()
  })

  it('保存失败时捕获错误并保持可再次保存', async () => {
    const user = userEvent.setup()
    vi.mocked(configApi.updateBotConfigSection).mockRejectedValueOnce(new Error('磁盘已满'))
    renderPage()

    await user.click(await screen.findByText('edit-field'))
    await user.click(await screen.findByRole('button', { name: '保存并应用' }))

    await waitFor(() => expect(configApi.updateBotConfigSection).toHaveBeenCalled())
    expect(await screen.findByRole('button', { name: '保存并应用' })).toBeEnabled()
  })

  it('MCP schema 会过滤 servers 与 elicitation', async () => {
    vi.mocked(configApi.getBotConfigSchema).mockResolvedValue({
      className: 'Root',
      classDoc: '',
      fields: [],
      nested: {
        mcp: schemaNode({
          className: 'MCP',
          classDoc: 'MCP 设置',
          fields: [schemaField('enable'), schemaField('servers')],
          nested: {
            servers: schemaNode({ className: 'Servers' }),
            other: schemaNode({ className: 'Other' }),
            client: schemaNode({
              className: 'Client',
              fields: [schemaField('elicitation'), schemaField('info')],
              nested: {
                elicitation: schemaNode({ className: 'Elicitation' }),
                sampling: schemaNode({
                  className: 'Sampling',
                  fields: [schemaField('temperature')],
                }),
                roots: schemaNode({ className: 'Roots' }),
              },
            }),
          },
        }),
      },
    } as never)

    renderPage()

    expect(
      await screen.findByText('尚未配置 MCP 服务。添加一个服务后，MaiSaka 可以调用它暴露的工具。')
    ).toBeInTheDocument()
    expect(await screen.findByText('尚未暴露任何 Root。')).toBeInTheDocument()
    expect(screen.getByText('edit-field')).toBeInTheDocument()
  })

  it('高级设置按钮在展开与收起之间切换', async () => {
    const user = userEvent.setup()
    renderPage()

    await user.click(await screen.findByRole('button', { name: '高级设置' }))
    expect(screen.getByRole('button', { name: '收起高级设置' })).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: '收起高级设置' }))
    expect(screen.getByRole('button', { name: '高级设置' })).toBeInTheDocument()
  })

  it('配置加载失败且错误非 Error 时展示兜底文案', async () => {
    vi.mocked(configApi.getBotConfig).mockRejectedValue('offline')
    renderPage()

    expect(await screen.findByText('加载配置失败')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '重试' })).toBeInTheDocument()
  })
})
