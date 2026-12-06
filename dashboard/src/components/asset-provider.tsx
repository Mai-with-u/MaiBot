/* eslint-disable react-refresh/only-export-components -- revokeAssetUrl 与 Provider 共用同一份 Blob URL 缓存 */
import { useEffect, useMemo } from 'react'
import type { ReactNode } from 'react'

import { getAsset } from '@/lib/asset-store'
import { AssetStoreContext } from '@/lib/asset-store-context'

type AssetStoreProviderProps = {
  children: ReactNode
}

const ASSET_URL_CACHE_LIMIT = 64
const urlCache = new Map<string, string>()
const inFlight = new Map<string, Promise<string | undefined>>()
const loadToken = new Map<string, number>()

function currentToken(assetId: string): number {
  return loadToken.get(assetId) ?? 0
}

function rememberAssetUrl(assetId: string, url: string): void {
  const previous = urlCache.get(assetId)
  if (previous) {
    urlCache.delete(assetId)
    if (previous !== url) URL.revokeObjectURL(previous)
  }
  urlCache.set(assetId, url)
  while (urlCache.size > ASSET_URL_CACHE_LIMIT) {
    const oldest = urlCache.keys().next().value
    if (oldest === undefined) break
    const oldUrl = urlCache.get(oldest)
    urlCache.delete(oldest)
    if (oldUrl) URL.revokeObjectURL(oldUrl)
  }
}

/** 壁纸或资源被删除、替换时立刻回收对应 Blob URL。 */
export function revokeAssetUrl(assetId: string): void {
  loadToken.set(assetId, currentToken(assetId) + 1)
  inFlight.delete(assetId)
  const url = urlCache.get(assetId)
  if (!url) return
  urlCache.delete(assetId)
  URL.revokeObjectURL(url)
}

function readAssetUrl(assetId: string): Promise<string | undefined> {
  const cached = urlCache.get(assetId)
  if (cached) {
    urlCache.delete(assetId)
    urlCache.set(assetId, cached)
    return Promise.resolve(cached)
  }
  const pending = inFlight.get(assetId)
  if (pending) return pending
  const token = currentToken(assetId)
  const request = getAsset(assetId)
    .then((record) => {
      if (currentToken(assetId) !== token || !record) return undefined
      const url = URL.createObjectURL(record.blob)
      if (currentToken(assetId) !== token) {
        URL.revokeObjectURL(url)
        return undefined
      }
      rememberAssetUrl(assetId, url)
      return url
    })
    .finally(() => {
      if (inFlight.get(assetId) === request) inFlight.delete(assetId)
    })
  inFlight.set(assetId, request)
  return request
}

export function AssetStoreProvider({ children }: AssetStoreProviderProps) {
  const value = useMemo(
    () => ({
      getAssetUrl: readAssetUrl,
    }),
    [],
  )

  // Cleanup: revoke all blob URLs on unmount
  useEffect(() => {
    return () => {
      for (const assetId of urlCache.keys()) {
        loadToken.set(assetId, currentToken(assetId) + 1)
      }
      for (const url of urlCache.values()) URL.revokeObjectURL(url)
      urlCache.clear()
      inFlight.clear()
    }
  }, [])

  return <AssetStoreContext value={value}>{children}</AssetStoreContext>
}
