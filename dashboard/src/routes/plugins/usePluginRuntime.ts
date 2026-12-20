import { useQuery } from '@tanstack/react-query'

import { checkGitStatus, getInstalledPlugins, getMaimaiVersion } from '@/lib/plugin-api'

/** 市场和详情共用运行状态。写操作后只刷新已安装列表。 */
export function usePluginRuntime() {
  const git = useQuery({ queryKey: ['plugin-git-status'], queryFn: checkGitStatus })
  const version = useQuery({ queryKey: ['plugin-maimai-version'], queryFn: getMaimaiVersion })
  const installed = useQuery({
    queryKey: ['plugin-installed-list'],
    queryFn: () => getInstalledPlugins({ forceRefresh: true }),
    // 离开市场和详情后释放列表，避免从插件管理页返回时沿用旧安装状态。
    gcTime: 0,
  })
  return { git, version, installed }
}
