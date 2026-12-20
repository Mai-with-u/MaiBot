import { authApi } from '@/lib/http'
import { APP_VERSION } from '@/lib/version'

export type VersionCompatibilityStatus = 'compatible' | 'webui_outdated' | 'main_program_outdated'

export interface VersionCompatibilityResult {
  status: VersionCompatibilityStatus
  main_program_version: string
  webui_version: string
  required_webui_version: string
}

/**
 * 该接口必须保持免登录且 401 不跳转：版本不匹配提示需要在认证页和首次配置页之前显示。
 * 接口不可用时调用方只记录警告，不能在缺少版本数据的情况下推断任一端版本过低。
 */
export async function getVersionCompatibility(
  signal?: AbortSignal
): Promise<VersionCompatibilityResult> {
  return authApi.get<VersionCompatibilityResult>('/api/webui/version-compatibility', {
    query: { webui_version: APP_VERSION },
    cache: 'no-store',
    signal,
    errorMessage: '版本兼容性检查失败',
  })
}
