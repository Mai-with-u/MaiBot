/**
 * IndexedDB 资源存储模块
 * 使用 idb 库封装所有 IndexedDB 操作，用于存储图片和视频资源
 */

import { openDB, type IDBPDatabase } from 'idb'

import { generateId } from '@/lib/id'

/**
 * 资源记录的类型定义
 */
export type AssetRecord = {
  /** 资源唯一标识符 (UUID v4) */
  id: string
  /** 文件名 */
  filename: string
  /** 资源类型 */
  type: 'image' | 'video'
  /** MIME 类型 */
  mimeType: string
  /** 文件内容 */
  blob: Blob
  /** 文件大小（字节） */
  size: number
  /** 创建时间戳 */
  createdAt: number
}

// 常量定义
const DB_NAME = 'maibot-assets'
const STORE_NAME = 'assets'
const DB_VERSION = 1

let dbPromise: Promise<IDBPDatabase<unknown>> | null = null
let activeDb: IDBPDatabase<unknown> | null = null

/**
 * 打开或复用资源数据库单例
 * 初始化 IndexedDB 数据库，并在 blocking/terminated 时自动释放与失效缓存句柄
 *
 * @returns 打开的数据库实例
 */
export async function openAssetDB(): Promise<IDBPDatabase<unknown>> {
  if (!dbPromise) {
    const promise = openDB(DB_NAME, DB_VERSION, {
      upgrade(db) {
        if (!db.objectStoreNames.contains(STORE_NAME)) {
          db.createObjectStore(STORE_NAME, { keyPath: 'id' })
        }
      },
      blocking() {
        if (dbPromise === promise) {
          dbPromise = null
        }
        activeDb?.close()
        activeDb = null
      },
      terminated() {
        activeDb = null
        if (dbPromise === promise) {
          dbPromise = null
        }
      },
    })
      .then((db) => {
        if (dbPromise === promise) {
          activeDb = db
        } else {
          db.close()
        }
        return db
      })
      .catch((error: unknown) => {
        if (dbPromise === promise) {
          dbPromise = null
        }
        throw error
      })

    dbPromise = promise
  }

  return dbPromise
}

/**
 * 关闭已缓存的资源数据库连接并重置单例句柄
 */
export async function closeAssetDB(): Promise<void> {
  const pending = dbPromise
  dbPromise = null
  const db = activeDb
  activeDb = null
  if (db) {
    db.close()
    return
  }
  if (pending) {
    const resolved = await pending.catch(() => null)
    resolved?.close()
  }
}

/**
 * 存储文件到 IndexedDB
 * 根据文件 MIME 类型自动判断资源类型，使用 UUID v4 作为资源 ID
 *
 * @param file - 要存储的文件
 * @returns 生成的资源 ID (UUID v4)
 */
export async function addAsset(file: File): Promise<string> {
  const db = await openAssetDB()
  const id = generateId()

  // 根据 file.type 判断资源类型
  const type: 'image' | 'video' = file.type.startsWith('video/') ? 'video' : 'image'

  const asset: AssetRecord = {
    id,
    filename: file.name,
    type,
    mimeType: file.type,
    blob: file,
    size: file.size,
    createdAt: Date.now(),
  }

  await db.add(STORE_NAME, asset)
  return id
}

/**
 * 获取指定 ID 的资源记录
 * 如果资源不存在，返回 undefined
 *
 * @param id - 资源 ID
 * @returns 资源记录或 undefined
 */
export async function getAsset(id: string): Promise<AssetRecord | undefined> {
  const db = await openAssetDB()
  return (await db.get(STORE_NAME, id)) as AssetRecord | undefined
}

/**
 * 删除指定 ID 的资源
 * 如果资源不存在，该操作不会抛出错误
 *
 * @param id - 资源 ID
 */
export async function deleteAsset(id: string): Promise<void> {
  const db = await openAssetDB()
  await db.delete(STORE_NAME, id)
}

/**
 * 获取所有资源记录列表
 * 返回按创建时间倒序排列的资源列表
 *
 * @returns 资源记录数组
 */
export async function listAssets(): Promise<AssetRecord[]> {
  const db = await openAssetDB()
  const assets = (await db.getAll(STORE_NAME)) as AssetRecord[]
  // 按创建时间倒序排列（最新的在前）
  return assets.sort((a, b) => b.createdAt - a.createdAt)
}
