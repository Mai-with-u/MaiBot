import { type ReactNode, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useNavigate, useRouterState } from '@tanstack/react-router'
import {
  AlertTriangle,
  Check,
  ChevronDown,
  ChevronRight,
  Code2,
  Info,
  MoreHorizontal,
  Pin,
  PinOff,
  RefreshCw,
  Save,
  ShieldCheck,
  SlidersHorizontal,
  UsersRound,
  X,
} from 'lucide-react'
import { parse as parseToml } from 'smol-toml'

import { DesktopPetCurrentTaskField } from '@/components/DesktopPetCurrentTaskField'
import { DesktopPetSkinField } from '@/components/DesktopPetSkinField'
import { DesktopPetSoundField } from '@/components/DesktopPetSoundField'
import {
  AgentACPField,
  AgentConnectionSettings,
  AgentCustomArgs,
  AgentDesktopField,
} from '@/components/agent/AgentConnectionSettings'
import { Alert, AlertDescription } from '@/components/ui/alert'
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from '@/components/ui/alert-dialog'
import { Button, buttonVariants } from '@/components/ui/button'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import { DashboardFolderPanel, DashboardFolderTabBar } from '@/components/ui/dashboard-tabs'
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu'
import { PillNav } from '@/components/ui/pill-nav'
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover'
import { ScrollArea } from '@/components/ui/scroll-area'
import { Switch } from '@/components/ui/switch'
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { ThinkingIllustration } from '@/components/ui/thinking-illustration'
import { useTheme } from '@/components/use-theme'
import { CodeEditor } from '@/components/CodeEditor'
import { DynamicConfigForm } from '@/components/dynamic-form'
import { ConfigSectionDialog } from '@/components/dynamic-form/ConfigSectionDialog'
import { RestartOverlay } from '@/components/restart-overlay'
import { useToast } from '@/hooks/use-toast'
import { usePinnedConfigTabs } from '@/hooks/use-pinned-config-tabs'
import {
  type BotConfigData,
  getBotConfig,
  getBotConfigCached,
  getBotConfigRaw,
  getBotConfigSchema,
  updateBotConfig,
  updateBotConfigRaw,
  updateBotConfigSection,
} from '@/lib/config-api'
import { buildTabGroupsFromSchema, type TabGroup } from '@/lib/config-tab-groups'
import { fieldHooks } from '@/lib/field-hooks'
import { getConfigSearchField, scrollToConfigSearchField } from '@/lib/config-search-navigation'
import { RestartProvider, useRestart } from '@/lib/restart-context'
import { cn } from '@/lib/utils'
import { SharedGroupsSettings } from '@/routes/chat-management'

import type { ConfigSchema } from '@/types/config-schema'
import {
  AliasNamesHook,
  AMemorixSharedMemoryGroupsHook,
  AMemorixRetrievalChatsHook,
  AMemorixRetrievalFilterGroupHook,
  FocusGroupsHook,
  ChatPromptsHook,
  ChatTalkRuleGroupsHook,
  ExpressionGroupsHook,
  ExpressionLearningListHook,
  LearningBlacklistHook,
  FocusWhitelistHook,
  JargonGroupsHook,
  JargonLearningListHook,
  HiddenFieldHook,
  MCPRootItemsHook,
  MCPServersHook,
  MultipleReplyStyleHook,
  PrivateReplyPauseRulesHook,
  useAutoSave,
} from './bot/hooks'
import { collectChatSettings } from '@/lib/chat-settings-schema'
import { ChatSettings } from './bot/ChatSettings'
import { CapabilitySettings } from './bot/CapabilitySettings'
import { CommandPermissions } from './bot/CommandPermissions'
import { PluginUsagePermissions } from './bot/PluginUsagePermissions'
import { GlobalLearningSettings } from './bot/GlobalLearningSettings'
import { PersonalityProfiles } from './bot/PersonalityProfiles'
import { MemorySwitchGuard, MemorySwitchProvider } from './bot/MemorySwitchGuard'
import { CommonSettings } from './bot/CommonSettings'

type ConfigSectionData = Record<string, unknown>
type BotSettingsMode = 'groups' | 'detail' | 'commands' | 'source' | 'common'
// ==================== 常量定义 ====================
/** Toast 显示前的延迟时间 (毫秒) */
const TOAST_DISPLAY_DELAY = 500
const FILE_MODE_NOTICE_DISMISSED_KEY = 'bot-config-file-mode-notice-dismissed'
const EXPERIMENTAL_FEATURES_NOTICE_DISMISSED_KEY =
  'bot-config-experimental-features-notice-dismissed'
const CONFIG_DIALOG_SECTIONS = new Set(['chat.reply_style'])

// ==================== Tab 分组类型与构建 ====================

interface SubtabPane {
  advanced: boolean
  content: ReactNode
  id: string
  label: string
  presentation?: 'tab' | 'dialog'
}

// 主导出组件：包装 RestartProvider
export function BotConfigPage() {
  const search = useRouterState({ select: (state) => state.location.searchStr })
  if (new URLSearchParams(search).get('mode') === 'common') return <CommonSettings />
  return (
    <RestartProvider>
      <BotConfigPageContent />
    </RestartProvider>
  )
}

// 内部实现组件
function BotConfigPageContent() {
  const navigate = useNavigate()
  const { themeConfig } = useTheme()
  const { pinnedTabs, togglePin } = usePinnedConfigTabs()
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  const [autoSaving, setAutoSaving] = useState(false)
  const [hasUnsavedChanges, setHasUnsavedChanges] = useState(false)
  const [editMode, setEditMode] = useState<BotSettingsMode>('detail')
  const [advancedVisible, setAdvancedVisible] = useState(false)
  const [activeConfigTab, setActiveConfigTab] = useState('bot')
  const [sourceCode, setSourceCode] = useState<string>('')
  const [hasTomlError, setHasTomlError] = useState(false)
  const [tomlErrorMessage, setTomlErrorMessage] = useState<string>('')
  const [showFileModeNotice, setShowFileModeNotice] = useState(
    () => localStorage.getItem(FILE_MODE_NOTICE_DISMISSED_KEY) !== 'true'
  )
  const { toast } = useToast()
  const { triggerRestart, isRestarting } = useRestart()
  const routeSearch = useRouterState({ select: (state) => state.location.searchStr })
  const searchFieldPath = useMemo(() => getConfigSearchField(routeSearch), [routeSearch])
  const lastRouteSearchRef = useRef<string | null>(null)

  // Schema 状态（用于动态 tab 分组）
  const [configSchema, setConfigSchema] = useState<ConfigSchema | null>(null)

  // 同页链接可定位配置栏目、共享组或命令管理；未保存的配置完成后再切换。
  useEffect(() => {
    if (lastRouteSearchRef.current === routeSearch) return
    const params = new URLSearchParams(routeSearch)
    const mode = params.get('mode')
    const tab = params.get('tab')
    if (hasUnsavedChanges || (tab && !configSchema)) return
    lastRouteSearchRef.current = routeSearch
    if (mode === 'groups' || mode === 'commands') {
      setEditMode(mode)
    } else {
      setEditMode('detail')
      if (
        tab &&
        configSchema &&
        buildTabGroupsFromSchema(configSchema).some((item) => item.id === tab)
      ) {
        setActiveConfigTab(tab)
      }
    }
  }, [configSchema, hasUnsavedChanges, routeSearch])

  const [sectionValues, setSectionValues] = useState<Record<string, ConfigSectionData | null>>({})

  // 用于标记初始加载和配置缓存
  const initialLoadRef = useRef(true)
  const configRef = useRef<Record<string, unknown>>({})
  const revisionsRef = useRef<Record<string, string> | undefined>(undefined)
  const rawRevisionRef = useRef<string | undefined>(undefined)

  // ==================== 辅助函数 ====================

  /**
   * 翻译 TOML 错误信息为中文
   */
  const translateTomlError = (errorMessage: string): string => {
    // 分行处理，保留多行格式
    const lines = errorMessage.split('\n')

    // 翻译第一行（主要错误信息）
    let firstLine = lines[0]

    // 移除 "Error: " 前缀（如果有）
    firstLine = firstLine.replace(/^Error:\s*/, '')

    // 常见 TOML 错误模式匹配和翻译
    const translations: Array<[RegExp, string | ((match: RegExpMatchArray) => string)]> = [
      // Invalid TOML document 系列
      [
        /Invalid TOML document: unrecognized escape sequence/,
        'TOML 文档错误：无法识别的转义序列（提示：在双引号字符串中使用 \\\\ 转义反斜杠，或使用单引号字符串）',
      ],
      [
        /Invalid TOML document: (?:only letter, numbers, dashes and underscores are allowed in keys|illegal character in key)/,
        'TOML 文档错误：键名只能包含字母、数字、短横线和下划线',
      ],
      [/Invalid TOML document: (.+)/, 'TOML 文档错误：$1'],

      // 位置错误系列
      [/Unexpected character.*at line (\d+), column (\d+)/, '第 $1 行第 $2 列：意外的字符'],
      [/Expected.*at line (\d+), column (\d+)/, '第 $1 行第 $2 列：缺少必要的字符'],
      [/Invalid.*at line (\d+), column (\d+)/, '第 $1 行第 $2 列：无效的语法'],
      [/Unterminated string at line (\d+)/, '第 $1 行：字符串未正常结束（缺少引号）'],
      [/Duplicate key.*at line (\d+)/, '第 $1 行：重复的键名'],
      [
        /Invalid escape sequence at line (\d+)/,
        '第 $1 行：无效的转义序列（提示：在双引号字符串中使用 \\\\ 转义反斜杠）',
      ],
      [/Expected.*but got.*at line (\d+)/, '第 $1 行：类型不匹配'],
      [/line (\d+), column (\d+)/, '第 $1 行第 $2 列'],

      // 通用错误系列
      [/Unexpected end of input/, '意外的文件结束（可能缺少闭合符号）'],
      [/Unexpected token/, '意外的标记'],
      [/Invalid number/, '无效的数字'],
      [/Invalid date/, '无效的日期格式'],
      [/Invalid boolean/, '无效的布尔值（应为 true 或 false）'],
      [/Unexpected character/, '意外的字符'],
      [/unrecognized escape sequence/, '无法识别的转义序列'],
    ]

    // 尝试翻译第一行
    for (const [pattern, replacement] of translations) {
      if (pattern.test(firstLine)) {
        firstLine = firstLine.replace(pattern, replacement as string)
        break
      }
    }

    // 重组多行错误信息
    if (lines.length > 1) {
      lines[0] = firstLine
      return lines.join('\n')
    }

    return firstLine
  }

  /**
   * 解析并设置所有配置状态
   * 抽取自 loadConfig 和 handleModeChange 中的重复逻辑
   */
  const parseAndSetConfig = useCallback((config: BotConfigData) => {
    const {
      memory: _legacyMemory,
      _section_revisions: revisions,
      ...configWithoutLegacyMemory
    } = config
    revisionsRef.current = revisions && { ...revisions }
    configRef.current = configWithoutLegacyMemory

    setSectionValues(
      Object.fromEntries(
        Object.entries(configWithoutLegacyMemory).map(([sectionName, sectionValue]) => [
          sectionName,
          (sectionValue ?? {}) as ConfigSectionData,
        ])
      )
    )
  }, [])

  /**
   * 构建完整的配置对象用于保存
   */
  const buildFullConfig = useCallback(() => {
    const cleanSectionValues = Object.fromEntries(
      Object.entries(sectionValues).filter(([, value]) => value !== null)
    )

    return {
      ...configRef.current,
      ...cleanSectionValues,
    }
  }, [sectionValues])

  // 加载源代码
  const loadSourceCode = useCallback(async () => {
    try {
      const { content: raw, revision } = await getBotConfigRaw()
      rawRevisionRef.current = revision
      // 将 TOML 基本字符串中的转义序列转换为实际字符以便在编辑器中正确显示
      // 使用正则表达式只处理双引号字符串内的转义序列，不影响单引号字符串
      const unescaped = raw.replace(/"([^"]*)"/g, (_match, content) => {
        const decoded = content
          .replace(/\\n/g, '\n') // 换行符
          .replace(/\\t/g, '\t') // 制表符
          .replace(/\\r/g, '\r') // 回车符
          .replace(/\\"/g, '"') // 双引号
          .replace(/\\\\/g, '\\') // 反斜杠（必须放在最后）
        return `"${decoded}"`
      })
      setSourceCode(unescaped)
      setHasTomlError(false)
    } catch (error) {
      toast({
        variant: 'destructive',
        title: '加载失败',
        description: error instanceof Error ? error.message : '加载源代码失败',
      })
    }
  }, [toast])

  // 加载配置
  const loadConfig = useCallback(
    async (refresh = false): Promise<boolean> => {
      try {
        setLoading(true)
        // 用 allSettled：主配置为必需，schema 为可选，二者失败互不影响
        const [result, schemaResult] = await Promise.allSettled([
          getBotConfigCached(refresh),
          getBotConfigSchema(),
        ])
        if (result.status !== 'fulfilled') {
          toast({
            title: '加载失败',
            description: result.reason instanceof Error ? result.reason.message : '加载配置失败',
            variant: 'destructive',
          })
          setLoading(false)
          return false
        }
        parseAndSetConfig(result.value)
        if (schemaResult.status === 'fulfilled' && schemaResult.value) {
          setConfigSchema(
            (schemaResult.value as unknown as Record<string, unknown>).schema as ConfigSchema
          )
        }
        setHasUnsavedChanges(false)
        initialLoadRef.current = false
        return true
      } catch (error) {
        console.error('加载配置失败:', error)
        toast({
          title: '加载失败',
          description: '无法加载配置文件',
          variant: 'destructive',
        })
        return false
      } finally {
        setLoading(false)
      }
    },
    [toast, parseAndSetConfig]
  )

  useEffect(() => {
    void loadConfig()
  }, [loadConfig])

  useEffect(() => {
    const hookEntries = [
      ['desktop_pet.skin_id', DesktopPetSkinField],
      ['desktop_pet.show_current_task', DesktopPetCurrentTaskField],
      ['desktop_pet.message_sound', DesktopPetSoundField, 'wrapper'],
      ['agent.connection', AgentConnectionSettings, 'wrapper'],
      ['agent.desktop_manifest', AgentDesktopField, 'wrapper'],
      ['agent.acp_args', AgentCustomArgs, 'wrapper'],
      ['agent.acp_command', AgentACPField, 'wrapper'],
      ['agent.acp_cwd', AgentACPField, 'wrapper'],
      ['agent.acp_env', AgentACPField, 'wrapper'],
      ['agent.acp_model', AgentACPField, 'wrapper'],
      ['agent.acp_timeout', AgentACPField, 'wrapper'],
      ['agent.acp_turn_timeout', AgentACPField, 'wrapper'],
      ['agent.acp_idle_timeout', AgentACPField, 'wrapper'],
      ['agent.acp_approval_timeout', AgentACPField, 'wrapper'],
      ['agent.acp_permission_policy', AgentACPField, 'wrapper'],
      ['agent.session_scope', AgentACPField, 'wrapper'],
      ['agent.max_chat_sessions', AgentACPField, 'wrapper'],
      ['agent.max_concurrent_turns', AgentACPField, 'wrapper'],

      ['bot.platform', HiddenFieldHook, 'hidden'],
      ['bot.alias_names', AliasNamesHook],
      ['bot.qq_account', HiddenFieldHook, 'hidden'],
      ['bot.platforms', HiddenFieldHook, 'hidden'],
      ['personality.multiple_reply_style', MultipleReplyStyleHook],
      ['chat.reply_style.chat_prompts', ChatPromptsHook],
      ['chat.reply_timing.talk_rule_groups', ChatTalkRuleGroupsHook],
      ['chat.reply_timing.private_reply_pause_rules', PrivateReplyPauseRulesHook],
      ['experimental.focus_chat_whitelist', FocusWhitelistHook],
      ['experimental.focus_groups', FocusGroupsHook],
      ['expression.expression_groups', ExpressionGroupsHook],
      ['expression.learning_list', ExpressionLearningListHook],
      ['expression.learning_blacklist', LearningBlacklistHook],
      ['jargon.learning_blacklist', LearningBlacklistHook],
      ['jargon.jargon_groups', JargonGroupsHook],
      ['jargon.learning_list', JargonLearningListHook],
      ['a_memorix.global_memory_sharing_enabled', HiddenFieldHook, 'hidden'],
      ['a_memorix.plugin.enabled', MemorySwitchGuard, 'wrapper'],
      ['a_memorix.person_profile.enabled', MemorySwitchGuard, 'wrapper'],
      ['a_memorix.integration.heuristic_memory_recall_enabled', MemorySwitchGuard, 'wrapper'],
      ['a_memorix.image_memory.enabled', MemorySwitchGuard, 'wrapper'],
      ['a_memorix.shared_memory_groups', AMemorixSharedMemoryGroupsHook],
      ['a_memorix.filter.chats', AMemorixRetrievalChatsHook],
      ['a_memorix.filter.retrieval', AMemorixRetrievalFilterGroupHook, 'wrapper'],
      ['a_memorix.filter.retrieval.chat_stream.chats', AMemorixRetrievalChatsHook],
      ['a_memorix.filter.retrieval.chat_summary.chats', AMemorixRetrievalChatsHook],
      ['a_memorix.filter.retrieval.episode.chats', AMemorixRetrievalChatsHook],
      ['mcp.client.roots.items', MCPRootItemsHook],
      ['mcp.servers', MCPServersHook],
    ] as const

    for (const [fieldPath, hookComponent, hookType = 'replace'] of hookEntries) {
      fieldHooks.register(fieldPath, hookComponent, hookType)
    }

    return () => {
      for (const [fieldPath] of hookEntries) {
        fieldHooks.unregister(fieldPath)
      }
    }
  })

  const saveSection = useCallback(async (section: string, data: unknown) => {
    const revisions = revisionsRef.current
    const saved = await updateBotConfigSection(section, data, undefined, revisions?.[section])
    if (revisions && saved.revision) revisions[section] = saved.revision
  }, [])
  const onSaveError = useCallback(
    (error: Error) => {
      toast({ title: '自动保存失败', description: error.message, variant: 'destructive' })
    },
    [toast]
  )
  const { triggerAutoSave, cancelPendingAutoSave, resetAutoSaveState, runWithAutoSaveBarrier } =
    useAutoSave(initialLoadRef.current, setAutoSaving, setHasUnsavedChanges, {
      saveSection,
      onSaveError,
    })

  // 等待先前的分节写入返回最新版本，再校验并提交完整表单。
  const saveFullConfig = (config: Record<string, unknown>) =>
    runWithAutoSaveBarrier(async () => {
      const result = await updateBotConfig({ ...config, _section_revisions: revisionsRef.current })
      revisionsRef.current = result.revisions
    })

  const dismissFileModeNotice = useCallback(() => {
    localStorage.setItem(FILE_MODE_NOTICE_DISMISSED_KEY, 'true')
    setShowFileModeNotice(false)
  }, [])

  // 保存源代码
  const saveSourceCode = async () => {
    try {
      setSaving(true)
      // 编辑器展示时会把 basic string 内的 \n 展开成真实换行；保存前先转回 TOML 转义序列。
      const escapedSourceCode = sourceCode.replace(/"([^"]*)"/g, (_match, content) => {
        const encoded = content
          .replace(/\\/g, '\\\\') // 反斜杠必须先转义，避免 \s 等序列被 TOML 当作非法转义
          .replace(/"/g, '\\"')
          .replace(/\n/g, '\\n')
          .replace(/\t/g, '\\t')
          .replace(/\r/g, '\\r')
        return `"${encoded}"`
      })

      // 前端验证 TOML 格式
      try {
        parseToml(escapedSourceCode)
      } catch (error) {
        const errorMsg = error instanceof Error ? error.message : 'TOML 格式错误'
        const translatedMsg = translateTomlError(errorMsg)
        setHasTomlError(true)
        setTomlErrorMessage(translatedMsg)
        toast({
          variant: 'destructive',
          title: 'TOML 格式错误',
          description: translatedMsg,
        })
        setSaving(false)
        return
      }

      const saved = await updateBotConfigRaw(escapedSourceCode, rawRevisionRef.current)
      rawRevisionRef.current = saved.revision
      setHasUnsavedChanges(false)
      setHasTomlError(false)
      setTomlErrorMessage('')
      toast({
        title: '保存成功',
        description: '配置已保存',
      })
      // 重新加载可视化配置
      if (await loadConfig()) {
        resetAutoSaveState()
      }
    } catch (error) {
      setHasTomlError(true)
      const errorMsg = error instanceof Error ? error.message : '保存配置失败'
      setTomlErrorMessage(errorMsg)
      toast({
        variant: 'destructive',
        title: '保存失败',
        description: errorMsg,
      })
    } finally {
      setSaving(false)
    }
  }

  // 处理模式切换
  const handleModeChange = async (mode: BotSettingsMode) => {
    if (hasUnsavedChanges) {
      toast({
        variant: 'destructive',
        title: '切换失败',
        description: '请先保存当前更改',
      })
      return
    }

    setEditMode(mode)
    const params = new URLSearchParams(routeSearch)
    params.delete('field')
    params.delete('tab')
    if (mode === 'detail' || mode === 'source') {
      params.delete('mode')
    } else {
      params.set('mode', mode)
    }
    const nextSearch = params.size ? `?${params.toString()}` : ''
    lastRouteSearchRef.current = nextSearch
    await navigate({ href: `/config/bot${nextSearch}`, replace: true })
    if (mode === 'common') return
    if (mode === 'source') {
      await loadSourceCode()
    } else {
      // 切换回可视化时,直接重新加载配置但不显示全局 loading
      try {
        const result = await getBotConfig()
        parseAndSetConfig(result)
        resetAutoSaveState()
        setHasUnsavedChanges(false)
      } catch (error) {
        console.error('加载配置失败:', error)
        toast({
          title: '加载失败',
          description: '无法加载配置文件',
          variant: 'destructive',
        })
      }
    }
  }

  // 手动保存
  const saveConfig = async () => {
    try {
      setSaving(true)
      const configToSave = buildFullConfig()
      await saveFullConfig(configToSave)
      toast({
        title: '保存成功',
        description: '麦麦设置已保存',
      })
    } catch (error) {
      console.error('保存配置失败:', error)
      toast({
        title: '保存失败',
        description: (error as Error).message,
        variant: 'destructive',
      })
    } finally {
      setSaving(false)
    }
  }

  const handleReloadFromFile = async () => {
    await cancelPendingAutoSave()
    const loaded = await loadConfig(true)
    if (!loaded) {
      return
    }
    resetAutoSaveState()
    if (editMode === 'source') {
      await loadSourceCode()
    }
    toast({
      title: '已刷新',
      description: '已从 bot_config.toml 重新读取配置',
    })
  }

  // 重启麦麦
  const handleRestart = async () => {
    await triggerRestart()
  }

  // 保存并重启
  const handleSaveAndRestart = async () => {
    try {
      setSaving(true)
      const configToSave = buildFullConfig()
      await saveFullConfig(configToSave)
      toast({
        title: '保存成功',
        description: '配置已保存，即将重启麦麦...',
      })
      // 等待一下让用户看到保存成功的提示
      await new Promise((resolve) => setTimeout(resolve, TOAST_DISPLAY_DELAY))
      await handleRestart()
    } catch (error) {
      console.error('保存失败:', error)
      toast({
        title: '保存失败',
        description: (error as Error).message,
        variant: 'destructive',
      })
    } finally {
      setSaving(false)
    }
  }
  // 保留给后续恢复重启入口或快捷操作复用；当前页面不渲染重启按钮。
  void handleSaveAndRestart

  const savePersonality = async (value: ConfigSectionData) => {
    const { group_chat_prompt, private_chat_prompts, ...personality } = value
    const chat = {
      ...sectionValues.chat,
      reply_style: {
        ...(sectionValues.chat?.reply_style as ConfigSectionData),
        group_chat_prompt,
        private_chat_prompts,
      },
    }
    const configToSave = { ...buildFullConfig(), personality, chat }
    setSectionValues((current) => ({ ...current, personality, chat }))
    // 标记两部分的待保存修订，再通过现有写入屏障一次保存，避免分区自动保存竞争。
    triggerAutoSave('personality', personality)
    triggerAutoSave('chat', chat)
    try {
      await saveFullConfig(configToSave)
    } catch (error) {
      toast({
        title: '保存人设失败',
        description: (error as Error).message,
        variant: 'destructive',
      })
    }
  }

  // 根据 schema 构建 tab 分组
  const tabGroups = useMemo(() => {
    if (!configSchema) return []
    return buildTabGroupsFromSchema(configSchema)
  }, [configSchema])
  const visiblePinnedTabs =
    editMode === 'detail'
      ? pinnedTabs
          .map((pinned) => tabGroups.find((tab) => tab.id === pinned.id))
          .filter((tab): tab is TabGroup => tab !== undefined)
      : []

  useEffect(() => {
    if (!searchFieldPath) {
      return
    }

    const frameId = window.requestAnimationFrame(() => setEditMode('detail'))
    return () => window.cancelAnimationFrame(frameId)
  }, [searchFieldPath])

  const setSectionValue = useCallback(
    (sectionName: string, value: ConfigSectionData) => {
      setSectionValues((current) => ({
        ...current,
        [sectionName]: value,
      }))
      triggerAutoSave(sectionName, value)
    },
    [triggerAutoSave]
  )

  if (!loading && editMode === 'detail') {
    if (tabGroups.length === 0) {
      if (activeConfigTab !== '') setActiveConfigTab('')
    } else if (!tabGroups.some((tab) => tab.id === activeConfigTab)) {
      setActiveConfigTab(tabGroups[0].id)
    }
  }

  if (loading) {
    return (
      <ScrollArea className="h-full">
        <div className="space-y-4 p-4 sm:space-y-6 sm:p-6">
          <div className="flex h-64 items-center justify-center">
            <ThinkingIllustration size="lg" />
          </div>
        </div>
      </ScrollArea>
    )
  }

  return (
    // 手机端由工作区 main 统一滚动，内部视口展开，避免嵌套滚动截住上下滑动。
    <ScrollArea
      className="h-full min-w-0 max-lg:h-auto max-lg:overflow-visible max-lg:[&>[data-dashboard-scrollbar]]:hidden"
      viewportClassName="max-lg:h-auto max-lg:!overflow-visible max-lg:overscroll-auto"
      scrollbars="vertical"
    >
      <div
        className={cn(
          'max-w-full p-4 sm:p-6',
          editMode === 'detail' ? 'space-y-2' : 'space-y-4 sm:space-y-6'
        )}
      >
        {/* 透明吸顶容器只承载独立控件，避免滚动时把整条页面纹理带到内容上方。 */}
        <div
          data-config-section-navigation="true"
          className="sticky top-0 z-20 flex min-w-0 flex-col gap-3 py-2 lg:flex-row lg:items-center"
        >
          <div className="flex w-full min-w-0 items-center gap-3 max-lg:hidden lg:flex-1">
            {editMode === 'detail' && tabGroups.length > 0 && (
              <DropdownMenu>
                <DropdownMenuTrigger asChild>
                  <Button
                    variant="outline"
                    className="group shrink-0 gap-1.5 ![background-image:none] text-base font-semibold"
                    aria-label="选择设置页面"
                  >
                    {tabGroups.find((tab) => tab.id === activeConfigTab)?.label ??
                      tabGroups[0].label}
                    <ChevronDown
                      strokeWidth={1.75}
                      className="text-muted-foreground/75 size-3.5 shrink-0 transition-transform duration-150 group-data-[state=open]:rotate-180"
                      aria-hidden="true"
                    />
                  </Button>
                </DropdownMenuTrigger>
                <DropdownMenuContent
                  align="start"
                  className="flex max-h-[var(--radix-dropdown-menu-content-available-height)] min-w-40 flex-col gap-2 overflow-y-auto ![background-image:none] p-2"
                >
                  {tabGroups.map((tab) => {
                    const pinned = pinnedTabs.some((item) => item.id === tab.id)
                    const PinIcon = pinned ? PinOff : Pin
                    const pinLabel = `${pinned ? '取消钉固' : '钉固'}${tab.label}`
                    return (
                      <div
                        key={tab.id}
                        data-dashboard-button="true"
                        data-config-section-menu-row="true"
                        className={cn(
                          buttonVariants({ variant: 'outline' }),
                          'w-full shrink-0 justify-start gap-1 ![background-image:none] px-2 text-base font-semibold'
                        )}
                      >
                        <DropdownMenuItem
                          asChild
                          onSelect={(event) => {
                            event.preventDefault()
                            togglePin(tab)
                          }}
                        >
                          <button
                            type="button"
                            aria-label={pinLabel}
                            aria-pressed={pinned}
                            title={pinLabel}
                            className={cn(
                              'hover:text-primary focus:text-primary flex h-6 w-6 shrink-0 cursor-pointer items-center justify-center rounded-sm border-0 bg-transparent p-0 shadow-none',
                              pinned ? 'text-primary' : 'text-muted-foreground/60'
                            )}
                          >
                            <PinIcon className="h-3.5 w-3.5" aria-hidden="true" />
                          </button>
                        </DropdownMenuItem>
                        <DropdownMenuItem
                          onSelect={() => setActiveConfigTab(tab.id)}
                          className="min-w-0 flex-1 cursor-pointer self-stretch px-1 text-base font-semibold"
                        >
                          {tab.label}
                          {activeConfigTab === tab.id && (
                            <Check className="ml-auto h-4 w-4" aria-hidden="true" />
                          )}
                        </DropdownMenuItem>
                      </div>
                    )
                  })}
                  <DropdownMenuSeparator />
                  <DropdownMenuItem
                    onSelect={() => void handleModeChange('common')}
                    className={cn(
                      buttonVariants({ variant: 'outline' }),
                      'w-full shrink-0 cursor-pointer justify-start ![background-image:none] text-base font-semibold'
                    )}
                  >
                    公共设置
                  </DropdownMenuItem>
                </DropdownMenuContent>
              </DropdownMenu>
            )}
            {visiblePinnedTabs.length > 0 && (
              <div data-config-pinned-tabs-frame="true" className="min-w-0 flex-1 overflow-hidden">
                {themeConfig.dashboardStyle === 'millennium' ? (
                  <nav
                    aria-label="钉固的设置页面"
                    className="flex items-center gap-2 overflow-x-auto px-2 py-1.5"
                  >
                    {visiblePinnedTabs.map((tab) => (
                      <Button
                        key={tab.id}
                        type="button"
                        size="sm"
                        variant="outline"
                        aria-pressed={activeConfigTab === tab.id}
                        className="shrink-0 text-sm font-semibold"
                        onClick={() => setActiveConfigTab(tab.id)}
                      >
                        {tab.label}
                      </Button>
                    ))}
                  </nav>
                ) : (
                  <PillNav
                    as="nav"
                    variant="pill"
                    size="sm"
                    scrollable
                    ariaLabel="钉固的设置页面"
                    value={activeConfigTab}
                    onChange={setActiveConfigTab}
                    options={visiblePinnedTabs.map((tab) => ({ value: tab.id, label: tab.label }))}
                    className="max-w-full"
                    itemClassName="text-sm font-semibold"
                  />
                )}
              </div>
            )}
          </div>
          {/* 模式页签与刷新、更多按钮保持同一行，桌面端靠右。 */}
          <div className="flex w-full min-w-0 flex-wrap items-center gap-2 sm:justify-end lg:w-auto lg:shrink-0">
            {editMode === 'detail' && activeConfigTab !== 'bot' && (
              <label
                htmlFor="advanced-settings"
                className="flex h-9 w-full shrink-0 cursor-pointer items-center gap-2 self-center px-2 text-sm font-semibold sm:w-auto"
              >
                <Switch
                  id="advanced-settings"
                  checked={advancedVisible}
                  onCheckedChange={setAdvancedVisible}
                  aria-label="高级设置"
                />
                高级设置
              </label>
            )}
            <Tabs
              value={editMode}
              onValueChange={(v) => handleModeChange(v as BotSettingsMode)}
              className="min-w-0 flex-1 sm:w-60 sm:flex-none"
            >
              <TabsList data-config-bot-mode-tabs="true" className="grid h-9 w-full grid-cols-2">
                <TabsTrigger value="detail" className="min-w-0 gap-1 !px-1 text-sm sm:!px-2">
                  <SlidersHorizontal className="h-4 w-4 shrink-0" />
                  详细设置
                </TabsTrigger>
                <TabsTrigger value="commands" className="min-w-0 gap-1 !px-1 text-sm sm:!px-2">
                  <ShieldCheck className="h-4 w-4 shrink-0" />
                  命令管理
                </TabsTrigger>
              </TabsList>
            </Tabs>
            <Button
              onClick={handleReloadFromFile}
              disabled={saving || autoSaving || isRestarting}
              size="sm"
              variant="outline"
              className="h-9 w-9 flex-none px-0"
              aria-label="刷新"
              title="刷新"
            >
              <RefreshCw className="h-4 w-4" />
            </Button>
            <DropdownMenu>
              <DropdownMenuTrigger asChild>
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  className="h-9 w-9 flex-none px-0"
                  aria-label="更多设置"
                  title="更多设置"
                >
                  <MoreHorizontal className="h-4 w-4" />
                </Button>
              </DropdownMenuTrigger>
              <DropdownMenuContent align="end" className="w-44">
                <DropdownMenuItem
                  disabled={saving || autoSaving || !hasUnsavedChanges || isRestarting}
                  onSelect={() => void (editMode === 'source' ? saveSourceCode() : saveConfig())}
                >
                  <Save className="mr-2 h-4 w-4" />
                  手动保存
                  <span className="text-muted-foreground ml-auto text-xs">
                    {saving
                      ? '保存中'
                      : autoSaving
                        ? '自动保存中'
                        : !hasUnsavedChanges
                          ? '已保存'
                          : ''}
                  </span>
                </DropdownMenuItem>
                <DropdownMenuSeparator />
                <DropdownMenuItem onSelect={() => void handleModeChange('groups')}>
                  <UsersRound className="mr-2 h-4 w-4" />
                  共享组设置
                  {editMode === 'groups' && <Check className="ml-auto h-4 w-4" />}
                </DropdownMenuItem>
                <DropdownMenuItem onSelect={() => void handleModeChange('source')}>
                  <Code2 className="mr-2 h-4 w-4" />
                  源文件编辑
                  {editMode === 'source' && <Check className="ml-auto h-4 w-4" />}
                </DropdownMenuItem>
              </DropdownMenuContent>
            </DropdownMenu>
          </div>

          {/* 手机：设置分区排成一行可横滑的胶囊，替代下拉菜单与钉固栏 */}
          {editMode === 'detail' && tabGroups.length > 0 && (
            <div
              data-mobile-pill-nav="true"
              className="-mx-4 flex [scrollbar-width:none] items-center gap-2 overflow-x-auto px-4 pb-1 lg:hidden [&::-webkit-scrollbar]:hidden"
            >
              <PillNav
                as="nav"
                variant="pill"
                size="sm"
                scrollable
                ariaLabel="选择设置页面"
                value={activeConfigTab}
                onChange={(nextValue) => {
                  if (nextValue === '__common__') {
                    void handleModeChange('common')
                    return
                  }
                  setActiveConfigTab(nextValue)
                }}
                options={[
                  ...tabGroups.map((tab) => ({ value: tab.id, label: tab.label })),
                  { value: '__common__', label: '公共设置' },
                ]}
                className="max-w-none shrink-0"
                itemClassName="h-9 px-4 text-[15px]"
              />
            </div>
          )}
        </div>

        {/* 源代码模式 */}
        {editMode === 'source' && (
          <div className="space-y-4">
            {(showFileModeNotice || (hasTomlError && tomlErrorMessage)) && (
              <Alert className={showFileModeNotice ? 'pr-10' : undefined}>
                <Info className="h-4 w-4" />
                {showFileModeNotice && (
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    className="absolute top-2 right-2 h-6 w-6 px-0"
                    aria-label="关闭文件模式提示"
                    title="关闭文件模式提示"
                    onClick={dismissFileModeNotice}
                  >
                    <X className="h-3.5 w-3.5" />
                  </Button>
                )}
                <AlertDescription>
                  {showFileModeNotice && (
                    <>
                      <strong>文件模式：</strong>直接编辑原始配置文件。此功能仅适用于熟悉 TOML
                      语法的用户。只有格式完全正确才能保存。
                    </>
                  )}
                  {hasTomlError && tomlErrorMessage && (
                    <div className="text-destructive bg-destructive/10 mt-3 rounded-md p-3 font-semibold">
                      <div className="mb-2 flex items-center gap-1.5 font-bold">
                        <AlertTriangle className="size-4 shrink-0" aria-hidden="true" />
                        <span>TOML 格式错误：</span>
                      </div>
                      <pre className="font-mono text-sm break-words whitespace-pre-wrap">
                        {tomlErrorMessage}
                      </pre>
                    </div>
                  )}
                </AlertDescription>
              </Alert>
            )}

            <CodeEditor
              value={sourceCode}
              onChange={(value) => {
                setSourceCode(value)
                setHasUnsavedChanges(true)
                // 清除之前的错误状态
                if (hasTomlError) {
                  setHasTomlError(false)
                  setTomlErrorMessage('')
                }
              }}
              language="toml"
              height="calc(100vh - 280px)"
              minHeight="500px"
              placeholder="TOML 配置内容"
            />
          </div>
        )}

        {editMode === 'groups' && (
          <SharedGroupsSettings
            onSectionSaved={(sectionName, value) => {
              configRef.current = { ...configRef.current, [sectionName]: value }
              setSectionValues((current) => ({ ...current, [sectionName]: value }))
            }}
          />
        )}

        {/* 详细设置模式（原可视化模式） */}
        {editMode === 'detail' && (
          <DynamicConfigTabs
            activeTab={activeConfigTab}
            setActiveTab={setActiveConfigTab}
            advancedVisible={advancedVisible}
            setAdvancedVisible={setAdvancedVisible}
            configSchema={configSchema}
            tabGroups={tabGroups}
            sectionValues={sectionValues}
            setSectionValue={setSectionValue}
            onPersonalityChange={savePersonality}
            setHasUnsavedChanges={setHasUnsavedChanges}
            searchFieldPath={searchFieldPath}
          />
        )}

        {editMode === 'commands' && (
          <>
            <PluginUsagePermissions
              pluginSection={sectionValues.plugin ?? null}
              onChange={(value) => {
                setSectionValue('plugin', value)
                setHasUnsavedChanges(true)
              }}
            />
            <CommandPermissions
              pluginSection={sectionValues.plugin ?? null}
              onChange={(value) => {
                setSectionValue('plugin', value)
                setHasUnsavedChanges(true)
              }}
            />
          </>
        )}

        {/* 重启遮罩层 */}
        <RestartOverlay />
      </div>
    </ScrollArea>
  )
}

// ==================== 动态 Tab 渲染组件 ====================

function updateNestedValue(
  target: ConfigSectionData | null | undefined,
  pathSegments: string[],
  value: unknown
): ConfigSectionData {
  const currentTarget = target && typeof target === 'object' && !Array.isArray(target) ? target : {}
  const [currentPath, ...restPath] = pathSegments

  if (!currentPath) {
    return currentTarget
  }

  if (restPath.length === 0) {
    return {
      ...currentTarget,
      [currentPath]: value,
    }
  }

  return {
    ...currentTarget,
    [currentPath]: updateNestedValue(
      currentTarget[currentPath] as ConfigSectionData | undefined,
      restPath,
      value
    ),
  }
}

interface DynamicConfigTabsProps {
  onPersonalityChange: (value: ConfigSectionData) => Promise<void>
  activeTab: string
  setActiveTab: (tab: string) => void
  advancedVisible: boolean
  setAdvancedVisible: (visible: boolean) => void
  configSchema: ConfigSchema | null
  tabGroups: TabGroup[]
  sectionValues: Record<string, ConfigSectionData | null>
  setSectionValue: (sectionName: string, value: ConfigSectionData) => void
  setHasUnsavedChanges: (v: boolean) => void
  searchFieldPath: string
}

function ConfigTabsExpandButton({ expanded, onClick }: { expanded: boolean; onClick: () => void }) {
  return (
    <button
      type="button"
      className="text-foreground hover:text-primary focus-visible:outline-ring inline-flex h-9 w-9 shrink-0 cursor-pointer items-center justify-center self-center border-0 bg-transparent p-0 transition-colors focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2"
      aria-label={expanded ? '收起设置栏目' : '展开更多设置栏目'}
      aria-expanded={expanded}
      title={expanded ? '收起设置栏目' : '展开更多设置栏目'}
      onClick={onClick}
    >
      <ChevronRight
        aria-hidden="true"
        strokeWidth={3.5}
        className={cn(
          'h-6 w-6 motion-safe:transition-transform motion-safe:duration-300',
          expanded && 'rotate-180'
        )}
      />
    </button>
  )
}

function DynamicConfigTabs(props: DynamicConfigTabsProps) {
  const {
    activeTab,
    setActiveTab,
    advancedVisible,
    setAdvancedVisible,
    configSchema,
    searchFieldPath,
    sectionValues,
    setHasUnsavedChanges,
    setSectionValue,
    onPersonalityChange,
    tabGroups,
  } = props
  const initialActiveTab = tabGroups[0]?.id ?? ''
  const [expandedSubtabGroups, setExpandedSubtabGroups] = useState<Record<string, boolean>>({})
  const [activeSubtabByGroup, setActiveSubtabByGroup] = useState<Record<string, string>>({})
  const [openConfigDialog, setOpenConfigDialog] = useState<string | null>(null)
  const [alternateStylesOpen, setAlternateStylesOpen] = useState(false)
  const [chatScope, setChatScope] = useState<'group' | 'private'>('group')
  const [experimentalNoticeOpen, setExperimentalNoticeOpen] = useState(
    () =>
      (activeTab === 'experimental' || initialActiveTab === 'experimental') &&
      localStorage.getItem(EXPERIMENTAL_FEATURES_NOTICE_DISMISSED_KEY) !== 'true'
  )
  const [seenActiveTab, setSeenActiveTab] = useState(activeTab)
  if (seenActiveTab !== activeTab) {
    setSeenActiveTab(activeTab)
    if (
      activeTab === 'experimental' &&
      localStorage.getItem(EXPERIMENTAL_FEATURES_NOTICE_DISMISSED_KEY) !== 'true'
    ) {
      setExperimentalNoticeOpen(true)
    }
  }
  const scrolledSearchFieldRef = useRef('')

  useEffect(() => {
    if (!searchFieldPath) {
      return
    }

    const [sectionName, subcategoryName] = searchFieldPath.split('.')
    const targetTab = tabGroups.find((tab) => tab.sections.includes(sectionName))
    if (!targetTab) {
      return
    }

    const frameId = window.requestAnimationFrame(() => {
      setActiveTab(targetTab.id)
      setAdvancedVisible(true)
      if (
        searchFieldPath === 'personality.multiple_probability' ||
        searchFieldPath === 'personality.multiple_reply_style'
      ) {
        setAlternateStylesOpen(true)
      }

      const chatField =
        configSchema?.nested?.chat &&
        collectChatSettings(configSchema.nested.chat).find(
          ({ path, field }) => ['chat', ...path, field.name].join('.') === searchFieldPath
        )
      const chatLayout = chatField?.field['x-chat-settings']
      if (chatLayout && chatLayout.scope !== 'common') setChatScope(chatLayout.scope)
      if (chatLayout?.dialog) setOpenConfigDialog(searchFieldPath)

      if (subcategoryName) {
        const subtabId = chatLayout ? 'chat' : `${sectionName}.${subcategoryName}`
        if (CONFIG_DIALOG_SECTIONS.has(subtabId)) {
          setOpenConfigDialog(subtabId)
        }
        setActiveSubtabByGroup((current) => ({
          ...current,
          [targetTab.id]: CONFIG_DIALOG_SECTIONS.has(subtabId) ? sectionName : subtabId,
        }))
        setExpandedSubtabGroups((current) => ({
          ...current,
          [targetTab.id]: true,
        }))
      }
    })

    return () => window.cancelAnimationFrame(frameId)
  }, [searchFieldPath, tabGroups, setAdvancedVisible, setActiveTab, configSchema])

  useEffect(() => {
    if (!searchFieldPath || scrolledSearchFieldRef.current === searchFieldPath) {
      return
    }

    let nestedFrameId = 0
    const frameId = window.requestAnimationFrame(() => {
      nestedFrameId = window.requestAnimationFrame(() => {
        if (scrollToConfigSearchField(searchFieldPath)) {
          scrolledSearchFieldRef.current = searchFieldPath
        }
      })
    })

    return () => {
      window.cancelAnimationFrame(frameId)
      if (nestedFrameId) {
        window.cancelAnimationFrame(nestedFrameId)
      }
    }
  }, [
    activeSubtabByGroup,
    activeTab,
    advancedVisible,
    alternateStylesOpen,
    openConfigDialog,
    searchFieldPath,
  ])

  if (tabGroups.length === 0 || !configSchema?.nested) {
    return null
  }

  const dismissExperimentalNotice = () => {
    localStorage.setItem(EXPERIMENTAL_FEATURES_NOTICE_DISMISSED_KEY, 'true')
    setExperimentalNoticeOpen(false)
  }

  const updateSectionValueByPath = (sectionName: string, restPath: string[], value: unknown) => {
    const currentSectionValue = sectionValues[sectionName] ?? {}
    const nextSectionValue =
      restPath.length === 0
        ? (value as ConfigSectionData)
        : updateNestedValue(currentSectionValue, restPath, value)

    setSectionValue(sectionName, nextSectionValue)
    setHasUnsavedChanges(true)
  }

  const renderChatSettings = (quick = false) =>
    configSchema.nested?.chat ? (
      <ChatSettings
        schema={configSchema.nested.chat}
        values={sectionValues.chat ?? {}}
        onChange={(path, value) => updateSectionValueByPath('chat', path, value)}
        scope={chatScope}
        onScopeChange={setChatScope}
        advancedVisible={advancedVisible}
        quick={quick}
        openDialog={openConfigDialog}
        onDialogChange={setOpenConfigDialog}
      />
    ) : null

  const identityFieldNames = new Set(['nickname', 'alias_names'])
  const basicChatPromptFieldNames = new Set(['group_chat_prompt', 'private_chat_prompts'])
  const botSchema = configSchema.nested.bot
  const replyStyleSchema = configSchema.nested.chat?.nested?.reply_style
  const personalitySchema = configSchema.nested.personality
  const hasPersonalitySchema = Boolean(personalitySchema)
  const alternateStyleFieldNames = ['multiple_probability', 'multiple_reply_style']
  // 备用风格集中放在表达风格后的浮层中，不再依赖全局高级设置。
  const alternateStyleSchema: ConfigSchema | null = personalitySchema
    ? {
        ...personalitySchema,
        fields: alternateStyleFieldNames.flatMap((name) => {
          const field = personalitySchema.fields.find((item) => item.name === name)
          return field ? [{ ...field, advanced: false }] : []
        }),
        nested: {},
      }
    : null
  const identitySchema: ConfigSchema | null = botSchema
    ? {
        ...botSchema,
        fields: botSchema.fields
          .filter((field) => identityFieldNames.has(field.name))
          .map((field) => ({ ...field, advanced: false, 'x-row': 'bot-identity' })),
        nested: {},
      }
    : null
  const basicChatPromptSchema: ConfigSchema | null = replyStyleSchema
    ? {
        ...replyStyleSchema,
        fields: replyStyleSchema.fields
          .filter((field) => basicChatPromptFieldNames.has(field.name))
          .map((field) => ({ ...field, advanced: false })),
        nested: {},
      }
    : null
  // 基础页提供常用记忆开关，仍通过记忆配置的原始路径读写。
  const basicMemoryFields = [
    { section: 'plugin', name: 'enabled', label: '启用记忆系统' },
    { section: 'person_profile', name: 'enabled', label: '启用人物画像' },
    { section: 'integration', name: 'heuristic_memory_recall_enabled', label: '启用启发式记忆' },
    { section: 'image_memory', name: 'enabled', label: '启用图片记忆' },
  ].flatMap(({ section, name, label }) => {
    const schema = configSchema.nested?.a_memorix?.nested?.[section]
    const field = schema?.fields.find((item) => item.name === name)
    if (!schema || !field) {
      return []
    }
    return [
      {
        section,
        schema: { ...schema, fields: [{ ...field, label, advanced: false }], nested: {} },
      },
    ]
  })
  const sectionLeadingContent = {
    personality: (
      <div className="space-y-3">
        <PersonalityProfiles
          values={{
            ...sectionValues.personality,
            group_chat_prompt: (sectionValues.chat?.reply_style as ConfigSectionData)
              ?.group_chat_prompt,
            private_chat_prompts: (sectionValues.chat?.reply_style as ConfigSectionData)
              ?.private_chat_prompts,
          }}
          onChange={(value) => {
            void onPersonalityChange(value)
          }}
        />
        {identitySchema && (
          <DynamicConfigForm
            schema={identitySchema}
            values={sectionValues.bot ?? {}}
            onChange={(field, value) => updateSectionValueByPath('bot', [field], value)}
            basePath="bot"
            hooks={fieldHooks}
            advancedVisible={advancedVisible}
          />
        )}
      </div>
    ),
  }
  const sectionTrailingContent = {
    personality: (
      <GlobalLearningSettings
        values={sectionValues}
        sections={(['expression', 'jargon'] as const).filter(
          (section) => configSchema.nested?.[section]
        )}
        onChange={(section, rules) => updateSectionValueByPath(section, ['learning_list'], rules)}
      />
    ),
  }
  const fieldTrailingContent = {
    'personality.reply_style': (
      <div className="space-y-3">
        {alternateStyleSchema && alternateStyleSchema.fields.length > 0 && (
          <Popover open={alternateStylesOpen} onOpenChange={setAlternateStylesOpen}>
            <PopoverTrigger asChild>
              <Button type="button" variant="outline" size="sm" className="group gap-1.5">
                备用表达风格
                <ChevronDown
                  strokeWidth={1.75}
                  className="text-muted-foreground/75 size-3.5 shrink-0 transition-transform duration-150 group-data-[state=open]:rotate-180"
                  aria-hidden="true"
                />
              </Button>
            </PopoverTrigger>
            <PopoverContent
              align="start"
              className="max-h-[min(24rem,var(--radix-popover-content-available-height))] w-[28rem] max-w-[calc(100vw-2rem)] overflow-y-auto p-3"
              aria-label="备用表达风格设置"
            >
              <DynamicConfigForm
                schema={alternateStyleSchema}
                values={sectionValues.personality ?? {}}
                onChange={(field, value) => updateSectionValueByPath('personality', [field], value)}
                basePath="personality"
                hooks={fieldHooks}
              />
            </PopoverContent>
          </Popover>
        )}
        {basicChatPromptSchema && (
          <DynamicConfigForm
            schema={basicChatPromptSchema}
            values={(sectionValues.chat?.reply_style as ConfigSectionData) ?? {}}
            onChange={(field, value) =>
              updateSectionValueByPath('chat', ['reply_style', field], value)
            }
            basePath="chat.reply_style"
            hooks={fieldHooks}
            advancedVisible={advancedVisible}
          />
        )}
      </div>
    ),
  }

  // 仅调整展示归属，身份信息与聊天提示词仍通过原配置路径读写。
  const getDisplaySectionSchema = (sectionName: string, schema: ConfigSchema): ConfigSchema => {
    if (sectionName === 'bot' && configSchema.nested?.personality) {
      return {
        ...schema,
        fields: schema.fields.filter((field) => !identityFieldNames.has(field.name)),
      }
    }
    if (sectionName === 'personality') {
      return {
        ...schema,
        uiLabel: '身份与人格',
        fields: schema.fields.filter(
          (field) =>
            ![...alternateStyleFieldNames, 'profiles', 'selected_profile'].includes(field.name)
        ),
        nested: Object.fromEntries(
          Object.entries(schema.nested ?? {}).filter(([name]) => name !== 'profiles')
        ),
      }
    }
    if (sectionName === 'chat' && replyStyleSchema) {
      return {
        ...schema,
        nested: {
          ...schema.nested,
          reply_style: {
            ...replyStyleSchema,
            uiLabel: '聊天流prompt',
            uiSubLabel: '聊天流prompt',
            uiPresentation: CONFIG_DIALOG_SECTIONS.has('chat.reply_style') ? 'dialog' : 'tab',
            uiAdvanced: false,
            fields: replyStyleSchema.fields.filter(
              (field) =>
                !field['x-chat-settings'] &&
                (!hasPersonalitySchema || !basicChatPromptFieldNames.has(field.name))
            ),
          },
        },
      }
    }
    return schema
  }

  const getSubtabLabel = (schema: ConfigSchema, fallback: string) => {
    return schema.uiSubLabel || schema.uiLabel || schema.classDoc || fallback
  }

  const getObjectSubcategoryEntries = (sectionSchema: ConfigSchema) => {
    const sectionFieldByName = new Map(sectionSchema.fields.map((field) => [field.name, field]))
    return Object.entries(sectionSchema.nested ?? {}).filter(([subcategoryName]) => {
      return sectionFieldByName.get(subcategoryName)?.type === 'object'
    })
  }

  const renderSubtabbedContent = (
    tabId: string,
    tabNestedEntries: readonly (readonly [string, ConfigSchema])[]
  ) => {
    const subtabPanes: SubtabPane[] = []
    const entryMap = new Map<string, ConfigSchema>(
      tabNestedEntries.map(([sectionName, schema]) => [sectionName, schema])
    )
    const childSectionsByParent = new Map<string, Array<readonly [string, ConfigSchema]>>()

    for (const [sectionName, sectionSchema] of tabNestedEntries) {
      const parentName = sectionSchema.uiParent
      if (!parentName || !entryMap.has(parentName)) {
        continue
      }

      const childSections = childSectionsByParent.get(parentName) ?? []
      childSections.push([sectionName, sectionSchema])
      childSectionsByParent.set(parentName, childSections)
    }

    const collectDescendantEntries = (
      parentName: string
    ): Array<readonly [string, ConfigSchema]> => {
      const directChildEntries = childSectionsByParent.get(parentName) ?? []

      return directChildEntries.flatMap(([childName, childSchema]) => {
        return [[childName, childSchema] as const, ...collectDescendantEntries(childName)]
      })
    }

    const renderSectionGroupContent = (sectionEntries: Array<readonly [string, ConfigSchema]>) => {
      const [firstEntry] = sectionEntries
      if (
        sectionEntries.length === 1 &&
        firstEntry &&
        ['jargon', 'emoji'].includes(firstEntry[0])
      ) {
        const [sectionName, schema] = firstEntry
        return (
          <div className="space-y-3">
            <DynamicConfigForm
              schema={schema}
              values={sectionValues[sectionName] ?? {}}
              onChange={(fieldPath, value) =>
                updateSectionValueByPath(sectionName, fieldPath.split('.'), value)
              }
              basePath={sectionName}
              hooks={fieldHooks}
              advancedVisible={advancedVisible}
              sectionColumns={1}
              sectionLeadingContent={sectionLeadingContent}
              sectionTrailingContent={sectionTrailingContent}
              fieldTrailingContent={fieldTrailingContent}
            />
          </div>
        )
      }

      const values = Object.fromEntries(
        sectionEntries.map(([sectionName]) => [sectionName, sectionValues[sectionName] ?? {}])
      )
      const groupSchema: ConfigSchema = {
        className: sectionEntries.map(([sectionName]) => sectionName).join('.'),
        classDoc: sectionEntries[0]?.[1].uiLabel || sectionEntries[0]?.[1].classDoc || '',
        fields: [],
        nested: Object.fromEntries(sectionEntries),
      }

      return (
        <DynamicConfigForm
          schema={groupSchema}
          values={values}
          onChange={(fieldPath, value) => {
            const [sectionName, ...restPath] = fieldPath.split('.')
            if (!sectionName) {
              return
            }

            updateSectionValueByPath(sectionName, restPath, value)
          }}
          hooks={fieldHooks}
          advancedVisible={advancedVisible}
          sectionColumns={2}
          sectionLeadingContent={sectionLeadingContent}
          sectionTrailingContent={sectionTrailingContent}
          fieldTrailingContent={fieldTrailingContent}
        />
      )
    }

    for (const [sectionName, sectionSchema] of tabNestedEntries) {
      if (sectionSchema.uiParent && entryMap.has(sectionSchema.uiParent)) {
        continue
      }

      const sectionValue = (sectionValues[sectionName] ?? {}) as ConfigSectionData
      const allSubcategoryEntries = sectionSchema.uiUseSubTabs
        ? getObjectSubcategoryEntries(sectionSchema)
        : []
      const subcategoryEntries = allSubcategoryEntries.filter(
        ([, schema]) =>
          sectionName !== 'chat' || !schema.fields.every((field) => field['x-chat-settings'])
      )
      const subcategoryNames = new Set(
        allSubcategoryEntries.map(([subcategoryName]) => subcategoryName)
      )
      const rootFields = sectionSchema.fields.filter((field) => !subcategoryNames.has(field.name))
      const rootSchema: ConfigSchema = {
        ...sectionSchema,
        className: `${sectionSchema.className}Root`,
        fields: rootFields,
        nested: {},
      }

      if (rootFields.length > 0) {
        subtabPanes.push({
          advanced: Boolean(sectionSchema.uiAdvanced),
          id: sectionName,
          label: sectionSchema.uiRootSubLabel || getSubtabLabel(sectionSchema, sectionName),
          content: (
            <div className="space-y-3">
              {sectionName === 'chat' ? (
                renderChatSettings()
              ) : (
                <DynamicConfigForm
                  schema={rootSchema}
                  values={sectionValue}
                  onChange={(fieldPath, value) =>
                    updateSectionValueByPath(sectionName, fieldPath.split('.'), value)
                  }
                  basePath={sectionName}
                  hooks={fieldHooks}
                  advancedVisible={advancedVisible}
                  sectionColumns={1}
                />
              )}
            </div>
          ),
        })
      }

      for (const [subcategoryName, subcategorySchema] of subcategoryEntries) {
        subtabPanes.push({
          advanced: Boolean(subcategorySchema.uiAdvanced),
          id: `${sectionName}.${subcategoryName}`,
          label: getSubtabLabel(subcategorySchema, subcategoryName),
          presentation: subcategorySchema.uiPresentation,
          content: (
            <DynamicConfigForm
              schema={subcategorySchema}
              values={(sectionValue[subcategoryName] as Record<string, unknown>) || {}}
              onChange={(fieldPath, value) =>
                updateSectionValueByPath(
                  sectionName,
                  [subcategoryName, ...fieldPath.split('.')],
                  value
                )
              }
              basePath={`${sectionName}.${subcategoryName}`}
              hooks={fieldHooks}
              advancedVisible={advancedVisible}
              sectionColumns={1}
            />
          ),
        })
      }

      for (const [childName, childSchema] of childSectionsByParent.get(sectionName) ?? []) {
        const sectionGroupEntries = [
          [childName, childSchema] as const,
          ...collectDescendantEntries(childName),
        ]
        subtabPanes.push({
          advanced: Boolean(childSchema.uiAdvanced),
          id: childName,
          label: getSubtabLabel(childSchema, childName),
          content: renderSectionGroupContent(sectionGroupEntries),
        })
      }
    }

    if (subtabPanes.length === 0) {
      return null
    }

    const subtabExpanded = Boolean(expandedSubtabGroups[tabId])
    const defaultSubtabPanes = subtabPanes.filter((pane) => !pane.advanced)
    const expandedSubtabPanes = subtabPanes.filter((pane) => pane.advanced)
    const visiblePanes = subtabExpanded
      ? [...defaultSubtabPanes, ...expandedSubtabPanes]
      : defaultSubtabPanes
    const visibleSubtabPanes = visiblePanes.filter((pane) => pane.presentation !== 'dialog')
    const visibleDialogPanes = visiblePanes.filter((pane) => pane.presentation === 'dialog')
    const hasCollapsibleSubtabs = subtabPanes.some((pane) => pane.advanced)
    const hasSubtabBar = visibleSubtabPanes.length > 1 || hasCollapsibleSubtabs
    const visibleSubtabIds = new Set(visibleSubtabPanes.map((pane) => pane.id))
    const activeSubtab = activeSubtabByGroup[tabId]
    const resolvedActiveSubtab = visibleSubtabIds.has(activeSubtab)
      ? activeSubtab
      : (visibleSubtabPanes[0]?.id ?? '')

    const toggleSubtabsExpanded = () => {
      if (
        subtabExpanded &&
        subtabPanes.find((pane) => pane.id === resolvedActiveSubtab)?.advanced
      ) {
        setActiveSubtabByGroup((current) => ({
          ...current,
          [tabId]: defaultSubtabPanes[0]?.id ?? subtabPanes[0].id,
        }))
      }

      setExpandedSubtabGroups((current) => ({
        ...current,
        [tabId]: !subtabExpanded,
      }))
    }

    return (
      <Tabs
        key={subtabPanes.map((pane) => pane.id).join('|')}
        value={resolvedActiveSubtab}
        onValueChange={(value) =>
          setActiveSubtabByGroup((current) => ({
            ...current,
            [tabId]: value,
          }))
        }
      >
        {hasSubtabBar && (
          <DashboardFolderTabBar
            data-config-page-folder-tabs="true"
            data-config-bot-subtab-list="true"
          >
            {visibleSubtabPanes.map((pane) => (
              <TabsTrigger
                key={pane.id}
                value={pane.id}
                data-config-bot-extra-tab={pane.advanced ? 'true' : undefined}
                className={cn(
                  pane.advanced &&
                    'motion-safe:animate-[config-tab-enter_var(--motion-duration-normal)_var(--motion-ease)_both]'
                )}
              >
                {pane.label}
              </TabsTrigger>
            ))}
            {hasCollapsibleSubtabs && (
              <ConfigTabsExpandButton expanded={subtabExpanded} onClick={toggleSubtabsExpanded} />
            )}
          </DashboardFolderTabBar>
        )}

        {visibleSubtabPanes.map((pane) => {
          const content = (
            <>
              {pane.content}
              {visibleDialogPanes
                .filter((dialog) => dialog.id.startsWith(`${pane.id}.`))
                .map((dialog) => (
                  <div key={dialog.id} className="mt-3">
                    <ConfigSectionDialog
                      label={dialog.label}
                      open={openConfigDialog === dialog.id}
                      onOpenChange={(open) => setOpenConfigDialog(open ? dialog.id : null)}
                    >
                      {dialog.content}
                    </ConfigSectionDialog>
                  </div>
                ))}
            </>
          )
          return (
            <TabsContent key={pane.id} value={pane.id} className="mt-0">
              {hasSubtabBar ? (
                <DashboardFolderPanel className="p-4">{content}</DashboardFolderPanel>
              ) : (
                content
              )}
            </TabsContent>
          )
        })}
      </Tabs>
    )
  }

  const renderTabContent = (tab: TabGroup) => {
    const tabNestedEntries = tab.sections
      .map((sectionName) => {
        const schema = configSchema.nested?.[sectionName]
        return [
          sectionName,
          schema ? getDisplaySectionSchema(sectionName, schema) : undefined,
        ] as const
      })
      .filter((entry): entry is readonly [string, ConfigSchema] => Boolean(entry[1]))

    if (tabNestedEntries.length === 0) {
      return null
    }

    // 能力页把能力开关、语音和视觉排在同一块面板里；含其他小节时仍走通用表单。
    const capabilitySections = new Set(['capabilities', 'voice', 'visual'])
    if (
      tabNestedEntries.some(([sectionName]) => sectionName === 'visual') &&
      tabNestedEntries.every(([sectionName]) => capabilitySections.has(sectionName))
    ) {
      return (
        <CapabilitySettings
          schemas={Object.fromEntries(tabNestedEntries)}
          values={sectionValues}
          onChange={(sectionName, path, value) =>
            updateSectionValueByPath(sectionName, path, value)
          }
          advancedVisible={advancedVisible}
        />
      )
    }

    if (tabNestedEntries.some(([, sectionSchema]) => sectionSchema.uiUseSubTabs)) {
      return renderSubtabbedContent(tab.id, tabNestedEntries)
    }

    const values = Object.fromEntries(
      tabNestedEntries.map(([sectionName]) => [sectionName, sectionValues[sectionName] ?? {}])
    )

    const tabSchema: ConfigSchema = {
      className: tab.id,
      classDoc: tab.label,
      fields: [],
      nested: Object.fromEntries(tabNestedEntries),
    }

    return (
      <>
        <DynamicConfigForm
          schema={tabSchema}
          values={values}
          onChange={(fieldPath, value) => {
            const [sectionName, ...restPath] = fieldPath.split('.')
            if (!sectionName) {
              return
            }

            updateSectionValueByPath(sectionName, restPath, value)
          }}
          hooks={fieldHooks}
          advancedVisible={advancedVisible}
          sectionColumns={2}
          sectionLeadingContent={sectionLeadingContent}
          sectionTrailingContent={sectionTrailingContent}
          fieldTrailingContent={fieldTrailingContent}
        />
        {tab.id === 'bot' && renderChatSettings(true)}
        {tab.id === 'bot' && basicMemoryFields.length > 0 && (
          <Card>
            <CardHeader className="border-border/50 border-b pb-3">
              <CardTitle className="text-primary text-base">记忆</CardTitle>
            </CardHeader>
            <CardContent className="space-y-3 pt-3">
              {basicMemoryFields.map(({ section, schema }) => (
                <DynamicConfigForm
                  key={section}
                  schema={schema}
                  values={(sectionValues.a_memorix?.[section] as ConfigSectionData) ?? {}}
                  onChange={(field, value) =>
                    updateSectionValueByPath('a_memorix', [section, field], value)
                  }
                  basePath={`a_memorix.${section}`}
                  hooks={fieldHooks}
                />
              ))}
            </CardContent>
          </Card>
        )}
      </>
    )
  }

  return (
    <MemorySwitchProvider
      memoryEnabled={(sectionValues.a_memorix?.plugin as ConfigSectionData)?.enabled === true}
    >
      <Tabs value={activeTab} onValueChange={setActiveTab} className="w-full">
        {tabGroups.map((tab) => (
          <TabsContent
            key={tab.id}
            value={tab.id}
            className="space-y-4 motion-safe:animate-[config-tab-content-enter_var(--motion-duration-fast)_var(--motion-ease)_both]"
          >
            {renderTabContent(tab)}
          </TabsContent>
        ))}
        <AlertDialog
          open={experimentalNoticeOpen}
          onOpenChange={(open) => {
            if (open) {
              setExperimentalNoticeOpen(true)
              return
            }

            dismissExperimentalNotice()
          }}
        >
          <AlertDialogContent>
            <AlertDialogHeader>
              <AlertDialogTitle>实验性功能</AlertDialogTitle>
              <AlertDialogDescription className="leading-6">
                实验性功能指的是尚未完善、并不适用于所有麦麦、用于测试、可能移除，或可能具有有趣效果的功能选项。请斟酌开启，遇见预料之外的问题时，优先关闭实验性功能看看。
              </AlertDialogDescription>
            </AlertDialogHeader>
            <AlertDialogFooter>
              <AlertDialogAction onClick={dismissExperimentalNotice}>我知道了</AlertDialogAction>
            </AlertDialogFooter>
          </AlertDialogContent>
        </AlertDialog>
      </Tabs>
    </MemorySwitchProvider>
  )
}
