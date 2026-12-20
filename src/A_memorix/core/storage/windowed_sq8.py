"""按范围缓存标准 FAISS SQ8 索引。所有操作由 VectorStore 的锁串行化。"""

from array import array
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryFile
from typing import BinaryIO, Dict, Iterator, Optional, Sequence, Tuple

import faiss
import numpy as np
import os
import struct

from ..utils.io import atomic_save_path


class LegacyIndexFormat(ValueError):
    """旧版 IDMap2 的子索引需要由原生 FAISS 按原类型加载。"""


class WindowedIndexUnsupported(RuntimeError):
    """当前 FAISS 无法安全地分块访问编码。"""


def _stamp(file: BinaryIO) -> Tuple[int, int, int]:
    stat = os.fstat(file.fileno())
    return stat.st_ino, stat.st_size, stat.st_mtime_ns


class WindowedSQ8:
    """原索引中的行和新增行按原物理顺序排列，删除只更新逻辑行号。"""

    BLOCK_BYTES = 2 * 1024 * 1024

    def __init__(self, dimension: int, cache_bytes: int, *, data_dir: Optional[Path] = None):
        if not hasattr(faiss, "ZeroCopyIOReader") or not hasattr(faiss, "IO_FLAG_MMAP_IFC"):
            raise WindowedIndexUnsupported("SQ8 索引缓存需要支持 ZeroCopyIOReader 和 IO_FLAG_MMAP_IFC 的 FAISS")
        self.dimension = dimension
        self._data_dir = data_dir
        self.cache_bytes = cache_bytes
        self._quantizer = faiss.IndexScalarQuantizer(
            dimension,
            faiss.ScalarQuantizer.QT_8bit,
            faiss.METRIC_INNER_PRODUCT,
        )
        self._labels = array("q")
        self._positions = array("q")
        self._row_order: Optional[np.ndarray] = None
        self._source: Optional[Path] = None
        self._stamp: Optional[Tuple[int, int, int]] = None
        self._offset = 0
        self._base_rows = 0
        self._pending: Optional[BinaryIO] = None
        self._cache: Optional[Tuple[Optional[np.ndarray], faiss.IndexScalarQuantizer, np.ndarray]] = None
        self._prefix: Optional[np.ndarray] = None
        # 多消息查询和合成向量查询交替出现，分别保留上一次的输入、分数和行标签。
        self._recent: Dict[bool, Tuple[np.ndarray, np.ndarray, np.ndarray]] = {}

    @property
    def ntotal(self) -> int:
        return len(self._labels)

    @property
    def is_trained(self) -> bool:
        return self._quantizer.is_trained

    @property
    def labels(self) -> np.ndarray:
        return np.frombuffer(self._labels, dtype=np.int64)

    @property
    def snapshot_stamp(self) -> Optional[Tuple[int, int, int]]:
        return self._stamp

    def train(self, vectors: np.ndarray) -> None:
        self._quantizer.train(vectors)

    @classmethod
    def open(cls, path: Path, dimension: int, cache_bytes: int) -> "WindowedSQ8":
        """只提取量化参数、ID 和编码区偏移，退出后释放映射，避免锁住待替换文件。"""
        result = cls(dimension, cache_bytes)
        with path.open("rb") as file:
            result._stamp = _stamp(file)
            mapped = np.memmap(file, dtype=np.uint8, mode="r")
            reader = faiss.ZeroCopyIOReader(faiss.swig_ptr(mapped), mapped.size)
            index = faiss.read_index(reader, faiss.IO_FLAG_MMAP_IFC)
            if not isinstance(index, faiss.IndexIDMap2) or index.d != dimension:
                raise ValueError("向量索引的 ID 映射类型或维度不匹配")
            base = faiss.downcast_index(index.index)
            if (
                not isinstance(base, faiss.IndexScalarQuantizer)
                or base.sq.qtype != faiss.ScalarQuantizer.QT_8bit
                or base.metric_type != faiss.METRIC_INNER_PRODUCT
            ):
                raise LegacyIndexFormat("旧版子索引不支持按范围缓存")
            if (
                base.code_size != dimension
                or not base.is_trained
                or base.ntotal != index.ntotal
                or index.id_map.size() != index.ntotal
                or base.codes.size() != index.ntotal * dimension
            ):
                raise ValueError("向量索引不是有效的内积 SQ8 快照")
            if index.ntotal:
                if base.codes.is_owned:
                    raise WindowedIndexUnsupported("FAISS 未提供可分块读取的 SQ8 编码区")
                result._offset = int(base.codes.data()) - mapped.ctypes.data
                if result._offset < 0 or result._offset + base.codes.size() > mapped.size:
                    raise ValueError("SQ8 编码区超出索引文件边界")
            faiss.copy_array_to_vector(faiss.vector_to_array(base.sq.trained), result._quantizer.sq.trained)
            result._quantizer.is_trained = True
            result._labels.frombytes(memoryview(faiss.vector_to_array(index.id_map)).cast("B"))
            result._base_rows = index.ntotal
            # 在分配行号数组前释放原生反向映射及文件映射。
            del base, index, reader, mapped
            result._positions.frombytes(memoryview(np.arange(result._base_rows, dtype=np.int64)).cast("B"))
            result._source = path
        return result

    def add_with_ids(self, vectors: np.ndarray, ids: np.ndarray) -> None:
        if not len(ids):
            return
        codes = self._quantizer.sa_encode(vectors)
        if codes.shape != (len(ids), self.dimension):
            raise ValueError("SQ8 编码行数与 ID 数量不一致")
        if self._pending is None:
            directory = self._source.parent if self._source is not None else self._data_dir
            self._pending = TemporaryFile(mode="w+b", dir=directory)
        start = self._pending.seek(0, os.SEEK_END)
        first = self._base_rows + start // self.dimension
        count = self.ntotal
        try:
            if self._pending.write(codes) != codes.nbytes:
                raise OSError("SQ8 增量写入不完整")
            self._labels.frombytes(np.asarray(ids, dtype=np.int64).tobytes())
            self._positions.frombytes(np.arange(first, first + len(ids), dtype=np.int64).tobytes())
        except BaseException:
            self._pending.truncate(start)
            del self._labels[count:]
            del self._positions[count:]
            raise
        self._invalidate_rows(ids)

    def _invalidate_rows(self, ids: np.ndarray) -> None:
        self._row_order = None
        self._recent.clear()
        if self._prefix is not None and self._prefix.nbytes + self._recent_budget() > self.cache_bytes:
            self._prefix = None
        if self._cache is None:
            return
        key = self._cache[0]
        # 其他会话写入不改变已选行的相对次序。全局缓存或范围内的变更必须失效。
        if key is None or np.isin(ids, key).any():
            self._cache = None

    def remove_ids(self, ids: np.ndarray) -> None:
        keep = ~self._membership(np.sort(ids))
        if keep.all():
            return
        labels = array("q", self.labels[keep].tobytes())
        positions = array("q", np.frombuffer(self._positions, dtype=np.int64)[keep].tobytes())
        self._labels, self._positions = labels, positions
        # 删除会改变逻辑行号，追加不会改变已有前缀。
        self._prefix = None
        self._invalidate_rows(ids)

    def _membership(self, sorted_ids: np.ndarray) -> np.ndarray:
        """分段匹配，避免 np.isin 为整个百万行索引构造多份排序副本。"""
        labels = self.labels
        mask = np.zeros(len(labels), dtype=bool)
        if not len(sorted_ids):
            return mask
        for start in range(0, len(labels), 65536):
            block = labels[start : start + 65536]
            positions = np.searchsorted(sorted_ids, block)
            np.minimum(positions, len(sorted_ids) - 1, out=positions)
            mask[start : start + len(block)] = sorted_ids[positions] == block
        return mask

    def _select_rows(self, key: np.ndarray) -> np.ndarray:
        if len(key) * 8 >= self.ntotal:
            return np.flatnonzero(self._membership(key))
        # 多个小范围轮换时共享行号表，避免每次切换都遍历全部 ID。
        labels = self.labels
        if self._row_order is None:
            self._row_order = labels.argsort()
        pos = np.searchsorted(labels, key, sorter=self._row_order)
        valid = pos < self.ntotal
        rows = self._row_order[pos[valid]]
        return np.sort(rows[labels[rows] == key[valid]])

    def _blocks(self, rows: Optional[np.ndarray] = None, *, skip: int = 0) -> Iterator[np.ndarray]:
        """每块至多 2 MiB。同一文件内相邻的行合并读取，允许中间间隔一行。"""
        positions = np.frombuffer(self._positions, dtype=np.int64)
        if rows is not None:
            positions = positions[rows]
        positions = positions[skip:]
        width = self.dimension
        block_rows = max(1, self.BLOCK_BYTES // width)
        split = int(np.searchsorted(positions, self._base_rows))
        with ExitStack() as files:
            for start, end, from_snapshot in ((0, split, True), (split, len(positions), False)):
                if start == end:
                    continue
                if from_snapshot:
                    if self._source is None:
                        raise RuntimeError("缺少向量索引快照")
                    file = files.enter_context(self._source.open("rb"))
                    if _stamp(file) != self._stamp:
                        raise RuntimeError("向量索引快照已被替换，需重新加载")
                    offset = self._offset
                else:
                    if self._pending is None:
                        raise RuntimeError("缺少向量索引增量")
                    file = self._pending
                    offset = -self._base_rows * width
                while start < end:
                    first = int(positions[start])
                    stop = min(end, int(np.searchsorted(positions, first + block_rows)))
                    # 物理行号严格递增。整块连续时直接使用读出的缓冲区，省去第二份编码。
                    count = stop - start
                    if int(positions[stop - 1]) == first + count - 1:
                        file.seek(offset + first * width)
                        yield np.frombuffer(file.read(count * width), dtype=np.uint8).reshape(count, width)
                        start = stop
                        continue
                    selected = positions[start:stop] - first
                    data = np.empty((len(selected), width), dtype=np.uint8)
                    left = 0
                    for right in np.append(np.flatnonzero(np.diff(selected) > 2) + 1, len(selected)):
                        lo = int(selected[left])
                        count = int(selected[right - 1]) - lo + 1
                        file.seek(offset + (first + lo) * width)
                        block = np.frombuffer(file.read(count * width), dtype=np.uint8).reshape(count, width)
                        if right - left == count:
                            data[left:right] = block
                        else:
                            data[left:right] = block[selected[left:right] - lo]
                        left = right
                    yield data
                    start = stop

    def _check_cached_source(self) -> None:
        if self._source is not None:
            stat = self._source.stat()
            if (stat.st_ino, stat.st_size, stat.st_mtime_ns) != self._stamp:
                raise RuntimeError("向量索引快照已被替换，需重新加载")

    def _recent_budget(self) -> int:
        if self.cache_bytes < 1024**2 or self.ntotal * self.dimension <= self.cache_bytes:
            return 0
        return min(256 * 1024, self.cache_bytes // 8)

    def _search_blocks(self, positions: Optional[np.ndarray]) -> Iterator[np.ndarray]:
        """全库查询保留预算内的连续前缀。已有小范围缓存优先，避免同分重排把它挤掉。"""
        capacity = min(self.ntotal, (self.cache_bytes - self._recent_budget()) // self.dimension)
        if positions is not None or self._cache is not None or not capacity:
            yield from self._blocks(positions)
            return
        if self._prefix is not None:
            self._check_cached_source()
            rows = max(1, self.BLOCK_BYTES // self.dimension)
            for start in range(0, len(self._prefix), rows):
                yield self._prefix[start : start + rows]
            if len(self._prefix) < self.ntotal:
                yield from self._blocks(skip=len(self._prefix))
            return

        # 与首次全库扫描共用一次读盘，完整读完后才发布缓存。
        prefix = np.empty((capacity, self.dimension), dtype=np.uint8)
        filled = 0
        for block in self._blocks():
            if filled < capacity:
                count = min(len(block), capacity - filled)
                prefix[filled : filled + count] = block[:count]
                filled += count
            yield block
        if filled != capacity:
            raise RuntimeError("SQ8 缓存前缀的行数与索引不一致")
        self._prefix = prefix

    def search(
        self,
        query: np.ndarray,
        k: int,
        selected: Optional[Sequence[int]] = None,
    ) -> Tuple[np.ndarray, np.ndarray]:
        key = None if selected is None else np.sort(np.asarray(selected, dtype=np.int64))
        if self._cache is not None and np.array_equal(self._cache[0], key):
            self._check_cached_source()
            _, cached, labels = self._cache
            scores, rows = cached.search(query, min(k, len(labels)))
            return scores, labels[rows]

        positions = None if key is None else self._select_rows(key)
        labels = self.labels if positions is None else self.labels[positions]
        # filter_deleted=False 时已物理移除的 ID 仍可出现在请求范围中。
        k = min(k, len(labels))
        if not k or not len(query):
            shape = (len(query), k)
            return np.empty(shape, dtype=np.float32), np.empty(shape, dtype=np.int64)
        # 同时计入构建缓存时的临时编码副本和 ID。预算不足时按逻辑行序流式打分。
        key_bytes = 0 if key is None else key.nbytes
        if len(labels) * (2 * self.dimension + 8) + key_bytes <= self.cache_bytes:
            self._cache = None
            self._prefix = None
            self._recent.clear()
            codes = np.empty((len(labels), self.dimension), dtype=np.uint8)
            start = 0
            for block in self._blocks(positions):
                codes[start : start + len(block)] = block
                start += len(block)
            view = faiss.clone_index(self._quantizer)
            view.add_sa_codes(codes)
            self._cache = key, view, labels.copy()
            scores, rows = view.search(query, k)
            return scores, labels[rows]

        if positions is None and self._cache is None:
            budget = self._recent_budget()
            single = len(query) == 1
            single_bytes = min(16 * 1024, budget // 4)
            available = single_bytes if single else budget - single_bytes
            if query.nbytes + len(query) * k * 12 <= available:
                return self._search_recent(query, k, single)
        return self._scan(query, k, positions, labels)

    def _search_recent(self, query: np.ndarray, k: int, single: bool) -> Tuple[np.ndarray, np.ndarray]:
        """跨相邻窗口只复用逐字节相同的全库查询。不同 K 的同分截断可能不同。"""
        previous = self._recent.get(single)
        if previous is None or previous[1].shape[1] != k:
            scores, ids = self._scan(query, k, None, self.labels)
        else:
            self._check_cached_source()
            old_queries, old_scores, old_ids = previous
            prior = {row.tobytes(): i for i, row in enumerate(old_queries)}
            scores = np.empty((len(query), k), dtype=np.float32)
            ids = np.empty((len(query), k), dtype=np.int64)
            missing = []
            for i, row in enumerate(query):
                pos = prior.get(row.tobytes())
                if pos is None:
                    missing.append(i)
                else:
                    scores[i], ids[i] = old_scores[pos], old_ids[pos]
            if missing:
                scores[missing], ids[missing] = self._scan(query[missing], k, None, self.labels)
        self._recent[single] = query.copy(), scores.copy(), ids.copy()
        return scores, ids

    def _scan(
        self,
        query: np.ndarray,
        k: int,
        positions: Optional[np.ndarray],
        labels: np.ndarray,
    ) -> Tuple[np.ndarray, np.ndarray]:
        heap = faiss.ResultHeap(len(query), k, keep_max=True)
        part = faiss.clone_index(self._quantizer)
        start = 0
        # 把读盘块再分成最多 65536 个分数的计算块，长消息窗口也无需反复读取文件。
        step = max(1, 65536 // len(query))
        for codes in self._search_blocks(positions):
            for offset in range(0, len(codes), step):
                block = codes[offset : offset + step]
                part.reset()
                part.add_sa_codes(block)
                values, order = part.search(query, len(block))
                # 每个块的原始行序决定同分截断结果；直接合并分块 Top-K 会改变边界命中。
                original = np.empty_like(values)
                np.put_along_axis(original, order, values, axis=1)
                row_ids = np.arange(start, start + len(block), dtype=np.int64)
                heap.add_result(original, np.broadcast_to(row_ids, original.shape))
                start += len(block)
        heap.finalize()
        return heap.D, labels[heap.I]

    def save(self, path: Path) -> None:
        """流式生成原生 IndexIDMap2 文件。使用 FAISS 本身生成非编码字段并在发布前校验。"""
        base = faiss.clone_index(self._quantizer)
        index = faiss.IndexIDMap2(base)
        index.ntotal = base.ntotal = self.ntotal
        faiss.copy_array_to_vector(self.labels, index.id_map)
        # FAISS 对 codes 写入 uint64 字节数和字节串。用唯一占位串定位，避免依赖固定头长。
        marker = os.urandom(64)
        faiss.copy_array_to_vector(np.frombuffer(marker, dtype=np.uint8), base.codes)
        template = faiss.serialize_index(index).tobytes()
        field = struct.pack("=Q", len(marker)) + marker
        if template.count(field) != 1:
            raise RuntimeError("当前 FAISS 序列化格式不支持分块提交")
        prefix, suffix = template.split(field)
        del template, index, base
        with atomic_save_path(path) as tmp:
            with open(tmp, "wb") as output:
                output.write(prefix)
                output.write(struct.pack("=Q", self.ntotal * self.dimension))
                offset = output.tell()
                for block in self._blocks():
                    output.write(block)
                if output.tell() != offset + self.ntotal * self.dimension:
                    raise RuntimeError("SQ8 编码写入长度不一致")
                output.write(suffix)
            del suffix
            check = self.open(Path(tmp), self.dimension, self.cache_bytes)
            if (
                (self.ntotal and check._offset != offset)
                or not np.array_equal(self.labels, check.labels)
                or not np.array_equal(
                    faiss.vector_to_array(self._quantizer.sq.trained),
                    faiss.vector_to_array(check._quantizer.sq.trained),
                )
            ):
                raise RuntimeError("分块保存的 SQ8 快照校验失败")
        self._source, self._offset, self._stamp = path, offset, check._stamp
        self._base_rows, self._positions = self.ntotal, check._positions
        if self._pending is not None:
            self._pending.close()
            self._pending = None
