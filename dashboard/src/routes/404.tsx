import { useNavigate } from '@tanstack/react-router'
import { Home, Search, ArrowLeft } from 'lucide-react'
import { Button } from '@/components/ui/button'

export function NotFoundPage() {
  const navigate = useNavigate()

  return (
    <div className="bg-background flex min-h-screen items-center justify-center p-4">
      <div className="w-full max-w-2xl text-center">
        {/* 404 大标题 */}
        <div className="relative mb-8">
          <h1 className="text-primary/10 text-[150px] leading-none font-black select-none sm:text-[200px]">
            404
          </h1>
          <div className="absolute inset-0 flex items-center justify-center">
            <Search className="text-primary/30 h-20 w-20 sm:h-24 sm:w-24" />
          </div>
        </div>

        {/* 错误信息 */}
        <div className="mb-8 space-y-4">
          <h2 className="text-foreground text-2xl font-bold sm:text-3xl">页面未找到</h2>
          <p className="text-muted-foreground mx-auto max-w-md text-base sm:text-lg">
            访问的页面不存在或已被移除。
          </p>
        </div>

        {/* 操作按钮 */}
        <div className="flex flex-col items-center justify-center gap-4 sm:flex-row">
          <Button
            size="lg"
            onClick={() => navigate({ to: '/' })}
            className="w-full gap-2 sm:w-auto"
          >
            <Home className="h-4 w-4" />
            返回首页
          </Button>
          <Button
            size="lg"
            variant="outline"
            onClick={() => window.history.back()}
            className="w-full gap-2 sm:w-auto"
          >
            <ArrowLeft className="h-4 w-4" />
            返回上一页
          </Button>
        </div>

        {/* 提示信息 */}
        <div className="border-border mt-12 border-t pt-8">
          <p className="text-muted-foreground text-sm">请检查地址栏路径，或返回首页重新导航</p>
        </div>
      </div>
    </div>
  )
}
