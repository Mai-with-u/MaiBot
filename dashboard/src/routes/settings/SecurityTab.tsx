import { useNavigate } from '@tanstack/react-router'
import {
  AlertTriangle,
  Check,
  CheckCircle2,
  Eye,
  EyeOff,
  LogOut,
  RefreshCw,
  XCircle,
} from 'lucide-react'
import { useMemo, useState } from 'react'
import { useTranslation } from 'react-i18next'

import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
  AlertDialogTrigger,
} from '@/components/ui/alert-dialog'
import { Button } from '@/components/ui/button'
import { Card } from '@/components/ui/card'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { CopyButton } from '@/components/ui/stateful-button'
import { useToast } from '@/hooks/use-toast'
import { logout } from '@/lib/auth'
import { ApiError, authApi } from '@/lib/http'
import { validateToken } from '@/lib/token-validator'
import { cn } from '@/lib/utils'

export function SecurityTab() {
  const { t } = useTranslation()
  const navigate = useNavigate()
  const [newToken, setNewToken] = useState('')
  const [showNewToken, setShowNewToken] = useState(false)
  const [isUpdating, setIsUpdating] = useState(false)
  const [isRegenerating, setIsRegenerating] = useState(false)
  const [showTokenDialog, setShowTokenDialog] = useState(false)
  const [generatedToken, setGeneratedToken] = useState('')
  const { toast } = useToast()

  // 实时验证新 Token
  const tokenValidation = useMemo(() => validateToken(newToken), [newToken])

  const handleLogout = async () => {
    try {
      await logout()
    } catch (error) {
      toast({
        title: t('settings.security.logoutFailed'),
        description: error instanceof Error ? error.message : String(error),
        variant: 'destructive',
      })
    }
  }

  // 更新 token
  const handleUpdateToken = async () => {
    if (!newToken.trim()) {
      toast({
        title: t('settings.security.inputError'),
        description: t('settings.security.inputErrorDesc'),
        variant: 'destructive',
      })
      return
    }

    // 验证 Token 格式
    if (!tokenValidation.isValid) {
      const failedRules = tokenValidation.rules
        .filter((rule) => !rule.passed)
        .map((rule) => rule.label)
        .join(', ')

      toast({
        title: t('settings.security.formatError'),
        description: t('settings.security.formatErrorDesc', { failedRules }),
        variant: 'destructive',
      })
      return
    }

    setIsUpdating(true)

    try {
      const data = await authApi.post<{ success?: boolean; message?: string }>(
        '/api/webui/auth/update',
        {
          body: { new_token: newToken.trim() },
          errorMessage: t('settings.security.updateFailedDesc'),
        }
      )

      if (data.success) {
        // 清空输入框
        setNewToken('')

        toast({
          title: t('settings.security.updateSuccess'),
          description: t('settings.security.updateSuccessDesc'),
        })

        // 延迟跳转到登录页
        setTimeout(() => {
          navigate({ to: '/auth' })
        }, 1500)
      } else {
        toast({
          title: t('settings.security.updateFailed'),
          description: data.message || t('settings.security.updateFailedDesc'),
          variant: 'destructive',
        })
      }
    } catch (err) {
      console.error('更新 Token 错误:', err)
      toast({
        title: t('settings.security.updateFailed'),
        description:
          err instanceof ApiError && err.status !== undefined
            ? err.message
            : t('settings.security.updateFailedConn'),
        variant: 'destructive',
      })
    } finally {
      setIsUpdating(false)
    }
  }

  // 重新生成 token (实际执行函数)
  const executeRegenerateToken = async () => {
    setIsRegenerating(true)

    try {
      const data = await authApi.post<{ success?: boolean; token?: string; message?: string }>(
        '/api/webui/auth/regenerate',
        {
          errorMessage: t('settings.security.generateFailedDesc'),
        }
      )

      if (data.success && data.token) {
        // 显示弹窗展示新 Token
        setGeneratedToken(data.token)
        setShowTokenDialog(true)

        toast({
          title: t('settings.security.generateSuccess'),
          description: t('settings.security.generateSuccessDesc'),
        })
      } else {
        toast({
          title: t('settings.security.generateFailed'),
          description: data.message || t('settings.security.generateFailedDesc'),
          variant: 'destructive',
        })
      }
    } catch (err) {
      console.error('生成 Token 错误:', err)
      toast({
        title: t('settings.security.generateFailed'),
        description:
          err instanceof ApiError && err.status !== undefined
            ? err.message
            : t('settings.security.generateFailedConn'),
        variant: 'destructive',
      })
    } finally {
      setIsRegenerating(false)
    }
  }

  // 复制生成的 Token
  const copyGeneratedToken = async (): Promise<boolean> => {
    try {
      await navigator.clipboard.writeText(generatedToken)
      toast({
        title: t('settings.security.copySuccess'),
        description: t('settings.security.copySuccessDesc'),
      })
      return true
    } catch {
      toast({
        title: t('settings.security.copyFailed'),
        description: t('settings.security.copyFailedDesc'),
        variant: 'destructive',
      })
      return false
    }
  }

  // 关闭弹窗
  const handleCloseDialog = () => {
    setShowTokenDialog(false)
    // 延迟清空 token，避免用户看到内容消失
    setTimeout(() => {
      setGeneratedToken('')
    }, 300)

    // 跳转到登录页
    setTimeout(() => {
      navigate({ to: '/auth' })
    }, 500)
  }

  // 处理对话框状态变化（包括点击外部、ESC 等关闭方式）
  const handleDialogOpenChange = (open: boolean) => {
    if (!open) {
      handleCloseDialog()
    }
  }

  return (
    <div className="space-y-4 sm:space-y-6">
      {/* 登出按钮 */}
      <div className="flex justify-end">
        <Button variant="destructive" onClick={handleLogout} className="gap-2">
          <LogOut className="h-4 w-4" />
          {t('header.logoutLabel')}
        </Button>
      </div>
      {/* Token 生成成功弹窗 */}
      <Dialog open={showTokenDialog} onOpenChange={handleDialogOpenChange}>
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2">
              <AlertTriangle className="h-5 w-5 text-yellow-500" />
              {t('settings.security.dialogTitle')}
            </DialogTitle>
            <DialogDescription>{t('settings.security.dialogDesc')}</DialogDescription>
          </DialogHeader>

          <div className="space-y-4">
            {/* Token 显示区域 */}
            <div className="border-primary/20 bg-primary/5 rounded-lg border-2 p-4">
              <Label className="text-muted-foreground mb-2 block text-xs">
                {t('settings.security.dialogTokenLabel')}
              </Label>
              <div className="bg-background rounded border p-3 font-mono text-sm break-all select-all">
                {generatedToken}
              </div>
            </div>

            {/* 警告提示 */}
            <div className="rounded-lg border border-yellow-200 bg-yellow-50 p-3 dark:border-yellow-900 dark:bg-yellow-950/30">
              <div className="flex items-start gap-2">
                <AlertTriangle className="mt-0.5 h-4 w-4 flex-shrink-0 text-yellow-600 dark:text-yellow-500" />
                <p className="text-xs text-yellow-800 dark:text-yellow-300">
                  {t('settings.security.tip1')}
                </p>
              </div>
            </div>
          </div>

          <DialogFooter className="gap-2 sm:gap-0">
            <CopyButton
              key={generatedToken}
              variant="outline"
              onCopy={copyGeneratedToken}
              label={t('settings.security.copyToken')}
              copiedLabel={t('settings.security.copied')}
              iconClassName="h-4 w-4"
            />
            <Button onClick={handleCloseDialog}>{t('settings.security.savedClose')}</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Token 管理：随机生成与自定义更新共用一个区域 */}
      <Card className="p-4 sm:p-6">
        <div className="mb-3 flex flex-col gap-3 sm:mb-4 sm:flex-row sm:items-center sm:justify-between">
          <h3 className="text-base font-semibold sm:text-lg">
            {t('settings.security.tokenManagement')}
          </h3>
          <AlertDialog>
            <AlertDialogTrigger asChild>
              <Button
                variant="outline"
                disabled={isRegenerating || isUpdating}
                className="w-full gap-2 sm:w-auto"
              >
                <RefreshCw className={cn('h-4 w-4', isRegenerating && 'animate-spin')} />
                <span className="hidden sm:inline">{t('settings.security.regenerate')}</span>
                <span className="sm:hidden">{t('settings.security.regenerateShort')}</span>
              </Button>
            </AlertDialogTrigger>
            <AlertDialogContent>
              <AlertDialogHeader>
                <AlertDialogTitle>{t('settings.security.confirmRegenerate')}</AlertDialogTitle>
                <AlertDialogDescription>
                  {t('settings.security.confirmRegenerateFullDesc')}
                </AlertDialogDescription>
              </AlertDialogHeader>
              <AlertDialogFooter>
                <AlertDialogCancel>{t('settings.security.cancel')}</AlertDialogCancel>
                <AlertDialogAction onClick={executeRegenerateToken}>
                  {t('settings.security.confirmGenerate')}
                </AlertDialogAction>
              </AlertDialogFooter>
            </AlertDialogContent>
          </AlertDialog>
        </div>
        {/* 更新 Token */}
        <div className="space-y-3 sm:space-y-4">
          <div className="space-y-2">
            <Label htmlFor="new-token" className="text-sm">
              {t('settings.security.newTokenLabel')}
            </Label>
            <div className="relative">
              <Input
                id="new-token"
                type={showNewToken ? 'text' : 'password'}
                value={newToken}
                onChange={(e) => setNewToken(e.target.value)}
                className="pr-10 font-mono text-sm"
                placeholder={t('settings.security.customTokenPlaceholder')}
              />
              <button
                onClick={() => setShowNewToken(!showNewToken)}
                className="hover:bg-accent absolute top-1/2 right-2 -translate-y-1/2 rounded p-1.5"
                title={showNewToken ? t('settings.security.hide') : t('settings.security.show')}
              >
                {showNewToken ? (
                  <EyeOff className="text-muted-foreground h-4 w-4" />
                ) : (
                  <Eye className="text-muted-foreground h-4 w-4" />
                )}
              </button>
            </div>

            {/* Token 验证规则显示 */}
            {newToken && (
              <div className="bg-muted/50 mt-3 space-y-2 rounded-lg p-3">
                <p className="text-foreground text-sm font-medium">
                  {t('settings.security.tokenReqTitle')}
                </p>
                <div className="space-y-1.5">
                  {tokenValidation.rules.map((rule) => (
                    <div key={rule.id} className="flex items-center gap-2 text-sm">
                      {rule.passed ? (
                        <CheckCircle2 className="h-4 w-4 flex-shrink-0 text-green-500" />
                      ) : (
                        <XCircle className="text-muted-foreground h-4 w-4 flex-shrink-0" />
                      )}
                      <span
                        className={cn(
                          rule.passed
                            ? 'text-green-600 dark:text-green-400'
                            : 'text-muted-foreground'
                        )}
                      >
                        {rule.label}
                      </span>
                    </div>
                  ))}
                </div>
                {tokenValidation.isValid && (
                  <div className="border-border mt-2 border-t pt-2">
                    <div className="flex items-center gap-2 text-sm text-green-600 dark:text-green-400">
                      <Check className="h-4 w-4" />
                      <span className="font-medium">{t('settings.security.tokenValid')}</span>
                    </div>
                  </div>
                )}
              </div>
            )}
          </div>
          <Button
            onClick={handleUpdateToken}
            disabled={isUpdating || isRegenerating || !tokenValidation.isValid || !newToken}
            className="w-full sm:w-auto"
          >
            {isUpdating ? t('settings.security.updating') : t('settings.security.updateBtn')}
          </Button>
        </div>
      </Card>

      {/* 安全提示 */}
      <div className="rounded-lg border border-yellow-200 bg-yellow-50 p-3 sm:p-4 dark:border-yellow-900 dark:bg-yellow-950/30">
        <h4 className="mb-2 text-sm font-semibold text-yellow-900 sm:text-base dark:text-yellow-200">
          {t('settings.security.securityTip')}
        </h4>
        <ul className="list-inside list-disc space-y-1 text-xs text-yellow-800 sm:text-sm dark:text-yellow-300">
          <li>{t('settings.security.securityTip3')}</li>
          <li>{t('settings.security.securityTip5')}</li>
        </ul>
      </div>
    </div>
  )
}
