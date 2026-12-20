import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiError, authApi } from '@/lib/http'

import { checkAuthStatus, getAuthStatus, logout } from '../auth'

vi.mock('@/lib/http', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/http')>()
  return {
    ...actual,
    authApi: {
      request: vi.fn(),
      get: vi.fn(),
      post: vi.fn(),
      put: vi.fn(),
      patch: vi.fn(),
      delete: vi.fn(),
    },
  }
})

const getMock = vi.mocked(authApi.get)
const postMock = vi.mocked(authApi.post)

beforeEach(() => {
  getMock.mockReset()
  postMock.mockReset()
})

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('logout', () => {
  /** 用可写的普通对象替换 location，拦截 logout 的整页跳转 */
  function stubLocation(): { href: string } {
    const locationStub = { href: '' }
    vi.stubGlobal('location', locationStub)
    return locationStub
  }

  it('确认登出成功后跳转到登录页', async () => {
    const locationStub = stubLocation()
    postMock.mockResolvedValue({ success: true })

    await logout()

    expect(postMock).toHaveBeenCalledWith('/api/webui/auth/logout')
    expect(locationStub.href).toBe('/auth')
  })

  it('登出请求失败时向页面传递错误并停留在原处', async () => {
    const locationStub = stubLocation()
    const error = new ApiError('登出失败', { status: 500 })
    postMock.mockRejectedValue(error)

    await expect(logout()).rejects.toBe(error)
    expect(locationStub.href).toBe('')
  })

  it('登出接口返回业务失败时不跳转', async () => {
    const locationStub = stubLocation()
    postMock.mockResolvedValue({ success: false, message: '会话撤销失败' })

    await expect(logout()).rejects.toThrow('会话撤销失败')
    expect(locationStub.href).toBe('')
  })
})

describe('getAuthStatus', () => {
  it('请求认证检查接口并原样映射字段', async () => {
    getMock.mockResolvedValue({
      authenticated: true,
      token_source: 'custom',
      is_first_setup: true,
      requires_custom_token: true,
    })

    await expect(getAuthStatus()).resolves.toEqual({
      authenticated: true,
      token_source: 'custom',
      is_first_setup: true,
      requires_custom_token: true,
    })
    expect(getMock).toHaveBeenCalledWith('/api/webui/auth/check', {
      cache: 'no-store',
      signal: expect.any(AbortSignal),
    })
  })

  it('未认证时保留接口返回的精简状态', async () => {
    getMock.mockResolvedValue({ authenticated: false })

    await expect(getAuthStatus()).resolves.toStrictEqual({ authenticated: false })
  })

  it('登录状态缺失时暴露无效响应', async () => {
    getMock.mockResolvedValue({})
    await expect(getAuthStatus()).rejects.toThrow('无效的登录状态')
  })

  it('服务异常时向页面传递错误', async () => {
    const error = new ApiError('接口不可用', { status: 503 })
    getMock.mockRejectedValue(error)
    await expect(getAuthStatus()).rejects.toBe(error)
  })

  it('收到 401 时返回未认证状态', async () => {
    getMock.mockRejectedValue(new ApiError('未认证', { status: 401 }))

    await expect(getAuthStatus()).resolves.toEqual({ authenticated: false })
  })
})

describe('checkAuthStatus', () => {
  it('认证有效时返回 true', async () => {
    getMock.mockResolvedValue({ authenticated: true, token_source: 'env' })

    await expect(checkAuthStatus()).resolves.toBe(true)
    expect(getMock).toHaveBeenCalledWith('/api/webui/auth/check', {
      cache: 'no-store',
      signal: expect.any(AbortSignal),
    })
  })

  it('收到 401 时返回 false', async () => {
    getMock.mockRejectedValue(new ApiError('未认证', { status: 401 }))

    await expect(checkAuthStatus()).resolves.toBe(false)
  })
})
