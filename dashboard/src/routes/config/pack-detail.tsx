/**
 * Pack 详情页面
 *
 * 查看 Pack 详情并应用到本地配置
 */

import { useState, useEffect, useCallback } from 'react'
import { useNavigate } from '@tanstack/react-router'
import { packDetailRoute } from '@/router'
import {
  Package,
  ArrowLeft,
  Download,
  Heart,
  Clock,
  User,
  Server,
  Layers,
  ListChecks,
  Tag,
  Check,
  AlertTriangle,
  Info,
  ChevronRight,
  Key,
  Settings,
  Loader2,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Checkbox } from '@/components/ui/checkbox'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { RadioGroup, RadioGroupItem } from '@/components/ui/radio-group'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { Skeleton } from '@/components/ui/skeleton'
import { ScrollArea } from '@/components/ui/scroll-area'
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert'
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import {
  Accordion,
  AccordionContent,
  AccordionItem,
  AccordionTrigger,
} from '@/components/ui/accordion'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import { Separator } from '@/components/ui/separator'
import { toast } from '@/hooks/use-toast'
import {
  getPack,
  recordPackDownload,
  togglePackLike,
  checkPackLike,
  detectPackConflicts,
  applyPack,
  getPackUserId,
  type ModelPack,
  type ApplyPackOptions,
  type ApplyPackConflicts,
  type PackPreview,
} from '@/lib/pack-api'

// 任务类型名称映射
const TASK_TYPE_NAMES: Record<string, string> = {
  utils: '通用工具',
  utils_small: '轻量工具',
  tool_use: '工具调用',
  replyer: '回复生成',
  planner: '规划推理',
  vlm: '视觉模型',
  voice: '语音处理',
  embedding: '向量嵌入',
  lpmm_entity_extract: '实体提取',
  lpmm_rdf_build: 'RDF构建',
}

export default function PackDetailPage() {
  const { packId } = packDetailRoute.useParams()
  const navigate = useNavigate()

  const [pack, setPack] = useState<ModelPack | null>(null)
  const [loading, setLoading] = useState(true)
  const [liked, setLiked] = useState(false)
  const [liking, setLiking] = useState(false)

  // 应用向导状态
  const [showApplyDialog, setShowApplyDialog] = useState(false)
  const [applyStep, setApplyStep] = useState(1)
  const [preview, setPreview] = useState<PackPreview | null>(null)
  const [detectingConflicts, setDetectingConflicts] = useState(false)
  const [applying, setApplying] = useState(false)

  // 应用选项
  const [applyOptions, setApplyOptions] = useState<ApplyPackOptions>({
    apply_providers: true,
    apply_models: true,
    apply_task_config: true,
    task_mode: 'append',
    selected_providers: undefined,
    selected_models: undefined,
    selected_tasks: undefined,
  })

  // 提供商映射和 API Key
  const [providerMapping, setProviderMapping] = useState<Record<string, string>>({})
  const [newProviderApiKeys, setNewProviderApiKeys] = useState<Record<string, string>>({})

  const userId = getPackUserId()

  // 加载 Pack
  const loadPack = useCallback(async () => {
    if (!packId) return

    setLoading(true)
    try {
      const data = await getPack(packId)
      setPack(data)

      const isLiked = await checkPackLike(packId, userId)
      setLiked(isLiked)
    } catch (error) {
      console.error('加载 Pack 失败:', error)
      toast({ title: '加载模板失败', variant: 'destructive' })
    } finally {
      setLoading(false)
    }
  }, [packId, userId])

  useEffect(() => {
    loadPack()
  }, [loadPack])

  // 点赞
  const handleLike = async () => {
    if (!packId || liking) return

    setLiking(true)
    try {
      const result = await togglePackLike(packId, userId)
      setLiked(result.liked)
      setPack((current) => (current?.id === packId ? { ...current, likes: result.likes } : current))
    } catch (error) {
      console.error('点赞失败:', error)
      toast({ title: '点赞失败', variant: 'destructive' })
    } finally {
      setLiking(false)
    }
  }

  const closeApplyDialog = () => {
    setShowApplyDialog(false)
    setPreview(null)
    setNewProviderApiKeys({})
  }

  // 开始应用流程
  const startApply = async () => {
    if (!pack) return

    setShowApplyDialog(true)
    setApplyStep(1)
    setDetectingConflicts(true)

    try {
      const detected = await detectPackConflicts(pack)
      setPreview(detected)

      // 初始化提供商映射（已存在的提供商默认使用第一个匹配的本地提供商）
      const mapping: Record<string, string> = {}
      for (const c of detected.conflicts.existing_providers) {
        mapping[c.pack_provider.name] = c.local_providers[0].name
      }
      setProviderMapping(mapping)
    } catch (error) {
      console.error('检测冲突失败:', error)
      toast({ title: '检测配置冲突失败', variant: 'destructive' })
      closeApplyDialog()
    } finally {
      setDetectingConflicts(false)
    }
  }

  // 执行应用
  const executeApply = async () => {
    if (!pack || !preview) return

    setApplying(true)
    try {
      await applyPack(pack, preview.config, applyOptions, providerMapping, newProviderApiKeys)
      toast({ title: '配置模板应用成功！' })
      closeApplyDialog()
    } catch (error) {
      console.error('应用 Pack 失败:', error)
      toast({
        title: error instanceof Error ? error.message : '应用配置失败',
        variant: 'destructive',
      })
      return
    } finally {
      setApplying(false)
    }

    // 下载统计由独立服务确认，应用结果以本地配置保存为准。
    try {
      await recordPackDownload(pack.id, userId)
      setPack((current) =>
        current?.id === pack.id ? { ...current, downloads: current.downloads + 1 } : current
      )
    } catch (error) {
      console.error('记录 Pack 下载失败', pack.id, error)
    }
  }

  // 格式化日期
  const formatDate = (dateStr: string) => {
    const date = new Date(dateStr)
    return date.toLocaleDateString('zh-CN', {
      year: 'numeric',
      month: 'long',
      day: 'numeric',
    })
  }

  if (loading) {
    return <PackDetailSkeleton />
  }

  if (!pack) {
    return (
      <div className="py-12 text-center">
        <Package className="mx-auto mb-4 h-16 w-16 opacity-50" />
        <h2 className="text-xl font-semibold">模板不存在</h2>
        <p className="text-muted-foreground mt-2">该配置模板可能已被删除或尚未通过审核</p>
        <Button className="mt-4" onClick={() => navigate({ to: '/config/pack-market' })}>
          <ArrowLeft className="mr-2 h-4 w-4" />
          返回市场
        </Button>
      </div>
    )
  }

  return (
    <div className="flex h-[calc(100vh-4rem)] flex-col p-4 sm:p-6">
      <ScrollArea className="flex-1">
        <div className="space-y-4 sm:space-y-6">
          {/* 返回按钮 */}
          <Button
            variant="ghost"
            size="sm"
            onClick={() => navigate({ to: '/config/pack-market' })}
            className="gap-2"
          >
            <ArrowLeft className="h-4 w-4" />
            返回市场
          </Button>

          {/* 头部信息 */}
          <div className="flex flex-col gap-6 md:flex-row">
            <div className="flex-1 space-y-4">
              <div className="flex items-start gap-3">
                <Package className="text-primary mt-1 h-10 w-10" />
                <div>
                  <h1 className="flex items-center gap-2 text-2xl font-bold">
                    {pack.name}
                    <Badge variant="secondary">v{pack.version}</Badge>
                  </h1>
                  <p className="text-muted-foreground mt-1">{pack.description}</p>
                </div>
              </div>

              {/* 元信息 */}
              <div className="text-muted-foreground flex flex-wrap gap-4 text-sm">
                <span className="flex items-center gap-1">
                  <User className="h-4 w-4" />
                  {pack.author}
                </span>
                <span className="flex items-center gap-1">
                  <Clock className="h-4 w-4" />
                  {formatDate(pack.created_at)}
                </span>
                <span className="flex items-center gap-1">
                  <Download className="h-4 w-4" />
                  {pack.downloads} 次下载
                </span>
                <span className="flex items-center gap-1">
                  <Heart className={`h-4 w-4 ${liked ? 'fill-red-500 text-red-500' : ''}`} />
                  {pack.likes} 赞
                </span>
              </div>

              {/* 标签 */}
              {pack.tags && pack.tags.length > 0 && (
                <div className="flex flex-wrap gap-2">
                  {pack.tags.map((tag) => (
                    <Badge key={tag} variant="outline">
                      <Tag className="mr-1 h-3 w-3" />
                      {tag}
                    </Badge>
                  ))}
                </div>
              )}
            </div>

            {/* 操作按钮 */}
            <div className="flex min-w-[160px] flex-col gap-2">
              <Button size="lg" onClick={startApply}>
                <Download className="mr-2 h-4 w-4" />
                应用模板
              </Button>
              <Button
                variant="outline"
                onClick={handleLike}
                disabled={liking}
                className={liked ? 'border-red-200 text-red-500' : ''}
              >
                <Heart className={`mr-2 h-4 w-4 ${liked ? 'fill-current' : ''}`} />
                {liked ? '已点赞' : '点赞'}
              </Button>
            </div>
          </div>

          <Separator />

          {/* 内容统计 */}
          <div className="grid grid-cols-1 gap-4 sm:grid-cols-3">
            <Card>
              <CardContent className="flex items-center gap-3 py-4">
                <Server className="h-8 w-8 flex-shrink-0 text-blue-500" />
                <div>
                  <p className="text-2xl font-bold">{pack.providers.length}</p>
                  <p className="text-muted-foreground text-sm">API 提供商</p>
                </div>
              </CardContent>
            </Card>
            <Card>
              <CardContent className="flex items-center gap-3 py-4">
                <Layers className="h-8 w-8 flex-shrink-0 text-green-500" />
                <div>
                  <p className="text-2xl font-bold">{pack.models.length}</p>
                  <p className="text-muted-foreground text-sm">模型配置</p>
                </div>
              </CardContent>
            </Card>
            <Card>
              <CardContent className="flex items-center gap-3 py-4">
                <ListChecks className="h-8 w-8 flex-shrink-0 text-purple-500" />
                <div>
                  <p className="text-2xl font-bold">{Object.keys(pack.task_config).length}</p>
                  <p className="text-muted-foreground text-sm">任务配置</p>
                </div>
              </CardContent>
            </Card>
          </div>

          {/* 详细内容 */}
          <Tabs defaultValue="providers" className="space-y-4">
            <TabsList className="grid w-full grid-cols-3 sm:flex sm:w-auto">
              <TabsTrigger value="providers" className="gap-1 sm:gap-2">
                <Server className="h-4 w-4" />
                <span className="hidden sm:inline">提供商</span>
                <span className="sm:hidden">提供商</span>
                <span className="hidden sm:inline">({pack.providers.length})</span>
              </TabsTrigger>
              <TabsTrigger value="models" className="gap-1 sm:gap-2">
                <Layers className="h-4 w-4" />
                <span className="hidden sm:inline">模型</span>
                <span className="sm:hidden">模型</span>
                <span className="hidden sm:inline">({pack.models.length})</span>
              </TabsTrigger>
              <TabsTrigger value="tasks" className="gap-1 sm:gap-2">
                <ListChecks className="h-4 w-4" />
                <span className="hidden sm:inline">任务配置</span>
                <span className="sm:hidden">任务</span>
                <span className="hidden sm:inline">({Object.keys(pack.task_config).length})</span>
              </TabsTrigger>
            </TabsList>

            <TabsContent value="providers">
              <Card>
                <CardHeader>
                  <CardTitle>API 提供商</CardTitle>
                  <CardDescription>不含 API Key</CardDescription>
                </CardHeader>
                <CardContent>
                  <div className="overflow-x-auto">
                    <Table aria-label="API 提供商配置列表">
                      <TableHeader>
                        <TableRow>
                          <TableHead>名称</TableHead>
                          <TableHead>Base URL</TableHead>
                          <TableHead>类型</TableHead>
                        </TableRow>
                      </TableHeader>
                      <TableBody>
                        {pack.providers.map((provider) => (
                          <TableRow key={provider.name}>
                            <TableCell className="font-medium whitespace-nowrap">
                              {provider.name}
                            </TableCell>
                            <TableCell className="text-muted-foreground max-w-[200px] truncate font-mono text-sm">
                              {provider.base_url}
                            </TableCell>
                            <TableCell>
                              <Badge variant="outline">{provider.client_type}</Badge>
                            </TableCell>
                          </TableRow>
                        ))}
                      </TableBody>
                    </Table>
                  </div>
                </CardContent>
              </Card>
            </TabsContent>

            <TabsContent value="models">
              <Card>
                <CardHeader>
                  <CardTitle>模型配置</CardTitle>
                </CardHeader>
                <CardContent>
                  <div className="overflow-x-auto">
                    <Table aria-label="模型配置列表">
                      <TableHeader>
                        <TableRow>
                          <TableHead>模型名称</TableHead>
                          <TableHead>标识符</TableHead>
                          <TableHead>提供商</TableHead>
                          <TableHead className="text-right">价格 (入/出)</TableHead>
                        </TableRow>
                      </TableHeader>
                      <TableBody>
                        {pack.models.map((model) => (
                          <TableRow key={model.name}>
                            <TableCell className="font-medium whitespace-nowrap">
                              {model.name}
                            </TableCell>
                            <TableCell className="text-muted-foreground max-w-[150px] truncate font-mono text-sm">
                              {model.model_identifier}
                            </TableCell>
                            <TableCell className="whitespace-nowrap">
                              {model.api_provider}
                            </TableCell>
                            <TableCell className="text-muted-foreground text-right whitespace-nowrap">
                              ¥{model.price_in} / ¥{model.price_out}
                            </TableCell>
                          </TableRow>
                        ))}
                      </TableBody>
                    </Table>
                  </div>
                </CardContent>
              </Card>
            </TabsContent>

            <TabsContent value="tasks">
              <Card>
                <CardHeader>
                  <CardTitle>任务配置</CardTitle>
                </CardHeader>
                <CardContent>
                  <Accordion type="multiple" className="w-full">
                    {Object.entries(pack.task_config).map(([taskKey, config]) => (
                      <AccordionItem key={taskKey} value={taskKey}>
                        <AccordionTrigger>
                          <div className="flex items-center gap-2">
                            <Settings className="h-4 w-4" />
                            {TASK_TYPE_NAMES[taskKey] || taskKey}
                            <Badge variant="secondary" className="ml-2">
                              {config.model_list.length} 个模型
                            </Badge>
                          </div>
                        </AccordionTrigger>
                        <AccordionContent>
                          <div className="space-y-2 pl-6">
                            <div className="text-muted-foreground text-sm">分配的模型：</div>
                            <div className="flex flex-wrap gap-2">
                              {config.model_list.map((model: string) => (
                                <Badge key={model} variant="outline">
                                  {model}
                                </Badge>
                              ))}
                            </div>
                            {config.temperature !== undefined && (
                              <div className="text-sm">
                                Temperature: <span className="font-mono">{config.temperature}</span>
                              </div>
                            )}
                            {config.max_tokens !== undefined && (
                              <div className="text-sm">
                                Max Tokens: <span className="font-mono">{config.max_tokens}</span>
                              </div>
                            )}
                          </div>
                        </AccordionContent>
                      </AccordionItem>
                    ))}
                  </Accordion>
                </CardContent>
              </Card>
            </TabsContent>
          </Tabs>

          {/* 应用向导对话框 */}
          <ApplyDialog
            open={showApplyDialog}
            onOpenChange={closeApplyDialog}
            pack={pack}
            step={applyStep}
            setStep={setApplyStep}
            conflicts={preview?.conflicts ?? null}
            detectingConflicts={detectingConflicts}
            applying={applying}
            options={applyOptions}
            setOptions={setApplyOptions}
            _providerMapping={providerMapping}
            _setProviderMapping={setProviderMapping}
            newProviderApiKeys={newProviderApiKeys}
            setNewProviderApiKeys={setNewProviderApiKeys}
            onApply={executeApply}
          />
        </div>
      </ScrollArea>
    </div>
  )
}

// 应用向导对话框
function ApplyDialog({
  open,
  onOpenChange,
  pack,
  step,
  setStep,
  conflicts,
  detectingConflicts,
  applying,
  options,
  setOptions,
  _providerMapping,
  _setProviderMapping,
  newProviderApiKeys,
  setNewProviderApiKeys,
  onApply,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
  pack: ModelPack
  step: number
  setStep: (step: number) => void
  conflicts: ApplyPackConflicts | null
  detectingConflicts: boolean
  applying: boolean
  options: ApplyPackOptions
  setOptions: (options: ApplyPackOptions) => void
  _providerMapping: Record<string, string>
  _setProviderMapping: (mapping: Record<string, string>) => void
  newProviderApiKeys: Record<string, string>
  setNewProviderApiKeys: (keys: Record<string, string>) => void
  onApply: () => void
}) {
  const totalSteps = 3
  const providerSelected = (name: string) =>
    options.apply_providers &&
    (!options.selected_providers || options.selected_providers.includes(name))
  const reused =
    conflicts?.existing_providers.filter(({ pack_provider }) =>
      providerSelected(pack_provider.name)
    ) ?? []
  const writing =
    conflicts?.providers_to_write.filter(({ provider }) => providerSelected(provider.name)) ?? []
  const addedProviders = writing.filter((p) => p.previous_url === undefined)
  const replacedProviders = writing.filter((p) => p.previous_url !== undefined)
  const models = options.apply_models
    ? pack.models.filter(
        (m) => !options.selected_models || options.selected_models.includes(m.name)
      )
    : []
  const replacedModels = new Set(conflicts?.conflicting_models)
  const overwrites = models.filter((m) => replacedModels.has(m.name))

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-2xl" confirmOnEnter>
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            <Package className="h-5 w-5" />
            应用配置模板
          </DialogTitle>
          <DialogDescription>
            步骤 {step} / {totalSteps}：{step === 1 && '选择要应用的内容'}
            {step === 2 && '配置提供商映射'}
            {step === 3 && '确认并应用'}
          </DialogDescription>
        </DialogHeader>

        <DialogBody>
          {detectingConflicts ? (
            <div className="py-8 text-center">
              <Loader2 className="text-primary mx-auto h-8 w-8 animate-spin" />
              <p className="text-muted-foreground mt-4">正在检测配置冲突...</p>
            </div>
          ) : (
            <>
              {/* 步骤 1: 选择内容 */}
              {step === 1 && (
                <div className="space-y-4">
                  <div className="space-y-3">
                    <div className="flex items-center space-x-2">
                      <Checkbox
                        id="apply_providers"
                        checked={options.apply_providers}
                        onCheckedChange={(checked) =>
                          setOptions({ ...options, apply_providers: checked as boolean })
                        }
                      />
                      <Label htmlFor="apply_providers" className="flex items-center gap-2">
                        <Server className="h-4 w-4" />
                        应用提供商配置 ({pack.providers.length} 个)
                      </Label>
                    </div>

                    <div className="flex items-center space-x-2">
                      <Checkbox
                        id="apply_models"
                        checked={options.apply_models}
                        onCheckedChange={(checked) =>
                          setOptions({ ...options, apply_models: checked as boolean })
                        }
                      />
                      <Label htmlFor="apply_models" className="flex items-center gap-2">
                        <Layers className="h-4 w-4" />
                        应用模型配置 ({pack.models.length} 个)
                      </Label>
                    </div>

                    <div className="flex items-center space-x-2">
                      <Checkbox
                        id="apply_task_config"
                        checked={options.apply_task_config}
                        onCheckedChange={(checked) =>
                          setOptions({ ...options, apply_task_config: checked as boolean })
                        }
                      />
                      <Label htmlFor="apply_task_config" className="flex items-center gap-2">
                        <ListChecks className="h-4 w-4" />
                        应用任务配置 ({Object.keys(pack.task_config).length} 个)
                      </Label>
                    </div>
                  </div>

                  {options.apply_task_config && (
                    <div className="border-muted space-y-2 border-l-2 pl-6">
                      <Label className="text-sm font-medium">任务配置应用模式</Label>
                      <RadioGroup
                        value={options.task_mode}
                        onValueChange={(value) =>
                          setOptions({ ...options, task_mode: value as 'replace' | 'append' })
                        }
                      >
                        <div className="flex items-center space-x-2">
                          <RadioGroupItem value="append" id="mode_append" />
                          <Label htmlFor="mode_append" className="font-normal">
                            追加模式 - 将模板中的模型添加到现有配置
                          </Label>
                        </div>
                        <div className="flex items-center space-x-2">
                          <RadioGroupItem value="replace" id="mode_replace" />
                          <Label htmlFor="mode_replace" className="font-normal">
                            替换模式 - 用模板配置完全替换现有配置
                          </Label>
                        </div>
                      </RadioGroup>
                    </div>
                  )}
                </div>
              )}

              {/* 步骤 2: 提供商映射 */}
              {step === 2 && conflicts && (
                <div className="space-y-4">
                  {/* 已存在的提供商 */}
                  {reused.length > 0 && (
                    <div className="space-y-3">
                      <Alert>
                        <Info className="h-4 w-4" />
                        <AlertTitle>发现已有的提供商</AlertTitle>
                        <AlertDescription>
                          以下提供商的 URL 与您本地配置中的提供商匹配，将自动使用本地提供商：
                        </AlertDescription>
                      </Alert>

                      <div className="space-y-2">
                        {reused.map(({ pack_provider, local_providers }) => (
                          <div
                            key={pack_provider.name}
                            className="bg-muted flex items-center gap-2 rounded-lg p-3"
                          >
                            <Check className="h-4 w-4 flex-shrink-0 text-green-500" />
                            <span className="flex-shrink-0 font-medium">{pack_provider.name}</span>
                            <ChevronRight className="text-muted-foreground h-4 w-4 flex-shrink-0" />

                            {local_providers.length === 1 ? (
                              <>
                                <span className="text-muted-foreground">
                                  {local_providers[0].name}
                                </span>
                                <Badge variant="outline" className="ml-auto">
                                  URL 匹配
                                </Badge>
                              </>
                            ) : (
                              <>
                                <Select
                                  value={
                                    _providerMapping[pack_provider.name] || local_providers[0].name
                                  }
                                  onValueChange={(value) =>
                                    _setProviderMapping({
                                      ..._providerMapping,
                                      [pack_provider.name]: value,
                                    })
                                  }
                                >
                                  <SelectTrigger className="w-[200px]">
                                    <SelectValue />
                                  </SelectTrigger>
                                  <SelectContent>
                                    {local_providers.map((p) => (
                                      <SelectItem key={p.name} value={p.name}>
                                        {p.name}
                                      </SelectItem>
                                    ))}
                                  </SelectContent>
                                </Select>
                                <Badge variant="outline" className="ml-auto">
                                  {local_providers.length} 个匹配
                                </Badge>
                              </>
                            )}
                          </div>
                        ))}
                      </div>
                    </div>
                  )}

                  {/* 新增或覆盖的提供商 */}
                  {writing.length > 0 && (
                    <div className="space-y-3">
                      <Alert>
                        <Info className="h-4 w-4" />
                        <AlertTitle>提供商 API Key</AlertTitle>
                        <AlertDescription>
                          请为以下提供商填写 API Key。无鉴权服务可留空。
                        </AlertDescription>
                      </Alert>

                      <div className="space-y-4">
                        {writing.map(({ provider, previous_url }) => (
                          <div key={provider.name} className="space-y-2">
                            <div className="flex flex-wrap items-center gap-2">
                              <Key className="h-4 w-4 text-amber-500" />
                              <span className="font-medium">{provider.name}</span>
                              {previous_url === undefined ? (
                                <Badge variant="outline">新增</Badge>
                              ) : (
                                <Badge variant="destructive">覆盖同名提供商</Badge>
                              )}
                              <span className="text-muted-foreground text-xs break-all">
                                {previous_url !== undefined && <>{previous_url} → </>}
                                {provider.base_url}
                              </span>
                            </div>
                            <Input
                              type="password"
                              placeholder={`输入 ${provider.name} 的 API Key`}
                              value={newProviderApiKeys[provider.name] || ''}
                              onChange={(e) =>
                                setNewProviderApiKeys({
                                  ...newProviderApiKeys,
                                  [provider.name]: e.target.value,
                                })
                              }
                            />
                          </div>
                        ))}
                      </div>
                    </div>
                  )}

                  {reused.length === 0 && writing.length === 0 && (
                    <Alert>
                      <Check className="h-4 w-4" />
                      <AlertTitle>无需配置</AlertTitle>
                      <AlertDescription>
                        模板中没有提供商配置，或您选择不应用提供商。
                      </AlertDescription>
                    </Alert>
                  )}
                </div>
              )}

              {/* 步骤 3: 确认 */}
              {step === 3 && (
                <div className="space-y-4">
                  <div className="space-y-2">
                    {reused.length > 0 && (
                      <div className="flex items-center gap-2 text-sm">
                        <Server className="h-4 w-4" />
                        <span>
                          复用提供商{' '}
                          {reused
                            .map(({ pack_provider }) => _providerMapping[pack_provider.name])
                            .join('、')}
                        </span>
                      </div>
                    )}
                    {addedProviders.length > 0 && (
                      <div className="flex items-center gap-2 text-sm">
                        <Server className="h-4 w-4" />
                        <span>
                          新增提供商{' '}
                          {addedProviders.map(({ provider }) => provider.name).join('、')}
                        </span>
                      </div>
                    )}
                    {models.length > overwrites.length && (
                      <div className="flex items-center gap-2 text-sm">
                        <Layers className="h-4 w-4" />
                        <span>新增 {models.length - overwrites.length} 个模型配置</span>
                      </div>
                    )}
                    {options.apply_task_config && (
                      <div className="flex items-center gap-2 text-sm">
                        <Check className="h-4 w-4 text-green-500" />
                        <ListChecks className="h-4 w-4" />
                        <span>
                          {options.task_mode === 'append' ? '追加' : '替换'}{' '}
                          {Object.keys(pack.task_config).length} 个任务配置
                        </span>
                      </div>
                    )}
                  </div>

                  {(replacedProviders.length > 0 || overwrites.length > 0) && (
                    <Alert variant="destructive">
                      <AlertTriangle className="h-4 w-4" />
                      <AlertTitle>将覆盖同名配置</AlertTitle>
                      <AlertDescription className="break-words">
                        {replacedProviders.length > 0 && (
                          <p>
                            覆盖提供商{' '}
                            {replacedProviders.map(({ provider }) => provider.name).join('、')}{' '}
                            的配置和 API Key。
                          </p>
                        )}
                        {overwrites.length > 0 && (
                          <p>覆盖模型 {overwrites.map((m) => m.name).join('、')} 的配置。</p>
                        )}
                      </AlertDescription>
                    </Alert>
                  )}
                </div>
              )}
            </>
          )}
        </DialogBody>

        <DialogFooter className="flex justify-between">
          <div>
            {step > 1 && !detectingConflicts && (
              <Button variant="outline" onClick={() => setStep(step - 1)} disabled={applying}>
                上一步
              </Button>
            )}
          </div>
          <div className="flex gap-2">
            <Button variant="outline" onClick={() => onOpenChange(false)} disabled={applying}>
              取消
            </Button>
            {step < totalSteps ? (
              <Button
                data-dialog-action="confirm"
                onClick={() => setStep(step + 1)}
                disabled={detectingConflicts}
              >
                下一步
              </Button>
            ) : (
              <Button data-dialog-action="confirm" onClick={onApply} disabled={applying}>
                {applying && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}
                应用模板
              </Button>
            )}
          </div>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

// 加载骨架
function PackDetailSkeleton() {
  return (
    <div className="flex h-[calc(100vh-4rem)] flex-col p-4 sm:p-6">
      <ScrollArea className="flex-1">
        <div className="space-y-4 sm:space-y-6">
          {/* 返回按钮 */}
          <Skeleton className="h-9 w-24" />

          {/* 头部信息 */}
          <div className="flex flex-col gap-6 md:flex-row">
            <div className="flex-1 space-y-4">
              <div className="flex items-start gap-3">
                <Skeleton className="h-10 w-10" />
                <div className="flex-1 space-y-2">
                  <Skeleton className="h-8 w-2/3" />
                  <Skeleton className="h-4 w-full" />
                </div>
              </div>

              {/* 元信息 */}
              <div className="flex flex-wrap gap-4">
                <Skeleton className="h-4 w-24" />
                <Skeleton className="h-4 w-32" />
                <Skeleton className="h-4 w-28" />
                <Skeleton className="h-4 w-20" />
              </div>

              {/* 标签 */}
              <div className="flex flex-wrap gap-2">
                <Skeleton className="h-6 w-20" />
                <Skeleton className="h-6 w-24" />
                <Skeleton className="h-6 w-16" />
              </div>
            </div>

            {/* 操作按钮 */}
            <div className="flex min-w-[160px] flex-col gap-2">
              <Skeleton className="h-10 w-full" />
              <Skeleton className="h-10 w-full" />
            </div>
          </div>

          <Skeleton className="h-px w-full" />

          {/* 内容统计卡片 */}
          <div className="grid grid-cols-1 gap-4 sm:grid-cols-3">
            <Skeleton className="h-24" />
            <Skeleton className="h-24" />
            <Skeleton className="h-24" />
          </div>

          {/* Tabs */}
          <div className="space-y-4">
            <div className="flex gap-2">
              <Skeleton className="h-10 w-32" />
              <Skeleton className="h-10 w-32" />
              <Skeleton className="h-10 w-32" />
            </div>
            <Skeleton className="h-96 w-full" />
          </div>
        </div>
      </ScrollArea>
    </div>
  )
}
