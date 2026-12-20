import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import * as memoryApi from '@/lib/memory-api'
import type { MemoryProfileEvidencePayload, MemoryProfileItemPayload } from '@/lib/memory-api'

import { useMemoryProfileConsole } from '../../hooks/useMemoryProfileConsole'
import { ProfileMaintenancePanel } from '../ProfileMaintenancePanel'
import { ProfileSearchPanel } from '../ProfileSearchPanel'

// toast 桩：用 hoisted 保证 vi.mock 工厂内能引用同一个实例
const toastMock = vi.hoisted(() => vi.fn())

vi.mock('@/hooks/use-toast', () => ({ useToast: () => ({ toast: toastMock }) }))

// 组件消费的人物画像 API 全部打桩，避免真实请求
vi.mock('@/lib/memory-api', () => ({
  correctMemoryProfileEvidence: vi.fn(),
  deleteMemoryProfileAliases: vi.fn(),
  deleteMemoryProfileOverride: vi.fn(),
  getMemoryProfileAliases: vi.fn(),
  getMemoryProfileEvidence: vi.fn(),
  getMemoryProfiles: vi.fn(),
  queryMemoryProfile: vi.fn(),
  searchMemoryProfiles: vi.fn(),
  setMemoryProfileAliases: vi.fn(),
  setMemoryProfileOverride: vi.fn(),
}))

/** 构造一条画像库条目 */
function makeProfile(overrides: Partial<MemoryProfileItemPayload> = {}): MemoryProfileItemPayload {
  return {
    person_id: 'p1',
    person_name: '张三',
    profile_version: 3,
    profile_text: '张三的画像',
    has_manual_override: true,
    manual_override: { override_text: '人工画像文本' },
    ...overrides,
  }
}

/** 构造画像证据载荷，person_id 跟随请求方便断言展示归属 */
function makeEvidencePayload(personId: string): MemoryProfileEvidencePayload {
  return {
    success: true,
    person_id: personId,
    profile_text: '证据画像文本',
    auto_profile_text: '自动画像文本',
    has_manual_override: true,
    evidence_count: 2,
    evidence: [
      {
        evidence_key: 'ek1',
        evidence_type: 'relation',
        hash: 'h1',
        content: '关系证据内容',
        source: '来源A',
        confidence: 0.87,
        deletable: true,
      },
      {
        evidence_type: 'person_fact',
        hash: 'h2',
        content: '事实证据内容',
        score: 1.5,
        deletable: false,
        not_deletable_reason: '系统内置',
      },
    ],
  }
}

beforeEach(() => {
  vi.mocked(memoryApi.getMemoryProfiles).mockResolvedValue({
    success: true,
    items: [
      makeProfile(),
      makeProfile({
        person_id: 'p2',
        person_name: '李四',
        profile_version: 1,
        profile_text: '李四的画像',
        has_manual_override: false,
        manual_override: null,
      }),
    ],
  })
  vi.mocked(memoryApi.getMemoryProfileEvidence).mockImplementation(async ({ personId }) =>
    makeEvidencePayload(personId)
  )
  vi.mocked(memoryApi.getMemoryProfileAliases).mockImplementation(async (personId) => ({
    success: true,
    person_id: personId,
    primary_name: personId === 'p1' ? '张三' : '李四',
    derived_aliases: personId === 'p1' ? ['张三', '小张'] : ['李四'],
    suggested_aliases: personId === 'p1' ? ['产品经理'] : [],
    manual_aliases: personId === 'p1' ? ['张三', '阿三'] : [],
    effective_aliases: personId === 'p1' ? ['张三', '阿三'] : ['李四'],
    has_override: personId === 'p1',
  }))
  vi.mocked(memoryApi.searchMemoryProfiles).mockResolvedValue({
    success: true,
    items: [
      makeProfile({
        person_id: 'p9',
        person_name: '王五',
        profile_text: '王五的画像',
        has_manual_override: false,
        manual_override: null,
      }),
    ],
  })
  vi.mocked(memoryApi.queryMemoryProfile).mockResolvedValue({
    success: true,
    person_id: 'p9',
    profile_text: '查询得到的画像',
  })
  vi.mocked(memoryApi.setMemoryProfileOverride).mockResolvedValue({ success: true })
  vi.mocked(memoryApi.deleteMemoryProfileOverride).mockResolvedValue({
    success: true,
    deleted: true,
  })
  vi.mocked(memoryApi.setMemoryProfileAliases).mockResolvedValue({
    success: true,
    person_id: 'p1',
    effective_aliases: ['张三', '三哥'],
    has_override: true,
    refresh_queued: true,
  })
  vi.mocked(memoryApi.deleteMemoryProfileAliases).mockResolvedValue({
    success: true,
    person_id: 'p1',
    effective_aliases: ['张三', '小张'],
    has_override: false,
    deleted: true,
    refresh_queued: true,
  })
  vi.mocked(memoryApi.correctMemoryProfileEvidence).mockResolvedValue({
    success: true,
    operation_id: 'op-1',
    refreshed_evidence: { ...makeEvidencePayload('p1'), evidence: [], evidence_count: 0 },
  })
})

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

/**
 * 两个面板共享同一份 useMemoryProfileConsole 状态（查询侧在记忆查询，维护侧在记忆检修），
 * 因此测试把它们挂在同一个 harness 下渲染，还原页面里的真实数据流。
 */
function ProfileConsoleHarness({ initialPersonId }: { initialPersonId?: string }) {
  const profile = useMemoryProfileConsole({
    active: true,
    initialPersonId,
    locateToken: initialPersonId ? 1 : 0,
  })
  return (
    <div>
      <div data-testid="profile-search-panel">
        <ProfileSearchPanel profile={profile} />
      </div>
      <div data-testid="profile-maintenance-panel">
        <ProfileMaintenancePanel profile={profile} />
      </div>
    </div>
  )
}

/** 渲染组件并等待首次画像库加载完成 */
async function renderManager(initialPersonId?: string) {
  render(<ProfileConsoleHarness initialPersonId={initialPersonId} />)
  await waitFor(() => {
    expect(memoryApi.getMemoryProfiles).toHaveBeenCalled()
  })
}

/**
 * 点开某人的画像详情弹窗。
 * 必须限定在画像列表行内：别名维护区的徽标也会渲染同样的姓名文本，
 * 直接 getByText(name) 会命中多个元素。
 */
async function openProfileDetail(name: string) {
  const rowName = screen
    .getAllByText(name)
    .find((element) => element.closest('[data-profile-person-row="true"]'))
  if (!rowName) {
    throw new Error(`未在画像列表中找到 ${name} 所在行`)
  }
  fireEvent.click(rowName)
  await screen.findByRole('dialog', { name: '画像详情' })
}

describe('ProfileConsole 画像库加载', () => {
  it('展示待确认事实总数', async () => {
    vi.mocked(memoryApi.getMemoryProfileEvidence).mockResolvedValue({
      ...makeEvidencePayload('p1'),
      uncertain_fact_count: 257,
    })
    await renderManager()
    await openProfileDetail('张三')
    expect(await screen.findByText(/待确认事实 257 条/)).toBeInTheDocument()
  })

  it('画像详情默认收起，点击候选项才弹出弹窗，关闭后回到列表', async () => {
    await renderManager()

    // 详情不再常驻：初始只有查询与列表，没有详情弹窗
    expect(screen.queryByRole('dialog', { name: '画像详情' })).not.toBeInTheDocument()
    expect(screen.queryByDisplayValue('证据画像文本')).not.toBeInTheDocument()

    // 重复选中同一人物不会再清空证据，弹窗直接展示证据画像文本
    await openProfileDetail('张三')
    expect(await screen.findByDisplayValue('证据画像文本')).toBeInTheDocument()

    // 关闭后弹窗卸载，列表仍在
    fireEvent.keyDown(document.body, { key: 'Escape' })
    await waitFor(() => {
      expect(screen.queryByRole('dialog', { name: '画像详情' })).not.toBeInTheDocument()
    })
    expect(screen.queryByText('人物画像查询')).not.toBeInTheDocument()
  })

  it('挂载时加载画像库并自动选中第一个人物，同时拉取其证据', async () => {
    await renderManager()
    expect(memoryApi.getMemoryProfiles).toHaveBeenCalledWith(80)
    expect(await screen.findByText('张三')).toBeInTheDocument()
    expect(screen.getByText('李四')).toBeInTheDocument()
    // 有画像覆写的行展示徽章（限定在张三所在列表项内查询）
    const row = screen
      .getAllByText('张三')
      .map((item) => item.closest('[data-profile-person-row="true"]'))
      .find(Boolean)
    expect(row).toBeTruthy()
    expect(within(row as HTMLElement).getByText('画像覆写')).toBeInTheDocument()
    // 自动选中 p1 后按默认证据数量 12 拉取证据
    await waitFor(() => {
      expect(memoryApi.getMemoryProfileEvidence).toHaveBeenCalledWith({
        personId: 'p1',
        limit: 12,
        forceRefresh: false,
      })
    })
    // 画像覆写编辑框回填 manual_override 的 override_text
    expect(await screen.findByDisplayValue('人工画像文本')).toBeInTheDocument()
    expect(screen.getByText('当前编辑对象：张三')).toBeInTheDocument()
  })

  it('画像库加载失败时弹出错误 toast 并显示空态', async () => {
    vi.mocked(memoryApi.getMemoryProfiles).mockRejectedValue(new Error('服务不可用'))
    await renderManager()
    await waitFor(() => {
      expect(toastMock).toHaveBeenCalledWith(
        expect.objectContaining({
          title: '加载人物画像失败',
          description: '服务不可用',
          variant: 'destructive',
        })
      )
    })
    expect(screen.getByText('还没有人物画像快照')).toBeInTheDocument()
  })

  it('点击列表另一行切换选中：证据重新拉取且覆写编辑框重置', async () => {
    await renderManager()
    await screen.findByDisplayValue('人工画像文本')

    fireEvent.click(screen.getByText('李四'))
    await waitFor(() => {
      expect(memoryApi.getMemoryProfileEvidence).toHaveBeenLastCalledWith({
        personId: 'p2',
        limit: 12,
        forceRefresh: false,
      })
    })
    // p2 没有 manual_override，编辑框清空
    expect(screen.queryByDisplayValue('人工画像文本')).not.toBeInTheDocument()
  })
})

describe('ProfileConsole 查询流程', () => {
  it('没有任何查询条件时提交只弹提示，不发起请求', async () => {
    await renderManager()
    fireEvent.click(screen.getByRole('button', { name: '切换为精确查询' }))
    fireEvent.click(screen.getByRole('button', { name: '查询' }))
    await waitFor(() => {
      expect(toastMock).toHaveBeenCalledWith(
        expect.objectContaining({
          title: '请输入查询条件',
          description: '请填写平台和用户账号。',
          variant: 'destructive',
        })
      )
    })
    expect(memoryApi.searchMemoryProfiles).not.toHaveBeenCalled()
    expect(memoryApi.queryMemoryProfile).not.toHaveBeenCalled()
  })

  it('关键词框直接输入 person_id 也能定位人物（原高级查询已并入）', async () => {
    vi.mocked(memoryApi.getMemoryProfiles).mockResolvedValue({ success: true, items: [] })
    // 后端按关键词会把 person_id 一并纳入匹配，这里模拟命中该 person_id
    vi.mocked(memoryApi.searchMemoryProfiles).mockResolvedValue({
      success: true,
      items: [
        {
          person_id: 'person-direct',
          person_name: '直接查询',
          profile_text: '直接查询得到的画像',
          has_manual_override: false,
          manual_override: null,
        },
      ],
    })
    await renderManager()
    // 查询表单里已无独立的 person_id 高级入口
    expect(screen.queryByLabelText('person_id')).not.toBeInTheDocument()

    vi.mocked(memoryApi.getMemoryProfileAliases).mockClear()
    fireEvent.change(screen.getByLabelText('人物关键词'), {
      target: { value: 'person-direct' },
    })
    // 未提交前不应触发别名加载
    await act(async () => {
      await Promise.resolve()
    })
    expect(memoryApi.getMemoryProfileAliases).not.toHaveBeenCalled()

    fireEvent.click(screen.getByRole('button', { name: '查询' }))
    await waitFor(() => {
      expect(memoryApi.searchMemoryProfiles).toHaveBeenCalledWith({
        personKeyword: 'person-direct',
        limit: 80,
      })
    })
    // 命中后定位到该人物，别名随之加载
    await waitFor(() => {
      expect(memoryApi.getMemoryProfileAliases).toHaveBeenCalledWith('person-direct')
    })
  })

  it('仅填关键词时走画像检索并更新候选列表', async () => {
    await renderManager()
    fireEvent.change(screen.getByLabelText('人物关键词'), { target: { value: ' 王五 ' } })
    fireEvent.click(screen.getByRole('button', { name: '查询' }))

    await waitFor(() => {
      expect(memoryApi.searchMemoryProfiles).toHaveBeenCalledWith({
        personKeyword: '王五',
        limit: 80,
      })
    })
    await waitFor(() => {
      expect(toastMock).toHaveBeenCalledWith(
        expect.objectContaining({
          title: '人物画像检索完成',
          description: '命中 1 个画像。',
        })
      )
    })
    const searchPanel = screen.getByTestId('profile-search-panel')
    expect(screen.queryByText('检索结果')).not.toBeInTheDocument()
    expect(await within(searchPanel).findByText('王五')).toBeInTheDocument()
    // 原画像库条目被替换
    expect(within(searchPanel).queryByText('张三')).not.toBeInTheDocument()
  })

  it('切回精确查询后忽略模糊查询中保留的关键词', async () => {
    await renderManager()
    fireEvent.change(screen.getByLabelText('人物关键词'), { target: { value: '王五' } })
    fireEvent.click(screen.getByRole('button', { name: '切换为精确查询' }))
    fireEvent.change(screen.getByLabelText('平台'), { target: { value: 'qq' } })
    fireEvent.change(screen.getByLabelText('用户账号'), { target: { value: '10086' } })
    fireEvent.click(screen.getByRole('button', { name: '查询' }))

    await waitFor(() => {
      expect(memoryApi.queryMemoryProfile).toHaveBeenCalledWith({
        personId: '',
        personKeyword: '',
        platform: 'qq',
        userId: '10086',
        limit: 12,
        forceRefresh: false,
      })
    })
  })

  it('切到模糊查询后忽略精确查询中保留的平台账号', async () => {
    await renderManager()
    fireEvent.click(screen.getByRole('button', { name: '切换为精确查询' }))
    fireEvent.change(screen.getByLabelText('平台'), { target: { value: 'qq' } })
    fireEvent.change(screen.getByLabelText('用户账号'), { target: { value: '10086' } })
    fireEvent.click(screen.getByRole('button', { name: '切换为模糊查询' }))
    fireEvent.change(screen.getByLabelText('人物关键词'), { target: { value: '王五' } })
    fireEvent.click(screen.getByRole('button', { name: '查询' }))

    await waitFor(() => {
      expect(memoryApi.searchMemoryProfiles).toHaveBeenCalledWith({
        personKeyword: '王五',
        limit: 80,
      })
    })
    expect(memoryApi.queryMemoryProfile).not.toHaveBeenCalled()
  })

  it('平台加账号定位时先查询画像再检索列表并拉取证据', async () => {
    await renderManager()
    fireEvent.click(screen.getByRole('button', { name: '切换为精确查询' }))
    fireEvent.change(screen.getByLabelText('平台'), { target: { value: 'qq' } })
    fireEvent.change(screen.getByLabelText('用户账号'), { target: { value: '10086' } })
    fireEvent.click(screen.getByRole('button', { name: '查询' }))

    await waitFor(() => {
      expect(memoryApi.queryMemoryProfile).toHaveBeenCalledWith({
        personId: '',
        personKeyword: '',
        platform: 'qq',
        userId: '10086',
        limit: 12,
        forceRefresh: false,
      })
    })
    await waitFor(() => {
      expect(memoryApi.searchMemoryProfiles).toHaveBeenCalledWith({
        personId: 'p9',
        personKeyword: '',
        platform: 'qq',
        userId: '10086',
        limit: 80,
      })
    })
    // 查询命中的 person_id 用于拉取证据
    await waitFor(() => {
      expect(memoryApi.getMemoryProfileEvidence).toHaveBeenLastCalledWith({
        personId: 'p9',
        limit: 12,
        forceRefresh: false,
      })
    })
    await waitFor(() => {
      expect(toastMock).toHaveBeenCalledWith(
        expect.objectContaining({ title: '人物画像查询完成', description: '已获取画像结果。' })
      )
    })
  })

  it('查询返回 success=false 时弹出失败 toast', async () => {
    vi.mocked(memoryApi.queryMemoryProfile).mockResolvedValue({
      success: false,
      error: '人物不存在',
    })
    await renderManager()
    fireEvent.click(screen.getByRole('button', { name: '切换为精确查询' }))
    fireEvent.change(screen.getByLabelText('平台'), { target: { value: 'qq' } })
    fireEvent.change(screen.getByLabelText('用户账号'), { target: { value: '10086' } })
    fireEvent.click(screen.getByRole('button', { name: '查询' }))

    await waitFor(() => {
      expect(toastMock).toHaveBeenCalledWith(
        expect.objectContaining({
          title: '人物画像查询失败',
          description: '人物不存在',
          variant: 'destructive',
        })
      )
    })
  })

  it('initialPersonId 会直接定位画像并展开详情', async () => {
    await renderManager('p-init')

    // 高级入口已并入关键词查询；定位由外部跳转直接驱动，并展开该人物详情
    expect(await screen.findByRole('dialog', { name: '画像详情' })).toBeInTheDocument()
    await waitFor(() => {
      expect(memoryApi.queryMemoryProfile).toHaveBeenCalledWith({
        personId: 'p-init',
        personKeyword: '',
        platform: '',
        userId: '',
        limit: 12,
        forceRefresh: false,
      })
    })
    await waitFor(() => {
      expect(memoryApi.searchMemoryProfiles).toHaveBeenCalledWith({
        personId: 'p-init',
        limit: 80,
      })
    })
    await waitFor(() => {
      expect(memoryApi.getMemoryProfileEvidence).toHaveBeenCalledTimes(1)
      expect(memoryApi.getMemoryProfileEvidence).toHaveBeenCalledWith({
        personId: 'p-init',
        limit: 12,
        forceRefresh: false,
      })
    })
    expect(memoryApi.getMemoryProfileEvidence).not.toHaveBeenCalledWith(
      expect.objectContaining({ personId: 'p1' })
    )
  })
})

describe('ProfileConsole 证据展示与纠错', () => {
  it('渲染证据行：类型徽章、置信度/分数与不可删除原因', async () => {
    await renderManager()
    expect(await screen.findByText('关系证据内容')).toBeInTheDocument()
    expect(screen.getByText('关系')).toBeInTheDocument()
    expect(screen.getByText('人物事实')).toBeInTheDocument()
    expect(screen.getByText('置信度 0.87')).toBeInTheDocument()
    expect(screen.getByText('分数 1.50')).toBeInTheDocument()
    expect(screen.getByText(/2 条证据/)).toBeInTheDocument()
    // 可删除项渲染纠错按钮，不可删除项展示原因
    expect(screen.getByRole('button', { name: /纠错并刷新/ })).toBeInTheDocument()
    expect(screen.getByText('系统内置')).toBeInTheDocument()
  })

  it('存在画像覆写时可在覆写与自动画像之间切换展示', async () => {
    await renderManager()
    // 打开详情弹窗后默认展示证据里的画像文本
    await openProfileDetail('张三')
    expect(await screen.findByDisplayValue('证据画像文本')).toBeInTheDocument()

    // 精确的可访问名匹配不会命中「保存画像覆写」「删除画像覆写」
    fireEvent.click(screen.getByRole('button', { name: '自动画像' }))
    expect(screen.getByDisplayValue('自动画像文本')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: '画像覆写' }))
    expect(screen.getByDisplayValue('证据画像文本')).toBeInTheDocument()
  })

  it('纠错证据：取消 confirm 不调用，确认后调用并应用刷新结果', async () => {
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(false)
    await renderManager()
    const correctButton = await screen.findByRole('button', { name: /纠错并刷新/ })

    fireEvent.click(correctButton)
    expect(confirmSpy).toHaveBeenCalledWith('确认停用/删除这条支撑证据并刷新画像？')
    expect(memoryApi.correctMemoryProfileEvidence).not.toHaveBeenCalled()

    confirmSpy.mockReturnValue(true)
    fireEvent.click(correctButton)
    await waitFor(() => {
      expect(memoryApi.correctMemoryProfileEvidence).toHaveBeenCalledWith({
        person_id: 'p1',
        evidence_type: 'relation',
        hash: 'h1',
        requested_by: 'knowledge_base',
        reason: 'profile_evidence_correction',
        refresh: true,
        limit: 12,
      })
    })
    await waitFor(() => {
      expect(toastMock).toHaveBeenCalledWith(
        expect.objectContaining({ title: '画像证据已纠错', description: '删除记录 op-1' })
      )
    })
    // 应用 refreshed_evidence（证据清空）后展示空态
    expect(await screen.findByText('当前没有可展示的支撑证据')).toBeInTheDocument()
    // 纠错成功后重新加载画像库
    expect(memoryApi.getMemoryProfiles).toHaveBeenCalledTimes(2)
  })

  it('纠错接口返回 success=false 时弹出失败 toast', async () => {
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    vi.mocked(memoryApi.correctMemoryProfileEvidence).mockResolvedValue({
      success: false,
      error: '证据已被移除',
    })
    await renderManager()
    fireEvent.click(await screen.findByRole('button', { name: /纠错并刷新/ }))

    await waitFor(() => {
      expect(toastMock).toHaveBeenCalledWith(
        expect.objectContaining({
          title: '画像证据纠错失败',
          description: '证据已被移除',
          variant: 'destructive',
        })
      )
    })
  })
})

describe('ProfileConsole 画像覆写', () => {
  it('未选中任何人物时保存只弹提示，不调用接口', async () => {
    vi.mocked(memoryApi.getMemoryProfiles).mockResolvedValue({ success: true, items: [] })
    await renderManager()
    // 空库时列表给出空态；覆写卡提示需先选人
    expect(screen.getByText('还没有人物画像快照')).toBeInTheDocument()
    expect(
      screen.getByText('请先在「记忆查询 → 人物画像」中选择或查询一个 person_id。')
    ).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: /保存画像覆写/ }))
    await waitFor(() => {
      expect(toastMock).toHaveBeenCalledWith(
        expect.objectContaining({ title: '缺少人物 ID', variant: 'destructive' })
      )
    })
    expect(memoryApi.setMemoryProfileOverride).not.toHaveBeenCalled()
    // 删除按钮在无人物时禁用
    expect(screen.getByRole('button', { name: /删除画像覆写/ })).toBeDisabled()
  })

  it('保存覆写：以固定的 updated_by/source 提交并刷新画像库与证据', async () => {
    await renderManager()
    const overrideInput = await screen.findByDisplayValue('人工画像文本')
    fireEvent.change(overrideInput, { target: { value: '新的人工画像' } })
    fireEvent.click(screen.getByRole('button', { name: /保存画像覆写/ }))

    await waitFor(() => {
      expect(memoryApi.setMemoryProfileOverride).toHaveBeenCalledWith({
        person_id: 'p1',
        override_text: '新的人工画像',
        updated_by: 'knowledge_base',
        source: 'webui',
      })
    })
    await waitFor(() => {
      expect(toastMock).toHaveBeenCalledWith({ title: '人物画像覆写已保存' })
    })
    // 保存成功后重新加载画像库
    expect(memoryApi.getMemoryProfiles).toHaveBeenCalledTimes(2)
  })

  it('保存覆写失败时弹出错误 toast', async () => {
    vi.mocked(memoryApi.setMemoryProfileOverride).mockRejectedValue(new Error('写入被拒绝'))
    await renderManager()
    await screen.findByDisplayValue('人工画像文本')
    fireEvent.click(screen.getByRole('button', { name: /保存画像覆写/ }))

    await waitFor(() => {
      expect(toastMock).toHaveBeenCalledWith(
        expect.objectContaining({
          title: '保存人物画像覆写失败',
          description: '写入被拒绝',
          variant: 'destructive',
        })
      )
    })
  })

  it('删除覆写：取消 confirm 不调用，确认后删除并清空编辑框', async () => {
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(false)
    await renderManager()
    await screen.findByDisplayValue('人工画像文本')

    fireEvent.click(screen.getByRole('button', { name: /删除画像覆写/ }))
    expect(confirmSpy).toHaveBeenCalledWith('确认删除 p1 的人物画像覆写？')
    expect(memoryApi.deleteMemoryProfileOverride).not.toHaveBeenCalled()

    confirmSpy.mockReturnValue(true)
    fireEvent.click(screen.getByRole('button', { name: /删除画像覆写/ }))
    await waitFor(() => {
      expect(memoryApi.deleteMemoryProfileOverride).toHaveBeenCalledWith('p1')
    })
    await waitFor(() => {
      expect(toastMock).toHaveBeenCalledWith({ title: '人物画像覆写已删除' })
    })
  })
})

describe('ProfileConsole 别名维护', () => {
  it('切换人物后忽略前一个人物延迟返回的别名', async () => {
    let resolveFirstAliases:
      | ((value: Awaited<ReturnType<typeof memoryApi.getMemoryProfileAliases>>) => void)
      | undefined
    const firstAliases = new Promise<Awaited<ReturnType<typeof memoryApi.getMemoryProfileAliases>>>(
      (resolve) => {
        resolveFirstAliases = resolve
      }
    )
    vi.mocked(memoryApi.getMemoryProfileAliases).mockImplementation(async (personId) => {
      if (personId === 'p1') {
        return firstAliases
      }
      return {
        success: true,
        person_id: personId,
        primary_name: '李四',
        derived_aliases: ['李四'],
        suggested_aliases: [],
        manual_aliases: [],
        effective_aliases: ['李四'],
        has_override: false,
      }
    })

    await renderManager()
    fireEvent.click(await screen.findByText('李四'))

    await waitFor(() => {
      expect(screen.getByLabelText('当前有效别名')).toHaveValue('李四')
    })

    await act(async () => {
      resolveFirstAliases?.({
        success: true,
        person_id: 'p1',
        primary_name: '张三',
        derived_aliases: ['张三'],
        suggested_aliases: [],
        manual_aliases: ['过期别名'],
        effective_aliases: ['过期别名'],
        has_override: true,
      })
      await firstAliases
    })

    expect(screen.getByLabelText('当前有效别名')).toHaveValue('李四')
  })

  it('加载有效别名，保存完整集合并触发画像刷新', async () => {
    await renderManager()

    const aliasInput = await screen.findByLabelText('当前有效别名')
    // 别名是异步加载的：findByLabelText 只保证输入框已渲染，值要等载荷到达才有内容
    await waitFor(() => expect(aliasInput).toHaveValue('张三\n阿三'))
    expect(screen.getByText('人工别名生效中')).toBeInTheDocument()
    expect(screen.getByText('可信自动别名')).toBeInTheDocument()
    expect(screen.getByText('小张')).toBeInTheDocument()

    fireEvent.change(aliasInput, { target: { value: '张三\n三哥，老张' } })
    fireEvent.click(screen.getByRole('button', { name: /保存别名/ }))

    await waitFor(() => {
      expect(memoryApi.setMemoryProfileAliases).toHaveBeenCalledWith({
        person_id: 'p1',
        aliases: ['张三', '三哥', '老张'],
        updated_by: 'knowledge_base',
        source: 'webui',
      })
    })
    await waitFor(() => {
      expect(memoryApi.getMemoryProfileEvidence).toHaveBeenLastCalledWith({
        personId: 'p1',
        limit: 12,
        forceRefresh: true,
      })
    })
  })

  it('共同出现候选不会自动生效，确认后才加入编辑列表', async () => {
    await renderManager()

    const aliasInput = await screen.findByLabelText('当前有效别名')
    await waitFor(() => expect(aliasInput).toHaveValue('张三\n阿三'))
    expect((aliasInput as HTMLTextAreaElement).value).not.toContain('产品经理')

    fireEvent.click(screen.getByRole('button', { name: '加入 产品经理' }))

    expect(aliasInput).toHaveValue('张三\n阿三\n产品经理')
    expect(screen.getByRole('button', { name: '已加入 产品经理' })).toBeDisabled()
  })

  it('恢复可信自动别名会删除人工覆盖', async () => {
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    await renderManager()

    const restoreButton = screen.getByRole('button', { name: /恢复可信自动别名/ })
    await waitFor(() => expect(restoreButton).toBeEnabled())
    fireEvent.click(restoreButton)

    await waitFor(() => {
      expect(memoryApi.deleteMemoryProfileAliases).toHaveBeenCalledWith('p1')
    })
    expect(window.confirm).toHaveBeenCalledWith('确认恢复 p1 的可信自动别名？')
  })
})

describe('ProfileConsole 空列表与检索失败', () => {
  it('画像库首次加载中展示空列表加载态', async () => {
    let resolveProfiles:
      | ((value: Awaited<ReturnType<typeof memoryApi.getMemoryProfiles>>) => void)
      | undefined
    const profilesPromise = new Promise<Awaited<ReturnType<typeof memoryApi.getMemoryProfiles>>>(
      (resolve) => {
        resolveProfiles = resolve
      }
    )
    vi.mocked(memoryApi.getMemoryProfiles).mockReturnValue(profilesPromise)

    await renderManager()
    expect(await screen.findByRole('status', { name: '加载中' })).toBeInTheDocument()

    await act(async () => {
      resolveProfiles?.({ success: true, items: [makeProfile()] })
      await profilesPromise
    })
    await waitFor(() => {
      expect(screen.getAllByText('张三').length).toBeGreaterThan(0)
    })
  })

  it('模糊检索无命中时展示搜索空态', async () => {
    vi.mocked(memoryApi.searchMemoryProfiles).mockResolvedValue({ success: true, items: [] })
    await renderManager()
    fireEvent.change(screen.getByLabelText('人物关键词'), { target: { value: '不存在的人' } })
    fireEvent.click(screen.getByRole('button', { name: '查询' }))

    const searchPanel = screen.getByTestId('profile-search-panel')
    expect(await within(searchPanel).findByText('没有匹配的人物画像')).toBeInTheDocument()
    await waitFor(() => {
      expect(toastMock).toHaveBeenCalledWith(
        expect.objectContaining({
          title: '人物画像检索完成',
          description: '命中 0 个画像。',
        })
      )
    })
    expect(within(searchPanel).queryByText('张三')).not.toBeInTheDocument()
    // 检索无命中时不弹详情，列表自身给出空态
    expect(screen.queryByRole('dialog', { name: '画像详情' })).not.toBeInTheDocument()
  })

  it('模糊检索失败时弹出查询失败 toast', async () => {
    vi.mocked(memoryApi.searchMemoryProfiles).mockRejectedValue(new Error('检索服务挂了'))
    await renderManager()
    fireEvent.change(screen.getByLabelText('人物关键词'), { target: { value: '王五' } })
    fireEvent.click(screen.getByRole('button', { name: '查询' }))

    await waitFor(() => {
      expect(toastMock).toHaveBeenCalledWith(
        expect.objectContaining({
          title: '人物画像查询失败',
          description: '检索服务挂了',
          variant: 'destructive',
        })
      )
    })
  })

  it('点击查看画像库会重新加载快照并退出检索空态', async () => {
    vi.mocked(memoryApi.searchMemoryProfiles).mockResolvedValue({ success: true, items: [] })
    await renderManager()
    const searchPanel = screen.getByTestId('profile-search-panel')
    fireEvent.change(screen.getByLabelText('人物关键词'), { target: { value: '空' } })
    fireEvent.click(screen.getByRole('button', { name: '查询' }))
    expect(await within(searchPanel).findByText('没有匹配的人物画像')).toBeInTheDocument()
    expect(within(searchPanel).queryByText('张三')).not.toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: /查看画像库/ }))
    await waitFor(() => {
      expect(memoryApi.getMemoryProfiles).toHaveBeenCalledTimes(2)
    })
    // 回到画像库：重新列出快照，空态文案消失
    expect(await within(searchPanel).findByText('张三')).toBeInTheDocument()
    expect(within(searchPanel).queryByText('没有匹配的人物画像')).not.toBeInTheDocument()
  })
})

describe('ProfileConsole 查询补充', () => {
  it('模糊查询未填关键词只弹提示，不发起检索', async () => {
    await renderManager()
    fireEvent.click(screen.getByRole('button', { name: '查询' }))

    await waitFor(() => {
      expect(toastMock).toHaveBeenCalledWith(
        expect.objectContaining({
          title: '请输入查询条件',
          description: '请输入用于匹配人物名称或画像内容的关键词。',
          variant: 'destructive',
        })
      )
    })
    expect(memoryApi.searchMemoryProfiles).not.toHaveBeenCalled()
  })

  it('精确查询过程中展示查询中状态，失败则弹出 toast', async () => {
    let rejectQuery: ((reason?: unknown) => void) | undefined
    const queryPromise = new Promise<Awaited<ReturnType<typeof memoryApi.queryMemoryProfile>>>(
      (_, reject) => {
        rejectQuery = reject
      }
    )
    vi.mocked(memoryApi.queryMemoryProfile).mockReturnValue(queryPromise)
    await renderManager()
    fireEvent.click(screen.getByRole('button', { name: '切换为精确查询' }))
    fireEvent.change(screen.getByLabelText('平台'), { target: { value: 'qq' } })
    fireEvent.change(screen.getByLabelText('用户账号'), { target: { value: '10086' } })
    fireEvent.click(screen.getByRole('button', { name: '查询' }))

    // 详情移入弹窗后，查询中状态改由列表承载（弹窗此时未打开）
    expect(await screen.findByText('正在查询人物画像')).toBeInTheDocument()
    await act(async () => {
      rejectQuery?.(new Error('查询超时'))
    })
    await waitFor(() => {
      expect(toastMock).toHaveBeenCalledWith(
        expect.objectContaining({
          title: '人物画像查询失败',
          description: '查询超时',
          variant: 'destructive',
        })
      )
    })
  })

  it('精确查询未返回 person_id 时回落到检索列表第一项', async () => {
    vi.mocked(memoryApi.queryMemoryProfile).mockResolvedValue({ success: true })
    vi.mocked(memoryApi.searchMemoryProfiles).mockResolvedValue({
      success: true,
      items: [
        makeProfile({
          person_id: 'p-fb',
          person_name: '回落人物',
          has_manual_override: false,
          manual_override: null,
        }),
      ],
    })
    await renderManager()
    fireEvent.click(screen.getByRole('button', { name: '切换为精确查询' }))
    fireEvent.change(screen.getByLabelText('平台'), { target: { value: 'qq' } })
    fireEvent.change(screen.getByLabelText('用户账号'), { target: { value: '10086' } })
    fireEvent.click(screen.getByRole('button', { name: '查询' }))

    expect(await screen.findByText('回落人物')).toBeInTheDocument()
    await waitFor(() => {
      expect(memoryApi.getMemoryProfileEvidence).toHaveBeenLastCalledWith({
        personId: 'p-fb',
        limit: 12,
        forceRefresh: false,
      })
    })
  })

  it('查询表单已无证据数量与强制刷新，查询按固定采样量且不强制刷新', async () => {
    await renderManager()
    // 证据数量归检修侧画像维护；强制刷新由检修侧「刷新证据」承担，查询侧不再重复提供
    const searchPanel = screen.getByTestId('profile-search-panel')
    expect(within(searchPanel).queryByLabelText('证据数量')).not.toBeInTheDocument()
    expect(screen.queryByLabelText('强制刷新画像')).not.toBeInTheDocument()
    expect(screen.queryByRole('checkbox', { name: '强制刷新画像' })).not.toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: '切换为精确查询' }))
    fireEvent.change(screen.getByLabelText('平台'), { target: { value: 'qq' } })
    fireEvent.change(screen.getByLabelText('用户账号'), { target: { value: '10086' } })
    fireEvent.click(screen.getByRole('button', { name: '查询' }))

    await waitFor(() => {
      expect(memoryApi.queryMemoryProfile).toHaveBeenCalledWith({
        personId: '',
        personKeyword: '',
        platform: 'qq',
        userId: '10086',
        limit: 12,
        forceRefresh: false,
      })
    })
    await waitFor(() => {
      expect(toastMock).toHaveBeenCalledWith(
        expect.objectContaining({
          title: '人物画像查询完成',
          description: '已获取画像结果。',
        })
      )
    })
  })

  it('检修侧的证据数量决定证据列表条数，非法值回落默认 12', async () => {
    await renderManager()
    await screen.findByText('关系证据内容')
    const refreshButton = screen.getByRole('button', { name: '刷新证据' })
    await waitFor(() => expect(refreshButton).toBeEnabled())
    const evidenceLimit = screen.getByLabelText('证据数量')
    fireEvent.change(evidenceLimit, { target: { value: '8' } })
    fireEvent.click(refreshButton)

    await waitFor(() => {
      expect(memoryApi.getMemoryProfileEvidence).toHaveBeenLastCalledWith({
        personId: 'p1',
        limit: 8,
        forceRefresh: true,
      })
    })
    await waitFor(() => expect(refreshButton).toBeEnabled())

    fireEvent.change(evidenceLimit, { target: { value: '0' } })
    fireEvent.click(refreshButton)
    await waitFor(() => {
      expect(memoryApi.getMemoryProfileEvidence).toHaveBeenLastCalledWith({
        personId: 'p1',
        limit: 12,
        forceRefresh: true,
      })
    })
  })

  it('查询结果只有嵌套 profile_text 时仍会解析画像', async () => {
    vi.mocked(memoryApi.queryMemoryProfile).mockResolvedValue({
      success: true,
      person_id: 'p9',
      profile: { person_id: 'p9', profile_text: '嵌套画像文本' },
    })
    await renderManager()
    fireEvent.click(screen.getByRole('button', { name: '切换为精确查询' }))
    fireEvent.change(screen.getByLabelText('平台'), { target: { value: 'qq' } })
    fireEvent.change(screen.getByLabelText('用户账号'), { target: { value: '10086' } })
    fireEvent.click(screen.getByRole('button', { name: '查询' }))

    await waitFor(() => {
      expect(memoryApi.queryMemoryProfile).toHaveBeenCalled()
    })
    expect(await screen.findByText('王五')).toBeInTheDocument()
  })

  it('initialPersonId 定位失败时弹出错误 toast', async () => {
    vi.mocked(memoryApi.getMemoryProfiles).mockResolvedValue({ success: true, items: [] })
    vi.mocked(memoryApi.queryMemoryProfile).mockRejectedValue(new Error('定位失败'))
    await renderManager('p-init')

    await waitFor(() => {
      expect(toastMock).toHaveBeenCalledWith(
        expect.objectContaining({
          title: '定位人物画像失败',
          description: '定位失败',
          variant: 'destructive',
        })
      )
    })
  })

  it('卸载时取消 initialPersonId 定位请求，不弹失败 toast', async () => {
    let resolveQuery:
      | ((value: Awaited<ReturnType<typeof memoryApi.queryMemoryProfile>>) => void)
      | undefined
    let resolveSearch:
      | ((value: Awaited<ReturnType<typeof memoryApi.searchMemoryProfiles>>) => void)
      | undefined
    const queryPromise = new Promise<Awaited<ReturnType<typeof memoryApi.queryMemoryProfile>>>(
      (resolve) => {
        resolveQuery = resolve
      }
    )
    const searchPromise = new Promise<Awaited<ReturnType<typeof memoryApi.searchMemoryProfiles>>>(
      (resolve) => {
        resolveSearch = resolve
      }
    )
    vi.mocked(memoryApi.getMemoryProfiles).mockResolvedValue({ success: true, items: [] })
    vi.mocked(memoryApi.queryMemoryProfile).mockReturnValue(queryPromise)
    vi.mocked(memoryApi.searchMemoryProfiles).mockReturnValue(searchPromise)

    const { unmount } = render(<ProfileConsoleHarness initialPersonId="p-gone" />)
    await waitFor(() => {
      expect(memoryApi.queryMemoryProfile).toHaveBeenCalled()
      expect(memoryApi.searchMemoryProfiles).toHaveBeenCalled()
    })
    unmount()

    await act(async () => {
      resolveQuery?.({ success: true, person_id: 'p-gone' })
      resolveSearch?.({ success: true, items: [] })
      await Promise.all([queryPromise, searchPromise])
    })
    expect(toastMock).not.toHaveBeenCalledWith(
      expect.objectContaining({ title: '定位人物画像失败' })
    )
  })

  it('精确查询只用平台与用户账号定位，表单里不再重复匹配用户预览', async () => {
    await renderManager()
    fireEvent.click(screen.getByRole('button', { name: '切换为精确查询' }))
    fireEvent.change(screen.getByLabelText('平台'), { target: { value: 'qq' } })
    fireEvent.change(screen.getByLabelText('用户账号'), { target: { value: '10086' } })

    // 匹配到的人物直接看下方画像列表，表单不再渲染「匹配用户」预览块
    expect(screen.queryByText('匹配用户')).not.toBeInTheDocument()
    expect(screen.queryByText('无用户')).not.toBeInTheDocument()
    expect(screen.queryByText('匹配中')).not.toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: '查询' }))
    // 平台 + 账号仍是有效的定位条件，随查询一起提交
    await waitFor(() => {
      expect(memoryApi.queryMemoryProfile).toHaveBeenCalledWith(
        expect.objectContaining({ platform: 'qq', userId: '10086' })
      )
    })
  })
})

describe('ProfileConsole 证据/别名/覆写失败与取消', () => {
  it('加载画像证据抛错时弹出错误 toast', async () => {
    vi.mocked(memoryApi.getMemoryProfileEvidence).mockRejectedValue(new Error('证据库不可用'))
    await renderManager()
    await waitFor(() => {
      expect(toastMock).toHaveBeenCalledWith(
        expect.objectContaining({
          title: '加载画像证据失败',
          description: '证据库不可用',
          variant: 'destructive',
        })
      )
    })
  })

  it('加载画像证据 success=false 时使用接口错误文案', async () => {
    vi.mocked(memoryApi.getMemoryProfileEvidence).mockResolvedValue({
      success: false,
    })
    await renderManager()
    await waitFor(() => {
      expect(toastMock).toHaveBeenCalledWith(
        expect.objectContaining({
          title: '加载画像证据失败',
          description: '画像证据查询失败',
          variant: 'destructive',
        })
      )
    })
  })

  it('点击刷新证据会强制刷新当前人物', async () => {
    await renderManager()
    await screen.findByText('关系证据内容')
    fireEvent.click(screen.getByRole('button', { name: /刷新证据/ }))
    await waitFor(() => {
      expect(memoryApi.getMemoryProfileEvidence).toHaveBeenLastCalledWith({
        personId: 'p1',
        limit: 12,
        forceRefresh: true,
      })
    })
  })

  it('纠错成功但未带回刷新证据时会主动重拉', async () => {
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    vi.mocked(memoryApi.correctMemoryProfileEvidence).mockResolvedValue({ success: true })
    await renderManager()
    fireEvent.click(await screen.findByRole('button', { name: /纠错并刷新/ }))

    await waitFor(() => {
      expect(memoryApi.getMemoryProfileEvidence).toHaveBeenLastCalledWith({
        personId: 'p1',
        limit: 12,
        forceRefresh: true,
      })
    })
    await waitFor(() => {
      expect(toastMock).toHaveBeenCalledWith(
        expect.objectContaining({
          title: '画像证据已纠错',
          description: '已刷新人物画像。',
        })
      )
    })
  })

  it('纠错缺少 hash 或类型时直接忽略，不弹确认框', async () => {
    const confirmSpy = vi.spyOn(window, 'confirm')
    vi.mocked(memoryApi.getMemoryProfileEvidence).mockResolvedValue({
      success: true,
      person_id: 'p1',
      profile_text: '证据画像文本',
      evidence_count: 1,
      evidence: [
        {
          evidence_type: 'relation',
          content: '无 hash 证据',
          deletable: true,
        },
      ],
    })
    await renderManager()
    fireEvent.click(await screen.findByRole('button', { name: /纠错并刷新/ }))
    expect(confirmSpy).not.toHaveBeenCalled()
    expect(memoryApi.correctMemoryProfileEvidence).not.toHaveBeenCalled()
  })

  it('加载人物别名抛错时弹出错误 toast', async () => {
    vi.mocked(memoryApi.getMemoryProfileAliases).mockRejectedValue(new Error('别名服务异常'))
    await renderManager()
    await waitFor(() => {
      expect(toastMock).toHaveBeenCalledWith(
        expect.objectContaining({
          title: '加载人物别名失败',
          description: '别名服务异常',
          variant: 'destructive',
        })
      )
    })
  })

  it('加载人物别名 success=false 时使用接口错误文案', async () => {
    vi.mocked(memoryApi.getMemoryProfileAliases).mockResolvedValue({ success: false })
    await renderManager()
    await waitFor(() => {
      expect(toastMock).toHaveBeenCalledWith(
        expect.objectContaining({
          title: '加载人物别名失败',
          description: '人物别名查询失败',
          variant: 'destructive',
        })
      )
    })
  })

  it('切换人物后忽略前一个人物别名加载失败', async () => {
    let rejectFirst: ((reason?: unknown) => void) | undefined
    const firstAliases = new Promise<Awaited<ReturnType<typeof memoryApi.getMemoryProfileAliases>>>(
      (_, reject) => {
        rejectFirst = reject
      }
    )
    vi.mocked(memoryApi.getMemoryProfileAliases).mockImplementation(async (personId) => {
      if (personId === 'p1') {
        return firstAliases
      }
      return {
        success: true,
        person_id: personId,
        primary_name: '李四',
        derived_aliases: ['李四'],
        suggested_aliases: [],
        manual_aliases: [],
        effective_aliases: ['李四'],
        has_override: false,
      }
    })

    await renderManager()
    fireEvent.click(await screen.findByText('李四'))
    await waitFor(() => {
      expect(screen.getByLabelText('当前有效别名')).toHaveValue('李四')
    })

    await act(async () => {
      rejectFirst?.(new Error('过期别名失败'))
      await firstAliases.catch(() => {})
    })
    expect(screen.getByLabelText('当前有效别名')).toHaveValue('李四')
    expect(toastMock).not.toHaveBeenCalledWith(
      expect.objectContaining({ title: '加载人物别名失败', description: '过期别名失败' })
    )
  })

  it('别名为空时保存只弹提示，不调用接口', async () => {
    await renderManager()
    const aliasInput = await screen.findByLabelText('当前有效别名')
    await waitFor(() => expect(aliasInput).toHaveValue('张三\n阿三'))
    fireEvent.change(aliasInput, { target: { value: '  \n ， ' } })
    fireEvent.click(screen.getByRole('button', { name: /保存别名/ }))

    await waitFor(() => {
      expect(toastMock).toHaveBeenCalledWith(
        expect.objectContaining({
          title: '别名不能为空',
          description: '至少保留一个用于画像检索的人物名称。',
          variant: 'destructive',
        })
      )
    })
    expect(memoryApi.setMemoryProfileAliases).not.toHaveBeenCalled()
  })

  it('保存别名时忽略空行和重复项', async () => {
    await renderManager()
    const aliasInput = await screen.findByLabelText('当前有效别名')
    await waitFor(() => expect(aliasInput).toHaveValue('张三\n阿三'))
    fireEvent.change(aliasInput, { target: { value: '张三\n\n张三，三哥' } })
    fireEvent.click(screen.getByRole('button', { name: /保存别名/ }))

    await waitFor(() => {
      expect(memoryApi.setMemoryProfileAliases).toHaveBeenCalledWith({
        person_id: 'p1',
        aliases: ['张三', '三哥'],
        updated_by: 'knowledge_base',
        source: 'webui',
      })
    })
  })

  it('保存别名抛错时弹出错误 toast', async () => {
    vi.mocked(memoryApi.setMemoryProfileAliases).mockRejectedValue(new Error('别名写入被拒绝'))
    await renderManager()
    const aliasInput = await screen.findByLabelText('当前有效别名')
    await waitFor(() => expect(aliasInput).toHaveValue('张三\n阿三'))
    fireEvent.click(screen.getByRole('button', { name: /保存别名/ }))

    await waitFor(() => {
      expect(toastMock).toHaveBeenCalledWith(
        expect.objectContaining({
          title: '保存人物别名失败',
          description: '别名写入被拒绝',
          variant: 'destructive',
        })
      )
    })
  })

  it('保存别名 success=false 时使用接口错误文案', async () => {
    vi.mocked(memoryApi.setMemoryProfileAliases).mockResolvedValue({ success: false })
    await renderManager()
    const aliasInput = await screen.findByLabelText('当前有效别名')
    await waitFor(() => expect(aliasInput).toHaveValue('张三\n阿三'))
    fireEvent.click(screen.getByRole('button', { name: /保存别名/ }))

    await waitFor(() => {
      expect(toastMock).toHaveBeenCalledWith(
        expect.objectContaining({
          title: '保存人物别名失败',
          description: '人物别名保存失败',
          variant: 'destructive',
        })
      )
    })
  })

  it('恢复可信自动别名：取消 confirm 不调用接口', async () => {
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(false)
    await renderManager()
    const restoreButton = screen.getByRole('button', { name: /恢复可信自动别名/ })
    await waitFor(() => expect(restoreButton).toBeEnabled())
    fireEvent.click(restoreButton)
    expect(confirmSpy).toHaveBeenCalledWith('确认恢复 p1 的可信自动别名？')
    expect(memoryApi.deleteMemoryProfileAliases).not.toHaveBeenCalled()
  })

  it('恢复可信自动别名 success=false 时弹出失败 toast', async () => {
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    vi.mocked(memoryApi.deleteMemoryProfileAliases).mockResolvedValue({
      success: false,
      error: '不能恢复',
    })
    await renderManager()
    const restoreButton = screen.getByRole('button', { name: /恢复可信自动别名/ })
    await waitFor(() => expect(restoreButton).toBeEnabled())
    fireEvent.click(restoreButton)

    await waitFor(() => {
      expect(toastMock).toHaveBeenCalledWith(
        expect.objectContaining({
          title: '恢复可信自动别名失败',
          description: '不能恢复',
          variant: 'destructive',
        })
      )
    })
  })

  it('恢复可信自动别名抛错时弹出失败 toast', async () => {
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    vi.mocked(memoryApi.deleteMemoryProfileAliases).mockRejectedValue(new Error('别名删除被拒绝'))
    await renderManager()
    const restoreButton = screen.getByRole('button', { name: /恢复可信自动别名/ })
    await waitFor(() => expect(restoreButton).toBeEnabled())
    fireEvent.click(restoreButton)

    await waitFor(() => {
      expect(toastMock).toHaveBeenCalledWith(
        expect.objectContaining({
          title: '恢复可信自动别名失败',
          description: '别名删除被拒绝',
          variant: 'destructive',
        })
      )
    })
  })

  it('删除画像覆写失败时弹出错误 toast', async () => {
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    vi.mocked(memoryApi.deleteMemoryProfileOverride).mockRejectedValue(new Error('覆写删除被拒绝'))
    await renderManager()
    await screen.findByDisplayValue('人工画像文本')
    fireEvent.click(screen.getByRole('button', { name: /删除画像覆写/ }))

    await waitFor(() => {
      expect(toastMock).toHaveBeenCalledWith(
        expect.objectContaining({
          title: '删除人物画像覆写失败',
          description: '覆写删除被拒绝',
          variant: 'destructive',
        })
      )
    })
  })
})

describe('ProfileConsole 展示边角', () => {
  it('渲染更新时间、过期时间、来源标记和无姓名人物', async () => {
    vi.mocked(memoryApi.getMemoryProfiles).mockResolvedValue({
      success: true,
      items: [
        makeProfile({
          updated_at: 1_704_067_200,
          expires_at: 1_704_067_200_000,
          source_note: '人工导入',
        }),
        makeProfile({
          person_id: 'p-no-name',
          person_name: '',
          profile_version: 1,
          has_manual_override: false,
          manual_override: null,
          updated_at: Number.POSITIVE_INFINITY,
          source_note: 'sdk_memory_kernel.memory_profile_admin.query',
        }),
      ],
    })
    await renderManager()

    expect(await screen.findByText('人工导入')).toBeInTheDocument()
    expect(screen.getByText('p-no-name')).toBeInTheDocument()
    const unnamedRow = screen.getByText('p-no-name').closest('[data-profile-person-row="true"]')
    expect(unnamedRow).not.toBeNull()
    // 无穷大时间戳不显示为 Invalid Date，回落到占位符
    expect(within(unnamedRow as HTMLElement).getByText('-')).toBeInTheDocument()

    // 过期时间只在详情弹窗里展示
    await openProfileDetail('张三')
    expect(screen.getByText(/过期时间/)).toBeInTheDocument()
  })

  it('渲染聊天摘要/段落/未知类型、缺分数与不可操作原因', async () => {
    vi.mocked(memoryApi.getMemoryProfileEvidence).mockResolvedValue({
      success: true,
      person_id: 'p1',
      profile_text: '证据画像文本',
      evidence_count: 3,
      evidence: [
        {
          evidence_type: 'chat_summary',
          hash: 'h3',
          content: '摘要内容',
          deletable: false,
        },
        {
          evidence_type: 'paragraph',
          hash: 'h4',
          content: '',
          source_type: '段落来源',
          deletable: false,
        },
        {
          evidence_type: 'custom',
          content: '未知类型内容',
          deletable: false,
        },
      ],
    })
    await renderManager()

    expect(await screen.findByText('聊天摘要')).toBeInTheDocument()
    expect(screen.getByText('段落')).toBeInTheDocument()
    expect(screen.getByText('custom')).toBeInTheDocument()
    expect(screen.getByText('摘要内容')).toBeInTheDocument()
    expect(screen.getByText('段落来源')).toBeInTheDocument()
    expect(screen.getAllByText('不可操作').length).toBeGreaterThan(0)
  })

  it('字符串覆写直接回填，无文本对象覆写序列化为 JSON', async () => {
    vi.mocked(memoryApi.getMemoryProfiles).mockResolvedValue({
      success: true,
      items: [
        makeProfile({ manual_override: '纯字符串覆写' }),
        makeProfile({
          person_id: 'p2',
          person_name: '李四',
          has_manual_override: true,
          manual_override: { foo: 'bar', count: 2 },
        }),
      ],
    })
    await renderManager()
    expect(await screen.findByDisplayValue('纯字符串覆写')).toBeInTheDocument()

    fireEvent.click(screen.getByText('李四'))
    expect(await screen.findByDisplayValue(/"foo": "bar"/)).toBeInTheDocument()
  })

  it('慢速人物证据响应不会覆盖后续切换人物的证据', async () => {
    vi.mocked(memoryApi.getMemoryProfiles).mockResolvedValue({
      success: true,
      items: [
        makeProfile({ person_id: 'p1', person_name: '张三' }),
        makeProfile({ person_id: 'p2', person_name: '李四' }),
      ],
    })
    let resolveSlowP2!: (value: ReturnType<typeof makeEvidencePayload>) => void
    vi.mocked(memoryApi.getMemoryProfileEvidence).mockImplementation(async ({ personId }) => {
      if (personId === 'p2') {
        return await new Promise((resolve) => {
          resolveSlowP2 = resolve
        })
      }
      return makeEvidencePayload(personId)
    })

    await renderManager()
    expect(await screen.findByText('关系证据内容')).toBeInTheDocument()

    // 切到李四触发慢请求，再立刻切回张三
    fireEvent.click(screen.getByText('李四'))
    const zhangSanRow = screen
      .getAllByText('张三')
      .find((element) => element.closest('[data-profile-person-row="true"]'))
    expect(zhangSanRow).toBeDefined()
    fireEvent.click(zhangSanRow as HTMLElement)

    await waitFor(() => {
      expect(screen.getByText('关系证据内容')).toBeInTheDocument()
    })

    await act(async () => {
      resolveSlowP2({
        ...makeEvidencePayload('p2'),
        evidence: [
          {
            evidence_type: 'relation',
            hash: 'h-late-p2',
            content: '李四迟到证据',
            deletable: false,
          },
        ],
      })
    })

    expect(screen.queryByText('李四迟到证据')).not.toBeInTheDocument()
    expect(screen.getByText('关系证据内容')).toBeInTheDocument()
  })
})
