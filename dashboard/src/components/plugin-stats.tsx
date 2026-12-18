import { DataPanel } from '@/components/ui/surface'
import { Download, Star, ThumbsDown, ThumbsUp } from 'lucide-react'
import { useEffect, useState } from 'react'

import { PluginFeedback } from '@/components/plugin-feedback'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Textarea } from '@/components/ui/textarea'
import { useToast } from '@/hooks/use-toast'
import {
  dislikePlugin,
  getPluginReviewIdentity,
  getPluginStats,
  getPluginUserState,
  likePlugin,
  ratePlugin,
  type PluginStatsData,
  type VoteStatsResponse,
} from '@/lib/plugin-stats'

interface PluginStatsProps {
  pluginId: string
  compact?: boolean
  ratingOnly?: boolean
  pluginName?: string
  onRatingDialogClose?: () => void
  onRated?: () => void
}

type RecentRating = NonNullable<PluginStatsData['recent_ratings']>[number]

/** 单条最近评价：有评分显示星级，有评论内容时展示评论正文。 */
function RecentRatingItem({ item }: { item: RecentRating }) {
  const displayName = item.anonymous || !item.username ? '匿名用户' : item.username

  return (
    <div data-plugin-rating-item="true" className="bg-muted/50 rounded-lg border p-3">
      <div
        className={`flex flex-wrap items-center justify-between gap-2${item.comment ? 'mb-2' : ''}`}
      >
        <div className="grid grid-cols-[5em_auto] items-center gap-2 text-sm">
          <span className="min-w-0 truncate font-medium" title={displayName}>
            {displayName}
          </span>
          {item.rating != null && (
            <div className="flex items-center gap-1">
              {[1, 2, 3, 4, 5].map((star) => (
                <Star
                  key={star}
                  className={`h-3 w-3 ${
                    star <= Number(item.rating)
                      ? 'fill-yellow-400 text-yellow-400'
                      : 'text-muted-foreground'
                  }`}
                />
              ))}
            </div>
          )}
        </div>
        <span className="text-muted-foreground ml-auto shrink-0 text-xs whitespace-nowrap">
          {new Date(item.created_at).toLocaleDateString()}
        </span>
      </div>
      {item.comment && (
        <p className="text-muted-foreground text-sm break-words whitespace-pre-wrap">
          {item.comment}
        </p>
      )}
    </div>
  )
}

export function PluginStats(props: PluginStatsProps) {
  return <PluginStatsContent key={props.pluginId} {...props} />
}

function PluginStatsContent({
  pluginId,
  compact = false,
  ratingOnly = false,
  pluginName,
  onRatingDialogClose,
  onRated,
}: PluginStatsProps) {
  const [stats, setStats] = useState<PluginStatsData | null>(null)
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState('')
  const [userRating, setUserRating] = useState(0)
  const [savedUserRating, setSavedUserRating] = useState(0)
  const [userComment, setUserComment] = useState('')
  const [savedUserComment, setSavedUserComment] = useState('')
  const [username, setUsername] = useState('')
  const [savedUsername, setSavedUsername] = useState('')
  const [anonymous, setAnonymous] = useState(false)
  const [savedAnonymous, setSavedAnonymous] = useState(false)
  const [identityReady, setIdentityReady] = useState(false)
  const [identityError, setIdentityError] = useState('')
  const [identityFetchActive, setIdentityFetchActive] = useState(false)
  const [liked, setLiked] = useState(false)
  const [disliked, setDisliked] = useState(false)
  const [actionLoading, setActionLoading] = useState<'like' | 'dislike' | 'rating' | null>(null)
  const [isRatingDialogOpen, setIsRatingDialogOpen] = useState(ratingOnly)
  const { toast } = useToast()

  useEffect(() => {
    let cancelled = false

    void Promise.all([getPluginStats(pluginId), getPluginUserState(pluginId)])
      .then(([statsData, userState]) => {
        if (cancelled) {
          return
        }

        setStats(statsData)
        if (userState) {
          setLiked(userState.liked)
          setDisliked(userState.disliked)
          setUserRating(userState.rating ?? 0)
          setSavedUserRating(userState.rating ?? 0)
          setUserComment(userState.comment)
          setSavedUserComment(userState.comment)
          setAnonymous(userState.anonymous === true)
          setSavedAnonymous(userState.anonymous === true)
          if (userState.username) {
            setUsername(userState.username)
            setSavedUsername(userState.username)
            setIdentityReady(true)
          }
        }
      })
      .catch((error: unknown) => {
        console.error('加载插件统计失败:', error)
        if (!cancelled) {
          setLoadError(error instanceof Error ? error.message : '加载插件评价失败')
        }
      })
      .finally(() => {
        if (!cancelled) {
          setLoading(false)
        }
      })

    return () => {
      cancelled = true
    }
  }, [pluginId])

  const shouldLoadIdentity = isRatingDialogOpen && !loading && !identityReady
  if (identityFetchActive !== shouldLoadIdentity) {
    setIdentityFetchActive(shouldLoadIdentity)
    if (shouldLoadIdentity) setIdentityError('')
  }

  useEffect(() => {
    if (!isRatingDialogOpen || loading || identityReady) return
    let cancelled = false
    void getPluginReviewIdentity()
      .then((identity) => {
        if (cancelled) return
        setUsername(identity.username)
        setSavedUsername(identity.username)
        setIdentityReady(true)
      })
      .catch((error: unknown) => {
        if (!cancelled) {
          setIdentityError(error instanceof Error ? error.message : '获取默认评论用户名失败')
        }
      })
    return () => {
      cancelled = true
    }
  }, [isRatingDialogOpen, loading, identityReady])

  const handleRatingDialogOpenChange = (open: boolean) => {
    setIsRatingDialogOpen(open)
    if (!open) {
      onRatingDialogClose?.()
    }
  }

  const identityChanged = anonymous !== savedAnonymous || (!anonymous && username !== savedUsername)
  const canSubmitReview =
    userRating > 0 ||
    userComment !== savedUserComment ||
    (identityChanged && savedUserComment.trim().length > 0)
  const canSubmitIdentity = anonymous || (identityReady && username.trim().length > 0)

  const updateVoteStats = (result: VoteStatsResponse) => {
    setLiked(result.liked === true)
    setDisliked(result.disliked === true)
    setStats((currentStats) =>
      currentStats
        ? {
            ...currentStats,
            likes: Number(result.likes ?? currentStats.likes),
            dislikes: Number(result.dislikes ?? currentStats.dislikes),
          }
        : currentStats
    )
  }

  const handleLike = async () => {
    setActionLoading('like')
    const result = await likePlugin(pluginId)
    setActionLoading(null)

    if (result.success) {
      updateVoteStats(result)
      toast({
        title: result.liked ? '已点赞' : '已取消点赞',
        description: result.liked ? '感谢你的支持' : '已更新你的反馈状态',
      })
      return
    }

    toast({
      title: '点赞失败',
      description: result.error || '未知错误',
      variant: 'destructive',
    })
  }

  const handleDislike = async () => {
    setActionLoading('dislike')
    const result = await dislikePlugin(pluginId)
    setActionLoading(null)

    if (result.success) {
      updateVoteStats(result)
      toast({
        title: result.disliked ? '已点踩' : '已取消点踩',
        description: '已更新你的反馈状态',
      })
      return
    }

    toast({
      title: '操作失败',
      description: result.error || '未知错误',
      variant: 'destructive',
    })
  }

  const handleSubmitRating = async () => {
    if (loading || !stats || loadError) return
    const commentChanged = userComment !== savedUserComment
    if (!canSubmitReview) {
      toast({
        title: '请填写评分或评论',
        description: '可以只评分，也可以只写评论',
        variant: 'destructive',
      })
      return
    }
    if (!canSubmitIdentity) return

    const ratingToSubmit =
      userRating > 0 && (userRating !== savedUserRating || !commentChanged) ? userRating : undefined
    // 修改署名时同时提交现有评论，支持只有评论而没有星级的评价。
    const commentToSubmit =
      commentChanged || (identityChanged && savedUserComment) ? userComment : undefined

    setActionLoading('rating')
    const result = await ratePlugin(pluginId, ratingToSubmit, commentToSubmit, undefined, {
      username,
      anonymous,
    })
    setActionLoading(null)

    if (result.success) {
      const nextUserRating =
        result.user_rating === null ? 0 : Number(result.user_rating ?? userRating)
      const nextUserComment =
        typeof result.user_comment === 'string'
          ? result.user_comment
          : typeof result.comment === 'string'
            ? result.comment
            : commentToSubmit !== undefined
              ? commentToSubmit
              : userComment

      setUserRating(nextUserRating)
      setSavedUserRating(nextUserRating)
      setUserComment(nextUserComment)
      setSavedUserComment(nextUserComment)
      setUsername(username.trim())
      setSavedUsername(username.trim())
      setSavedAnonymous(anonymous)
      setStats((currentStats) =>
        currentStats
          ? {
              ...currentStats,
              rating: Number(result.rating ?? currentStats.rating),
              rating_count: Number(result.rating_count ?? currentStats.rating_count),
              comment_count: Number(result.comment_count ?? currentStats.comment_count),
            }
          : currentStats
      )
      onRated?.()
      handleRatingDialogOpenChange(false)
      toast({ title: '评价已更新', description: '你的评分或评论已保存' })
      if (ratingOnly) return
      const refreshedStats = await getPluginStats(pluginId)
      if (refreshedStats) {
        setStats((current) =>
          current ? { ...current, recent_ratings: refreshedStats.recent_ratings } : refreshedStats
        )
      }
      return
    }

    toast({
      title: '评价失败',
      description: result.error || '未知错误',
      variant: 'destructive',
    })
  }

  const ratingDialog = (
    <Dialog open={isRatingDialogOpen} onOpenChange={handleRatingDialogOpenChange}>
      {!ratingOnly && (
        <DialogTrigger asChild>
          <Button variant="default" size="sm" disabled={actionLoading !== null}>
            <Star className="mr-1 h-4 w-4" />
            {userRating > 0 || savedUserComment ? '修改评价' : '评价'}
          </Button>
        </DialogTrigger>
      )}
      <DialogContent>
        <DialogHeader>
          <DialogTitle>{pluginName ? `评价 ${pluginName}` : '评价插件'}</DialogTitle>
          <DialogDescription>可以单独评分或评论；再次提交会更新你的评价。</DialogDescription>
        </DialogHeader>

        {loading ? (
          <p role="status" className="text-muted-foreground py-4 text-sm">
            正在加载评价...
          </p>
        ) : loadError || !stats ? (
          <p role="alert" className="text-destructive py-4 text-sm">
            {loadError || '暂时无法获取插件评价，请稍后重试'}
          </p>
        ) : (
          <div className="space-y-4 py-4">
            <div className="space-y-2">
              <label htmlFor="plugin-review-username" className="block text-sm font-medium">
                用户名
              </label>
              <Input
                id="plugin-review-username"
                value={anonymous ? '' : username}
                onChange={(event) => setUsername(event.target.value)}
                disabled={anonymous || !identityReady}
                placeholder={anonymous ? '匿名用户' : '默认使用 bot 昵称'}
                maxLength={100}
              />
              <div className="flex items-center gap-2">
                <Checkbox
                  id="plugin-review-anonymous"
                  checked={anonymous}
                  onCheckedChange={(checked) => setAnonymous(checked === true)}
                />
                <label htmlFor="plugin-review-anonymous" className="text-sm">
                  匿名评价（不发送用户名）
                </label>
              </div>
              {identityError && !anonymous && (
                <p role="alert" className="text-destructive text-sm">
                  {identityError}
                </p>
              )}
            </div>
            <div className="flex flex-col items-center gap-2">
              <div className="flex gap-2">
                {[1, 2, 3, 4, 5].map((star) => (
                  <button
                    key={star}
                    type="button"
                    onClick={() => setUserRating(star)}
                    className="focus:outline-none"
                  >
                    <Star
                      className={`h-8 w-8 transition-colors ${
                        star <= userRating
                          ? 'fill-yellow-400 text-yellow-400'
                          : 'text-muted-foreground hover:text-yellow-300'
                      }`}
                    />
                  </button>
                ))}
              </div>
              <span className="text-muted-foreground text-sm">
                {userRating === 0 && '点击星星进行评分'}
                {userRating === 1 && '很差'}
                {userRating === 2 && '一般'}
                {userRating === 3 && '还行'}
                {userRating === 4 && '不错'}
                {userRating === 5 && '非常好'}
              </span>
            </div>

            <div>
              <label htmlFor="plugin-rating-comment" className="mb-2 block text-sm font-medium">
                评论
              </label>
              <Textarea
                value={userComment}
                id="plugin-rating-comment"
                onChange={(event) => setUserComment(event.target.value)}
                placeholder="分享你的使用体验..."
                rows={4}
                maxLength={500}
              />
              <div className="text-muted-foreground mt-1 text-right text-xs">
                {userComment.length} / 500
              </div>
            </div>
          </div>
        )}

        <DialogFooter>
          <Button variant="outline" onClick={() => handleRatingDialogOpenChange(false)}>
            取消
          </Button>
          <Button
            onClick={handleSubmitRating}
            disabled={
              loading ||
              !stats ||
              !!loadError ||
              actionLoading !== null ||
              !canSubmitReview ||
              !canSubmitIdentity
            }
          >
            {actionLoading === 'rating' ? '提交中...' : '提交评价'}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )

  if (ratingOnly) {
    return ratingDialog
  }

  if (loading) {
    return (
      <div className="text-muted-foreground flex items-center gap-4 text-sm">
        <div className="flex items-center gap-1">
          <Download className="h-4 w-4" />
          <span>-</span>
        </div>
        <div className="flex items-center gap-1">
          <Star className="h-4 w-4" />
          <span>-</span>
        </div>
      </div>
    )
  }

  if (!stats) {
    return null
  }

  if (compact) {
    return (
      <div className="text-muted-foreground flex items-center gap-4 text-sm">
        <div
          className="flex items-center gap-1"
          title={`下载量: ${stats.downloads.toLocaleString()}`}
        >
          <Download className="h-4 w-4" />
          <span>{stats.downloads.toLocaleString()}</span>
        </div>
        <div
          className="flex items-center gap-1"
          title={`评分: ${stats.rating.toFixed(1)} (${stats.rating_count} 条评分)`}
        >
          <Star className="h-4 w-4 fill-yellow-400 text-yellow-400" />
          <span>{stats.rating.toFixed(1)}</span>
        </div>
        <div className="flex items-center gap-1" title={`点赞数: ${stats.likes}`}>
          <ThumbsUp className="h-4 w-4" />
          <span>{stats.likes}</span>
        </div>
      </div>
    )
  }

  const hasFourDigitCount = [stats.downloads, stats.rating_count, stats.likes, stats.dislikes].some(
    (count) => count >= 1000
  )

  // 评分与评论分流：评论及其星级、回复由独立服务读取，仅有评分的进入「最近评分」。
  const recentRatings = stats.recent_ratings ?? []
  const recentRatingOnly = recentRatings.filter(
    (item) => item.rating != null && !item.comment?.trim()
  )

  return (
    <div className="space-y-4">
      <div
        data-plugin-stat-tiles="true"
        className={
          hasFourDigitCount ? 'grid grid-cols-2 gap-4' : 'grid grid-cols-2 gap-4 sm:grid-cols-4'
        }
      >
        <DataPanel data-plugin-stat-tile="true" className="flex flex-col items-center p-3">
          <Download className="text-muted-foreground mb-1 h-5 w-5" />
          <span className="text-2xl font-bold">{stats.downloads.toLocaleString()}</span>
          <span className="text-muted-foreground text-xs">下载量</span>
        </DataPanel>

        <DataPanel data-plugin-stat-tile="true" className="flex flex-col items-center p-3">
          <Star className="mb-1 h-5 w-5 fill-yellow-400 text-yellow-400" />
          <span className="text-2xl font-bold">{stats.rating.toFixed(1)}</span>
          <span className="text-muted-foreground text-xs">{stats.rating_count} 条评分</span>
        </DataPanel>

        <DataPanel data-plugin-stat-tile="true" className="flex flex-col items-center p-3">
          <ThumbsUp className="mb-1 h-5 w-5 text-green-500" />
          <span className="text-2xl font-bold">{stats.likes}</span>
          <span className="text-muted-foreground text-xs">点赞</span>
        </DataPanel>

        <DataPanel data-plugin-stat-tile="true" className="flex flex-col items-center p-3">
          <ThumbsDown className="mb-1 h-5 w-5 text-red-500" />
          <span className="text-2xl font-bold">{stats.dislikes}</span>
          <span className="text-muted-foreground text-xs">点踩</span>
        </DataPanel>
      </div>

      <div className="flex items-center gap-2">
        <Button
          variant={liked ? 'default' : 'outline'}
          size="sm"
          onClick={handleLike}
          disabled={actionLoading !== null}
        >
          <ThumbsUp className="mr-1 h-4 w-4" />
          {liked ? '已点赞' : '点赞'}
        </Button>

        <Button
          variant={disliked ? 'destructive' : 'outline'}
          size="sm"
          onClick={handleDislike}
          disabled={actionLoading !== null}
        >
          <ThumbsDown className="mr-1 h-4 w-4" />
          {disliked ? '已点踩' : '点踩'}
        </Button>

        {ratingDialog}
      </div>

      {/* 评分与评论是两种内容：有评论文字的归入「最近评论」并保留星级，仅有评分的归入「最近评分」 */}
      <PluginFeedback key={pluginId} pluginId={pluginId} />

      {recentRatingOnly.length > 0 && (
        <div className="space-y-2">
          <h4 data-plugin-stats-heading="true" className="text-sm font-semibold">
            最近评分
          </h4>
          <div className="space-y-3">
            {recentRatingOnly.map((item, index) => (
              <RecentRatingItem key={`${item.user_id}-${item.created_at}-${index}`} item={item} />
            ))}
          </div>
        </div>
      )}
    </div>
  )
}
