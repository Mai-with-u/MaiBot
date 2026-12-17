import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from 'react'
import { Globe, MessageCircle, UsersRound } from 'lucide-react'

import { Button } from './button'
import { Switch } from './switch'
import { Label } from './label'
import { regionOutline, type RegionRect } from './relationship-regions'

export interface RelationshipNode {
  id: string
  label: string
  description?: string
  isGlobal?: boolean
  opacity?: number
  colors?: string[]
  column: number
}

export interface RelationshipEdge {
  from: string
  to: string
  opacity?: number
  color?: string
}

type Camera = { x: number; y: number; scale: number }
type ColumnEdgePath = { edge: RelationshipEdge; d: string }

type RelationshipLayout = {
  width: number
  height: number
  positions: Map<string, { x: number; y: number }>
  groupNodes: RelationshipNode[]
  membersByGroup: RelationshipNode[][]
  sharedMembers: RelationshipNode[]
  sharedColumns: number
  sharedTop: number
  regionHeight: number
  regionOutlines: Map<string, string>
  groupsWithOutgoing: Set<string>
  columnEdgePaths: ColumnEdgePath[]
}

const SECTION_STARTS = [60, 150]
const EMPTY_COLUMN_EDGE_PATHS: ColumnEdgePath[] = []

function formatTransform(camera: Camera) {
  return `translate3d(${camera.x}px, ${camera.y}px, 0) scale(${camera.scale})`
}

function pushGroup<K, V>(map: Map<K, V[]>, key: K, value: V) {
  const list = map.get(key)
  if (list) {
    list.push(value)
    return
  }
  map.set(key, [value])
}

/** 邻接表只建一次：端口排序 O(E log E)，拖拽缩放不再重算布局。 */
function buildRelationshipLayout(
  nodes: RelationshipNode[],
  edges: RelationshipEdge[],
  columns: string[],
  layout: 'columns' | 'overview',
  mergeShared: boolean,
  viewportWidth: number
): RelationshipLayout {
  const columnNodes = columns.map((_, index) => nodes.filter((node) => node.column === index))
  const overview = layout === 'overview'
  const groupColumn = overview ? 0 : 1
  const incomingByTo = new Map<string, RelationshipEdge[]>()
  const outgoingByFrom = new Map<string, RelationshipEdge[]>()
  const groupsWithOutgoing = new Set<string>()
  for (const edge of edges) {
    pushGroup(incomingByTo, edge.to, edge)
    pushGroup(outgoingByFrom, edge.from, edge)
    groupsWithOutgoing.add(edge.from)
  }
  const groupOrder = new Map(columnNodes[groupColumn]?.map((node, index) => [node.id, index]))
  const memberRank = new Map<string, number>()
  for (const [id, incoming] of incomingByTo) {
    let sum = 0
    for (const edge of incoming) sum += groupOrder.get(edge.from) ?? 0
    memberRank.set(id, incoming.length ? sum / incoming.length : 0)
  }
  columnNodes[groupColumn + 1]?.sort(
    (a, b) => (memberRank.get(a.id) ?? 0) - (memberRank.get(b.id) ?? 0)
  )
  const groupNodes = columnNodes[0] ?? []
  const columnOne = columnNodes[1] ?? []
  const sharedMembers = columnOne.filter((node) => (incomingByTo.get(node.id)?.length ?? 0) > 1)
  // 只合并归属完全相同的成员，避免把 A∩B 与 B∩C 画成三组共有。
  const overlapMap = new Map<string, { groups: RelationshipNode[]; members: RelationshipNode[] }>()
  for (const member of sharedMembers) {
    const ownerIds = incomingByTo.get(member.id)
    const ownerSet = ownerIds ? new Set(ownerIds.map((edge) => edge.from)) : undefined
    const owners = groupNodes.filter((group) => ownerSet?.has(group.id))
    const key = JSON.stringify(owners.map((group) => group.id))
    const region = overlapMap.get(key) ?? { groups: owners, members: [] }
    region.members.push(member)
    overlapMap.set(key, region)
  }
  const overlaps = [...overlapMap.values()]
  const sharedIds = new Set(sharedMembers.map((node) => node.id))
  const membersByGroup = groupNodes.map((group) =>
    columnOne.filter((node) => {
      if (sharedIds.has(node.id)) return false
      return incomingByTo.get(node.id)?.[0]?.from === group.id
    })
  )
  const regionHeight = Math.max(220, ...membersByGroup.map((items) => items.length * 88 + 120))
  const sharedTop = regionHeight + 80
  const sharedColumns = Math.max(1, groupNodes.length)
  const mergedBands = [
    ...membersByGroup
      .map((members, index) => ({ groups: [groupNodes[index]], members }))
      .filter((band) => band.members.length > 0),
    ...overlaps,
  ]
  const bandX = 320 + groupNodes.length * 16
  const bandColumns = Math.max(1, Math.floor((viewportWidth - bandX - 32) / 260))
  let bandBottom = 60
  const bands = mergedBands.map((band) => {
    const y = bandBottom
    const height = Math.ceil(band.members.length / bandColumns) * 88 + 24
    bandBottom += height + 24
    return { ...band, y, height }
  })
  const width =
    overview && mergeShared
      ? Math.max(viewportWidth, bandX + bandColumns * 260 + 32)
      : overview
        ? Math.max(viewportWidth, groupNodes.length * 280 + 32)
        : columns.length * 430
  const regionOutlines = new Map<string, string>()
  if (overview && mergeShared) {
    groupNodes.forEach((group, index) => {
      const headerY = 60 + index * 104
      const spineX = 280 + index * 16
      const ownBands = bands.filter((band) => band.groups.some((owner) => owner.id === group.id))
      const header = { x: 20, y: headerY, width: 244, height: 72 }
      const rects: RegionRect[] = group.isGlobal
        ? [header]
        : [
            header,
            { x: 256, y: headerY + 26, width: spineX - 248, height: 16 },
            {
              x: spineX,
              y: Math.min(headerY + 26, ...ownBands.map((band) => band.y + 12)),
              width: 8,
              height:
                Math.max(headerY + 42, ...ownBands.map((band) => band.y + band.height - 12)) -
                Math.min(headerY + 26, ...ownBands.map((band) => band.y + 12)),
            },
            ...ownBands.map((band) => ({
              x: spineX,
              y: band.y + 12,
              width: bandX - spineX + bandColumns * 260,
              height: band.height - 24,
            })),
          ]
      regionOutlines.set(group.id, regionOutline(rects))
    })
  }
  const height =
    overview && mergeShared
      ? Math.max(bandBottom, groupNodes.length * 104 + 80)
      : overview
        ? sharedTop +
          (sharedMembers.length ? Math.ceil(sharedMembers.length / sharedColumns) * 88 + 80 : 0)
        : Math.max(260, ...columnNodes.map((items) => items.length * 88 + 72))
  const positions = new Map<string, { x: number; y: number }>()
  if (overview) {
    groupNodes.forEach((group, index) => {
      positions.set(group.id, { x: index * 280 + 32, y: 60 })
      membersByGroup[index].forEach((node, row) =>
        positions.set(node.id, { x: index * 280 + 32, y: 150 + row * 88 })
      )
    })
    if (mergeShared) {
      groupNodes.forEach((group, index) => positions.set(group.id, { x: 32, y: 60 + index * 104 }))
      bands.forEach((band) =>
        band.members.forEach((node, index) =>
          positions.set(node.id, {
            x: bandX + 12 + (index % bandColumns) * 260,
            y: band.y + 16 + Math.floor(index / bandColumns) * 88,
          })
        )
      )
    } else {
      sharedMembers.forEach((node, index) =>
        positions.set(node.id, {
          x: (index % sharedColumns) * 280 + 32,
          y: sharedTop + 56 + Math.floor(index / sharedColumns) * 88,
        })
      )
    }
  } else {
    columnNodes.forEach((items, column) =>
      items.forEach((node, row) =>
        positions.set(node.id, { x: column * 430 + 24, y: row * 88 + 60 })
      )
    )
  }

  let columnEdgePaths = EMPTY_COLUMN_EDGE_PATHS
  if (!overview) {
    const outgoingSorted = new Map<string, RelationshipEdge[]>()
    for (const [from, list] of outgoingByFrom) {
      outgoingSorted.set(
        from,
        [...list].sort((a, b) => positions.get(a.to)!.y - positions.get(b.to)!.y)
      )
    }
    const incomingSorted = new Map<string, RelationshipEdge[]>()
    for (const [to, list] of incomingByTo) {
      incomingSorted.set(
        to,
        [...list].sort((a, b) => positions.get(a.from)!.y - positions.get(b.from)!.y)
      )
    }
    const outgoingIndex = new Map<RelationshipEdge, number>()
    const outgoingCount = new Map<RelationshipEdge, number>()
    for (const list of outgoingSorted.values()) {
      list.forEach((edge, index) => {
        outgoingIndex.set(edge, index)
        outgoingCount.set(edge, list.length)
      })
    }
    const incomingIndex = new Map<RelationshipEdge, number>()
    const incomingCount = new Map<RelationshipEdge, number>()
    for (const list of incomingSorted.values()) {
      list.forEach((edge, index) => {
        incomingIndex.set(edge, index)
        incomingCount.set(edge, list.length)
      })
    }
    columnEdgePaths = edges.map((edge) => {
      const from = positions.get(edge.from)!
      const to = positions.get(edge.to)!
      const outIndex = outgoingIndex.get(edge) ?? 0
      const outCount = outgoingCount.get(edge) ?? 1
      const inIndex = incomingIndex.get(edge) ?? 0
      const inCount = incomingCount.get(edge) ?? 1
      const fromY = from.y + 10 + (40 * (outIndex + 1)) / (outCount + 1)
      const toY = to.y + 10 + (40 * (inIndex + 1)) / (inCount + 1)
      return {
        edge,
        d: `M ${from.x + 230} ${fromY} C ${from.x + 330} ${fromY}, ${to.x - 100} ${toY}, ${to.x} ${toY}`,
      }
    })
  }

  return {
    width,
    height,
    positions,
    groupNodes,
    membersByGroup,
    sharedMembers,
    sharedColumns,
    sharedTop,
    regionHeight,
    regionOutlines,
    groupsWithOutgoing,
    columnEdgePaths,
  }
}

/** 分栏关系图：节点支持键盘操作，选中节点突出直接关联；独立曲线连接错开的端口，支持滚轮缩放和拖动平移。 */
export function RelationshipGraph({
  nodes,
  edges,
  columns,
  selectedId,
  layout = 'columns',
  toolbarActions,
  onSelect,
}: {
  nodes: RelationshipNode[]
  edges: RelationshipEdge[]
  columns: string[]
  layout?: 'columns' | 'overview'
  toolbarActions?: ReactNode
  selectedId?: string
  onSelect: (id: string) => void
}) {
  const [mergeShared, setMergeShared] = useState(false)
  const [focusedId, setFocusedId] = useState<string | null>(null)
  const viewport = useRef<HTMLDivElement>(null)
  const canvasRef = useRef<HTMLDivElement>(null)
  const zoomLabelRef = useRef<HTMLSpanElement>(null)
  const drag = useRef<{ x: number; y: number } | null>(null)
  const viewRef = useRef<Camera>({ x: 0, y: 0, scale: 1 })
  const rafRef = useRef<number | null>(null)
  const commitTimerRef = useRef<number | null>(null)
  const interactingRef = useRef(false)
  const [view, setView] = useState<Camera>({ x: 0, y: 0, scale: 1 })
  const [viewportWidth, setViewportWidth] = useState(1080)
  const [dragging, setDragging] = useState(false)

  const paintView = useCallback((next: Camera) => {
    const node = canvasRef.current
    if (node) node.style.transform = formatTransform(next)
    const zoomNode = zoomLabelRef.current
    if (zoomNode) zoomNode.textContent = `${Math.round(next.scale * 100)}%`
  }, [])

  const scheduleView = useCallback(
    (next: Camera) => {
      interactingRef.current = true
      viewRef.current = next
      const zoomNode = zoomLabelRef.current
      if (zoomNode) zoomNode.textContent = `${Math.round(next.scale * 100)}%`
      if (rafRef.current !== null) return
      let invoked = false
      const id = requestAnimationFrame(() => {
        invoked = true
        if (rafRef.current === id) rafRef.current = null
        paintView(viewRef.current)
      })
      rafRef.current = invoked ? null : id
    },
    [paintView]
  )

  const commitView = useCallback(
    (next: Camera) => {
      if (rafRef.current !== null) {
        cancelAnimationFrame(rafRef.current)
        rafRef.current = null
      }
      if (commitTimerRef.current !== null) {
        window.clearTimeout(commitTimerRef.current)
        commitTimerRef.current = null
      }
      interactingRef.current = false
      viewRef.current = next
      paintView(next)
      setView(next)
    },
    [paintView]
  )

  const scheduleCommit = useCallback(() => {
    if (commitTimerRef.current !== null) window.clearTimeout(commitTimerRef.current)
    commitTimerRef.current = window.setTimeout(() => {
      commitTimerRef.current = null
      interactingRef.current = false
      setView(viewRef.current)
    }, 160)
  }, [])

  useLayoutEffect(() => {
    if (interactingRef.current) {
      paintView(viewRef.current)
      return
    }
    viewRef.current = view
    paintView(view)
  }, [paintView, view])

  useEffect(() => {
    const element = viewport.current!
    const observer = new ResizeObserver(() => setViewportWidth(element.clientWidth))
    observer.observe(element)
    const wheel = (event: WheelEvent) => {
      event.preventDefault()
      if (drag.current) return
      const rect = element.getBoundingClientRect()
      const x = event.clientX - rect.left
      const y = event.clientY - rect.top
      const delta =
        event.deltaY *
        (event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? element.clientHeight : 1)
      const current = viewRef.current
      const scale = Math.max(0.2, Math.min(2.5, current.scale * Math.exp(-delta * 0.0015)))
      const ratio = scale / current.scale
      const next = {
        scale,
        x: x - (x - current.x) * ratio,
        y: y - (y - current.y) * ratio,
      }
      scheduleView(next)
      scheduleCommit()
    }
    element.addEventListener('wheel', wheel, { passive: false })
    return () => {
      observer.disconnect()
      element.removeEventListener('wheel', wheel)
      if (rafRef.current !== null) cancelAnimationFrame(rafRef.current)
      if (commitTimerRef.current !== null) window.clearTimeout(commitTimerRef.current)
    }
  }, [scheduleCommit, scheduleView])

  const overview = layout === 'overview'
  const activeId = focusedId ?? selectedId
  const model = useMemo(
    () => buildRelationshipLayout(nodes, edges, columns, layout, mergeShared, viewportWidth),
    [columns, edges, layout, mergeShared, nodes, viewportWidth]
  )
  const orderedColumnEdges = useMemo(() => {
    if (!activeId || model.columnEdgePaths.length === 0) return model.columnEdgePaths
    const resting: ColumnEdgePath[] = []
    const active: ColumnEdgePath[] = []
    for (const item of model.columnEdgePaths) {
      if (item.edge.from === activeId || item.edge.to === activeId) active.push(item)
      else resting.push(item)
    }
    return resting.concat(active)
  }, [activeId, model.columnEdgePaths])
  const linked = useMemo(() => {
    const next = new Set<string | undefined>([activeId])
    if (!activeId) return next
    for (const edge of edges) {
      if (edge.from === activeId) next.add(edge.to)
      else if (edge.to === activeId) next.add(edge.from)
    }
    return next
  }, [activeId, edges])

  const fit = () => {
    const element = viewport.current!
    const scale = Math.max(
      0.2,
      Math.min(
        1,
        (element.clientWidth - 32) / model.width,
        (element.clientHeight - 64) / model.height
      )
    )
    commitView({ scale, x: (element.clientWidth - model.width * scale) / 2, y: 48 })
  }

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="flex shrink-0 flex-wrap items-center gap-3 pb-3">
        {overview && (
          <Label className="flex cursor-pointer items-center gap-2 text-xs">
            <Switch
              checked={mergeShared}
              onCheckedChange={(checked) => {
                setMergeShared(checked)
                commitView({ x: 0, y: 0, scale: 1 })
              }}
              aria-label="合并共同区"
            />
            合并共同区
          </Label>
        )}
        <span ref={zoomLabelRef} className="text-xs tabular-nums" aria-live="polite">
          {Math.round(view.scale * 100)}%
        </span>
        <Button size="xs" variant="outline" onClick={fit}>
          适应全图
        </Button>
        <Button size="xs" variant="outline" onClick={() => commitView({ x: 0, y: 0, scale: 1 })}>
          重置
        </Button>
        {toolbarActions && (
          <div className="ml-auto flex flex-wrap items-center gap-3">{toolbarActions}</div>
        )}
      </div>
      <div
        ref={viewport}
        role="region"
        aria-label="相通关系图"
        className="relative min-h-0 flex-1 touch-none overflow-hidden"
      >
        <div
          role="grid"
          aria-roledescription="可拖拽缩放画布"
          aria-label="相通关系图交互画布"
          tabIndex={0}
          className="relative h-full w-full"
          style={{ cursor: dragging ? 'grabbing' : 'grab' }}
          onPointerDown={(event) => {
            if (event.button !== 0 && event.button !== 1) return
            if (event.button === 0 && (event.target as HTMLElement).closest('button')) return
            event.preventDefault()
            interactingRef.current = true
            drag.current = { x: event.clientX, y: event.clientY }
            setDragging(true)
            event.currentTarget.setPointerCapture(event.pointerId)
          }}
          onMouseDown={(event) => {
            if (event.button === 1) event.preventDefault()
          }}
          onAuxClick={(event) => {
            if (event.button === 1) event.preventDefault()
          }}
          onPointerMove={(event) => {
            if (!drag.current) return
            const dx = event.clientX - drag.current.x
            const dy = event.clientY - drag.current.y
            drag.current = { x: event.clientX, y: event.clientY }
            const current = viewRef.current
            scheduleView({ ...current, x: current.x + dx, y: current.y + dy })
          }}
          onPointerUp={() => {
            drag.current = null
            setDragging(false)
            commitView(viewRef.current)
          }}
          onPointerCancel={() => {
            drag.current = null
            setDragging(false)
            commitView(viewRef.current)
          }}
          onLostPointerCapture={() => {
            drag.current = null
            setDragging(false)
            commitView(viewRef.current)
          }}
          onKeyDown={(event) => {
            if (event.target !== event.currentTarget) return
            const moves: Record<string, [number, number]> = {
              ArrowLeft: [40, 0],
              ArrowRight: [-40, 0],
              ArrowUp: [0, 40],
              ArrowDown: [0, -40],
            }
            const move = moves[event.key]
            if (move) {
              event.preventDefault()
              const current = viewRef.current
              commitView({ ...current, x: current.x + move[0], y: current.y + move[1] })
            }
          }}
        >
          <div
            ref={canvasRef}
            className="relative origin-top-left select-none"
            style={{
              width: model.width,
              height: model.height,
            }}
          >
            {overview && mergeShared && (
              <svg
                aria-hidden="true"
                className="pointer-events-none absolute inset-0"
                width={model.width}
                height={model.height}
              >
                {model.groupNodes.map((group) => (
                  <path
                    key={group.id}
                    data-group-region={group.id}
                    d={model.regionOutlines.get(group.id) ?? ''}
                    fill={group.colors?.[0] ?? '#888888'}
                    fillOpacity={0.12 * (group.opacity ?? 1)}
                    stroke={group.colors?.[0] ?? '#888888'}
                    strokeWidth={2}
                    opacity={activeId && !linked.has(group.id) ? 0.3 : 1}
                  />
                ))}
              </svg>
            )}
            {overview &&
              model.groupNodes.map((group, index) => (
                <section
                  key={`region:${group.id}`}
                  aria-label={`${group.label}相通组`}
                  className={mergeShared ? 'absolute' : 'absolute border-2'}
                  style={{
                    left: mergeShared ? 20 : index * 280 + 20,
                    top: mergeShared ? 60 + index * 104 : 48,
                    width: mergeShared ? 244 : 254,
                    height: mergeShared || group.isGlobal ? 72 : model.regionHeight,
                    borderColor: group.colors?.[0],
                    backgroundColor: mergeShared
                      ? 'transparent'
                      : `${group.colors?.[0] ?? '#888888'}12`,
                    opacity: (group.opacity ?? 1) * (activeId && !linked.has(group.id) ? 0.4 : 1),
                  }}
                >
                  <button
                    type="button"
                    className={`hover:bg-accent flex w-full cursor-pointer items-start gap-2 px-3 py-3 text-left focus-visible:outline-2 ${mergeShared || group.isGlobal ? 'h-full' : 'border-b-2'}`}
                    style={{ borderColor: group.colors?.[0] }}
                    title={
                      group.isGlobal
                        ? `${group.label} · 覆盖所有现有和新增聊天，点击编辑`
                        : `编辑${group.label}`
                    }
                    onClick={() => onSelect(group.id)}
                    onMouseEnter={() => setFocusedId(group.id)}
                    onMouseLeave={() => setFocusedId(null)}
                    onFocus={() => setFocusedId(group.id)}
                    onBlur={() => setFocusedId(null)}
                  >
                    <span className="mt-0.5 shrink-0" style={{ color: group.colors?.[0] }}>
                      {group.isGlobal ? (
                        <Globe className="h-5 w-5" />
                      ) : (
                        <UsersRound className="h-5 w-5" />
                      )}
                    </span>
                    <span className="min-w-0 flex-1">
                      <span className="flex items-center gap-2">
                        <strong className="truncate">{group.label}</strong>
                        {group.isGlobal && (
                          <span className="shrink-0 rounded border px-1 text-xs">所有聊天</span>
                        )}
                      </span>
                      <span className="text-muted-foreground block truncate text-xs">
                        {group.description}
                      </span>
                    </span>
                  </button>
                  {!mergeShared && !group.isGlobal && model.membersByGroup[index].length === 0 && (
                    <p className="text-muted-foreground px-3 pt-8 text-xs">
                      {model.groupsWithOutgoing.has(group.id)
                        ? mergeShared
                          ? '成员位于下方交叠区域'
                          : '成员均位于下方共同成员区'
                        : '暂无成员，点击组名添加'}
                    </p>
                  )}
                </section>
              ))}
            {overview && !mergeShared && model.sharedMembers.length > 0 && (
              <section
                aria-label="共同成员"
                className="absolute border-2 border-dashed"
                style={{
                  left: 20,
                  top: model.sharedTop,
                  width: model.sharedColumns * 280 - 26,
                  height: Math.ceil(model.sharedMembers.length / model.sharedColumns) * 88 + 72,
                }}
              >
                <h3 className="px-3 py-3 text-sm font-semibold">
                  共同成员
                  <span className="text-muted-foreground ml-2 text-xs font-normal">
                    多色标记对应所属相通组，每个聊天只显示一次
                  </span>
                </h3>
              </section>
            )}
            {(overview ? ['点击组名编辑 · 悬停聊天查看所属组'] : columns).map((label, index) => (
              <div
                key={label}
                className="text-muted-foreground absolute text-xs font-semibold"
                style={{
                  left: overview ? 32 : index * 430 + 24,
                  top: overview ? SECTION_STARTS[index] - 36 : 20,
                }}
              >
                {label}
              </div>
            ))}
            <svg
              aria-hidden="true"
              className="pointer-events-none absolute inset-0"
              width="100%"
              height="100%"
            >
              {orderedColumnEdges.map(({ edge, d }) => {
                const active = edge.from === activeId || edge.to === activeId
                return (
                  <path
                    key={`${edge.from}:${edge.to}`}
                    d={d}
                    fill="none"
                    stroke={edge.color ?? 'currentColor'}
                    strokeWidth={active ? 4 : 3}
                    opacity={(edge.opacity ?? 1) * (active ? 1 : activeId ? 0.12 : 0.65)}
                  />
                )
              })}
            </svg>
            {nodes
              .filter((node) => !overview || node.column !== 0)
              .map((node) => {
                const position = model.positions.get(node.id)!
                return (
                  <Button
                    key={node.id}
                    variant="outline"
                    className="absolute h-[60px] w-[230px] flex-col items-start gap-1 border-2 px-3 text-left"
                    style={{
                      left: position.x,
                      top: position.y,
                      opacity: (node.opacity ?? 1) * (activeId && !linked.has(node.id) ? 0.5 : 1),
                    }}
                    aria-pressed={selectedId === node.id}
                    title={[node.label, node.description].filter(Boolean).join(' · ')}
                    onMouseEnter={() => setFocusedId(node.id)}
                    onMouseLeave={() => setFocusedId(null)}
                    onFocus={() => setFocusedId(node.id)}
                    onBlur={() => setFocusedId(null)}
                    onClick={() => onSelect(node.id)}
                  >
                    <span aria-hidden="true" className="absolute inset-x-0 top-0 flex h-1.5">
                      {node.colors?.map((color) => (
                        <span key={color} className="flex-1" style={{ backgroundColor: color }} />
                      ))}
                    </span>
                    <span className="flex w-full items-center gap-2 font-medium">
                      <MessageCircle aria-hidden="true" className="h-4 w-4 shrink-0 opacity-60" />
                      <span className="truncate">{node.label}</span>
                    </span>
                    <span className="text-muted-foreground block w-full truncate text-xs">
                      {node.description}
                    </span>
                  </Button>
                )
              })}
          </div>
        </div>
      </div>
    </div>
  )
}
