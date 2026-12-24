"""
向量存储模块

基于Faiss的高效向量存储与检索，支持SQ8量化、Append-Only磁盘存储和内存映射。
"""

from bisect import bisect_left
from collections import Counter
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from dataclasses import dataclass
from itertools import islice
from operator import itemgetter
from pathlib import Path
from typing import (
    Any, BinaryIO, Callable, Collection, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Set, Tuple, TypeVar,
    Union,
)

import hashlib
import json
import os
import random
import shutil
import threading  # 线程同步
import time
import uuid
import numpy as np

try:
    import faiss

    HAS_FAISS = True
except ImportError:
    HAS_FAISS = False

from src.common.atomic_file import open_shared_reader, replace_file
from src.common.logger import get_logger
from ..utils.quantization import QuantizationType
from ..utils.io import atomic_write, atomic_save_path
from .packed_hashes import HashRowView, PackedHashRows, PackedHashSet
from .vector_metadata import read_vector_metadata

if HAS_FAISS:
    from .windowed_sq8 import LegacyIndexFormat, WindowedIndexUnsupported, WindowedSQ8

logger = get_logger("A_Memorix.VectorStore")
_RowKey = TypeVar("_RowKey", str, int)
_VectorBlocks = Iterator[Tuple[int, List[Tuple[int, str]]]]
_VECTOR_ID_BLOCK = 10000


class VectorStoreIntegrityError(RuntimeError):
    """携带机器可读诊断信息的向量一致性异常。"""

    def __init__(
        self,
        message: str,
        *,
        error_code: str,
        missing_count: int = 0,
        unexpected_count: int = 0,
        pair_aligned: Optional[bool] = None,
        dimension_status: str = "unknown",
        fingerprint_status: str = "unknown",
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.error_code = str(error_code or "vector_integrity_unknown")
        self.missing_count = max(0, int(missing_count))
        self.unexpected_count = max(0, int(unexpected_count))
        self.pair_aligned = pair_aligned
        self.dimension_status = str(dimension_status or "unknown")
        self.fingerprint_status = str(fingerprint_status or "unknown")
        self.details = dict(details or {})

    def to_dict(self) -> Dict[str, Any]:
        return {
            "error_code": self.error_code,
            "reason": str(self),
            "missing_count": self.missing_count,
            "unexpected_count": self.unexpected_count,
            "pair_aligned": self.pair_aligned,
            "dimension_status": self.dimension_status,
            "fingerprint_status": self.fingerprint_status,
            "details": dict(self.details),
        }


@dataclass(frozen=True)
class TrustedVectorViewReport:
    """只读旧向量视图的可信性评估结果。"""

    trusted_count: int
    declared_count: int
    disk_count: int
    missing_count: int
    unexpected_count: int
    coverage: float
    pair_aligned: bool
    dimension_status: str
    fingerprint_status: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "trusted_count": self.trusted_count,
            "declared_count": self.declared_count,
            "disk_count": self.disk_count,
            "missing_count": self.missing_count,
            "unexpected_count": self.unexpected_count,
            "coverage": self.coverage,
            "pair_aligned": self.pair_aligned,
            "dimension_status": self.dimension_status,
            "fingerprint_status": self.fingerprint_status,
        }


SearchResult = Tuple[List[str], List[float]]


@dataclass(frozen=True)
class _DiskIdOffsets:
    """已落盘的 ID 包括被标记删除的行，不能用当前活跃索引的行号代替。"""

    ids: np.ndarray
    rows: np.ndarray

    @classmethod
    def build(cls, raw_ids: np.ndarray) -> "_DiskIdOffsets":
        order = raw_ids.argsort(kind="stable")
        ids = raw_ids[order].astype(np.int64, copy=False)
        duplicates = ids[1:] == ids[:-1]
        if duplicates.any():
            # 同一 ID 的物理行号按原顺序排列，沿用顺序扫描最先遇到的重复 ID。
            first = int(order[1:][duplicates].min())
            raise RuntimeError(f"向量磁盘文件存在重复 int64 ID: {int(raw_ids[first])}")
        rows = order.astype(np.int32 if len(ids) <= 2**31 else np.int64, copy=False)
        return cls(ids, rows)

    def __len__(self) -> int:
        return len(self.ids)

    def get(self, key: int) -> Optional[int]:
        pos = self.ids.searchsorted(key)
        if pos == len(self.ids) or self.ids[pos] != key:
            return None
        return int(self.rows[pos])


class _SortedOwners(Mapping[int, str]):
    """按 int64 排序的 ID 反查表。复用字符串对象，新增记录先进入小字典。"""

    def __init__(self, keys: Union[Set[str], PackedHashSet]):
        self._packed = HashRowView(keys.base, tail=tuple(keys.extra)) if isinstance(keys, PackedHashSet) else None
        names = self._packed if self._packed is not None else np.fromiter(keys, dtype=object, count=len(keys))
        ids = np.fromiter((VectorStore._generate_id(key) for key in names), dtype=np.int64, count=len(keys))
        order = ids.argsort(kind="stable")
        self._ids = ids[order]
        if self._packed is None:
            self._names = names[order]
        else:
            self._names = order.astype(np.int32 if len(keys) <= 2**31 else np.int64, copy=False)
        self._added: Dict[int, str] = {}
        if np.any(self._ids[1:] == self._ids[:-1]):
            # 保留原字典推导式中同一 ID 最后出现的项，冲突时禁用小范围过滤。
            keep = np.r_[self._ids[1:] != self._ids[:-1], True]
            self._ids = self._ids[keep]
            self._names = self._names[keep]

    def __len__(self) -> int:
        return len(self._ids) + len(self._added)

    @property
    def sorted_ids(self) -> np.ndarray:
        """刚构造完成的静态区，供加载时复用其排序结果。"""
        return self._ids

    def __iter__(self) -> Iterator[int]:
        yield from map(int, self._ids)
        yield from self._added

    def __getitem__(self, key: int) -> str:
        if key in self._added:
            return self._added[key]
        pos = self._ids.searchsorted(key)
        if pos == len(self._ids) or self._ids[pos] != key:
            raise KeyError(key)
        return self._packed[int(self._names[pos])] if self._packed is not None else self._names[pos]

    def update(self, pairs: Iterable[Tuple[int, str]]) -> None:
        self._added.update(pairs)

    def snapshot_selector(self, deleted: Set[int]) -> Callable[[np.ndarray], List[Tuple[int, str]]]:
        """复用不可变的反查表，仅复制新增项和删除状态，按物理行号取每个 ID 的首次命中。"""
        ids, names, packed = self._ids, self._names, self._packed
        added = {k: v for k, v in self._added.items() if k not in deleted}
        seen = np.zeros(len(ids), dtype=bool)
        if deleted:
            removed = np.fromiter(deleted, dtype=np.int64, count=len(deleted))
            pos = np.searchsorted(ids, removed)
            valid = pos < len(ids)
            pos = pos[valid]
            seen[pos[ids[pos] == removed[valid]]] = True

        def select(block: np.ndarray) -> List[Tuple[int, str]]:
            positions = np.searchsorted(ids, block)
            matches = []
            for offset, position in enumerate(positions):
                if position == len(ids) or ids[position] != block[offset]:
                    if added and (key := added.pop(int(block[offset]), None)) is not None:
                        matches.append((offset, key))
                    continue
                if seen[position]:
                    continue
                seen[position] = True
                key = packed[int(names[position])] if packed is not None else names[position]
                matches.append((offset, key))
            return matches

        return select

    @property
    def needs_merge(self) -> bool:
        return len(self._added) >= max(8192, len(self._ids) // 8)


def _search_narrow_scope(
    index: "Union[faiss.IndexIDMap2, WindowedSQ8]",
    query: np.ndarray,
    k: int,
    allowed: Set[str],
    owners: Mapping[int, str],
    deleted: Collection[int],
) -> List[Optional[SearchResult]]:
    """小范围在原索引上精确打分。候选同分时由原全局排名决定顺序。"""
    if len(allowed) * 2 >= index.ntotal:
        return [None] * len(query)
    # 历史快照可包含其他 IDMap2 子索引，只对当前使用的精确内积索引启用过滤。
    if not isinstance(index, WindowedSQ8):
        base = faiss.downcast_index(index.index)
        if base.metric_type != faiss.METRIC_INNER_PRODUCT or type(base) not in (faiss.IndexFlatIP, faiss.IndexScalarQuantizer):
            return [None] * len(query)
    limit = max(1, int(k))
    selected = []
    for key in allowed:
        int_id = VectorStore._generate_id(key)
        if owners.get(int_id) == key and int_id not in deleted:
            selected.append(int_id)
    if not selected:
        return [([], []) for _ in query]
    count = min(limit + 1, len(selected))
    if isinstance(index, WindowedSQ8):
        scores, ids = index.search(query, count, selected)
    else:
        selector = faiss.IDSelectorBatch(np.asarray(selected, dtype=np.int64))
        scores, ids = index.search(query, count, params=faiss.SearchParameters(sel=selector))
    result: List[Optional[SearchResult]] = []
    for row_ids, row_scores in zip(ids, scores, strict=True):
        hits = [(owners[i], float(score)) for i, score in zip(row_ids, row_scores, strict=True) if i != -1]
        if any(a[1] == b[1] for a, b in zip(hits, hits[1:], strict=False)):
            result.append(None)
        else:
            result.append(([key for key, _ in hits[:limit]], [score for _, score in hits[:limit]]))
    return result


class ReadOnlyVectorStoreView:
    """从已验证的旧成对文件加载可信交集，不允许任何持久化变更。"""

    def __init__(
        self,
        *,
        data_dir: Path,
        dimension: int,
        known_hashes: Dict[int, str],
        row_offsets: Dict[int, int],
        report: TrustedVectorViewReport,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.dimension = max(1, int(dimension))
        self.report = report
        self._known_hashes = dict(known_hashes)
        self._row_offsets = dict(row_offsets)
        self._lock = threading.RLock()
        self._index = self._load_index()

    @staticmethod
    def _fingerprint_status(
        stored: Any,
        expected: Optional[Dict[str, Any]],
    ) -> str:
        if not isinstance(stored, dict) or not str(stored.get("hash", "") or "").strip():
            return "missing"
        if not isinstance(expected, dict) or not str(expected.get("hash", "") or "").strip():
            return "unknown"
        return "matched" if str(stored.get("hash")) == str(expected.get("hash")) else "mismatched"

    @classmethod
    def open_trusted_v1(
        cls,
        *,
        data_dir: Union[str, Path],
        dimension: int,
        expected_embedding_fingerprint: Optional[Dict[str, Any]],
    ) -> "ReadOnlyVectorStoreView":
        root = Path(data_dir)
        owners, offsets, report = cls._read_trusted_rows(root, dimension, expected_embedding_fingerprint)
        return cls(data_dir=root, dimension=dimension, known_hashes=owners, row_offsets=offsets, report=report)

    @classmethod
    def _read_trusted_rows(
        cls,
        root: Path,
        dimension: int,
        expected_embedding_fingerprint: Optional[Dict[str, Any]],
    ) -> Tuple[Dict[int, str], Dict[int, int], TrustedVectorViewReport]:
        """筛出可信行，使校验用的全库映射在构建 FAISS 索引前释放。"""
        meta_path = root / "vectors_metadata.json"
        bin_path = root / "vectors.bin"
        ids_path = root / "vectors_ids.bin"
        if not meta_path.exists() or not bin_path.exists() or not ids_path.exists():
            raise VectorStoreIntegrityError(
                "旧向量只读视图缺少元数据或成对文件",
                error_code="legacy_view_files_missing",
                pair_aligned=False,
            )

        meta = _read_json_object(meta_path)
        schema_version = meta.get("schema_version", 1)
        if schema_version != 1 or isinstance(schema_version, bool):
            raise VectorStoreIntegrityError(
                f"旧向量只读视图仅支持 V1 元数据，当前版本为 {schema_version!r}",
                error_code="legacy_view_schema_unsupported",
            )

        stored_dimension = meta.get("dimension", dimension)
        dimension_status = "matched" if stored_dimension == dimension and not isinstance(stored_dimension, bool) else "mismatched"
        fingerprint_status = cls._fingerprint_status(
            meta.get("embedding_fingerprint"),
            expected_embedding_fingerprint,
        )
        if dimension_status != "matched" or fingerprint_status != "matched":
            raise VectorStoreIntegrityError(
                "旧向量的维度或 embedding 指纹无法可信验证",
                error_code="legacy_view_incompatible",
                pair_aligned=None,
                dimension_status=dimension_status,
                fingerprint_status=fingerprint_status,
            )

        vector_item_size = int(dimension) * 2
        vector_bytes = bin_path.stat().st_size
        id_bytes = ids_path.stat().st_size
        pair_aligned = (
            vector_bytes % vector_item_size == 0
            and id_bytes % 8 == 0
            and vector_bytes // vector_item_size == id_bytes // 8
        )
        if not pair_aligned:
            raise VectorStoreIntegrityError(
                "旧向量数据文件与 ID 文件未对齐",
                error_code="legacy_view_pair_misaligned",
                pair_aligned=False,
                dimension_status=dimension_status,
                fingerprint_status=fingerprint_status,
            )

        raw_hashes = meta.get("known_hashes", meta.get("ids", []))
        if not isinstance(raw_hashes, list) or any(
            not isinstance(hash_value, str) or not hash_value for hash_value in raw_hashes
        ):
            raise VectorStoreIntegrityError(
                "旧向量元数据的 ID 声明无效",
                error_code="legacy_view_metadata_invalid",
                pair_aligned=True,
                dimension_status=dimension_status,
                fingerprint_status=fingerprint_status,
            )

        raw_deleted_ids = meta.get("deleted_ids", [])
        if not isinstance(raw_deleted_ids, list) or any(
            not isinstance(int_id, int) or isinstance(int_id, bool) for int_id in raw_deleted_ids
        ):
            raise VectorStoreIntegrityError(
                "旧向量元数据的 deleted_ids 无效",
                error_code="legacy_view_metadata_invalid",
                pair_aligned=True,
                dimension_status=dimension_status,
                fingerprint_status=fingerprint_status,
            )
        deleted_ids = set(raw_deleted_ids)
        declared_owners: Dict[int, str] = {}
        ambiguous_declared_ids: Set[int] = set()
        for hash_value in raw_hashes:
            int_id = VectorStore._generate_id(hash_value)
            existing = declared_owners.get(int_id)
            if existing is not None and existing != hash_value:
                ambiguous_declared_ids.add(int_id)
            declared_owners[int_id] = hash_value

        raw_disk_ids = np.fromfile(ids_path, dtype=">i8")
        disk_counts = Counter(int(raw_id) for raw_id in raw_disk_ids)
        row_offsets: Dict[int, int] = {}
        for offset, raw_id in enumerate(raw_disk_ids):
            int_id = int(raw_id)
            if disk_counts[int_id] == 1:
                row_offsets[int_id] = offset

        trusted_owners = {
            int_id: hash_value
            for int_id, hash_value in declared_owners.items()
            if int_id not in ambiguous_declared_ids
            and int_id not in deleted_ids
            and disk_counts.get(int_id, 0) == 1
        }
        trusted_offsets = {int_id: row_offsets[int_id] for int_id in trusted_owners}
        expected_ids = Counter(VectorStore._generate_id(hash_value) for hash_value in raw_hashes)
        missing_count = sum((expected_ids - disk_counts).values())
        unexpected_count = sum((disk_counts - expected_ids).values())
        declared_count = len(raw_hashes)
        trusted_count = len(trusted_owners)
        report = TrustedVectorViewReport(
            trusted_count=trusted_count,
            declared_count=declared_count,
            disk_count=len(raw_disk_ids),
            missing_count=missing_count,
            unexpected_count=unexpected_count,
            coverage=(trusted_count / declared_count) if declared_count else 0.0,
            pair_aligned=True,
            dimension_status=dimension_status,
            fingerprint_status=fingerprint_status,
        )
        return trusted_owners, trusted_offsets, report

    def _load_index(self) -> "faiss.IndexIDMap2":
        index = faiss.IndexIDMap2(faiss.IndexFlatIP(self.dimension))
        if not self._row_offsets:
            return index
        vector_item_size = self.dimension * 2
        count = len(self._row_offsets)
        batch_size = min(count, max(1, VectorStore.REPLAY_BUFFER_BYTES // (self.dimension * 4 + 8)))
        vectors = np.empty((batch_size, self.dimension), dtype=np.float32)
        int_ids = np.empty(batch_size, dtype=np.int64)
        offsets = iter(self._row_offsets.items())
        with (self.data_dir / "vectors.bin").open("rb") as vector_file:
            for start in range(0, count, batch_size):
                rows = min(batch_size, count - start)
                # 沿用元数据的插入顺序，保留相似度相同时的检索次序。
                for i, (int_id, offset) in enumerate(islice(offsets, rows)):
                    vector_file.seek(offset * vector_item_size)
                    raw = vector_file.read(vector_item_size)
                    if len(raw) != vector_item_size:
                        raise VectorStoreIntegrityError(
                            f"读取可信旧向量时记录不完整: int_id={int_id}",
                            error_code="legacy_view_record_truncated",
                            pair_aligned=False,
                            dimension_status="matched",
                            fingerprint_status="matched",
                        )
                    vectors[i] = np.frombuffer(raw, dtype=np.float16)
                    int_ids[i] = int_id
                faiss.normalize_L2(vectors[:rows])
                index.add_with_ids(vectors[:rows], int_ids[:rows])
        return index

    def search(
        self,
        query: np.ndarray,
        k: int = 10,
        filter_deleted: bool = True,
        allowed_ids: Optional[Collection[str]] = None,
    ) -> Tuple[List[str], List[float]]:
        del filter_deleted
        allowed = None if allowed_ids is None else {str(value) for value in allowed_ids}
        if allowed is not None and not allowed:
            return [], []

        query_local = np.asarray(query, dtype=np.float32)
        if query_local.ndim == 1:
            query_local = query_local.reshape(1, -1)
        if query_local.shape != (1, self.dimension):
            raise ValueError(f"query embedding dimension mismatch: expected={self.dimension} got={query_local.shape}")
        if self._index.ntotal == 0:
            return [], []
        query_local = np.array(query_local, dtype=np.float32, order="C", copy=True)
        faiss.normalize_L2(query_local)
        if allowed is not None:
            with self._lock:
                scoped = _search_narrow_scope(self._index, query_local, k, allowed, self._known_hashes, ())[0]
                if scoped is not None:
                    return scoped
        requested_k = max(1, int(k))
        search_k = min(int(self._index.ntotal), requested_k)
        results: List[Tuple[str, float]] = []
        while True:
            with self._lock:
                scores, int_ids = self._index.search(query_local, search_k)
            results = []
            for int_id, score in zip(int_ids[0], scores[0], strict=True):
                hash_value = self._known_hashes.get(int(int_id))
                if hash_value is None or (allowed is not None and hash_value not in allowed):
                    continue
                results.append((hash_value, float(score)))
            if len(results) >= requested_k or search_k >= int(self._index.ntotal):
                break
            search_k = min(int(self._index.ntotal), max(search_k * 2, requested_k))
        results = results[:requested_k]
        return [item[0] for item in results], [item[1] for item in results]

    def iter_vectors_by_ids(
        self,
        ids: Sequence[str],
        *,
        batch_size: int = 1024,
    ) -> Iterator[Dict[str, np.ndarray]]:
        requested = {VectorStore._generate_id(str(item)): str(item) for item in ids if str(item)}
        pending: Dict[str, np.ndarray] = {}
        vector_item_size = self.dimension * 2
        with (self.data_dir / "vectors.bin").open("rb") as vector_file:
            for int_id, hash_value in requested.items():
                offset = self._row_offsets.get(int_id)
                if offset is None or self._known_hashes.get(int_id) != hash_value:
                    continue
                vector_file.seek(offset * vector_item_size)
                raw = vector_file.read(vector_item_size)
                if len(raw) != vector_item_size:
                    raise VectorStoreIntegrityError(
                        f"读取可信旧向量时记录不完整: int_id={int_id}",
                        error_code="legacy_view_record_truncated",
                        pair_aligned=False,
                    )
                vector = np.frombuffer(raw, dtype=np.float16).astype(np.float32)
                vector /= max(float(np.linalg.norm(vector)), 1e-12)
                pending[hash_value] = vector
                if len(pending) >= max(1, int(batch_size)):
                    yield pending
                    pending = {}
        if pending:
            yield pending

    def get_vectors(self, ids: Sequence[str]) -> Dict[str, np.ndarray]:
        return {key: vector for batch in self.iter_vectors_by_ids(ids) for key, vector in batch.items()}

    def has_data(self) -> bool:
        return bool(self._known_hashes)

    @property
    def num_vectors(self) -> int:
        return len(self._known_hashes)

    def __contains__(self, hash_value: str) -> bool:
        int_id = VectorStore._generate_id(str(hash_value or ""))
        return self._known_hashes.get(int_id) == hash_value

    @staticmethod
    def _read_only_error(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("可信旧向量视图为只读，禁止修改或持久化")

    add = save = delete = restore = clear = _read_only_error


_V1ValidHashes = Union[Collection[str], Callable[[], Collection[str]]]


def _read_json_object(path: Path) -> Dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict):
        raise TypeError(f"JSON 元数据必须是对象: {path}")
    return payload


def _write_json_object(path: Path, payload: Dict[str, Any]) -> None:
    with atomic_write(path, "w", encoding="utf-8") as handle:
        if isinstance(payload.get("known_hashes"), PackedHashSet):
            # 逐项写入原有 JSON 数组，避免保存时恢复百万个常驻字符串。
            handle.write("{\n")
            for index, key in enumerate(sorted(payload)):
                if index:
                    handle.write(",\n")
                handle.write(f"  {json.dumps(key, ensure_ascii=False)}: ")
                if key == "known_hashes":
                    handle.write("[")
                    names = payload[key]
                    base = iter(names.base)
                    first = True
                    # 基表只含小写十六进制字符，按块写入。其他字符串仍由 JSON 编码器转义。
                    for _ in range(0, len(names.base), 4096):
                        handle.write('\n    "' if first else ',\n    "')
                        handle.write('",\n    "'.join(islice(base, 4096)))
                        handle.write('"')
                        first = False
                    for name in names.extra:
                        handle.write("\n    " if first else ",\n    ")
                        handle.write(json.dumps(name, ensure_ascii=False))
                        first = False
                    handle.write("]" if first else "\n  ]")
                else:
                    json.dump(payload[key], handle, ensure_ascii=False, sort_keys=True, indent=2)
            handle.write("\n}\n")
            return
        json.dump(payload, handle, ensure_ascii=False, sort_keys=True, indent=2)
        handle.write("\n")


class VectorStore:
    """
    向量存储类 (SQ8 + Append-Only Disk)

    特性：
    - 索引: IndexIDMap2(IndexScalarQuantizer(QT_8bit))
    - 存储: float16 on-disk binary (vectors.bin)
    - 内存: 仅索引常驻 RAM (<512MB for 100k vectors)
    - ID: SHA1-based stable int64 IDs
    - 一致性: 强制 L2 Normalization (IP == Cosine)
    """

    # 默认训练触发阈值 (40 样本，过大可能导致小数据集不生效，过小可能量化退化)
    DEFAULT_MIN_TRAIN = 40
    # 强制训练样本量
    TRAIN_SIZE = 10000
    REPLAY_BUFFER_BYTES = 16 * 1024 * 1024
    # 储水池采样上限 (流式处理前 50k 数据)
    RESERVOIR_CAPACITY = 10000
    RESERVOIR_SAMPLE_SCOPE = 50000

    def __init__(
        self,
        dimension: int,
        quantization_type: QuantizationType = QuantizationType.INT8,
        index_type: str = "sq8",
        data_dir: Optional[Union[str, Path]] = None,
        use_mmap: bool = True,
        buffer_size: int = 1024,
        index_cache_mib: int = 0,
    ):
        if not HAS_FAISS:
            raise ImportError("Faiss 未安装，请安装: pip install faiss-cpu")

        self.dimension = dimension
        self.data_dir = Path(data_dir) if data_dir else None
        if self.data_dir:
            self.data_dir.mkdir(parents=True, exist_ok=True)
        if quantization_type != QuantizationType.INT8:
            raise ValueError(
                "vNext 仅支持 quantization_type=int8(SQ8)。 请更新配置并执行 scripts/release_vnext_migrate.py migrate。"
            )
        normalized_index_type = str(index_type or "sq8").strip().lower()
        if normalized_index_type not in {"sq8", "int8"}:
            raise ValueError(
                "vNext 仅支持 index_type=sq8。 请更新配置并执行 scripts/release_vnext_migrate.py migrate。"
            )
        self.quantization_type = QuantizationType.INT8
        self.index_type = "sq8"
        self.buffer_size = buffer_size
        self.index_cache_bytes = int(index_cache_mib) * 1024**2
        if self.index_cache_bytes < 0:
            raise ValueError("索引缓存预算不能为负")
        self.min_train_threshold = self.DEFAULT_MIN_TRAIN

        self._index: "Union[faiss.IndexIDMap2, WindowedSQ8]"
        self._saved_index_stamp: Optional[Tuple[int, int, int]] = None
        self._fingerprint_stamp: Optional[Tuple[int, int, int]] = None
        self._saved_fingerprint: Optional[Dict[str, Any]] = None
        self._init_index()

        self._is_trained = False
        self._vector_norm = "l2"

        # Fallback Index (Flat) - 用于在 SQ8 训练完成前提供检索能力
        # 必须使用 IndexIDMap2 以保证 ID 与主索引一致
        self._fallback_index: Optional[faiss.IndexIDMap2] = None
        self._init_fallback_index()

        self._known_hashes: Union[Set[str], PackedHashSet] = set()
        self._deleted_ids: Set[int] = set()
        self._known_hashes_revision = 0
        self._visibility_revision = 0
        self._cached_map_revision = -1
        self._cached_map: Union[Dict[int, str], _SortedOwners] = {}
        self._id_offsets: Union[Dict[int, int], _DiskIdOffsets] = {}
        self._id_offsets_count = -1

        self._reservoir_buffer: List[np.ndarray] = []
        self._seen_count_for_reservoir = 0

        self._write_buffer_vecs: List[np.ndarray] = []
        self._write_buffer_ids: List[int] = []

        self._total_added = 0
        self._total_deleted = 0
        self._bin_count = 0
        self._pinned_readers: Dict[BinaryIO, int] = {}

        # 外部投影任务用短事务保护同步向量变更。checkpoint 期间禁止自动压缩，
        # 失败时才能仅依赖上一份 metadata 提交和 append 尾部回滚恢复原状态。
        self._cleanup_checkpoint: Optional[Dict[str, Any]] = None
        self._cleanup_checkpoint_error: Optional[str] = None
        self._cleanup_compaction_deferred = False

        # 线程安全锁
        self._lock = threading.RLock()
        self._search_pressure_lock = threading.Lock()
        self._slow_searches = 0
        self._last_slow_search_at = -float("inf")

        logger.debug(f"向量存储实例已创建: dim={dimension}, mode=SQ8, data_dir={self.data_dir}")

    def _new_sq8_index(self) -> "Union[faiss.IndexIDMap2, WindowedSQ8]":
        if self.index_cache_bytes:
            return WindowedSQ8(self.dimension, self.index_cache_bytes, data_dir=self.data_dir)
        quantizer = faiss.IndexScalarQuantizer(
            self.dimension, faiss.ScalarQuantizer.QT_8bit, faiss.METRIC_INNER_PRODUCT
        )
        return faiss.IndexIDMap2(quantizer)

    def _read_trained_index(self, path: Path) -> "Union[faiss.IndexIDMap2, WindowedSQ8]":
        if self.index_cache_bytes:
            try:
                return WindowedSQ8.open(path, self.dimension, self.index_cache_bytes)
            except LegacyIndexFormat:
                logger.warning("旧版向量索引保留原生常驻加载方式，SQ8 缓存预算对该索引无效")
        return faiss.read_index(str(path))

    def _init_index(self):
        """初始化空的 Faiss 索引"""
        self._saved_index_stamp = None
        self._index = self._new_sq8_index()
        self._is_trained = False

    def _init_fallback_index(self):
        """初始化 Flat 回退索引"""
        flat_index = faiss.IndexFlatIP(self.dimension)
        self._fallback_index = faiss.IndexIDMap2(flat_index)
        logger.debug("Fallback index (Flat) initialized.")

    @staticmethod
    def _generate_id(key: str) -> int:
        """生成稳定的 int64 ID (SHA1 截断)"""
        h = hashlib.sha1(key.encode("utf-8")).digest()
        val = int.from_bytes(h[:8], byteorder="big", signed=False)
        return val & 0x7FFFFFFFFFFFFFFF

    @property
    def _bin_path(self) -> Path:
        return self.data_dir / "vectors.bin"

    @property
    def _ids_bin_path(self) -> Path:
        return self.data_dir / "vectors_ids.bin"

    @property
    def _append_journal_path(self) -> Path:
        return self.data_dir / "vectors_append.json"

    @property
    def _compaction_journal_path(self) -> Path:
        return self.data_dir / "vectors_compaction.json"

    @property
    def _bin_backup_path(self) -> Path:
        return self.data_dir / "vectors.bin.compaction.bak"

    @property
    def _ids_backup_path(self) -> Path:
        return self.data_dir / "vectors_ids.bin.compaction.bak"

    @property
    def _bin_recovery_tmp_path(self) -> Path:
        return self.data_dir / "vectors.bin.compaction.restore.tmp"

    @property
    def _ids_recovery_tmp_path(self) -> Path:
        return self.data_dir / "vectors_ids.bin.compaction.restore.tmp"

    def _invalidate_id_map(self, *, keep_for_append: bool = False) -> None:
        self._known_hashes_revision += 1
        if not keep_for_append:
            self._cached_map = {}

    def _invalidate_id_offsets(self) -> None:
        self._id_offsets = {}
        self._id_offsets_count = -1

    def _raise_if_cleanup_checkpoint_broken_unlocked(self) -> None:
        if self._cleanup_checkpoint_error is not None:
            raise RuntimeError(
                "向量清理 checkpoint 已损坏，当前实例禁止继续读写，"
                f"必须重建 VectorStore 实例: {self._cleanup_checkpoint_error}"
            )

    def _vector_pair_sizes_unlocked(self) -> Tuple[int, int]:
        """读取当前成对文件长度，并拒绝无日志的结构损坏。"""
        bin_exists = self._bin_path.exists()
        ids_exists = self._ids_bin_path.exists()
        if bin_exists != ids_exists:
            raise VectorStoreIntegrityError(
                "向量数据文件与 ID 文件必须成对存在",
                error_code="vector_pair_missing",
                pair_aligned=False,
            )
        if not bin_exists:
            return 0, 0

        vector_bytes = self._bin_path.stat().st_size
        id_bytes = self._ids_bin_path.stat().st_size
        vector_item_size = self.dimension * 2
        if vector_bytes % vector_item_size != 0 or id_bytes % 8 != 0:
            raise VectorStoreIntegrityError(
                "向量数据文件或 ID 文件存在不完整记录",
                error_code="vector_pair_truncated",
                pair_aligned=False,
                details={"vector_bytes": vector_bytes, "id_bytes": id_bytes},
            )
        if vector_bytes // vector_item_size != id_bytes // 8:
            raise VectorStoreIntegrityError(
                "向量数据文件与 ID 文件记录数不一致",
                error_code="vector_pair_count_mismatch",
                pair_aligned=False,
                dimension_status="matched",
                details={
                    "vector_records": vector_bytes // vector_item_size,
                    "id_records": id_bytes // 8,
                },
            )
        return vector_bytes, id_bytes

    def _clear_pair_state_unlocked(self) -> Tuple[int, int, int]:
        """按已提交元数据维度校验待清空 pair，支持跨维度重建。"""
        bin_exists = self._bin_path.exists()
        ids_exists = self._ids_bin_path.exists()
        if bin_exists != ids_exists:
            raise RuntimeError("向量数据文件与 ID 文件必须成对存在")
        if not bin_exists:
            return 0, 0, self.dimension

        vector_bytes = self._bin_path.stat().st_size
        id_bytes = self._ids_bin_path.stat().st_size
        meta_path = self.data_dir / "vectors_metadata.json"
        if not meta_path.exists():
            current_vector_bytes, current_id_bytes = self._vector_pair_sizes_unlocked()
            return current_vector_bytes, current_id_bytes, self.dimension

        meta = _read_json_object(meta_path)
        stored_dimension = meta.get("dimension")
        if (
            not isinstance(stored_dimension, int)
            or isinstance(stored_dimension, bool)
            or stored_dimension <= 0
        ):
            raise RuntimeError("向量元数据的 dimension 无效，拒绝清空")
        vector_item_size = stored_dimension * 2
        if (
            vector_bytes % vector_item_size != 0
            or id_bytes % 8 != 0
            or vector_bytes // vector_item_size != id_bytes // 8
        ):
            raise RuntimeError("待清空向量 pair 与已提交维度不一致")

        if meta.get("schema_version", 1) == 2:
            binary_commit = meta.get("binary_commit")
            if not isinstance(binary_commit, dict):
                raise RuntimeError("V2 向量元数据缺少 binary_commit，拒绝清空")
            if (
                binary_commit.get("vector_bytes") != vector_bytes
                or binary_commit.get("id_bytes") != id_bytes
            ):
                raise RuntimeError("待清空向量 pair 与已提交长度不一致")
        return vector_bytes, id_bytes, stored_dimension

    def _read_append_journal_unlocked(self) -> Optional[Dict[str, Any]]:
        if not self._append_journal_path.exists():
            return None
        journal = _read_json_object(self._append_journal_path)
        required_fields = {
            "transaction_id",
            "base_vector_bytes",
            "base_id_bytes",
            "target_vector_bytes",
            "target_id_bytes",
        }
        missing_fields = required_fields.difference(journal)
        if missing_fields:
            raise RuntimeError(f"向量追加日志缺少字段: {sorted(missing_fields)}")

        transaction_id = journal["transaction_id"]
        if not isinstance(transaction_id, str) or not transaction_id:
            raise RuntimeError("向量追加日志的 transaction_id 无效")
        numeric_fields = required_fields - {"transaction_id"}
        for field in numeric_fields:
            value = journal[field]
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise RuntimeError(f"向量追加日志的 {field} 无效")

        base_vector_bytes = int(journal["base_vector_bytes"])
        base_id_bytes = int(journal["base_id_bytes"])
        target_vector_bytes = int(journal["target_vector_bytes"])
        target_id_bytes = int(journal["target_id_bytes"])
        vector_item_size = self.dimension * 2
        if (
            base_vector_bytes % vector_item_size != 0
            or target_vector_bytes % vector_item_size != 0
            or base_id_bytes % 8 != 0
            or target_id_bytes % 8 != 0
            or base_vector_bytes // vector_item_size != base_id_bytes // 8
            or target_vector_bytes // vector_item_size != target_id_bytes // 8
            or target_vector_bytes < base_vector_bytes
            or target_id_bytes < base_id_bytes
        ):
            raise RuntimeError("向量追加日志的成对文件长度无效")
        return journal

    @staticmethod
    def _metadata_commits_append(meta: Dict[str, Any], journal: Dict[str, Any]) -> bool:
        commit = meta.get("binary_commit")
        if not isinstance(commit, dict):
            return False
        return (
            commit.get("transaction_id") == journal["transaction_id"]
            and commit.get("vector_bytes") == journal["target_vector_bytes"]
            and commit.get("id_bytes") == journal["target_id_bytes"]
        )

    @staticmethod
    def _sync_append(path: Path, payload: bytes) -> None:
        with path.open("ab") as handle:
            written = handle.write(payload)
            if written != len(payload):
                raise OSError(f"文件追加不完整: {path}, {written}/{len(payload)}")
            handle.flush()
            os.fsync(handle.fileno())

    def _truncate_and_sync(self, path: Path, size: int) -> None:
        if not path.exists():
            if size != 0:
                raise RuntimeError(f"待回滚文件不存在: {path}")
            path.touch()
        current = path.stat()
        current_size = current.st_size
        if current_size < size:
            raise RuntimeError(f"待回滚文件小于已提交长度: {path}, {current_size} < {size}")
        # 尚未提交的尾部也可能已被话题构建读到。仅在回滚会截断这些行时替换文件，
        # 让正在读取的旧句柄继续指向原内容；普通追加失败仍直接截断本批尾部。
        if any(size < limit and os.path.samestat(current, os.fstat(reader.fileno()))
               for reader, limit in self._pinned_readers.items()):
            temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.rollback")
            try:
                with path.open("rb") as source, temporary.open("xb") as target:
                    remaining = size
                    while remaining:
                        block = source.read(min(remaining, 1024**2))
                        if not block:
                            raise RuntimeError(f"回滚过程中向量文件提前结束: {path}")
                        target.write(block)
                        remaining -= len(block)
                    target.flush()
                    os.fsync(target.fileno())
                replace_file(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
            return
        with path.open("r+b") as handle:
            handle.truncate(size)
            handle.flush()
            os.fsync(handle.fileno())

    def _rollback_append_tail_unlocked(
        self,
        journal: Dict[str, Any],
        *,
        vector_bytes: int,
        id_bytes: int,
    ) -> None:
        target_vector_bytes = int(journal["target_vector_bytes"])
        target_id_bytes = int(journal["target_id_bytes"])
        actual_vector_bytes = self._bin_path.stat().st_size if self._bin_path.exists() else 0
        actual_id_bytes = self._ids_bin_path.stat().st_size if self._ids_bin_path.exists() else 0
        if actual_vector_bytes > target_vector_bytes or actual_id_bytes > target_id_bytes:
            raise RuntimeError("向量追加文件超出日志目标长度，拒绝截断")
        if actual_vector_bytes < vector_bytes or actual_id_bytes < id_bytes:
            raise RuntimeError("向量追加文件小于已提交基线，拒绝截断")
        self._truncate_and_sync(self._bin_path, vector_bytes)
        self._truncate_and_sync(self._ids_bin_path, id_bytes)
        self._invalidate_id_offsets()

        if (
            vector_bytes == int(journal["base_vector_bytes"])
            and id_bytes == int(journal["base_id_bytes"])
        ):
            self._append_journal_path.unlink()
            return
        journal["target_vector_bytes"] = vector_bytes
        journal["target_id_bytes"] = id_bytes
        _write_json_object(self._append_journal_path, journal)

    def _recover_interrupted_append_unlocked(self) -> None:
        """以元数据原子替换为提交点，恢复被中断的成对追加。"""
        journal = self._read_append_journal_unlocked()
        if journal is None:
            return

        meta_path = self.data_dir / "vectors_metadata.json"
        meta = _read_json_object(meta_path) if meta_path.exists() else {}
        actual_vector_bytes = self._bin_path.stat().st_size if self._bin_path.exists() else 0
        actual_id_bytes = self._ids_bin_path.stat().st_size if self._ids_bin_path.exists() else 0
        target_vector_bytes = int(journal["target_vector_bytes"])
        target_id_bytes = int(journal["target_id_bytes"])
        if self._metadata_commits_append(meta, journal):
            if actual_vector_bytes != target_vector_bytes or actual_id_bytes != target_id_bytes:
                raise RuntimeError("向量追加已提交，但成对文件未达到提交长度")
            self._append_journal_path.unlink()
            return

        self._rollback_append_tail_unlocked(
            journal,
            vector_bytes=int(journal["base_vector_bytes"]),
            id_bytes=int(journal["base_id_bytes"]),
        )
        # save() 可能已把新索引替换到位，而元数据尚未提交。
        # 删除它可以强制 load() 按已回滚的二进制文件重建。
        (self.data_dir / "vectors.index").unlink(missing_ok=True)

    def _finalize_append_commit_unlocked(self) -> None:
        self._append_journal_path.unlink()

    def _read_compaction_journal_unlocked(self) -> Optional[Dict[str, Any]]:
        if not self._compaction_journal_path.exists():
            return None
        journal = _read_json_object(self._compaction_journal_path)
        required_fields = {
            "transaction_id",
            "base_vector_bytes",
            "base_id_bytes",
            "target_vector_bytes",
            "target_id_bytes",
        }
        missing_fields = required_fields.difference(journal)
        if missing_fields:
            raise RuntimeError(f"向量压缩日志缺少字段: {sorted(missing_fields)}")

        transaction_id = journal["transaction_id"]
        if not isinstance(transaction_id, str) or not transaction_id:
            raise RuntimeError("向量压缩日志的 transaction_id 无效")
        numeric_fields = required_fields - {"transaction_id"}
        for field in numeric_fields:
            value = journal[field]
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise RuntimeError(f"向量压缩日志的 {field} 无效")

        base_vector_bytes = int(journal["base_vector_bytes"])
        base_id_bytes = int(journal["base_id_bytes"])
        target_vector_bytes = int(journal["target_vector_bytes"])
        target_id_bytes = int(journal["target_id_bytes"])
        journal_dimension = journal.get("dimension", self.dimension)
        if (
            not isinstance(journal_dimension, int)
            or isinstance(journal_dimension, bool)
            or journal_dimension <= 0
        ):
            raise RuntimeError("向量压缩日志的 dimension 无效")
        vector_item_size = journal_dimension * 2
        if (
            base_vector_bytes % vector_item_size != 0
            or target_vector_bytes % vector_item_size != 0
            or base_id_bytes % 8 != 0
            or target_id_bytes % 8 != 0
            or base_vector_bytes // vector_item_size != base_id_bytes // 8
            or target_vector_bytes // vector_item_size != target_id_bytes // 8
        ):
            raise RuntimeError("向量压缩日志的成对文件长度无效")
        return journal

    @staticmethod
    def _copy_and_sync(source: Path, target: Path) -> None:
        with source.open("rb") as source_handle, target.open("wb") as target_handle:
            shutil.copyfileobj(source_handle, target_handle)
            target_handle.flush()
            os.fsync(target_handle.fileno())

    def _replace_compaction_recovery_pair_unlocked(self) -> None:
        # Windows 的 MoveFileEx 不能覆盖仍有共享删除句柄的文件，其他实例的读者不在本实例的登记表中。
        replace_file(self._bin_recovery_tmp_path, self._bin_path)
        replace_file(self._ids_recovery_tmp_path, self._ids_bin_path)

    def _restore_compaction_backup_unlocked(self, journal: Dict[str, Any]) -> None:
        """从不可变备份重建旧 pair，恢复中途再中断也可重入。"""
        base_vector_bytes = int(journal["base_vector_bytes"])
        base_id_bytes = int(journal["base_id_bytes"])
        journal_dimension = int(journal.get("dimension", self.dimension))
        if not self._bin_backup_path.exists() or not self._ids_backup_path.exists():
            raise RuntimeError("向量压缩被中断，且找不到成对备份")
        if (
            self._bin_backup_path.stat().st_size != base_vector_bytes
            or self._ids_backup_path.stat().st_size != base_id_bytes
            or not self._vector_pair_matches(
                self._bin_backup_path,
                self._ids_backup_path,
                expected_count=base_id_bytes // 8,
                dimension=journal_dimension,
            )
        ):
            raise RuntimeError("向量压缩备份与日志基线不一致")

        # 备份只读：每次恢复都重新生成临时 pair，不会因为第一次
        # os.replace 成功就消耗掉唯一备份。
        self._copy_and_sync(self._bin_backup_path, self._bin_recovery_tmp_path)
        self._copy_and_sync(self._ids_backup_path, self._ids_recovery_tmp_path)
        if not self._vector_pair_matches(
            self._bin_recovery_tmp_path,
            self._ids_recovery_tmp_path,
            expected_count=base_id_bytes // 8,
            dimension=journal_dimension,
        ):
            raise RuntimeError("向量压缩恢复临时文件不一致")

        self._replace_compaction_recovery_pair_unlocked()
        if (
            self._bin_path.stat().st_size != base_vector_bytes
            or self._ids_bin_path.stat().st_size != base_id_bytes
            or not self._vector_pair_matches(
                self._bin_path,
                self._ids_bin_path,
                expected_count=base_id_bytes // 8,
                dimension=journal_dimension,
            )
        ):
            raise RuntimeError("向量压缩备份恢复后校验失败")

        self._invalidate_id_offsets()

    def _finalize_compaction_transaction_unlocked(self) -> None:
        self._compaction_journal_path.unlink()
        self._bin_backup_path.unlink(missing_ok=True)
        self._ids_backup_path.unlink(missing_ok=True)

    def _finalize_compaction_commit_unlocked(self) -> None:
        self._finalize_compaction_transaction_unlocked()

    def _vector_pair_matches(
        self,
        bin_path: Path,
        ids_path: Path,
        *,
        expected_count: Optional[int] = None,
        dimension: Optional[int] = None,
    ) -> bool:
        if not bin_path.exists() or not ids_path.exists():
            return False
        vector_item_size = int(dimension if dimension is not None else self.dimension) * 2
        bin_size = bin_path.stat().st_size
        ids_size = ids_path.stat().st_size
        if bin_size % vector_item_size != 0 or ids_size % 8 != 0:
            return False
        vector_count = bin_size // vector_item_size
        id_count = ids_size // 8
        return vector_count == id_count and (expected_count is None or vector_count == expected_count)

    def _recover_interrupted_compaction_unlocked(self) -> None:
        """根据 canonical metadata 提交代际完成或回滚压缩。"""
        journal = self._read_compaction_journal_unlocked()
        if journal is None:
            return
        self._invalidate_id_offsets()

        meta_path = self.data_dir / "vectors_metadata.json"
        meta = _read_json_object(meta_path) if meta_path.exists() else {}
        target_vector_bytes = int(journal["target_vector_bytes"])
        target_id_bytes = int(journal["target_id_bytes"])
        if self._metadata_commits_append(meta, journal):
            actual_vector_bytes = self._bin_path.stat().st_size if self._bin_path.exists() else 0
            actual_id_bytes = self._ids_bin_path.stat().st_size if self._ids_bin_path.exists() else 0
            if actual_vector_bytes != target_vector_bytes or actual_id_bytes != target_id_bytes:
                raise RuntimeError("向量压缩已提交，但成对文件未达到提交长度")
            self._finalize_compaction_commit_unlocked()
            return

        self._restore_compaction_backup_unlocked(journal)
        # canonical index 可能已替换，但 canonical metadata 尚未提交。
        # 回滚 pair 后删除该索引，由 load() 按旧 pair 和 tombstone 重建。
        (self.data_dir / "vectors.index").unlink(missing_ok=True)
        journal_dimension = int(journal.get("dimension", self.dimension))
        if journal.get("purpose") == "v1_reconciliation":
            self._reset_empty_runtime_unlocked()
        elif journal_dimension == self.dimension:
            self._reload_runtime_after_compaction_rollback_unlocked()
        else:
            logger.warning(
                "已恢复跨维度清空前的向量 pair；当前实例维度不同，跳过运行时回放: "
                f"stored={journal_dimension}, current={self.dimension}"
            )
        # journal 和只读备份必须保留到 pair、索引、metadata 和运行时状态
        # 全部恢复成功。任意一步失败时，下一次均可从同一基线重入。
        self._finalize_compaction_transaction_unlocked()

    def _reload_runtime_after_compaction_rollback_unlocked(self) -> None:
        """根据压缩前已提交的 metadata 和已恢复 pair 重建同一实例。"""
        if self._write_buffer_ids or self._write_buffer_vecs:
            raise RuntimeError("向量压缩回滚时存在未提交写缓冲，拒绝覆盖运行时状态")

        vector_bytes, id_bytes = self._vector_pair_sizes_unlocked()
        meta_path = self.data_dir / "vectors_metadata.json"
        if not meta_path.exists():
            raise RuntimeError("向量压缩回滚后缺少基线元数据")
        meta = self._validate_or_migrate_vector_metadata_unlocked(
            meta_path,
            _read_json_object(meta_path),
            vector_bytes=vector_bytes,
            id_bytes=id_bytes,
        )

        raw_known_hashes = meta.get("known_hashes")
        raw_deleted_ids = meta.get("deleted_ids", [])
        if not isinstance(raw_known_hashes, list) or any(
            not isinstance(hash_value, str) or not hash_value for hash_value in raw_known_hashes
        ):
            raise RuntimeError("向量压缩基线元数据的 known_hashes 无效")
        if not isinstance(raw_deleted_ids, list) or any(
            not isinstance(int_id, int) or isinstance(int_id, bool) for int_id in raw_deleted_ids
        ):
            raise RuntimeError("向量压缩基线元数据的 deleted_ids 无效")

        expected_disk_ids = Counter(self._generate_id(hash_value) for hash_value in raw_known_hashes)
        actual_disk_ids = self._disk_id_multiset_unlocked()
        if expected_disk_ids != actual_disk_ids:
            missing_count = sum((expected_disk_ids - actual_disk_ids).values())
            unexpected_count = sum((actual_disk_ids - expected_disk_ids).values())
            raise RuntimeError(
                "向量压缩基线元数据与恢复 pair 不一致: "
                f"missing={missing_count}, unexpected={unexpected_count}"
            )

        self._known_hashes = set(raw_known_hashes)
        self._deleted_ids = set(raw_deleted_ids)
        self._bin_count = vector_bytes // (self.dimension * 2)
        self._vector_norm = "l2"
        self._invalidate_id_map()
        self._invalidate_id_offsets()

        metadata_is_trained = bool(meta.get("is_trained", False))
        self._init_index()
        self._init_fallback_index()
        if metadata_is_trained:
            self._rebuild_loaded_index_unlocked()
        elif self._bin_count > 0:
            self._bootstrap_fallback_from_disk_unlocked()
            if self._faiss_id_multiset(self._fallback_index) != self._expected_active_id_multiset_unlocked():
                raise RuntimeError("向量压缩回滚后 fallback 索引与基线元数据不一致")

    @property
    def _int_to_str_map(self) -> Mapping[int, str]:
        """按需从已知哈希构建易失的 ID 反查表。"""
        # 反查表读取频繁，且依赖可变的 _known_hashes；版本号可以识别等量替换。
        if self._cached_map_revision != self._known_hashes_revision:
            with self._lock:  # 在锁内重建缓存
                if self._cached_map_revision != self._known_hashes_revision:
                    if self.index_cache_bytes:
                        if isinstance(self._known_hashes, set):
                            self._known_hashes = PackedHashSet.build(self._known_hashes)
                        elif len(self._known_hashes.extra) >= max(8192, len(self._known_hashes.base) // 8):
                            self._known_hashes = self._known_hashes.merged(frozenset())
                        self._cached_map = _SortedOwners(self._known_hashes)
                    else:
                        self._cached_map = {self._generate_id(k): k for k in self._known_hashes}
                    self._cached_map_revision = self._known_hashes_revision
        return self._cached_map

    def packed_hash_rows(self) -> Optional[PackedHashRows]:
        """获取已排序的只读基表，查询时不为非紧凑索引复制哈希字典。"""
        with self._lock:
            return self._known_hashes.base if isinstance(self._known_hashes, PackedHashSet) else None

    def snapshot_hash_references(self, *, compact: bool = False) -> Union[Dict[str, str], PackedHashRows]:
        """为其他索引临时提供相同字符串的引用，不表示向量是否可用。"""
        # 只在锁内复制引用，建表和后续 SQLite 扫描都不占用向量读写锁。
        with self._lock:
            if compact and isinstance(self._known_hashes, PackedHashSet):
                return self._known_hashes.base
            keys = list(self._known_hashes)
        return {key: key for key in keys if type(key) is str}

    def vector_source_version(self) -> Tuple[int, ...]:
        """标记构建期间的成员和文件变更，包括删除再恢复同一 ID 的情况。"""
        with self._lock:
            self._raise_if_cleanup_checkpoint_broken_unlocked()
            self._flush_write_buffer_unlocked()
            version = [self._known_hashes_revision, self._visibility_revision, self._bin_count]
            for path in (self._ids_bin_path, self._bin_path):
                try:
                    info = path.stat()
                except FileNotFoundError:
                    version.extend((-1, -1, -1))
                else:
                    version.extend((info.st_ino, info.st_size, info.st_mtime_ns))
            return tuple(version)

    def vector_source_digest(self) -> str:
        """为跨进程复用计算原始向量、行号和可见成员的摘要。调用方在前后核对版本。"""
        digest = hashlib.sha256()
        with ExitStack() as files:
            with self._lock:
                self._raise_if_cleanup_checkpoint_broken_unlocked()
                self._flush_write_buffer_unlocked()
                vector_bytes, id_bytes = self._vector_pair_sizes_unlocked()
                keys = (
                    self._known_hashes.ordered()
                    if isinstance(self._known_hashes, PackedHashSet) else list(self._known_hashes)
                )
                deleted = list(self._deleted_ids)
                header = (self.dimension, self._bin_count, vector_bytes, id_bytes, len(self._known_hashes), len(deleted))
                digest.update(json.dumps(header).encode())
                sources = []
                if vector_bytes:
                    sources = [files.enter_context(path.open("rb")) for path in (self._ids_bin_path, self._bin_path)]

            if isinstance(keys, list):
                keys.sort()
            for key in keys:
                encoded = key.encode("utf-8")
                digest.update(len(encoded).to_bytes(8, "big"))
                digest.update(encoded)
            del keys
            deleted.sort()
            for int_id in deleted:
                digest.update(int(int_id).to_bytes(8, "big", signed=True))
            del deleted
            for source in sources:
                while chunk := source.read(1024 * 1024):
                    digest.update(chunk)
        return digest.hexdigest()

    def _expected_active_id_multiset_unlocked(self) -> Counter[int]:
        owners: Dict[int, str] = {}
        active_ids: List[int] = []
        for hash_value in self._known_hashes:
            int_id = self._generate_id(hash_value)
            if int_id in self._deleted_ids:
                continue
            owner = owners.get(int_id)
            if owner is not None and owner != hash_value:
                raise RuntimeError(f"向量 int64 ID 冲突: {owner} / {hash_value}")
            owners[int_id] = hash_value
            active_ids.append(int_id)
        return Counter(active_ids)

    @staticmethod
    def _faiss_id_multiset(index: Any) -> Counter[int]:
        raw_ids = index.labels if isinstance(index, WindowedSQ8) else faiss.vector_to_array(index.id_map)
        if len(raw_ids) != int(index.ntotal):
            raise RuntimeError("Faiss IndexIDMap2 的 id_map 长度与 ntotal 不一致")
        return Counter(int(raw_id) for raw_id in raw_ids)

    def _loaded_index_matches_metadata_unlocked(self) -> bool:
        if isinstance(self._index, WindowedSQ8):
            # 复用元数据校验时计算的哈希和排序，首个查询无需再处理百万条字符串。
            owners = _SortedOwners(self._known_hashes)
            expected = owners.sorted_ids
            if len(owners) != len(self._known_hashes):
                # 已删除的冲突 ID 不参与活跃集合校验。
                known_ids = (self._generate_id(key) for key in self._known_hashes)
                expected = np.fromiter((key for key in known_ids if key not in self._deleted_ids), dtype=np.int64)
                expected.sort()
                if np.any(expected[1:] == expected[:-1]):
                    raise RuntimeError("向量元数据存在重复的 int64 ID")
            elif self._deleted_ids:
                expected = expected[np.fromiter(
                    (key not in self._deleted_ids for key in expected), dtype=bool, count=len(expected),
                )]
            actual = self._index.labels.copy()
            actual.sort()
            if not np.array_equal(actual, expected):
                return False
            self._cached_map = owners
            self._cached_map_revision = self._known_hashes_revision
            return True
        if not isinstance(self._index, faiss.IndexIDMap2):
            return False
        return self._faiss_id_multiset(self._index) == self._expected_active_id_multiset_unlocked()

    def _rebuild_loaded_index_unlocked(self) -> None:
        """从已校验的 pair 按 tombstone 重建索引，并反向校验 ID 多重集。"""
        self._init_index()
        self._init_fallback_index()
        if self._bin_count > 0:
            self._force_train_small_data()
        actual_ids = self._faiss_id_multiset(self._index)
        expected_ids = self._expected_active_id_multiset_unlocked()
        if actual_ids != expected_ids:
            missing_count = sum((expected_ids - actual_ids).values())
            unexpected_count = sum((actual_ids - expected_ids).values())
            raise RuntimeError(
                "向量索引按成对文件重建后仍与元数据不一致: "
                f"missing={missing_count}, unexpected={unexpected_count}"
            )

    def _disk_id_multiset_unlocked(self) -> Counter[int]:
        if not self._ids_bin_path.exists():
            return Counter()
        return Counter(int(raw_id) for raw_id in np.fromfile(self._ids_bin_path, dtype=">i8"))

    @staticmethod
    def _file_sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            while chunk := handle.read(1024 * 1024):
                digest.update(chunk)
        return digest.hexdigest()

    def _reconcile_vector_metadata_v1_unlocked(
        self,
        meta_path: Path,
        meta: Dict[str, Any],
        *,
        raw_known_hashes: List[str],
        deleted_ids: Set[int],
        valid_hashes: Collection[str],
        evidence_root: Path,
        vector_bytes: int,
        id_bytes: int,
        expected_embedding_fingerprint: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """依据当前活动资源重写可证明归属的 V1 pair，并保留排除证据。"""

        raw_disk_ids = np.fromfile(self._ids_bin_path, dtype=">i8")
        disk_counts = Counter(int(raw_id) for raw_id in raw_disk_ids)
        valid_candidates: Dict[int, List[str]] = {}
        for hash_value in sorted({str(item) for item in valid_hashes if str(item)}):
            valid_candidates.setdefault(self._generate_id(hash_value), []).append(hash_value)
        declared_candidates: Dict[int, List[str]] = {}
        for hash_value in raw_known_hashes:
            declared_candidates.setdefault(self._generate_id(hash_value), []).append(hash_value)

        accepted_rows: List[int] = []
        accepted_hashes: List[str] = []
        preserved: List[str] = []
        recovered_tail: List[str] = []
        excluded: List[Dict[str, Any]] = []
        for row_index, raw_id in enumerate(raw_disk_ids):
            int_id = int(raw_id)
            valid_owners = valid_candidates.get(int_id, [])
            declared_owners = declared_candidates.get(int_id, [])
            reasons: List[str] = []
            if disk_counts[int_id] > 1:
                reasons.append("duplicate_disk_id")
            if int_id in deleted_ids:
                reasons.append("tombstoned")
            if len(valid_owners) > 1:
                reasons.append("active_id_collision")
            if len(declared_owners) > 1:
                reasons.append("metadata_id_collision")
            if not valid_owners:
                reasons.append("unresolved_orphan")
            elif declared_owners and declared_owners[0] != valid_owners[0]:
                reasons.append("metadata_active_collision")

            if reasons:
                excluded.append(
                    {
                        "row": row_index,
                        "int64_id": int_id,
                        "reasons": reasons,
                        "declared_hashes": declared_owners,
                        "active_hashes": valid_owners,
                    }
                )
                continue

            active_hash = valid_owners[0]
            accepted_rows.append(row_index)
            accepted_hashes.append(active_hash)
            if declared_owners:
                preserved.append(active_hash)
            else:
                recovered_tail.append(active_hash)

        accepted_hash_set = set(accepted_hashes)
        valid_hash_set = {hash_value for owners in valid_candidates.values() for hash_value in owners}
        missing = sorted(valid_hash_set - accepted_hash_set)
        operation_id = f"{time.time_ns()}-{uuid.uuid4().hex[:12]}"
        evidence_dir = Path(evidence_root) / operation_id
        evidence_dir.mkdir(parents=True, exist_ok=False)
        evidence_path = evidence_dir / "excluded_vectors.npz"
        evidence_tmp_path = evidence_dir / "excluded_vectors.npz.tmp"
        excluded_rows = np.asarray([item["row"] for item in excluded], dtype=np.int64)
        if len(raw_disk_ids) > 0:
            source_vectors = np.memmap(
                self._bin_path,
                dtype=np.float16,
                mode="r",
                shape=(len(raw_disk_ids), self.dimension),
            )
            excluded_vectors = np.asarray(source_vectors[excluded_rows], dtype=np.float16).copy()
            del source_vectors
        else:
            excluded_vectors = np.empty((0, self.dimension), dtype=np.float16)
        with evidence_tmp_path.open("wb") as handle:
            np.savez_compressed(
                handle,
                row_indices=excluded_rows,
                int64_ids=raw_disk_ids[excluded_rows],
                vectors=excluded_vectors,
            )
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(evidence_tmp_path, evidence_path)

        report: Dict[str, Any] = {
            "version": 1,
            "operation_id": operation_id,
            "status": "prepared",
            "store_path": str(self.data_dir),
            "dimension": self.dimension,
            "dtype": "float16",
            "source_checksums": {
                "vectors.bin": self._file_sha256(self._bin_path),
                "vectors_ids.bin": self._file_sha256(self._ids_bin_path),
            },
            "evidence_file": evidence_path.name,
            "preserved": sorted(preserved),
            "recovered_tail": sorted(recovered_tail),
            "missing_requires_explicit_rebuild": missing,
            "excluded": excluded,
            "counts": {
                "source_rows": len(raw_disk_ids),
                "accepted_rows": len(accepted_rows),
                "excluded_rows": len(excluded),
                "missing": len(missing),
            },
        }
        report_path = evidence_dir / "report.json"
        _write_json_object(report_path, report)

        tmp_bin = self.data_dir / "vectors.bin.tmp"
        tmp_ids = self.data_dir / "vectors_ids.bin.tmp"
        tmp_bin.unlink(missing_ok=True)
        tmp_ids.unlink(missing_ok=True)
        accepted_row_set = set(accepted_rows)
        vector_item_size = self.dimension * 2
        chunk_size = 10_000
        with self._bin_path.open("rb") as source_vectors, tmp_bin.open("wb") as target_vectors, tmp_ids.open(
            "wb"
        ) as target_ids:
            row_start = 0
            while vector_payload := source_vectors.read(chunk_size * vector_item_size):
                batch_vectors = np.frombuffer(vector_payload, dtype=np.float16).reshape(-1, self.dimension)
                row_end = row_start + len(batch_vectors)
                keep_mask = np.fromiter(
                    (row_index in accepted_row_set for row_index in range(row_start, row_end)),
                    dtype=np.bool_,
                    count=len(batch_vectors),
                )
                if np.any(keep_mask):
                    target_vectors.write(batch_vectors[keep_mask].tobytes())
                    target_ids.write(raw_disk_ids[row_start:row_end][keep_mask].astype(">i8").tobytes())
                row_start = row_end
            target_vectors.flush()
            os.fsync(target_vectors.fileno())
            target_ids.flush()
            os.fsync(target_ids.fileno())

        accepted_count = len(accepted_rows)
        if not self._vector_pair_matches(tmp_bin, tmp_ids, expected_count=accepted_count):
            raise RuntimeError("V1 对账临时 pair 校验失败")

        self._bin_backup_path.unlink(missing_ok=True)
        self._ids_backup_path.unlink(missing_ok=True)
        self._copy_and_sync(self._bin_path, self._bin_backup_path)
        self._copy_and_sync(self._ids_bin_path, self._ids_backup_path)
        transaction_id = f"v1-reconciliation-{uuid.uuid4().hex}"
        _write_json_object(
            self._compaction_journal_path,
            {
                "version": 2,
                "purpose": "v1_reconciliation",
                "transaction_id": transaction_id,
                "dimension": self.dimension,
                "base_vector_bytes": vector_bytes,
                "base_id_bytes": id_bytes,
                "target_vector_bytes": tmp_bin.stat().st_size,
                "target_id_bytes": tmp_ids.stat().st_size,
            },
        )
        try:
            replace_file(tmp_bin, self._bin_path)
            replace_file(tmp_ids, self._ids_bin_path)
            if not self._vector_pair_matches(
                self._bin_path,
                self._ids_bin_path,
                expected_count=accepted_count,
            ):
                raise RuntimeError("V1 对账 pair 切换后校验失败")

            self._known_hashes = set(accepted_hashes)
            self._deleted_ids.clear()
            self._bin_count = accepted_count
            self._invalidate_id_map()
            self._invalidate_id_offsets()
            self._init_index()
            self._init_fallback_index()
            if accepted_count > 0:
                self._force_train_small_data_unlocked()
            self.save(embedding_fingerprint=expected_embedding_fingerprint)
            if not self._is_trained:
                (self.data_dir / "vectors.index").unlink(missing_ok=True)
        except Exception:
            if self._compaction_journal_path.exists():
                self._recover_interrupted_compaction_unlocked()
            raise

        report["status"] = "completed"
        report["completed_at"] = time.time()
        try:
            _write_json_object(report_path, report)
        except Exception as exc:
            logger.error(f"V1 对账已提交，但更新证据报告失败: {exc}")
        return _read_json_object(meta_path)

    def _migrate_vector_metadata_v1_unlocked(
        self,
        meta_path: Path,
        meta: Dict[str, Any],
        *,
        vector_bytes: int,
        id_bytes: int,
        expected_embedding_fingerprint: Optional[Dict[str, Any]] = None,
        valid_hashes: Optional[Collection[str]] = None,
        evidence_root: Optional[Path] = None,
    ) -> Dict[str, Any]:
        """V1 默认严格升级；运行时可提供当前活动资源执行一次性对账。"""
        raw_known_hashes = meta.get("known_hashes", meta.get("ids", []))
        if not isinstance(raw_known_hashes, list) or any(
            not isinstance(hash_value, str) or not hash_value for hash_value in raw_known_hashes
        ):
            raise VectorStoreIntegrityError(
                "V1 向量元数据的 known_hashes 无效，拒绝升级",
                error_code="v1_metadata_invalid",
                pair_aligned=True,
            )
        expected_ids = Counter(self._generate_id(hash_value) for hash_value in raw_known_hashes)
        if valid_hashes is None and len(expected_ids) != len(raw_known_hashes):
            raise VectorStoreIntegrityError(
                "V1 向量元数据存在重复哈希或 int64 ID 冲突，拒绝升级",
                error_code="v1_metadata_id_collision",
                pair_aligned=True,
            )

        metadata_dimension = meta.get("dimension", self.dimension)
        dimension_status = (
            "matched"
            if metadata_dimension == self.dimension and not isinstance(metadata_dimension, bool)
            else "mismatched"
        )
        fingerprint_status = ReadOnlyVectorStoreView._fingerprint_status(
            meta.get("embedding_fingerprint"),
            expected_embedding_fingerprint,
        )
        if dimension_status != "matched":
            raise VectorStoreIntegrityError(
                f"V1 向量维度与当前实例不一致: {metadata_dimension!r} != {self.dimension}",
                error_code="v1_dimension_mismatch",
                pair_aligned=True,
                dimension_status=dimension_status,
                fingerprint_status=fingerprint_status,
                details={
                    "stored_dimension": metadata_dimension,
                    "expected_dimension": self.dimension,
                },
            )
        if expected_embedding_fingerprint is not None and fingerprint_status != "matched":
            raise VectorStoreIntegrityError(
                "V1 向量 embedding 指纹无法可信验证",
                error_code=(
                    "v1_fingerprint_missing"
                    if fingerprint_status == "missing"
                    else "v1_fingerprint_mismatch"
                ),
                pair_aligned=True,
                dimension_status=dimension_status,
                fingerprint_status=fingerprint_status,
            )

        raw_deleted_ids = meta.get("deleted_ids", [])
        if not isinstance(raw_deleted_ids, list) or any(
            not isinstance(int_id, int) or isinstance(int_id, bool) for int_id in raw_deleted_ids
        ):
            raise VectorStoreIntegrityError(
                "V1 向量元数据的 deleted_ids 无效，拒绝升级",
                error_code="v1_tombstone_invalid",
                pair_aligned=True,
                dimension_status=dimension_status,
                fingerprint_status=fingerprint_status,
            )
        deleted_ids = set(raw_deleted_ids)
        if valid_hashes is None and not deleted_ids.issubset(expected_ids):
            raise VectorStoreIntegrityError(
                "V1 向量元数据存在无对应向量的 tombstone，拒绝升级",
                error_code="v1_tombstone_orphaned",
                pair_aligned=True,
                dimension_status=dimension_status,
                fingerprint_status=fingerprint_status,
            )

        if valid_hashes is not None:
            if evidence_root is None:
                raise ValueError("V1 对账必须提供只读证据目录")
            return self._reconcile_vector_metadata_v1_unlocked(
                meta_path,
                meta,
                raw_known_hashes=raw_known_hashes,
                deleted_ids=deleted_ids,
                valid_hashes=valid_hashes,
                evidence_root=evidence_root,
                vector_bytes=vector_bytes,
                id_bytes=id_bytes,
                expected_embedding_fingerprint=expected_embedding_fingerprint,
            )

        actual_ids = self._disk_id_multiset_unlocked()
        if actual_ids != expected_ids:
            missing_count = sum((expected_ids - actual_ids).values())
            unexpected_count = sum((actual_ids - expected_ids).values())
            raise VectorStoreIntegrityError(
                "V1 向量元数据与成对文件不一致，拒绝升级: "
                f"missing={missing_count}, unexpected={unexpected_count}",
                error_code="v1_id_set_mismatch",
                missing_count=missing_count,
                unexpected_count=unexpected_count,
                pair_aligned=True,
                dimension_status=dimension_status,
                fingerprint_status=fingerprint_status,
                details={"data_dir": str(self.data_dir)},
            )

        self._known_hashes = set(raw_known_hashes)
        self._deleted_ids = deleted_ids
        self._invalidate_id_map()
        self._is_trained = bool(meta.get("is_trained", False))
        self._vector_norm = "l2"

        migrated_meta = dict(meta)
        migrated_meta["known_hashes"] = list(raw_known_hashes)
        migrated_meta["deleted_ids"] = list(deleted_ids)
        migrated_meta["dimension"] = self.dimension
        migrated_meta["is_trained"] = self._is_trained
        migrated_meta["vector_norm"] = "l2"
        migrated_meta["schema_version"] = 2
        migrated_meta["binary_commit"] = {
            "transaction_id": f"metadata-v1-migration-{uuid.uuid4().hex}",
            "vector_bytes": vector_bytes,
            "id_bytes": id_bytes,
        }
        _write_json_object(meta_path, migrated_meta)
        return migrated_meta

    def _validate_or_migrate_vector_metadata_unlocked(
        self,
        meta_path: Path,
        meta: Dict[str, Any],
        *,
        vector_bytes: int,
        id_bytes: int,
        expected_embedding_fingerprint: Optional[Dict[str, Any]] = None,
        v1_valid_hashes: Optional[_V1ValidHashes] = None,
        v1_evidence_root: Optional[Path] = None,
    ) -> Dict[str, Any]:
        schema_version = meta.get("schema_version", 1)
        if schema_version == 1 and not isinstance(schema_version, bool):
            return self._migrate_vector_metadata_v1_unlocked(
                meta_path,
                meta,
                vector_bytes=vector_bytes,
                id_bytes=id_bytes,
                expected_embedding_fingerprint=expected_embedding_fingerprint,
                # 只有旧格式对账才需要扫描元数据表。V2 校验只依赖提交记录和文件对。
                valid_hashes=v1_valid_hashes() if callable(v1_valid_hashes) else v1_valid_hashes,
                evidence_root=v1_evidence_root,
            )
        if schema_version != 2 or isinstance(schema_version, bool):
            raise RuntimeError(f"不支持的向量元数据版本: {schema_version!r}")

        metadata_dimension = meta.get("dimension")
        dimension_status = (
            "matched"
            if metadata_dimension == self.dimension and not isinstance(metadata_dimension, bool)
            else "mismatched"
        )
        fingerprint_status = ReadOnlyVectorStoreView._fingerprint_status(
            meta.get("embedding_fingerprint"),
            expected_embedding_fingerprint,
        )
        if dimension_status != "matched":
            raise VectorStoreIntegrityError(
                f"V2 向量维度与当前实例不一致: {metadata_dimension!r} != {self.dimension}",
                error_code="v2_dimension_mismatch",
                pair_aligned=True,
                dimension_status=dimension_status,
                fingerprint_status=fingerprint_status,
                details={
                    "stored_dimension": metadata_dimension,
                    "expected_dimension": self.dimension,
                },
            )
        if expected_embedding_fingerprint is not None and fingerprint_status != "matched":
            raise VectorStoreIntegrityError(
                "V2 向量 embedding 指纹无法可信验证",
                error_code=(
                    "v2_fingerprint_missing"
                    if fingerprint_status == "missing"
                    else "v2_fingerprint_mismatch"
                ),
                pair_aligned=True,
                dimension_status=dimension_status,
                fingerprint_status=fingerprint_status,
            )

        binary_commit = meta.get("binary_commit")
        if not isinstance(binary_commit, dict):
            raise VectorStoreIntegrityError(
                "V2 向量元数据缺少 binary_commit",
                error_code="v2_commit_invalid",
                pair_aligned=True,
                dimension_status=dimension_status,
                fingerprint_status=fingerprint_status,
            )
        transaction_id = binary_commit.get("transaction_id")
        if transaction_id is not None and (not isinstance(transaction_id, str) or not transaction_id):
            raise VectorStoreIntegrityError(
                "V2 向量元数据的 transaction_id 无效",
                error_code="v2_commit_invalid",
                pair_aligned=True,
                dimension_status=dimension_status,
                fingerprint_status=fingerprint_status,
            )
        committed_vector_bytes = binary_commit.get("vector_bytes")
        committed_id_bytes = binary_commit.get("id_bytes")
        if (
            not isinstance(committed_vector_bytes, int)
            or isinstance(committed_vector_bytes, bool)
            or not isinstance(committed_id_bytes, int)
            or isinstance(committed_id_bytes, bool)
            or committed_vector_bytes != vector_bytes
            or committed_id_bytes != id_bytes
        ):
            raise VectorStoreIntegrityError(
                "V2 向量元数据提交长度与成对文件不一致: "
                f"metadata=({committed_vector_bytes}, {committed_id_bytes}), "
                f"pair=({vector_bytes}, {id_bytes})",
                error_code="v2_commit_mismatch",
                pair_aligned=True,
                dimension_status=dimension_status,
                fingerprint_status=fingerprint_status,
                details={
                    "committed_vector_bytes": committed_vector_bytes,
                    "committed_id_bytes": committed_id_bytes,
                    "vector_bytes": vector_bytes,
                    "id_bytes": id_bytes,
                },
            )
        return meta

    def add(self, vectors: np.ndarray, ids: List[str]) -> int:
        with self._lock:
            self._raise_if_cleanup_checkpoint_broken_unlocked()
            vector_array = np.asarray(vectors)
            if vector_array.ndim != 2:
                raise ValueError(f"vectors must have shape (N, D), got {tuple(vector_array.shape)}")
            if vector_array.shape[0] != len(ids):
                raise ValueError(f"Vector/ID count mismatch: {vector_array.shape[0]} vs {len(ids)}")
            if vector_array.shape[1] != self.dimension:
                raise ValueError(f"Dimension mismatch: {vector_array.shape[1]} vs {self.dimension}")
            if any(not isinstance(str_id, str) or not str_id for str_id in ids):
                raise ValueError("Vector IDs must be non-empty strings")
            if len(set(ids)) != len(ids):
                raise ValueError("Vector IDs must be unique within one add batch")

            vector_array = np.array(vector_array, dtype=np.float32, order="C", copy=True)
            if not np.all(np.isfinite(vector_array)):
                raise ValueError("vectors contain non-finite values")
            vector_norms = np.linalg.norm(vector_array, axis=1)
            if np.any(vector_norms <= 1e-12):
                raise ValueError("vectors contain zero-norm rows")
            faiss.normalize_L2(vector_array)

            tombstoned_ids = [
                str_id
                for str_id in ids
                if str_id in self._known_hashes and self._generate_id(str_id) in self._deleted_ids
            ]
            if tombstoned_ids:
                raise ValueError(
                    f"{len(tombstoned_ids)} 个向量 ID 已被删除，请先调用 restore() 恢复"
                )

            pending = [
                (str_id, vector_array[index], self._generate_id(str_id))
                for index, str_id in enumerate(ids)
                if str_id not in self._known_hashes
            ]
            if not pending:
                return 0

            processed_str_ids = [str_id for str_id, _, _ in pending]
            processed_vecs = [vector for _, vector, _ in pending]
            processed_int_ids = [int_id for _, _, int_id in pending]

            batch_vecs = np.array(processed_vecs, dtype=np.float32)
            batch_ids = np.array(processed_int_ids, dtype=np.int64)

            self._write_buffer_vecs.append(batch_vecs)
            self._write_buffer_ids.extend(processed_int_ids)
            map_was_current = (
                self._cached_map_revision == self._known_hashes_revision
                and len(self._cached_map) == len(self._known_hashes)
                and not (isinstance(self._cached_map, _SortedOwners) and self._cached_map.needs_merge)
            )
            self._known_hashes.update(processed_str_ids)
            self._invalidate_id_map(keep_for_append=map_was_current)
            if map_was_current and len(set(processed_int_ids)) == len(processed_int_ids) and not any(
                int_id in self._cached_map for int_id in processed_int_ids
            ):
                self._cached_map.update(zip(processed_int_ids, processed_str_ids, strict=True))
                self._cached_map_revision = self._known_hashes_revision

            if len(self._write_buffer_ids) >= self.buffer_size:
                self._flush_write_buffer_unlocked()

            if not self._is_trained:
                # 未训练阶段由 flush 统一写入回退索引。这里提前写入会导致
                # 同一批向量在后续 search/save 刷新缓冲区时重复入索引。
                self._update_reservoir(batch_vecs)
                # 这里的 TRAIN_SIZE 取默认 10k，或者根据当前数据量动态判断
                if len(self._reservoir_buffer) >= 10000:
                    logger.info("训练样本达到上限，开始训练...")
                    # 本批写入已接收；自动训练失败时仍可通过 Flat 查询并在之后重试。
                    try:
                        self._train_and_replay_unlocked()
                    except Exception:
                        logger.exception("SQ8 自动训练失败，向量仍由 Flat 索引提供检索")

            self._total_added += len(batch_ids)
            return len(batch_ids)

    def _flush_write_buffer(self):
        with self._lock:
            self._flush_write_buffer_unlocked()

    def _flush_write_buffer_unlocked(self):
        if not self._write_buffer_vecs:
            return

        batch_vecs = np.concatenate(self._write_buffer_vecs, axis=0)
        batch_ids = np.array(self._write_buffer_ids, dtype=np.int64)
        vecs_fp16 = batch_vecs.astype(np.float16)
        vector_bytes = vecs_fp16.tobytes()
        ids_bytes = batch_ids.astype(">i8").tobytes()

        journal = self._read_append_journal_unlocked()
        if journal is None:
            current_vector_bytes, current_id_bytes = self._vector_pair_sizes_unlocked()
            journal = {
                "version": 1,
                "transaction_id": uuid.uuid4().hex,
                "base_vector_bytes": current_vector_bytes,
                "base_id_bytes": current_id_bytes,
                "target_vector_bytes": current_vector_bytes,
                "target_id_bytes": current_id_bytes,
            }
        else:
            current_vector_bytes = self._bin_path.stat().st_size if self._bin_path.exists() else 0
            current_id_bytes = self._ids_bin_path.stat().st_size if self._ids_bin_path.exists() else 0
            if (
                current_vector_bytes != int(journal["target_vector_bytes"])
                or current_id_bytes != int(journal["target_id_bytes"])
            ):
                raise RuntimeError("上一次向量追加未完成，请重启并执行 load() 恢复")

            meta_path = self.data_dir / "vectors_metadata.json"
            meta = _read_json_object(meta_path) if meta_path.exists() else {}
            if self._metadata_commits_append(meta, journal):
                # 元数据已成为上一笔追加的持久化提交记录。
                # 即使上一次日志删除被中断，也不能继续沿用其基线。
                self._append_journal_path.unlink()
                journal = {
                    "version": 1,
                    "transaction_id": uuid.uuid4().hex,
                    "base_vector_bytes": current_vector_bytes,
                    "base_id_bytes": current_id_bytes,
                    "target_vector_bytes": current_vector_bytes,
                    "target_id_bytes": current_id_bytes,
                }

        journal["target_vector_bytes"] = current_vector_bytes + len(vector_bytes)
        journal["target_id_bytes"] = current_id_bytes + len(ids_bytes)
        _write_json_object(self._append_journal_path, journal)

        try:
            self._sync_append(self._bin_path, vector_bytes)
            self._sync_append(self._ids_bin_path, ids_bytes)

            if self._is_trained and self._index.is_trained:
                self._saved_index_stamp = None
                self._index.add_with_ids(batch_vecs, batch_ids)
            else:
                # 即使在 flush 时，如果未训练，也要同步到 fallback
                self._fallback_index.add_with_ids(batch_vecs, batch_ids)
        except Exception:
            # 普通进程内异常会精确回滚当前批次，缓冲区保留供调用方重试。
            # BaseException 代表进程级中断，留给 load() 按持久化日志恢复。
            self._rollback_append_tail_unlocked(
                journal,
                vector_bytes=current_vector_bytes,
                id_bytes=current_id_bytes,
            )
            if self._index.ntotal > 0:
                self._index.remove_ids(batch_ids)
            if self._fallback_index.ntotal > 0:
                self._fallback_index.remove_ids(batch_ids)
            raise

        self._bin_count += len(batch_ids)
        self._invalidate_id_offsets()

        self._write_buffer_vecs.clear()
        self._write_buffer_ids.clear()

    def _update_reservoir(self, vectors: np.ndarray):
        for vec in vectors:
            self._seen_count_for_reservoir += 1
            if len(self._reservoir_buffer) < self.RESERVOIR_CAPACITY:
                self._reservoir_buffer.append(vec)
            else:
                if self._seen_count_for_reservoir <= self.RESERVOIR_SAMPLE_SCOPE:
                    r = random.randint(0, self._seen_count_for_reservoir - 1)
                    if r < self.RESERVOIR_CAPACITY:
                        self._reservoir_buffer[r] = vec

    def _train_and_replay(self):
        with self._lock:
            self._train_and_replay_unlocked()

    def _train_and_replay_unlocked(self, train_data: Optional[np.ndarray] = None) -> None:
        if train_data is None:
            if not self._reservoir_buffer:
                logger.warning("No training data available.")
                return
            train_data = np.array(self._reservoir_buffer, dtype=np.float32)
        logger.info(f"Training Index with {len(train_data)} samples...")

        candidate = self._new_sq8_index()
        candidate.train(train_data)
        del train_data

        logger.info("Replaying data from disk to populate index...")
        self._replay_vectors_to_index(candidate)
        # 写缓冲仍按原顺序在下次 flush 时以 FP32 加入 SQ8，校验时一并计入尚未落盘的活跃 ID。
        known_ids = (self._generate_id(key) for key in self._known_hashes)
        expected = np.fromiter((key for key in known_ids if key not in self._deleted_ids), dtype=np.int64)
        actual = candidate.labels.copy() if isinstance(candidate, WindowedSQ8) else faiss.vector_to_array(candidate.id_map)
        if self._write_buffer_ids:
            pending = (key for key in self._write_buffer_ids if key not in self._deleted_ids)
            actual = np.concatenate((actual, np.fromiter(pending, dtype=np.int64)))
        actual.sort()
        expected.sort()
        if not np.array_equal(actual, expected) or np.any(actual[1:] == actual[:-1]):
            raise RuntimeError(
                f"SQ8 回放的活跃 ID 与元数据不一致: indexed={len(actual)}, expected={len(expected)}"
            )

        # 持锁发布完整索引；重新创建空 Flat，使旧索引占用的底层容量可以释放。
        self._init_fallback_index()
        self._index = candidate
        self._saved_index_stamp = None
        self._is_trained = True
        self._reservoir_buffer.clear()
        logger.info(f"SQ8 回放完成，已切换 {candidate.ntotal} 个活跃向量")

    def _replay_vectors_to_index(self, index: "Union[faiss.IndexIDMap2, WindowedSQ8]") -> None:
        """从持久化的 FP16 与 ID 文件回放所有未删除的向量。"""
        if not self._bin_path.exists() or not self._ids_bin_path.exists():
            return

        vec_item_size = self.dimension * 2
        id_item_size = 8
        # 含删除项时，布尔筛选最多再分配一份 FP32 矩阵和一份 ID 数组。
        has_deletions = bool(self._deleted_ids)
        bytes_per_row = self.dimension * (10 if has_deletions else 6) + (33 if has_deletions else 16)
        chunk_size = min(10000, max(1, self.REPLAY_BUFFER_BYTES // bytes_per_row))

        with open(self._bin_path, "rb") as f_vec, open(self._ids_bin_path, "rb") as f_id:
            while True:
                vec_data = f_vec.read(chunk_size * vec_item_size)
                id_data = f_id.read(chunk_size * id_item_size)

                if len(vec_data) * id_item_size != len(id_data) * vec_item_size:
                    raise RuntimeError("回放时向量与 ID 文件的行数不一致")
                if not vec_data:
                    break

                batch_fp32 = np.frombuffer(vec_data, dtype=np.float16).reshape(-1, self.dimension).astype(np.float32)
                faiss.normalize_L2(batch_fp32)

                batch_ids = np.frombuffer(id_data, dtype=">i8").astype(np.int64)

                if has_deletions:
                    valid_mask = np.fromiter(
                        (id_ not in self._deleted_ids for id_ in batch_ids), dtype=np.bool_, count=len(batch_ids)
                    )
                    if not valid_mask.all():
                        batch_fp32 = batch_fp32[valid_mask]
                        batch_ids = batch_ids[valid_mask]
                    del valid_mask

                if len(batch_ids) > 0:
                    index.add_with_ids(batch_fp32, batch_ids)
                del vec_data, id_data, batch_fp32, batch_ids

    def has_search_pressure(self, now: float, window: float) -> bool:
        with self._search_pressure_lock:
            return self._slow_searches > 0 or now - self._last_slow_search_at < window

    @contextmanager
    def _search_lock(self) -> Iterator[None]:
        if self._lock.acquire(timeout=0.05):
            try:
                yield
            finally:
                self._lock.release()
            return

        # 等锁超过 50 ms 时立即通知调度器，长时间写盘期间也能观测到尚未返回的检索。
        with self._search_pressure_lock:
            self._slow_searches += 1
        try:
            with self._lock:
                yield
        finally:
            with self._search_pressure_lock:
                self._slow_searches -= 1
                self._last_slow_search_at = time.monotonic()

    def search(
        self,
        query: np.ndarray,
        k: int = 10,
        filter_deleted: bool = True,
        allowed_ids: Optional[Collection[str]] = None,
    ) -> Tuple[List[str], List[float]]:
        query_local = np.array(query, dtype=np.float32, order="C", copy=True)
        if query_local.ndim == 1:
            got_dim = int(query_local.shape[0])
            query_local = query_local.reshape(1, -1)
        elif query_local.ndim == 2:
            if query_local.shape[0] != 1:
                raise ValueError(f"query embedding must have shape (D,) or (1, D), got {tuple(query_local.shape)}")
            got_dim = int(query_local.shape[1])
        else:
            raise ValueError(f"query embedding must have shape (D,) or (1, D), got {tuple(query_local.shape)}")

        if got_dim != self.dimension:
            raise ValueError(f"query embedding dimension mismatch: expected={self.dimension} got={got_dim}")
        return self._search_rows(query_local, k, filter_deleted, allowed_ids)[0]

    def search_batch(
        self, queries: np.ndarray, k: int = 10, filter_deleted: bool = True,
        allowed_ids: Optional[Collection[str]] = None,
    ) -> List[SearchResult]:
        """同一检索范围的多条消息共享一次分块读取，逐行保留原有排名规则。"""
        matrix = np.array(queries, dtype=np.float32, order="C", copy=True)
        if matrix.ndim != 2 or matrix.shape[1] != self.dimension:
            raise ValueError(f"query embeddings must have shape (N, {self.dimension}), got {matrix.shape}")
        return self._search_rows(matrix, k, filter_deleted, allowed_ids)

    def _search_rows(
        self, query_local: np.ndarray, k: int, filter_deleted: bool, allowed_ids: Optional[Collection[str]],
    ) -> List[SearchResult]:
        if not np.all(np.isfinite(query_local)):
            raise ValueError("query embedding contains non-finite values")

        allowed = None if allowed_ids is None else {str(value) for value in allowed_ids}
        output: List[SearchResult] = [([], []) for _ in query_local]
        if not len(query_local) or (allowed is not None and not allowed):
            return output

        faiss.normalize_L2(query_local)

        # 查询路径仅负责检索，不在此触发训练/回放。
        # 训练/回放前置到 warmup_index()，并由插件启动阶段触发。
        # Faiss 索引在并发 search 下可能出现阻塞，这里串行化检索调用保证稳定性。
        with self._search_lock():
            self._raise_if_cleanup_checkpoint_broken_unlocked()
            self._flush_write_buffer_unlocked()
            index = self._index if (self._is_trained and self._index.ntotal > 0) else self._fallback_index
            if index.ntotal == 0:
                logger.warning("Indices are empty. No data to search.")
                return output
            owners = self._int_to_str_map
            deleted: Collection[int] = self._deleted_ids if filter_deleted else ()
            requested_k = max(1, int(k))
            # 同批查询只扫描一次编码。分块索引内部限制单次排序规模，这里限制结果堆和查询副本。
            batch_size = 1
            if isinstance(index, WindowedSQ8):
                batch_size = max(1, min(256, 65536 // requested_k, 2 * 1024**2 // (self.dimension * 4)))
            pending: List[int] = []
            for start in range(0, len(query_local), batch_size):
                queries = query_local[start:start + batch_size]
                if allowed is None or len(owners) != len(self._known_hashes):
                    pending.extend(range(start, start + len(queries)))
                    continue
                scoped = _search_narrow_scope(index, queries, k, allowed, owners, deleted)
                for row, hits in enumerate(scoped, start):
                    if hits is None:
                        pending.append(row)
                    else:
                        output[row] = hits

            # 同分和大范围查询遵循原来的翻倍扩展规则，已满足数量的消息不参与下一轮。
            search_k = min(int(index.ntotal), requested_k * 2)
            while pending:
                group_size = min(batch_size, max(1, 65536 // search_k))
                incomplete: List[int] = []
                for start in range(0, len(pending), group_size):
                    rows = pending[start:start + group_size]
                    queries = query_local if len(rows) == len(query_local) else query_local[rows]
                    dists, ids = index.search(queries, search_k)
                    for row, row_ids, scores in zip(rows, ids, dists, strict=True):
                        results: List[Tuple[str, float]] = []
                        for id_val, score in zip(row_ids, scores, strict=True):
                            if id_val == -1 or id_val in deleted:
                                continue
                            str_id = owners.get(id_val)
                            if str_id is not None and (allowed is None or str_id in allowed):
                                results.append((str_id, float(score)))
                        if len(results) < requested_k and search_k < index.ntotal:
                            incomplete.append(row)
                            continue
                        results.sort(key=lambda x: x[1], reverse=True)
                        best = results[:requested_k]
                        output[row] = [r[0] for r in best], [r[1] for r in best]
                pending = incomplete
                search_k = min(int(index.ntotal), search_k * 2)
        return output

    def get_vectors(self, ids: Sequence[str]) -> Dict[str, np.ndarray]:
        """按字符串 ID 读取已持久化向量，用于无 embedding 的池间迁移。"""
        with self._lock:
            self._raise_if_cleanup_checkpoint_broken_unlocked()
        return {key: vector for batch in self.iter_vectors_by_ids(ids) for key, vector in batch.items()}

    def iter_vectors_by_ids(
        self,
        ids: Sequence[str],
        *,
        batch_size: int = 1024,
    ) -> Iterator[Dict[str, np.ndarray]]:
        """按字符串 ID 分批读取持久化向量，避免迁移时把全部向量集中留在内存。"""
        with self._lock:
            self._raise_if_cleanup_checkpoint_broken_unlocked()
        keys = dict.fromkeys(key for raw_id in ids if (key := str(raw_id or "").strip()))
        if not keys:
            return
        safe_batch_size = max(1, int(batch_size or 1024))
        result: Dict[str, np.ndarray] = {}
        with self._open_vector_selection(keys) as selection:
            del keys
            if selection is None:
                return
            vectors, dimension, _, blocks = selection
            for start, matches in blocks:
                for key, vector in self._read_matched_vectors(vectors, start, matches, dimension):
                    result[key] = vector
                    if len(result) == safe_batch_size:
                        yield result
                        result = {}
        if result:
            yield result

    @contextmanager
    def _pin_vector_reader(self, path: Path, limit: int) -> Iterator[BinaryIO]:
        """由调用者持锁注册读取范围，关闭文件前解除保护。"""
        reader = open(path, "rb", opener=open_shared_reader)
        self._pinned_readers[reader] = limit
        try:
            yield reader
        finally:
            with self._lock:
                del self._pinned_readers[reader]
                reader.close()

    @contextmanager
    def _open_vector_selection(
        self, keys: Collection[str], *, replay: bool = False,
    ) -> Iterator[Optional[Tuple[BinaryIO, int, int, _VectorBlocks]]]:
        """在锁内固定文件对、行数和可见 ID，扫描与归一化在锁外进行。"""
        with ExitStack() as files:
            with self._lock:
                self._raise_if_cleanup_checkpoint_broken_unlocked()
                self._flush_write_buffer_unlocked()
                requested: Dict[int, str] = {}
                select = None
                if (
                    replay and len(keys) >= max(4096, len(self._known_hashes) // 8)
                    and isinstance(self._known_hashes, PackedHashSet)
                ):
                    owners = self._int_to_str_map
                    if isinstance(owners, _SortedOwners) and len(owners) == len(self._known_hashes):
                        select = owners.snapshot_selector(self._deleted_ids)
                if select is None:
                    for key in keys:
                        if key in self._known_hashes:
                            int_id = self._generate_id(key)
                            if int_id not in self._deleted_ids:
                                requested[int_id] = key
                del keys
                count, dimension = self._bin_count, self.dimension
                available = (
                    (select is not None or bool(requested)) and self._bin_path.exists() and self._ids_bin_path.exists()
                )
                if available and replay:
                    vectors = files.enter_context(self._pin_vector_reader(self._bin_path, count * dimension * 2))
                    disk_ids = files.enter_context(self._pin_vector_reader(self._ids_bin_path, count * 8))
                elif available:
                    vectors = files.enter_context(self._bin_path.open("rb"))
                    disk_ids = files.enter_context(self._ids_bin_path.open("rb"))
            if not available:
                yield None
                return

            def blocks() -> _VectorBlocks:
                for start in range(0, count, _VECTOR_ID_BLOCK):
                    rows = min(_VECTOR_ID_BLOCK, count - start)
                    block_ids = np.fromfile(disk_ids, dtype=">i8", count=rows)
                    if block_ids.size != rows:
                        raise RuntimeError("向量 ID 文件长度与已提交的行数不符")
                    if select is not None:
                        matches = select(block_ids)
                    else:
                        matches = []
                        for position, int_id in enumerate(block_ids):
                            key = requested.pop(int(int_id), None)
                            if key is not None:
                                matches.append((position, key))
                    if matches:
                        yield start, matches
                    if select is None and not requested:
                        break
                requested.clear()

            yield vectors, dimension, count, blocks()

    @contextmanager
    def open_vector_replay(
        self, positions: Mapping[str, int],
    ) -> Iterator[Optional[Callable[[np.ndarray], None]]]:
        """固定本次构建的物理行到段落行映射。追加和压缩替换文件均不改变已打开的旧行。"""
        with self._open_vector_selection(positions, replay=True) as selection:
            if selection is None:
                yield None
                return
            vectors, dimension, count, blocks = selection
            disk_rows = np.full(count, -1, dtype=np.int32 if len(positions) <= 2**31 else np.int64)
            missing = np.ones(len(positions), dtype=bool)
            for start, matches in blocks:
                for offset, key in matches:
                    # 大库回读按磁盘行反查，缺少段落记录的孤立向量不进入求解矩阵。
                    row = positions.get(key)
                    if row is None:
                        continue
                    disk_rows[start + offset] = row
                    missing[row] = False
            if missing.all():
                yield None
                return

            def restore(out: np.ndarray) -> None:
                if out.shape != (len(positions), dimension) or out.dtype != np.float32:
                    raise ValueError("向量回读缓冲区形状或类型不匹配")
                out[missing] = 0
                for start in range(0, count, _VECTOR_ID_BLOCK):
                    rows = disk_rows[start:start + _VECTOR_ID_BLOCK]
                    selected = [(int(i), int(rows[i])) for i in np.flatnonzero(rows >= 0)]
                    if selected:
                        for idx, vector in self._read_matched_vectors(vectors, start, selected, dimension):
                            out[idx] = vector

            yield restore

    def _read_matched_vectors(
        self, vectors: BinaryIO, start: int, matches: List[Tuple[int, _RowKey]], dimension: int,
    ) -> Iterator[Tuple[_RowKey, np.ndarray]]:
        """稀疏命中只读目标行，密集范围分块顺序读，保持相同的磁盘访问顺序。"""
        row_bytes = dimension * np.dtype(np.float16).itemsize
        # FP16 读块、筛出的 FP16 行和 FP32 归一化数组，每维分别按 2、2、4 字节预算。
        read_rows = max(1, self.REPLAY_BUFFER_BYTES // (dimension * 8))
        first, last = matches[0][0], matches[-1][0]
        dense = last - first + 1 <= 4 * len(matches)
        if dense:
            vectors.seek((start + first) * row_bytes)
            starts = range(first, last + 1, read_rows)
        else:
            # 稀疏读取按命中数分组，远隔的行也能在同一缓冲区中归一化。
            starts = range(0, len(matches), read_rows)
        cursor = 0
        for left in starts:
            if dense:
                right = min(left + read_rows, last + 1)
                stop = bisect_left(matches, right, lo=cursor, key=itemgetter(0))
                matched = matches[cursor:stop]
                cursor = stop
                count = right - left
                block = np.frombuffer(vectors.read(count * row_bytes), dtype=np.float16).reshape(count, dimension)
                if not matched:
                    del block
                    continue
                selected = block if len(block) == len(matched) else block[[pos - left for pos, _ in matched]]
                del block
            else:
                matched = matches[left:left + read_rows]
                selected = np.empty((len(matched), dimension), dtype=np.float16)
                for row, (pos, _) in enumerate(matched):
                    vectors.seek((start + pos) * row_bytes)
                    selected[row] = np.frombuffer(vectors.read(row_bytes), dtype=np.float16).reshape(dimension)
            normalized = selected.astype(np.float32)
            del selected
            faiss.normalize_L2(normalized)
            for i, (_, key) in enumerate(matched):
                yield key, normalized[i].copy()
            del normalized

    def _get_vectors_chunk(self, requested_ids: Sequence[str]) -> Dict[str, np.ndarray]:
        """读取一批向量，调用方负责控制 batch 大小。"""
        if not requested_ids:
            return {}

        with self._lock:
            self._flush_write_buffer_unlocked()
            int_to_str: Dict[int, str] = {}
            for str_id in requested_ids:
                if str_id not in self._known_hashes:
                    continue
                int_id = self._generate_id(str_id)
                if int_id in self._deleted_ids:
                    continue
                int_to_str[int_id] = str_id

            if not int_to_str or not self._bin_path.exists() or not self._ids_bin_path.exists():
                return {}

            result: Dict[str, np.ndarray] = {}
            vec_item_size = self.dimension * 2
            id_item_size = 8
            chunk_size = 10000

            with open(self._bin_path, "rb") as f_vec, open(self._ids_bin_path, "rb") as f_id:
                while True:
                    vec_data = f_vec.read(chunk_size * vec_item_size)
                    id_data = f_id.read(chunk_size * id_item_size)
                    if not vec_data:
                        break

                    batch_fp16 = np.frombuffer(vec_data, dtype=np.float16).reshape(-1, self.dimension)
                    batch_fp32 = batch_fp16.astype(np.float32)
                    faiss.normalize_L2(batch_fp32)
                    batch_ids = np.frombuffer(id_data, dtype=">i8").astype(np.int64)

                    for index, int_id in enumerate(batch_ids):
                        key = int_to_str.get(int(int_id))
                        if key is None or key in result or int_id in self._deleted_ids:
                            continue
                        result[key] = np.array(batch_fp32[index], dtype=np.float32, copy=True)
                        if len(result) >= len(int_to_str):
                            return result

            return result

    def warmup_index(self, force_train: bool = True) -> Dict[str, Any]:
        """
        预热向量索引（训练/回放前置），避免首个线上查询触发重初始化。

        Args:
            force_train: 是否在满足阈值时强制训练 SQ8 索引

        Returns:
            预热状态摘要
        """
        with self._lock:
            self._raise_if_cleanup_checkpoint_broken_unlocked()
        started = time.perf_counter()
        logger.debug(f"metric.vector_index_prewarm_started=1 force_train={bool(force_train)}")

        try:
            with self._lock:
                self._raise_if_cleanup_checkpoint_broken_unlocked()
                self._flush_write_buffer()

                if self._bin_path.exists():
                    self._bin_count = self._bin_path.stat().st_size // (self.dimension * 2)
                else:
                    self._bin_count = 0

                min_train = max(1, int(self.min_train_threshold))
                needs_train = bool(force_train) and self._bin_count >= min_train and not self._is_trained
                needs_fallback_bootstrap = (
                    self._bin_count > 0
                    and self._fallback_index.ntotal == 0
                    and (not self._is_trained or self._index.ntotal == 0)
                    and not (needs_train and self.index_cache_bytes)
                )
                if needs_fallback_bootstrap:
                    self._bootstrap_fallback_from_disk()

                if needs_train:
                    self._force_train_small_data()

                duration_ms = (time.perf_counter() - started) * 1000.0
                summary = {
                    "ok": True,
                    "trained": bool(self._is_trained),
                    "index_ntotal": int(self._index.ntotal),
                    "fallback_ntotal": int(self._fallback_index.ntotal),
                    "bin_count": int(self._bin_count),
                    "duration_ms": duration_ms,
                    "error": None,
                }
        except Exception as e:
            duration_ms = (time.perf_counter() - started) * 1000.0
            summary = {
                "ok": False,
                "trained": bool(self._is_trained),
                "index_ntotal": int(self._index.ntotal) if self._index is not None else 0,
                "fallback_ntotal": int(self._fallback_index.ntotal) if self._fallback_index is not None else 0,
                "bin_count": int(getattr(self, "_bin_count", 0)),
                "duration_ms": duration_ms,
                "error": str(e),
            }
            logger.error(
                "metric.vector_index_prewarm_fail=1 "
                f"metric.vector_index_prewarm_duration_ms={duration_ms:.2f} "
                f"error={e}"
            )
            return summary

        logger.debug(
            "metric.vector_index_prewarm_success=1 "
            f"metric.vector_index_prewarm_duration_ms={summary['duration_ms']:.2f} "
            f"trained={summary['trained']} "
            f"index_ntotal={summary['index_ntotal']} "
            f"fallback_ntotal={summary['fallback_ntotal']} "
            f"bin_count={summary['bin_count']}"
        )
        return summary

    def _bootstrap_fallback_from_disk(self):
        with self._lock:
            self._bootstrap_fallback_from_disk_unlocked()

    def _bootstrap_fallback_from_disk_unlocked(self):
        """重启后自举：从磁盘 vectors.bin 加载数据到 fallback 索引"""
        if not self._bin_path.exists() or not self._ids_bin_path.exists():
            return

        logger.info("Replaying all disk vectors to fallback index...")
        candidate = faiss.IndexIDMap2(faiss.IndexFlatIP(self.dimension))
        self._replay_vectors_to_index(candidate)
        self._fallback_index = candidate
        logger.info(f"Fallback index self-bootstrapped with {self._fallback_index.ntotal} items.")

    def _force_train_small_data(self):
        with self._lock:
            self._force_train_small_data_unlocked()

    def _force_train_small_data_unlocked(self):
        logger.info("Forcing training on small dataset...")
        with self._bin_path.open("rb") as vector_file:
            samples = np.fromfile(vector_file, dtype=np.float16, count=self.TRAIN_SIZE * self.dimension)
        if samples.size:
            train_data = samples.reshape(-1, self.dimension).astype(np.float32)
            faiss.normalize_L2(train_data)
            self._train_and_replay_unlocked(train_data)

    def _ensure_id_offsets_unlocked(self) -> None:
        """建立磁盘 ID 到行号的唯一映射，供恢复任务随机读取。"""
        bin_exists = self._bin_path.exists()
        ids_exists = self._ids_bin_path.exists()
        if not bin_exists and not ids_exists:
            self._id_offsets = {}
            self._id_offsets_count = 0
            return
        if not self._vector_pair_matches(self._bin_path, self._ids_bin_path):
            raise RuntimeError("向量数据文件与 ID 文件不一致，拒绝恢复")

        count = self._ids_bin_path.stat().st_size // 8
        if self._id_offsets_count == count:
            return
        raw_ids = np.fromfile(self._ids_bin_path, dtype=">i8")
        if len(raw_ids) >= 4096:
            self._id_offsets = _DiskIdOffsets.build(raw_ids)
            self._id_offsets_count = len(raw_ids)
            return
        id_offsets: Dict[int, int] = {}
        for offset, raw_int_id in enumerate(raw_ids):
            int_id = int(raw_int_id)
            if int_id in id_offsets:
                raise RuntimeError(f"向量磁盘文件存在重复 int64 ID: {int_id}")
            id_offsets[int_id] = offset
        self._id_offsets = id_offsets
        self._id_offsets_count = len(raw_ids)

    def _read_persisted_vectors_unlocked(self, int_ids: Set[int]) -> Dict[int, np.ndarray]:
        """从成对二进制文件中读取指定 ID，包括已被 tombstone 的向量。"""
        if not int_ids:
            return {}
        self._ensure_id_offsets_unlocked()
        if not self._id_offsets:
            return {}

        result: Dict[int, np.ndarray] = {}
        vector_item_size = self.dimension * 2
        with open(self._bin_path, "rb") as vector_file:
            for int_id in int_ids:
                offset = self._id_offsets.get(int_id)
                if offset is None:
                    continue
                vector_file.seek(offset * vector_item_size)
                vector_data = vector_file.read(vector_item_size)
                if len(vector_data) != vector_item_size:
                    raise RuntimeError(f"向量数据读取不完整: int_id={int_id}")
                result[int_id] = np.frombuffer(vector_data, dtype=np.float16).astype(
                    np.float32,
                )
        return result

    def restore(self, ids: Sequence[str]) -> int:
        """恢复尚未被磁盘压缩清除的向量，不向 append-only 文件写入重复 ID。"""
        if any(not isinstance(str_id, str) or not str_id for str_id in ids):
            raise ValueError("Vector IDs must be non-empty strings")
        unique_ids = list(dict.fromkeys(ids))
        if not unique_ids:
            return 0

        with self._lock:
            self._raise_if_cleanup_checkpoint_broken_unlocked()
            self._flush_write_buffer_unlocked()
            int_to_str: Dict[int, str] = {}
            for str_id in unique_ids:
                int_id = self._generate_id(str_id)
                if str_id not in self._known_hashes or int_id not in self._deleted_ids:
                    continue
                colliding_id = int_to_str.get(int_id)
                if colliding_id is not None and colliding_id != str_id:
                    raise RuntimeError(f"向量 ID 冲突: {colliding_id} / {str_id}")
                int_to_str[int_id] = str_id
            if not int_to_str:
                return 0

            persisted = self._read_persisted_vectors_unlocked(set(int_to_str))
            if not persisted:
                return 0

            restored_int_ids = list(persisted)
            restored_vectors = np.asarray(
                [persisted[int_id] for int_id in restored_int_ids],
                dtype=np.float32,
            )
            faiss.normalize_L2(restored_vectors)
            restored_ids_array = np.asarray(restored_int_ids, dtype=np.int64)

            self._saved_index_stamp = None
            # 删除可能残留的索引项后再写回，保证每个 int64 ID 只有一个活动条目。
            if self._index.ntotal > 0:
                self._index.remove_ids(restored_ids_array)
            if self._fallback_index.ntotal > 0:
                self._fallback_index.remove_ids(restored_ids_array)
            try:
                if self._is_trained and self._index.is_trained:
                    self._index.add_with_ids(restored_vectors, restored_ids_array)
                else:
                    self._fallback_index.add_with_ids(restored_vectors, restored_ids_array)
            except Exception:
                # 写回失败时保持 tombstone，避免成员状态显示为已恢复。
                if self._index.ntotal > 0:
                    self._index.remove_ids(restored_ids_array)
                if self._fallback_index.ntotal > 0:
                    self._fallback_index.remove_ids(restored_ids_array)
                raise

            self._deleted_ids.difference_update(restored_int_ids)
            self._visibility_revision += 1
            return len(restored_int_ids)

    def is_tombstoned(self, hash_value: str) -> bool:
        """判断向量是否存在于持久化成员集中但当前已被删除。"""
        if not isinstance(hash_value, str) or not hash_value:
            raise ValueError("Vector ID must be a non-empty string")
        with self._lock:
            self._raise_if_cleanup_checkpoint_broken_unlocked()
            return (
                hash_value in self._known_hashes
                and self._generate_id(hash_value) in self._deleted_ids
            )

    def begin_cleanup_checkpoint(self) -> str:
        """锁定一个同步清理批次，并记录最后一次正式提交的恢复基线。"""
        self._lock.acquire()
        try:
            if self._cleanup_checkpoint_error is not None:
                raise RuntimeError(
                    f"向量清理 checkpoint 已损坏，必须重建 VectorStore 实例: {self._cleanup_checkpoint_error}"
                )
            if self._cleanup_checkpoint is not None:
                raise RuntimeError("同一向量池不允许嵌套 cleanup checkpoint")
            if self._write_buffer_vecs or self._write_buffer_ids:
                raise RuntimeError("cleanup checkpoint 前必须先提交向量写缓冲区")
            if self._append_journal_path.exists() or self._compaction_journal_path.exists():
                raise RuntimeError("cleanup checkpoint 前存在未完成的向量文件事务")

            vector_bytes, id_bytes = self._vector_pair_sizes_unlocked()
            meta_path = self.data_dir / "vectors_metadata.json"
            if not meta_path.exists():
                raise RuntimeError("cleanup checkpoint 缺少已提交的向量元数据")
            meta = self._validate_or_migrate_vector_metadata_unlocked(
                meta_path,
                _read_json_object(meta_path),
                vector_bytes=vector_bytes,
                id_bytes=id_bytes,
            )
            baseline_known_hashes = set(meta.get("known_hashes", []))
            baseline_deleted_ids = set(meta.get("deleted_ids", []))
            if baseline_known_hashes != self._known_hashes or baseline_deleted_ids != self._deleted_ids:
                raise RuntimeError("cleanup checkpoint 的内存成员集与已提交元数据不一致")

            checkpoint_token = uuid.uuid4().hex
            self._cleanup_checkpoint = {
                "token": checkpoint_token,
                "vector_bytes": vector_bytes,
                "id_bytes": id_bytes,
                "pair_existed": self._bin_path.exists(),
                "metadata": meta,
                "known_hashes": baseline_known_hashes,
                "deleted_ids": baseline_deleted_ids,
                "reservoir_buffer": [
                    np.array(vector, dtype=np.float32, copy=True)
                    for vector in self._reservoir_buffer
                ],
                "seen_count_for_reservoir": int(self._seen_count_for_reservoir),
                "total_added": int(self._total_added),
                "total_deleted": int(self._total_deleted),
            }
            self._cleanup_compaction_deferred = False
            return checkpoint_token
        except Exception:
            self._lock.release()
            raise

    def _require_cleanup_checkpoint_unlocked(self, checkpoint_token: str) -> Dict[str, Any]:
        checkpoint = self._cleanup_checkpoint
        if checkpoint is None:
            raise RuntimeError("当前没有活动的 cleanup checkpoint")
        if str(checkpoint.get("token", "")) != str(checkpoint_token or ""):
            raise RuntimeError("cleanup checkpoint token 不匹配")
        return checkpoint

    def commit_cleanup_checkpoint(self, checkpoint_token: str) -> None:
        """确认 checkpoint 内的变更已经由 save() 正式提交。"""
        self._require_cleanup_checkpoint_unlocked(checkpoint_token)
        if self._append_journal_path.exists() or self._compaction_journal_path.exists():
            raise RuntimeError("cleanup checkpoint 提交时仍有未完成的向量文件事务")
        vector_bytes, id_bytes = self._vector_pair_sizes_unlocked()
        meta_path = self.data_dir / "vectors_metadata.json"
        meta = self._validate_or_migrate_vector_metadata_unlocked(
            meta_path,
            _read_json_object(meta_path),
            vector_bytes=vector_bytes,
            id_bytes=id_bytes,
        )
        if set(meta.get("known_hashes", [])) != self._known_hashes:
            raise RuntimeError("cleanup checkpoint 提交后的 known_hashes 不一致")
        if set(meta.get("deleted_ids", [])) != self._deleted_ids:
            raise RuntimeError("cleanup checkpoint 提交后的 tombstone 不一致")
        self._cleanup_checkpoint = None
        # checkpoint 只延后本批次内的自动压缩；逻辑提交完成后清除一次性标志。
        # 后续普通删除仍会按当前 tombstone 比例重新触发压缩判定。
        self._cleanup_compaction_deferred = False
        self._lock.release()

    def rollback_cleanup_checkpoint(self, checkpoint_token: str) -> None:
        """回滚 append 尾部和内存索引，恢复 checkpoint 前的正式提交态。"""
        rollback_error: Optional[Exception] = None
        try:
            checkpoint = self._require_cleanup_checkpoint_unlocked(checkpoint_token)
            if self._compaction_journal_path.exists():
                raise RuntimeError("cleanup checkpoint 期间出现了不允许的向量压缩事务")

            vector_bytes = int(checkpoint["vector_bytes"])
            id_bytes = int(checkpoint["id_bytes"])
            self._truncate_and_sync(self._bin_path, vector_bytes)
            self._truncate_and_sync(self._ids_bin_path, id_bytes)
            if not bool(checkpoint["pair_existed"]):
                self._bin_path.unlink(missing_ok=True)
                self._ids_bin_path.unlink(missing_ok=True)
            self._append_journal_path.unlink(missing_ok=True)
            (self.data_dir / "vectors.index").unlink(missing_ok=True)
            _write_json_object(
                self.data_dir / "vectors_metadata.json",
                dict(checkpoint["metadata"]),
            )

            self._init_index()
            self._init_fallback_index()
            self._known_hashes.clear()
            self._deleted_ids.clear()
            self._invalidate_id_map()
            self._invalidate_id_offsets()
            self._write_buffer_vecs.clear()
            self._write_buffer_ids.clear()
            self._reservoir_buffer.clear()
            self._seen_count_for_reservoir = 0
            self._bin_count = 0
            self.load()
            warmup = self.warmup_index(force_train=False)
            if not bool(warmup.get("ok")):
                raise RuntimeError(f"cleanup checkpoint 回滚后索引预热失败: {warmup.get('error')}")

            self._reservoir_buffer = [
                np.array(vector, dtype=np.float32, copy=True)
                for vector in checkpoint["reservoir_buffer"]
            ]
            self._seen_count_for_reservoir = int(checkpoint["seen_count_for_reservoir"])
            self._total_added = int(checkpoint["total_added"])
            self._total_deleted = int(checkpoint["total_deleted"])
            if self._known_hashes != checkpoint["known_hashes"]:
                raise RuntimeError("cleanup checkpoint 回滚后的 known_hashes 不一致")
            if self._deleted_ids != checkpoint["deleted_ids"]:
                raise RuntimeError("cleanup checkpoint 回滚后的 tombstone 不一致")
            if self._write_buffer_vecs or self._write_buffer_ids:
                raise RuntimeError("cleanup checkpoint 回滚后残留向量写缓冲区")
            restored_vector_bytes, restored_id_bytes = self._vector_pair_sizes_unlocked()
            if restored_vector_bytes != vector_bytes or restored_id_bytes != id_bytes:
                raise RuntimeError("cleanup checkpoint 回滚后的成对文件长度不一致")
            self._cleanup_checkpoint = None
            self._cleanup_compaction_deferred = False
        except Exception as exc:
            rollback_error = exc
            self._cleanup_checkpoint_error = str(exc)
            self._cleanup_checkpoint = None
        finally:
            self._lock.release()
        if rollback_error is not None:
            raise RuntimeError("cleanup checkpoint 回滚失败") from rollback_error

    def delete(self, ids: List[str]) -> int:
        with self._lock:
            self._raise_if_cleanup_checkpoint_broken_unlocked()
            # 一批删除只遍历一次索引，保留其他行的物理顺序。
            removed = {self._generate_id(key) for key in ids if key in self._known_hashes}
            removed.difference_update(self._deleted_ids)
            count = len(removed)
            if removed:
                batch = np.fromiter(removed, dtype=np.int64, count=count)
                if self._index.is_trained:
                    self._saved_index_stamp = None
                    self._index.remove_ids(batch)
                # 同步从 fallback 移除
                if self._fallback_index.ntotal > 0:
                    self._fallback_index.remove_ids(batch)
                self._deleted_ids.update(removed)
                self._visibility_revision += 1
            self._total_deleted += count

            # 检查是否需要执行垃圾回收
            self._check_rebuild_needed()
            return count

    def _check_rebuild_needed(self):
        """检查是否需要执行垃圾回收重建。"""
        if self._bin_count == 0:
            return
        ratio = len(self._deleted_ids) / self._bin_count
        if ratio > 0.3 and len(self._deleted_ids) > 1000:
            if self._cleanup_checkpoint is not None:
                self._cleanup_compaction_deferred = True
                return
            logger.info(f"Triggering GC/Rebuild (deleted ratio: {ratio:.2f})")
            self.rebuild_index()

    def rebuild_index(self):
        """GC: 重建索引，压缩 bin 文件"""
        with self._lock:
            self._raise_if_cleanup_checkpoint_broken_unlocked()
            if self._cleanup_checkpoint is not None:
                raise RuntimeError("cleanup checkpoint 活动期间禁止手工压缩向量文件")
            self._rebuild_index_locked()

    def _rebuild_index_locked(self):
        """实际 GC 重建逻辑。"""
        logger.info("Starting Compaction (GC)...")

        self._recover_interrupted_compaction_unlocked()
        self._flush_write_buffer_unlocked()
        # 压缩会改写整个 pair，切换前无条件提交当前 append 和 tombstone。
        self.save()
        base_vector_bytes, base_id_bytes = self._vector_pair_sizes_unlocked()

        tmp_bin = self.data_dir / "vectors.bin.tmp"
        tmp_ids = self.data_dir / "vectors_ids.bin.tmp"

        vec_item_size = self.dimension * 2
        id_item_size = 8
        chunk_size = 10000

        new_count = 0

        # 1. 压缩数据文件（Compact Files）
        with (
            open(self._bin_path, "rb") as f_vec,
            open(self._ids_bin_path, "rb") as f_id,
            open(tmp_bin, "wb") as w_vec,
            open(tmp_ids, "wb") as w_id,
        ):
            while True:
                vec_data = f_vec.read(chunk_size * vec_item_size)
                id_data = f_id.read(chunk_size * id_item_size)
                if not vec_data:
                    break

                batch_fp16 = np.frombuffer(vec_data, dtype=np.float16).reshape(-1, self.dimension)
                batch_ids = np.frombuffer(id_data, dtype=">i8").astype(np.int64)

                keep_mask = [id_ not in self._deleted_ids for id_ in batch_ids]

                if any(keep_mask):
                    keep_vecs = batch_fp16[keep_mask]
                    keep_ids = batch_ids[keep_mask]

                    w_vec.write(keep_vecs.tobytes())
                    w_id.write(keep_ids.astype(">i8").tobytes())
                    new_count += len(keep_ids)
            w_vec.flush()
            os.fsync(w_vec.fileno())
            w_id.flush()
            os.fsync(w_id.fileno())

        if not self._vector_pair_matches(tmp_bin, tmp_ids, expected_count=new_count):
            raise RuntimeError("向量压缩临时文件不一致，已拒绝切换")

        # 2. 通过日志和只读成对备份切换文件。备份保留至
        # canonical metadata 原子落盘，任何中断都能整体回滚。
        self._bin_backup_path.unlink(missing_ok=True)
        self._ids_backup_path.unlink(missing_ok=True)
        self._copy_and_sync(self._bin_path, self._bin_backup_path)
        self._copy_and_sync(self._ids_bin_path, self._ids_backup_path)
        journal = {
            "version": 2,
            "transaction_id": uuid.uuid4().hex,
            "dimension": self.dimension,
            "base_vector_bytes": base_vector_bytes,
            "base_id_bytes": base_id_bytes,
            "target_vector_bytes": tmp_bin.stat().st_size,
            "target_id_bytes": tmp_ids.stat().st_size,
        }
        _write_json_object(self._compaction_journal_path, journal)
        try:
            replace_file(tmp_bin, self._bin_path)
            replace_file(tmp_ids, self._ids_bin_path)
            if not self._vector_pair_matches(self._bin_path, self._ids_bin_path, expected_count=new_count):
                raise RuntimeError("向量压缩文件切换失败")
            # 删除后的分布可能变化。新索引校验完成前保留原查询索引与成员状态。
            if new_count:
                self._force_train_small_data_unlocked()
            else:
                self._init_index()
                self._init_fallback_index()
                self._reservoir_buffer.clear()
        except Exception:
            self._restore_compaction_backup_unlocked(journal)
            self._finalize_compaction_transaction_unlocked()
            raise

        self._bin_count = new_count
        self._invalidate_id_offsets()

        # 已删除哈希必须同时移出成员集合，之后才能重新写入同名向量。
        deleted_hashes = {
            hash_value for hash_value in self._known_hashes if self._generate_id(hash_value) in self._deleted_ids
        }
        if isinstance(self._known_hashes, PackedHashSet):
            self._known_hashes = self._known_hashes.merged(deleted_hashes)
        else:
            self._known_hashes.difference_update(deleted_hashes)
        self._deleted_ids.clear()
        if deleted_hashes:
            self._invalidate_id_map()

        # 压缩会同时改变成对文件、成员集和 tombstone，结束前提交同一版元数据。
        self.save()

        logger.info("Compaction Complete.")

    def _save_trained_index(self, path: Path) -> None:
        """索引内容或目标文件变化时发布快照，元数据仍由 save 单独提交。"""
        if self._saved_index_stamp is not None and path.is_file():
            stat = path.stat()
            if self._saved_index_stamp == (stat.st_ino, stat.st_size, stat.st_mtime_ns):
                return
        if isinstance(self._index, WindowedSQ8):
            self._index.save(path)
        else:
            with atomic_save_path(path) as temporary:
                faiss.write_index(self._index, temporary)
        stat = path.stat()
        self._saved_index_stamp = (stat.st_ino, stat.st_size, stat.st_mtime_ns)

    def _remember_fingerprint(self, path: Path, meta: Dict[str, Any]) -> None:
        """记录已读取的元数据版本，避免仅为继承模型指纹再次解析全部 ID。"""
        stat = path.stat()
        self._fingerprint_stamp = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
        fingerprint = meta.get("embedding_fingerprint")
        self._saved_fingerprint = deepcopy(fingerprint) if isinstance(fingerprint, dict) and fingerprint else None

    def _previous_fingerprint(self, path: Path) -> Optional[Dict[str, Any]]:
        if self.index_cache_bytes and self._fingerprint_stamp is not None:
            stat = path.stat()
            if self._fingerprint_stamp == (stat.st_ino, stat.st_size, stat.st_mtime_ns):
                return self._saved_fingerprint
        try:
            previous_meta = _read_json_object(path)
        except MemoryError:
            raise
        except Exception as exc:
            logger.warning(f"读取旧向量元数据失败，跳过 embedding 指纹继承: {exc}")
            return None
        fingerprint = previous_meta.get("embedding_fingerprint")
        return dict(fingerprint) if isinstance(fingerprint, dict) and fingerprint else None

    def save(
        self,
        data_dir: Optional[Union[str, Path]] = None,
        *,
        embedding_fingerprint: Optional[Dict[str, Any]] = None,
    ) -> None:
        with self._lock:
            self._raise_if_cleanup_checkpoint_broken_unlocked()
            if not data_dir:
                data_dir = self.data_dir
            if not data_dir:
                raise ValueError("No data_dir")

            data_dir = Path(data_dir)
            data_dir.mkdir(parents=True, exist_ok=True)
            if self.data_dir is None or data_dir.resolve() != self.data_dir.resolve():
                raise ValueError("VectorStore 只能向初始化时绑定的 data_dir 提交")

            self._flush_write_buffer_unlocked()
            vector_bytes, id_bytes = self._vector_pair_sizes_unlocked()
            append_journal = self._read_append_journal_unlocked()
            compaction_journal = self._read_compaction_journal_unlocked()
            if append_journal is not None and compaction_journal is not None:
                raise RuntimeError("向量追加与压缩事务不能同时存在")
            if append_journal is not None and (
                vector_bytes != int(append_journal["target_vector_bytes"])
                or id_bytes != int(append_journal["target_id_bytes"])
            ):
                raise RuntimeError("向量追加文件未达到日志目标长度，拒绝提交")
            if compaction_journal is not None and (
                vector_bytes != int(compaction_journal["target_vector_bytes"])
                or id_bytes != int(compaction_journal["target_id_bytes"])
            ):
                raise RuntimeError("向量压缩文件未达到日志目标长度，拒绝提交")
            binary_transaction_id: Optional[str] = None
            if append_journal is not None:
                binary_transaction_id = str(append_journal["transaction_id"])
            elif compaction_journal is not None:
                binary_transaction_id = str(compaction_journal["transaction_id"])

            previous_embedding_fingerprint: Optional[Dict[str, Any]] = None
            meta_path = data_dir / "vectors_metadata.json"
            if embedding_fingerprint is None and meta_path.exists():
                previous_embedding_fingerprint = self._previous_fingerprint(meta_path)

            meta = {
                "dimension": self.dimension,
                "quantization_type": self.quantization_type.value,
                "is_trained": self._is_trained,
                "vector_norm": self._vector_norm,
                "deleted_ids": list(self._deleted_ids),
                "known_hashes": (
                    self._known_hashes if isinstance(self._known_hashes, PackedHashSet) else list(self._known_hashes)
                ),
                "schema_version": 2,
                "binary_commit": {
                    "transaction_id": binary_transaction_id,
                    "vector_bytes": vector_bytes,
                    "id_bytes": id_bytes,
                },
            }
            if self._is_trained:
                meta["index_sha256"] = self._write_index_with_digest(data_dir / "vectors.index")
            if isinstance(embedding_fingerprint, dict) and embedding_fingerprint:
                meta["embedding_fingerprint"] = dict(embedding_fingerprint)
            elif previous_embedding_fingerprint is not None:
                meta["embedding_fingerprint"] = previous_embedding_fingerprint

            _write_json_object(meta_path, meta)
            if self.index_cache_bytes:
                self._remember_fingerprint(meta_path, meta)
            if append_journal is not None:
                self._finalize_append_commit_unlocked()
            if compaction_journal is not None:
                self._finalize_compaction_commit_unlocked()

            logger.debug("VectorStore saved.")

    def migrate_legacy_npy(self, data_dir: Optional[Union[str, Path]] = None) -> Dict[str, Any]:
        """
        离线迁移入口：将 legacy vectors.npy 转为 vNext 二进制格式。
        """
        with self._lock:
            self._raise_if_cleanup_checkpoint_broken_unlocked()
            target_dir = Path(data_dir) if data_dir else self.data_dir
            if target_dir is None:
                raise ValueError("No data_dir")
            target_dir = Path(target_dir)
            npy_path = target_dir / "vectors.npy"
            idx_path = target_dir / "vectors.index"
            bin_path = target_dir / "vectors.bin"
            ids_bin_path = target_dir / "vectors_ids.bin"
            meta_path = target_dir / "vectors_metadata.json"

            if not npy_path.exists():
                return {"migrated": False, "reason": "npy_missing"}
            if not meta_path.exists():
                raise RuntimeError("legacy vectors.npy migration requires vectors_metadata.json")
            if bin_path.exists() and ids_bin_path.exists():
                return {"migrated": False, "reason": "bin_exists"}

            # 重置内存状态，避免继续向旧运行时缓冲区追加数据。
            self._known_hashes.clear()
            self._deleted_ids.clear()
            self._invalidate_id_map()
            self._invalidate_id_offsets()
            self._write_buffer_vecs.clear()
            self._write_buffer_ids.clear()
            self._init_index()
            self._init_fallback_index()
            self._is_trained = False
            self._bin_count = 0

            self._migrate_from_npy_unlocked(npy_path, idx_path, target_dir)
            self.save(target_dir)
            return {"migrated": True, "reason": "ok"}

    def load(
        self,
        data_dir: Optional[Union[str, Path]] = None,
        *,
        expected_embedding_fingerprint: Optional[Dict[str, Any]] = None,
        v1_valid_hashes: Optional[_V1ValidHashes] = None,
        v1_evidence_root: Optional[Path] = None,
    ) -> None:
        with self._lock:
            self._raise_if_cleanup_checkpoint_broken_unlocked()
            if not data_dir:
                data_dir = self.data_dir
            data_dir = Path(data_dir)
            if self.data_dir is None or data_dir.resolve() != self.data_dir.resolve():
                raise ValueError("VectorStore 只能从初始化时绑定的 data_dir 加载")
            self._saved_index_stamp = None
            self._recover_interrupted_append_unlocked()
            self._recover_interrupted_compaction_unlocked()
            meta_path = data_dir / "vectors_metadata.json"
            read_metadata = read_vector_metadata if self.index_cache_bytes else _read_json_object
            preloaded_meta = read_metadata(meta_path) if meta_path.exists() else None
            if preloaded_meta is not None:
                stored_dimension = preloaded_meta.get("dimension", self.dimension)
                if stored_dimension != self.dimension or isinstance(stored_dimension, bool):
                    schema_version = preloaded_meta.get("schema_version", 1)
                    fingerprint_status = ReadOnlyVectorStoreView._fingerprint_status(
                        preloaded_meta.get("embedding_fingerprint"),
                        expected_embedding_fingerprint,
                    )
                    raise VectorStoreIntegrityError(
                        f"向量维度与当前实例不一致: {stored_dimension!r} != {self.dimension}",
                        error_code=(
                            "v2_dimension_mismatch"
                            if schema_version == 2 and not isinstance(schema_version, bool)
                            else "v1_dimension_mismatch"
                        ),
                        pair_aligned=None,
                        dimension_status="mismatched",
                        fingerprint_status=fingerprint_status,
                        details={
                            "stored_dimension": stored_dimension,
                            "expected_dimension": self.dimension,
                        },
                    )
            vector_bytes, _id_bytes = self._vector_pair_sizes_unlocked()
            self._bin_count = vector_bytes // (self.dimension * 2)

            npy_path = data_dir / "vectors.npy"
            idx_path = data_dir / "vectors.index"
            bin_path = data_dir / "vectors.bin"

            if npy_path.exists() and not bin_path.exists():
                raise RuntimeError(
                    "检测到 legacy vectors.npy，vNext 不再支持运行时自动迁移。"
                    " 请先执行 scripts/release_vnext_migrate.py migrate。"
                )

            if not meta_path.exists():
                if vector_bytes:
                    raise RuntimeError("检测到未受元数据管理的向量二进制文件")
                logger.warning("No metadata found, initialized empty.")
                return

            meta = self._validate_or_migrate_vector_metadata_unlocked(
                meta_path,
                preloaded_meta or {},
                vector_bytes=vector_bytes,
                id_bytes=_id_bytes,
                expected_embedding_fingerprint=expected_embedding_fingerprint,
                v1_valid_hashes=v1_valid_hashes,
                v1_evidence_root=v1_evidence_root,
            )

            self._is_trained = meta.get("is_trained", False)
            self._vector_norm = "l2"
            self._deleted_ids = set(meta.get("deleted_ids", []))
            if self.index_cache_bytes:
                self._remember_fingerprint(meta_path, meta)
                self._known_hashes = PackedHashSet.build(meta.get("known_hashes", []))
            else:
                self._known_hashes = set(meta.get("known_hashes", []))
            del preloaded_meta
            self._invalidate_id_map()
            self._invalidate_id_offsets()

            if meta.get("vector_norm") != "l2":
                self._known_hashes.update(meta.get("ids", []))
                reason = "向量归一化格式变更"
            elif not self._is_trained:
                return
            elif not idx_path.exists():
                reason = "缺少索引文件"
            elif not meta.get("index_sha256"):
                reason = "历史索引缺少校验值"
            elif self._file_sha256(idx_path) != meta["index_sha256"]:
                reason = "索引 SHA-256 校验失败"
            else:
                try:
                    self._index = self._read_trained_index(idx_path)
                except (WindowedIndexUnsupported, MemoryError):
                    raise
                except RuntimeError as exc:
                    reason = f"FAISS 加载失败: {exc}"
                else:
                    if self._loaded_index_matches_metadata_unlocked():
                        if isinstance(self._index, WindowedSQ8):
                            self._saved_index_stamp = self._index.snapshot_stamp
                        return
                    reason = "索引 ID 与元数据不一致"

            logger.warning(f"{idx_path}: {reason}，从原始向量重建索引")
            self._rebuild_loaded_index_unlocked()
            meta.update(vector_norm="l2", is_trained=self._is_trained, known_hashes=sorted(self._known_hashes))
            if self._is_trained:
                meta["index_sha256"] = self._write_index_with_digest(idx_path)
            else:
                meta.pop("index_sha256", None)
            _write_json_object(meta_path, meta)

    def _write_index_with_digest(self, path: Path) -> str:
        self._save_trained_index(path)
        return self._file_sha256(path)

    def _migrate_from_npy(self, npy_path, idx_path, data_dir):
        with self._lock:
            self._migrate_from_npy_unlocked(npy_path, idx_path, data_dir)

    def _migrate_from_npy_unlocked(self, npy_path, idx_path, data_dir):
        try:
            arr = np.load(npy_path, mmap_mode="r")
        except Exception:
            arr = np.load(npy_path)

        meta_path = data_dir / "vectors_metadata.json"
        old_ids = []
        if meta_path.exists():
            m = _read_json_object(meta_path)
            old_ids = m.get("ids", [])

        if len(arr) != len(old_ids):
            logger.error(f"Migration mismatch: arr {len(arr)} != ids {len(old_ids)}")
            return

        logger.info(f"Migrating {len(arr)} vectors...")

        chunk = 1000
        for i in range(0, len(arr), chunk):
            sub_arr = arr[i : i + chunk]
            sub_ids = old_ids[i : i + chunk]
            self.add(sub_arr, sub_ids)

        if not self._is_trained:
            self._force_train_small_data()

        shutil.move(str(npy_path), str(npy_path) + ".bak")
        if idx_path.exists():
            shutil.move(str(idx_path), str(idx_path) + ".bak")

        logger.info("Migration complete.")

    def _reset_empty_runtime_unlocked(self) -> None:
        self._init_index()
        self._init_fallback_index()
        self._known_hashes.clear()
        self._deleted_ids.clear()
        self._invalidate_id_map()
        self._invalidate_id_offsets()
        self._write_buffer_vecs.clear()
        self._write_buffer_ids.clear()
        self._reservoir_buffer.clear()
        self._seen_count_for_reservoir = 0
        self._total_added = 0
        self._total_deleted = 0
        self._bin_count = 0

    def clear(self) -> None:
        with self._lock:
            self._raise_if_cleanup_checkpoint_broken_unlocked()
            if self._cleanup_checkpoint is not None:
                raise RuntimeError("cleanup checkpoint 活动期间禁止清空向量存储")

            # clear 也必须遵守成对文件提交协议。先恢复已有事务，再把空 pair
            # 作为一次压缩结果提交；只有提交完成后才能移除空 metadata。
            self._write_buffer_vecs.clear()
            self._write_buffer_ids.clear()
            self._saved_index_stamp = None
            self._recover_interrupted_append_unlocked()
            self._recover_interrupted_compaction_unlocked()
            vector_bytes, id_bytes, stored_dimension = self._clear_pair_state_unlocked()

            if vector_bytes or id_bytes:
                tmp_bin = self.data_dir / "vectors.bin.tmp"
                tmp_ids = self.data_dir / "vectors_ids.bin.tmp"
                tmp_bin.unlink(missing_ok=True)
                tmp_ids.unlink(missing_ok=True)
                for path in (tmp_bin, tmp_ids):
                    with path.open("wb") as handle:
                        handle.flush()
                        os.fsync(handle.fileno())

                self._bin_backup_path.unlink(missing_ok=True)
                self._ids_backup_path.unlink(missing_ok=True)
                self._copy_and_sync(self._bin_path, self._bin_backup_path)
                self._copy_and_sync(self._ids_bin_path, self._ids_backup_path)
                _write_json_object(
                    self._compaction_journal_path,
                    {
                        "version": 2,
                        "transaction_id": uuid.uuid4().hex,
                        "dimension": stored_dimension,
                        "base_vector_bytes": vector_bytes,
                        "base_id_bytes": id_bytes,
                        "target_vector_bytes": 0,
                        "target_id_bytes": 0,
                    },
                )
                try:
                    replace_file(tmp_bin, self._bin_path)
                    replace_file(tmp_ids, self._ids_bin_path)
                    if not self._vector_pair_matches(self._bin_path, self._ids_bin_path, expected_count=0):
                        raise RuntimeError("向量清空后的成对文件不一致")

                    self._reset_empty_runtime_unlocked()
                    # metadata 是压缩事务的提交点。save 完成后再删除空提交，
                    # 中途退出时 load() 仍可根据 journal 完成或回滚。
                    self.save()
                except Exception:
                    self._write_buffer_vecs.clear()
                    self._write_buffer_ids.clear()
                    self._recover_interrupted_compaction_unlocked()
                    raise
            else:
                self._reset_empty_runtime_unlocked()

            (self.data_dir / "vectors_metadata.json").unlink(missing_ok=True)
            (self.data_dir / "vectors.index").unlink(missing_ok=True)
            logger.info("VectorStore cleared.")

    def has_data(self) -> bool:
        with self._lock:
            self._raise_if_cleanup_checkpoint_broken_unlocked()
            return (self.data_dir / "vectors_metadata.json").exists()

    @property
    def num_vectors(self) -> int:
        with self._lock:
            self._raise_if_cleanup_checkpoint_broken_unlocked()
            return len(self._known_hashes) - len(self._deleted_ids)

    def needs_training(self, runtime_threshold: int) -> bool:
        """判断未训练索引是否达到运行期后台训练阈值。"""
        with self._lock:
            self._raise_if_cleanup_checkpoint_broken_unlocked()
            threshold = max(
                1,
                int(self.min_train_threshold),
                int(runtime_threshold),
            )
            return not self._is_trained and self.num_vectors >= threshold

    def __contains__(self, hash_value: str) -> bool:
        """检查指定哈希是否存在于向量库中。"""
        with self._lock:
            self._raise_if_cleanup_checkpoint_broken_unlocked()
            return hash_value in self._known_hashes and self._generate_id(hash_value) not in self._deleted_ids
