import { useEffect, useState, type ReactNode } from 'react'
import { AlertCircle, Check, ChevronDown, Pencil, Plus, RotateCcw, Trash2 } from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { deleteDiscoveredBotAccount, getDiscoveredBotAccounts, setDiscoveredBotAccountDisabled, type BotPlatformAccount } from '@/lib/bot-accounts-api'
import type { FieldHookComponent } from '@/lib/field-hooks'

import { PLATFORM_ACCOUNT_ROW_GRID_CLASS, type PlatformAccountRow } from './scopeModel'

export const normalizePlatformAccounts = (value: unknown): string[] => {
  if (!Array.isArray(value)) return []
  return value.map((item) => String(item ?? ''))
}

export const parsePlatformAccount = (value: string): PlatformAccountRow => {
  const separatorIndex = value.indexOf(':')
  if (separatorIndex < 0) {
    return { platform: '', account: value }
  }
  return {
    platform: value.slice(0, separatorIndex),
    account: value.slice(separatorIndex + 1),
  }
}

export const formatPlatformAccount = (row: PlatformAccountRow): string => {
  const platform = row.platform.trim()
  const account = row.account.trim()
  if (!platform) return account
  if (!account) return `${platform}:`
  return `${platform}:${account}`
}

export const isPlatformAccountComplete = (platform: string, account: string) =>
  platform.trim() !== '' && account.trim() !== ''

export interface ManualAccountCardProps {
  account: string
  badge?: ReactNode
  deleteLabel?: string
  editLabel: string
  platform: string
  onEdit: () => void
  onDelete?: () => void
}

/** 手动填写的平台账号卡片，展示格式与适配器已发现账号一致。 */
export const ManualAccountCard = ({
  account,
  badge,
  deleteLabel,
  editLabel,
  platform,
  onEdit,
  onDelete,
}: ManualAccountCardProps) => (
  <div className="bg-muted/20 flex flex-wrap items-center justify-between gap-3 rounded-md border p-3">
    <div className="flex min-w-0 flex-wrap items-center gap-2">
      <span className="font-medium">{platform}</span>
      <span className="font-mono text-sm">{account}</span>
      {badge}
    </div>
    <div className="flex shrink-0 items-center gap-1">
      <button
        type="button"
        className="text-muted-foreground/45 hover:text-foreground focus-visible:ring-ring inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-md transition-colors focus-visible:ring-2 focus-visible:outline-none"
        aria-label={editLabel}
        title={editLabel}
        onClick={onEdit}
      >
        <Pencil className="h-4 w-4" />
      </button>
      {onDelete && deleteLabel && (
        <button
          type="button"
          className="text-muted-foreground/45 hover:text-destructive focus-visible:ring-ring inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-md transition-colors focus-visible:ring-2 focus-visible:outline-none"
          aria-label={deleteLabel}
          title={deleteLabel}
          onClick={onDelete}
        >
          <Trash2 className="h-4 w-4" />
        </button>
      )}
    </div>
  </div>
)

export const BotPlatformAccountsHook: FieldHookComponent = ({
  onChange,
  onParentChange,
  parentValues,
  value,
}) => {
  const [discoveredAccounts, setDiscoveredAccounts] = useState<BotPlatformAccount[]>([])
  const [accountsLoading, setAccountsLoading] = useState(true)
  const [accountsError, setAccountsError] = useState('')
  const [mutatingAccountId, setMutatingAccountId] = useState<number | null>(null)
  const [disabledAccountsOpen, setDisabledAccountsOpen] = useState(false)
  const [fallbackAccountsOpen, setFallbackAccountsOpen] = useState(false)
  // 当前处于编辑态的条目：'primary' 表示主账号，`row-${index}` 表示备用账号行
  const [activeEditorKey, setActiveEditorKey] = useState<string | null>(null)
  const primaryPlatform = typeof value === 'string' ? value : ''
  const qqAccountValue = parentValues?.qq_account
  const qqAccount =
    typeof qqAccountValue === 'string' || typeof qqAccountValue === 'number'
      ? String(qqAccountValue)
      : ''
  const platforms = normalizePlatformAccounts(parentValues?.platforms)
  const rows = platforms.map(parsePlatformAccount)
  const primaryAccountComplete = isPlatformAccountComplete(primaryPlatform, qqAccount)

  const renderEditorConfirmButton = (enabled: boolean) => (
    <button
      type="button"
      disabled={!enabled}
      className="text-muted-foreground/45 hover:text-primary focus-visible:ring-ring inline-flex h-8 w-8 items-center justify-center rounded-md transition-colors focus-visible:ring-2 focus-visible:outline-none disabled:pointer-events-none disabled:opacity-50"
      aria-label="完成编辑"
      title="完成编辑"
      onClick={() => setActiveEditorKey(null)}
    >
      <Check className="h-4 w-4" />
    </button>
  )
  const activeDiscoveredAccounts = discoveredAccounts.filter((account) => !account.disabled)
  const disabledDiscoveredAccounts = discoveredAccounts.filter((account) => account.disabled)

  const loadDiscoveredAccounts = async () => {
    setAccountsLoading(true)
    setAccountsError('')
    try {
      setDiscoveredAccounts(await getDiscoveredBotAccounts())
    } catch (error) {
      setAccountsError(error instanceof Error ? error.message : '读取适配器账号失败')
    } finally {
      setAccountsLoading(false)
    }
  }

  useEffect(() => {
    void loadDiscoveredAccounts()
  }, [])

  const deleteDiscoveredAccount = async (account: BotPlatformAccount) => {
    setMutatingAccountId(account.id)
    setAccountsError('')
    try {
      await deleteDiscoveredBotAccount(account.id)
      setDiscoveredAccounts((current) => current.filter((item) => item.id !== account.id))
    } catch (error) {
      setAccountsError(error instanceof Error ? error.message : '删除适配器账号失败')
    } finally {
      setMutatingAccountId(null)
    }
  }

  const toggleDiscoveredAccount = async (account: BotPlatformAccount) => {
    setMutatingAccountId(account.id)
    setAccountsError('')
    try {
      const updated = await setDiscoveredBotAccountDisabled(account.id, !account.disabled)
      setDiscoveredAccounts((current) =>
        current.map((item) => (item.id === updated.id ? updated : item))
      )
    } catch (error) {
      setAccountsError(error instanceof Error ? error.message : '更新适配器账号失败')
    } finally {
      setMutatingAccountId(null)
    }
  }

  const updateRows = (nextRows: PlatformAccountRow[]) => {
    onParentChange?.('platforms', nextRows.map(formatPlatformAccount))
  }

  const addRow = () => {
    updateRows([...rows, { platform: '', account: '' }])
    setActiveEditorKey(`row-${rows.length}`)
  }

  const removeRow = (rowIndex: number) => {
    updateRows(rows.filter((_, index) => index !== rowIndex))
    setActiveEditorKey(null)
  }

  const updateRow = (rowIndex: number, patch: Partial<PlatformAccountRow>) => {
    updateRows(rows.map((row, index) => (index === rowIndex ? { ...row, ...patch } : row)))
  }

  return (
    <div className="space-y-3">
      <div className="space-y-2">
        <Label className="text-[15px] leading-6 font-semibold">适配器已发现账号</Label>
        {accountsLoading ? (
          <p className="text-muted-foreground text-sm">正在读取适配器账号…</p>
        ) : activeDiscoveredAccounts.length === 0 ? (
          <p className="text-muted-foreground text-sm">尚未收到适配器上报的账号。</p>
        ) : (
          <div className="space-y-2">
            {activeDiscoveredAccounts.map((account) => (
              <div
                key={account.id}
                className="bg-muted/20 flex flex-wrap items-center justify-between gap-3 rounded-md border p-3"
              >
                <div className="min-w-0 space-y-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="font-medium">{account.platform}</span>
                    <span className="font-mono text-sm">{account.account_id}</span>
                    <Badge variant={account.online ? 'default' : 'outline'}>
                      {account.online ? '在线' : '离线'}
                    </Badge>
                  </div>
                  <p className="text-muted-foreground text-xs">
                    最近通过 {account.last_source === 'ready' ? '就绪状态' : '入站消息'}上报于{' '}
                    {new Date(account.last_seen_at).toLocaleString()}
                  </p>
                </div>
                <button
                  type="button"
                  disabled={mutatingAccountId === account.id}
                  className="text-muted-foreground/45 hover:text-destructive focus-visible:ring-ring inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-md transition-colors focus-visible:ring-2 focus-visible:outline-none disabled:pointer-events-none disabled:opacity-50"
                  aria-label="删除账号"
                  title="删除账号记录（适配器再次上报时会重新发现）"
                  onClick={() => void deleteDiscoveredAccount(account)}
                >
                  <Trash2 className="h-4 w-4" />
                </button>
              </div>
            ))}
          </div>
        )}
        {disabledDiscoveredAccounts.length > 0 && (
          <div className="border-t pt-2">
            <button
              type="button"
              className="text-muted-foreground hover:text-foreground flex w-full items-center justify-between py-1 text-sm transition-colors"
              aria-expanded={disabledAccountsOpen}
              onClick={() => setDisabledAccountsOpen((open) => !open)}
            >
              <span>已排除账号 {disabledDiscoveredAccounts.length}</span>
              <ChevronDown
                className={`h-4 w-4 transition-transform ${disabledAccountsOpen ? 'rotate-180' : ''}`}
              />
            </button>
            {disabledAccountsOpen && (
              <div className="mt-2 space-y-2">
                {disabledDiscoveredAccounts.map((account) => (
                  <div
                    key={account.id}
                    className="bg-muted/20 flex items-center justify-between gap-3 rounded-md border p-3 opacity-70"
                  >
                    <div className="min-w-0 space-y-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="font-medium">{account.platform}</span>
                        <span className="font-mono text-sm">{account.account_id}</span>
                      </div>
                      <p className="text-muted-foreground text-xs">
                        最后上报于 {new Date(account.last_seen_at).toLocaleString()}
                      </p>
                    </div>
                    <button
                      type="button"
                      disabled={mutatingAccountId === account.id}
                      className="text-muted-foreground hover:text-primary focus-visible:ring-ring inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-md transition-colors focus-visible:ring-2 focus-visible:outline-none disabled:pointer-events-none disabled:opacity-50"
                      aria-label="恢复身份"
                      title="恢复身份"
                      onClick={() => void toggleDiscoveredAccount(account)}
                    >
                      <RotateCcw className="h-4 w-4" />
                    </button>
                  </div>
                ))}
              </div>
            )}
          </div>
        )}
        {accountsError && (
          <p className="text-destructive flex items-center gap-1 text-xs">
            <AlertCircle className="h-3.5 w-3.5" />
            {accountsError}
          </p>
        )}
      </div>

      <div className="flex items-center justify-between gap-2">
        <button
          type="button"
          className="hover:text-primary flex min-w-0 flex-1 items-center gap-2 text-left transition-colors"
          aria-expanded={fallbackAccountsOpen}
          onClick={() => setFallbackAccountsOpen((open) => !open)}
        >
          <ChevronDown
            className={`h-4 w-4 shrink-0 transition-transform ${fallbackAccountsOpen ? 'rotate-180' : ''}`}
          />
          <span className="text-[15px] leading-6 font-semibold">备用平台账号</span>
        </button>
        {fallbackAccountsOpen && (
          <Button
            type="button"
            size="icon"
            variant="outline"
            className="shrink-0"
            aria-label="添加平台"
            title="添加平台"
            onClick={addRow}
          >
            <Plus className="h-4 w-4" />
          </Button>
        )}
      </div>

      {fallbackAccountsOpen && (
        <div className="space-y-2">
          {activeEditorKey === 'primary' || !primaryAccountComplete ? (
            <div className={PLATFORM_ACCOUNT_ROW_GRID_CLASS}>
              <div className="min-w-0 space-y-1">
                <Label className="text-xs">平台</Label>
                <Input
                  className="min-w-0"
                  value={primaryPlatform}
                  placeholder="qq"
                  onChange={(event) => onChange?.(event.target.value)}
                />
              </div>
              <div className="min-w-0 space-y-1">
                <Label className="text-xs">账号</Label>
                <Input
                  className="min-w-0 font-mono"
                  value={qqAccount}
                  placeholder="2814567326"
                  onChange={(event) => onParentChange?.('qq_account', event.target.value)}
                />
              </div>
              <div className="flex shrink-0 items-end justify-end gap-1">
                <span className="bg-primary/10 text-primary rounded-md px-2 py-1 text-xs font-medium">
                  主
                </span>
                {renderEditorConfirmButton(primaryAccountComplete)}
              </div>
            </div>
          ) : (
            <ManualAccountCard
              account={qqAccount}
              badge={
                <span className="bg-primary/10 text-primary rounded-md px-2 py-1 text-xs font-medium">
                  主
                </span>
              }
              deleteLabel="删除主账号"
              editLabel="编辑主账号"
              platform={primaryPlatform}
              onEdit={() => setActiveEditorKey('primary')}
              onDelete={() => {
                onChange?.('')
                onParentChange?.('qq_account', '')
                setActiveEditorKey(null)
              }}
            />
          )}

          {rows.map((row, rowIndex) => {
            const editorKey = `row-${rowIndex}`
            const rowComplete = isPlatformAccountComplete(row.platform, row.account)
            // 平台或账号未填全的行保持编辑态，避免展示出空白卡片
            const rowEditing = activeEditorKey === editorKey || !rowComplete
            return rowEditing ? (
              <div key={editorKey} className={PLATFORM_ACCOUNT_ROW_GRID_CLASS}>
                <div className="min-w-0 space-y-1">
                  <Label className="text-xs">平台</Label>
                  <Input
                    className="min-w-0"
                    value={row.platform}
                    placeholder="wx"
                    onChange={(event) => updateRow(rowIndex, { platform: event.target.value })}
                  />
                </div>
                <div className="min-w-0 space-y-1">
                  <Label className="text-xs">账号</Label>
                  <Input
                    className="min-w-0 font-mono"
                    value={row.account}
                    placeholder="114514"
                    onChange={(event) => updateRow(rowIndex, { account: event.target.value })}
                  />
                </div>
                <div className="flex shrink-0 items-end justify-end gap-1">
                  {renderEditorConfirmButton(rowComplete)}
                  <Button
                    type="button"
                    size="icon"
                    variant="ghost"
                    aria-label={`删除备用平台 ${rowIndex + 1}`}
                    onClick={() => removeRow(rowIndex)}
                  >
                    <Trash2 className="h-4 w-4" />
                  </Button>
                </div>
              </div>
            ) : (
              <ManualAccountCard
                key={editorKey}
                account={row.account}
                deleteLabel={`删除备用平台 ${rowIndex + 1}`}
                editLabel={`编辑备用平台 ${rowIndex + 1}`}
                platform={row.platform}
                onEdit={() => setActiveEditorKey(editorKey)}
                onDelete={() => removeRow(rowIndex)}
              />
            )
          })}
        </div>
      )}
    </div>
  )
}
