// @vitest-environment node
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiError } from '@/lib/http'
import { getVersionCompatibility } from './version-compatibility-api'
import { APP_VERSION } from './version'

const COMPATIBILITY_PATH = '/api/webui/version-compatibility'

function compatibilityUrl(baseUrl = '') {
  const query = new URLSearchParams({ webui_version: APP_VERSION })
  return `${baseUrl}${COMPATIBILITY_PATH}?${query.toString()}`
}

function mockFetch(response: Response): ReturnType<typeof vi.fn> {
  const fetchMock = vi.fn().mockResolvedValue(response)
  vi.stubGlobal('fetch', fetchMock)
  return fetchMock
}

function jsonResponse(data: unknown, init: ResponseInit = {}): Response {
  const headers = new Headers(init.headers)
  if (!headers.has('content-type')) {
    headers.set('content-type', 'application/json')
  }
  return new Response(JSON.stringify(data), { status: 200, ...init, headers })
}

afterEach(() => {
  vi.unstubAllGlobals()
})

beforeEach(() => {
  vi.unstubAllGlobals()
})

describe('getVersionCompatibility', () => {
  it('通过 authApi 请求免登录接口并在载荷合法时原样返回', async () => {
    const payload = {
      status: 'compatible' as const,
      main_program_version: '1.2.3',
      webui_version: APP_VERSION,
      required_webui_version: '1.7.0',
    }
    const fetchMock = mockFetch(jsonResponse(payload))
    const signal = new AbortController().signal

    await expect(getVersionCompatibility(signal)).resolves.toEqual(payload)
    expect(fetchMock).toHaveBeenCalledWith(
      compatibilityUrl(),
      expect.objectContaining({
        method: 'GET',
        credentials: 'include',
        signal,
        cache: 'no-store',
      })
    )
  })

  it.each(['webui_outdated', 'main_program_outdated'] as const)(
    '接受状态 %s 的合法结果',
    async (status) => {
      const payload = {
        status,
        main_program_version: '1.0.0',
        webui_version: '2.0.0',
        required_webui_version: '2.0.1',
      }
      mockFetch(
        jsonResponse(payload, { headers: { 'content-type': 'application/json; charset=utf-8' } })
      )

      await expect(getVersionCompatibility()).resolves.toEqual(payload)
    }
  )

  it('401 透传 ApiError 且不触发登录重定向', async () => {
    mockFetch(jsonResponse({ detail: '未登录' }, { status: 401 }))

    await expect(getVersionCompatibility()).rejects.toMatchObject({
      name: 'ApiError',
      status: 401,
      message: '未登录',
    })
  })

  it.each([404, 405, 500])('HTTP %s 抛出带状态码的 ApiError', async (status) => {
    mockFetch(new Response('error', { status }))

    await expect(getVersionCompatibility()).rejects.toSatisfy(
      (error: unknown) => error instanceof ApiError && error.status === status
    )
  })

  it('200 但响应体是前端 HTML 页面时抛出路由未命中 ApiError', async () => {
    mockFetch(
      new Response('<!doctype html><html><body>login</body></html>', {
        status: 200,
        headers: { 'content-type': 'TEXT/HTML; charset=utf-8' },
      })
    )

    await expect(getVersionCompatibility()).rejects.toThrow('未命中后端 API 路由')
  })

  it('响应不是合法 JSON 时抛出 ApiError', async () => {
    mockFetch(
      new Response('not-json', {
        status: 200,
        headers: { 'content-type': 'application/json' },
      })
    )

    await expect(getVersionCompatibility()).rejects.toThrow('接口响应不是合法 JSON')
  })
})
