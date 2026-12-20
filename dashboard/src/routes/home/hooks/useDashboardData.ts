/**
 * useDashboardData —— 仪表盘统计数据领域 hook（页面逻辑下沉）。
 *
 * 保留按 hours 维度的模块级缓存与 stale-while-revalidate，同时显式暴露
 * 加载错误。每次请求都有递增编号，较早请求即使晚返回也不能覆盖当前范围。
 */
import { useCallback, useEffect, useRef, useState } from 'react'

import { backendApi } from '@/lib/http'

import { DEFAULT_TIME_RANGE, type DashboardData } from '../types'

const DASHBOARD_DATA_CACHE_TTL = 5 * 60_000

// 按 hours 维度的模块级缓存（跨组件实例存活，支持 stale-while-revalidate）。
const dashboardDataCache = new Map<number, { timestamp: number; data: DashboardData }>()

function getDashboardErrorMessage(error: unknown): string {
  if (error instanceof Error && error.message.trim()) {
    return error.message
  }
  return '仪表盘数据加载失败，请稍后重试'
}

export function useDashboardData() {
  const [dashboardData, setDashboardData] = useState<DashboardData | null>(
    () => dashboardDataCache.get(DEFAULT_TIME_RANGE)?.data ?? null
  )
  const [error, setError] = useState<string | null>(null)
  const [timeRange, setTimeRangeState] = useState(DEFAULT_TIME_RANGE)

  const latestRequestIdRef = useRef(0)

  useEffect(() => {
    return () => {
      latestRequestIdRef.current += 1
    }
  }, [])

  // 切换范围时立刻使旧请求失效，不必等下一轮 effect 开始请求。
  const setTimeRange = (nextTimeRange: number) => {
    if (nextTimeRange === timeRange) return
    latestRequestIdRef.current += 1
    setTimeRangeState(nextTimeRange)
    // 不保留其他时间范围的数据，避免失败后显示范围与内容不一致。
    setDashboardData(dashboardDataCache.get(nextTimeRange)?.data ?? null)
    setError(null)
  }

  const fetchDashboardData = useCallback(
    async (force = false) => {
      const requestId = ++latestRequestIdRef.current
      setError(null)
      const cached = dashboardDataCache.get(timeRange)
      if (!force && cached && Date.now() - cached.timestamp <= DASHBOARD_DATA_CACHE_TTL) {
        setDashboardData(cached.data)
        return
      }

      try {
        const data = await backendApi.get<DashboardData>('/api/webui/statistics/dashboard', {
          query: { hours: timeRange },
        })
        if (requestId !== latestRequestIdRef.current) return
        dashboardDataCache.set(timeRange, { timestamp: Date.now(), data })
        setDashboardData(data)
      } catch (requestError) {
        if (requestId !== latestRequestIdRef.current) return
        console.error(`获取仪表盘统计失败（${timeRange} 小时）`, requestError)
        setError(getDashboardErrorMessage(requestError))
      }
    },
    [timeRange]
  )

  return {
    dashboardData,
    error,
    loading: dashboardData === null && error === null,
    timeRange,
    setTimeRange,
    fetchDashboardData,
  }
}
