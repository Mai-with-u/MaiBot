import type { MigrationConflict } from '@/lib/chat-migration-api'

export const labels: Record<string, string> = {
  scope_label: '作用域',
  situation: '适用情景',
  style: '表达方式',
  content: '黑话',
  meaning: '含义',
  content_list: '学习内容',
  evidence_messages: '证据消息',
  count: '使用次数',
  checked: '已审核',
  modified_by: '修改者',
  created_by: '创建来源',
  is_jargon: '确认为黑话',
  is_complete: '推断已完成',
  is_global: '全局共享',
  last_inference_count: '上次推断时的使用次数',
  session_id_dict: '聊天流使用次数',
  platform: '平台',
  item_id: '聊天对象',
  type: '类型',
  rule_type: '聊天类型',
  use: '使用已学内容',
  learn: '继续学习',
  enabled: '启用',
  paused: '暂停回复',
  prompt: '附加提示词',
  time: '生效时间段',
  value: '查看频率',
  group_id: '相通组',
  group_name: '相通组名称',
  session_id: '聊天流',
  command: '命令',
  target: '目标',
  description: '说明',
  name: '名称',
  message_id: '消息编号',
  text: '内容',
  timestamp: '时间',
  last_active_time: '最近使用',
  create_time: '创建时间',
  created_at: '创建时间',
  created_timestamp: '创建时间',
  updated_timestamp: '更新时间',
  updated_at: '更新时间',
  expression: '表达学习',
  jargon: '黑话学习',
  chat: '聊天',
  learning_list: '学习规则',
  talk_rules: '查看频率规则',
  talk_rule_groups: '查看频率分组',
  groups: '规则组',
  rules: '规则',
  extra_prompt: '附加提示词',
  extra_prompts: '附加提示词',
  private_reply_pause_rules: '私聊暂停规则',
  personality: '人格',
}

export function conflictTitle(item: MigrationConflict) {
  const kinds: Record<string, string> = {
    expressions: '表达',
    jargons: '黑话',
    learned_commands: '学习命令',
    config: '配置',
  }
  const kind = kinds[item.kind] ?? '配置'
  const title =
    item.kind === 'config'
      ? item.label
          .split('.')
          .map((part) => labels[part] ?? part)
          .join(' · ')
      : item.label
  return `${kind}：${title}`
}
