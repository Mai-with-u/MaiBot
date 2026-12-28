import { useTranslation } from 'react-i18next'

import type { ConfigFieldSchema } from '@/lib/plugin-api'

/**
 * 说明插件配置项与环境变量的关系：用户填写的值优先，留空时插件才读取环境变量。
 * 环境变量的值不会传到前端，这里只显示变量名和是否已设置。
 * 传入的是表单里还没保存的值，所以文案只说明保存后的取值规则，不断言运行中的插件正在用哪个值。
 */
export function FieldEnvNote({
  field,
  value,
}: {
  field: Pick<ConfigFieldSchema, 'env' | 'env_available'>
  value: unknown
}) {
  const { t } = useTranslation()
  if (!field.env) return null

  const filled = typeof value === 'string' && value.trim() !== ''
  const state = filled ? 'overridden' : field.env_available ? 'available' : 'notSet'
  return (
    <p className="text-muted-foreground text-xs [overflow-wrap:anywhere]">
      {t(`pluginConfigEnv.${state}`, { name: field.env })}
    </p>
  )
}
