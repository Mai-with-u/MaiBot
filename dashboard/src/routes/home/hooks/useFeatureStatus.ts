import { useEffect, useState } from 'react'

import type { LightStatus } from '@/components/ui/status-light'
import { getBotConfigCached, getModelConfigCached } from '@/lib/config-api'

async function readMemoryEnabled() {
  const config = await getBotConfigCached()
  const memory = config.a_memorix as { plugin?: { enabled?: boolean } } | undefined
  const enabled = memory?.plugin?.enabled
  if (typeof enabled !== 'boolean') throw new Error('a_memorix.plugin.enabled 必须是布尔值')
  return enabled
}

async function readVisualEnabled() {
  const config = await getModelConfigCached()
  const tasks = config.model_task_config as { vlm?: { model_list?: string[] } } | undefined
  const models = tasks?.vlm?.model_list
  if (!Array.isArray(models) || models.some((name) => typeof name !== 'string')) {
    throw new Error('model_task_config.vlm.model_list 必须是模型名称列表')
  }
  return models.some((name) => name.trim().length > 0)
}

function useFeatureLight(name: string, read: () => Promise<boolean>): LightStatus {
  const [status, setStatus] = useState<LightStatus>('mixed')
  useEffect(() => {
    let cancelled = false
    read().then(
      (enabled) => {
        if (!cancelled) setStatus(enabled ? 'on' : 'off')
      },
      (error) => {
        if (cancelled) return
        console.error(`读取${name}启用状态失败`, error)
        setStatus('error')
      }
    )
    return () => {
      cancelled = true
    }
  }, [name, read])
  return status
}

/** 记忆和视觉分别读取主配置与模型配置，独立显示加载、失败和开关状态。 */
export function useFeatureStatus() {
  const memory = useFeatureLight('记忆', readMemoryEnabled)
  const visual = useFeatureLight('视觉', readVisualEnabled)
  return { memory, visual }
}
