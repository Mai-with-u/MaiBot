import { Alert, AlertAction, AlertDescription } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'

import type { usePluginRuntime } from './usePluginRuntime'

export function PluginRuntimeErrors({
  git,
  version,
  installed,
}: ReturnType<typeof usePluginRuntime>) {
  const sources = [
    ['读取 Git 状态失败', git],
    ['读取麦麦版本失败', version],
    ['刷新已安装插件列表失败', installed],
  ] as const

  return sources.map(([title, query]) =>
    query.isError ? (
      <Alert key={title} variant="destructive">
        <AlertDescription>
          {title}：{query.error.message}
        </AlertDescription>
        <AlertAction>
          <Button
            size="sm"
            variant="outline"
            disabled={query.isFetching}
            onClick={() => void query.refetch()}
          >
            重试
          </Button>
        </AlertAction>
      </Alert>
    ) : null
  )
}
