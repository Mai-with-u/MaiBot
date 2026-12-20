import { act, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import {
  FieldHintPopover,
  ITEM_INLINE_HINT_MAX_LENGTH,
  parseHintSegments,
  resolveFieldHintDisplay,
} from '../field-hint-popover'

describe('parseHintSegments', () => {
  it('识别 Windows 盘符、UNC、Unix 路径及独立反引号行，并过滤非路径普通文案', () => {
    const winPath = 'D:\\napcat\\02_versions\\1.4.11\\plugins\\demo_guard\\media'
    const uncPath = '\\\\nas-server\\share\\maibot\\plugins\\media'
    const unixPath = '~/maibot/plugins/demo_guard/media'
    const backtickCmd = 'python -m pip install -U maibot-plugin-sdk'
    const hint = [
      '把图片/GIF 放进本插件目录的 media 文件夹，然后填写文件名。',
      '支持 PNG/JPG/JPEG/GIF，可放在 memes/a.png 或参考 https://example.com/a/b。',
      winPath,
      uncPath,
      unixPath,
      `\`${backtickCmd}\``,
      '修改后即时生效。',
    ].join('\n')

    const parsed = parseHintSegments(hint)
    expect(parsed.hasCopyable).toBe(true)
    expect(parsed.segments).toEqual([
      {
        kind: 'text',
        text: '把图片/GIF 放进本插件目录的 media 文件夹，然后填写文件名。\n支持 PNG/JPG/JPEG/GIF，可放在 memes/a.png 或参考 https://example.com/a/b。',
      },
      { kind: 'copy', text: winPath, isPath: true },
      { kind: 'copy', text: uncPath, isPath: true },
      { kind: 'copy', text: unixPath, isPath: true },
      { kind: 'copy', text: backtickCmd, isPath: false },
      { kind: 'text', text: '修改后即时生效。' },
    ])
  })

  it('显式 copyText 与 hint 内独立路径重复时去重并应用 copyLabel', () => {
    const winSpacePath = 'C:\\Program Files\\MaiBot\\plugins\\media'
    const parsedDuplicate = parseHintSegments(`请放进目录：\n${winSpacePath}`, winSpacePath, '点击复制目录')
    expect(parsedDuplicate.segments).toEqual([
      { kind: 'text', text: '请放进目录：' },
      { kind: 'copy', text: winSpacePath, isPath: true, label: '点击复制目录' },
    ])

    const parsedExtra = parseHintSegments('输入插件数据目录名。', '/var/lib/maibot/plugins/media', '复制默认目录')
    expect(parsedExtra.segments).toEqual([
      { kind: 'text', text: '输入插件数据目录名。' },
      { kind: 'copy', text: '/var/lib/maibot/plugins/media', isPath: true, label: '复制默认目录' },
    ])
  })
})

describe('resolveFieldHintDisplay', () => {
  it('按策略 1 区分顶层与对象子字段默认模式，并允许显式 hintDisplay 覆盖', () => {
    expect(resolveFieldHintDisplay({ hint: '控制是否开启匹配', context: 'item' })).toBe('inline')

    const exactlyLimit = '一'.repeat(ITEM_INLINE_HINT_MAX_LENGTH)
    expect(resolveFieldHintDisplay({ hint: exactlyLimit, context: 'item' })).toBe('inline')
    expect(resolveFieldHintDisplay({ hint: `${exactlyLimit}超`, context: 'item' })).toBe('popover')

    expect(resolveFieldHintDisplay({ hint: '第一行\n第二行', context: 'item' })).toBe('popover')
    expect(resolveFieldHintDisplay({ hint: '/opt/maibot/plugins/media', context: 'item' })).toBe('popover')
    expect(resolveFieldHintDisplay({ hint: '短说明', copyText: '/opt/media', context: 'item' })).toBe(
      'popover'
    )

    expect(resolveFieldHintDisplay({ hint: '第一行\n第二行', context: 'field' })).toBe('inline')
    expect(
      resolveFieldHintDisplay({
        hint: '第一行\n第二行',
        hintDisplay: 'inline',
        context: 'item',
      })
    ).toBe('inline')
    expect(
      resolveFieldHintDisplay({
        hint: '短说明',
        hintDisplay: 'popover',
        context: 'field',
      })
    ).toBe('popover')
  })
})

describe('FieldHintPopover', () => {
  const originalClipboardDescriptor = Object.getOwnPropertyDescriptor(navigator, 'clipboard')
  const originalExecCommandDescriptor = Object.getOwnPropertyDescriptor(document, 'execCommand')

  beforeEach(() => {
    vi.useFakeTimers()
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.restoreAllMocks()
    if (originalClipboardDescriptor) {
      Object.defineProperty(navigator, 'clipboard', originalClipboardDescriptor)
    } else {
      Reflect.deleteProperty(navigator, 'clipboard')
    }
    if (originalExecCommandDescriptor) {
      Object.defineProperty(document, 'execCommand', originalExecCommandDescriptor)
    } else {
      Reflect.deleteProperty(document, 'execCommand')
    }
  })

  it('支持悬停延迟展开与指针桥接保持打开，并在离开后关闭', () => {
    render(
      <FieldHintPopover
        label="固定回复图片文件"
        hint={'把图片放进目录：\nD:\\napcat\\plugins\\media'}
      />
    )

    const trigger = screen.getByRole('button', { name: '固定回复图片文件说明' })
    expect(screen.queryByText('把图片放进目录：')).not.toBeInTheDocument()

    fireEvent.pointerEnter(trigger, { pointerType: 'mouse' })
    act(() => {
      vi.advanceTimersByTime(160)
    })

    const popover = document.querySelector('[data-dashboard-floating-content="true"]')
    expect(popover).not.toBeNull()
    expect(screen.getByText('把图片放进目录：')).toBeInTheDocument()

    fireEvent.pointerLeave(trigger, { pointerType: 'mouse' })
    act(() => {
      vi.advanceTimersByTime(100)
    })
    fireEvent.pointerEnter(popover as Element, { pointerType: 'mouse' })
    act(() => {
      vi.advanceTimersByTime(300)
    })
    expect(screen.getByText('把图片放进目录：')).toBeInTheDocument()

    fireEvent.pointerLeave(popover as Element, { pointerType: 'mouse' })
    act(() => {
      vi.advanceTimersByTime(200)
    })
    expect(screen.queryByText('把图片放进目录：')).not.toBeInTheDocument()
  })

  it('支持点击固定、再点击或 Esc 关闭，并能一键复制路径与显示反馈', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText },
    })

    const targetPath = 'D:\\napcat\\02_versions\\1.4.11\\plugins\\media'
    render(
      <FieldHintPopover
        label="固定回复图片文件"
        hint={`把图片/GIF 放进插件 media 文件夹：\n${targetPath}`}
      />
    )

    const trigger = screen.getByRole('button', { name: '固定回复图片文件说明' })
    fireEvent.click(trigger)
    expect(trigger).toHaveAttribute('data-pinned', 'true')
    expect(screen.getByText('把图片/GIF 放进插件 media 文件夹：')).toBeInTheDocument()

    // 固定态下指针离开不自动关闭
    fireEvent.pointerLeave(trigger, { pointerType: 'mouse' })
    act(() => {
      vi.advanceTimersByTime(300)
    })
    expect(screen.getByText(targetPath)).toBeInTheDocument()

    const copyBtn = screen.getByRole('button', { name: `复制 ${targetPath}` })
    expect(copyBtn).toHaveTextContent('点击路径复制')

    await act(async () => {
      fireEvent.click(copyBtn)
      await Promise.resolve()
    })

    expect(writeText).toHaveBeenCalledWith(targetPath)
    expect(copyBtn).toHaveTextContent('已复制')

    act(() => {
      vi.advanceTimersByTime(1900)
    })
    expect(copyBtn).toHaveTextContent('点击路径复制')

    // Esc 关闭并重置 pinned 状态
    fireEvent.keyDown(document.activeElement ?? document.body, { key: 'Escape' })
    expect(screen.queryByText(targetPath)).not.toBeInTheDocument()
    expect(trigger).toHaveAttribute('data-pinned', 'false')

    // 再次点击打开然后点击图标自身关闭
    fireEvent.click(trigger)
    expect(screen.getByText(targetPath)).toBeInTheDocument()
    fireEvent.click(trigger)
    expect(screen.queryByText(targetPath)).not.toBeInTheDocument()
  })

  it('navigator.clipboard 不可用时降级使用 document.execCommand 复制', async () => {
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: undefined,
    })
    const execCommand = vi.fn().mockReturnValue(true)
    Object.defineProperty(document, 'execCommand', {
      configurable: true,
      writable: true,
      value: execCommand,
    })

    render(
      <FieldHintPopover
        label="媒体目录"
        hint="请将素材放到以下目录"
        copyText="/opt/maibot/plugins/media"
        copyLabel="点击复制路径"
      />
    )

    fireEvent.click(screen.getByRole('button', { name: '媒体目录说明' }))
    const copyBtn = screen.getByRole('button', { name: '复制 /opt/maibot/plugins/media' })
    expect(copyBtn).toHaveTextContent('点击复制路径')

    await act(async () => {
      fireEvent.click(copyBtn)
      await Promise.resolve()
      await Promise.resolve()
    })

    expect(execCommand).toHaveBeenCalledWith('copy')
    expect(copyBtn).toHaveTextContent('已复制')
  })
})
