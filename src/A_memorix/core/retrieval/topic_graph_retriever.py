"""基于无监督软话题重要性求解、FAISS 双池粗召回与图连通扩散的零 LLM 记忆检索器。

核心机制：
1. 离线/批处理索引阶段（TopicImportanceSolver）：
   - 仅保留紧凑拓扑与轻量随机探针草图（64 维行采样），不在内存中常驻全库段落/实体/关系稠密向量矩阵。
   - 融合字面共现校验的结构边与去锥偏移同义补边，构建度归一化传播算子。
   - 在去均值语义残差子空间上执行软分配球面 EM 聚类（Soft Spherical K-Means），支持单段记忆跨多话题软归属。
   - 批量求解全局 PageRank 与各话题个性化 PageRank，剥离全局高频 Hub 中心性并融入时间新鲜度因子，
     得到节点话题重要性矩阵 NodeImp(u | t) 与段落话题重要性矩阵 I(m | t)。
   - 支持小批量新增记忆的在线增量投影（O(ΔN)），无需每次写入推倒重算 K-Means 与全图 PPR。
2. 在线近期聊天检索阶段（TopicGraphRetriever）：
   - 接收最新若干条聊天消息（零 LLM 调用），通过 FAISS 双池（VectorStore.search）执行候选粗召回。
   - 基于轻量探针草图与极值统计（Extreme Value Theory）实时估计每条消息的零分布（μ_0, σ_0），
     独立计算各条消息的记忆锚点显著性（位置无关自举赋权，不依赖“最后一条必为正题”假设）。
   - 激活话题门控下沿稀疏图做 1~2 跳局部连通扩散，具备对纯日常闲聊的零召回拒识能力。
"""

from array import array
from bisect import bisect_left
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass, field
from functools import partial
from math import log, sqrt
from pathlib import Path
from threading import RLock
from typing import (
    AbstractSet,
    Any,
    Callable,
    Collection,
    ContextManager,
    Dict,
    Iterator,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
    Union,
)
from weakref import ReferenceType, ref

import re
import time

from scipy.sparse import coo_matrix, csr_matrix, diags, hstack
import faiss
import numpy as np

from src.common.logger import get_logger

from ..embedding import EmbeddingAPIAdapter
from ..storage import GraphStore, MetadataStore, VectorStore
from ..storage.packed_hashes import HashRowView, PackedHashRows
from ..utils.async_work import cancellation_safe_to_thread
from ..utils.hash import compute_hash
from ..utils.matcher import AhoCorasick
from ..utils.metadata import coerce_metadata_dict
from . import topic_graph_workspace
from .dual_path import RetrievalResult, RetrievalScope
from .sparse_bm25 import SparseBM25Index

logger = get_logger("A_Memorix.TopicGraphRetriever")

_PURE_NOISE_RE = re.compile(r"^[\s\W_]+$", re.UNICODE)
_REPEATED_LAUGH_RE = re.compile(r"^[哈嘿嘻呵啊哦嗯唔啦呀噢唉卧槽草6\s\W_]+$", re.UNICODE)
_SLOT_CONFLICT_TOKEN_RE = re.compile(
    r"(?:周[一二三四五六日天末]|星期[一二三四五六日天]|礼拜[一二三四五六日天]"
    r"|\d+(?:\.\d+)?|[零一二两三四五六七八九十百千万亿]+)",
    re.UNICODE,
)

# 过滤日常对话泛化高频词，防止 OpenIE 抽出的泛化双字节点污染字面精确唤醒
_GENERIC_STOP_ENTITIES: Set[str] = {
    "今天",
    "明天",
    "昨天",
    "后天",
    "前天",
    "今晚",
    "昨晚",
    "上午",
    "下午",
    "中午",
    "晚上",
    "早上",
    "最近",
    "刚才",
    "现在",
    "之前",
    "以后",
    "时候",
    "时间",
    "大家",
    "我们",
    "你们",
    "他们",
    "她们",
    "自己",
    "别人",
    "有人",
    "群友",
    "群里",
    "群主",
    "东西",
    "事情",
    "问题",
    "情况",
    "感觉",
    "意思",
    "地方",
    "方面",
    "结果",
    "原因",
    "办法",
    "消息",
    "内容",
    "聊天",
    "说话",
    "哈哈",
    "什么",
    "怎么",
    "哪里",
    "哪个",
    "多少",
    "为什么",
    "这个",
    "那个",
    "这些",
    "那些",
    "这里",
    "那里",
}


@dataclass(frozen=True)
class GraphSnapshot:
    """在图写锁内捕获的节点、邻接矩阵和版本号。"""

    node_names: List[str]
    raw_adj: csr_matrix
    graph_revision: int
    node_revision: int


@dataclass
class TopicGraphConfig:
    """话题重要性求解与图连通检索配置。"""

    min_topics: int = 2
    max_topics: int = 32
    topic_count_scale: float = 1.5
    kmeans_iterations: int = 16
    soft_topic_temperature: float = 0.14
    graph_smoothing_beta: float = 0.35
    node_smoothing_lambda: float = 0.35
    probe_sketch_size: int = 64
    incremental_drift_ratio: float = 0.22

    # 同义语义补边配置
    enable_synonym_edges: bool = True
    synonym_similarity_threshold: float = 0.72
    synonym_top_k: int = 6
    synonym_edge_weight: float = 0.60

    # 话题个性化 PageRank、去偏与时效配置
    ppr_damping: float = 0.80
    ppr_max_iterations: int = 40
    ppr_tolerance: float = 1e-6
    hub_debias_gamma: float = 0.65
    paragraph_graph_importance_ratio: float = 0.58
    temporal_freshness_strength: float = 0.14

    # 在线 FAISS 双池候选预算与近期聊天检索配置
    query_instruction_prefix: str = ""
    csls_debias_weight: float = 0.50
    max_recent_messages: int = 6
    recency_tiebreak_strength: float = 0.20
    recency_decay: float = 0.72
    candidate_paragraph_top_k: int = 32
    candidate_graph_top_k: int = 96
    active_top_topics: int = 2
    topic_routing_temperature: float = 0.10
    hop1_decay: float = 0.65
    hop2_decay: float = 0.34
    topic_gate_strength: float = 0.72

    # 极值分布显著性与闲聊拒识门控配置（区分整窗触发门槛与多跳支撑入选下限）
    evt_false_alarm_alpha: float = 0.032
    evt_noise_scale: float = 1.00
    query_trigger_threshold: float = 0.25
    min_relevance_score: float = 0.12

    # 最终多通道融合配置
    semantic_weight: float = 0.32
    graph_connectivity_weight: float = 0.48
    sparse_weight: float = 0.20
    topic_modulation_strength: float = 0.24
    topic_prior_boost_weight: float = 0.12
    topic_index_snapshot: bool = False

    def __post_init__(self) -> None:
        if self.min_topics < 1:
            raise ValueError(f"min_topics 必须 >= 1: {self.min_topics}")
        if self.max_topics < self.min_topics:
            raise ValueError(f"max_topics ({self.max_topics}) 不能小于 min_topics ({self.min_topics})")
        if not 0.0 < self.ppr_damping < 1.0:
            raise ValueError(f"ppr_damping 必须在 (0, 1) 之间: {self.ppr_damping}")
        if not 0.0 <= self.hub_debias_gamma <= 2.0:
            raise ValueError(f"hub_debias_gamma 必须在 [0, 2] 之间: {self.hub_debias_gamma}")


@dataclass(frozen=True)
class TopicClusterSummary:
    """单个软话题簇的可解释摘要。"""

    topic_id: int
    effective_paragraph_mass: float
    top_entities: Tuple[str, ...]
    top_paragraph_hashes: Tuple[str, ...]


@dataclass(frozen=True)
class _ParagraphFeatures:
    """从本次构建持有的段落和节点向量重算平滑表征，分块复用聚类缓冲区。"""

    source: np.ndarray
    valid: np.ndarray
    projection: csr_matrix
    node_context: np.ndarray
    beta: float

    def materialize(self, *, valid_only: bool = False, out: Optional[np.ndarray] = None) -> np.ndarray:
        if self.projection.nnz == 0:
            if not valid_only:
                return self.source
            if out is None:
                return self.source[self.valid]

        count = int(np.count_nonzero(self.valid)) if valid_only else len(self.source)
        if out is None:
            out = np.empty((count, self.source.shape[1]), dtype=np.float32)
        position = 0
        for start in range(0, len(self.source), 256):
            rows = slice(start, start + 256)
            valid = self.valid[rows]
            if valid_only and not valid.any():
                continue
            source = self.source[rows]
            if self.projection.nnz:
                context = self.projection[rows] @ self.node_context
                block, has_graph = _l2_normalize_rows(context, copy=False)
                blend = valid & has_graph
                block[blend] = (1.0 - self.beta) * source[blend] + self.beta * block[blend]
                block[~has_graph] = source[~has_graph]
                _l2_normalize_rows(block, copy=False)
            else:
                block = source
            selected = block[valid] if valid_only else block
            out[position : position + len(selected)] = selected
            position += len(selected)
        return out


def _expand_valid_rows(matrix: np.ndarray, valid: np.ndarray, count: int) -> np.ndarray:
    """从后向前展开紧凑有效行，保留全量矩阵乘法的行序和尺寸。缺失行不参与聚类。"""
    for end in range(len(matrix), 0, -256):
        start = max(0, end - 256)
        mask = valid[start:end]
        size = int(np.count_nonzero(mask))
        block = matrix[count - size : count].copy()
        matrix[start:end] = 0
        matrix[start:end][mask] = block
        count -= size
    return matrix


def _mapped_score_spread(scores: np.ndarray, valid: np.ndarray) -> float:
    """原地收紧映射的分数表，保持有效行的顺序和完整 FP32 归约，随后恢复零占位行。"""
    count = 0
    for start in range(0, len(scores), 4096):
        rows = slice(start, start + 4096)
        block = scores[rows][valid[rows]]
        scores[count : count + len(block)] = block
        count += len(block)
    spread = float(np.std(scores[:count]))
    _expand_valid_rows(scores, valid, count)
    return spread


@dataclass(frozen=True)
class _ParagraphRelationRows:
    """按段落分组，保留每条关联的输入顺序及双精度权重。"""

    offsets: np.ndarray
    relations: np.ndarray
    weights: np.ndarray

    @classmethod
    def build(
        cls,
        paragraphs: Sequence[int],
        relations: Sequence[int],
        weights: Sequence[float],
        shape: Tuple[int, int],
    ) -> Tuple[csr_matrix, "_ParagraphRelationRows"]:
        index_dtype = np.int32 if max(shape[0], shape[1], len(weights)) <= np.iinfo(np.int32).max else np.int64
        row_ids = np.asarray(paragraphs, dtype=index_dtype)
        columns = np.asarray(relations, dtype=index_dtype)
        values = np.asarray(weights, dtype=np.float64)
        matrix = coo_matrix((values.astype(np.float32), (row_ids, columns)), shape=shape).tocsr()
        offsets = np.empty(shape[0] + 1, dtype=index_dtype)
        offsets[0] = 0
        np.cumsum(np.bincount(row_ids, minlength=shape[0]), out=offsets[1:])
        if np.any(row_ids[1:] < row_ids[:-1]):
            order = np.argsort(row_ids, kind="stable")
            columns = columns[order]
            values = values[order]
        return matrix, cls(offsets, columns, values)

    def __len__(self) -> int:
        return len(self.offsets) - 1

    def iter_row(self, row: int) -> Iterator[Tuple[int, float]]:
        start = self.offsets[row]
        stop = self.offsets[row + 1]
        if start == stop:
            return iter(())
        return zip(self.relations[start:stop].tolist(), self.weights[start:stop].tolist(), strict=True)

    def __iter__(self) -> Iterator[List[Tuple[int, float]]]:
        for row in range(len(self)):
            yield list(self.iter_row(row))


class _PendingLinks:
    """用行号串起同一段落的边，权重仍写回原查询位置，保留关系的返回顺序。"""

    def __init__(self, paragraphs: int, targets: int):
        code = "i" if max(paragraphs, targets) <= np.iinfo(np.int32).max else "q"
        self.paragraphs = array(code)
        self.targets = array(code)
        self.weights = array("d")
        self.head = array(code, [-1]) * paragraphs
        self.previous = array(code)

    def append(self, paragraph: int, target: int, weight: float) -> None:
        self.previous.append(self.head[paragraph])
        self.head[paragraph] = len(self.targets)
        self.paragraphs.append(paragraph)
        self.targets.append(target)
        self.weights.append(weight)


def _share_grounding(left: array, right: array) -> bool:
    """两个有序行号表是否有交集。短表跳过已排除的行，长表分块批量查找。"""
    if len(left) > len(right):
        left, right = right, left
    if not left or left[-1] < right[0] or right[-1] < left[0]:
        return False
    if len(left) <= 64 and len(right) <= 256:
        return not set(left).isdisjoint(right)
    if len(left) <= 64:
        start = 0
        for row in left:
            start = bisect_left(right, row, start)
            if start == len(right):
                return False
            if right[start] == row:
                return True
        return False
    keys, rows = np.asarray(left), np.asarray(right)
    for start in range(0, len(keys), 4096):
        block = keys[start : start + 4096]
        positions = np.searchsorted(rows, block)
        np.minimum(positions, len(rows) - 1, out=positions)
        if np.any(rows[positions] == block):
            return True
    return False


@dataclass
class _TopicLinks:
    node_df: np.ndarray
    node_idf: np.ndarray
    raw_pn: csr_matrix
    paragraph_node_matrix: csr_matrix
    grounded: List[array]
    relation_hashes: List[str]
    rel_hash_to_idx: Dict[str, int]
    relation_endpoints: np.ndarray
    relation_weights: np.ndarray
    paragraph_relation_matrix: csr_matrix
    paragraph_relation_lists: _ParagraphRelationRows


@dataclass(frozen=True, eq=False)
class _ParagraphPositions(Mapping[str, int]):
    """只存行号的哈希表。冲突时比较完整字符串，新增行单独保存，旧索引仍可并发读取。"""

    keys_by_row: Union[Tuple[str, ...], HashRowView]
    slots: array
    added: Dict[str, int]

    def __len__(self) -> int:
        return len(self.keys_by_row) + len(self.added)

    def __iter__(self) -> Iterator[str]:
        yield from self.keys_by_row
        yield from self.added

    def __getitem__(self, key: str) -> int:
        if isinstance(self.keys_by_row, HashRowView) and self.keys_by_row.rows is None:
            row = self.keys_by_row.base.find(key)
            return row if row >= 0 else self.added[key]
        slots = self.slots
        mask = len(slots) - 1
        slot = hash(key) & mask
        while (row := slots[slot]) != -1:
            if self.keys_by_row[row] == key:
                return row
            slot = (slot + 1) & mask
        return self.added[key]

    def as_dict(self) -> Dict[str, int]:
        positions = {key: row for row, key in enumerate(self.keys_by_row)}
        positions.update(self.added)
        return positions

    def __reduce__(self) -> Tuple[Any, Tuple[Any, ...]]:
        # 进程间的字符串哈希种子可能不同，序列化时只传递有序键。
        return _paragraph_positions, (tuple(self), True)


def _paragraph_positions(keys: Sequence[str], compact: bool) -> Union[_ParagraphPositions, Dict[str, int]]:
    """大库在段落缓存模式下用连续整数槽替代每行一个 Python 整数。"""
    if compact and len(keys) >= 4096:
        if isinstance(keys, HashRowView) and keys.rows is None and not keys.tail:
            return _ParagraphPositions(keys, keys.base.slots, {})
        # 容量取 2 的幂，装载率不超过 2/3；-1 表示尚未占用的槽。
        size = 1 << ((len(keys) * 3 - 1) // 2).bit_length()
        slots = array("i" if len(keys) <= 2**31 else "q", [-1]) * size
        mask = size - 1
        for row, key in enumerate(keys):
            slot = hash(key) & mask
            while slots[slot] != -1 and keys[slots[slot]] != key:
                slot = (slot + 1) & mask
            if slots[slot] != -1:
                # 历史数据清理首尾空白后可能重名，沿用字典的末行覆盖规则。
                break
            slots[slot] = row
        else:
            return _ParagraphPositions(keys if isinstance(keys, HashRowView) else tuple(keys), slots, {})
    return {key: row for row, key in enumerate(keys)}


def _extend_paragraph_positions(
    previous: Union[_ParagraphPositions, Dict[str, int]],
    added: Sequence[str],
    start: int,
) -> Union[_ParagraphPositions, Dict[str, int]]:
    if isinstance(previous, _ParagraphPositions):
        if not added:
            return previous
        tail = previous.added.copy()
        tail.update((key, row) for row, key in enumerate(added, start))
        return _ParagraphPositions(previous.keys_by_row, previous.slots, tail)
    positions = previous.copy()
    positions.update((key, row) for row, key in enumerate(added, start))
    return positions


@dataclass
class _TopicScoreBuffer:
    storage: np.ndarray
    exposed: bool = False


@dataclass
class _TopicScoreRows:
    """每代索引独占一个行视图。浅拷贝也会保留这个对象，阻止下次投影覆盖旧分数。"""

    buffer: _TopicScoreBuffer
    values: np.ndarray

    @classmethod
    def allocate(cls, count: int, topics: int, drift_ratio: float) -> "_TopicScoreRows":
        # 预留至多一个增量周期的行，额外容量不超过 32 MiB。只将有效行交给矩阵运算和快照。
        spare = min(max(6, round(count * drift_ratio)), count // 4, (32 * 1024**2) // (topics * 4))
        storage = np.zeros((count + spare, topics), dtype=np.float32)
        return cls(_TopicScoreBuffer(storage), storage[:count])

    def __reduce__(self) -> Tuple[Any, Tuple[np.ndarray]]:
        # pickle 和深拷贝只携带有效行，避免反序列化后视图与底层缓冲区脱离。
        return np.asarray, (self.values,)


@dataclass
class _TopicScoreUpdate:
    """保留旧存储，不强引用上一代索引的行视图。发布前在索引锁内完成计算。"""

    owner: ReferenceType[_TopicScoreRows]
    buffer: _TopicScoreBuffer
    factors: np.ndarray
    added: np.ndarray
    drift_ratio: float

    def finish(self) -> _TopicScoreRows:
        old_count = len(self.factors)
        count = old_count + len(self.added)
        source = self.buffer.storage
        if self.owner() is None and not self.buffer.exposed and count <= len(source):
            result = _TopicScoreRows(self.buffer, source[:count])
        else:
            result = _TopicScoreRows.allocate(count, source.shape[1], self.drift_ratio)
        _project_score_rows(source[:old_count], self.factors, self.added, result.values)
        return result


def _project_score_rows(source: np.ndarray, factors: np.ndarray, added: np.ndarray, result: np.ndarray) -> None:
    # 新段落也会影响旧段落的时间分位秩。逐次乘、截断，保持原有 float32 舍入顺序。
    old = result[: len(factors)]
    np.multiply(source, factors[:, None], out=old)
    np.clip(old, 0.0, 1.0, out=old)
    result[len(factors) :] = added


class _ParagraphIndexAccess:
    _topic_scores: Union[np.ndarray, _TopicScoreRows, _TopicScoreUpdate]
    _paragraph_hashes: Union[List[str], Tuple[str, ...], HashRowView]
    _paragraph_positions: Union[_ParagraphPositions, Dict[str, int]]
    _paragraph_relations: Union[_ParagraphRelationRows, List[List[Tuple[int, float]]]]

    def _score_matrix(self) -> np.ndarray:
        scores = self._topic_scores
        if isinstance(scores, _TopicScoreUpdate):
            raise RuntimeError("段落话题分数尚未完成投影")
        return scores.values if isinstance(scores, _TopicScoreRows) else scores

    @property
    def paragraph_topic_importance(self) -> np.ndarray:
        if isinstance(self._topic_scores, _TopicScoreRows):
            # 调用者可能只保留一个 NumPy 切片，其生命周期可以超过索引和原始行视图。
            self._topic_scores.buffer.exposed = True
        return self._score_matrix()

    @paragraph_topic_importance.setter
    def paragraph_topic_importance(self, scores: Union[np.ndarray, _TopicScoreRows, _TopicScoreUpdate]) -> None:
        self._topic_scores = scores

    @property
    def paragraph_hashes(self) -> List[str]:
        """只读检索共享行号表的键序列，显式访问时仍提供独立、可变的列表。"""
        if isinstance(self._paragraph_hashes, (tuple, HashRowView)):
            self._paragraph_hashes = list(self._paragraph_hashes)
        return self._paragraph_hashes

    @paragraph_hashes.setter
    def paragraph_hashes(self, keys: Union[List[str], Tuple[str, ...], HashRowView]) -> None:
        self._paragraph_hashes = keys

    @property
    def paragraph_hash_to_idx(self) -> Dict[str, int]:
        """按需恢复公开字典，外部对字典的修改继续对检索可见。"""
        if isinstance(self._paragraph_positions, _ParagraphPositions):
            self._paragraph_positions = self._paragraph_positions.as_dict()
        return self._paragraph_positions

    @paragraph_hash_to_idx.setter
    def paragraph_hash_to_idx(self, positions: Union[_ParagraphPositions, Dict[str, int]]) -> None:
        self._paragraph_positions = positions

    @property
    def paragraph_relation_lists(self) -> List[List[Tuple[int, float]]]:
        """显式读取公开列表时恢复其可变语义，后续检索也读取同一份列表。"""
        if isinstance(self._paragraph_relations, _ParagraphRelationRows):
            self._paragraph_relations = list(self._paragraph_relations)
        return self._paragraph_relations

    @paragraph_relation_lists.setter
    def paragraph_relation_lists(self, rows: Union[_ParagraphRelationRows, List[List[Tuple[int, float]]]]) -> None:
        self._paragraph_relations = rows

    def iter_paragraph_relations(self, row: int) -> Iterator[Tuple[int, float]]:
        rows = self._paragraph_relations
        if isinstance(rows, _ParagraphRelationRows):
            return rows.iter_row(row)
        return iter(rows[row])

    def _narrow_scope_rows(self, allowed: AbstractSet[str]) -> Optional[np.ndarray]:
        """仅对未暴露为可变容器的紧凑行号表反查小范围，保留全库原行序。"""
        positions = self._paragraph_positions
        if (
            not isinstance(positions, _ParagraphPositions)
            or not isinstance(self._paragraph_hashes, (tuple, HashRowView))
            or len(positions) != len(self._paragraph_hashes)
            or len(allowed) * 32 > len(positions)
        ):
            return None
        rows = np.fromiter(
            (row for key in allowed if (row := positions.get(key)) is not None),
            dtype=np.intp,
        )
        rows.sort()
        return rows


@dataclass
class TopicImportanceIndex(_ParagraphIndexAccess):
    """预求解完成的话题-图节点-记忆重要性紧凑索引（不常驻全库稠密向量或全文）。"""

    cache_key: Tuple[Any, ...]
    built_at: float
    dimension: int
    full_build_count: int
    incremental_update_count: int
    base_paragraph_count: int

    # 段落紧凑视图（正文与元数据按最终 Top-K 延迟回表读取）
    paragraph_hashes: List[str] = field()
    paragraph_hash_to_idx: Dict[str, int] = field()
    paragraph_timestamps: np.ndarray  # (N_P,), float64
    paragraph_freshness: np.ndarray  # (N_P,), float32 in [1 - strength, 1.0]
    paragraph_csls_bias: np.ndarray  # (N_P,), float32 跨粒度长度/Hubness 余弦偏置

    # 图节点紧凑视图
    node_names: List[str]
    node_hashes: List[str]
    node_name_to_idx: Dict[str, int]
    node_hash_to_idx: Dict[str, int]
    node_df: np.ndarray  # (N_V,), float32
    node_idf: np.ndarray  # (N_V,), float32
    node_csls_bias: np.ndarray  # (N_V,), float32
    literal_matcher: AhoCorasick
    pattern_to_node_indices: Dict[str, Tuple[int, ...]]

    # 关系紧凑视图
    relation_hashes: List[str]
    rel_hash_to_idx: Dict[str, int]
    relation_endpoints: np.ndarray  # (N_R, 2), int32 (-1 if missing node)
    relation_weights: np.ndarray  # (N_R,), float32
    relation_csls_bias: np.ndarray  # (N_R,), float32

    # 稀疏图算子与关联矩阵
    norm_propagation: csr_matrix  # (N_V, N_V), D^{-1/2} A D^{-1/2}
    paragraph_node_matrix: csr_matrix  # (N_P, N_V)
    paragraph_relation_matrix: csr_matrix  # (N_P, N_R)
    # 保留原构造参数；dataclass 初始化时通过继承的属性写入关联表。
    paragraph_relation_lists: List[List[Tuple[int, float]]] = field()

    # 轻量级分粒度同质探针草图（段落/实体/关系独立零分布，消除名词-陈述双峰混合偏移）
    cone_baseline: float
    para_tail_factor: float
    entity_tail_factor: float
    relation_tail_factor: float
    query_cone_shift: np.ndarray  # (D,), float32 查询侧各向异性偏移向量
    para_probe_vectors: np.ndarray  # (M_P <= 48, D), float32
    para_probe_csls_bias: np.ndarray  # (M_P <= 48,), float32
    entity_probe_vectors: np.ndarray  # (M_E <= 48, D), float32
    entity_probe_csls_bias: np.ndarray  # (M_E <= 48,), float32
    relation_probe_vectors: np.ndarray  # (M_R <= 48, D), float32
    relation_probe_csls_bias: np.ndarray  # (M_R <= 48,), float32
    fallback_para_null: Tuple[float, float]  # (mean, std)
    fallback_entity_null: Tuple[float, float]  # (mean, std)
    fallback_relation_null: Tuple[float, float]  # (mean, std)

    # 话题求解产物
    topic_count: int
    topic_smoothed_centroids: np.ndarray  # (K, D), float32
    topic_query_centroids: np.ndarray  # (K, D), float32
    global_node_pagerank: np.ndarray  # (N_V,), float32
    node_topic_importance: np.ndarray  # (N_V, K), float32 in [0, 1]
    paragraph_topic_importance: np.ndarray = field()  # (N_P, K), float32 in [0, 1]
    topic_summaries: List[TopicClusterSummary] = field(default_factory=list)


def _probe_cooccurrence_masks(
    paragraph_nodes: csr_matrix,
    paragraph_relations: csr_matrix,
    relation_endpoints: np.ndarray,
    entity_probes: np.ndarray,
    relation_probes: np.ndarray,
    paragraph_probes: np.ndarray,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """分块统计探针共同出现的段落，关联只取决于稀疏条目的位置。"""
    n_entities = len(entity_probes)
    n_relations = len(relation_probes)
    n_probes = n_entities + n_relations
    rp = np.zeros((n_relations, len(paragraph_probes)), dtype=bool)
    # 和原稠密矩阵乘法使用同一计数类型，超过 int16 范围时仍保持既有判定。
    counts = np.zeros((n_probes, n_probes), dtype=np.int16)
    if n_probes:
        endpoints = relation_endpoints[relation_probes]
        valid = endpoints >= 0
        node_ids = np.union1d(entity_probes, endpoints[valid])
        entity_cols = np.searchsorted(node_ids, entity_probes)
        endpoint_links = coo_matrix(
            (
                np.ones(np.count_nonzero(valid), dtype=bool),
                (np.searchsorted(node_ids, endpoints[valid]), np.nonzero(valid)[0]),
            ),
            shape=(len(node_ids), n_relations),
        ).tocsr()
        for start in range(0, paragraph_nodes.shape[0], 4096):
            stop = min(start + 4096, paragraph_nodes.shape[0])
            nodes = paragraph_nodes[start:stop, node_ids]
            direct = paragraph_relations[start:stop, relation_probes]
            nodes.data = np.ones(nodes.nnz, dtype=bool)
            direct.data = np.ones(direct.nnz, dtype=bool)
            nodes.sum_duplicates()
            direct.sum_duplicates()
            relations = direct.maximum(nodes @ endpoint_links)
            membership = hstack([nodes[:, entity_cols], relations], format="csr", dtype=np.int16)
            if membership.nnz * 8 >= (stop - start) * n_probes:
                # 稠密块用 BLAS 统计。每项至多累加 4096 个 1，FP32 可精确表示块内整数。
                dense = membership.toarray().astype(np.float32)
                counts += (dense.T @ dense).astype(np.int16)
                del dense
            else:
                counts += (membership.T @ membership).toarray()
            sampled = (paragraph_probes >= start) & (paragraph_probes < stop)
            if sampled.any():
                rp[:, sampled] = relations[paragraph_probes[sampled] - start].toarray().T

    overlap = counts > 0
    np.fill_diagonal(overlap, True)
    return (
        rp,
        overlap[n_entities:, :n_entities],
        overlap[:n_entities, :n_entities],
        overlap[n_entities:, n_entities:],
    )


def _valid_vector_rows(matrix: np.ndarray, valid: np.ndarray) -> np.ndarray:
    """全部有效时直接读取原矩阵；部分有效时保持原行序与连续布局。"""
    return np.ascontiguousarray(matrix) if valid.all() else matrix[valid]


def _valid_vector_mean(matrix: np.ndarray, valid: np.ndarray) -> np.ndarray:
    """跳过缺失行，沿原顺序计算 FP32 均值。单列保留 NumPy 的连续归约方式。"""
    if valid.all() or matrix.shape[1] == 1 or matrix.nbytes <= 2 * 1024**2:
        return np.mean(_valid_vector_rows(matrix, valid), axis=0)
    dimension = matrix.shape[1]
    rows = max(1, (2 * 1024**2) // (dimension * matrix.itemsize))
    work = np.empty((rows + 1, dimension), dtype=matrix.dtype)
    total = np.zeros(dimension, dtype=matrix.dtype)
    for start in range(0, len(matrix), rows):
        mask = valid[start : start + rows]
        count = int(np.count_nonzero(mask))
        if count:
            work[0] = total
            work[1 : count + 1] = matrix[start : start + rows][mask]
            np.sum(work[: count + 1], axis=0, out=total)
    np.divide(total, np.count_nonzero(valid), out=total)
    return total


def _project_rows(projection: csr_matrix, source: np.ndarray, out: Optional[np.ndarray]) -> np.ndarray:
    """按输出行拆分 CSR，保留每个实体内部的累加顺序。"""
    if out is None:
        return projection @ source
    for start in range(0, len(out), 256):
        rows = slice(start, start + 256)
        out[rows] = projection[rows] @ source
    return out


def _project_aligned_paragraphs(
    projection: csr_matrix,
    vectors: np.ndarray,
    shift: Optional[np.ndarray],
    *,
    block_bytes: int = 16 * 1024**2,
    restore: Optional[Callable[[np.ndarray], None]] = None,
    out: Optional[np.ndarray] = None,
) -> np.ndarray:
    """稀疏投影按特征列独立累加。只为当前列组创建偏移副本，不改变行内加法次序。"""
    if shift is None:
        return _project_rows(projection, vectors, out)
    rows, dimension = vectors.shape
    width = max(1, block_bytes // (max(1, rows + projection.shape[0]) * vectors.itemsize))
    if width >= dimension:
        return _project_rows(projection, vectors - shift[None, :], out)
    if restore is not None:
        # 文件映射按列处理会为每组特征重读全部行。原地平移一次，再从原始 FP16 文件恢复。
        np.subtract(vectors, shift[None, :], out=vectors)
        projected = _project_rows(projection, vectors, out)
        restore(vectors)
        return projected
    if out is None:
        out = np.empty((projection.shape[0], dimension), dtype=np.result_type(projection.dtype, vectors.dtype))
    for start in range(0, dimension, width):
        cols = slice(start, start + width)
        out[:, cols] = projection @ (vectors[:, cols] - shift[None, cols])
    return out


def _l2_normalize_rows(matrix: np.ndarray, *, copy: bool = True) -> Tuple[np.ndarray, np.ndarray]:
    """按行做 L2 归一化，返回归一化矩阵与非零行掩码。"""
    if matrix.size == 0:
        return matrix.astype(np.float32, copy=False), np.zeros((matrix.shape[0],), dtype=bool)
    out = (
        np.array(matrix, dtype=np.float32, order="C", copy=True)
        if copy
        else np.ascontiguousarray(matrix, dtype=np.float32)
    )
    valid = np.empty(out.shape[0], dtype=bool)
    # 范数按行独立计算。限制平方和除法的工作区，构建期独占的矩阵可直接覆盖。
    for start in range(0, len(out), 256):
        block = out[start : start + 256]
        norms = np.linalg.norm(block, axis=1)
        mask = norms > 1e-8
        np.divide(block, norms[:, None], out=block, where=mask[:, None])
        block[~mask] = 0.0
        valid[start : start + len(block)] = mask
    return out, valid


def _restore_paragraph_vectors(
    restore: Callable[[np.ndarray], None],
    target: np.ndarray,
    valid: np.ndarray,
) -> None:
    restore(target)
    _, recovered = _l2_normalize_rows(target, copy=False)
    if not np.array_equal(recovered, valid):
        raise RuntimeError("回读的段落向量有效行与构建开始时不一致")


def _paragraph_query_seeds(vectors: np.ndarray, valid: np.ndarray, responsibilities: np.ndarray) -> np.ndarray:
    """在还原图平滑表征前提取每个话题的段落贡献，按原行序累加去锥残差。"""
    rows, dimension = vectors.shape
    seeds = np.zeros((responsibilities.shape[1], dimension), dtype=np.float32)
    if not valid.any():
        return seeds
    shift = np.zeros(dimension, dtype=np.float32)
    if int(np.count_nonzero(valid)) >= 4:
        mean = _valid_vector_mean(vectors, valid)
        if float(np.dot(mean, mean)) > 0.14:
            shift = 0.88 * mean

    # 每列的归一化因子沿用完整的连续 FP32 归约，不能改为分块求和。
    mask = valid.astype(np.float32)
    totals = [float(np.sum(column * mask)) for column in responsibilities.T]
    block_size = max(1, (2 * 1024**2) // (dimension * vectors.itemsize))
    if dimension == 1 or rows <= block_size:
        # 单列沿用 NumPy 的连续归约顺序。
        centered, _ = _l2_normalize_rows(vectors - shift, copy=False)
        for topic, total in enumerate(totals):
            if total > 1e-8:
                weights = responsibilities[:, topic] * mask
                weights /= total
                seeds[topic] += np.sum(centered * weights[:, None], axis=0)
        return seeds

    work = np.empty((block_size + 1, dimension), dtype=np.float32)
    for start in range(0, rows, block_size):
        part = slice(start, start + block_size)
        centered, _ = _l2_normalize_rows(vectors[part] - shift, copy=False)
        current = work[: len(centered) + 1]
        for topic, total in enumerate(totals):
            if total > 1e-8:
                weights = responsibilities[part, topic] * mask[part]
                weights /= total
                current[0] = seeds[topic]
                np.multiply(centered, weights[:, None], out=current[1:])
                np.sum(current, axis=0, out=seeds[topic])
    return seeds


def _soft_assign_inplace(similarities: np.ndarray, temperature: float) -> np.ndarray:
    """用相似度的原缓冲区保存软归属概率，每步仍按原顺序做 FP32 运算。"""
    similarities -= np.max(similarities, axis=1, keepdims=True)
    similarities /= temperature
    np.clip(similarities, -30.0, 0.0, out=similarities)
    np.exp(similarities, out=similarities)
    similarities /= np.maximum(1e-8, np.sum(similarities, axis=1, keepdims=True))
    return similarities


def _rank_paragraph_scores(
    scores: np.ndarray,
    scope_rows: Optional[np.ndarray],
    total_rows: int,
    threshold: float,
    top_k: int,
) -> List[int]:
    """返回评分数组中的行号。同分可能跨越 Top-K 边界，沿用完整数组的排序次序。"""
    peak = float(np.max(scores))
    if peak < threshold:
        return []
    if total_rows >= 4096 and threshold > 0 and np.isfinite(peak):
        # 只在达标者有限时构造候选行数组；截断前多检查一行，确保末位没有并列。
        eligible = scores >= threshold
        if np.count_nonzero(eligible) <= total_rows // 16:
            candidates = np.flatnonzero(eligible)
            ordered = candidates[np.argsort(-scores[candidates])[: top_k + 1]]
            best = scores[ordered]
            if not np.any(best[1:] == best[:-1]):
                # Python 阈值可能位于相邻两个 FP32 值之间，最终比较仍使用原精度。
                return [int(i) for i in ordered[:top_k] if float(scores[i]) >= threshold]

    if scope_rows is None:
        full = scores
    else:
        full = np.zeros(total_rows, dtype=scores.dtype)
        full[scope_rows] = scores
    winners: List[int] = []
    for row in np.argsort(-full):
        if float(full[row]) < threshold:
            break
        winners.append(int(row) if scope_rows is None else int(np.searchsorted(scope_rows, row)))
        if len(winners) >= top_k:
            break
    return winners


def _normalize_topic_columns(scores: np.ndarray) -> None:
    """每个话题按列最大值归一化，空列和极小列置零。"""
    maxima = np.max(scores, axis=0)
    scores /= np.maximum(maxima, 1e-10)
    scores[:, ~(maxima > 1e-10)] = 0.0


def _deterministic_sample_indices(total: int, max_count: int) -> np.ndarray:
    """确定性均匀步长采样索引，避免随机种子漂移。"""
    if total <= 0 or max_count <= 0:
        return np.zeros((0,), dtype=np.int32)
    if total <= max_count:
        return np.arange(total, dtype=np.int32)
    return np.linspace(0, total - 1, num=max_count, dtype=np.int32)


def _estimate_query_null_distribution(
    query_vecs: np.ndarray,
    probe_vecs: np.ndarray,
    fallback: Tuple[float, float],
    probe_csls_bias: Optional[np.ndarray] = None,
    csls_weight: float = 0.0,
) -> Tuple[np.ndarray, np.ndarray]:
    """用分粒度同质探针草图估计每条消息与无关语料的无偏背景余弦均值 μ_0 与标准差 σ_0。

    当启用 CSLS 去偏时同步扣除探针项偏置，确保背景零分布与候选打分处于完全一致的度量空间；
    仅使用探针分布的下 58% 截尾主体估计标准差，并对 38% 分位值做标准正态截断中心偏差补偿 (+0.28σ)，
    消除分位估计偏低导致的假阳性膨胀。
    """
    num_q = int(query_vecs.shape[0])
    if probe_vecs.shape[0] < 4:
        mu = np.full((num_q,), float(fallback[0]), dtype=np.float32)
        sigma = np.full((num_q,), max(0.03, float(fallback[1])), dtype=np.float32)
        return mu, sigma

    sims = query_vecs @ probe_vecs.T  # (M, M_probe)
    if probe_csls_bias is not None and probe_csls_bias.shape[0] == probe_vecs.shape[0] and csls_weight > 0.0:
        sims = sims - float(csls_weight) * probe_csls_bias[None, :]
    q38_arr = np.quantile(sims, 0.38, axis=1)
    upper_cut = np.quantile(sims, 0.58, axis=1, keepdims=True)
    mu_arr = np.zeros((num_q,), dtype=np.float32)
    sigma_arr = np.zeros((num_q,), dtype=np.float32)

    for i in range(num_q):
        q38_val = float(q38_arr[i])
        bulk = sims[i, sims[i] <= float(upper_cut[i, 0]) + 1e-7]
        if bulk.size >= 3:
            mad = float(np.median(np.abs(bulk - float(np.median(bulk)))))
            raw_bulk_std = max(1.4826 * mad, float(np.std(bulk))) / 0.675
        else:
            raw_bulk_std = float(fallback[1])

        headroom = max(0.15, 1.0 - max(0.0, q38_val))
        pop_std = float(fallback[1])
        if raw_bulk_std <= 1e-3:
            # 仅对零方差正交合成测试向量启用合成安全下界，不扭曲真实稀疏/稠密嵌入的经验标准差
            sigma_i = 0.055 * headroom
            mu_i = q38_val
        else:
            # 经验贝叶斯方差收缩：将单句小样本截尾标准差向全库 2000+ 无关对总体标准差收缩，消除 Student-t 分母塌缩假阳性
            if pop_std > 1e-3:
                eb_std = sqrt(0.50 * (raw_bulk_std * raw_bulk_std) + 0.50 * (pop_std * pop_std))
                sigma_i = max(0.012 * headroom, 0.90 * pop_std, eb_std)
            else:
                sigma_i = max(0.012 * headroom, raw_bulk_std)
            mu_i = q38_val + 0.305 * sigma_i

        mu_arr[i] = mu_i
        sigma_arr[i] = sigma_i

    return mu_arr, sigma_arr


def _evt_noise_ceiling(
    pool_size: int,
    scale: float,
    *,
    num_queries: int = 1,
    alpha: float = 0.032,
    probe_count: int = 48,
) -> float:
    """按 Šidák 极值分位结合 Cornish-Fisher 有限探针自由度校正求解精确噪声上界。"""
    eff_pool = float(max(4, int(pool_size))) ** 0.82
    eff_trials = max(4.0, float(max(1, int(num_queries))) * eff_pool)
    tail_p = min(0.20, max(1e-8, float(alpha) / eff_trials))
    two_neg_ln_p = -2.0 * log(tail_p)
    z_alpha = sqrt(max(1.80, two_neg_ln_p - log(max(1.0, 3.14159265 * two_neg_ln_p))))
    # 有限探针估计 (μ_0, σ_0) 引入 Student-t 重尾，按有效自由度 ν 做一阶 Cornish-Fisher 膨胀校正
    nu_eff = max(14.0, 0.75 * float(max(8, int(probe_count))))
    t_alpha = z_alpha + (z_alpha * z_alpha * z_alpha + z_alpha) / (4.0 * nu_eff)
    return float(scale) * t_alpha


def _compute_temporal_freshness(timestamps: np.ndarray, strength: float) -> np.ndarray:
    """将段落时间戳映射为平滑时效因子 [1 - strength, 1.0]，使新近状态修订自然优先于陈旧记录。"""
    n = int(timestamps.shape[0])
    if n == 0 or strength <= 0.0:
        return np.ones((n,), dtype=np.float32)
    valid = timestamps > 0.0
    if int(np.sum(valid)) < 2:
        return np.ones((n,), dtype=np.float32)
    t_vals = timestamps[valid]
    t_min = float(np.min(t_vals))
    t_max = float(np.max(t_vals))
    del t_vals
    span_sec = t_max - t_min
    if span_sec <= 5.0:
        return np.ones((n,), dtype=np.float32)

    # 同时结合时间跨度归一化与分位秩；跨度不足 10 分钟时平滑衰减强度，消除批量导入毫秒级先后偏置
    span_maturity = min(1.0, span_sec / 600.0)
    order = np.argsort(timestamps)
    ranks = np.empty((n,), dtype=np.float32)
    ranks[order] = np.linspace(0.0, 1.0, num=n, dtype=np.float32)
    del order
    eff_s = float(np.clip(strength, 0.0, 0.40)) * span_maturity
    # 分位秩必须在全库排序后计算。后续运算逐行独立，按块覆盖已使用的秩。
    for start in range(0, n, 65536):
        rows = slice(start, start + 65536)
        span_norm = np.clip((timestamps[rows] - t_min) / span_sec, 0.0, 1.0)
        blended = 0.5 * span_norm.astype(np.float32) + 0.5 * ranks[rows]
        ranks[rows] = np.where(valid[rows], (1.0 - eff_s) + eff_s * blended, 1.0 - 0.5 * eff_s)
    return ranks


def _is_specific_literal_pattern(pattern: str, df: float, num_paragraphs: int) -> bool:
    """判定实体词或别名是否具备足够的字面唤醒特异性（过滤泛化高频词与过短噪声）。"""
    clean = pattern.strip().lower()
    if len(clean) < 2 or clean in _GENERIC_STOP_ENTITIES:
        return False
    if _PURE_NOISE_RE.match(clean) or _REPEATED_LAUGH_RE.match(clean):
        return False
    # 双字词若在超过 35% 的段落中泛化出现（且段落数 >= 8），不再作为无条件字面强锚点
    if len(clean) == 2 and num_paragraphs >= 8 and df > max(3.0, 0.35 * float(num_paragraphs)):
        return False
    return True


def _has_conflicting_slot_tokens(name_u: str, name_v: str) -> bool:
    """检测两个实体名是否包含互斥的数值、日期或星期槽位（如“周一”与“周五”、“800”与“1000”），防止连出伪同义边。"""
    toks_u = set(_SLOT_CONFLICT_TOKEN_RE.findall(name_u.lower()))
    if not toks_u:
        return False
    toks_v = set(_SLOT_CONFLICT_TOKEN_RE.findall(name_v.lower()))
    if not toks_v:
        return False
    return toks_u != toks_v


def _large_matrix_buffer(
    allocate: Optional[Callable[[Tuple[int, int]], np.ndarray]],
    rows: int,
    columns: int,
) -> Optional[np.ndarray]:
    """只有已指定临时目录且 FP32 中间矩阵超过回读缓冲区时才使用文件映射。"""
    if allocate is None or rows * columns * 4 <= VectorStore.REPLAY_BUFFER_BYTES:
        return None
    return allocate((rows, columns))


def _compute_csls_item_bias(
    item_vectors: np.ndarray,
    item_valid: np.ndarray,
    ref_probes: np.ndarray,
    *,
    vector_buffer: Optional[Callable[[Tuple[int, int]], np.ndarray]] = None,
) -> np.ndarray:
    """计算一维 CSLS 局部背景余弦偏置（仅占 4B/项）：同时抑制向量空间全能 Hub 并补偿长对话块的余弦稀释。"""
    n_items = int(item_vectors.shape[0])
    if n_items == 0 or ref_probes.shape[0] < 4 or int(np.sum(item_valid)) < 3:
        return np.zeros((n_items,), dtype=np.float32)

    # (N, M_probe)
    sims = np.matmul(item_vectors, ref_probes.T, out=_large_matrix_buffer(vector_buffer, n_items, len(ref_probes)))
    item_bg = np.quantile(sims, 0.45, axis=1, overwrite_input=True)
    del sims
    corpus_center = float(np.median(item_bg[item_valid]))
    bias = np.where(item_valid, np.clip(item_bg - corpus_center, -0.10, 0.14), 0.0)
    return bias.astype(np.float32, copy=False)


def _estimate_tail_skewness_factor(sim_values: np.ndarray) -> Tuple[float, float, float]:
    """从已剔除结构共现对的无关探针交叉余弦样本估计无偏 (μ, σ) 及右尾重度校准系数 λ_tail ∈ [0.94, 1.22]。"""
    flat = sim_values.ravel()
    if flat.size < 8:
        mu = float(np.median(flat)) if flat.size > 0 else 0.0
        std = max(0.055, float(np.std(flat))) if flat.size > 1 else 0.08
        return mu, std, 1.0

    q38 = float(np.quantile(flat, 0.38))
    upper = float(np.quantile(flat, 0.58))
    bulk = flat[flat <= upper + 1e-7]
    if bulk.size >= 4:
        mad = float(np.median(np.abs(bulk - float(np.median(bulk)))))
        raw_bulk_std = max(1.4826 * mad, float(np.std(bulk))) / 0.675
    else:
        raw_bulk_std = float(np.std(flat))

    headroom = max(0.15, 1.0 - max(0.0, q38))
    if raw_bulk_std <= 1e-3:
        sigma = 0.055 * headroom
        mu = q38
    else:
        sigma = max(0.012 * headroom, raw_bulk_std)
        mu = q38 + 0.28 * raw_bulk_std

    if flat.size >= 16 and raw_bulk_std > 1e-3:
        # 标准正态下 (q_90 - q_38) / σ = 1.2816 - (-0.3055) = 1.5871；以此度量真实无关对的右尾重度
        q90 = float(np.quantile(flat, 0.90))
        emp_span90 = (q90 - q38) / sigma
        tail_factor = float(np.clip(emp_span90 / 1.5871, 0.94, 1.22))
    else:
        tail_factor = 1.0

    return mu, sigma, tail_factor


class TopicImportanceSolver:
    """无监督软话题发现、去偏重要性求解与在线增量投影器。"""

    def __init__(self, config: Optional[TopicGraphConfig] = None):
        self.config = config or TopicGraphConfig()

    def _build_literal_matcher(
        self,
        *,
        node_names: List[str],
        node_df: np.ndarray,
        num_paragraphs: int,
    ) -> Tuple[AhoCorasick, Dict[str, Tuple[int, ...]]]:
        """根据图中的实体名构建自动机，过滤泛化词。"""
        pattern_buckets: Dict[str, List[int]] = {}
        for u_idx, name in enumerate(node_names):
            low = name.strip().lower()
            if _is_specific_literal_pattern(low, float(node_df[u_idx]), num_paragraphs):
                pattern_buckets.setdefault(low, []).append(u_idx)

        matcher = AhoCorasick.from_patterns(pattern_buckets)
        frozen_map: Dict[str, Tuple[int, ...]] = {pat: tuple(indices) for pat, indices in pattern_buckets.items()}
        return matcher, frozen_map

    @staticmethod
    def _fetch_vectors_matrix(
        store: VectorStore,
        ids: Sequence[str],
        dimension: int,
        *,
        typed_prefix: str = "",
        id_to_pos: Optional[Mapping[str, int]] = None,
        vector_buffer: Optional[Callable[[Tuple[int, int]], np.ndarray]] = None,
    ) -> Tuple[np.ndarray, np.ndarray]:
        """按分批流式接口读取构建期临时归一化向量矩阵（构建完成后即释放，不驻留索引）。"""
        count = len(ids)
        valid = np.zeros(count, dtype=bool)
        if count == 0:
            return np.empty((0, dimension), dtype=np.float32), valid

        matrix: Optional[np.ndarray] = None
        # 全量构建已为三类向量建立行号表。增量构建只给新增的局部矩阵编号。
        if id_to_pos is None:
            id_to_pos = {item: idx for idx, item in enumerate(ids)}
        for prefix in (typed_prefix, "") if typed_prefix else ("",):
            requested = ids
            if prefix:
                requested = [f"{prefix}{key}" for key in ids]
            elif typed_prefix:
                # 带类型 ID 优先，只为尚未读到的行查旧版 ID。
                requested = [key for idx, key in enumerate(ids) if not valid[idx]]
            if len(requested) == 0:
                continue
            for batch in store.iter_vectors_by_ids(requested, batch_size=1024):
                for key, vector in batch.items():
                    if not key.startswith(prefix):
                        continue
                    pos = id_to_pos.get(key.removeprefix(prefix))
                    if pos is None or vector.shape != (dimension,):
                        continue
                    if matrix is None:
                        shape = (count, dimension)
                        matrix = (
                            vector_buffer(shape) if vector_buffer is not None else np.zeros(shape, dtype=np.float32)
                        )
                    matrix[pos] = vector
                    valid[pos] = True

        if matrix is None:
            # 整池无命中时，所有行共享只读零值，仍按原形状参与后续计算。
            return np.broadcast_to(np.float32(0), (count, dimension)), valid
        if vector_buffer is not None:
            matrix[~valid] = 0.0
        return _l2_normalize_rows(matrix, copy=False)

    @staticmethod
    def _paragraph_timeline(
        metadata_store: MetadataStore,
        existing: Optional[TopicImportanceIndex] = None,
        *,
        hash_references: Optional[Union[Dict[str, str], PackedHashRows]] = None,
    ) -> Tuple[Union[List[str], HashRowView], np.ndarray, bool]:
        """按哈希读时间戳。增量时复用旧行号，只保留新增的哈希，并用位图检查删除。"""
        previous = existing._paragraph_positions if existing is not None else {}
        seen = np.zeros(len(previous), dtype=bool)
        timestamps = np.empty(len(previous), dtype=np.float64)
        added: List[str] = []
        added_times = array("d")
        base = hash_references if isinstance(hash_references, PackedHashRows) and existing is None else None
        source_rows: Optional[array] = None
        # 全量按哈希建行号。增量只需对新增项排序，老记录按表顺序读取，避免逐条回表。
        query = "SELECT hash, COALESCE(event_time_end, event_time, updated_at, created_at, 0.0) AS eff_time"
        if existing is None:
            query += " FROM paragraphs WHERE is_deleted IS NULL OR is_deleted = 0 ORDER BY hash ASC"
        else:
            query += " FROM paragraphs NOT INDEXED WHERE is_deleted IS NULL OR is_deleted = 0"
        for row in metadata_store.iter_query(query):
            key = str(row["hash"]).strip()
            if not key:
                continue
            timestamp = float(row["eff_time"] or 0.0)
            pos = previous.get(key)
            if pos is None:
                if base is not None:
                    # 两边均按完整哈希排序。首个差异出现后才需要保存 SQL 行到向量行的对应关系。
                    row_index = len(added_times)
                    if source_rows is None and (row_index >= len(base) or base[row_index] != key):
                        source_rows = array("i", range(row_index))
                    if source_rows is not None:
                        source = base.find(key)
                        if source < 0:
                            source = ~len(added)
                            added.append(key)
                        source_rows.append(source)
                elif existing is None:
                    # 只有相同的字符串可以复用，向量缺失或已删除都不改变段落的可见性。
                    added.append(hash_references.get(key, key) if isinstance(hash_references, dict) else key)
                else:
                    added.append(str(row["hash"]))
                added_times.append(timestamp)
            else:
                seen[pos] = True
                timestamps[pos] = timestamp
        if not seen.all():
            return [], np.empty(0, dtype=np.float64), True
        if added_times:
            tail = np.asarray(added_times, dtype=np.float64)
            if existing is not None:
                order = sorted(range(len(added)), key=added.__getitem__)
                added = [added[i].strip() for i in order]
                tail = tail[order]
            timestamps = np.concatenate((timestamps, tail)) if previous else tail
        if base is not None:
            if source_rows is None and len(added_times) != len(base):
                source_rows = array("i", range(len(added_times)))
            return HashRowView(base, source_rows, tuple(added)), timestamps, False
        return added, timestamps, False

    @staticmethod
    def _read_graph_links(
        metadata_store: MetadataStore,
        paragraph_hash_to_idx: Mapping[str, int],
        node_names: List[str],
        node_name_to_idx: Dict[str, int],
        node_hash_to_idx: Dict[str, int],
        *,
        collect_grounding: bool,
    ) -> _TopicLinks:
        """用紧凑的边表对齐实体和关系。正文只顺序读取一遍，不随索引驻留。"""
        num_paragraphs = len(paragraph_hash_to_idx)
        num_nodes = len(node_names)
        # 段落行号表已排除删除项。实体关联的主键唯一，构造 CSR 时按列号归并，
        # 直接扫描关联表即可，避免为每条边再查一次段落正文所在的表页。
        pe_rows = (
            metadata_store.iter_query(
                """
                SELECT pe.paragraph_hash, pe.entity_hash, COALESCE(pe.mention_count, 1) AS mention_count
                FROM paragraph_entities pe
                """
            )
            if num_paragraphs > 0 and num_nodes > 0
            else []
        )

        node_df = np.zeros((num_nodes,), dtype=np.float32)
        entities = _PendingLinks(num_paragraphs, num_nodes)
        for row in pe_rows:
            p_idx = paragraph_hash_to_idx.get(str(row["paragraph_hash"]))
            u_idx = node_hash_to_idx.get(str(row["entity_hash"]))
            if p_idx is None or u_idx is None:
                continue
            mention_count = max(1, int(row["mention_count"]))
            node_df[u_idx] += 1.0
            entities.append(p_idx, u_idx, log(1.0 + float(mention_count)))

        # 读取活跃关系与支撑映射，融合置信度与记忆保持强度 retention_strength。
        rel_rows = metadata_store.iter_query(
            """
            SELECT hash, subject, predicate, object,
                   COALESCE(confidence, 1.0) AS confidence,
                   COALESCE(retention_strength, 1.0) AS retention_strength
            FROM relations
            WHERE (is_inactive IS NULL OR is_inactive = 0)
            ORDER BY hash ASC
            """
        )
        relation_hashes: List[str] = []
        relation_triples: List[Tuple[str, str, str]] = []
        relation_endpoints_list = array("i")
        relation_weight_list = array("f")
        rel_hash_to_idx: Dict[str, int] = {}

        for row in rel_rows:
            r_hash = str(row["hash"]).strip()
            if not r_hash:
                continue
            subj = str(row["subject"] or "").strip().lower()
            pred = str(row["predicate"] or "").strip().lower()
            obj = str(row["object"] or "").strip().lower()
            conf = max(0.05, float(row["confidence"]))
            ret_s = max(0.20, min(1.25, float(row["retention_strength"])))
            u_idx = node_name_to_idx.get(subj, -1)
            v_idx = node_name_to_idx.get(obj, -1)
            rel_hash_to_idx[r_hash] = len(relation_hashes)
            relation_hashes.append(r_hash)
            relation_triples.append((subj, pred, obj))
            relation_endpoints_list.extend((u_idx, v_idx))
            relation_weight_list.append(conf * (0.75 + 0.25 * ret_s))

        num_relations = len(relation_hashes)
        relation_endpoints = (
            np.asarray(relation_endpoints_list, dtype=np.int32).reshape(-1, 2)
            if num_relations > 0
            else np.zeros((0, 2), dtype=np.int32)
        )
        relation_weights = (
            np.asarray(relation_weight_list, dtype=np.float32)
            if num_relations > 0
            else np.zeros((0,), dtype=np.float32)
        )

        pr_rows = (
            metadata_store.iter_query(
                """
                SELECT pr.paragraph_hash, pr.relation_hash
                FROM paragraph_relations pr
                JOIN paragraphs p ON p.hash = pr.paragraph_hash
                WHERE (p.is_deleted IS NULL OR p.is_deleted = 0)
                """
            )
            if num_paragraphs > 0 and num_relations > 0
            else []
        )
        relations = _PendingLinks(num_paragraphs, num_relations)
        for row in pr_rows:
            p_idx = paragraph_hash_to_idx.get(str(row["paragraph_hash"]))
            r_idx = rel_hash_to_idx.get(str(row["relation_hash"]))
            if p_idx is not None and r_idx is not None:
                relations.append(p_idx, r_idx, float(relation_weights[r_idx]))

        grounded = [array(entities.paragraphs.typecode) for _ in range(num_nodes)] if collect_grounding else []
        if entities.targets or relations.targets:
            # 沿用 SQLite LOWER 的大小写语义，同一段落的所有关联复用同一份文本。
            for row in metadata_store.iter_query(
                """
                SELECT hash, LOWER(content) AS content_low FROM paragraphs NOT INDEXED
                WHERE is_deleted IS NULL OR is_deleted = 0
                """
            ):
                p_idx = paragraph_hash_to_idx.get(str(row["hash"]).strip())
                if p_idx is None:
                    continue
                text_low = str(row["content_low"] or "")
                edge = entities.head[p_idx]
                while edge >= 0:
                    u_idx = entities.targets[edge]
                    node_name = node_names[u_idx]
                    if node_name and node_name.lower() in text_low:
                        if collect_grounding:
                            grounded[u_idx].append(p_idx)
                    else:
                        entities.weights[edge] *= 0.55
                    edge = entities.previous[edge]
                edge = relations.head[p_idx]
                while edge >= 0:
                    subj, pred, obj = relation_triples[relations.targets[edge]]
                    subj_in = bool(subj and subj in text_low)
                    obj_in = bool(obj and obj in text_low)
                    if subj_in and obj_in:
                        grounding = 1.0
                    elif subj_in or obj_in:
                        grounding = 0.62 if pred and pred in text_low else 0.50
                    else:
                        grounding = 0.25
                    relations.weights[edge] *= grounding
                    edge = relations.previous[edge]
        del relation_triples
        # 正文按表顺序读取，段落行号按哈希分配。原地排序后只需判断两表是否有交集。
        for rows in grounded:
            if len(rows) > 1:
                np.asarray(rows).sort()

        node_idf = (np.log((float(num_paragraphs) + 1.0) / (node_df + 1.0)) + 1.0).astype(np.float32, copy=False)
        if entities.targets:
            columns = np.asarray(entities.targets)
            weighted_vals = np.asarray(entities.weights, dtype=np.float32) * node_idf[columns]
            raw_pn = coo_matrix(
                (weighted_vals, (np.asarray(entities.paragraphs), columns)),
                shape=(num_paragraphs, num_nodes),
                dtype=np.float32,
            ).tocsr()
            del weighted_vals, columns
            row_sums = np.asarray(raw_pn.sum(axis=1)).ravel()
            inv_row = np.zeros_like(row_sums, dtype=np.float32)
            nz_rows = row_sums > 1e-8
            inv_row[nz_rows] = 1.0 / np.sqrt(row_sums[nz_rows])
            paragraph_node_matrix = (diags(inv_row) @ raw_pn).tocsr()
        else:
            raw_pn = csr_matrix((num_paragraphs, num_nodes), dtype=np.float32)
            paragraph_node_matrix = raw_pn
        del entities
        paragraph_relation_matrix, paragraph_relation_lists = _ParagraphRelationRows.build(
            relations.paragraphs,
            relations.targets,
            relations.weights,
            (num_paragraphs, num_relations),
        )
        return _TopicLinks(
            node_df,
            node_idf,
            raw_pn,
            paragraph_node_matrix,
            grounded,
            relation_hashes,
            rel_hash_to_idx,
            relation_endpoints,
            relation_weights,
            paragraph_relation_matrix,
            paragraph_relation_lists,
        )

    def build_index(
        self,
        *,
        paragraph_vector_store: VectorStore,
        graph_vector_store: VectorStore,
        graph_snapshot: GraphSnapshot,
        metadata_store: MetadataStore,
        cache_key: Tuple[Any, ...],
        previous_full_builds: int = 0,
        vector_buffer: Optional[Callable[[Tuple[int, int]], np.ndarray]] = None,
    ) -> TopicImportanceIndex:
        """从存储层构建紧凑话题重要性索引（构建期临时向量矩阵在函数返回时即释放）。"""
        with ExitStack() as readers:
            return self._build_index(
                paragraph_vector_store=paragraph_vector_store,
                graph_vector_store=graph_vector_store,
                graph_snapshot=graph_snapshot,
                metadata_store=metadata_store,
                cache_key=cache_key,
                previous_full_builds=previous_full_builds,
                readers=readers,
                vector_buffer=vector_buffer,
            )

    def _build_index(
        self,
        *,
        paragraph_vector_store: VectorStore,
        graph_vector_store: VectorStore,
        graph_snapshot: GraphSnapshot,
        metadata_store: MetadataStore,
        cache_key: Tuple[Any, ...],
        previous_full_builds: int,
        readers: ExitStack,
        vector_buffer: Optional[Callable[[Tuple[int, int]], np.ndarray]],
    ) -> TopicImportanceIndex:
        started = time.perf_counter()
        dimension = int(paragraph_vector_store.dimension)

        # 1. 读取段落标识与时间戳（不把全文和元数据字典常驻内存）
        paragraph_hashes, paragraph_timestamps, _ = self._paragraph_timeline(
            metadata_store,
            hash_references=paragraph_vector_store.snapshot_hash_references(compact=True),
        )
        num_paragraphs = len(paragraph_hashes)
        compact = isinstance(paragraph_vector_store, VectorStore) and paragraph_vector_store.index_cache_bytes > 0
        paragraph_hash_to_idx = _paragraph_positions(paragraph_hashes, compact)
        use_replay = (
            compact
            and len(paragraph_hash_to_idx) == num_paragraphs
            and num_paragraphs * dimension * 4
            > max(
                paragraph_vector_store.REPLAY_BUFFER_BYTES,
                paragraph_vector_store.index_cache_bytes,
            )
        )
        if vector_buffer is not None:
            if len(paragraph_hash_to_idx) != num_paragraphs:
                raise ValueError("段落标识重复，无法按行回读临时矩阵")
            use_replay = True
        restore = (
            readers.enter_context(paragraph_vector_store.open_vector_replay(paragraph_hash_to_idx))
            if use_replay
            else None
        )
        paragraph_freshness = _compute_temporal_freshness(
            paragraph_timestamps,
            float(self.config.temporal_freshness_strength),
        )

        if restore is not None:
            shape = (num_paragraphs, dimension)
            paragraph_vectors = vector_buffer(shape) if vector_buffer is not None else np.empty(shape, dtype=np.float32)
            restore(paragraph_vectors)
            paragraph_vectors, paragraph_has_vector = _l2_normalize_rows(paragraph_vectors, copy=False)
        elif use_replay:
            paragraph_vectors = np.broadcast_to(np.float32(0), (num_paragraphs, dimension))
            paragraph_has_vector = np.zeros(num_paragraphs, dtype=bool)
        else:
            paragraph_vectors, paragraph_has_vector = self._fetch_vectors_matrix(
                paragraph_vector_store,
                paragraph_hashes,
                dimension,
                id_to_pos=paragraph_hash_to_idx,
            )

        # 2. 对齐一致性图快照与节点向量
        node_names = list(graph_snapshot.node_names)
        raw_adj = graph_snapshot.raw_adj
        num_nodes = len(node_names)
        node_name_to_idx = {name: idx for idx, name in enumerate(node_names)}
        node_hashes = [compute_hash(name) for name in node_names]
        node_hash_to_idx = {h: idx for idx, h in enumerate(node_hashes)}

        node_vectors, node_has_vector = self._fetch_vectors_matrix(
            graph_vector_store,
            node_hashes,
            dimension,
            typed_prefix="entity:",
            id_to_pos=node_hash_to_idx,
            vector_buffer=vector_buffer,
        )

        # 3. 构建段落-节点关联矩阵与节点 IDF
        links = self._read_graph_links(
            metadata_store,
            paragraph_hash_to_idx,
            node_names,
            node_name_to_idx,
            node_hash_to_idx,
            collect_grounding=True,
        )
        node_df, node_idf = links.node_df, links.node_idf
        paragraph_node_matrix = links.paragraph_node_matrix
        raw_pn, node_grounded_paragraphs = links.raw_pn, links.grounded
        literal_matcher, pattern_to_node_indices = self._build_literal_matcher(
            node_names=node_names,
            node_df=node_df,
            num_paragraphs=num_paragraphs,
        )

        # 4. 读取活跃关系与支撑映射
        relation_hashes, rel_hash_to_idx = links.relation_hashes, links.rel_hash_to_idx
        relation_endpoints, relation_weights = links.relation_endpoints, links.relation_weights
        paragraph_relation_matrix = links.paragraph_relation_matrix
        paragraph_relation_lists = links.paragraph_relation_lists
        del links
        num_relations = len(relation_hashes)
        relation_vectors, relation_has_vector = self._fetch_vectors_matrix(
            graph_vector_store,
            relation_hashes,
            dimension,
            typed_prefix="relation:",
            id_to_pos=rel_hash_to_idx,
            vector_buffer=vector_buffer,
        )

        # 5. 构建段落/实体/关系三池同质探针草图、一维 CSLS 偏置与剔除共现污染的后备零分布参数
        sketch_k = min(48, max(16, int(self.config.probe_sketch_size)))
        valid_p_idx = np.flatnonzero(paragraph_has_vector)
        p_sample_idx = valid_p_idx[_deterministic_sample_indices(int(valid_p_idx.size), sketch_k)]
        para_probe_vectors = (
            paragraph_vectors[p_sample_idx].copy()
            if p_sample_idx.size > 0
            else np.zeros((0, dimension), dtype=np.float32)
        )

        valid_e_idx = np.flatnonzero(node_has_vector)
        e_take = valid_e_idx[_deterministic_sample_indices(int(valid_e_idx.size), sketch_k)]
        entity_probe_vectors = (
            node_vectors[e_take].copy() if e_take.size > 0 else np.zeros((0, dimension), dtype=np.float32)
        )

        valid_r_idx = np.flatnonzero(relation_has_vector)
        r_take = valid_r_idx[_deterministic_sample_indices(int(valid_r_idx.size), sketch_k)]
        relation_probe_vectors = (
            relation_vectors[r_take].copy() if r_take.size > 0 else np.zeros((0, dimension), dtype=np.float32)
        )

        # 用句级参考探针（优先关系探针，回退段落/实体探针）计算各池一维 CSLS 偏置，匹配在线短句查询粒度
        query_like_probes = (
            relation_probe_vectors
            if relation_probe_vectors.shape[0] >= 4
            else (para_probe_vectors if para_probe_vectors.shape[0] >= 4 else entity_probe_vectors)
        )
        paragraph_csls_bias = _compute_csls_item_bias(
            paragraph_vectors,
            paragraph_has_vector,
            query_like_probes,
            vector_buffer=vector_buffer,
        )
        node_csls_bias = _compute_csls_item_bias(
            node_vectors,
            node_has_vector,
            query_like_probes,
            vector_buffer=vector_buffer,
        )
        relation_csls_bias = _compute_csls_item_bias(
            relation_vectors,
            relation_has_vector,
            query_like_probes,
            vector_buffer=vector_buffer,
        )

        para_probe_csls_bias = (
            paragraph_csls_bias[p_sample_idx].copy() if p_sample_idx.size > 0 else np.zeros((0,), dtype=np.float32)
        )
        entity_probe_csls_bias = node_csls_bias[e_take].copy() if e_take.size > 0 else np.zeros((0,), dtype=np.float32)
        relation_probe_csls_bias = (
            relation_csls_bias[r_take].copy() if r_take.size > 0 else np.zeros((0,), dtype=np.float32)
        )

        # 构建实体/关系探针与段落的结构共现掩码，确保右尾偏度仅在真正无关的跨案例负样本对上统计
        rp_cooccur, re_cooccur, ee_cooccur, rr_cooccur = _probe_cooccurrence_masks(
            paragraph_node_matrix,
            paragraph_relation_matrix,
            relation_endpoints,
            e_take,
            r_take,
            p_sample_idx,
        )

        (
            cone_baseline,
            para_tail_factor,
            entity_tail_factor,
            relation_tail_factor,
            query_cone_shift,
            fallback_para_null,
            fallback_entity_null,
            fallback_relation_null,
        ) = self._calibrate_fallback_nulls(
            para_probe_vectors=para_probe_vectors,
            para_probe_csls_bias=para_probe_csls_bias,
            entity_probe_vectors=entity_probe_vectors,
            entity_probe_csls_bias=entity_probe_csls_bias,
            relation_probe_vectors=relation_probe_vectors,
            relation_probe_csls_bias=relation_probe_csls_bias,
            rp_cooccur_mask=rp_cooccur,
            re_cooccur_mask=re_cooccur,
            ee_cooccur_mask=ee_cooccur,
            rr_cooccur_mask=rr_cooccur,
            csls_weight=float(self.config.csls_debias_weight),
            dimension=dimension,
        )

        # 6. 构建结构+模型自适应互近邻同义补边增强图与传播算子
        augmented_adj, norm_propagation, col_stochastic, dangling_mask = self._build_augmented_graph(
            raw_adj=raw_adj,
            node_names=node_names,
            node_vectors=node_vectors,
            node_has_vector=node_has_vector,
            node_csls_bias=node_csls_bias,
            node_grounded_paragraphs=node_grounded_paragraphs,
            vector_buffer=vector_buffer,
        )
        edge_count = augmented_adj.nnz
        del augmented_adj, node_grounded_paragraphs

        # 7. 图平滑表征 + 跨粒度子流形对齐 + 残差子空间尺度不变软分配球面 EM
        contextual_node_vecs, features = self._compute_graph_smoothed_representations(
            paragraph_vectors=paragraph_vectors,
            paragraph_has_vector=paragraph_has_vector,
            node_vectors=node_vectors,
            node_has_vector=node_has_vector,
            raw_pn=raw_pn,
            norm_propagation=norm_propagation,
            dimension=dimension,
            restore=restore if vector_buffer is not None else None,
            vector_buffer=vector_buffer,
        )

        del raw_pn
        topic_smoothed_centroids, soft_para_responsibilities, smoothed_para_vecs, query_seeds = (
            self._discover_soft_topics(features, restore=restore, vector_buffer=vector_buffer)
        )
        readers.close()
        del restore
        topic_count = int(topic_smoothed_centroids.shape[0])
        # 后续只读取每段对各话题的分数，提前释放维度更大的平滑向量。
        # 整池没有有效段落向量时话题中心为零，段落的语义得分也为零。
        score_rows = None
        if isinstance(paragraph_hash_to_idx, _ParagraphPositions) and topic_count:
            score_rows = _TopicScoreRows.allocate(num_paragraphs, topic_count, self.config.incremental_drift_ratio)
            raw_para_sem = score_rows.values
            if smoothed_para_vecs is not None:
                np.matmul(smoothed_para_vecs, topic_smoothed_centroids.T, out=raw_para_sem)
        else:
            raw_para_sem = (
                np.zeros_like(soft_para_responsibilities)
                if smoothed_para_vecs is None
                else smoothed_para_vecs @ topic_smoothed_centroids.T
            )
        del smoothed_para_vecs, features, paragraph_vectors

        # 8. 求解去偏话题重要性与跨子流形对齐的话题查询中心
        (
            global_pr,
            node_topic_importance,
            paragraph_topic_importance,
            topic_query_centroids,
            topic_summaries,
        ) = self._solve_topic_importance(
            topic_smoothed_centroids=topic_smoothed_centroids,
            soft_para_responsibilities=soft_para_responsibilities,
            paragraph_hashes=paragraph_hashes,
            paragraph_query_seeds=query_seeds,
            paragraph_freshness=paragraph_freshness,
            raw_para_sem=raw_para_sem,
            node_names=node_names,
            node_vectors=node_vectors,
            node_has_vector=node_has_vector,
            contextual_node_vecs=contextual_node_vecs,
            node_idf=node_idf,
            relation_endpoints=relation_endpoints,
            relation_weights=relation_weights,
            relation_vectors=relation_vectors,
            relation_has_vector=relation_has_vector,
            paragraph_node_matrix=paragraph_node_matrix,
            paragraph_relation_matrix=paragraph_relation_matrix,
            col_stochastic=col_stochastic,
            dangling_mask=dangling_mask,
            query_cone_shift=query_cone_shift,
            dimension=dimension,
        )

        elapsed_ms = (time.perf_counter() - started) * 1000.0
        logger.debug(
            f"构建紧凑话题图索引完成: paragraphs={num_paragraphs}, nodes={num_nodes}, "
            f"relations={num_relations}, topics={topic_count}, edges={edge_count}, "
            f"cone={cone_baseline:.3f}, tail=({para_tail_factor:.2f},{entity_tail_factor:.2f},{relation_tail_factor:.2f}), "
            f"elapsed_ms={elapsed_ms:.2f}"
        )

        return TopicImportanceIndex(
            cache_key=cache_key,
            built_at=time.time(),
            dimension=dimension,
            full_build_count=previous_full_builds + 1,
            incremental_update_count=0,
            base_paragraph_count=max(1, num_paragraphs),
            paragraph_hashes=(
                paragraph_hash_to_idx.keys_by_row
                if isinstance(paragraph_hash_to_idx, _ParagraphPositions)
                else paragraph_hashes
            ),
            paragraph_hash_to_idx=paragraph_hash_to_idx,
            paragraph_timestamps=paragraph_timestamps,
            paragraph_freshness=paragraph_freshness,
            paragraph_csls_bias=paragraph_csls_bias,
            node_names=node_names,
            node_hashes=node_hashes,
            node_name_to_idx=node_name_to_idx,
            node_hash_to_idx=node_hash_to_idx,
            node_df=node_df,
            node_idf=node_idf,
            node_csls_bias=node_csls_bias,
            literal_matcher=literal_matcher,
            pattern_to_node_indices=pattern_to_node_indices,
            relation_hashes=relation_hashes,
            rel_hash_to_idx=rel_hash_to_idx,
            relation_endpoints=relation_endpoints,
            relation_weights=relation_weights,
            relation_csls_bias=relation_csls_bias,
            norm_propagation=norm_propagation,
            paragraph_node_matrix=paragraph_node_matrix,
            paragraph_relation_matrix=paragraph_relation_matrix,
            paragraph_relation_lists=paragraph_relation_lists,
            cone_baseline=cone_baseline,
            para_tail_factor=para_tail_factor,
            entity_tail_factor=entity_tail_factor,
            relation_tail_factor=relation_tail_factor,
            query_cone_shift=query_cone_shift,
            para_probe_vectors=para_probe_vectors,
            para_probe_csls_bias=para_probe_csls_bias,
            entity_probe_vectors=entity_probe_vectors,
            entity_probe_csls_bias=entity_probe_csls_bias,
            relation_probe_vectors=relation_probe_vectors,
            relation_probe_csls_bias=relation_probe_csls_bias,
            fallback_para_null=fallback_para_null,
            fallback_entity_null=fallback_entity_null,
            fallback_relation_null=fallback_relation_null,
            topic_count=topic_count,
            topic_smoothed_centroids=topic_smoothed_centroids,
            topic_query_centroids=topic_query_centroids,
            global_node_pagerank=global_pr,
            node_topic_importance=node_topic_importance,
            paragraph_topic_importance=score_rows if score_rows is not None else paragraph_topic_importance,
            topic_summaries=topic_summaries,
        )

    def project_incremental(
        self,
        *,
        existing: TopicImportanceIndex,
        paragraph_vector_store: VectorStore,
        graph_vector_store: VectorStore,
        graph_snapshot: GraphSnapshot,
        metadata_store: MetadataStore,
        cache_key: Tuple[Any, ...],
        _defer_scores: bool = False,
    ) -> Optional[TopicImportanceIndex]:
        """对小批量新增记忆执行在线增量投影，不重跑 K-Means 与全图 PPR；若结构发生删除或大幅漂移则返回 None 交由全量重建。"""
        if existing.topic_count == 0:
            return None

        added_hashes, paragraph_timestamps, has_deletions = self._paragraph_timeline(metadata_store, existing)
        # 若存在旧段落删除，返回 None 触发干净全量重建
        if has_deletions:
            return None
        old_p = len(existing._paragraph_hashes)
        total_drift = old_p + len(added_hashes) - existing.base_paragraph_count
        max_allowed_drift = max(
            6, int(round(float(existing.base_paragraph_count) * float(self.config.incremental_drift_ratio)))
        )
        if total_drift > max_allowed_drift:
            return None

        node_names = list(graph_snapshot.node_names)
        if len(node_names) < len(existing.node_names):
            return None
        # 校验前缀节点顺序未发生重排
        if node_names[: len(existing.node_names)] != existing.node_names:
            return None

        dimension = existing.dimension
        topic_count = existing.topic_count

        # 保持已有段落索引顺序不变，新段落追加在末尾，实现 O(ΔN) 向量读取与投影
        if isinstance(existing._paragraph_hashes, HashRowView):
            new_paragraph_hashes = existing._paragraph_hashes.extend(added_hashes)
        elif isinstance(existing._paragraph_hashes, tuple):
            new_paragraph_hashes = existing._paragraph_hashes + tuple(added_hashes)
        else:
            new_paragraph_hashes = [*existing._paragraph_hashes, *added_hashes]
        num_paragraphs = len(new_paragraph_hashes)
        paragraph_hash_to_idx = _extend_paragraph_positions(existing._paragraph_positions, added_hashes, old_p)
        paragraph_freshness = _compute_temporal_freshness(
            paragraph_timestamps,
            float(self.config.temporal_freshness_strength),
        )

        # 仅读取新增节点与新增段落的向量
        added_node_names = node_names[len(existing.node_names) :]
        num_nodes = len(node_names)
        node_name_to_idx = {name: i for i, name in enumerate(node_names)}
        node_hashes = [*existing.node_hashes, *[compute_hash(n) for n in added_node_names]]
        node_hash_to_idx = {h: i for i, h in enumerate(node_hashes)}

        links = self._read_graph_links(
            metadata_store,
            paragraph_hash_to_idx,
            node_names,
            node_name_to_idx,
            node_hash_to_idx,
            collect_grounding=False,
        )
        node_df, node_idf = links.node_df, links.node_idf
        paragraph_node_matrix = links.paragraph_node_matrix
        literal_matcher, pattern_to_node_indices = self._build_literal_matcher(
            node_names=node_names,
            node_df=node_df,
            num_paragraphs=num_paragraphs,
        )

        # 读取关系映射
        relation_hashes, rel_hash_to_idx = links.relation_hashes, links.rel_hash_to_idx
        relation_endpoints, relation_weights = links.relation_endpoints, links.relation_weights
        paragraph_relation_matrix = links.paragraph_relation_matrix
        paragraph_relation_lists = links.paragraph_relation_lists
        del links
        num_relations = len(relation_hashes)

        # 对新图的稀疏度归一化算子做快速更新（不重跑全量同义词搜索）
        sym_adj = ((graph_snapshot.raw_adj + graph_snapshot.raw_adj.T) * 0.5).tocsr()
        degrees = np.asarray(sym_adj.sum(axis=1)).ravel().astype(np.float32)
        inv_sqrt = np.zeros_like(degrees)
        nz_deg = degrees > 1e-8
        inv_sqrt[nz_deg] = 1.0 / np.sqrt(degrees[nz_deg])
        norm_propagation = (diags(inv_sqrt) @ sym_adj @ diags(inv_sqrt)).tocsr()

        # 扩展节点话题重要性：旧节点复用，新增节点通过邻域传播 + 已有话题中心投影获得重要性
        old_n = len(existing.node_names)
        node_topic_importance = np.zeros((num_nodes, topic_count), dtype=np.float32)
        node_csls_bias = np.zeros((num_nodes,), dtype=np.float32)
        global_pr = np.full((num_nodes,), 1.0 / float(max(1, num_nodes)), dtype=np.float32)
        if old_n > 0:
            node_topic_importance[:old_n] = existing.node_topic_importance
            node_csls_bias[:old_n] = existing.node_csls_bias
            global_pr[:old_n] = existing.global_node_pagerank

        if added_node_names:
            added_n_hashes = node_hashes[old_n:]
            added_n_vecs, added_n_valid = self._fetch_vectors_matrix(
                graph_vector_store,
                added_n_hashes,
                dimension,
                typed_prefix="entity:",
            )
            ref_g = (
                existing.relation_probe_vectors
                if existing.relation_probe_vectors.shape[0] >= 4
                else (
                    existing.para_probe_vectors
                    if existing.para_probe_vectors.shape[0] >= 4
                    else existing.entity_probe_vectors
                )
            )
            if ref_g.shape[0] >= 4 and np.any(added_n_valid):
                n_bg = np.quantile(added_n_vecs @ ref_g.T, 0.45, axis=1)
                node_csls_bias[old_n:] = np.where(
                    added_n_valid,
                    np.clip(n_bg - float(existing.fallback_entity_null[0]), -0.10, 0.14),
                    0.0,
                ).astype(np.float32)
            shifted_n, _ = _l2_normalize_rows(added_n_vecs - existing.query_cone_shift[None, :])
            aff = shifted_n @ existing.topic_query_centroids.T
            if topic_count > 1:
                med = np.clip(np.median(aff, axis=1, keepdims=True), 0.0, 0.88)
                sem_imp = np.maximum(0.0, (aff - med) / np.maximum(0.12, 1.0 - med))
            else:
                sem_imp = np.maximum(0.0, aff)
            sem_imp *= added_n_valid.astype(np.float32)[:, None]
            nbr_imp = (norm_propagation[old_n:, :old_n] @ existing.node_topic_importance) if old_n > 0 else 0.0
            new_imp = 0.55 * nbr_imp + 0.45 * sem_imp
            row_max = np.max(new_imp, axis=1, keepdims=True)
            node_topic_importance[old_n:] = np.where(row_max > 1e-8, np.clip(new_imp, 0.0, 1.0), 0.0)

        relation_csls_bias = np.zeros((num_relations,), dtype=np.float32)
        for idx_r, r_h in enumerate(relation_hashes):
            old_r_idx = existing.rel_hash_to_idx.get(r_h)
            if old_r_idx is not None:
                relation_csls_bias[idx_r] = existing.relation_csls_bias[old_r_idx]

        # 扩展段落话题重要性：旧段落按最新时效微调，新增段落在线投影到现有话题中心与节点重要性
        added_scores = np.empty((len(added_hashes), topic_count), dtype=np.float32)
        paragraph_csls_bias = np.zeros((num_paragraphs,), dtype=np.float32)
        paragraph_csls_bias[:old_p] = existing.paragraph_csls_bias
        old_fresh_ratio = paragraph_freshness[:old_p] / np.maximum(1e-6, existing.paragraph_freshness)

        if added_hashes:
            added_p_vecs, added_p_valid = self._fetch_vectors_matrix(
                paragraph_vector_store,
                added_hashes,
                dimension,
            )
            ref_p = (
                existing.relation_probe_vectors
                if existing.relation_probe_vectors.shape[0] >= 4
                else (
                    existing.para_probe_vectors
                    if existing.para_probe_vectors.shape[0] >= 4
                    else existing.entity_probe_vectors
                )
            )
            if ref_p.shape[0] >= 4 and np.any(added_p_valid):
                p_bg = np.quantile(added_p_vecs @ ref_p.T, 0.45, axis=1)
                paragraph_csls_bias[old_p:] = np.where(
                    added_p_valid,
                    np.clip(p_bg - float(existing.fallback_para_null[0]), -0.10, 0.14),
                    0.0,
                ).astype(np.float32)
            p_sem_raw = added_p_vecs @ existing.topic_smoothed_centroids.T
            if topic_count > 1:
                p_med = np.clip(np.median(p_sem_raw, axis=1, keepdims=True), 0.0, 0.88)
                p_sem = np.maximum(0.0, (p_sem_raw - p_med) / np.maximum(0.12, 1.0 - p_med))
            else:
                p_sem = np.maximum(0.0, p_sem_raw)
            p_sem *= added_p_valid.astype(np.float32)[:, None]
            p_graph = paragraph_node_matrix[old_p:] @ node_topic_importance if num_nodes > 0 else np.zeros_like(p_sem)
            g_max = np.max(p_graph, axis=1, keepdims=True)
            p_graph_norm = np.where(g_max > 1e-8, p_graph / np.maximum(g_max, 1e-8), 0.0)
            s_max = np.max(p_sem, axis=1, keepdims=True)
            p_sem_norm = np.where(s_max > 1e-8, p_sem / np.maximum(s_max, 1e-8), 0.0)
            ratio = float(self.config.paragraph_graph_importance_ratio)
            new_p_imp = (ratio * p_graph_norm + (1.0 - ratio) * p_sem_norm) * paragraph_freshness[old_p:, None]
            np.clip(new_p_imp, 0.0, 1.0, out=added_scores)

        previous = existing._topic_scores
        if isinstance(previous, _TopicScoreRows):
            update = _TopicScoreUpdate(
                ref(previous),
                previous.buffer,
                old_fresh_ratio,
                added_scores,
                self.config.incremental_drift_ratio,
            )
            paragraph_topic_importance = update if _defer_scores else update.finish()
        else:
            paragraph_topic_importance = np.empty((num_paragraphs, topic_count), dtype=np.float32)
            _project_score_rows(existing._score_matrix(), old_fresh_ratio, added_scores, paragraph_topic_importance)

        return TopicImportanceIndex(
            cache_key=cache_key,
            built_at=time.time(),
            dimension=dimension,
            full_build_count=existing.full_build_count,
            incremental_update_count=existing.incremental_update_count + 1,
            base_paragraph_count=existing.base_paragraph_count,
            paragraph_hashes=new_paragraph_hashes,
            paragraph_hash_to_idx=paragraph_hash_to_idx,
            paragraph_timestamps=paragraph_timestamps,
            paragraph_freshness=paragraph_freshness,
            paragraph_csls_bias=paragraph_csls_bias,
            node_names=node_names,
            node_hashes=node_hashes,
            node_name_to_idx=node_name_to_idx,
            node_hash_to_idx=node_hash_to_idx,
            node_df=node_df,
            node_idf=node_idf,
            node_csls_bias=node_csls_bias,
            literal_matcher=literal_matcher,
            pattern_to_node_indices=pattern_to_node_indices,
            relation_hashes=relation_hashes,
            rel_hash_to_idx=rel_hash_to_idx,
            relation_endpoints=relation_endpoints,
            relation_weights=relation_weights,
            relation_csls_bias=relation_csls_bias,
            norm_propagation=norm_propagation,
            paragraph_node_matrix=paragraph_node_matrix,
            paragraph_relation_matrix=paragraph_relation_matrix,
            paragraph_relation_lists=paragraph_relation_lists,
            cone_baseline=existing.cone_baseline,
            para_tail_factor=existing.para_tail_factor,
            entity_tail_factor=existing.entity_tail_factor,
            relation_tail_factor=existing.relation_tail_factor,
            query_cone_shift=existing.query_cone_shift,
            para_probe_vectors=existing.para_probe_vectors,
            para_probe_csls_bias=existing.para_probe_csls_bias,
            entity_probe_vectors=existing.entity_probe_vectors,
            entity_probe_csls_bias=existing.entity_probe_csls_bias,
            relation_probe_vectors=existing.relation_probe_vectors,
            relation_probe_csls_bias=existing.relation_probe_csls_bias,
            fallback_para_null=existing.fallback_para_null,
            fallback_entity_null=existing.fallback_entity_null,
            fallback_relation_null=existing.fallback_relation_null,
            topic_count=topic_count,
            topic_smoothed_centroids=existing.topic_smoothed_centroids,
            topic_query_centroids=existing.topic_query_centroids,
            global_node_pagerank=global_pr,
            node_topic_importance=node_topic_importance,
            paragraph_topic_importance=paragraph_topic_importance,
            topic_summaries=existing.topic_summaries,
        )

    @staticmethod
    def _calibrate_fallback_nulls(
        *,
        para_probe_vectors: np.ndarray,
        para_probe_csls_bias: np.ndarray,
        entity_probe_vectors: np.ndarray,
        entity_probe_csls_bias: np.ndarray,
        relation_probe_vectors: np.ndarray,
        relation_probe_csls_bias: np.ndarray,
        rp_cooccur_mask: np.ndarray,
        re_cooccur_mask: np.ndarray,
        ee_cooccur_mask: np.ndarray,
        rr_cooccur_mask: np.ndarray,
        csls_weight: float,
        dimension: int,
    ) -> Tuple[
        float,
        float,
        float,
        float,
        np.ndarray,
        Tuple[float, float],
        Tuple[float, float],
        Tuple[float, float],
    ]:
        """从段落/实体/关系三池同质探针草图分别校准公共锥基线、右尾偏度因子 λ_tail 与后备零分布参数。"""
        if para_probe_vectors.shape[0] >= 4:
            mean_p = np.mean(para_probe_vectors, axis=0)
            cone = float(np.clip(np.dot(mean_p, mean_p), 0.0, 0.88))
        else:
            cone = 0.0

        query_ref = (
            entity_probe_vectors
            if entity_probe_vectors.shape[0] >= 4
            else (relation_probe_vectors if relation_probe_vectors.shape[0] >= 4 else para_probe_vectors)
        )
        if query_ref.shape[0] >= 4:
            mean_q = np.mean(query_ref, axis=0)
            q_cone_sq = float(np.dot(mean_q, mean_q))
            query_cone_shift = (
                (0.88 * mean_q).astype(np.float32) if q_cone_sq > 0.14 else np.zeros((dimension,), dtype=np.float32)
            )
        else:
            query_cone_shift = np.zeros((dimension,), dtype=np.float32)

        cw = float(csls_weight)

        # 1. 段落池后备零分布与右尾因子（优先用句级关系探针模拟聊天句查询）
        if relation_probe_vectors.shape[0] >= 4 and para_probe_vectors.shape[0] >= 4:
            rp = relation_probe_vectors @ para_probe_vectors.T
            if para_probe_csls_bias.shape[0] == para_probe_vectors.shape[0] and cw > 0.0:
                rp = rp - cw * para_probe_csls_bias[None, :]
            unrel_rp = rp[~rp_cooccur_mask] if rp_cooccur_mask.shape == rp.shape else rp.ravel()
            p_mu, p_std, p_tail = _estimate_tail_skewness_factor(unrel_rp if unrel_rp.size >= 8 else rp)
        elif para_probe_vectors.shape[0] >= 4:
            pp = para_probe_vectors @ para_probe_vectors.T
            if para_probe_csls_bias.shape[0] == para_probe_vectors.shape[0] and cw > 0.0:
                pp = pp - cw * para_probe_csls_bias[None, :]
            off_p = pp[~np.eye(pp.shape[0], dtype=bool)]
            p_mu, p_std, p_tail = _estimate_tail_skewness_factor(off_p)
        else:
            p_mu, p_std, p_tail = 0.0, 0.08, 1.0

        # 2. 实体池后备零分布与右尾因子（同质名词粒度，不混入关系陈述）
        if relation_probe_vectors.shape[0] >= 4 and entity_probe_vectors.shape[0] >= 4:
            re_mat = relation_probe_vectors @ entity_probe_vectors.T
            if entity_probe_csls_bias.shape[0] == entity_probe_vectors.shape[0] and cw > 0.0:
                re_mat = re_mat - cw * entity_probe_csls_bias[None, :]
            unrel_re = re_mat[~re_cooccur_mask] if re_cooccur_mask.shape == re_mat.shape else re_mat.ravel()
            e_mu, e_std, e_tail = _estimate_tail_skewness_factor(unrel_re if unrel_re.size >= 8 else re_mat)
        elif entity_probe_vectors.shape[0] >= 4:
            ee = entity_probe_vectors @ entity_probe_vectors.T
            if entity_probe_csls_bias.shape[0] == entity_probe_vectors.shape[0] and cw > 0.0:
                ee = ee - cw * entity_probe_csls_bias[None, :]
            unrel_ee = (
                ee[~ee_cooccur_mask] if ee_cooccur_mask.shape == ee.shape else ee[~np.eye(ee.shape[0], dtype=bool)]
            )
            fb_ee = ee[~np.eye(ee.shape[0], dtype=bool)]
            e_mu, e_std, e_tail = _estimate_tail_skewness_factor(unrel_ee if unrel_ee.size >= 8 else fb_ee)
        else:
            e_mu, e_std, e_tail = p_mu, p_std, p_tail

        # 3. 关系池后备零分布与右尾因子（同质主谓宾陈述粒度）
        if relation_probe_vectors.shape[0] >= 4:
            rr = relation_probe_vectors @ relation_probe_vectors.T
            if relation_probe_csls_bias.shape[0] == relation_probe_vectors.shape[0] and cw > 0.0:
                rr = rr - cw * relation_probe_csls_bias[None, :]
            unrel_rr = (
                rr[~rr_cooccur_mask] if rr_cooccur_mask.shape == rr.shape else rr[~np.eye(rr.shape[0], dtype=bool)]
            )
            fb_rr = rr[~np.eye(rr.shape[0], dtype=bool)]
            r_mu, r_std, r_tail = _estimate_tail_skewness_factor(unrel_rr if unrel_rr.size >= 8 else fb_rr)
        else:
            r_mu, r_std, r_tail = e_mu, e_std, e_tail

        return (
            cone,
            p_tail,
            e_tail,
            r_tail,
            query_cone_shift,
            (p_mu, p_std),
            (e_mu, e_std),
            (r_mu, r_std),
        )

    def _build_augmented_graph(
        self,
        *,
        raw_adj: csr_matrix,
        node_names: List[str],
        node_vectors: np.ndarray,
        node_has_vector: np.ndarray,
        node_csls_bias: np.ndarray,
        node_grounded_paragraphs: List[array],
        vector_buffer: Optional[Callable[[Tuple[int, int]], np.ndarray]] = None,
    ) -> Tuple[csr_matrix, csr_matrix, csr_matrix, np.ndarray]:
        """构建锚定加权的结构 + 互近邻 (Mutual k-NN) 模型自适应 Z-Score 同义补边增强图。"""
        num_nodes = int(raw_adj.shape[0])
        if num_nodes == 0:
            empty = csr_matrix((0, 0), dtype=np.float32)
            return empty, empty, empty, np.zeros((0,), dtype=bool)

        sym_struct = ((raw_adj + raw_adj.T) * 0.5).tocoo()
        rows_list: List[int] = []
        cols_list: List[int] = []
        vals_list: List[float] = []
        # 对称图的两个方向共用支撑强度。用矩阵的线性位置标识无向边。
        edge_strengths: Dict[int, float] = {}

        def edge_key(u: int, v: int) -> int:
            return u * num_nodes + v if u < v else v * num_nodes + u

        for u, v, w in zip(sym_struct.row, sym_struct.col, sym_struct.data, strict=True):
            if u == v or w <= 0.0:
                continue
            u_int = int(u)
            v_int = int(v)
            pair = edge_key(u_int, v_int)
            edge_reliability = edge_strengths.get(pair)
            if edge_reliability is None:
                left, right = node_grounded_paragraphs[u_int], node_grounded_paragraphs[v_int]
                edge_reliability = 1.0 if _share_grounding(left, right) else (0.55 if left or right else 0.30)
                edge_strengths[pair] = edge_reliability
            rows_list.append(u_int)
            cols_list.append(v_int)
            vals_list.append(float(w) * edge_reliability)

        if self.config.enable_synonym_edges:
            valid_indices = np.flatnonzero(node_has_vector)
            if valid_indices.size >= 3:
                valid_vecs = None
                if len(valid_indices) < num_nodes:
                    valid_vecs = _large_matrix_buffer(vector_buffer, len(valid_indices), node_vectors.shape[1])
                if valid_vecs is None:
                    valid_vecs = np.ascontiguousarray(
                        _valid_vector_rows(node_vectors, node_has_vector), dtype=np.float32
                    )
                else:
                    for start in range(0, len(valid_indices), 256):
                        rows = slice(start, start + 256)
                        valid_vecs[rows] = node_vectors[valid_indices[rows]]
                local_biases = node_csls_bias[valid_indices]

                csls_w = float(self.config.csls_debias_weight)

                # 采样无关实体对背景余弦分布，使平坦低余弦模型与高余弦紧凑模型拥有一致的同义判别力
                sample_locs = _deterministic_sample_indices(int(valid_indices.size), 64)
                e_sample = valid_vecs[sample_locs]
                if e_sample.shape[0] >= 4:
                    s_biases = local_biases[sample_locs]
                    ee = (e_sample @ e_sample.T) - 0.50 * csls_w * (s_biases[:, None] + s_biases[None, :])
                    ee_mask = np.eye(e_sample.shape[0], dtype=bool)
                    for si in range(e_sample.shape[0]):
                        ui = int(valid_indices[int(sample_locs[si])])
                        for sj in range(si + 1, e_sample.shape[0]):
                            uj = int(valid_indices[int(sample_locs[sj])])
                            if edge_key(ui, uj) in edge_strengths or _share_grounding(
                                node_grounded_paragraphs[ui],
                                node_grounded_paragraphs[uj],
                            ):
                                ee_mask[si, sj] = True
                                ee_mask[sj, si] = True
                    unrelated_ee = ee[~ee_mask]
                    fallback_ee = ee[~np.eye(ee.shape[0], dtype=bool)]
                    e_mu, e_std, e_tail = _estimate_tail_skewness_factor(
                        unrelated_ee if unrelated_ee.size >= 8 else fallback_ee
                    )
                else:
                    e_mu, e_std, e_tail = 0.0, 0.08, 1.0

                base_mu = max(0.0, e_mu)
                cone_denom = max(0.14, 1.0 - base_mu)
                # 自适应同义门限：平坦模型上随分布标准差自动下探（最低 0.30），紧凑重尾模型上保持严格
                adaptive_sim_floor = min(
                    float(self.config.synonym_similarity_threshold),
                    max(0.30, (2.85 * e_tail * e_std) / cone_denom),
                )
                z_syn_floor = max(2.65 * e_tail, 1.02 * _evt_noise_ceiling(int(valid_indices.size), 0.92))

                top_k = min(int(self.config.synonym_top_k) + 1, int(valid_indices.size))
                syn_weight = float(self.config.synonym_edge_weight)

                # 直接对连续的 FP32 矩阵做同一内积近邻搜索，避免 IndexFlatIP.add 复制所有实体。
                sims, nbrs = faiss.knn(valid_vecs, valid_vecs, top_k, metric=faiss.METRIC_INNER_PRODUCT)

                nbr_sets: List[Set[int]] = [
                    {int(nj) for nj in nbrs[li] if nj >= 0 and int(nj) != li} for li in range(valid_indices.size)
                ]

                for local_i in range(valid_indices.size):
                    u_int = int(valid_indices[local_i])
                    name_u = node_names[u_int]
                    for sim_val, local_j_raw in zip(sims[local_i], nbrs[local_i], strict=True):
                        local_j = int(local_j_raw)
                        if local_j <= local_i or local_j < 0:
                            continue
                        # 强制互为 Top-K 近邻（Mutual k-NN），消除向量空间 Hub 节点的单向放射伪边
                        if local_i not in nbr_sets[local_j]:
                            continue
                        v_int = int(valid_indices[local_j])
                        if edge_key(u_int, v_int) in edge_strengths:
                            continue
                        if _has_conflicting_slot_tokens(name_u, node_names[v_int]):
                            continue

                        csls_sim = float(sim_val) - 0.50 * csls_w * float(local_biases[local_i] + local_biases[local_j])
                        z_syn = (csls_sim - e_mu) / e_std
                        adj_sim = (csls_sim - base_mu) / cone_denom
                        if z_syn < z_syn_floor or adj_sim < adaptive_sim_floor:
                            continue

                        w_syn = min(1.0, adj_sim) * syn_weight
                        rows_list.extend((u_int, v_int))
                        cols_list.extend((v_int, u_int))
                        vals_list.extend((w_syn, w_syn))

        if rows_list:
            augmented_adj = coo_matrix(
                (np.asarray(vals_list, dtype=np.float32), (rows_list, cols_list)),
                shape=(num_nodes, num_nodes),
                dtype=np.float32,
            ).tocsr()
        else:
            augmented_adj = csr_matrix((num_nodes, num_nodes), dtype=np.float32)

        degrees = np.asarray(augmented_adj.sum(axis=1)).ravel().astype(np.float32)
        dangling_mask = degrees <= 1e-8

        inv_sqrt_deg = np.zeros_like(degrees, dtype=np.float32)
        inv_deg = np.zeros_like(degrees, dtype=np.float32)
        active = ~dangling_mask
        inv_sqrt_deg[active] = 1.0 / np.sqrt(degrees[active])
        inv_deg[active] = 1.0 / degrees[active]

        d_inv_sqrt = diags(inv_sqrt_deg)
        norm_propagation = (d_inv_sqrt @ augmented_adj @ d_inv_sqrt).tocsr()
        col_stochastic = (augmented_adj @ diags(inv_deg)).tocsr()
        return augmented_adj, norm_propagation, col_stochastic, dangling_mask

    def _compute_graph_smoothed_representations(
        self,
        *,
        paragraph_vectors: np.ndarray,
        paragraph_has_vector: np.ndarray,
        node_vectors: np.ndarray,
        node_has_vector: np.ndarray,
        raw_pn: csr_matrix,
        norm_propagation: csr_matrix,
        dimension: int,
        restore: Optional[Callable[[np.ndarray], None]] = None,
        vector_buffer: Optional[Callable[[Tuple[int, int]], np.ndarray]] = None,
    ) -> Tuple[np.ndarray, _ParagraphFeatures]:
        """融合实体语义与图邻域上下文，准备段落的逐行平滑算子。"""
        num_nodes = int(node_vectors.shape[0])
        num_paragraphs = int(paragraph_vectors.shape[0])
        beta = float(self.config.graph_smoothing_beta)

        if num_nodes == 0:
            contextual = np.zeros((0, dimension), dtype=np.float32)
            return contextual, _ParagraphFeatures(paragraph_vectors, paragraph_has_vector, raw_pn, contextual, beta)

        # 若嵌入模型在长段落与短实体之间存在显著子流形中心偏移（非对称模型），先消除偏移差再双向平滑
        valid_paragraphs = int(np.count_nonzero(paragraph_has_vector))
        has_p_cone = valid_paragraphs >= 4
        has_n_cone = int(np.sum(node_has_vector)) >= 4
        mean_p = (
            _valid_vector_mean(paragraph_vectors, paragraph_has_vector)
            if has_p_cone
            else np.zeros((dimension,), dtype=np.float32)
        )
        mean_n = (
            _valid_vector_mean(node_vectors, node_has_vector)
            if has_n_cone
            else np.zeros((dimension,), dtype=np.float32)
        )
        p_to_n_shift = (
            (0.85 * (mean_p - mean_n)).astype(np.float32)
            if (has_p_cone and has_n_cone and float(np.linalg.norm(mean_p - mean_n)) > 0.16)
            else None
        )

        workspace = _large_matrix_buffer(vector_buffer, num_nodes, dimension)
        if valid_paragraphs and raw_pn.nnz > 0:
            col_sums = np.asarray(raw_pn.sum(axis=0)).ravel().astype(np.float32)
            inv_col = np.zeros_like(col_sums)
            valid_cols = col_sums > 1e-8
            inv_col[valid_cols] = 1.0 / col_sums[valid_cols]

            def restore_normalized(target: np.ndarray) -> None:
                assert restore is not None
                _restore_paragraph_vectors(restore, target, paragraph_has_vector)

            contextual = _project_aligned_paragraphs(
                diags(inv_col) @ raw_pn.T,
                paragraph_vectors,
                p_to_n_shift,
                restore=restore_normalized if restore is not None else None,
                out=workspace,
            )
            contextual, has_para_ctx = _l2_normalize_rows(contextual, copy=False)
        else:
            if workspace is None:
                contextual = np.zeros((num_nodes, dimension), dtype=np.float32)
            else:
                contextual = workspace
                contextual.fill(0.0)
            has_para_ctx = np.zeros((num_nodes,), dtype=bool)

        for start in range(0, num_nodes, 256):
            rows = slice(start, start + 256)
            block = contextual[rows]
            source = node_vectors[rows]
            has_node = node_has_vector[rows]
            both = has_node & has_para_ctx[rows]
            only_node = has_node & ~has_para_ctx[rows]
            block[both] = 0.60 * source[both] + 0.40 * block[both]
            block[only_node] = source[only_node]
        contextual, _ = _l2_normalize_rows(contextual, copy=False)

        spare = None
        if norm_propagation.nnz > 0:
            lam = float(self.config.node_smoothing_lambda)
            neighbor_ctx = _project_rows(
                norm_propagation,
                contextual,
                _large_matrix_buffer(vector_buffer, num_nodes, dimension),
            )
            contextual *= 1.0 - lam
            neighbor_ctx *= lam
            contextual += neighbor_ctx
            if workspace is not None and p_to_n_shift is not None:
                spare = neighbor_ctx
            del neighbor_ctx
            contextual, _ = _l2_normalize_rows(contextual, copy=False)

        if num_paragraphs == 0 or raw_pn.nnz == 0:
            return contextual, _ParagraphFeatures(paragraph_vectors, paragraph_has_vector, raw_pn, contextual, beta)

        row_sums = np.asarray(raw_pn.sum(axis=1)).ravel().astype(np.float32)
        inv_row = np.zeros_like(row_sums)
        valid_rows = row_sums > 1e-8
        inv_row[valid_rows] = 1.0 / row_sums[valid_rows]
        aligned_ctx = contextual
        if p_to_n_shift is not None:
            # 邻居传播已完成，跨空间对齐可以复用同一份临时矩阵。
            if spare is None:
                spare = _large_matrix_buffer(vector_buffer, num_nodes, dimension)
            aligned_ctx = np.add(contextual, p_to_n_shift[None, :], out=spare)
        projection = (diags(inv_row) @ raw_pn).tocsr()
        return contextual, _ParagraphFeatures(paragraph_vectors, paragraph_has_vector, projection, aligned_ctx, beta)

    def _discover_soft_topics(
        self,
        features: _ParagraphFeatures,
        *,
        restore: Optional[Callable[[np.ndarray], None]] = None,
        vector_buffer: Optional[Callable[[Tuple[int, int]], np.ndarray]] = None,
    ) -> Tuple[np.ndarray, np.ndarray, Optional[np.ndarray], np.ndarray]:
        """在去均值语义残差子空间执行软分配球面 EM（Soft vMF Clustering），支持一话多题软归属。"""
        num_paragraphs, dimension = features.source.shape
        valid_mask = features.valid
        if num_paragraphs == 0:
            empty = np.zeros((0, dimension), dtype=np.float32)
            return empty, np.zeros((0, 0), dtype=np.float32), features.source, empty.copy()

        n_valid = int(np.count_nonzero(valid_mask))
        if n_valid == 0:
            centroid = np.zeros((1, dimension), dtype=np.float32)
            resp = np.ones((num_paragraphs, 1), dtype=np.float32)
            return centroid, resp, None, centroid.copy()

        if n_valid <= 2:
            k_target = n_valid
        else:
            scaled = int(round(sqrt(float(n_valid) * float(self.config.topic_count_scale))))
            k_target = min(n_valid, max(int(self.config.min_topics), min(int(self.config.max_topics), scaled)))

        all_valid = n_valid == num_paragraphs
        buffer = features.source[:n_valid] if restore is not None else None
        cluster_valid_vecs = features.materialize(valid_only=not all_valid, out=buffer)
        raw_mean = np.mean(cluster_valid_vecs, axis=0, keepdims=True)
        cone_norm_sq = float(np.dot(raw_mean[0], raw_mean[0]))
        shift = 0.88 * raw_mean if n_valid >= 4 and cone_norm_sq > 0.20 else None

        def center_rows(vectors: np.ndarray) -> np.ndarray:
            if shift is None:
                return vectors
            target = None if restore is None and vectors is features.source else vectors
            centered = np.subtract(vectors, shift, out=target)
            return _l2_normalize_rows(centered, copy=False)[0]

        cluster_valid_vecs = center_rows(cluster_valid_vecs)

        # 确定性最远点初始化
        mean_vec = np.mean(cluster_valid_vecs, axis=0, keepdims=True)
        mean_vec, _ = _l2_normalize_rows(mean_vec)
        first_local = int(np.argmax(cluster_valid_vecs @ mean_vec[0]))
        chosen_locals: List[int] = [first_local]
        min_dist = 1.0 - (cluster_valid_vecs @ cluster_valid_vecs[first_local])

        for _ in range(1, k_target):
            next_local = int(np.argmax(min_dist))
            if float(min_dist[next_local]) <= 1e-5:
                break
            chosen_locals.append(next_local)
            dist_to_new = 1.0 - (cluster_valid_vecs @ cluster_valid_vecs[next_local])
            np.minimum(min_dist, dist_to_new, out=min_dist)
            del dist_to_new

        del min_dist
        centroids = cluster_valid_vecs[np.asarray(chosen_locals, dtype=np.int32)]
        centroids, _ = _l2_normalize_rows(centroids)

        base_temp = max(0.04, float(self.config.soft_topic_temperature))
        prev_centroids = centroids.copy()
        workspace = _large_matrix_buffer(vector_buffer, num_paragraphs, len(centroids))

        def similarities(vectors: np.ndarray, centers: np.ndarray) -> np.ndarray:
            if workspace is None:
                return vectors @ centers.T
            # 退化簇被移除时列数会减少。使用连续前缀保留原来的 C 布局和归约顺序。
            shape = (len(vectors), len(centers))
            output = workspace.reshape(-1)[: shape[0] * shape[1]].reshape(shape)
            return np.matmul(vectors, centers.T, out=output)

        # 尺度自适应软分配球面 EM 迭代：按当前模型的簇间余弦离散度缩放温度，使平坦/紧凑模型簇熵一致
        for _ in range(max(1, int(self.config.kmeans_iterations))):
            sims = similarities(cluster_valid_vecs, centroids)  # (n_valid, K)
            sim_spread = float(np.std(sims)) if sims.shape[1] >= 2 else 0.16
            eff_temp = max(0.025, base_temp * max(0.30, min(2.20, sim_spread / 0.16)))
            resp_valid = _soft_assign_inplace(sims, eff_temp)
            del sims

            # 过滤几乎无样本承担的退化空簇
            mass = np.sum(resp_valid, axis=0)
            keep_cols = mass > 0.25
            if not np.any(keep_cols):
                keep_cols[int(np.argmax(mass))] = True
            resp_kept = resp_valid[:, keep_cols]
            del resp_valid
            new_c = resp_kept.T @ cluster_valid_vecs
            del resp_kept
            new_c, _ = _l2_normalize_rows(new_c)
            centroids = new_c
            if centroids.shape == prev_centroids.shape and float(np.max(np.abs(centroids - prev_centroids))) < 1e-4:
                break
            prev_centroids = centroids.copy()

        # 计算全量段落的软话题归属责任矩阵 R \in R^{N_P x K}
        if all_valid:
            cluster_all_vecs = cluster_valid_vecs
            del cluster_valid_vecs
        elif restore is not None:
            del cluster_valid_vecs
            cluster_all_vecs = _expand_valid_rows(features.source, features.valid, n_valid)
        else:
            del cluster_valid_vecs
            cluster_all_vecs = center_rows(features.materialize())
        all_sims = similarities(cluster_all_vecs, centroids)
        if all_sims.shape[1] < 2:
            all_spread = 0.16
        elif workspace is not None and restore is not None and not all_valid:
            all_spread = _mapped_score_spread(all_sims, valid_mask)
        else:
            all_spread = float(np.std(_valid_vector_rows(all_sims, valid_mask)))
        final_temp = max(0.025, base_temp * max(0.30, min(2.20, all_spread / 0.16)))
        soft_resp = _soft_assign_inplace(all_sims, final_temp)
        # 在平滑段落原空间按软责任加权回算标准话题中心
        if not all_valid:
            soft_resp[~valid_mask] = 0.0
        # 聚类只需相似度之后，用同一块空间恢复原始平滑表征供话题中心与重要性投影使用。
        overwritten = shift is not None or features.projection.nnz > 0
        if restore is not None and overwritten:
            _restore_paragraph_vectors(restore, features.source, valid_mask)
        query_seeds = _paragraph_query_seeds(features.source, valid_mask, soft_resp)
        smooth_again = shift is not None or (restore is not None and features.projection.nnz > 0)
        smoothed_para_vecs = features.materialize(out=cluster_all_vecs) if smooth_again else cluster_all_vecs
        del cluster_all_vecs
        raw_topic_centroids = soft_resp.T @ smoothed_para_vecs
        if not all_valid:
            soft_resp[~valid_mask] = 1.0 / float(max(1, centroids.shape[0]))
        raw_topic_centroids, c_valid = _l2_normalize_rows(raw_topic_centroids)
        for cid in range(raw_topic_centroids.shape[0]):
            if not c_valid[cid]:
                raw_topic_centroids[cid] = centroids[cid]

        return raw_topic_centroids, soft_resp, smoothed_para_vecs, query_seeds

    def _solve_topic_importance(
        self,
        *,
        topic_smoothed_centroids: np.ndarray,
        soft_para_responsibilities: np.ndarray,
        paragraph_hashes: Sequence[str],
        paragraph_query_seeds: np.ndarray,
        paragraph_freshness: np.ndarray,
        raw_para_sem: np.ndarray,
        node_names: List[str],
        node_vectors: np.ndarray,
        node_has_vector: np.ndarray,
        contextual_node_vecs: np.ndarray,
        node_idf: np.ndarray,
        relation_endpoints: np.ndarray,
        relation_weights: np.ndarray,
        relation_vectors: np.ndarray,
        relation_has_vector: np.ndarray,
        paragraph_node_matrix: csr_matrix,
        paragraph_relation_matrix: csr_matrix,
        col_stochastic: csr_matrix,
        dangling_mask: np.ndarray,
        query_cone_shift: np.ndarray,
        dimension: int,
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, List[TopicClusterSummary]]:
        """批量求解全局 PageRank 与各话题个性化 PageRank，完成去偏节点重要性与时效感知段落重要性投影。"""
        num_paragraphs = len(paragraph_hashes)
        num_nodes = len(node_names)
        topic_count = int(topic_smoothed_centroids.shape[0])

        if topic_count == 0 or num_paragraphs == 0:
            return (
                np.zeros((num_nodes,), dtype=np.float32),
                np.zeros((num_nodes, 0), dtype=np.float32),
                np.zeros((num_paragraphs, 0), dtype=np.float32),
                np.zeros((0, dimension), dtype=np.float32),
                [],
            )

        # 1. 结合软话题段落支撑与语义亲和求解节点个性化种子分布，并跑单次矩阵化 PPR
        if num_nodes > 0:
            raw_affinity = contextual_node_vecs @ topic_smoothed_centroids.T
            if topic_count > 1:
                node_base_aff = np.maximum(0.0, np.median(raw_affinity, axis=1, keepdims=True))
                node_mean_pos = np.mean(np.maximum(0.0, raw_affinity - node_base_aff), axis=1, keepdims=True)
                spec_affinity = np.maximum(0.0, (raw_affinity - node_base_aff) - 0.50 * node_mean_pos)
            else:
                spec_affinity = np.maximum(0.0, raw_affinity)

            # 融合段落软归属向节点的二部投影，使正交维细粒度节点也能获得所属话题簇种子
            if paragraph_node_matrix.nnz > 0:
                bipartite_node_resp = np.asarray(paragraph_node_matrix.T @ soft_para_responsibilities)
                if topic_count > 1:
                    b_med = np.median(bipartite_node_resp, axis=1, keepdims=True)
                    bipartite_spec = np.maximum(0.0, bipartite_node_resp - b_med)
                else:
                    bipartite_spec = np.maximum(0.0, bipartite_node_resp)
                b_max = np.max(bipartite_spec, axis=0, keepdims=True)
                bipartite_norm = np.where(b_max > 1e-8, bipartite_spec / np.maximum(b_max, 1e-8), 0.0)
            else:
                bipartite_norm = np.zeros((num_nodes, topic_count), dtype=np.float32)

            seed_matrix = (np.square(spec_affinity) + 0.35 * np.square(bipartite_norm)) * node_idf[:, None]
            for t_idx in range(topic_count):
                col_sum = float(np.sum(seed_matrix[:, t_idx]))
                if col_sum <= 1e-10:
                    fallback_col = np.square(np.maximum(0.0, raw_affinity[:, t_idx])) * node_idf
                    fb_sum = float(np.sum(fallback_col))
                    seed_matrix[:, t_idx] = (fallback_col / fb_sum) if fb_sum > 1e-10 else (1.0 / float(num_nodes))
                else:
                    seed_matrix[:, t_idx] /= col_sum

            uniform_col = np.full((num_nodes, 1), 1.0 / float(num_nodes), dtype=np.float32)
            personalization = np.hstack([uniform_col, seed_matrix.astype(np.float32, copy=False)])
            pi = personalization.copy()
            damping = float(self.config.ppr_damping)
            tol = float(self.config.ppr_tolerance)

            for _ in range(max(1, int(self.config.ppr_max_iterations))):
                dangling_mass = np.sum(pi[dangling_mask, :], axis=0, keepdims=True) if np.any(dangling_mask) else 0.0
                walk_term = col_stochastic @ pi + personalization * dangling_mass
                pi_next = damping * walk_term + (1.0 - damping) * personalization
                diff = float(np.max(np.sum(np.abs(pi_next - pi), axis=0)))
                pi = pi_next
                if diff < tol:
                    break

            global_pr = np.maximum(pi[:, 0], 1e-12).astype(np.float32)
            topic_ppr = np.maximum(pi[:, 1:], 0.0).astype(np.float32)

            gamma = float(self.config.hub_debias_gamma)
            denom = np.power(global_pr, gamma)[:, None] + 1e-6
            node_topic_importance = (topic_ppr / denom) * node_idf[:, None]
            col_max = np.max(node_topic_importance, axis=0, keepdims=True)
            valid_cols = col_max > 1e-10
            node_topic_importance = np.where(
                valid_cols, node_topic_importance / np.maximum(col_max, 1e-10), 0.0
            ).astype(np.float32)
        else:
            global_pr = np.zeros((0,), dtype=np.float32)
            node_topic_importance = np.zeros((0, topic_count), dtype=np.float32)

        # 2. 在去锥残差共享空间构建查询路由中心（消除短查询/实体与长段落在非对称模型下的流形偏移）
        topic_query_centroids = np.zeros((topic_count, dimension), dtype=np.float32)
        for t_idx in range(topic_count):
            acc = paragraph_query_seeds[t_idx]
            if num_nodes > 0 and np.any(node_has_vector):
                node_weights = node_topic_importance[:, t_idx] * node_has_vector.astype(np.float32)
                top_n = min(8, num_nodes)
                top_idx = np.argsort(-node_weights)[:top_n]
                top_w = node_weights[top_idx]
                w_sum = float(np.sum(top_w))
                if w_sum > 1e-8:
                    top_vectors, _ = _l2_normalize_rows(node_vectors[top_idx] - query_cone_shift[None, :], copy=False)
                    acc += 0.50 * np.sum(top_vectors * (top_w[:, None] / w_sum), axis=0)
            norm_acc = float(np.linalg.norm(acc))
            topic_query_centroids[t_idx] = (acc / norm_acc) if norm_acc > 1e-8 else topic_smoothed_centroids[t_idx]

        # 3. 关系话题重要性与时效加权段落话题重要性 I(m | t)
        num_relations = int(relation_endpoints.shape[0])
        if num_relations > 0 and num_nodes > 0:
            u_idx = relation_endpoints[:, 0]
            v_idx = relation_endpoints[:, 1]
            u_imp = np.where(u_idx[:, None] >= 0, node_topic_importance[np.maximum(u_idx, 0)], 0.0)
            v_imp = np.where(v_idx[:, None] >= 0, node_topic_importance[np.maximum(v_idx, 0)], 0.0)
            endpoint_imp = 0.5 * (u_imp + v_imp)
            if np.any(relation_has_vector):
                np.subtract(relation_vectors, query_cone_shift[None, :], out=relation_vectors)
                _l2_normalize_rows(relation_vectors, copy=False)
                raw_rel_sem = relation_vectors @ topic_query_centroids.T
                if topic_count > 1:
                    rel_base = np.clip(np.median(raw_rel_sem, axis=1, keepdims=True), 0.0, 0.88)
                    rel_sem = np.maximum(0.0, (raw_rel_sem - rel_base) / np.maximum(0.12, 1.0 - rel_base))
                else:
                    rel_sem = np.maximum(0.0, raw_rel_sem)
                rel_topic_imp = (0.65 * endpoint_imp + 0.35 * rel_sem) * relation_weights[:, None]
            else:
                rel_topic_imp = endpoint_imp * relation_weights[:, None]
        else:
            rel_topic_imp = np.zeros((num_relations, topic_count), dtype=np.float32)

        # 软归属最后一次用于计算话题总量和融合语义分数，随后复用其空间保存图分数。
        masses = [round(float(np.sum(soft_para_responsibilities[:, t])), 3) for t in range(topic_count)]
        has_graph = num_nodes > 0 and (paragraph_node_matrix.nnz > 0 or paragraph_relation_matrix.nnz > 0)
        relation_projection = None
        if num_relations > 0 and paragraph_relation_matrix.nnz > 0:
            pr_row_sums = np.asarray(paragraph_relation_matrix.sum(axis=1)).ravel().astype(np.float32)
            inv_pr = np.zeros_like(pr_row_sums)
            nz = pr_row_sums > 1e-8
            inv_pr[nz] = 1.0 / np.sqrt(pr_row_sums[nz])
            relation_projection = (diags(inv_pr) @ paragraph_relation_matrix).tocsr()

        # 两个输入均为本次构建独占的临时矩阵。按行切片不改变稀疏乘法在行内的累加顺序。
        semantic = raw_para_sem
        graph_scores = soft_para_responsibilities
        for start in range(0, num_paragraphs, 4096):
            rows = slice(start, start + 4096)
            raw = semantic[rows]
            if topic_count > 1:
                base = np.clip(np.median(raw, axis=1, keepdims=True), 0.0, 0.88)
                raw -= base
                raw /= np.maximum(0.12, 1.0 - base)
            np.maximum(0.0, raw, out=raw)
            # 融合软话题责任分布，确保跨多话题段落的次主导话题同样保有连续权重
            raw *= 0.65
            raw += 0.35 * soft_para_responsibilities[rows]

            if has_graph:
                block = graph_scores[rows]
                block.fill(0.0)
                if paragraph_node_matrix.nnz:
                    block += paragraph_node_matrix[rows] @ node_topic_importance
                if relation_projection is not None:
                    block += 0.65 * (relation_projection[rows] @ rel_topic_imp)

        _normalize_topic_columns(semantic)
        if has_graph:
            _normalize_topic_columns(graph_scores)
            graph_ratio = float(self.config.paragraph_graph_importance_ratio)
            graph_scores *= graph_ratio
            semantic *= 1.0 - graph_ratio
            np.add(graph_scores, semantic, out=semantic)

        # 注入时间新鲜度调制，使同一话题下近期更新的状态事实优先于早期陈旧陈述
        paragraph_topic_importance = semantic
        paragraph_topic_importance *= paragraph_freshness[:, None]
        _normalize_topic_columns(paragraph_topic_importance)

        summaries: List[TopicClusterSummary] = []
        for t_idx, eff_mass in enumerate(masses):
            if num_nodes > 0:
                top_node_idx = np.argsort(-node_topic_importance[:, t_idx])[:5]
                top_entities = tuple(
                    node_names[int(i)] for i in top_node_idx if float(node_topic_importance[int(i), t_idx]) > 1e-4
                )
            else:
                top_entities = ()
            top_para_idx = np.argsort(-paragraph_topic_importance[:, t_idx])[:3]
            top_paras = tuple(
                paragraph_hashes[int(i)] for i in top_para_idx if float(paragraph_topic_importance[int(i), t_idx]) > 0.0
            )
            summaries.append(
                TopicClusterSummary(
                    topic_id=t_idx,
                    effective_paragraph_mass=eff_mass,
                    top_entities=top_entities,
                    top_paragraph_hashes=top_paras,
                )
            )

        return (
            global_pr,
            node_topic_importance,
            paragraph_topic_importance,
            topic_query_centroids,
            summaries,
        )


class TopicGraphRetriever:
    """基于 FAISS 双池粗召回、位置无关消息显著性自赋权与预求解话题图扩散的零 LLM 检索器。"""

    def __init__(
        self,
        *,
        paragraph_vector_store: VectorStore,
        graph_vector_store: Optional[VectorStore] = None,
        graph_store: GraphStore,
        metadata_store: MetadataStore,
        embedding_manager: EmbeddingAPIAdapter,
        sparse_index: Optional[SparseBM25Index] = None,
        config: Optional[TopicGraphConfig] = None,
        graph_projection_lock: Optional[ContextManager[Any]] = None,
        build_scratch_dir: Optional[Path] = None,
    ):
        self.paragraph_vector_store = paragraph_vector_store
        self.graph_vector_store = paragraph_vector_store if graph_vector_store is None else graph_vector_store
        self.graph_store = graph_store
        self.metadata_store = metadata_store
        self.embedding_manager = embedding_manager
        self.sparse_index = sparse_index
        self.config = config or TopicGraphConfig()
        self.solver = TopicImportanceSolver(self.config)
        self.build_scratch_dir = build_scratch_dir
        self._graph_projection_lock = graph_projection_lock if graph_projection_lock is not None else nullcontext()

        self._index_lock = RLock()
        self._cached_index: Optional[TopicImportanceIndex] = None

    def _paragraph_stats(self) -> Tuple[int, float]:
        stats_rows = self.metadata_store.query(
            """
            SELECT COUNT(*) AS cnt, COALESCE(MAX(updated_at), 0.0) AS max_upd
            FROM paragraphs
            WHERE (is_deleted IS NULL OR is_deleted = 0)
            """
        )
        para_cnt = int(stats_rows[0]["cnt"]) if stats_rows else 0
        max_upd = round(float(stats_rows[0]["max_upd"]), 4) if stats_rows else 0.0
        return para_cnt, max_upd

    def _vector_and_metadata_key(self) -> Tuple[int, int, int, float]:
        """读取向量池与段落版本，查询 SQLite 时不占用图写锁。"""
        store = self.metadata_store
        if isinstance(store, MetadataStore) and store.paragraph_reads is not None:
            para_cnt, max_upd = store.paragraph_reads.stats(store._resolve_conn(), self._paragraph_stats)
        else:
            para_cnt, max_upd = self._paragraph_stats()
        return (
            int(self.paragraph_vector_store.num_vectors),
            int(self.graph_vector_store.num_vectors),
            para_cnt,
            max_upd,
        )

    def ensure_index_sync(self, *, force_rebuild: bool = False) -> TopicImportanceIndex:
        """在图写锁内校验版本，只有增量投影或全量重建才复制一致的图快照。"""
        with self._index_lock:
            store_key = self._vector_and_metadata_key()
            with self._graph_projection_lock, self.graph_store._state_lock:
                graph_rev = self.graph_store.graph_revision
                node_rev = self.graph_store.node_revision
                cache_key = (graph_rev, node_rev, *store_key)
                if not force_rebuild and self._cached_index is not None and self._cached_index.cache_key == cache_key:
                    return self._cached_index
                nodes = list(self.graph_store._nodes)
                adjacency = self.graph_store._adjacency
                matrix = (
                    adjacency.tocsr(copy=True)
                    if adjacency is not None
                    else csr_matrix((len(nodes), len(nodes)), dtype=np.float32)
                )
                snapshot = GraphSnapshot(nodes, matrix, graph_rev, node_rev)

            if not force_rebuild and self._cached_index is not None:
                projected = self.solver.project_incremental(
                    existing=self._cached_index,
                    paragraph_vector_store=self.paragraph_vector_store,
                    graph_vector_store=self.graph_vector_store,
                    graph_snapshot=snapshot,
                    metadata_store=self.metadata_store,
                    cache_key=cache_key,
                    _defer_scores=True,
                )
                if projected is not None:
                    if isinstance(projected._topic_scores, _TopicScoreUpdate):
                        # 撤下缓存后，仍在使用旧索引的读者会保留行视图，必须另分配矩阵。
                        previous = ref(self._cached_index)
                        self._cached_index = None
                        try:
                            projected._topic_scores = projected._topic_scores.finish()
                        except BaseException:
                            self._cached_index = previous()
                            raise
                    self._cached_index = projected
                    return projected

            prev_builds = self._cached_index.full_build_count if self._cached_index is not None else 0
            persistent = None
            if self.config.topic_index_snapshot and not self.metadata_store._resolve_conn().in_transaction:
                from .topic_graph_snapshot import TopicGraphSnapshot

                restore = not force_rebuild and self._cached_index is None
                # 摘要和行号必须属于同一个 SQLite 读视图。WAL 下人物核验等后台任务仍可提交进度。
                with self.metadata_store.transaction() if restore else nullcontext():
                    persistent = TopicGraphSnapshot(
                        paragraphs=self.paragraph_vector_store,
                        graph_vectors=self.graph_vector_store,
                        graph=snapshot,
                        metadata=self.metadata_store,
                        solver=self.solver,
                    )
                    restored = persistent.load(cache_key) if restore else None
                if restored is not None:
                    # 读事务结束后再核对在线索引的版本，避免把并发新增的段落算进旧快照。
                    current_key = self._vector_and_metadata_key()
                    with self._graph_projection_lock, self.graph_store._state_lock:
                        unchanged = (
                            self.graph_store.graph_revision,
                            self.graph_store.node_revision,
                            *current_key,
                        ) == cache_key
                    if unchanged:
                        self._cached_index = restored
                        return restored
                    del restored

            # 临时文件只用于全量构建。目录不参与求解签名，热查询和增量投影无需访问它。
            directory = self.build_scratch_dir
            if directory is not None:
                if not directory.is_absolute():
                    directory = self.metadata_store.get_db_path().parent.parent / directory
                if not directory.is_dir():
                    raise NotADirectoryError(directory)
            index = self.solver.build_index(
                paragraph_vector_store=self.paragraph_vector_store,
                graph_vector_store=self.graph_vector_store,
                graph_snapshot=snapshot,
                metadata_store=self.metadata_store,
                cache_key=cache_key,
                previous_full_builds=prev_builds,
                vector_buffer=partial(topic_graph_workspace.scratch_matrix, directory) if directory else None,
            )
            if persistent is not None:
                try:
                    persistent.save(index)
                except OSError:
                    logger.exception("话题索引已构建，但无法保存重启快照")
            self._cached_index = index
            return index

    async def ensure_index(self, *, force_rebuild: bool = False) -> TopicImportanceIndex:
        """在工作线程中读取或更新索引。"""
        return await cancellation_safe_to_thread(self.ensure_index_sync, force_rebuild=force_rebuild)

    @staticmethod
    def _clean_recent_messages(messages: Sequence[str], max_messages: int) -> List[str]:
        """过滤纯标点/空白与纯语气词刷屏消息，保留最新若干条候选文本。"""
        cleaned: List[str] = []
        for raw in messages:
            text = str(raw or "").strip()
            if not text or _PURE_NOISE_RE.match(text) or _REPEATED_LAUGH_RE.match(text):
                continue
            cleaned.append(text)
        if not cleaned:
            return []
        return cleaned[-max(1, int(max_messages)) :]

    async def retrieve(
        self,
        query: str,
        top_k: int = 10,
        *,
        scope: Optional[RetrievalScope] = None,
        allowed_paragraph_ids: Optional[Collection[str]] = None,
    ) -> List[RetrievalResult]:
        """单查询入口（兼容 DualPathRetriever.retrieve 结果协议）。"""
        return await self.retrieve_from_messages(
            messages=[query],
            top_k=top_k,
            scope=scope,
            allowed_paragraph_ids=allowed_paragraph_ids,
        )

    async def retrieve_from_messages(
        self,
        messages: Sequence[str],
        top_k: int = 10,
        *,
        scope: Optional[RetrievalScope] = None,
        allowed_paragraph_ids: Optional[Collection[str]] = None,
    ) -> List[RetrievalResult]:
        """从最新若干条聊天消息执行零 LLM 显著性自举赋权 + FAISS 粗召回 + 话题图扩散检索。"""
        cleaned_messages = self._clean_recent_messages(messages, self.config.max_recent_messages)
        if not cleaned_messages or top_k <= 0:
            return []
        if scope is not None and scope.empty:
            return []

        prefix = str(self.config.query_instruction_prefix or "")
        texts_for_encode = [f"{prefix}{m}" for m in cleaned_messages] if prefix else cleaned_messages
        raw_embeddings = await self.embedding_manager.encode_batch(texts_for_encode)
        msg_matrix = np.asarray(raw_embeddings, dtype=np.float32)
        if msg_matrix.ndim == 1:
            msg_matrix = msg_matrix.reshape(1, -1)

        # 已解析的会话范围是不可变集合，可以直接交给工作线程。
        resolved_allowed: Optional[AbstractSet[str]] = frozenset(scope.paragraph_ids) if scope is not None else None
        if allowed_paragraph_ids is not None:
            extra_allowed = {str(item) for item in allowed_paragraph_ids if str(item)}
            resolved_allowed = extra_allowed if resolved_allowed is None else (resolved_allowed & extra_allowed)

        return await cancellation_safe_to_thread(
            self._retrieve_sync,
            cleaned_messages=cleaned_messages,
            msg_matrix=msg_matrix,
            top_k=max(1, int(top_k)),
            allowed_paragraph_ids=resolved_allowed,
        )

    @staticmethod
    def _calibrate_evt_channel(scores: np.ndarray, peak_confidence: float) -> np.ndarray:
        """结合极值统计置信度（peak_confidence ∈ [0, 1]）校准候选分，保留已去底噪通道的真实多跳衰减比例。"""
        if scores.size == 0 or peak_confidence <= 1e-6:
            return np.zeros_like(scores, dtype=np.float32)
        max_val = float(np.max(scores))
        if max_val <= 1e-8:
            return np.zeros_like(scores, dtype=np.float32)
        rel = np.clip(scores / max_val, 0.0, 1.0)
        return (rel * float(peak_confidence)).astype(np.float32, copy=False)

    def _fetch_top_paragraphs_metadata(self, target_hashes: Sequence[str]) -> Dict[str, Tuple[str, Dict[str, Any]]]:
        """仅对最终命中的 Top-K 段落按哈希批量回表读取正文与元数据。"""
        if not target_hashes:
            return {}
        placeholders = ",".join("?" for _ in target_hashes)
        rows = self.metadata_store.query(
            f"""
            SELECT hash, content, source, metadata, knowledge_type
            FROM paragraphs
            WHERE hash IN ({placeholders})
            """,
            tuple(target_hashes),
        )
        out: Dict[str, Tuple[str, Dict[str, Any]]] = {}
        for row in rows:
            p_hash = str(row["hash"]).strip()
            content = str(row["content"] or "")
            meta = coerce_metadata_dict(row.get("metadata"))
            if row.get("source"):
                meta.setdefault("source", row["source"])
            if row.get("knowledge_type"):
                meta.setdefault("knowledge_type", row["knowledge_type"])
            out[p_hash] = (content, meta)
        return out

    def _retrieve_sync(
        self,
        *,
        cleaned_messages: List[str],
        msg_matrix: np.ndarray,
        top_k: int,
        allowed_paragraph_ids: Optional[AbstractSet[str]],
    ) -> List[RetrievalResult]:
        """在工作线程中执行位置无关显著性评估、FAISS 双池粗召回、话题路由与局部图扩散。"""
        index = self.ensure_index_sync()
        num_paragraphs = len(index._paragraph_hashes)
        if num_paragraphs == 0:
            return []

        if msg_matrix.shape[1] != index.dimension:
            raise ValueError(f"消息向量维度 ({msg_matrix.shape[1]}) 与索引维度 ({index.dimension}) 不一致")

        msg_vecs, valid_msgs = _l2_normalize_rows(msg_matrix)
        if not np.any(valid_msgs):
            return []

        min_rel_gate = float(self.config.min_relevance_score)
        # 阈值允许零分时，范围外的零分行也影响原有排序，保留全量通道。
        scope_rows = (
            index._narrow_scope_rows(allowed_paragraph_ids)
            if allowed_paragraph_ids is not None and min_rel_gate > 0
            else None
        )
        if scope_rows is not None and not scope_rows.size:
            return []

        num_msgs = len(cleaned_messages)
        num_nodes = len(index.node_names)
        num_relations = len(index.relation_hashes)

        csls_w = float(self.config.csls_debias_weight)

        # 1. 基于段落/实体/关系三池同质探针分别估计无偏背景零分布 (μ_0, σ_0) 与 Šidák-Gaussian 极值门限
        para_mu, para_sigma = _estimate_query_null_distribution(
            msg_vecs,
            index.para_probe_vectors,
            index.fallback_para_null,
            probe_csls_bias=index.para_probe_csls_bias,
            csls_weight=csls_w,
        )
        ent_mu, ent_sigma = _estimate_query_null_distribution(
            msg_vecs,
            index.entity_probe_vectors,
            index.fallback_entity_null,
            probe_csls_bias=index.entity_probe_csls_bias,
            csls_weight=csls_w,
        )
        rel_mu, rel_sigma = _estimate_query_null_distribution(
            msg_vecs,
            index.relation_probe_vectors,
            index.fallback_relation_null,
            probe_csls_bias=index.relation_probe_csls_bias,
            csls_weight=csls_w,
        )

        # 计入窗口消息数 M 的多重检验极值分位与各粒度独立的右尾偏度补偿 λ_tail
        evt_scale = float(self.config.evt_noise_scale)
        evt_alpha = float(self.config.evt_false_alarm_alpha)
        para_z_floor = max(
            1.35,
            float(index.para_tail_factor)
            * _evt_noise_ceiling(
                max(1, num_paragraphs),
                evt_scale * 0.96,
                num_queries=num_msgs,
                alpha=evt_alpha,
                probe_count=max(8, int(index.para_probe_vectors.shape[0])),
            ),
        )
        ent_z_floor = max(
            1.45,
            float(index.entity_tail_factor)
            * _evt_noise_ceiling(
                max(1, num_nodes),
                evt_scale,
                num_queries=num_msgs,
                alpha=evt_alpha,
                probe_count=max(8, int(index.entity_probe_vectors.shape[0])),
            ),
        )
        rel_z_floor = max(
            1.45,
            float(index.relation_tail_factor)
            * _evt_noise_ceiling(
                max(1, num_relations),
                evt_scale,
                num_queries=num_msgs,
                alpha=evt_alpha,
                probe_count=max(8, int(index.relation_probe_vectors.shape[0])),
            ),
        )

        cand_p_k = max(top_k * 2, int(self.config.candidate_paragraph_top_k))
        cand_g_k = max(48, int(self.config.candidate_graph_top_k))
        sparse_enabled = bool(
            self.sparse_index is not None and self.sparse_index.config.enabled and self.config.sparse_weight > 0.0
        )

        # 2. 逐消息独立执行 FAISS 双池粗召回、特异性字面扫描与稀疏词项信噪比评估，计算位置无关显著性 ψ_m
        msg_lit_nodes: List[List[Tuple[int, float, int]]] = [[] for _ in range(num_msgs)]
        msg_vec_nodes: List[List[Tuple[int, float, float]]] = [[] for _ in range(num_msgs)]
        msg_vec_rels: List[List[Tuple[int, float, float]]] = [[] for _ in range(num_msgs)]
        msg_para_hits: List[List[Tuple[int, float, float]]] = [[] for _ in range(num_msgs)]
        msg_sparse_cache: List[Tuple[float, float, List[Dict[str, Any]]]] = [(0.0, 0.0, []) for _ in range(num_msgs)]
        msg_salience = np.zeros((num_msgs,), dtype=np.float32)

        # 分块索引内同一轮有效消息共享读盘。图锚点仍按全图召回，不套用段落可见范围。
        rows = np.flatnonzero(valid_msgs)
        paragraph_batches: Dict[int, Tuple[List[str], List[float]]] = {}
        if (
            isinstance(self.paragraph_vector_store, VectorStore)
            and self.paragraph_vector_store.index_cache_bytes
            and self.paragraph_vector_store.num_vectors > 0
        ):
            hits = self.paragraph_vector_store.search_batch(
                msg_vecs[rows],
                k=cand_p_k,
                allowed_ids=allowed_paragraph_ids,
            )
            paragraph_batches = dict(zip(rows.tolist(), hits, strict=True))
        graph_batches: Dict[int, Tuple[List[str], List[float]]] = {}
        if (
            isinstance(self.graph_vector_store, VectorStore)
            and self.graph_vector_store.index_cache_bytes
            and self.graph_vector_store.num_vectors > 0
        ):
            hits = self.graph_vector_store.search_batch(msg_vecs[rows], k=cand_g_k)
            graph_batches = dict(zip(rows.tolist(), hits, strict=True))

        for m_idx in range(num_msgs):
            if not valid_msgs[m_idx]:
                continue
            msg_text = cleaned_messages[m_idx]
            q_vec = msg_vecs[m_idx]
            e_mu_m = float(ent_mu[m_idx])
            e_sig_m = float(ent_sigma[m_idx])
            r_mu_m = float(rel_mu[m_idx])
            r_sig_m = float(rel_sigma[m_idx])
            p_mu_m = float(para_mu[m_idx])
            p_sig_m = float(para_sigma[m_idx])

            # 2a. 特异性实体/别名 Aho-Corasick 扫描
            best_lit_sal = 0.0
            matched_pat_count = 0
            max_pat_len = 0
            if index.pattern_to_node_indices:
                matched = index.literal_matcher.find_all(msg_text.lower())
                matched_pat_count = len(matched)
                for pat, count in matched.items():
                    pat_len = len(pat)
                    if pat_len > max_pat_len:
                        max_pat_len = pat_len
                    u_tuple = index.pattern_to_node_indices.get(pat, ())
                    for u_int in u_tuple:
                        len_factor = min(1.35, 0.62 + 0.16 * float(pat_len))
                        idf_val = float(index.node_idf[u_int])
                        lit_strength = len_factor * idf_val * (1.0 + 0.12 * log(float(count)))
                        msg_lit_nodes[m_idx].append((u_int, lit_strength, pat_len))
                        if pat_len >= 3 or matched_pat_count >= 2:
                            sal_contrib = min(1.0, (lit_strength - 0.85) / 1.85)
                        else:
                            # 孤立单个双字词降低先验显著性，防止日常口水句偶然撞上双字节点
                            sal_contrib = min(0.28, max(0.0, (lit_strength - 1.35) / 3.00))
                        if sal_contrib > best_lit_sal:
                            best_lit_sal = max(0.0, sal_contrib)

            # 2b. 图向量池 FAISS 粗召回（结合一维 CSLS 偏置消除向量 Hub 干扰）
            best_graph_z_excess = 0.0
            if self.graph_vector_store.num_vectors > 0:
                if graph_batches:
                    g_ids, g_scores = graph_batches[m_idx]
                else:
                    g_ids, g_scores = self.graph_vector_store.search(q_vec, k=cand_g_k)
                for g_id, raw_cos in zip(g_ids, g_scores, strict=True):
                    is_ent = False
                    item_idx: Optional[int] = None
                    if g_id.startswith("entity:"):
                        item_idx = index.node_hash_to_idx.get(g_id[7:])
                        is_ent = True
                    elif g_id.startswith("relation:"):
                        item_idx = index.rel_hash_to_idx.get(g_id[9:])
                    else:
                        u_try = index.node_hash_to_idx.get(g_id)
                        if u_try is not None:
                            item_idx = u_try
                            is_ent = True
                        else:
                            item_idx = index.rel_hash_to_idx.get(g_id)

                    if item_idx is None:
                        continue

                    if is_ent:
                        item_bias = float(index.node_csls_bias[item_idx])
                        adj_cos = float(raw_cos) - csls_w * item_bias
                        z_val = (adj_cos - e_mu_m) / e_sig_m
                        if z_val <= ent_z_floor:
                            continue
                        excess_cos = max(0.0, (adj_cos - max(0.0, e_mu_m)) / max(0.12, 1.0 - max(0.0, e_mu_m)))
                        z_excess = z_val - ent_z_floor
                        if z_excess > best_graph_z_excess:
                            best_graph_z_excess = z_excess
                        msg_vec_nodes[m_idx].append((item_idx, excess_cos, z_excess))
                    else:
                        item_bias = float(index.relation_csls_bias[item_idx])
                        adj_cos = float(raw_cos) - csls_w * item_bias
                        z_val = (adj_cos - r_mu_m) / r_sig_m
                        if z_val <= rel_z_floor:
                            continue
                        excess_cos = max(0.0, (adj_cos - max(0.0, r_mu_m)) / max(0.12, 1.0 - max(0.0, r_mu_m)))
                        z_excess = z_val - rel_z_floor
                        if z_excess > best_graph_z_excess:
                            best_graph_z_excess = z_excess
                        msg_vec_rels[m_idx].append((item_idx, excess_cos, z_excess))

            # 2c. 段落向量池 FAISS 粗召回（结合一维 CSLS 偏置补偿长对话块稀释并压制泛化短块 Hub）
            best_para_z_excess = 0.0
            if self.paragraph_vector_store.num_vectors > 0:
                if paragraph_batches:
                    p_ids, p_scores = paragraph_batches[m_idx]
                else:
                    p_ids, p_scores = self.paragraph_vector_store.search(
                        q_vec,
                        k=cand_p_k,
                        allowed_ids=allowed_paragraph_ids,
                    )
                for p_hash, raw_cos in zip(p_ids, p_scores, strict=True):
                    p_idx = index._paragraph_positions.get(p_hash)
                    if p_idx is None:
                        continue
                    adj_cos = float(raw_cos) - csls_w * float(index.paragraph_csls_bias[p_idx])
                    z_val = (adj_cos - p_mu_m) / p_sig_m
                    if z_val <= para_z_floor:
                        continue
                    excess_cos = max(0.0, (adj_cos - max(0.0, p_mu_m)) / max(0.12, 1.0 - max(0.0, p_mu_m)))
                    z_excess = max(0.0, z_val - para_z_floor)
                    if z_excess > best_para_z_excess:
                        best_para_z_excess = z_excess
                    msg_para_hits[m_idx].append((p_idx, excess_cos, z_val))

            # 2d. 稀疏词项信噪比探测（支撑简称/截断实体的位置无关显著性定位，并缓存结果供阶段 7 复用）
            sparse_sal = 0.0
            if sparse_enabled and self.sparse_index is not None:
                s_hits = self.sparse_index.search(
                    query=msg_text,
                    k=max(32, top_k * 3),
                    allowed_ids=allowed_paragraph_ids,
                )
                if s_hits:
                    h_scores = np.asarray([max(0.0, float(h.get("score", 0.0))) for h in s_hits], dtype=np.float32)
                    m_max_h = float(np.max(h_scores))
                    if m_max_h > 1e-6:
                        med_h = float(np.median(h_scores)) if h_scores.size >= 4 else 0.0
                        # 要求 BM25 峰值显著高于中位背景且绝对分超过口水词底噪
                        snr_gap = max(0.0, m_max_h - max(1.25, 1.45 * med_h))
                        snr_conf = min(1.0, snr_gap / 2.20)
                        msg_sparse_cache[m_idx] = (m_max_h, snr_conf, s_hits)
                        sparse_sal = 0.82 * snr_conf

            graph_sal = best_graph_z_excess / (best_graph_z_excess + 1.50) if best_graph_z_excess > 0.0 else 0.0
            para_sal = 0.80 * (best_para_z_excess / (best_para_z_excess + 1.60)) if best_para_z_excess > 0.0 else 0.0
            msg_salience[m_idx] = max(best_lit_sal, graph_sal, para_sal, sparse_sal)

        # 3. 位置无关消息权重合成：由各消息自身记忆显著性主导，时间衰减仅作平局微调（消除“末句必为正题”偏置）
        rec_tie = float(self.config.recency_tiebreak_strength)
        rec_decay = float(self.config.recency_decay)
        recency_prior = np.asarray(
            [(1.0 - rec_tie) + rec_tie * (rec_decay ** float(num_msgs - 1 - i)) for i in range(num_msgs)],
            dtype=np.float32,
        )
        recency_prior *= valid_msgs.astype(np.float32)

        max_sal = float(np.max(msg_salience))
        if max_sal > 0.08:
            rel_sal = msg_salience / max_sal
            # 低显著性闲聊消息被自适应压制至 0.06 以下，无论它排在窗口开头、中间还是末尾
            msg_weights = np.where(rel_sal >= 0.22, rel_sal * recency_prior, 0.05 * rel_sal * recency_prior).astype(
                np.float32
            )
            # 指代追问承接：仅当紧邻上一句刚刚激活了强记忆锚点且最新句为简短追问时，赋予最新句适度语义导向权重
            latest_valid = int(np.flatnonzero(valid_msgs)[-1])
            if (
                latest_valid >= 1
                and not msg_lit_nodes[latest_valid]
                and msg_salience[latest_valid] < 0.25 * max_sal
                and float(rel_sal[latest_valid - 1]) >= 0.45
                and len(cleaned_messages[latest_valid]) <= 12
            ):
                msg_weights[latest_valid] = max(float(msg_weights[latest_valid]), 0.36 * float(np.max(msg_weights)))
        else:
            # 全部消息均无显著图/段落锚点时，保留温和时间权重供后续稀疏通道或拒识门控裁决
            msg_weights = (0.30 * recency_prior).astype(np.float32)

        max_mw = float(np.max(msg_weights))
        if max_mw > 1e-8:
            msg_weights /= max_mw

        window_vec = np.sum(msg_vecs * msg_weights[:, None], axis=0, keepdims=True)
        window_vec, _ = _l2_normalize_rows(window_vec)

        # 4. 聚合全窗口图锚点种子与直接关系证据
        node_seed = np.zeros((num_nodes,), dtype=np.float32)
        direct_relation_scores = np.zeros((num_relations,), dtype=np.float32)
        peak_lit_confidence = 0.0
        peak_graph_z_excess = 0.0
        peak_para_z_excess = 0.0

        for m_idx in range(num_msgs):
            w_m = float(msg_weights[m_idx])
            if w_m <= 0.02:
                continue

            has_corroboration = bool(
                msg_vec_nodes[m_idx]
                or msg_vec_rels[m_idx]
                or msg_sparse_cache[m_idx][1] > 0.10
                or len(msg_lit_nodes[m_idx]) >= 2
            )
            for u_int, lit_strength, pat_len in msg_lit_nodes[m_idx]:
                # 孤立未佐证的双字匹配强衰减，杜绝日常口水词误唤醒图扩散
                corrob_scale = 1.0 if (pat_len >= 3 or has_corroboration) else 0.16
                score = w_m * lit_strength * corrob_scale
                if score > node_seed[u_int]:
                    node_seed[u_int] = score
                lit_conf = min(1.0, (lit_strength / 2.05) * corrob_scale) * w_m
                if lit_conf > peak_lit_confidence:
                    peak_lit_confidence = lit_conf

            for u_int, excess_cos, z_excess in msg_vec_nodes[m_idx]:
                strength = w_m * excess_cos * (z_excess / (z_excess + 1.40)) * float(index.node_idf[u_int])
                if strength > node_seed[u_int]:
                    node_seed[u_int] = strength
                if w_m * z_excess > peak_graph_z_excess:
                    peak_graph_z_excess = w_m * z_excess

            for r_int, excess_cos, z_excess in msg_vec_rels[m_idx]:
                r_strength = w_m * excess_cos * (z_excess / (z_excess + 1.30)) * float(index.relation_weights[r_int])
                if r_strength > direct_relation_scores[r_int]:
                    direct_relation_scores[r_int] = r_strength
                if w_m * z_excess > peak_graph_z_excess:
                    peak_graph_z_excess = w_m * z_excess
                u_end, v_end = index.relation_endpoints[r_int]
                if u_end >= 0:
                    ep = 0.72 * r_strength * float(index.node_idf[int(u_end)])
                    if ep > node_seed[int(u_end)]:
                        node_seed[int(u_end)] = ep
                if v_end >= 0:
                    ep = 0.72 * r_strength * float(index.node_idf[int(v_end)])
                    if ep > node_seed[int(v_end)]:
                        node_seed[int(v_end)] = ep

        # 补充窗口合成向量的关系粗召回（兼顾跨句互补指代，如 m_0 提主语、m_1 追问属性）
        if num_msgs > 1 and num_relations > 0:
            win_r_mu, win_r_sig = _estimate_query_null_distribution(
                window_vec,
                index.relation_probe_vectors,
                index.fallback_relation_null,
                probe_csls_bias=index.relation_probe_csls_bias,
                csls_weight=csls_w,
            )
            if self.graph_vector_store.num_vectors > 0:
                wg_ids, wg_scores = self.graph_vector_store.search(window_vec[0], k=min(48, cand_g_k))
                for g_id, raw_cos in zip(wg_ids, wg_scores, strict=True):
                    if not g_id.startswith("relation:"):
                        continue
                    r_idx = index.rel_hash_to_idx.get(g_id[9:])
                    if r_idx is None:
                        continue
                    adj_w_cos = float(raw_cos) - csls_w * float(index.relation_csls_bias[r_idx])
                    z_val = (adj_w_cos - float(win_r_mu[0])) / float(win_r_sig[0])
                    if z_val <= rel_z_floor:
                        continue
                    z_ex = z_val - rel_z_floor
                    ex_cos = max(
                        0.0,
                        (adj_w_cos - max(0.0, float(win_r_mu[0]))) / max(0.12, 1.0 - max(0.0, float(win_r_mu[0]))),
                    )
                    w_rel = 0.65 * ex_cos * (z_ex / (z_ex + 1.30)) * float(index.relation_weights[r_idx])
                    if w_rel > direct_relation_scores[r_idx]:
                        direct_relation_scores[r_idx] = w_rel
                    if 0.75 * z_ex > peak_graph_z_excess:
                        peak_graph_z_excess = 0.75 * z_ex

        max_seed = float(np.max(node_seed)) if num_nodes > 0 else 0.0
        node_seed_norm = (node_seed / max_seed) if max_seed > 1e-8 else node_seed

        # 5. 软话题路由（支持消融实验：当门控/调制/先验全置 0 时完全跳过话题干预）
        topic_enabled = (
            float(self.config.topic_gate_strength) > 0.0
            or float(self.config.topic_modulation_strength) > 0.0
            or float(self.config.topic_prior_boost_weight) > 0.0
        )
        topic_count = index.topic_count
        active_topic_ids: List[int] = []
        active_topic_weights = np.zeros((topic_count,), dtype=np.float32)
        topic_activation_confidence = 0.0

        if topic_enabled and topic_count > 0:
            res_msg_vecs, _ = _l2_normalize_rows(msg_vecs - index.query_cone_shift[None, :])
            raw_msg_t = res_msg_vecs @ index.topic_query_centroids.T
            if topic_count > 1:
                t_med = np.clip(np.median(raw_msg_t, axis=1, keepdims=True), 0.0, 0.88)
                msg_t_ex = np.maximum(0.0, (raw_msg_t - t_med) / np.maximum(0.12, 1.0 - t_med))
            else:
                msg_t_ex = np.maximum(0.0, raw_msg_t)
            sem_topic_score = np.max(msg_t_ex * msg_weights[:, None], axis=0)

            if num_nodes > 0 and max_seed > 1e-8:
                seed_mass = node_seed_norm / max(1e-8, float(np.sum(node_seed_norm)))
                node_topic_score = seed_mass @ index.node_topic_importance
                raw_topic_score = 0.28 * sem_topic_score + 0.72 * node_topic_score
            else:
                raw_topic_score = sem_topic_score

            sorted_t = np.sort(raw_topic_score)[::-1]
            max_t_score = float(sorted_t[0])
            margin_t = float(sorted_t[0] - sorted_t[1]) if sorted_t.size >= 2 else max_t_score
            # 话题激活置信度同时考察绝对归属分与第1/第2话题区分裕度，歧义时自动减弱门控避免误伤
            topic_activation_confidence = min(1.0, 0.55 * (max_t_score / 0.28) + 0.45 * (margin_t / 0.14))
            top_m = min(int(self.config.active_top_topics), max(1, (topic_count + 1) // 2))
            top_t_indices = np.argsort(-raw_topic_score)[:top_m]
            selected_scores = raw_topic_score[top_t_indices]
            temp = max(1e-3, float(self.config.topic_routing_temperature))
            shifted = (selected_scores - float(np.max(selected_scores))) / temp
            exp_w = np.exp(np.clip(shifted, -30.0, 0.0))
            norm_w = exp_w / max(1e-8, float(np.sum(exp_w)))

            for t_id, w_val in zip(top_t_indices, norm_w, strict=True):
                t_int = int(t_id)
                active_topic_ids.append(t_int)
                active_topic_weights[t_int] = float(w_val)

        # 6. 激活话题门控下的 1~2 跳局部图连通扩散（门控强度随话题路由置信度自适应缩放）
        if num_nodes > 0 and max_seed > 1e-8:
            gate_eta = float(self.config.topic_gate_strength) * float(topic_activation_confidence)
            if topic_enabled and topic_count > 0 and gate_eta > 0.0:
                active_node_imp = index.node_topic_importance @ active_topic_weights
                topic_node_gate = (1.0 - gate_eta) + gate_eta * active_node_imp
            else:
                topic_node_gate = np.ones((num_nodes,), dtype=np.float32)

            if index.norm_propagation.nnz > 0:
                hop1 = topic_node_gate * (index.norm_propagation @ node_seed_norm)
                hop2 = topic_node_gate * (index.norm_propagation @ hop1)
                node_connectivity = (
                    node_seed_norm + float(self.config.hop1_decay) * hop1 + float(self.config.hop2_decay) * hop2
                )
            else:
                node_connectivity = node_seed_norm * topic_node_gate
        else:
            node_connectivity = np.zeros((num_nodes,), dtype=np.float32)

        # 7. 汇总段落多通道得分（全部源自 FAISS 候选集与稀疏图传播，零全表稠密矩阵内积）
        raw_sem_scores = np.zeros((num_paragraphs,), dtype=np.float32)
        for m_idx in range(num_msgs):
            w_m = float(msg_weights[m_idx])
            if w_m <= 0.02:
                continue
            for p_idx, excess_cos, z_val in msg_para_hits[m_idx]:
                val = w_m * excess_cos
                if val > raw_sem_scores[p_idx]:
                    raw_sem_scores[p_idx] = val
                z_ex = max(0.0, z_val - para_z_floor) * w_m
                if z_ex > peak_para_z_excess:
                    peak_para_z_excess = z_ex

        raw_direct_rel_para = np.zeros((num_paragraphs,), dtype=np.float32)
        if num_relations > 0 and index.paragraph_relation_matrix.nnz > 0 and np.any(direct_relation_scores > 0.0):
            active_rel_indices = np.flatnonzero(direct_relation_scores > 0.0)
            if active_rel_indices.size > 0:
                # 直接关系分逐段独立。高频关系可能覆盖全库，先取可见行再查命中列。
                relations = index.paragraph_relation_matrix
                if scope_rows is not None:
                    relations = relations[scope_rows]
                touched_p = np.flatnonzero(np.asarray(relations[:, active_rel_indices].sum(axis=1)).ravel() > 0.0)
                if scope_rows is not None:
                    touched_p = scope_rows[touched_p]
                for p_int in touched_p:
                    best_r = 0.0
                    extra_r = 0.0
                    for r_idx, grounding_w in index.iter_paragraph_relations(int(p_int)):
                        s_r = float(direct_relation_scores[r_idx]) * grounding_w
                        if s_r <= 0.0:
                            continue
                        if s_r > best_r:
                            extra_r += best_r
                            best_r = s_r
                        else:
                            extra_r += s_r
                    if best_r > 0.0:
                        raw_direct_rel_para[int(p_int)] = best_r + 0.15 * extra_r

        raw_diffusion_scores = np.zeros((num_paragraphs,), dtype=np.float32)
        if num_nodes > 0 and index.paragraph_node_matrix.nnz > 0 and np.any(node_connectivity > 0.0):
            raw_diffusion_scores += np.asarray(index.paragraph_node_matrix @ node_connectivity).ravel()

        induced_rel = np.zeros((num_relations,), dtype=np.float32)
        if num_relations > 0 and num_nodes > 0 and np.any(node_connectivity > 0.0):
            u_end = index.relation_endpoints[:, 0]
            v_end = index.relation_endpoints[:, 1]
            u_conn = np.where(u_end >= 0, node_connectivity[np.maximum(u_end, 0)], 0.0)
            v_conn = np.where(v_end >= 0, node_connectivity[np.maximum(v_end, 0)], 0.0)
            co_active_bonus = np.where((u_conn > 1e-4) & (v_conn > 1e-4), 1.15, 0.45)
            induced_rel = 0.5 * (u_conn + v_conn) * co_active_bonus * index.relation_weights
            if index.paragraph_relation_matrix.nnz > 0:
                raw_diffusion_scores += 0.45 * np.asarray(index.paragraph_relation_matrix @ induced_rel).ravel()

        max_dir_rel = float(np.max(direct_relation_scores)) if num_relations > 0 else 0.0
        norm_dir_rel = direct_relation_scores / max_dir_rel if max_dir_rel > 1e-8 else direct_relation_scores
        max_ind_rel = float(np.max(induced_rel)) if num_relations > 0 else 0.0
        norm_ind_rel = induced_rel / max_ind_rel if max_ind_rel > 1e-8 else induced_rel
        relation_reach_scores = np.maximum(norm_dir_rel, 0.65 * norm_ind_rel)

        # 稀疏 BM25 通道：直接复用阶段 2d 已计算并经过信噪比门控的稀疏命中结果
        raw_sparse_scores = np.zeros((num_paragraphs,), dtype=np.float32)
        peak_sparse_confidence = 0.0
        if sparse_enabled:
            for m_int in range(num_msgs):
                w_m = float(msg_weights[m_int])
                if w_m < 0.22:
                    continue
                msg_max_hit, snr_conf, sparse_hits = msg_sparse_cache[m_int]
                if snr_conf <= 1e-6 or msg_max_hit <= 1e-6 or not sparse_hits:
                    continue
                if w_m * snr_conf > peak_sparse_confidence:
                    peak_sparse_confidence = w_m * snr_conf
                for hit in sparse_hits:
                    p_idx = index._paragraph_positions.get(str(hit.get("hash", "")))
                    if p_idx is None:
                        continue
                    hit_val = max(0.0, float(hit.get("score", 0.0)))
                    norm_hit = (hit_val / msg_max_hit) * snr_conf
                    weighted_hit = w_m * norm_hit
                    if weighted_hit > raw_sparse_scores[p_idx]:
                        raw_sparse_scores[p_idx] = weighted_hit + 0.15 * raw_sparse_scores[p_idx]
                    else:
                        raw_sparse_scores[p_idx] += 0.15 * weighted_hit

        if topic_enabled and topic_count > 0:
            para_topic_scores = (index._score_matrix() @ active_topic_weights).astype(np.float32, copy=False)
        else:
            para_topic_scores = np.zeros((num_paragraphs,), dtype=np.float32)

        if scope_rows is not None:
            # 矩阵乘法仍使用原尺寸与累加次序。校准和融合只需保留范围内的行。
            raw_sem_scores = raw_sem_scores[scope_rows]
            raw_direct_rel_para = raw_direct_rel_para[scope_rows]
            raw_diffusion_scores = raw_diffusion_scores[scope_rows]
            raw_sparse_scores = raw_sparse_scores[scope_rows]
            para_topic_scores = para_topic_scores[scope_rows]
        elif allowed_paragraph_ids is not None:
            excluded = np.fromiter(
                (h not in allowed_paragraph_ids for h in index._paragraph_hashes),
                dtype=bool,
                count=num_paragraphs,
            )
            if excluded.all():
                return []
            raw_sem_scores[excluded] = 0
            raw_direct_rel_para[excluded] = 0
            raw_diffusion_scores[excluded] = 0
            raw_sparse_scores[excluded] = 0
            para_topic_scores[excluded] = 0
            del excluded

        # 8. 基于极值统计信噪比的绝对置信度校准与纯闲聊拒识
        sem_peak_conf = peak_para_z_excess / (peak_para_z_excess + 1.65) if peak_para_z_excess > 0.0 else 0.0
        rel_peak_conf = peak_graph_z_excess / (peak_graph_z_excess + 1.75) if peak_graph_z_excess > 0.0 else 0.0
        diff_peak_conf = max(peak_lit_confidence, rel_peak_conf)

        cal_sem = self._calibrate_evt_channel(raw_sem_scores, sem_peak_conf)
        cal_rel = self._calibrate_evt_channel(raw_direct_rel_para, rel_peak_conf)
        cal_diff = self._calibrate_evt_channel(raw_diffusion_scores, diff_peak_conf)
        if np.any(cal_rel > 0.0):
            cal_conn = (0.55 * cal_rel + 0.45 * cal_diff).astype(np.float32)
            raw_conn_scores = raw_direct_rel_para + 0.55 * raw_diffusion_scores
        else:
            cal_conn = cal_diff
            raw_conn_scores = raw_diffusion_scores
        del cal_rel, cal_diff, raw_direct_rel_para, raw_diffusion_scores
        cal_sparse = self._calibrate_evt_channel(raw_sparse_scores, peak_sparse_confidence)
        del raw_sparse_scores

        w_sem = float(self.config.semantic_weight)
        w_conn = float(self.config.graph_connectivity_weight)
        w_sparse = float(self.config.sparse_weight) * float(peak_sparse_confidence)
        weight_sum = max(1e-6, w_sem + w_conn + w_sparse)

        base_score = (w_sem * cal_sem + w_conn * cal_conn + w_sparse * cal_sparse) / weight_sum
        # 融入平滑时间新鲜度微调，使同等证据强度下最新修订的记忆排在前列
        freshness = index.paragraph_freshness if scope_rows is None else index.paragraph_freshness[scope_rows]
        base_score *= 0.94 + 0.06 * freshness

        # 整窗触发门控：先在无话题先验抬升前检验基础证据峰值，防止话题先验把纯闲聊噪声救活为假阳性
        trigger_gate = float(self.config.query_trigger_threshold)
        if float(np.max(base_score)) < trigger_gate:
            return []

        final_scores = base_score
        if topic_enabled:
            mod_gamma = float(self.config.topic_modulation_strength) * float(topic_activation_confidence)
            boost = float(self.config.topic_prior_boost_weight) * float(topic_activation_confidence)
            # 门控按行独立，复用基础分数组，限制同时存在的先验和证据临时数组。
            for start in range(0, len(final_scores), 65536):
                rows = slice(start, start + 65536)
                topics = para_topic_scores[rows]
                evidence = (cal_conn[rows] > 0.05) | (cal_sem[rows] > 0.14) | (cal_sparse[rows] > 0.18)
                final_scores[rows] *= (1.0 - mod_gamma) + mod_gamma * topics
                final_scores[rows] += boost * topics * evidence.astype(np.float32)

        winners = _rank_paragraph_scores(final_scores, scope_rows, num_paragraphs, min_rel_gate, top_k)
        if not winners:
            return []

        # 仅回表查询最终 Top-K 段落的正文与元数据
        winner_p_indices = winners if scope_rows is None else [int(scope_rows[i]) for i in winners]
        winner_hashes = [index._paragraph_hashes[i] for i in winner_p_indices]
        fetched_meta_map = self._fetch_top_paragraphs_metadata(winner_hashes)

        topic_routing_meta = [
            {
                "topic_id": t_id,
                "weight": round(float(active_topic_weights[t_id]), 4),
                "top_entities": list(index.topic_summaries[t_id].top_entities[:4])
                if t_id < len(index.topic_summaries)
                else [],
            }
            for t_id in active_topic_ids
        ]

        results: List[RetrievalResult] = []
        for p_idx, score_idx in zip(winner_p_indices, winners, strict=True):
            p_hash = index._paragraph_hashes[p_idx]
            content, base_meta = fetched_meta_map.get(p_hash, ("", {}))
            score_val = float(final_scores[score_idx])

            # 仅输出真正达到有效激活阈值的精准支撑关系，拒绝无差别打包灌水
            evidence_items: List[Dict[str, Any]] = []
            for r_idx, grounding_w in index.iter_paragraph_relations(p_idx):
                rel_score = float(relation_reach_scores[r_idx]) * grounding_w
                if rel_score >= 0.22:
                    evidence_items.append(
                        {
                            "type": "relation",
                            "hash": index.relation_hashes[r_idx],
                            "score": round(rel_score, 6),
                        }
                    )
            evidence_items.sort(key=lambda item: float(item["score"]), reverse=True)

            meta = dict(base_meta)
            meta["evidence_items"] = evidence_items[:4]
            meta["topic_routing"] = topic_routing_meta
            meta["score_breakdown"] = {
                "final": round(score_val, 6),
                "semantic": round(float(cal_sem[score_idx]), 6),
                "semantic_raw": round(float(raw_sem_scores[score_idx]), 6),
                "graph_evidence": round(float(cal_conn[score_idx]), 6),
                "graph_connectivity_raw": round(float(raw_conn_scores[score_idx]), 6),
                "sparse": round(float(cal_sparse[score_idx]), 6),
                "topic_importance": round(float(para_topic_scores[score_idx]), 6),
                "freshness": round(float(index.paragraph_freshness[p_idx]), 6),
                "topic_activation_confidence": round(float(topic_activation_confidence), 6),
            }

            source_tag = "topic_graph_fusion" if float(cal_conn[score_idx]) > 0.0 else "topic_semantic"
            results.append(
                RetrievalResult(
                    hash_value=p_hash,
                    content=content,
                    score=score_val,
                    result_type="paragraph",
                    source=source_tag,
                    metadata=meta,
                )
            )

        return results


__all__ = [
    "GraphSnapshot",
    "TopicClusterSummary",
    "TopicGraphConfig",
    "TopicGraphRetriever",
    "TopicImportanceIndex",
    "TopicImportanceSolver",
]
