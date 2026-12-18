import { type LibraryItemProps } from './types'

export function LibraryItem({ name, description, license }: LibraryItemProps) {
  return (
    <div className="bg-muted/30 flex items-start justify-between gap-2 rounded-lg border p-2.5 sm:p-3">
      <div className="min-w-0 flex-1">
        <p className="text-foreground truncate font-medium">{name}</p>
        <p className="text-muted-foreground mt-0.5 text-xs">{description}</p>
      </div>
      <span className="bg-primary/10 text-primary inline-flex flex-shrink-0 items-center rounded-full px-2 py-0.5 text-[10px] font-medium">
        {license}
      </span>
    </div>
  )
}
