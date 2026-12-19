"""从相同输入恢复一次完整的话题求解。只保存数值数组及摘要行号。"""

from __future__ import annotations

from contextlib import closing
from dataclasses import asdict
from json.encoder import encode_basestring
from math import isfinite
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Dict, Optional, Tuple
from zipfile import BadZipFile
import hashlib
import json
import os
import platform
import sys
import time

from scipy.sparse import csr_matrix
import faiss
import numpy as np
import scipy

from src.common.logger import get_logger

from ..storage import MetadataStore, VectorStore
from ..storage.packed_hashes import HashRowView
from ..utils.hash import compute_hash
from .topic_graph_retriever import (
    GraphSnapshot,
    TopicClusterSummary,
    TopicImportanceIndex,
    TopicImportanceSolver,
    _ParagraphPositions,
    _ParagraphRelationRows,
    _TopicScoreRows,
    _paragraph_positions,
)

logger = get_logger("A_Memorix.TopicSnapshot")

# 调整求解算法、输入字段或存储布局时递增版本，防止复用旧的数值结果。
_FORMAT_VERSION = 1
_ARRAYS = (
    "paragraph_freshness",
    "paragraph_csls_bias",
    "node_df",
    "node_idf",
    "node_csls_bias",
    "relation_endpoints",
    "relation_weights",
    "relation_csls_bias",
    "query_cone_shift",
    "para_probe_vectors",
    "para_probe_csls_bias",
    "entity_probe_vectors",
    "entity_probe_csls_bias",
    "relation_probe_vectors",
    "relation_probe_csls_bias",
    "topic_smoothed_centroids",
    "topic_query_centroids",
    "global_node_pagerank",
    "node_topic_importance",
)
_MATRICES = ("norm_propagation", "paragraph_node_matrix", "paragraph_relation_matrix")
_SCALARS = (
    "dimension",
    "base_paragraph_count",
    "topic_count",
    "cone_baseline",
    "para_tail_factor",
    "entity_tail_factor",
    "relation_tail_factor",
)
_NULLS = ("fallback_para_null", "fallback_entity_null", "fallback_relation_null")
_ROWS = ("offsets", "relations", "weights")

# 覆盖时间轴和关联权重使用的字段，保留关联行的输入顺序及 SQLite LOWER 的语义。
_INPUTS = (
    """SELECT hash, content, LOWER(content), event_time_end, event_time, updated_at, created_at
       FROM paragraphs NOT INDEXED WHERE is_deleted IS NULL OR is_deleted = 0""",
    """SELECT pe.paragraph_hash, pe.entity_hash, COALESCE(pe.mention_count, 1) FROM paragraph_entities pe""",
    """SELECT hash, subject, predicate, object, confidence, retention_strength FROM relations
       WHERE is_inactive IS NULL OR is_inactive = 0 ORDER BY hash ASC""",
    """SELECT pr.paragraph_hash, pr.relation_hash FROM paragraph_relations pr
       JOIN paragraphs p ON p.hash = pr.paragraph_hash WHERE p.is_deleted IS NULL OR p.is_deleted = 0""",
)


def _json_sql_scalar(value: Any) -> str:
    """按快照原有的紧凑 JSON 格式编码 SQLite 返回的标量。"""
    if isinstance(value, str):
        return encode_basestring(value)
    if value is None:
        return "null"
    if type(value) is int or (type(value) is float and isfinite(value)):
        return str(value)
    return json.dumps(value, ensure_ascii=False)


class TopicGraphSnapshot:
    """在全量构建或首次恢复的工作线程中使用，热查询和增量投影不读取快照。"""

    def __init__(
        self,
        *,
        paragraphs: VectorStore,
        graph_vectors: VectorStore,
        graph: GraphSnapshot,
        metadata: MetadataStore,
        solver: TopicImportanceSolver,
    ) -> None:
        self.paragraphs = paragraphs
        self.pools = (paragraphs,) if paragraphs is graph_vectors else (paragraphs, graph_vectors)
        self.graph = graph
        self.metadata = metadata
        self.solver = solver
        db = metadata.get_db_path()
        self.path = db.with_name(db.name + ".topic-index.npz")
        self._before = self._version()
        self._timeline: Optional[Tuple[HashRowView, np.ndarray]] = None
        self._signature, self._legacy_signature = self._digest()

    def _version(self) -> Tuple[Any, ...]:
        conn = self.metadata._resolve_conn()
        # data_version 只反映其他连接的提交，本连接的变更还需核对 total_changes。
        return (
            conn,
            conn.total_changes,
            conn.execute("PRAGMA data_version").fetchone()[0],
            tuple(pool.vector_source_version() for pool in self.pools),
        )

    def _stable(self) -> bool:
        return self._before == self._version()

    def _digest(self) -> Tuple[str, str]:
        digest = hashlib.sha256()
        legacy = hashlib.sha256()
        # 所有行使用相同的编码选项，沿用旧签名逐行加长度前缀的字节格式。
        encode_json = json.JSONEncoder(ensure_ascii=False, separators=(",", ":")).encode

        def encode(value: Any) -> bytes:
            data = encode_json(value).encode("utf-8")
            return len(data).to_bytes(8, "big") + data

        def add(value: Any) -> None:
            data = encode(value)
            digest.update(data)
            legacy.update(data)

        platform_key = (
            _FORMAT_VERSION,
            sys.byteorder,
            platform.machine(),
            np.__version__,
            scipy.__version__,
            faiss.__version__,
            faiss.omp_get_max_threads(),
        )
        sizes = (len(self.pools), len(self.graph.node_names))
        config = asdict(self.solver.config)
        # 旧签名包含查询窗口，仍可在原配置下复用。窗口只在检索时截取消息，不参与求解。
        legacy.update(encode((*platform_key, config, *sizes)))
        del config["max_recent_messages"]
        digest.update(encode((*platform_key, config, *sizes)))
        for name in self.graph.node_names:
            add(name)
        matrix = self.graph.raw_adj
        add(matrix.shape)
        for values in (matrix.data, matrix.indices, matrix.indptr):
            add((values.dtype.str, values.shape))
            raw = np.ascontiguousarray(values).view(np.uint8)
            digest.update(raw)
            legacy.update(raw)
        # 恢复时顺便收集时间轴。基表按完整 SHA-256 排序，与 SQL 按哈希升序一致。
        base = self.paragraphs.packed_hash_rows() if self.path.is_file() else None
        timestamps = np.empty(len(base), dtype=np.float64) if base is not None else None
        ordered_keys = iter(base) if base is not None else iter(())
        # 输入行都是标量。复用一个有界缓冲区，避免逐行创建 JSON 编码器及调用两次 SHA。
        block = bytearray()

        def flush_rows() -> None:
            digest.update(block)
            legacy.update(block)
            block.clear()

        def add_row(row: Tuple[Any, ...]) -> None:
            data = ("[" + ",".join(map(_json_sql_scalar, row)) + "]").encode("utf-8")
            size = len(data).to_bytes(8, "big")
            if len(data) >= 65536:
                flush_rows()
                for hasher in (digest, legacy):
                    hasher.update(size)
                    hasher.update(data)
            else:
                block.extend(size)
                block.extend(data)
                if len(block) >= 65536:
                    flush_rows()

        # 摘要只依赖列序。单独的游标直接返回元组，避免数百万次 Row 包装和解包。
        with closing(self.metadata._resolve_conn().cursor()) as cursor:
            cursor.row_factory = None
            add(_INPUTS[0])
            count = 0
            for row in cursor.execute(_INPUTS[0]):
                add_row(row)
                if timestamps is not None and base is not None:
                    key = row[0]
                    pos = count if count < len(timestamps) and next(ordered_keys) == key else base.find(key)
                    if pos < 0:
                        # 有未就绪向量或历史标识时，仍从元数据库解析完整的行号映射。
                        timestamps = None
                    else:
                        # 与 _paragraph_timeline 的 COALESCE 顺序一致，0 也是有效时间。
                        value = next((v for v in row[3:] if v is not None), 0.0)
                        timestamps[pos] = float(value or 0.0)
                count += 1
            # hash 是段落主键，逐行命中且计数相等即为同一组标识。
            if base is not None and timestamps is not None and count == len(base):
                self._timeline = HashRowView(base), timestamps
            del timestamps
            flush_rows()
            for sql in _INPUTS[1:]:
                add(sql)
                for row in cursor.execute(sql):
                    add_row(row)
                flush_rows()
        for pool in self.pools:
            add(pool.vector_source_digest())
        return digest.hexdigest(), legacy.hexdigest()

    def save(self, index: TopicImportanceIndex) -> bool:
        """只有完整求解能复现重启时的结果，在线增量投影不覆盖快照。"""
        if index.incremental_update_count:
            raise ValueError("不能把增量投影保存为全量话题快照")
        if not self._stable():
            logger.info("构建期间数据已变更，跳过发布话题快照")
            return False
        rows = index._paragraph_relations
        if not isinstance(rows, _ParagraphRelationRows):
            raise TypeError("话题快照需要构建时的紧凑关系表")
        values = vars(index)
        header: Dict[str, Any] = {key: values[key] for key in (*_SCALARS, *_NULLS)}
        header["signature"] = self._signature
        header["summaries"] = [
            (
                summary.topic_id,
                summary.effective_paragraph_mass,
                [index.node_name_to_idx[key] for key in summary.top_entities],
                [index._paragraph_positions[key] for key in summary.top_paragraph_hashes],
            )
            for summary in index.topic_summaries
        ]
        arrays = {key: values[key] for key in _ARRAYS}
        arrays["paragraph_topic_importance"] = index._score_matrix()
        for key in _MATRICES:
            matrix = values[key]
            header[key] = matrix.shape
            arrays[key + "_data"] = matrix.data
            arrays[key + "_indices"] = matrix.indices
            arrays[key + "_indptr"] = matrix.indptr
        for key in _ROWS:
            arrays["rows_" + key] = vars(rows)[key]
        arrays["metadata"] = np.frombuffer(json.dumps(header).encode("utf-8"), dtype=np.uint8)
        # 使用同目录独立临时文件，完整写入后才替换上一次成功的快照。
        temp = NamedTemporaryFile(dir=self.path.parent, prefix=".topic-", delete=False)
        try:
            with temp:
                np.savez(temp, **arrays)
                temp.flush()
                os.fsync(temp.fileno())
            if not self._stable():
                logger.info("写入期间数据已变更，跳过发布话题快照")
                return False
            os.replace(temp.name, self.path)
            return True
        finally:
            Path(temp.name).unlink(missing_ok=True)

    def load(self, cache_key: Tuple[Any, ...]) -> Optional[TopicImportanceIndex]:
        if not self.path.is_file():
            return None
        try:
            with np.load(self.path, allow_pickle=False) as data:
                header = json.loads(data["metadata"].tobytes())
                if header["signature"] not in (self._signature, self._legacy_signature):
                    return None
                index = self._restore(data, header, cache_key)
        except (BadZipFile, EOFError, ValueError, KeyError, IndexError, TypeError, OSError) as exc:
            logger.warning(f"话题快照损坏，拒绝复用并重新求解: {self.path}: {exc}")
            return None
        if not self._stable():
            logger.info("恢复期间数据已变更，拒绝复用话题快照")
            return None
        return index

    def _read_score_rows(self, data: np.lib.npyio.NpzFile, count: int, topics: int) -> _TopicScoreRows:
        """把快照中的连续 float32 矩阵直接读入有效行，恢复时只保留一份评分。"""
        member = data.zip.getinfo("paragraph_topic_importance.npy")
        with data.zip.open(member) as stream:
            version = np.lib.format.read_magic(stream)
            if version == (1, 0):
                shape, fortran, dtype = np.lib.format.read_array_header_1_0(stream)
            elif version == (2, 0):
                shape, fortran, dtype = np.lib.format.read_array_header_2_0(stream)
            else:
                raise ValueError("无法识别话题分数矩阵的 NPY 版本")
            if (
                shape != (count, topics)
                or fortran
                or dtype != np.float32
                or member.file_size - stream.tell() != count * topics * 4
            ):
                raise ValueError("快照中的段落话题分数格式不一致")
            rows = _TopicScoreRows.allocate(count, topics, self.solver.config.incremental_drift_ratio)
            target = memoryview(rows.values).cast("B")
            offset = 0
            while offset < len(target):
                size = stream.readinto(target[offset : offset + 1024**2])
                if not size:
                    raise EOFError("快照中的段落话题分数不完整")
                offset += size
        return rows

    def _restore(
        self,
        data: np.lib.npyio.NpzFile,
        header: Dict[str, Any],
        cache_key: Tuple[Any, ...],
    ) -> TopicImportanceIndex:
        if self._timeline is not None:
            keys, timestamps = self._timeline
        else:
            keys, timestamps, _ = self.solver._paragraph_timeline(
                self.metadata,
                hash_references=self.paragraphs.snapshot_hash_references(compact=True),
            )
        names = list(self.graph.node_names)
        node_hashes = [compute_hash(name) for name in names]
        relations = [
            key
            for row in self.metadata.iter_query(
                "SELECT hash FROM relations WHERE is_inactive IS NULL OR is_inactive = 0 ORDER BY hash ASC"
            )
            if (key := str(row["hash"]).strip())
        ]
        fields = {key: header[key] for key in _SCALARS}
        fields.update((key, tuple(header[key])) for key in _NULLS)
        fields.update((key, data[key]) for key in _ARRAYS)
        topics, dimension = fields["topic_count"], fields["dimension"]
        if (
            dimension != self.paragraphs.dimension
            or fields["base_paragraph_count"] != max(1, len(keys))
            or fields["node_topic_importance"].shape != (len(names), topics)
            or fields["topic_smoothed_centroids"].shape != (topics, dimension)
            or fields["topic_query_centroids"].shape != (topics, dimension)
            or fields["relation_endpoints"].shape != (len(relations), 2)
        ):
            raise ValueError("快照矩阵与当前段落、实体或关系的数量不一致")
        positions = _paragraph_positions(keys, self.paragraphs.index_cache_bytes > 0)
        if isinstance(positions, _ParagraphPositions) and topics:
            fields["paragraph_topic_importance"] = self._read_score_rows(data, len(keys), topics)
        else:
            scores = data["paragraph_topic_importance"]
            if scores.shape != (len(keys), topics):
                raise ValueError("快照矩阵与当前段落和话题的数量不一致")
            fields["paragraph_topic_importance"] = scores
        shapes = {
            "norm_propagation": (len(names), len(names)),
            "paragraph_node_matrix": (len(keys), len(names)),
            "paragraph_relation_matrix": (len(keys), len(relations)),
        }
        for key in _MATRICES:
            if tuple(header[key]) != shapes[key]:
                raise ValueError(f"稀疏矩阵 {key} 形状与当前数据不一致")
            matrix = csr_matrix(
                (data[key + "_data"], data[key + "_indices"], data[key + "_indptr"]),
                shape=tuple(header[key]),
                copy=False,
            )
            matrix.check_format(full_check=True)
            fields[key] = matrix
        rows = _ParagraphRelationRows(*(data["rows_" + key] for key in _ROWS))
        if (
            len(rows) != len(keys)
            or rows.offsets[-1] != len(rows.relations)
            or len(rows.weights) != len(rows.relations)
        ):
            raise ValueError("快照关系表长度不一致")
        matcher, patterns = self.solver._build_literal_matcher(
            node_names=names,
            node_df=fields["node_df"],
            num_paragraphs=len(keys),
        )
        summaries = [
            TopicClusterSummary(tid, mass, tuple(names[i] for i in entities), tuple(keys[i] for i in paragraphs))
            for tid, mass, entities, paragraphs in header["summaries"]
        ]
        return TopicImportanceIndex(
            cache_key=cache_key,
            built_at=time.time(),
            full_build_count=1,
            incremental_update_count=0,
            paragraph_hashes=positions.keys_by_row if isinstance(positions, _ParagraphPositions) else keys,
            paragraph_hash_to_idx=positions,
            paragraph_timestamps=timestamps,
            node_names=names,
            node_hashes=node_hashes,
            node_name_to_idx={name: i for i, name in enumerate(names)},
            node_hash_to_idx={key: i for i, key in enumerate(node_hashes)},
            relation_hashes=relations,
            rel_hash_to_idx={key: i for i, key in enumerate(relations)},
            paragraph_relation_lists=rows,
            literal_matcher=matcher,
            pattern_to_node_indices=patterns,
            topic_summaries=summaries,
            **fields,
        )
