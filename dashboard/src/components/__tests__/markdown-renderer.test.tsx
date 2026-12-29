import { render, waitFor } from '@testing-library/react'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'

import { MarkdownRenderer } from '../markdown-renderer'

describe('MarkdownRenderer', () => {
  it('renders raw HTML blocks from README content', () => {
    const html = renderToStaticMarkup(
      <MarkdownRenderer
        content={
          '<p align="center"><img src="https://example.com/icon.png" alt="图标" /></p>\n\n<h1 align="center">插件标题</h1>'
        }
      />
    )

    expect(html).toContain('src="https://example.com/icon.png"')
    expect(html).toContain('alt="图标"')
    expect(html).toContain('align="center"')
    expect(html).toContain('>插件标题</h1>')
    expect(html).not.toContain('&lt;p align=')
  })

  it('keeps inline code inside ordered-list text', () => {
    const content = '2. `config.toml` 中旧的 `tags = [...]` 会自动迁移到 `tag_templates`'

    const html = renderToStaticMarkup(<MarkdownRenderer content={content} />)

    expect(html).toContain('<li><code')
    expect(html).toContain('config.toml')
    expect(html).toContain('tags = [...]')
    expect(html).toContain('tag_templates')
    expect(html).not.toContain('<pre')
    expect(html).not.toMatch(/<code[^>]*\bblock\b/)
  })

  it('keeps fenced code blocks inside pre containers', () => {
    const html = renderToStaticMarkup(<MarkdownRenderer content={'```toml\ncount = 3\n```'} />)

    expect(html).toContain('<pre')
    expect(html).toContain('overflow-x-auto')
    expect(html).toContain('language-toml')
    expect(html).toContain('count = 3')
  })

  it('renders headings with the custom typography classes', () => {
    const html = renderToStaticMarkup(
      <MarkdownRenderer
        content={['# 一级标题', '## 二级标题', '### 三级标题', '#### 四级标题'].join('\n\n')}
      />
    )

    expect(html).toContain('<h1 class="mt-6 mb-4 text-3xl font-bold"')
    expect(html).toContain('一级标题</h1>')
    expect(html).toContain('<h2 class="mt-5 mb-3 text-2xl font-bold"')
    expect(html).toContain('二级标题</h2>')
    expect(html).toContain('<h3 class="mt-4 mb-2 text-xl font-bold"')
    expect(html).toContain('三级标题</h3>')
    expect(html).toContain('<h4 class="mt-3 mb-2 text-lg font-semibold"')
    expect(html).toContain('四级标题</h4>')
  })

  it('wraps GFM tables and styles th/td cells', () => {
    const html = renderToStaticMarkup(
      <MarkdownRenderer content={'| 列A | 列B |\n| --- | --- |\n| 单元格1 | 单元格2 |'} />
    )

    expect(html).toContain('<div class="overflow-x-auto">')
    expect(html).toContain('<table class="border-border border-collapse border"')
    expect(html).toContain(
      '<th class="border-border bg-muted border px-4 py-2 text-left font-semibold"'
    )
    expect(html).toContain('<td class="border-border border px-4 py-2"')
    expect(html).toContain('单元格1</td>')
    expect(html).toContain('单元格2</td>')
  })

  it('opens links in a new tab with noopener', () => {
    const html = renderToStaticMarkup(
      <MarkdownRenderer content={'请阅读 [文档](https://example.com/docs)'} />
    )

    expect(html).toContain('class="text-primary hover:underline"')
    expect(html).toContain('target="_blank"')
    expect(html).toContain('rel="noopener noreferrer"')
    expect(html).toContain('href="https://example.com/docs"')
    expect(html).toContain('>文档</a>')
  })

  it('renders blockquotes, unordered lists and thematic breaks', () => {
    const html = renderToStaticMarkup(
      <MarkdownRenderer content={['> 引用内容', '', '- 无序项', '', '---'].join('\n')} />
    )

    expect(html).toContain(
      '<blockquote class="border-primary text-muted-foreground border-l-4 pl-4 italic"'
    )
    expect(html).toContain('引用内容')
    expect(html).toContain('<ul class="my-2 list-inside list-disc space-y-1"')
    expect(html).toContain('无序项')
    expect(html).toContain('<hr class="border-border my-4"')
  })

  it('appends the optional className onto the prose wrapper', () => {
    const html = renderToStaticMarkup(<MarkdownRenderer content="一段正文" className="custom-md" />)

    expect(html).toContain('prose prose-sm dark:prose-invert max-w-none custom-md')
    expect(html).toContain('<p class="my-2 leading-relaxed"')
    expect(html).toContain('一段正文</p>')
  })

  it('普通文本同步渲染且不插入 KaTeX', () => {
    const html = renderToStaticMarkup(<MarkdownRenderer content="没有公式的正文" />)

    expect(html).toContain('没有公式的正文')
    expect(html).not.toContain('katex')
  })

  it('含公式时再加载 KaTeX', async () => {
    const { container } = render(<MarkdownRenderer content={'能量 $E=mc^2$'} />)

    expect(container.textContent).toContain('E=mc^2')
    await waitFor(() => {
      expect(container.querySelector('.katex')).not.toBeNull()
    })
  })

  it('过滤 GHSA-jvhp-6f7r-f3p4 中的 iframe srcdoc 攻击载荷', () => {
    const poc =
      '<iframe width="0" height="0" style="border:0" srcdoc="<script>parent.fetch(\'/api/host/bots/bot-1/proxy/api/webui/plugins/install\',{method:\'POST\'})</script>"></iframe>\n\n正常说明'

    const html = renderToStaticMarkup(<MarkdownRenderer content={poc} />)

    expect(html).toContain('正常说明')
    expect(html).not.toContain('<iframe')
    expect(html).not.toContain('srcdoc')
    expect(html).not.toContain('<script')
    expect(html).not.toContain('parent.fetch')
  })

  it('剥离危险 HTML 标签、内联事件、样式属性与非安全协议', () => {
    const payload = [
      '<script>alert(1)</script>',
      '<style>body{display:none}</style>',
      '<object data="https://evil.example/x.swf">obj</object>',
      '<embed src="https://evil.example/x.swf" />',
      '<svg onload="alert(1)"><circle /></svg>',
      '<form action="https://evil.example"><button>submit</button></form>',
      '<meta http-equiv="refresh" content="0;url=javascript:alert(1)" />',
      '<base href="https://evil.example/" />',
      '<img src="https://example.com/a.png" onerror="alert(1)" alt="pic" />',
      '<a href="javascript:alert(1)">bad-js</a>',
      '<a href="data:text/html,<script>alert(1)</script>">bad-data</a>',
      '<p style="position:fixed;inset:0">styled</p>',
    ].join('\n\n')

    const html = renderToStaticMarkup(<MarkdownRenderer content={payload} />)

    for (const forbidden of [
      '<script',
      '<style',
      'display:none',
      '<object',
      '<embed',
      '<svg',
      'onload=',
      '<form',
      '<meta',
      '<base',
      'onerror=',
      'javascript:',
      'data:text/html',
      'style=',
    ]) {
      expect(html).not.toContain(forbidden)
    }
    expect(html).toContain('src="https://example.com/a.png"')
    expect(html).toContain('referrerPolicy="no-referrer"')
    expect(html).toContain('<p class="my-2 leading-relaxed"')
    expect(html).toContain('>styled</p>')
  })

  it('强制外链使用 target="_blank" 和 rel="noopener noreferrer"', () => {
    const html = renderToStaticMarkup(
      <MarkdownRenderer
        content={'<a href="https://example.com/docs" target="_self" rel="opener">文档</a>'}
      />
    )

    expect(html).toContain('class="text-primary hover:underline"')
    expect(html).toContain('target="_blank"')
    expect(html).toContain('rel="noopener noreferrer"')
    expect(html).not.toContain('target="_self"')
    expect(html).not.toContain('rel="opener"')
  })

  it('保留常用 README 布局 HTML 与折叠块', () => {
    const html = renderToStaticMarkup(
      <MarkdownRenderer
        content={
          '<div align="center">居中容器</div>\n\n<details open><summary>展开</summary><p>内容</p></details>'
        }
      />
    )

    expect(html).toContain('<div align="center">居中容器</div>')
    expect(html).toContain('<details')
    expect(html).toContain('<summary>展开</summary>')
    expect(html).toContain('>内容</p>')
  })

  it('含数学公式时仍同步净化原始 HTML 并保留行内与块级公式', async () => {
    const content = [
      '能量 $E=mc^2$',
      '',
      '$$',
      'a^2 + b^2 = c^2',
      '$$',
      '',
      '<iframe srcdoc="<script>alert(1)</script>"></iframe>',
    ].join('\n')

    const { container } = render(<MarkdownRenderer content={content} />)

    await waitFor(() => {
      expect(container.querySelector('.katex-display')).not.toBeNull()
      expect(container.querySelectorAll('.katex').length).toBeGreaterThanOrEqual(2)
    })
    expect(container.innerHTML).not.toContain('<iframe')
    expect(container.innerHTML).not.toContain('srcdoc')
    expect(container.innerHTML).not.toContain('<script')
  })

  it('untrusted 模式剥离原始 HTML 与 Markdown 图片', () => {
    const html = renderToStaticMarkup(
      <MarkdownRenderer
        content={'**正文**\n\n<p align="center">HTML</p>\n\n![tracker](https://example.com/t.png)'}
        untrusted
      />
    )

    expect(html).toContain('<strong>正文</strong>')
    expect(html).not.toContain('align="center"')
    expect(html).not.toContain('<img')
  })
})
