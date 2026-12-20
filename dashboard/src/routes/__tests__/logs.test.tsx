// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { LogViewerPage, ReasoningLogViewerPage, StatisticsLogViewerPage } from '../logs'
import type { LogEntry } from '@/lib/log-websocket'

// 全局日志 WebSocket 管理器桩：页面只依赖这四个方法
const logWsMocks = vi.hoisted(() => ({
  clearLogs: vi.fn(),
  getAllLogs: vi.fn(),
  onConnectionChange: vi.fn(),
  onLog: vi.fn(),
}))

// 虚拟滚动桩：直接渲染全部行，并暴露 scrollToIndex 供自动滚动断言
const virtualizerMocks = vi.hoisted(() => ({
  measureElement: vi.fn(),
  scrollToIndex: vi.fn(),
}))

vi.mock('@/lib/log-websocket', () => ({ logWebSocket: logWsMocks }))

vi.mock('@tanstack/react-virtual', () => ({
  useVirtualizer: ({
    count,
    estimateSize,
    getScrollElement,
  }: {
    count: number
    estimateSize: () => number
    getScrollElement?: () => Element | null
  }) => {
    // 覆盖 getScrollElement 调用，避免虚拟滚动桩短路该回调
    getScrollElement?.()
    return {
      getTotalSize: () => count * estimateSize(),
      getVirtualItems: () =>
        Array.from({ length: count }, (_, index) => ({
          index,
          key: index,
          start: index * estimateSize(),
        })),
      measureElement: virtualizerMocks.measureElement,
      scrollToIndex: virtualizerMocks.scrollToIndex,
    }
  },
}))

// 推理过程页较重（WS/图表），此处仅记录主文件传入的编排 props
vi.mock('../reasoning-process', () => ({
  ReasoningProcessPage: ({
    embedded,
    toolbarContainerId,
    toolbarVisible,
    statusContainerId,
  }: {
    embedded?: boolean
    toolbarContainerId?: string
    toolbarVisible?: boolean
    statusContainerId?: string
  }) => (
    <div
      data-testid="reasoning-process-stub"
      data-embedded={String(embedded)}
      data-toolbar-container={toolbarContainerId}
      data-toolbar-visible={String(toolbarVisible)}
      data-status-container={statusContainerId}
    />
  ),
}))

vi.mock('../statistics', () => ({
  StatisticsPage: () => <div data-testid="statistics-page-stub">详细统计内容</div>,
}))

const ACTIVE_TAB_KEY = 'log-viewer-active-tab'

function makeLog(id: string, overrides: Partial<LogEntry> = {}): LogEntry {
  return {
    id,
    level: 'INFO',
    message: `消息-${id}`,
    module: 'core.chat',
    timestamp: '2026-07-24 08:00:00',
    ...overrides,
  }
}

let logCallback: ((logs: LogEntry[]) => void) | null = null
let connectionCallback: ((connected: boolean) => void) | null = null

beforeEach(() => {
  window.localStorage.clear()
  logCallback = null
  connectionCallback = null
  logWsMocks.getAllLogs.mockReturnValue([])
  logWsMocks.onLog.mockImplementation((callback: (logs: LogEntry[]) => void) => {
    logCallback = callback
    return () => {}
  })
  logWsMocks.onConnectionChange.mockImplementation((callback: (connected: boolean) => void) => {
    connectionCallback = callback
    return () => {}
  })
})

afterEach(() => {
  cleanup()
  window.localStorage.clear()
})

describe('LogViewerPage 终端面板', () => {
  it('无日志时显示空态，清空与导出按钮均禁用', () => {
    render(<LogViewerPage />)

    expect(screen.getByText('暂无日志数据')).toBeInTheDocument()
    expect(screen.getByText('0 / 0')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '清空' })).toBeDisabled()
    expect(screen.getByRole('button', { name: '导出' })).toBeDisabled()
  })

  it('渲染日志行：截断年份与级别，并应用模块自定义颜色', () => {
    logWsMocks.getAllLogs.mockReturnValue([
      makeLog('i1', { message: '普通消息', timestamp: '2026-07-24 08:00:01' }),
      makeLog('w1', {
        level: 'WARNING',
        message: '警告消息',
        module: 'plugin.loader',
        timestamp: '2026-07-25T09:30:00',
      }),
      makeLog('c1', {
        level: 'CRITICAL',
        message: '致命错误',
        module: 'colored.module',
        moduleBold: true,
        moduleColor: '#ff6600',
      }),
    ])

    render(<LogViewerPage />)

    // 时间戳去掉年份；ISO 的 T 分隔符替换为空格
    expect(screen.getAllByText('07-24 08:00:01').length).toBeGreaterThan(0)
    expect(screen.getAllByText('07-25 09:30:00').length).toBeGreaterThan(0)
    // 级别文本截断为 4 个字符
    expect(screen.getAllByText('[INFO]').length).toBeGreaterThan(0)
    expect(screen.getAllByText('[WARN]').length).toBeGreaterThan(0)
    expect(screen.getAllByText('[CRIT]').length).toBeGreaterThan(0)
    // 后端下发的模块颜色与加粗生效
    const coloredModuleElements = screen
      .getAllByText('colored.module')
      .filter((moduleEl) => moduleEl.style.color === 'rgb(255, 102, 0)')
    expect(coloredModuleElements).toHaveLength(1)
    for (const moduleEl of coloredModuleElements) {
      expect(moduleEl).toHaveStyle('font-weight: 700')
    }
    expect(screen.getByText('3 / 3')).toBeInTheDocument()
  })

  it('存档级别非法时回退为 INFO，并隐藏 DEBUG 日志', () => {
    window.localStorage.setItem('maibot-log-level-filter', 'BOGUS')
    logWsMocks.getAllLogs.mockReturnValue([
      makeLog('d1', { level: 'DEBUG', message: '调试消息' }),
      makeLog('i1', { message: '普通消息' }),
    ])

    render(<LogViewerPage />)

    expect(screen.queryAllByText('调试消息')).toHaveLength(0)
    expect(screen.getAllByText('普通消息').length).toBeGreaterThan(0)
    expect(screen.getByText('1 / 2')).toBeInTheDocument()
  })

  it('存档的模块过滤生效；模块不存在时回退为全部模块', () => {
    const entries = [
      makeLog('a1', { message: 'Alpha 联结' }),
      makeLog('b1', { message: '心跳包', module: 'net.ws' }),
    ]
    logWsMocks.getAllLogs.mockReturnValue(entries)

    window.localStorage.setItem('maibot-log-module-filter', 'net.ws')
    render(<LogViewerPage />)
    expect(screen.getByText('1 / 2')).toBeInTheDocument()
    expect(screen.getAllByText('心跳包').length).toBeGreaterThan(0)
    expect(screen.queryAllByText('Alpha 联结')).toHaveLength(0)
    cleanup()

    // 存档模块在当前日志中不存在 → 视为“全部模块”
    window.localStorage.setItem('maibot-log-module-filter', 'ghost.module')
    render(<LogViewerPage />)
    expect(screen.getByText('2 / 2')).toBeInTheDocument()
  })

  it('模块按中文名显示为可换行标签，点击可切换显示状态', async () => {
    const user = userEvent.setup()
    logWsMocks.getAllLogs.mockReturnValue([
      makeLog('a1', { message: '聊天消息', moduleDisplayName: '聊天管理' }),
      makeLog('b1', { message: '心跳包', module: 'net.ws', moduleDisplayName: '网络连接' }),
    ])

    render(<LogViewerPage />)

    // 来源默认收起，展开后才显示来源键
    expect(document.getElementById('log-source-panel')).toBeNull()
    const sourceToggle = screen.getByRole('button', { name: /来源/ })
    expect(sourceToggle).toHaveTextContent('全部 2')
    await user.click(sourceToggle)
    expect(sourceToggle).toHaveAttribute('aria-expanded', 'true')
    const moduleFilters = document.getElementById('log-source-panel') as HTMLElement
    expect(moduleFilters).not.toBeNull()
    const chatModuleButton = within(moduleFilters).getByRole('button', { name: '聊天管理' })
    expect(chatModuleButton).toHaveAttribute('aria-pressed', 'true')

    await user.click(chatModuleButton)
    expect(screen.queryAllByText('聊天消息')).toHaveLength(0)
    expect(screen.getAllByText('心跳包').length).toBeGreaterThan(0)
    expect(chatModuleButton).toHaveAttribute('aria-pressed', 'false')
    expect(sourceToggle).toHaveTextContent('1/2')
    expect(window.localStorage.getItem('maibot-log-module-filter')).toBe('["core.chat"]')

    await user.click(chatModuleButton)
    expect(screen.getAllByText('聊天消息').length).toBeGreaterThan(0)
    expect(window.localStorage.getItem('maibot-log-module-filter')).toBe('all')

    // 全不选 / 全选
    await user.click(within(moduleFilters).getByRole('button', { name: '全不选' }))
    expect(screen.queryAllByText('心跳包')).toHaveLength(0)
    await user.click(within(moduleFilters).getByRole('button', { name: '全选' }))
    expect(window.localStorage.getItem('maibot-log-module-filter')).toBe('all')
  })

  it('搜索按消息与模块过滤，Escape 与清空按钮均可清除关键字', async () => {
    const user = userEvent.setup()
    logWsMocks.getAllLogs.mockReturnValue([
      makeLog('a1', { message: 'Alpha 联结' }),
      makeLog('b1', { message: '心跳包', module: 'net.ws' }),
    ])

    render(<LogViewerPage />)
    const searchInput = screen.getByPlaceholderText('搜索日志...')

    // 按消息内容过滤（大小写不敏感）
    await user.type(searchInput, 'alpha')
    expect(screen.getByText('1 / 2')).toBeInTheDocument()
    expect(screen.queryAllByText('心跳包')).toHaveLength(0)

    // Escape 清空关键字后恢复全部
    await user.keyboard('{Escape}')
    expect(screen.getByText('2 / 2')).toBeInTheDocument()

    // 按模块名过滤
    await user.type(searchInput, 'net')
    expect(screen.getByText('1 / 2')).toBeInTheDocument()
    expect(screen.queryAllByText('Alpha 联结')).toHaveLength(0)

    // 清空搜索按钮
    await user.click(screen.getByRole('button', { name: '清空搜索' }))
    expect(screen.getByText('2 / 2')).toBeInTheDocument()
  })

  it('连接状态跟随 onConnectionChange 回调切换', () => {
    render(<LogViewerPage />)
    expect(screen.getByText('未连接')).toBeInTheDocument()

    act(() => {
      connectionCallback?.(true)
    })
    expect(screen.getByText('已连接')).toBeInTheDocument()

    act(() => {
      connectionCallback?.(false)
    })
    expect(screen.getByText('未连接')).toBeInTheDocument()
  })

  it('新日志到达时自动滚动到底部，暂停后不再滚动', async () => {
    const user = userEvent.setup()
    const first = makeLog('a1')
    logWsMocks.getAllLogs.mockReturnValue([first])

    render(<LogViewerPage />)
    expect(logCallback).not.toBeNull()
    virtualizerMocks.scrollToIndex.mockClear()

    // 日志数量增加 → 滚动到最后一行
    act(() => {
      logCallback?.([first, makeLog('a2')])
    })
    expect(virtualizerMocks.scrollToIndex).toHaveBeenCalledTimes(1)
    expect(virtualizerMocks.scrollToIndex).toHaveBeenCalledWith(1, {
      align: 'end',
      behavior: 'auto',
    })

    // 点击「跟随最新」关闭跟随，并持久化 logAutoScroll
    const followButton = screen.getByRole('button', { name: '跟随最新' })
    expect(followButton).toHaveAttribute('aria-pressed', 'true')
    await user.click(followButton)
    expect(followButton).toHaveAttribute('aria-pressed', 'false')
    expect(window.localStorage.getItem('maibot-log-auto-scroll')).toBe('false')

    act(() => {
      logCallback?.([first, makeLog('a2'), makeLog('a3')])
    })
    expect(virtualizerMocks.scrollToIndex).toHaveBeenCalledTimes(1)
  })

  it('环形缓冲区满容量后长度不变但尾部 id 变化时仍继续自动滚动到底部', () => {
    const a1 = makeLog('a1')
    const a2 = makeLog('a2')
    const a3 = makeLog('a3')
    logWsMocks.getAllLogs.mockReturnValue([a1, a2])

    render(<LogViewerPage />)
    expect(virtualizerMocks.scrollToIndex).toHaveBeenCalledTimes(1)
    expect(virtualizerMocks.scrollToIndex).toHaveBeenLastCalledWith(1, {
      align: 'end',
      behavior: 'auto',
    })

    // 模拟到达容量上限后淘汰最旧日志、追加最新日志，filteredLogs.length 保持 2 不变
    act(() => {
      logCallback?.([a2, a3])
    })
    expect(virtualizerMocks.scrollToIndex).toHaveBeenCalledTimes(2)
    expect(virtualizerMocks.scrollToIndex).toHaveBeenLastCalledWith(1, {
      align: 'end',
      behavior: 'auto',
    })

    // 同一批日志再次推送（尾部 id 未变）不重复滚动
    act(() => {
      logCallback?.([a2, a3])
    })
    expect(virtualizerMocks.scrollToIndex).toHaveBeenCalledTimes(2)
  })

  it('清空按钮调用全局缓存的 clearLogs', async () => {
    const user = userEvent.setup()
    logWsMocks.getAllLogs.mockReturnValue([makeLog('a1')])

    render(<LogViewerPage />)
    await user.click(screen.getByRole('button', { name: '清空' }))

    expect(logWsMocks.clearLogs).toHaveBeenCalledTimes(1)
  })

  it('导出仅包含过滤后的日志并触发一次下载', async () => {
    const user = userEvent.setup()
    logWsMocks.getAllLogs.mockReturnValue([
      makeLog('d1', { level: 'DEBUG', message: '调试消息', module: 'core.debug' }),
      makeLog('i1', { message: '普通消息', timestamp: '2026-07-24 08:00:01' }),
    ])
    const createObjectUrlSpy = vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:vitest')
    const revokeObjectUrlSpy = vi.spyOn(URL, 'revokeObjectURL')
    const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})

    render(<LogViewerPage />)
    await user.click(screen.getByRole('button', { name: '导出' }))

    expect(createObjectUrlSpy).toHaveBeenCalledTimes(1)
    // 默认 INFO 过滤生效：导出内容不含 DEBUG 行，级别按 8 位补齐
    const blob = createObjectUrlSpy.mock.calls[0][0] as Blob
    await expect(blob.text()).resolves.toBe('2026-07-24 08:00:01 [INFO    ] [core.chat] 普通消息')
    // 下载文件名与 URL 释放
    expect(clickSpy).toHaveBeenCalledTimes(1)
    const anchor = clickSpy.mock.contexts[0] as HTMLAnchorElement
    expect(anchor.download).toMatch(/^logs-\d{4}-\d{2}-\d{2}-\d{6}\.txt$/)
    expect(anchor.href).toContain('blob:vitest')
    expect(revokeObjectUrlSpy).toHaveBeenCalledWith('blob:vitest')
  })

  it('展开筛选并重置：恢复级别/模块过滤并写入持久化设置', async () => {
    const user = userEvent.setup()
    window.localStorage.setItem('maibot-log-level-filter', 'DEBUG')
    logWsMocks.getAllLogs.mockReturnValue([
      makeLog('d1', { level: 'DEBUG', message: '调试消息' }),
      makeLog('i1', { message: '普通消息' }),
    ])

    render(<LogViewerPage />)
    // 存档为 DEBUG 时两条都可见
    expect(screen.getByText('2 / 2')).toBeInTheDocument()

    // 展开筛选面板并持久化展开状态
    await user.click(screen.getByRole('button', { name: '筛选' }))
    expect(window.localStorage.getItem('maibot-log-filters-open')).toBe('true')

    // 重置后回到 INFO 级别，DEBUG 日志被隐藏
    await user.click(screen.getByRole('button', { name: '重置' }))
    expect(screen.getByText('1 / 2')).toBeInTheDocument()
    expect(screen.queryAllByText('调试消息')).toHaveLength(0)
    expect(window.localStorage.getItem('maibot-log-level-filter')).toBe('INFO')
    expect(window.localStorage.getItem('maibot-log-module-filter')).toBe('all')
  })

  it('显示设置：行距/列宽超界时钳制到边界值，字号按钮写入设置', async () => {
    const user = userEvent.setup()
    window.localStorage.setItem('maibot-log-line-spacing', '999')
    window.localStorage.setItem('maibot-log-column-width-extra', '999')

    render(<LogViewerPage />)
    await user.click(screen.getByRole('button', { name: '筛选' }))

    // 行距上限 12px，列宽附加上限 96
    expect(screen.getByText('12px')).toBeInTheDocument()
    expect(screen.getByText('+96')).toBeInTheDocument()

    // 点击“大”号字体后写入 logFontSize
    await user.click(screen.getByRole('button', { name: '大' }))
    expect(window.localStorage.getItem('maibot-log-font-size')).toBe('base')
  })

  it('非标准时间戳原样展示，ERROR 与未知级别分别套红色与默认色', () => {
    // 未知级别不在 levelPriority 中，需关掉最低级别过滤才能渲染
    window.localStorage.setItem('maibot-log-level-filter', 'all')
    logWsMocks.getAllLogs.mockReturnValue([
      makeLog('raw', { timestamp: '昨天 08:00', message: '原始时间戳' }),
      makeLog('e1', { level: 'ERROR', message: '错误消息', timestamp: '2026-07-24 08:00:02' }),
      makeLog('t1', {
        level: 'TRACE' as LogEntry['level'],
        message: '未知级别',
        timestamp: '2026-07-24 08:00:03',
      }),
    ])

    render(<LogViewerPage />)

    expect(screen.getAllByText('昨天 08:00').length).toBeGreaterThan(0)
    const errorLevels = screen.getAllByText('[ERRO]')
    expect(errorLevels.length).toBeGreaterThan(0)
    expect(errorLevels[0]).toHaveClass('text-red-600')
    const unknownLevels = screen.getAllByText('[TRAC]')
    expect(unknownLevels[0]).toHaveClass('text-foreground')
  })

  it('行距与列宽滑块写入设置，并展示新的像素值', async () => {
    const user = userEvent.setup()
    render(<LogViewerPage />)
    await user.click(screen.getByRole('button', { name: '筛选' }))

    const sliders = screen.getAllByRole('slider')
    expect(sliders).toHaveLength(2)
    expect(screen.getByText('4px')).toBeInTheDocument()
    expect(screen.getByText('+48')).toBeInTheDocument()

    sliders[0].focus()
    fireEvent.keyDown(sliders[0], { key: 'ArrowRight' })
    expect(screen.getByText('6px')).toBeInTheDocument()
    expect(window.localStorage.getItem('maibot-log-line-spacing')).toBe('6')

    sliders[1].focus()
    fireEvent.keyDown(sliders[1], { key: 'ArrowRight' })
    expect(screen.getByText('+56')).toBeInTheDocument()
    expect(window.localStorage.getItem('maibot-log-column-width-extra')).toBe('56')
  })

  it('日期筛选只保留窗口内日志，清除后恢复全部', async () => {
    // 只伪造 Date：日历默认打开「今天」所在月。/10/ 会同时命中「9月10日」
    // 和相邻月「10月*」的 aria-label，必须钉在日志所在的 2026-08。
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(new Date(2026, 7, 13, 12, 0, 0))
    const user = userEvent.setup()
    logWsMocks.getAllLogs.mockReturnValue([
      makeLog('early', { message: '月初日志', timestamp: '2026-08-01 08:00:00' }),
      makeLog('mid', { message: '月中日志', timestamp: '2026-08-13 12:00:00' }),
      makeLog('late', { message: '月末日志', timestamp: '2026-08-20 18:00:00' }),
    ])

    try {
      render(<LogViewerPage />)
      await user.click(screen.getByRole('button', { name: '筛选' }))
      expect(screen.getByText('3 / 3')).toBeInTheDocument()

      await user.click(screen.getByRole('button', { name: /开始日期/ }))
      const startCalendar = await screen.findByRole('grid')
      await user.click(within(startCalendar).getByRole('button', { name: /2026年8月10日/ }))

      expect(screen.queryAllByText('月初日志')).toHaveLength(0)
      expect(screen.getAllByText('月中日志').length).toBeGreaterThan(0)
      expect(screen.getAllByText('月末日志').length).toBeGreaterThan(0)
      expect(screen.getByText('2 / 3')).toBeInTheDocument()

      await user.click(screen.getByRole('button', { name: /结束日期/ }))
      const endCalendar = await screen.findByRole('grid')
      await user.click(within(endCalendar).getByRole('button', { name: /2026年8月15日/ }))

      expect(screen.getAllByText('月中日志').length).toBeGreaterThan(0)
      expect(screen.queryAllByText('月末日志')).toHaveLength(0)
      expect(screen.getByText('1 / 3')).toBeInTheDocument()

      await user.click(screen.getByRole('button', { name: '清除' }))
      expect(screen.getByText('3 / 3')).toBeInTheDocument()
      expect(screen.getAllByText('月初日志').length).toBeGreaterThan(0)
    } finally {
      vi.useRealTimers()
    }
  })

  it('用户向上滚动关闭自动滚动，滚回底部再开启', async () => {
    logWsMocks.getAllLogs.mockReturnValue([makeLog('a1'), makeLog('a2')])
    render(<LogViewerPage />)

    // 首屏日志回填会触发自动滚动，双 rAF 后才允许用户滚动改状态
    await act(async () => {
      await new Promise<void>((resolve) => {
        requestAnimationFrame(() => requestAnimationFrame(() => resolve()))
      })
    })

    const scrollEl = screen.getAllByText('消息-a1')[0].closest('.overflow-auto') as HTMLElement
    expect(scrollEl).not.toBeNull()
    const followButton = screen.getByRole('button', { name: '跟随最新' })
    expect(followButton).toHaveAttribute('aria-pressed', 'true')

    let scrollTop = 0
    Object.defineProperty(scrollEl, 'scrollHeight', { configurable: true, get: () => 500 })
    Object.defineProperty(scrollEl, 'clientHeight', { configurable: true, get: () => 200 })
    Object.defineProperty(scrollEl, 'scrollTop', {
      configurable: true,
      get: () => scrollTop,
      set: (value: number) => {
        scrollTop = value
      },
    })

    act(() => {
      scrollEl.dispatchEvent(new Event('scroll'))
    })
    expect(followButton).toHaveAttribute('aria-pressed', 'false')

    scrollTop = 270
    act(() => {
      scrollEl.dispatchEvent(new Event('scroll'))
    })
    expect(followButton).toHaveAttribute('aria-pressed', 'true')
  })

  it('模块别名：后端 displayName、watchfiles 与插件前缀', async () => {
    logWsMocks.getAllLogs.mockReturnValue([
      makeLog('chat', { module: 'chat', moduleDisplayName: '所见', message: '所见消息' }),
      makeLog('watch', {
        module: 'site-packages.watchfiles.main',
        message: '文件变化',
      }),
      makeLog('plugin', {
        module: '_maibot_plugin_demo.worker',
        message: '插件日志',
      }),
    ])

    render(<LogViewerPage />)

    await userEvent.click(screen.getByRole('button', { name: /来源/ }))
    const moduleFilters = document.getElementById('log-source-panel') as HTMLElement
    expect(within(moduleFilters).getByRole('button', { name: /所见/ })).toBeInTheDocument()
    expect(within(moduleFilters).getByRole('button', { name: /文件变更监控/ })).toBeInTheDocument()
    expect(within(moduleFilters).getByRole('button', { name: /插件运行器/ })).toBeInTheDocument()
  })
})

describe('LogViewerPage 页签与提示', () => {
  it('页签是页面内的文件夹标签，连接状态显示在标签行右侧', async () => {
    render(<LogViewerPage />)

    const tabs = screen.getByRole('tablist', { name: '日志视图' })
    expect(tabs.closest('[data-dashboard-folder-tabs="true"]')).not.toBeNull()
    expect(within(tabs).getByRole('tab', { name: '终端' })).toHaveAttribute('data-state', 'active')
    expect(
      screen.getByText('暂无日志数据').closest('[data-dashboard-folder-panel="true"]')
    ).not.toBeNull()

    const status = document.getElementById('log-viewer-status') as HTMLElement
    await waitFor(() => expect(within(status).getByText('未连接')).toBeInTheDocument())
    expect(within(status).getByText('0 / 0')).toBeInTheDocument()
  })

  it('切换到推理过程页签挂载推理页并卸载终端面板，可再切回', async () => {
    const user = userEvent.setup()

    render(<LogViewerPage />)
    expect(screen.getByText('暂无日志数据')).toBeInTheDocument()
    expect(screen.queryByTestId('reasoning-process-stub')).not.toBeInTheDocument()

    await user.click(screen.getByRole('tab', { name: '推理过程' }))
    const reasoningStub = await screen.findByTestId('reasoning-process-stub')
    // 主文件把工具栏容器等编排参数透传给推理页
    expect(reasoningStub).toHaveAttribute('data-embedded', 'true')
    expect(reasoningStub).toHaveAttribute('data-toolbar-visible', 'true')
    expect(reasoningStub).toHaveAttribute('data-toolbar-container', 'log-terminal-toolbar')
    // 标签行右侧的状态位交给推理页
    expect(reasoningStub).toHaveAttribute('data-status-container', 'log-viewer-status')
    expect(screen.queryByText('暂无日志数据')).not.toBeInTheDocument()

    await user.click(screen.getByRole('tab', { name: '终端' }))
    expect(screen.getByText('暂无日志数据')).toBeInTheDocument()
    expect(screen.queryByTestId('reasoning-process-stub')).not.toBeInTheDocument()
  })

  it('ReasoningLogViewerPage 默认打开推理过程页签', async () => {
    render(<ReasoningLogViewerPage />)

    const reasoningStub = await screen.findByTestId('reasoning-process-stub')
    expect(reasoningStub).toHaveAttribute('data-toolbar-visible', 'true')
    expect(screen.queryByText('暂无日志数据')).not.toBeInTheDocument()
  })

  it('详细统计与终端和推理过程并列，并记住离开前选中的页签', async () => {
    const user = userEvent.setup()
    render(<LogViewerPage />)

    await user.click(screen.getByRole('tab', { name: '详细统计' }))
    expect(await screen.findByTestId('statistics-page-stub')).toBeInTheDocument()
    expect(window.localStorage.getItem(ACTIVE_TAB_KEY)).toBe('statistics')

    cleanup()
    render(<LogViewerPage />)
    expect(await screen.findByTestId('statistics-page-stub')).toBeInTheDocument()
  })

  it('旧详细统计地址默认进入麦麦日志的详细统计页签', async () => {
    render(<StatisticsLogViewerPage />)

    expect(await screen.findByTestId('statistics-page-stub')).toBeInTheDocument()
  })
})
