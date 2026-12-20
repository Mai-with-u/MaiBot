export interface RegionRect {
  x: number
  y: number
  width: number
  height: number
}

/** 合并相交矩形的边界，只绘制容器外轮廓，不留下内部拼接线。 */
export function regionOutline(rects: RegionRect[]): string {
  if (rects.length === 0) return ''
  const xs = [...new Set(rects.flatMap((r) => [r.x, r.x + r.width]))].sort((a, b) => a - b)
  const ys = [...new Set(rects.flatMap((r) => [r.y, r.y + r.height]))].sort((a, b) => a - b)
  const nx = xs.length - 1
  const ny = ys.length - 1
  if (nx <= 0 || ny <= 0) return ''

  const xIndex = new Map<number, number>(xs.map((value, index) => [value, index]))
  const yIndex = new Map<number, number>(ys.map((value, index) => [value, index]))
  const stride = ny + 1
  const diff = new Int32Array((nx + 1) * stride)
  for (const r of rects) {
    if (r.width <= 0 || r.height <= 0) continue
    const x0 = xIndex.get(r.x)!
    const x1 = xIndex.get(r.x + r.width)!
    const y0 = yIndex.get(r.y)!
    const y1 = yIndex.get(r.y + r.height)!
    diff[x0 * stride + y0] += 1
    diff[x1 * stride + y0] -= 1
    diff[x0 * stride + y1] -= 1
    diff[x1 * stride + y1] += 1
  }

  const filled = new Uint8Array(nx * ny)
  for (let x = 0; x < nx; x++) {
    for (let y = 0; y < ny; y++) {
      let value = diff[x * stride + y]
      if (x > 0) value += diff[(x - 1) * stride + y]
      if (y > 0) value += diff[x * stride + (y - 1)]
      if (x > 0 && y > 0) value -= diff[(x - 1) * stride + (y - 1)]
      diff[x * stride + y] = value
      if (value > 0) filled[x * ny + y] = 1
    }
  }

  const isFilled = (x: number, y: number) =>
    x >= 0 && x < nx && y >= 0 && y < ny && filled[x * ny + y] === 1

  const segments = new Map<string, string>()
  for (let x = 0; x < nx; x++) {
    for (let y = 0; y < ny; y++) {
      if (!filled[x * ny + y]) continue
      if (!isFilled(x, y - 1)) segments.set(`${xs[x]},${ys[y]}`, `${xs[x + 1]},${ys[y]}`)
      if (!isFilled(x + 1, y)) segments.set(`${xs[x + 1]},${ys[y]}`, `${xs[x + 1]},${ys[y + 1]}`)
      if (!isFilled(x, y + 1)) segments.set(`${xs[x + 1]},${ys[y + 1]}`, `${xs[x]},${ys[y + 1]}`)
      if (!isFilled(x - 1, y)) segments.set(`${xs[x]},${ys[y + 1]}`, `${xs[x]},${ys[y]}`)
    }
  }
  const paths: string[] = []
  while (segments.size) {
    const start = segments.keys().next().value!
    let current = start
    const points = [start]
    do {
      const next = segments.get(current)!
      segments.delete(current)
      points.push(next)
      current = next
    } while (current !== start)
    paths.push(`M ${points.join(' L ')} Z`)
  }
  return paths.join(' ')
}
