/* 将 RGBA 像素中非透明的横向游程合并为互不重叠的矩形。step>1 时按块粗化。 */
(() => {
  function mergeRuns(opaque, columns, rows, cell, width, height) {
    const rects = [];
    let previous = new Map();
    for (let row = 0; row < rows; row++) {
      const current = new Map();
      let col = 0;
      const rowOffset = row * columns;
      while (col < columns) {
        while (col < columns && !opaque[rowOffset + col]) col++;
        const left = col;
        while (col < columns && opaque[rowOffset + col]) col++;
        if (col === left) continue;
        const x0 = left * cell;
        const x1 = Math.min(width, col * cell);
        const key = `${x0}:${x1}`;
        let rect = previous.get(key);
        if (rect) rect[3] += cell;
        else {
          rect = [x0, row * cell, x1 - x0, cell, 0];
          rects.push(rect);
        }
        current.set(key, rect);
      }
      previous = current;
    }
    for (const rect of rects) {
      if (rect[1] + rect[3] > height) rect[3] = height - rect[1];
      if (rect[0] + rect[2] > width) rect[2] = width - rect[0];
    }
    return rects;
  }

  window.petAlphaRegion = function(data, width, height, step = 1) {
    const cell = Math.max(1, step | 0);
    if (cell === 1) {
      const opaque = new Uint8Array(width * height);
      for (let index = 0; index < width * height; index++) opaque[index] = data[index * 4 + 3] === 0 ? 0 : 1;
      return mergeRuns(opaque, width, height, 1, width, height);
    }
    const columns = Math.ceil(width / cell);
    const rows = Math.ceil(height / cell);
    const opaque = new Uint8Array(columns * rows);
    for (let y = 0; y < height; y++) {
      const row = Math.floor(y / cell);
      const rowStart = y * width;
      for (let x = 0; x < width; x++) {
        if (data[(rowStart + x) * 4 + 3] !== 0) opaque[row * columns + Math.floor(x / cell)] = 1;
      }
    }
    return mergeRuns(opaque, columns, rows, cell, width, height);
  };

  // 各帧使用同一网格。先合并占用格再生成矩形，避免把重叠区域重复传给宿主。
  window.petAlphaRegion.union = function(regions, width, height, cell) {
    if (regions.length === 1) return regions[0];
    const columns = Math.ceil(width / cell), rows = Math.ceil(height / cell);
    const opaque = new Uint8Array(columns * rows);
    for (const rects of regions) {
      for (const [x, y, w, h] of rects) {
        const left = Math.max(0, Math.floor(x / cell)), right = Math.min(columns, Math.ceil((x + w) / cell));
        const top = Math.max(0, Math.floor(y / cell)), bottom = Math.min(rows, Math.ceil((y + h) / cell));
        for (let row = top; row < bottom; row++) {
          opaque.fill(1, row * columns + left, row * columns + right);
        }
      }
    }
    return mergeRuns(opaque, columns, rows, cell, width, height);
  };
})();
