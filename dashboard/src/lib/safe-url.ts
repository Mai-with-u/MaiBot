/**
 * 校验外部跳转链接，仅放行 http/https 协议，阻断 javascript:/data: 等伪协议注入。
 */
export function toSafeExternalUrl(url: string | null | undefined): string | null {
  if (!url) return null
  const trimmed = url.trim()
  if (!trimmed) return null
  try {
    const parsed = new URL(trimmed)
    return parsed.protocol === 'http:' || parsed.protocol === 'https:' ? trimmed : null
  } catch {
    return null
  }
}
