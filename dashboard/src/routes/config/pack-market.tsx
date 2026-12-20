import { DataPagination } from '@/components/ui/data-pagination'
/**
 * Pack 市场页面
 *
 * 浏览、搜索、应用模型配置 Pack
 */

import { useState, useEffect, useMemo } from 'react'
import { useNavigate } from '@tanstack/react-router'
import {
  Package,
  Search,
  Download,
  Heart,
  Clock,
  Tag,
  ChevronDown,
  ArrowUpDown,
  RefreshCw,
  User,
  Layers,
  Server,
  ListChecks,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import {
  Card,
  CardContent,
  CardDescription,
  CardFooter,
  CardHeader,
  CardTitle,
} from '@/components/ui/card'
import { Badge } from '@/components/ui/badge'
import { ScrollArea } from '@/components/ui/scroll-area'
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu'
import { Skeleton } from '@/components/ui/skeleton'
import { useDataList } from '@/hooks/useDataList'
import { toast } from '@/hooks/use-toast'
import {
  listPacks,
  togglePackLike,
  checkPackLike,
  getPackUserId,
  type PackListItem,
  type ListPacksResponse,
} from '@/lib/pack-api'

// 排序选项
const SORT_OPTIONS = [
  { value: 'created_at', label: '最新发布', icon: Clock },
  { value: 'downloads', label: '下载最多', icon: Download },
  { value: 'likes', label: '最受欢迎', icon: Heart },
] as const

const LIKE_CHECK_CONCURRENCY = 4

type SortBy = (typeof SORT_OPTIONS)[number]['value']

export default function PackMarketPage() {
  const navigate = useNavigate()
  const [likedPacks, setLikedPacks] = useState<Set<string>>(new Set())
  const [likingPacks, setLikingPacks] = useState<Set<string>>(new Set())

  const userId = getPackUserId()

  // Pack 列表：分页/搜索/排序统一由 useDataList 承载（固定每页 12，无多选）
  const list = useDataList<PackListItem, { sortBy: SortBy }, string>({
    domain: 'pack-market',
    getId: (pack) => pack.id,
    initialFilters: { sortBy: 'downloads' },
    initialPageSize: 12,
    searchDebounceMs: 300,
    queryFn: async ({ page, pageSize, search, filters }) => {
      const response: ListPacksResponse = await listPacks({
        status: 'approved',
        page,
        page_size: pageSize,
        search: search || undefined,
        sort_by: filters.sortBy,
        sort_order: 'desc',
      })
      return { items: response.packs, total: response.total }
    },
  })
  const packs = list.items
  const total = list.total
  const loading = list.isPending

  // 点赞状态：随当前页 Pack 旁路加载，受限并发并在切页/卸载时中止
  const packIdsKey = packs.map((pack) => pack.id).join('\0')
  const packIds = useMemo(() => (packIdsKey ? packIdsKey.split('\0') : []), [packIdsKey])
  useEffect(() => {
    if (packIds.length === 0) return

    let cancelled = false
    async function loadLikes() {
      const likedSet = new Set<string>()
      for (let i = 0; i < packIds.length && !cancelled; i += LIKE_CHECK_CONCURRENCY) {
        const batch = packIds.slice(i, i + LIKE_CHECK_CONCURRENCY)
        const results = await Promise.allSettled(
          batch.map(async (id) => ({ id, liked: await checkPackLike(id, userId) }))
        )
        if (cancelled) return
        for (const result of results) {
          if (result.status === 'fulfilled' && result.value.liked) {
            likedSet.add(result.value.id)
          } else if (result.status === 'rejected') {
            console.error('检查 Pack 点赞状态失败:', result.reason)
          }
        }
      }
      if (!cancelled) {
        setLikedPacks(likedSet)
      }
    }
    void loadLikes()
    return () => {
      cancelled = true
    }
  }, [packIds, userId])

  // 点赞
  const handleLike = async (packId: string) => {
    if (likingPacks.has(packId)) return

    setLikingPacks((prev) => new Set(prev).add(packId))
    try {
      const result = await togglePackLike(packId, userId)

      // 更新点赞状态
      setLikedPacks((prev) => {
        const newSet = new Set(prev)
        if (result.liked) {
          newSet.add(packId)
        } else {
          newSet.delete(packId)
        }
        return newSet
      })

      // 刷新点赞数（从服务端同步）
      list.invalidate()
    } catch (error) {
      console.error('点赞失败:', error)
      toast({ title: '点赞失败', variant: 'destructive' })
    } finally {
      setLikingPacks((prev) => {
        const newSet = new Set(prev)
        newSet.delete(packId)
        return newSet
      })
    }
  }

  // 查看详情
  const handleViewPack = (packId: string) => {
    navigate({ to: '/config/pack-market/$packId', params: { packId } })
  }

  // 获取当前排序选项
  const currentSort = SORT_OPTIONS.find((o) => o.value === list.filters.sortBy) || SORT_OPTIONS[0]

  return (
    <div className="flex h-[calc(100vh-4rem)] flex-col p-4 sm:p-6">
      {/* 页面标题 */}
      <div className="mb-4 sm:mb-6">
        <div className="flex flex-col justify-between gap-4 sm:flex-row sm:items-center">
          <div>
            <h1 className="flex items-center gap-2 text-2xl font-bold sm:text-3xl">
              <Package className="h-8 w-8" strokeWidth={2} />
              配置模板市场
            </h1>
            <p className="text-muted-foreground mt-1 text-sm sm:text-base">
              浏览和应用社区分享的模型配置模板，快速配置你的 MaiBot
            </p>
          </div>
          <Button
            variant="outline"
            onClick={() => list.refetch()}
            disabled={list.isFetching}
            className="gap-2"
          >
            <RefreshCw className={`h-4 w-4 ${list.isFetching ? 'animate-spin' : ''}`} />
            刷新
          </Button>
        </div>
      </div>

      <ScrollArea className="flex-1">
        <div className="space-y-4">
          {/* 搜索和筛选 */}
          <div className="flex flex-wrap gap-4">
            <form onSubmit={(e) => e.preventDefault()} className="max-w-md min-w-[200px] flex-1">
              <div className="relative">
                <Search className="text-muted-foreground absolute top-1/2 left-3 h-4 w-4 -translate-y-1/2" />
                <Input
                  placeholder="搜索模板名称、描述..."
                  value={list.searchInput}
                  onChange={(e) => list.setSearchInput(e.target.value)}
                  className="pl-10"
                />
              </div>
            </form>

            <DropdownMenu>
              <DropdownMenuTrigger asChild>
                <Button variant="outline" className="group gap-1.5">
                  <ArrowUpDown className="text-muted-foreground/75 size-3.5 shrink-0" />
                  <span>{currentSort.label}</span>
                  <ChevronDown
                    strokeWidth={1.75}
                    className="text-muted-foreground/75 size-3.5 shrink-0 transition-transform duration-150 group-data-[state=open]:rotate-180"
                    aria-hidden="true"
                  />
                </Button>
              </DropdownMenuTrigger>
              <DropdownMenuContent align="end">
                {SORT_OPTIONS.map((option) => (
                  <DropdownMenuItem
                    key={option.value}
                    onClick={() => list.setFilter('sortBy', option.value)}
                  >
                    <option.icon className="mr-2 h-4 w-4" />
                    {option.label}
                  </DropdownMenuItem>
                ))}
              </DropdownMenuContent>
            </DropdownMenu>
          </div>

          {/* 统计信息 */}
          <div className="text-muted-foreground text-sm">
            共找到 <span className="text-foreground font-medium">{total}</span> 个模板
          </div>

          {/* Pack 列表 */}
          {loading ? (
            <div className="grid grid-cols-1 gap-4 md:grid-cols-2 lg:grid-cols-3">
              {Array.from({ length: 6 }).map((_, i) => (
                <Card key={i}>
                  <CardHeader>
                    <Skeleton className="h-6 w-3/4" />
                    <Skeleton className="mt-2 h-4 w-full" />
                  </CardHeader>
                  <CardContent>
                    <Skeleton className="h-20 w-full" />
                  </CardContent>
                  <CardFooter>
                    <Skeleton className="h-9 w-full" />
                  </CardFooter>
                </Card>
              ))}
            </div>
          ) : list.isError ? (
            <Card className="py-12">
              <CardContent className="text-muted-foreground space-y-3 text-center">
                <Package className="mx-auto h-12 w-12 opacity-50" />
                <p className="text-destructive">{list.error?.message ?? '加载 Pack 列表失败'}</p>
                <Button variant="outline" size="sm" onClick={() => list.refetch()}>
                  重试
                </Button>
              </CardContent>
            </Card>
          ) : packs.length === 0 ? (
            <Card className="py-12">
              <CardContent className="text-muted-foreground text-center">
                <Package className="mx-auto mb-4 h-12 w-12 opacity-50" />
                <p className="text-lg font-medium">暂无模板</p>
                <p className="mt-1">当前还没有可用的配置模板</p>
              </CardContent>
            </Card>
          ) : (
            <div className="grid grid-cols-1 gap-4 md:grid-cols-2 lg:grid-cols-3">
              {packs.map((pack) => (
                <PackCard
                  key={pack.id}
                  pack={pack}
                  liked={likedPacks.has(pack.id)}
                  liking={likingPacks.has(pack.id)}
                  onLike={() => handleLike(pack.id)}
                  onView={() => handleViewPack(pack.id)}
                />
              ))}
            </div>
          )}

          {/* 与数据浏览页共用分页边界和交互。 */}
          {list.totalPages > 1 && (
            <DataPagination
              total={list.total}
              page={list.page}
              pageSize={list.pageSize}
              onPageChange={list.goToPage}
              disabled={list.isFetching}
            />
          )}
        </div>
      </ScrollArea>
    </div>
  )
}

// Pack 卡片组件
function PackCard({
  pack,
  liked,
  liking,
  onLike,
  onView,
}: {
  pack: PackListItem
  liked: boolean
  liking: boolean
  onLike: () => void
  onView: () => void
}) {
  const formatDate = (dateStr: string) => {
    const date = new Date(dateStr)
    return date.toLocaleDateString('zh-CN', {
      year: 'numeric',
      month: 'short',
      day: 'numeric',
    })
  }

  return (
    <Card className="flex flex-col transition-shadow hover:shadow-md">
      <CardHeader className="pb-3">
        <div className="flex items-start justify-between">
          <CardTitle className="line-clamp-1 text-lg">{pack.name}</CardTitle>
          <Badge variant="secondary" className="text-xs">
            v{pack.version}
          </Badge>
        </div>
        <CardDescription className="line-clamp-2 min-h-[40px]">{pack.description}</CardDescription>
      </CardHeader>

      <CardContent className="flex-1 space-y-3">
        {/* 作者和日期 */}
        <div className="text-muted-foreground flex items-center justify-between text-sm">
          <span className="flex items-center gap-1">
            <User className="h-3.5 w-3.5" />
            {pack.author}
          </span>
          <span className="flex items-center gap-1">
            <Clock className="h-3.5 w-3.5" />
            {formatDate(pack.created_at)}
          </span>
        </div>

        {/* 内容统计 */}
        <div className="flex gap-4 text-sm">
          <span className="text-muted-foreground flex items-center gap-1" title="提供商数量">
            <Server className="h-3.5 w-3.5" />
            {pack.provider_count}
          </span>
          <span className="text-muted-foreground flex items-center gap-1" title="模型数量">
            <Layers className="h-3.5 w-3.5" />
            {pack.model_count}
          </span>
          <span className="text-muted-foreground flex items-center gap-1" title="任务配置数">
            <ListChecks className="h-3.5 w-3.5" />
            {pack.task_count}
          </span>
        </div>

        {/* 标签 */}
        {pack.tags && pack.tags.length > 0 && (
          <div className="flex flex-wrap gap-1">
            {pack.tags.slice(0, 3).map((tag) => (
              <Badge key={tag} variant="outline" className="text-xs">
                <Tag className="mr-1 h-2.5 w-2.5" />
                {tag}
              </Badge>
            ))}
            {pack.tags.length > 3 && (
              <Badge variant="outline" className="text-xs">
                +{pack.tags.length - 3}
              </Badge>
            )}
          </div>
        )}
      </CardContent>

      <CardFooter className="border-t pt-3">
        <div className="flex w-full items-center justify-between">
          {/* 统计 */}
          <div className="text-muted-foreground flex items-center gap-3 text-sm">
            <span className="flex items-center gap-1">
              <Download className="h-4 w-4" />
              {pack.downloads}
            </span>
            <button
              onClick={(e) => {
                e.stopPropagation()
                onLike()
              }}
              disabled={liking}
              className={`flex items-center gap-1 transition-colors ${
                liked ? 'text-red-500' : 'hover:text-red-500'
              } ${liking ? 'opacity-50' : ''}`}
            >
              <Heart className={`h-4 w-4 ${liked ? 'fill-current' : ''}`} />
              {pack.likes}
            </button>
          </div>

          {/* 查看按钮 */}
          <Button size="sm" onClick={onView}>
            查看详情
          </Button>
        </div>
      </CardFooter>
    </Card>
  )
}
