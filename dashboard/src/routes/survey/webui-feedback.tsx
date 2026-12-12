/**
 * WebUI 使用反馈问卷页面
 */

import { useCallback, useMemo } from 'react'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import { AlertCircle, FileQuestion } from 'lucide-react'
import { SurveyRenderer } from '@/components/survey'
import { webuiFeedbackSurvey } from '@/config/surveys'
import { APP_VERSION } from '@/lib/version'
import type { SurveyConfig, QuestionAnswer } from '@/types/survey'

export function WebUIFeedbackSurveyPage() {
  // 使用 useMemo 派生配置而不是 useState + useEffect
  const surveyConfig = useMemo(() => {
    // 深拷贝配置以避免修改原始对象
    return JSON.parse(JSON.stringify(webuiFeedbackSurvey)) as SurveyConfig
  }, [])

  // 预填充的答案（版本号自动填写）
  const initialAnswers: QuestionAnswer[] = useMemo(
    () => [
      {
        questionId: 'webui_version',
        value: `v${APP_VERSION}`,
      },
    ],
    []
  )

  // 提交成功回调
  const handleSubmitSuccess = useCallback(() => {}, [])

  // 提交错误回调
  const handleSubmitError = useCallback((error: string) => {
    console.error('WebUI Survey submission error:', error)
  }, [])

  if (!surveyConfig) {
    return (
      <div className="flex min-h-[400px] flex-col items-center justify-center gap-4">
        <Alert variant="destructive" className="max-w-md">
          <AlertCircle className="h-4 w-4" />
          <AlertDescription>无法加载问卷配置</AlertDescription>
        </Alert>
        <Button variant="outline" onClick={() => window.location.reload()}>
          重试
        </Button>
      </div>
    )
  }

  return (
    <div className="flex h-[calc(100vh-4rem)] flex-col p-4 sm:p-6">
      {/* 页面标题 */}
      <div className="mb-4 shrink-0 sm:mb-6">
        <h1 className="flex items-center gap-2 text-2xl font-bold sm:text-3xl">
          <FileQuestion className="h-8 w-8" strokeWidth={2} />
          WebUI 使用反馈问卷
        </h1>
        <p className="text-muted-foreground mt-1 text-sm sm:text-base">
          感谢您的反馈，帮助我们持续改进产品体验
        </p>
      </div>

      {/* 问卷内容 */}
      <div className="min-h-0 flex-1">
        <SurveyRenderer
          config={surveyConfig}
          initialAnswers={initialAnswers}
          showProgress={true}
          paginateQuestions={false}
          onSubmitSuccess={handleSubmitSuccess}
          onSubmitError={handleSubmitError}
        />
      </div>
    </div>
  )
}

export default WebUIFeedbackSurveyPage
