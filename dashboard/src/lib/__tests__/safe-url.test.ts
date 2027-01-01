import { describe, expect, it } from 'vitest'

import { toSafeExternalUrl } from '../safe-url'

describe('toSafeExternalUrl', () => {
  it('allows http and https URLs and trims surrounding whitespace', () => {
    expect(toSafeExternalUrl('https://github.com/owner/repo')).toBe('https://github.com/owner/repo')
    expect(toSafeExternalUrl('http://localhost:8000/docs')).toBe('http://localhost:8000/docs')
    expect(toSafeExternalUrl('  https://example.com/a?x=1#y  ')).toBe('https://example.com/a?x=1#y')
  })

  it('rejects dangerous protocols, relative paths, and empty values', () => {
    for (const candidate of [
      null,
      undefined,
      '',
      '   ',
      'javascript:alert(1)',
      '  JaVaScRiPt:alert(1)',
      'data:text/html,<script>alert(1)</script>',
      'vbscript:msgbox(1)',
      'file:///etc/passwd',
      '/plugins?pluginId=demo',
      'docs/readme.md',
    ]) {
      expect(toSafeExternalUrl(candidate)).toBeNull()
    }
  })
})
