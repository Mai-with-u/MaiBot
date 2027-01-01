import { useState } from 'react'
import { Loader2 } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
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
import { useToast } from '@/hooks/use-toast'
import { installPluginFromGit } from '@/lib/plugin-api'

interface GitInstallDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  onInstalled: () => Promise<void>
}

export function GitInstallDialog({ open, onOpenChange, onInstalled }: GitInstallDialogProps) {
  const [repositoryUrl, setRepositoryUrl] = useState('')
  const [branch, setBranch] = useState('')
  const [overwrite, setOverwrite] = useState(false)
  const [installing, setInstalling] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const { toast } = useToast()

  const resetForm = () => {
    setRepositoryUrl('')
    setBranch('')
    setOverwrite(false)
    setError(null)
  }

  const install = async () => {
    const trimmedUrl = repositoryUrl.trim()
    if (!trimmedUrl) return
    if (!/^https?:\/\//i.test(trimmedUrl)) {
      setError('仅支持 http:// 或 https:// 开头的 Git 仓库地址，不支持本地路径或 SSH')
      return
    }

    setInstalling(true)
    setError(null)
    try {
      const result = await installPluginFromGit(trimmedUrl, {
        branch: branch.trim() || undefined,
        overwrite,
      })
      toast({ title: '安装成功', description: result.message })
      onOpenChange(false)
      resetForm()
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '从 Git 仓库安装插件失败')
      return
    } finally {
      setInstalling(false)
    }
    await onInstalled()
  }

  return (
    <Dialog
      open={open}
      onOpenChange={(nextOpen) => {
        if (installing) return
        onOpenChange(nextOpen)
        resetForm()
      }}
    >
      <DialogContent>
        <DialogHeader>
          <DialogTitle>从 Git 仓库安装插件</DialogTitle>
          <DialogDescription>
            输入可信的 HTTP/HTTPS Git 仓库地址（不支持本地路径或 SSH），校验 _manifest.json 与入口后安装到
            plugins 文件夹。勾选覆盖更新时将保留 config.toml、config_back 与 data，内置插件不可覆盖。
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-3">
          <div className="space-y-1.5">
            <Label htmlFor="plugin-git-url">Git 仓库地址</Label>
            <Input
              id="plugin-git-url"
              type="url"
              placeholder="https://github.com/owner/repo.git"
              value={repositoryUrl}
              disabled={installing}
              onChange={(event) => {
                setRepositoryUrl(event.target.value)
                setError(null)
              }}
            />
          </div>
          <div className="space-y-1.5">
            <Label htmlFor="plugin-git-branch">分支名称（可选）</Label>
            <Input
              id="plugin-git-branch"
              placeholder="留空使用仓库默认分支"
              value={branch}
              disabled={installing}
              onChange={(event) => {
                setBranch(event.target.value)
                setError(null)
              }}
            />
          </div>
          <div className="flex items-center gap-2">
            <Checkbox
              id="plugin-git-overwrite"
              checked={overwrite}
              disabled={installing}
              onCheckedChange={(checked) => setOverwrite(checked === true)}
            />
            <Label htmlFor="plugin-git-overwrite">若插件已安装，直接覆盖更新</Label>
          </div>
          {error && (
            <p role="alert" className="text-destructive text-sm break-all whitespace-pre-wrap">
              {error}
            </p>
          )}
        </div>
        <DialogFooter>
          <Button
            variant="outline"
            disabled={installing}
            onClick={() => {
              onOpenChange(false)
              resetForm()
            }}
          >
            取消
          </Button>
          <Button disabled={!repositoryUrl.trim() || installing} onClick={install}>
            {installing && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}
            {installing ? '正在克隆并安装...' : '安装插件'}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
