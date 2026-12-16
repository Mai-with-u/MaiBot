// @vitest-environment node
/**
 * theme/sanitizer 单元测试：验证 CSS 危险模式过滤与行号告警准确性。
 */
import { describe, expect, it } from 'vitest'

import { sanitizeCSS } from '../sanitizer'

describe('sanitizeCSS', () => {
  it('安全 CSS 原样保留且不产生警告', () => {
    const raw = '.card { color: red; }'
    const result = sanitizeCSS(raw)

    expect(result.css).toBe(raw)
    expect(result.warnings).toEqual([])
  })

  it('移除 @import 语句并给出对应警告', () => {
    const result = sanitizeCSS('@import url("https://evil.com/x.css");')

    expect(result.css).toBe('')
    expect(result.warnings).toEqual(['Line 1: 移除 @import 语句（禁止加载外部资源）'])
  })

  it('移除加载外部资源的 url() 调用', () => {
    const result = sanitizeCSS('.bg { background: url(https://evil.com/a.png); }')

    expect(result.css).not.toContain('evil.com')
    expect(result.warnings).toEqual(['Line 1: 移除 url() 调用（禁止外部请求）'])
  })

  it('移除 data: 协议的 url() 调用', () => {
    const result = sanitizeCSS('.icon { background: url(data:image/png;base64,AAAA); }')

    expect(result.css).not.toContain('data:')
    expect(result.warnings).toEqual(['Line 1: 移除 url() 调用（禁止外部请求）'])
  })

  it('站内相对路径的 url() 不受影响', () => {
    const raw = '.bg { background: url(/assets/a.png); }'
    const result = sanitizeCSS(raw)

    expect(result.css).toBe(raw)
    expect(result.warnings).toEqual([])
  })

  it('移除 javascript: 协议片段', () => {
    const result = sanitizeCSS('.a { content: "javascript:alert(1)"; }')

    expect(result.css).not.toContain('javascript:')
    expect(result.css).toContain('alert(1)')
    expect(result.warnings).toEqual(['Line 1: 移除 javascript: 协议（XSS 防护）'])
  })

  it('移除 expression() 函数', () => {
    const result = sanitizeCSS('.a { width: expression(alert(1)); }')

    expect(result.css).not.toContain('expression')
    expect(result.warnings).toEqual(['Line 1: 移除 expression() 函数（IE 遗留 XSS 向量）'])
  })

  it('移除 -moz-binding 属性', () => {
    const result = sanitizeCSS('.a { -moz-binding: url("http://evil/x.xml"); }')

    expect(result.css).not.toContain('-moz-binding')
    expect(result.warnings).toEqual(['Line 1: 移除 -moz-binding 属性（Firefox XSS 向量）'])
  })

  it('移除 behavior: 属性', () => {
    const result = sanitizeCSS('.a { behavior: url(#default#time2); }')

    expect(result.css).not.toContain('behavior')
    expect(result.warnings).toEqual(['Line 1: 移除 behavior: 属性（IE HTC）'])
  })

  it('多行输入时警告标注正确行号并清理产生的空行', () => {
    const raw = [
      '.safe { color: red; }',
      '',
      '@import "https://evil.com/theme.css";',
      '.after { margin: 0; }',
    ].join('\n')

    const result = sanitizeCSS(raw)

    expect(result.warnings).toEqual(['Line 3: 移除 @import 语句（禁止加载外部资源）'])
    // 被移除的行与原有空行会被压缩，只留下安全内容
    expect(result.css).toBe('.safe { color: red; }\n.after { margin: 0; }')
  })

  it('连续多行命中同一规则时所有奇偶行都会报告告警并清除全部载荷', () => {
    const raw = [
      '.a { background: url(https://evil.com/1.png); }',
      '.b { background: url(https://evil.com/2.png); }',
      '.c { background: url(https://evil.com/3.png); }',
      '.d { background: url(https://evil.com/4.png); }',
    ].join('\n')

    const result = sanitizeCSS(raw)

    expect(result.css).not.toContain('evil.com')
    expect(result.warnings).toEqual([
      'Line 1: 移除 url() 调用（禁止外部请求）',
      'Line 2: 移除 url() 调用（禁止外部请求）',
      'Line 3: 移除 url() 调用（禁止外部请求）',
      'Line 4: 移除 url() 调用（禁止外部请求）',
    ])
  })

  it('同一行多个危险载荷全部被移除，且多次调用不残留正则状态', () => {
    const raw = '.x { content: "javascript:a()"; background: "javascript:b()"; }'

    const first = sanitizeCSS(raw)
    const second = sanitizeCSS(raw)

    expect(first.css).not.toContain('javascript:')
    expect(first.warnings).toEqual(['Line 1: 移除 javascript: 协议（XSS 防护）'])
    expect(second).toEqual(first)
  })
})
