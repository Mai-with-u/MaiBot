import { OTHER_SERIES_COLOR, seriesColor } from '../statistics-model'
import type { DetailedPeriodTrend } from '../types'

export type TrendMetric = 'cost' | 'tokens' | 'requests' | 'messages'
export type TrendGroup = 'total' | 'model' | 'module' | 'chat'

/** 趋势图单独展示的系列数，其余合并为「其他」（最多 5 条系列） */
const TREND_SERIES_LIMIT = 4

interface TrendSeries {
  key: string
  name: string
  color: string
  values: number[]
}

export function totalSeries(trend: DetailedPeriodTrend, metric: TrendMetric): number[] {
  return {
    cost: trend.costs,
    tokens: trend.tokens,
    requests: trend.requests,
    messages: trend.messages,
  }[metric]
}

function groupedSeries(trend: DetailedPeriodTrend, metric: TrendMetric, group: TrendGroup) {
  if (group === 'model') {
    return {
      cost: trend.cost_by_model,
      tokens: trend.tokens_by_model,
      requests: trend.requests_by_model,
    }[metric as 'cost' | 'tokens' | 'requests']
  }
  if (group === 'module') return trend.cost_by_module
  return trend.message_by_chat
}

export function buildTrendSeries(
  trend: DetailedPeriodTrend,
  metric: TrendMetric,
  group: TrendGroup,
  totalLabel: string,
  otherLabel: (count: number) => string
): TrendSeries[] {
  if (group === 'total') {
    return [
      { key: 's0', name: totalLabel, color: seriesColor(0), values: totalSeries(trend, metric) },
    ]
  }
  const entries = Object.entries(groupedSeries(trend, metric, group))
    .map(([name, values]) => ({
      name,
      values,
      sum: values.reduce((total, value) => total + value, 0),
    }))
    .filter((entry) => entry.sum > 0)
    .sort((a, b) => b.sum - a.sum)
  const head = entries.slice(0, TREND_SERIES_LIMIT)
  const rest = entries.slice(TREND_SERIES_LIMIT)
  const series: TrendSeries[] = head.map((entry, index) => ({
    key: `s${index}`,
    name: entry.name,
    color: seriesColor(index),
    values: entry.values,
  }))
  if (rest.length > 0) {
    series.push({
      key: 'other',
      name: otherLabel(rest.length),
      color: OTHER_SERIES_COLOR,
      values: trend.time_labels.map((_, index) =>
        rest.reduce((sum, entry) => sum + (entry.values[index] ?? 0), 0)
      ),
    })
  }
  return series
}
