import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { type AgentApi, type AgentEventsResponse, type AgentSessionSummary } from '@/lib/agent-api'

import { AgentWorkspace } from '../AgentWorkspace'

vi.mock('react-i18next', () => {
  const t = (key: string, opts?: Record<string, unknown>) => {
    if (opts && 'active' in opts && 'max' in opts) {
      return `${key} ${String(opts.active)}/${String(opts.max)}`
    }
    if (opts && 'formattedCount' in opts) {
      return `${key} ${String(opts.formattedCount)}`
    }
    if (opts && 'count' in opts) {
      return `${key} ${String(opts.count)}`
    }
    if (opts && 'label' in opts) {
      return `${key} ${String(opts.label)}`
    }
    return key
  }
  return {
    useTranslation: () => ({ t, i18n: { language: 'zh-CN' } }),
  }
})

function buildSnapshot(): AgentEventsResponse {
  return {
    events: [
      {
        index: 0,
        id: 'ev-a',
        time: '2026-12-09T10:00:00+08:00',
        kind: 'step',
        scope_key: 'chat_a',
        chat_id: 'chat_a',
        chat_name: '群聊 Alpha',
        items: [
          {
            item_type: 'AssistantMessageItem',
            parts: [{ type: 'text', text: '### Alpha 调研进度\n\n- **核心结论**：`verified`' }],
          },
        ],
      },
      {
        index: 1,
        id: 'ev-b',
        time: '2026-12-09T10:01:00+08:00',
        kind: 'step',
        scope_key: 'chat_b',
        chat_id: 'chat_b',
        chat_name: '私聊 Beta',
        items: [
          {
            item_type: 'ProviderActivityItem',
            display_kind: 'plan',
            plan_entries: [
              { content: '拉取资料', status: 'completed' },
              { content: '生成结论', status: 'in_progress' },
            ],
          },
        ],
      },
    ],
    queued: [],
    state: 'tool',
    error: '',
    pending: true,
    backend: 'acp',
    session_scope: 'per_chat',
    permission_policy: 'auto_accept_edits',
    max_concurrent_turns: 2,
    active_turns_count: 1,
    sessions: [
      {
        scope_key: 'chat_a',
        chat_id: 'chat_a',
        chat_name: '群聊 Alpha',
        external_session_id: 'ext-1',
        state: 'tool',
        active_task_ids: ['task-a'],
        queued_count: 0,
        started_at: 1000,
        elapsed_sec: 12.4,
        last_activity_at: 1012,
        active_tool: 'web_fetch',
        last_tool: 'web_fetch',
        plan: [
          { content: '检索来源', status: 'completed' },
          { content: '交叉核对', status: 'in_progress' },
        ],
        last_thought: '正在对比两篇论文的实验口径',
        usage: { total_tokens: 4200, input_tokens: 3000, output_tokens: 1200 },
        modes: {
          current_mode_id: 'code',
          available_modes: [
            { id: 'code', name: '编码模式' },
            { id: 'plan', name: '规划模式' },
          ],
        },
        config_options: [
          {
            id: 'thought_level',
            name: '思考深度',
            category: 'thought_level',
            type: 'select',
            current_value: 'low',
            options: [
              { value: 'low', name: '低' },
              { value: 'high', name: '高' },
            ],
          },
          {
            id: 'fast_mode',
            name: '快速模式',
            type: 'boolean',
            current_value: false,
          },
        ],
        stop_reason: null,
        last_error: '',
      },
      {
        scope_key: 'chat_b',
        chat_id: 'chat_b',
        chat_name: '私聊 Beta',
        external_session_id: 'ext-2',
        state: 'idle',
        active_task_ids: [],
        queued_count: 1,
        started_at: null,
        elapsed_sec: null,
        last_activity_at: 990,
        active_tool: null,
        last_tool: null,
        plan: [],
        stop_reason: 'end_turn',
        last_error: '',
      },
    ],
    active_tasks: [
      {
        task_id: 'task-a',
        scope_key: 'chat_a',
        chat_id: 'chat_a',
        chat_name: '群聊 Alpha',
        summary: '查一下最新论文结论',
        status: 'running',
        created_at: 999,
        started_at: 1000,
        finished_at: null,
        elapsed_sec: 12.4,
        external_session_id: 'ext-1',
        active_tool: 'web_fetch',
        last_tool: 'web_fetch',
        tool_calls_count: 1,
        error: '',
      },
    ],
    queued_tasks: [],
    recent_tasks: [],
    pending_permissions: [
      {
        request_id: 'perm-1',
        scope_key: 'chat_a',
        chat_id: 'chat_a',
        chat_name: '群聊 Alpha',
        session_id: 'ext-1',
        tool_call_id: 'tc-1',
        tool_kind: 'edit',
        title: '修改 /etc/hosts',
        detail: '/etc/hosts',
        changed_paths: ['/etc/hosts'],
        paths_unknown: false,
        within_workspace: false,
        options: [
          { option_id: 'opt-allow', kind: 'allow_once', name: 'Allow once' },
          { option_id: 'opt-always', kind: 'allow_always', name: 'Always' },
          { option_id: 'opt-deny', kind: 'reject_once', name: 'Deny' },
        ],
        created_at: 1005,
        waiting_sec: 3.2,
      },
    ],
  }
}

function makeMockApi(): AgentApi {
  const snapshot = buildSnapshot()
  return {
    events: vi.fn().mockResolvedValue(snapshot),
    message: vi.fn().mockResolvedValue({
      id: 'new-msg',
      backend: 'acp',
      scope_key: 'chat_a',
      chat_id: 'chat_a',
      chat_name: '群聊 Alpha',
    }),
    resume: vi.fn().mockResolvedValue({ agent_state: 'idle', error: '' }),
    pause: vi.fn().mockResolvedValue({ agent_state: 'paused', error: '' }),
    cancel: vi.fn().mockResolvedValue({
      cancelled: true,
      stage: 'running',
      task_id: 'task-a',
      scope_key: 'chat_a',
      chat_id: 'chat_a',
      chat_name: '群聊 Alpha',
    }),
    resetSession: vi.fn().mockResolvedValue({
      reset: true,
      scope_key: 'chat_a',
      chat_id: 'chat_a',
      chat_name: '群聊 Alpha',
      previous_session_id: 'ext-1',
    }),
    respondPermission: vi.fn().mockResolvedValue({
      resolved: true,
      request_id: 'perm-1',
      decision: 'allow_once',
      scope_key: 'chat_a',
      chat_id: 'chat_a',
      chat_name: '群聊 Alpha',
    }),
    setSessionMode: vi.fn().mockResolvedValue({
      updated: true,
      scope_key: 'chat_a',
      chat_id: 'chat_a',
      chat_name: '群聊 Alpha',
      session_id: 'ext-1',
      mode_id: 'plan',
    }),
    setSessionConfig: vi.fn().mockResolvedValue({
      updated: true,
      scope_key: 'chat_a',
      chat_id: 'chat_a',
      chat_name: '群聊 Alpha',
      session_id: 'ext-1',
      config_id: 'thought_level',
      value: 'high',
    }),
  }
}

afterEach(() => {
  vi.useRealTimers()
  vi.clearAllMocks()
})

describe('AgentWorkspace', () => {
  it.each(['cancelled', 'committed'])('keeps %s messages off the queue', async (outcome) => {
    vi.useFakeTimers()
    const api = makeMockApi()
    const initial: AgentEventsResponse = {
      backend: 'acp',
      state: 'idle',
      error: '',
      pending: false,
      events: [],
      queued: [],
      history_generation: 'gen-1',
    }
    const message = {
      index: -1,
      id: 'new-msg',
      time: '2026-12-09T10:00:00+08:00',
      kind: 'user',
      items: [{ item_type: 'UserMessageItem', parts: [{ type: 'text', text: '本轮提问' }] }],
    }
    const poll = async (changes: Partial<AgentEventsResponse>) => {
      vi.mocked(api.events).mockResolvedValue({ ...initial, ...changes })
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1000)
      })
    }
    vi.mocked(api.events).mockResolvedValue(initial)
    render(<AgentWorkspace api={api} titleKey="sidebar.menu.agent" />)
    const input = screen.getByLabelText('chat.agent.message')
    fireEvent.change(input, { target: { value: '本轮提问' } })
    await act(async () => {
      fireEvent.submit(input.closest('form')!)
    })
    expect(input).toHaveValue('')
    expect(screen.queryByText('chat.agent.queued')).not.toBeInTheDocument()

    await poll({ queued: [message] })
    expect(screen.getByText('本轮提问')).toBeInTheDocument()
    expect(screen.getByText('chat.agent.queued')).toBeInTheDocument()
    if (outcome === 'committed') {
      // 服务端先读取队列再读取历史，同一条消息可以在两个快照里同时出现。
      await poll({ queued: [message], events: [{ ...message, index: 0 }] })
      expect(screen.getByText('本轮提问')).toBeInTheDocument()
      expect(screen.queryByText('chat.agent.queued')).not.toBeInTheDocument()
      await poll({ history_reset: true, history_generation: 'gen-2' })
    } else {
      // 另一个窗口取消了尚未被消费的任务。
      await poll({})
    }
    expect(screen.queryByText('本轮提问')).not.toBeInTheDocument()
    expect(screen.queryByText('chat.agent.queued')).not.toBeInTheDocument()
  })

  it('renders multi-session tabs with real chat names, live plan, and supports cancel & reset', async () => {
    const api = makeMockApi()
    render(<AgentWorkspace api={api} titleKey="sidebar.menu.agent" />)

    // 显示真实聊天名称与并发徽标，不暴露裸 session_id
    await waitFor(() => {
      expect(screen.getByRole('tab', { name: /群聊 Alpha/ })).toBeInTheDocument()
    })
    expect(screen.getByRole('tab', { name: /私聊 Beta/ })).toBeInTheDocument()
    expect(screen.getByText('chat.agent.concurrencyBadge 1/2')).toBeInTheDocument()
    const policyBadge = screen.getByText('chat.agent.policyAutoAcceptEdits')
    expect(policyBadge).toBeInTheDocument()
    expect(policyBadge).toHaveAttribute('title', 'chat.agent.policyAutoAcceptEditsDesc')
    expect(screen.getByText('检索来源')).toBeInTheDocument()
    expect(screen.getByText('交叉核对')).toBeInTheDocument()
    expect(screen.getByText('web_fetch')).toBeInTheDocument()
    expect(screen.getByText('正在对比两篇论文的实验口径')).toBeInTheDocument()
    expect(
      screen.getByText(`chat.agent.tokensBadge ${(4200).toLocaleString()}`)
    ).toBeInTheDocument()

    // 取消运行中的单任务
    const cancelButton = screen.getByRole('button', { name: 'chat.agent.cancelTask 群聊 Alpha' })
    fireEvent.click(cancelButton)
    await waitFor(() => {
      expect(api.cancel).toHaveBeenCalledWith({ taskId: 'task-a', scopeKey: 'chat_a' })
    })

    // 通过键盘方向键切换到第一个真实会话 Tab，应过滤事件并显示重置会话按钮
    const allTab = screen.getByRole('tab', { name: 'chat.agent.allSessions' })
    fireEvent.keyDown(allTab, { key: 'ArrowRight' })
    const alphaTab = screen.getByRole('tab', { name: /群聊 Alpha/ })
    expect(alphaTab).toHaveAttribute('aria-selected', 'true')
    expect(screen.getByRole('heading', { name: 'Alpha 调研进度' })).toBeInTheDocument()
    expect(screen.getByText('核心结论').tagName).toBe('STRONG')
    expect(screen.getByText('verified').tagName).toBe('CODE')
    expect(screen.queryByText('拉取资料')).not.toBeInTheDocument()

    // 校验实时权限审批卡片（含超出工作区警示、外部选项原标签与精确 option_id 回传）
    expect(screen.getByText('修改 /etc/hosts')).toBeInTheDocument()
    expect(screen.getByText('chat.agent.outsideWorkspace')).toBeInTheDocument()
    const allowOnceBtn = screen.getByRole('button', { name: /chat\.agent\.allowOnce.*Allow once/ })
    fireEvent.click(allowOnceBtn)
    await waitFor(() => {
      expect(api.respondPermission).toHaveBeenCalledWith('perm-1', 'allow_once', 'opt-allow')
    })

    // 校验动态会话模式与配置项控件
    expect(screen.getByText('chat.agent.sessionControlsTempHint')).toBeInTheDocument()
    const modeSelect = screen.getByLabelText('chat.agent.sessionMode')
    fireEvent.change(modeSelect, { target: { value: 'plan' } })
    await waitFor(() => {
      expect(api.setSessionMode).toHaveBeenCalledWith('chat_a', 'plan')
    })

    const thoughtSelect = screen.getByLabelText('思考深度')
    fireEvent.change(thoughtSelect, { target: { value: 'high' } })
    await waitFor(() => {
      expect(api.setSessionConfig).toHaveBeenCalledWith('chat_a', 'thought_level', 'high')
    })

    const fastToggle = screen.getByRole('button', { name: '快速模式' })
    fireEvent.click(fastToggle)
    await waitFor(() => {
      expect(api.setSessionConfig).toHaveBeenCalledWith('chat_a', 'fast_mode', true)
    })

    const resetButton = screen.getByRole('button', { name: 'chat.agent.resetSession 群聊 Alpha' })
    fireEvent.click(resetButton)
    await waitFor(() => {
      expect(api.resetSession).toHaveBeenCalledWith('chat_a')
    })
  })

  it('renders multiple peer options by optionId, hides unavailable allows, and shows accurate cancel notice', async () => {
    const snap = buildSnapshot()
    snap.pending_permissions = [
      {
        ...snap.pending_permissions![0],
        request_id: 'perm-always-multi',
        options: [
          { option_id: 'opt-always-ls', kind: 'allow_always', name: "Always allow 'ls'" },
          { option_id: 'opt-always-dir', kind: 'allow_always', name: 'Always allow in workspace' },
          { option_id: 'opt-reject-all', kind: 'reject_always', name: 'Always deny' },
        ],
      },
      {
        ...snap.pending_permissions![0],
        request_id: 'perm-empty-options',
        title: '空选项请求',
        options: [],
      },
    ]
    snap.history_generation = 'gen-2'
    snap.history_reset = true
    snap.history_base_index = 1005
    snap.history_next_index = 1007
    snap.events = [
      {
        ...snap.events[0],
        index: 1005,
        id: 'ev-high-1005',
      },
    ]
    const api = makeMockApi()
    api.events = vi.fn().mockResolvedValue(snap)
    api.cancel = vi.fn().mockResolvedValue({
      cancelled: true,
      acknowledged: false,
      session_detached: false,
      stage: 'running',
      task_id: 'task-a',
      scope_key: 'chat_a',
      chat_id: 'chat_a',
      chat_name: '群聊 Alpha',
    })

    render(<AgentWorkspace api={api} titleKey="sidebar.menu.agent" />)

    await waitFor(() => {
      expect(screen.getByText('修改 /etc/hosts')).toBeInTheDocument()
    })
    expect(screen.queryByRole('button', { name: /chat\.agent\.allowOnce/ })).not.toBeInTheDocument()
    expect(
      screen.getByRole('button', { name: /chat\.agent\.allowAlways.*Always allow 'ls'/ })
    ).toBeInTheDocument()
    expect(
      screen.getByRole('button', { name: /chat\.agent\.rejectAlways.*Always deny/ })
    ).toBeInTheDocument()
    // 即使外部 Agent 仅提供持久拒绝 reject_always，也必须保留非持久拒绝（取消本次）按钮。
    const multiCard = document.querySelector('[data-agent-permission="perm-always-multi"]')
    expect(multiCard).not.toBeNull()
    const nonPersistentDenyBtn = Array.from(multiCard!.querySelectorAll('button')).find(
      (btn) => btn.textContent?.trim() === 'chat.agent.rejectOnce'
    )
    expect(nonPersistentDenyBtn).toBeDefined()
    const secondScopeBtn = screen.getByRole('button', {
      name: /chat\.agent\.allowAlways.*Always allow in workspace/,
    })
    fireEvent.click(secondScopeBtn)
    await waitFor(() => {
      expect(api.respondPermission).toHaveBeenCalledWith(
        'perm-always-multi',
        'allow_always',
        'opt-always-dir'
      )
    })

    // 点击取消并收到 acknowledged: false 且 session_detached: false 时，显示取消保留绑定独立提示。
    fireEvent.click(screen.getByRole('button', { name: 'chat.agent.cancelTask 群聊 Alpha' }))
    await waitFor(() => {
      expect(screen.getByText('chat.agent.cancelPreservedNotice')).toBeInTheDocument()
    })
  })

  it('resets send target scope when the selected session tab disappears on a subsequent poll', async () => {
    const firstSnap = buildSnapshot()
    const secondSnap = buildSnapshot()
    // 模拟另一窗口重置了 chat_a，下次轮询 sessions 中不再包含 chat_a。
    secondSnap.sessions = (secondSnap.sessions ?? []).filter((s) => s.scope_key !== 'chat_a')
    secondSnap.active_tasks = []
    secondSnap.pending_permissions = []

    const api = makeMockApi()
    let pollCount = 0
    api.events = vi.fn().mockImplementation(async () => {
      pollCount += 1
      return pollCount === 1 ? firstSnap : secondSnap
    })

    render(<AgentWorkspace api={api} titleKey="sidebar.menu.agent" />)
    await waitFor(() => {
      expect(screen.getByRole('tab', { name: /群聊 Alpha/ })).toBeInTheDocument()
    })
    fireEvent.click(screen.getByRole('tab', { name: /群聊 Alpha/ }))
    expect(screen.getByRole('tab', { name: /群聊 Alpha/ })).toHaveAttribute('aria-selected', 'true')

    // 等待下次轮询移除 chat_a，标签页切回“全部会话”后发送表单必须提交空目标 scope（直连），绝不发往已消失的 chat_a。
    await waitFor(
      () => {
        expect(screen.queryByRole('tab', { name: /群聊 Alpha/ })).not.toBeInTheDocument()
      },
      { timeout: 3000 }
    )
    expect(screen.getByRole('tab', { name: 'chat.agent.allSessions' })).toHaveAttribute(
      'aria-selected',
      'true'
    )
    const input = screen.getByRole('textbox')
    fireEvent.change(input, { target: { value: '发往当前视图的消息' } })
    fireEvent.submit(input.closest('form')!)
    await waitFor(() => {
      expect(api.message).toHaveBeenCalledWith('发往当前视图的消息', '', false)
    })
  })

  it('keeps server-confirmed mode_id and config values instead of reverting to stale manual selections', async () => {
    const snap = buildSnapshot()
    snap.sessions![0].modes = {
      current_mode_id: 'auto',
      available_modes: [
        { id: 'ask', name: '询问模式' },
        { id: 'auto', name: '自动模式' },
      ],
    }
    snap.sessions![0].config_options = [
      {
        id: 'approval_mode',
        name: '审批模式',
        category: 'mode',
        type: 'select',
        current_value: 'auto',
        options: [
          { value: 'ask', name: '询问' },
          { value: 'auto', name: '自动' },
        ],
      },
      {
        id: 'thought_level',
        name: '思考深度',
        category: 'thought_level',
        type: 'select',
        current_value: 'high',
        options: [
          { value: 'low', name: '低' },
          { value: 'high', name: '高' },
        ],
      },
    ]

    const api = makeMockApi()
    api.events = vi.fn().mockResolvedValue(snap)
    api.setSessionMode = vi.fn().mockResolvedValue({
      updated: true,
      scope_key: 'chat_a',
      chat_id: 'chat_a',
      chat_name: '群聊 Alpha',
      session_id: 'ext-1',
      mode_id: 'auto',
    })
    api.setSessionConfig = vi
      .fn()
      .mockResolvedValueOnce({
        updated: true,
        scope_key: 'chat_a',
        chat_id: 'chat_a',
        chat_name: '群聊 Alpha',
        session_id: 'ext-1',
        config_id: 'approval_mode',
        value: 'auto',
      })
      .mockResolvedValueOnce({
        updated: true,
        scope_key: 'chat_a',
        chat_id: 'chat_a',
        chat_name: '群聊 Alpha',
        session_id: 'ext-1',
        config_id: 'thought_level',
        value: 'high',
        config_options: [
          ...snap.sessions![0].config_options!.slice(0, 1),
          {
            ...snap.sessions![0].config_options![1],
            current_value: 'high',
          },
        ],
      })

    render(<AgentWorkspace api={api} titleKey="sidebar.menu.agent" />)
    await waitFor(() => {
      expect(screen.getByRole('tab', { name: /群聊 Alpha/ })).toBeInTheDocument()
    })
    fireEvent.click(screen.getByRole('tab', { name: /群聊 Alpha/ }))

    const modeSelect = screen.getByLabelText('chat.agent.sessionMode') as HTMLSelectElement
    expect(modeSelect.value).toBe('auto')
    fireEvent.change(modeSelect, { target: { value: 'ask' } })
    await waitFor(() => {
      expect(api.setSessionMode).toHaveBeenCalledWith('chat_a', 'ask')
    })
    await waitFor(() => {
      expect((screen.getByLabelText('chat.agent.sessionMode') as HTMLSelectElement).value).toBe(
        'auto'
      )
    })

    const approvalSelect = screen.getByLabelText('审批模式') as HTMLSelectElement
    expect(approvalSelect.value).toBe('auto')
    fireEvent.change(approvalSelect, { target: { value: 'ask' } })
    await waitFor(() => {
      expect(api.setSessionConfig).toHaveBeenCalledWith('chat_a', 'approval_mode', 'ask')
    })
    await waitFor(() => {
      expect((screen.getByLabelText('审批模式') as HTMLSelectElement).value).toBe('auto')
    })

    const thoughtSelect = screen.getByLabelText('思考深度') as HTMLSelectElement
    fireEvent.change(thoughtSelect, { target: { value: 'low' } })
    await waitFor(() => {
      expect(api.setSessionConfig).toHaveBeenCalledWith('chat_a', 'thought_level', 'low')
    })
    await waitFor(() => {
      expect((screen.getByLabelText('思考深度') as HTMLSelectElement).value).toBe('high')
    })
  })

  it('removes dropped config options and clears controls when server returns explicit empty config_options', async () => {
    const snap = buildSnapshot()
    snap.sessions![0].modes = {
      current_mode_id: 'code',
      available_modes: [
        { id: 'code', name: '编码模式' },
        { id: 'plan', name: '规划模式' },
      ],
    }
    snap.sessions![0].config_options = [
      {
        id: 'model',
        name: '模型',
        category: 'model',
        type: 'select',
        current_value: 'pro',
        options: [
          { value: 'pro', name: 'Pro' },
          { value: 'mini', name: 'Mini' },
        ],
      },
      {
        id: 'thought_level',
        name: '思考深度',
        category: 'thought_level',
        type: 'select',
        current_value: 'high',
        options: [
          { value: 'low', name: '低' },
          { value: 'high', name: '高' },
        ],
      },
    ]

    const api = makeMockApi()
    api.events = vi.fn().mockResolvedValue(snap)
    api.setSessionConfig = vi
      .fn()
      .mockResolvedValueOnce({
        updated: true,
        scope_key: 'chat_a',
        chat_id: 'chat_a',
        chat_name: '群聊 Alpha',
        session_id: 'ext-1',
        config_id: 'model',
        value: 'mini',
        config_options: [
          {
            ...snap.sessions![0].config_options![0],
            current_value: 'mini',
          },
        ],
      })
      .mockResolvedValueOnce({
        updated: true,
        scope_key: 'chat_a',
        chat_id: 'chat_a',
        chat_name: '群聊 Alpha',
        session_id: 'ext-1',
        config_id: 'model',
        value: 'pro',
        config_options: [],
      })
    api.setSessionMode = vi.fn().mockResolvedValue({
      updated: true,
      scope_key: 'chat_a',
      chat_id: 'chat_a',
      chat_name: '群聊 Alpha',
      session_id: 'ext-1',
      mode_id: 'plan',
      config_options: [],
    })

    render(<AgentWorkspace api={api} titleKey="sidebar.menu.agent" />)
    await waitFor(() => {
      expect(screen.getByRole('tab', { name: /群聊 Alpha/ })).toBeInTheDocument()
    })
    fireEvent.click(screen.getByRole('tab', { name: /群聊 Alpha/ }))
    expect(screen.getByLabelText('思考深度')).toBeInTheDocument()

    // 1. 切换模型后后端返回只含 [model] 的全量列表，thought_level 必须消失
    fireEvent.change(screen.getByLabelText('模型'), { target: { value: 'mini' } })
    await waitFor(() => {
      expect(screen.queryByLabelText('思考深度')).not.toBeInTheDocument()
    })
    expect((screen.getByLabelText('模型') as HTMLSelectElement).value).toBe('mini')

    // 2. 后端返回显式空数组 [] 时必须清空全部配置项控件
    fireEvent.change(screen.getByLabelText('模型'), { target: { value: 'pro' } })
    await waitFor(() => {
      expect(screen.queryByLabelText('模型')).not.toBeInTheDocument()
    })

    // 3. 模式切换回执带显式 [] 同样保持清空
    fireEvent.change(screen.getByLabelText('chat.agent.sessionMode'), { target: { value: 'plan' } })
    await waitFor(() => {
      expect((screen.getByLabelText('chat.agent.sessionMode') as HTMLSelectElement).value).toBe(
        'plan'
      )
    })
    expect(screen.queryByLabelText('模型')).not.toBeInTheDocument()
  })

  it('keeps chat B permissions enabled while chat A mode change is pending and guards drafts when a target session disappears', async () => {
    const modeDeferred: { resolve?: (value: unknown) => void } = {}
    let currentSessions: AgentSessionSummary[] = [
      {
        scope_key: 'chat_a',
        chat_id: 'chat_a',
        chat_name: '群聊 Alpha',
        external_session_id: 'ext-a',
        state: 'thinking',
        active_task_ids: ['t-a'],
        queued_count: 0,
        started_at: 1,
        elapsed_sec: 119.6,
        last_activity_at: 2,
        active_tool: null,
        last_tool: null,
        plan: [],
        modes: {
          current_mode_id: 'custom_hidden',
          available_modes: [
            { id: 'code', name: 'Code' },
            { id: 'plan', name: 'Plan' },
          ],
        },
        config_options: [],
        stop_reason: null,
        last_error: '',
      },
      {
        scope_key: 'chat_b',
        chat_id: 'chat_b',
        chat_name: '私聊 Beta',
        external_session_id: 'ext-b',
        state: 'tool',
        active_task_ids: ['t-b'],
        queued_count: 0,
        started_at: 1,
        elapsed_sec: 5,
        last_activity_at: 2,
        active_tool: 'run_shell',
        last_tool: 'run_shell',
        plan: [],
        modes: null,
        config_options: [],
        stop_reason: null,
        last_error: '',
      },
    ]

    const api = makeMockApi()
    api.events = vi.fn().mockImplementation(async () => ({
      events: [],
      state: 'thinking',
      error: '',
      backend: 'acp',
      pending: true,
      queued: [],
      history_generation: 'gen-pr2627',
      history_base_index: 0,
      history_next_index: 0,
      history_reset: false,
      session_scope: 'per_chat',
      permission_policy: 'approval_required',
      max_concurrent_turns: 2,
      active_turns_count: 2,
      sessions: currentSessions,
      active_tasks: [
        {
          task_id: 't-a',
          scope_key: 'chat_a',
          chat_id: 'chat_a',
          chat_name: '群聊 Alpha',
          summary: 'A',
          status: 'running',
          created_at: 1,
          started_at: 1,
          finished_at: null,
          elapsed_sec: 119.6,
          external_session_id: 'ext-a',
          active_tool: null,
          last_tool: null,
          tool_calls_count: 0,
          error: '',
        },
      ],
      queued_tasks: [],
      recent_tasks: [],
      pending_permissions: [
        {
          request_id: 'perm-b',
          scope_key: 'chat_b',
          chat_id: 'chat_b',
          chat_name: '私聊 Beta',
          session_id: 'ext-b',
          tool_call_id: 'call-b',
          tool_kind: 'execute',
          title: 'Run shell',
          detail: 'echo hi',
          changed_paths: [],
          paths_unknown: false,
          within_workspace: true,
          options: [{ option_id: 'opt-allow', kind: 'allow_once', name: 'Allow once' }],
          created_at: 1,
          waiting_sec: 1,
        },
      ],
    }))
    api.setSessionMode = vi.fn().mockImplementation(
      () =>
        new Promise((resolve) => {
          modeDeferred.resolve = resolve
        })
    )

    render(<AgentWorkspace api={api} titleKey="sidebar.menu.agent" />)
    await waitFor(() => {
      expect(screen.getByRole('tab', { name: /群聊 Alpha/ })).toBeInTheDocument()
    })

    // 119.6s 应四舍五入进位为 2m0s 而不是 1m60s
    expect(screen.getByText('2m0s')).toBeInTheDocument()

    // 选中群聊 Alpha，未在列表中的 current_mode_id 也应正常显示
    fireEvent.click(screen.getByRole('tab', { name: /群聊 Alpha/ }))
    const modeSelect = screen.getByLabelText('chat.agent.sessionMode') as HTMLSelectElement
    expect(modeSelect.value).toBe('custom_hidden')

    // 发起慢模式切换（挂起 actionBusy），同时切到全部会话点击聊 B 的审批按钮应仍可用
    fireEvent.change(modeSelect, { target: { value: 'plan' } })
    fireEvent.click(screen.getByRole('tab', { name: 'chat.agent.allSessions' }))
    const allowBtn = screen.getByRole('button', { name: /chat\.agent\.allowOnce/ })
    expect(allowBtn).not.toBeDisabled()
    fireEvent.click(allowBtn)
    await waitFor(() => {
      expect(api.respondPermission).toHaveBeenCalledWith('perm-b', 'allow_once', 'opt-allow')
    })

    // 结束模式切换
    modeDeferred.resolve?.({
      updated: true,
      scope_key: 'chat_a',
      chat_id: 'chat_a',
      chat_name: '群聊 Alpha',
      session_id: 'ext-a',
      mode_id: 'plan',
    })
    await waitFor(() => {
      expect(screen.getByRole('button', { name: 'chat.agent.pause' })).not.toBeDisabled()
    })

    // 在群聊 Alpha 输入草稿，随后另一窗口重置群聊 Alpha 使其在下一次轮询中消失
    fireEvent.click(screen.getByRole('tab', { name: /群聊 Alpha/ }))
    const input = screen.getByLabelText('chat.agent.message') as HTMLInputElement
    fireEvent.change(input, { target: { value: '发给群A的草稿' } })
    currentSessions = currentSessions.filter((s) => s.scope_key !== 'chat_a')

    await waitFor(
      () => {
        expect(screen.getByText('chat.agent.staleDraftNotice 群聊 Alpha')).toBeInTheDocument()
      },
      { timeout: 3000 }
    )
    expect(input.value).toBe('发给群A的草稿')
    const sendBtn = screen.getByRole('button', { name: 'chat.agent.send' })
    expect(sendBtn).toBeDisabled()
    // 再次点击当前已选中的“全部会话”标签不得解除草稿保护
    fireEvent.click(screen.getByRole('tab', { name: 'chat.agent.allSessions' }))
    expect(sendBtn).toBeDisabled()
    expect(api.message).not.toHaveBeenCalled()

    // 用户点击“确认改发至当前目标”后方可显式发送
    fireEvent.click(screen.getByRole('button', { name: 'chat.agent.confirmSendToCurrentTarget' }))
    expect(sendBtn).not.toBeDisabled()
    fireEvent.click(sendBtn)
    await waitFor(() => {
      expect(api.message).toHaveBeenCalledWith('发给群A的草稿', '', false)
    })
  })

  it('shows composer target bar, defaults chat tab sends to WebUI-only, resets reply-to-chat toggle on tab switch, and renders dismissible legacy notice', async () => {
    const snap = buildSnapshot()
    snap.legacy_shared_session_present = true
    const api = makeMockApi()
    api.events = vi.fn().mockResolvedValue(snap)

    render(<AgentWorkspace api={api} titleKey="sidebar.menu.agent" />)
    await waitFor(() => {
      expect(screen.getByRole('tab', { name: /群聊 Alpha/ })).toBeInTheDocument()
    })

    // 1. 升级提示条可见且可关闭
    const legacyBanner = document.querySelector('[data-legacy-shared-session-notice="true"]')
    expect(legacyBanner).not.toBeNull()
    expect(legacyBanner?.textContent).toContain('chat.agent.legacySharedSessionNotice')
    fireEvent.click(screen.getByRole('button', { name: 'chat.agent.dismissLegacyNotice' }))
    expect(document.querySelector('[data-legacy-shared-session-notice="true"]')).toBeNull()

    // 2. 全部会话视图下目标栏显示直连，不显示回传复选框
    const targetBar = document.querySelector('[data-composer-target-bar="true"]')
    expect(targetBar).not.toBeNull()
    expect(screen.queryByRole('checkbox', { name: 'chat.agent.allowReplyToChat' })).not.toBeInTheDocument()

    // 3. 切换到真实聊天标签：默认仅 WebUI 显示，不发回原聊天
    fireEvent.click(screen.getByRole('tab', { name: /群聊 Alpha/ }))
    const replyToggle = screen.getByRole('checkbox', {
      name: 'chat.agent.allowReplyToChat',
    }) as HTMLInputElement
    expect(replyToggle.checked).toBe(false)
    const composerBar = document.querySelector('[data-composer-target-bar="true"]')
    expect(composerBar).toHaveAttribute('data-reply-to-chat', 'false')
    expect(composerBar?.textContent).toContain('chat.agent.targetContextWebuiOnly')

    const input = screen.getByLabelText('chat.agent.message') as HTMLInputElement
    fireEvent.change(input, { target: { value: '仅在WebUI执行' } })
    fireEvent.submit(input.closest('form')!)
    await waitFor(() => {
      expect(api.message).toHaveBeenCalledWith('仅在WebUI执行', 'chat_a', false)
    })

    // 4. 显式勾选回传复选框后，发送携带 replyToChat=true
    fireEvent.click(replyToggle)
    expect(replyToggle.checked).toBe(true)
    expect(document.querySelector('[data-composer-target-bar="true"]')).toHaveAttribute(
      'data-reply-to-chat',
      'true'
    )
    fireEvent.change(input, { target: { value: '回传到群聊' } })
    fireEvent.submit(input.closest('form')!)
    await waitFor(() => {
      expect(api.message).toHaveBeenCalledWith('回传到群聊', 'chat_a', true)
    })

    // 5. 切换到另一个聊天标签后，复选框必须自动复位为未勾选
    fireEvent.click(screen.getByRole('tab', { name: /私聊 Beta/ }))
    const replyToggleAfterSwitch = screen.getByRole('checkbox', {
      name: 'chat.agent.allowReplyToChat',
    }) as HTMLInputElement
    expect(replyToggleAfterSwitch.checked).toBe(false)
  })
})
