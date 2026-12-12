from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, cast

import asyncio
import copy
import json
import os
import threading
import time
import uuid

import numpy as np

from src.common.async_work import run_sync_work
from src.common.paths import get_instance_root
from src.common.logger import get_logger
from src.config.config import config_manager

from .expression_vector_storage import VectorMatrix, blocks, cleanup_migration_backup, cleanup_retired, generation_files, generation_guard, load_array, normalize, remove_generation, retire_generation, stack_rows, write_arrays

logger = get_logger("expression_vector_index")
PROJECT_ROOT = get_instance_root()

VECTOR_CANDIDATE_HARD_LIMIT = 50
VECTOR_INDEX_VERSION = 2
VECTOR_ITEM_WEIGHT = 0.875
VECTOR_CLUSTER_WEIGHT = 0.125
VECTOR_DIVERSITY_LAMBDA = 0.85
FULL_RECLUSTER_CHANGE_RATIO = 0.05
CLUSTER_STATE_BOOTSTRAPPING = "BOOTSTRAPPING"
CLUSTER_STATE_STABLE = "STABLE"
EMBEDDING_PROFILE_CACHE_SECONDS = 600.0
EMBEDDING_PROFILE_VERSION = 3
EMBEDDING_PROFILE_MIN_COSINE_SIMILARITY = 0.999
EMBEDDING_PROFILE_DRIFT_CONFIRMATIONS = 3
LEGACY_EMBEDDING_PROFILE_MARKER = "__legacy_unmarked__"
HISTORY_BACKFILL_BATCH_SIZE = 200
HISTORY_BACKFILL_MIN_INTERVAL_SECONDS = 10.0
HISTORY_BACKFILL_MAX_INTERVAL_SECONDS = 600.0
HISTORY_BACKFILL_INTERVAL_SPEED_RATIO = 1.0
HISTORY_BACKFILL_EMPTY_SCAN_INTERVAL_SECONDS = 300.0
HISTORY_BACKFILL_FAILURE_RETRY_INTERVAL_SECONDS = 60.0
EMBEDDING_ITEM_FAILURE_RETRY_INTERVAL_SECONDS = 60.0
EMBEDDING_ITEM_FAILURE_ISOLATION_ATTEMPTS = 3
EMBEDDING_ITEM_FAILURE_ISOLATION_INTERVAL_SECONDS = 24 * 60 * 60.0
EMBEDDING_ITEM_FAILURE_ERROR_MAX_LENGTH = 500
EMBEDDING_PROFILE_PROBE_TEXTS = [
    "MaiBot 表达检索 embedding profile probe v1：技术问题排查、报错截图、配置异常",
    "MaiBot 表达检索 embedding profile probe v1：轻松吐槽、接梗、日常群聊",
    "MaiBot 表达检索 embedding profile probe v1：情绪回应、安慰、拒绝、调侃",
]


@dataclass(frozen=True)
class ExpressionEmbeddingProfile:
    """一次 embedding 后端实际行为的稳定标记。"""

    marker: str
    model_name: str
    model_identifier: str
    api_provider: str
    dimension: int
    revision: int
    probe_embeddings: Tuple[Tuple[float, ...], ...]
    embedding_fingerprint: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class IndexedExpression:
    """向量索引中的表达方式记录。"""

    id: int
    situation: str
    style: str
    count: int
    fingerprint: str
    embedding_profile_marker: str
    embedding_model: str
    embedding_dimension: int
    cluster_id: int
    index: int


@dataclass(frozen=True)
class _VectorIndexSnapshot:
    """热读路径使用的不可变归一化矩阵、表达 ID 和聚类标签。"""

    unit_matrix: VectorMatrix
    expression_ids: Tuple[int, ...]
    cluster_ids: Tuple[int, ...]


@dataclass(frozen=True)
class ExpressionVectorIndexSnapshot:
    """一次加载完成的表达方式向量索引。"""

    path: Path
    mtime: float
    embedding_model: str
    expressions: List[IndexedExpression]
    profile_vectors: Dict[str, VectorMatrix]
    profile_cluster_centers: Dict[str, VectorMatrix]
    hot_views: Dict[str, _VectorIndexSnapshot] = field(default_factory=dict)


@dataclass(frozen=True)
class ExpressionVectorIndexUpsertItem:
    """需要写入表达向量索引的一条表达方式。"""

    id: int
    situation: str
    style: str
    count: int
    session_id: str | None
    checked: bool
    modified_by: str


@dataclass(frozen=True)
class ExpressionVectorIndexUpdateResult:
    """一次表达向量索引更新的维护结果。"""

    batch_count: int
    total_count: int
    changed_count: int
    changes_since_recluster: int
    reclustered: bool
    recluster_reason: str
    requested_count: int
    failed_count: int
    isolated_count: int
    failed_expression_ids: Tuple[int, ...]


@dataclass(frozen=True)
class ExpressionHistoryBackfillSelection:
    """一次历史回填扫描结果。

    延迟项会在短冷却后重试；隔离项会在更长冷却后低频重试，
    两者都不阻塞其他表达的回填和聚类。
    """

    items: List[ExpressionVectorIndexUpsertItem]
    deferred_count: int
    isolated_count: int


@dataclass
class _MutableExpressionIndexState:
    """持有一次写锁内索引更新所需的可变状态。"""

    existing_payload: bool
    payload: dict[str, Any]
    vectors_path: Path
    raw_expressions: List[dict[str, Any]]
    vector_by_expression_id: Dict[int, np.ndarray]
    previous_profile_cluster_centers: Dict[str, VectorMatrix]
    prior_changes_since_recluster: int
    prior_changed_expression_ids: set[int]


def _dump_compact_json(payload: Dict[str, Any]) -> str:
    """紧凑编码索引 JSON，避免 pretty-print 放大落盘体积。"""

    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def normalize_text(value: Any) -> str:
    """压缩空白并去除首尾空白。"""

    return " ".join(str(value or "").split()).strip()


def expression_fingerprint(expression_id: int, situation: str, style: str) -> str:
    """生成用于判断索引是否仍匹配当前表达内容的指纹。"""

    raw_text = f"{int(expression_id)}\n{normalize_text(situation)}\n{normalize_text(style)}"
    return sha256(raw_text.encode("utf-8")).hexdigest()


def expression_embedding_text(situation: str, style: str) -> str:
    """构建表达方式候选的 embedding 文本。"""

    return f"情景：{normalize_text(situation)}\n风格：{normalize_text(style)}"


def _build_embedding_profile_marker(
    *,
    model_name: str,
    model_identifier: str,
    api_provider: str,
    dimension: int,
    revision: int,
    embedding_fingerprint: Dict[str, Any] | None = None,
    version: int = EMBEDDING_PROFILE_VERSION,
) -> str:
    """使用稳定后端身份和向量空间修订号生成 profile marker。"""

    payload = {
        "version": version,
        "model_name": model_name,
        "model_identifier": model_identifier,
        "api_provider": api_provider,
        "dimension": int(dimension),
        "revision": int(revision),
    }
    if version >= 3:
        payload["embedding_fingerprint"] = embedding_fingerprint or {}
    return sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def _build_embedding_profile(
    *,
    model_name: str,
    model_identifier: str,
    api_provider: str,
    probe_embeddings: Sequence[Sequence[float]],
    revision: int,
    embedding_fingerprint: Dict[str, Any] | None = None,
) -> ExpressionEmbeddingProfile:
    """根据稳定身份、探针基准和修订号构建 embedding profile。"""

    normalized_probes = tuple(tuple(float(value) for value in embedding) for embedding in probe_embeddings)
    dimensions = {len(embedding) for embedding in normalized_probes}
    if len(dimensions) != 1:
        raise ValueError(f"embedding profile 探针维度不一致: {sorted(dimensions)}")
    dimension = next(iter(dimensions))
    if dimension <= 0:
        raise ValueError("embedding profile 探针返回空向量")
    if revision <= 0:
        raise ValueError(f"embedding profile 修订号无效: {revision}")

    marker = _build_embedding_profile_marker(
        model_name=model_name,
        model_identifier=model_identifier,
        api_provider=api_provider,
        dimension=dimension,
        revision=revision,
        embedding_fingerprint=embedding_fingerprint,
    )
    return ExpressionEmbeddingProfile(
        marker=marker,
        model_name=model_name,
        model_identifier=model_identifier,
        api_provider=api_provider,
        dimension=dimension,
        revision=revision,
        probe_embeddings=normalized_probes,
        embedding_fingerprint=dict(embedding_fingerprint) if embedding_fingerprint is not None else {},
    )


def build_embedding_profile_from_probe_results(
    results: Sequence[Any], *, embedding_fingerprint: Dict[str, Any] | None = None,
) -> ExpressionEmbeddingProfile:
    """根据固定探针 embedding 结果生成当前 embedding profile。"""

    if len(results) != len(EMBEDDING_PROFILE_PROBE_TEXTS):
        raise ValueError(
            f"embedding profile 探针数量异常: results={len(results)}, probes={len(EMBEDDING_PROFILE_PROBE_TEXTS)}"
        )

    model_names = {normalize_text(result.model_name) for result in results}
    if len(model_names) != 1 or not all(model_names):
        raise ValueError(f"embedding profile 探针命中模型不一致: {sorted(model_names)}")
    model_name = next(iter(model_names))

    model_identifiers = {normalize_text(result.model_identifier) for result in results}
    if len(model_identifiers) != 1 or not all(model_identifiers):
        raise ValueError(f"embedding profile 探针命中模型标识不一致: {sorted(model_identifiers)}")
    model_identifier = next(iter(model_identifiers))

    api_providers = {normalize_text(result.api_provider) for result in results}
    if len(api_providers) != 1 or not all(api_providers):
        raise ValueError(f"embedding profile 探针命中 Provider 不一致: {sorted(api_providers)}")
    api_provider = next(iter(api_providers))

    return _build_embedding_profile(
        model_name=model_name,
        model_identifier=model_identifier,
        api_provider=api_provider,
        probe_embeddings=[result.embedding for result in results],
        revision=1,
        embedding_fingerprint=embedding_fingerprint,
    )


def _embedding_profile_identity(profile: ExpressionEmbeddingProfile) -> Tuple[str, str, str, int, str]:
    """返回用于明确区分 embedding 后端的稳定身份。"""

    return (
        profile.model_name,
        profile.model_identifier,
        profile.api_provider,
        profile.dimension,
        str(profile.embedding_fingerprint.get("hash", "")),
    )


def _embedding_profile_probe_similarities(
    baseline: ExpressionEmbeddingProfile,
    candidate: ExpressionEmbeddingProfile,
) -> List[float]:
    """计算两次 profile 标定中对应探针的余弦相似度。"""

    if len(baseline.probe_embeddings) != len(candidate.probe_embeddings):
        raise ValueError(
            "embedding profile 探针数量不一致: "
            f"baseline={len(baseline.probe_embeddings)}, candidate={len(candidate.probe_embeddings)}"
        )
    if baseline.dimension != candidate.dimension:
        raise ValueError(
            f"embedding profile 探针维度不一致: baseline={baseline.dimension}, candidate={candidate.dimension}"
        )

    similarities: List[float] = []
    for baseline_embedding, candidate_embedding in zip(
        baseline.probe_embeddings,
        candidate.probe_embeddings,
        strict=True,
    ):
        baseline_vector = np.asarray(baseline_embedding, dtype=np.float64)
        candidate_vector = np.asarray(candidate_embedding, dtype=np.float64)
        baseline_norm = float(np.linalg.norm(baseline_vector))
        candidate_norm = float(np.linalg.norm(candidate_vector))
        if baseline_norm <= 0 or candidate_norm <= 0:
            raise ValueError("embedding profile 探针包含零向量，无法判断向量空间兼容性")
        similarity = float(np.dot(baseline_vector, candidate_vector) / (baseline_norm * candidate_norm))
        similarities.append(max(-1.0, min(1.0, similarity)))
    return similarities


def _embedding_profiles_are_compatible(
    baseline: ExpressionEmbeddingProfile,
    candidate: ExpressionEmbeddingProfile,
) -> bool:
    """判断候选 profile 是否仍与基准向量空间兼容。"""

    if _embedding_profile_identity(baseline) != _embedding_profile_identity(candidate):
        return False
    similarities = _embedding_profile_probe_similarities(baseline, candidate)
    return all(similarity >= EMBEDDING_PROFILE_MIN_COSINE_SIMILARITY for similarity in similarities)


def _serialize_embedding_profile(profile: ExpressionEmbeddingProfile) -> dict[str, Any]:
    """把当前 profile 及其探针基准写入索引元数据。"""

    return {
        "version": EMBEDDING_PROFILE_VERSION,
        "marker": profile.marker,
        "model_name": profile.model_name,
        "model_identifier": profile.model_identifier,
        "api_provider": profile.api_provider,
        "dimension": profile.dimension,
        "revision": profile.revision,
        "probe_texts": list(EMBEDDING_PROFILE_PROBE_TEXTS),
        "probe_embeddings": [list(embedding) for embedding in profile.probe_embeddings],
        "embedding_fingerprint": profile.embedding_fingerprint,
    }


def _deserialize_embedding_profile(raw_profile: dict[str, Any]) -> ExpressionEmbeddingProfile:
    """从索引元数据恢复并校验持久化的 profile 基准。"""

    version = int(raw_profile.get("version") or 0)
    if version not in {2, EMBEDDING_PROFILE_VERSION}:
        raise ValueError(f"embedding profile 元数据版本不匹配: {version}")
    probe_texts = raw_profile.get("probe_texts")
    if probe_texts != EMBEDDING_PROFILE_PROBE_TEXTS:
        raise ValueError("embedding profile 探针文本与当前版本不一致")
    raw_probe_embeddings = raw_profile.get("probe_embeddings")
    if not isinstance(raw_probe_embeddings, list) or len(raw_probe_embeddings) != len(EMBEDDING_PROFILE_PROBE_TEXTS):
        raise ValueError("embedding profile 持久化探针数量异常")

    profile = _build_embedding_profile(
        model_name=normalize_text(raw_profile.get("model_name")),
        model_identifier=normalize_text(raw_profile.get("model_identifier")),
        api_provider=normalize_text(raw_profile.get("api_provider")),
        probe_embeddings=raw_probe_embeddings,
        revision=int(raw_profile.get("revision") or 0),
        embedding_fingerprint=raw_profile.get("embedding_fingerprint") if version >= 3 else None,
    )
    if not all((profile.model_name, profile.model_identifier, profile.api_provider)):
        raise ValueError("embedding profile 持久化后端身份为空")
    stored_dimension = int(raw_profile.get("dimension") or 0)
    if stored_dimension != profile.dimension:
        raise ValueError(
            f"embedding profile 持久化维度不一致: stored={stored_dimension}, actual={profile.dimension}"
        )
    stored_marker = normalize_text(raw_profile.get("marker"))
    expected_marker = _build_embedding_profile_marker(
        model_name=profile.model_name, model_identifier=profile.model_identifier,
        api_provider=profile.api_provider, dimension=profile.dimension, revision=profile.revision,
        embedding_fingerprint=profile.embedding_fingerprint, version=version,
    )
    if stored_marker != expected_marker:
        raise ValueError(
            f"embedding profile 持久化 marker 不一致: stored={stored_marker[:12]}, actual={expected_marker[:12]}"
        )
    if version == 2:
        # 保留旧索引的分组标记；首次新标定会识别出缺失的模型身份并进行补建。
        return ExpressionEmbeddingProfile(
            marker=stored_marker, model_name=profile.model_name, model_identifier=profile.model_identifier,
            api_provider=profile.api_provider, dimension=profile.dimension, revision=profile.revision,
            probe_embeddings=profile.probe_embeddings,
        )
    return profile


def resolve_project_path(raw_path: str) -> Path:
    """解析项目内路径。"""

    path = Path(normalize_text(raw_path)).expanduser()
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return path.resolve()


def l2_normalize(matrix: np.ndarray) -> np.ndarray:
    """按行执行 L2 归一化。"""

    return normalize(matrix)


def _as_ndarray(matrix: VectorMatrix) -> np.ndarray:
    if isinstance(matrix, np.ndarray):
        return matrix
    return np.asarray(matrix)


def _load_npz_array(npz_path: Path, key: str) -> VectorMatrix:
    """兼容历史 NPZ，或加载已归一化的只读 NPY 映射。"""
    return load_array(npz_path, key)


def _resolve_vectors_path(index_path: Path, payload: dict[str, Any]) -> Path:
    """解析索引 payload 中记录的向量文件路径。"""

    raw_vectors_path = normalize_text(payload.get("vectors_file"))
    if not raw_vectors_path:
        return index_path.with_suffix(".npz")
    vectors_path = Path(raw_vectors_path)
    if not vectors_path.is_absolute():
        vectors_path = index_path.parent / vectors_path
    return vectors_path.resolve()


def _resolve_embedding_failures_path(index_path: Path) -> Path:
    """返回主索引尚未生成时使用的局部失败记录路径。"""

    return index_path.with_name(f"{index_path.stem}.embedding-failures.json")


def _remove_embedding_failures_file(index_path: Path) -> None:
    """主索引已接管失败记录后，清理独立记录文件。"""

    failures_path = _resolve_embedding_failures_path(index_path)
    try:
        failures_path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning(
            f"表达向量嵌入失败独立记录清理失败，下次会继续合并: "
            f"path={failures_path} error={exc}"
        )


def _atomic_write_text(
    path: Path, content: str, *, publish: Optional[Callable[[Path, Path], bool]] = None,
) -> bool:
    """用同目录唯一临时文件完整落盘后原子替换文本文件。"""

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary_path.open("x", encoding="utf-8", newline="\n") as temporary_file:
            temporary_file.write(content)
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
        if publish is not None:
            return publish(temporary_path, path)
        temporary_path.replace(path)
        return True
    finally:
        temporary_path.unlink(missing_ok=True)


def _read_and_parse_index_payload(index_path: Path) -> dict[str, Any] | None:
    """实际读取并解析索引 JSON，不做任何缓存。"""

    if not index_path.exists():
        return None
    try:
        # JSON 接受 CR 和 LF；大索引无需为换行符转换再分配一份文本。
        with index_path.open(encoding="utf-8", newline="\n") as source:
            payload = json.load(source)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        logger.error(
            "表达向量索引 JSON 已损坏，将忽略该生成文件并从数据库重建: "
            f"path={index_path} size={index_path.stat().st_size} error={exc}"
        )
        return None
    if not isinstance(payload, dict):
        logger.error(
            "表达向量索引 JSON 根节点不是对象，将忽略该生成文件并从数据库重建: "
            f"path={index_path} type={type(payload).__name__}"
        )
        return None
    raw_rows = payload.get("expressions", [])
    if not isinstance(raw_rows, list):
        raise ValueError("表达索引 expressions 不是列表")
    valid_rows = []
    rejected = 0
    seen = set()
    # 每份索引内共享重复的元数据；文本和指纹大多唯一，无需放入共享表。
    shared_strings: Dict[str, str] = {}
    for position, row in enumerate(raw_rows):
        try:
            if not isinstance(row, dict):
                raise ValueError("记录不是对象")
            expression_id = int(row.get("id") or 0)
            if expression_id <= 0 or expression_id in seen:
                raise ValueError("表达 ID 无效或重复")
            for field_name in ("vector_index", "cluster_id", "count", "embedding_dimension"):
                if row.get(field_name) is not None:
                    int(row[field_name])
            if not normalize_text(row.get("situation")) or not normalize_text(row.get("style")):
                raise ValueError("表达情景或风格为空")
            seen.add(expression_id)
            # 旧版以记录位置关联向量；过滤坏记录前固定原位置，防止后续行错配。
            row.setdefault("vector_index", position)
            for key in ("session_id", "modified_by", "embedding_profile_marker", "embedding_model"):
                value = row.get(key)
                if isinstance(value, str):
                    row[key] = shared_strings.setdefault(value, value)
            valid_rows.append(row)
        except (ValueError, TypeError, OverflowError) as exc:
            rejected += 1
            logger.warning("表达索引跳过损坏元数据: path=%s row=%s reason=%s", index_path, position, exc)
    if rejected > max(1, len(raw_rows) // 100) or (raw_rows and not valid_rows):
        raise ValueError(f"表达索引元数据损坏超出恢复上限: rejected={rejected} total={len(raw_rows)}")
    payload["expressions"] = valid_rows
    return payload


# 按「路径 + mtime」缓存解析结果。索引 JSON 有 11MB，解析一次约 110ms；而历史
# 补建扫描、指纹比对等只读流程会反复读取同一份内容，每次重新解析会长时间占用 GIL，
# 进而阻塞两个事件循环。缓存条目在文件变更时自动失效。
_INDEX_PAYLOAD_CACHE_MAX_ENTRIES = 2
_INDEX_PAYLOAD_CACHE_TTL_SECONDS = 30.0
_index_payload_cache: OrderedDict[Path, tuple[float, float, dict[str, Any]]] = OrderedDict()
_index_payload_cache_lock = threading.Lock()


def _prune_index_payload_cache_locked(now: float) -> None:
    """清理过期的表达式索引载荷缓存并保持 LRU 容量上限。"""

    expired_paths = [
        path
        for path, (_, cached_at, _) in _index_payload_cache.items()
        if now - cached_at >= _INDEX_PAYLOAD_CACHE_TTL_SECONDS
    ]
    for path in expired_paths:
        _index_payload_cache.pop(path, None)
    while len(_index_payload_cache) > _INDEX_PAYLOAD_CACHE_MAX_ENTRIES:
        _index_payload_cache.popitem(last=False)


def clear_index_payload_cache(index_path: Optional[Path] = None) -> None:
    """清空指定路径或全部表达式索引载荷缓存。"""

    with _index_payload_cache_lock:
        if index_path is None:
            _index_payload_cache.clear()
        else:
            _index_payload_cache.pop(index_path, None)


def _load_index_payload(index_path: Path) -> dict[str, Any] | None:
    """读取生成索引（带 mtime、TTL 与 LRU 缓存）；损坏内容会被明确记录，并交由数据库重建。

    返回的对象由缓存持有，调用方不得原地修改；需要改写的场景请使用
    ``_load_mutable_index_payload``。
    """

    try:
        mtime = index_path.stat().st_mtime
    except OSError:
        # 文件不存在或无法访问，先清除旧缓存再交给非缓存路径给出明确日志。
        clear_index_payload_cache(index_path)
        return _read_and_parse_index_payload(index_path)

    now = time.monotonic()
    with _index_payload_cache_lock:
        _prune_index_payload_cache_locked(now)
        cached = _index_payload_cache.get(index_path)
        if cached is not None and cached[0] == mtime:
            _index_payload_cache.move_to_end(index_path)
            return cached[2]

    payload = _read_and_parse_index_payload(index_path)
    if payload is None:
        clear_index_payload_cache(index_path)
        return None

    cached_at = time.monotonic()
    with _index_payload_cache_lock:
        _index_payload_cache[index_path] = (mtime, cached_at, payload)
        _index_payload_cache.move_to_end(index_path)
        _prune_index_payload_cache_locked(cached_at)
    return payload


def _load_mutable_index_payload(index_path: Path) -> dict[str, Any] | None:
    """读取一份可安全改写的索引副本，用于会写回文件的流程。

    深拷贝需要约 115ms，因此仅在真正要改写索引的调用点付出这份成本。
    """

    payload = _load_index_payload(index_path)
    if payload is None:
        return None
    # 表达记录只包含标量字段；保留共享不可变字符串，独立复制可变元数据。
    return {key: ([dict(item) for item in value] if key == "expressions" else copy.deepcopy(value))
            for key, value in payload.items()}


# 补建流程会在同一轮里多次判断「哪些表达缺向量」，每次都全表读取 expressions
# 会重复付出约 45ms 的扫描与对象构造成本。这里做短 TTL 快照，让同一轮内的多次
# 判断复用同一份数据；TTL 很短，且补充新表达本就是按周期进行的，不影响时效性。
_EXPRESSION_ROWS_TTL_SECONDS = 5.0
_expression_rows_cache: tuple[float, List[tuple[Any, ...]]] | None = None
_expression_rows_cache_lock = threading.Lock()


def _load_expression_rows_snapshot() -> List[tuple[Any, ...]]:
    """读取 expressions 表的关键列，命中短 TTL 快照时直接复用。"""

    global _expression_rows_cache

    now = time.monotonic()
    with _expression_rows_cache_lock:
        cached = _expression_rows_cache
        if cached is not None and now - cached[0] < _EXPRESSION_ROWS_TTL_SECONDS:
            return cached[1]

    from sqlalchemy import select as select_columns
    from sqlmodel import col

    from src.common.database.database import get_db_session
    from src.common.database.database_model import Expression

    with get_db_session(auto_commit=False) as session:
        rows = session.exec(
            cast(
                Any,
                select_columns(
                    col(Expression.id),
                    col(Expression.situation),
                    col(Expression.style),
                    col(Expression.count),
                    col(Expression.session_id),
                    col(Expression.checked),
                    col(Expression.modified_by),
                ).order_by(col(Expression.id)),
            )
        ).all()

    materialized = [tuple(row) for row in rows]
    with _expression_rows_cache_lock:
        _expression_rows_cache = (now, materialized)
    return materialized


def _invalidate_expression_rows_snapshot() -> None:
    """丢弃行快照，供明确需要立刻读到最新数据的场景使用。"""

    global _expression_rows_cache
    with _expression_rows_cache_lock:
        _expression_rows_cache = None


class ExpressionVectorIndex:
    """表达方式向量索引运行时加载器。"""

    def __init__(self) -> None:
        self._snapshot: ExpressionVectorIndexSnapshot | None = None
        self._update_lock = asyncio.Lock()
        self._profile_lock = asyncio.Lock()
        self._profile_cache: Tuple[
            float, ExpressionEmbeddingProfile, Tuple[Tuple[str, str, str], ...]
        ] | None = None
        self._profile_drift_candidate: ExpressionEmbeddingProfile | None = None
        self._profile_drift_confirmations = 0
        self._history_backfill_task: asyncio.Task[None] | None = None
        self._history_backfill_last_empty_at = 0.0
        self._history_backfill_last_failure_at = 0.0
        self._history_backfill_wakeup = asyncio.Event()
        self._history_backfill_index_path: str | None = None
        self._profile_generation = 0
        self._publication_lock = threading.Lock()
        self._history_backfill_error = ""

    def request_history_backfill(self, *, index_path: str, enabled: bool = True) -> None:
        """配置变化后立即刷新标定，唤醒补建任务并跳过旧配置的扫描冷却。"""
        with self._publication_lock:
            self._profile_generation += 1
        self._profile_cache = None
        self._reset_profile_drift_candidate()
        self._history_backfill_last_empty_at = 0.0
        self._history_backfill_last_failure_at = 0.0
        self._history_backfill_error = ""
        self._history_backfill_index_path = index_path
        self._history_backfill_wakeup.set()
        if enabled:
            self.ensure_history_backfill_task(index_path=index_path, force=True)

    async def stop_history_backfill(self) -> None:
        """等待后台补建任务退出。"""
        task = self._history_backfill_task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def _publish_current_manifest(self, temporary_path: Path, path: Path, generation: int) -> bool:
        """让配置版本递增与清单切换互斥；批量读写始终在锁外完成。"""
        with self._publication_lock:
            if generation != self._profile_generation:
                return False
            temporary_path.replace(path)
            return True

    @staticmethod
    def _space_profiles(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
        """将旧单模型索引与当前分组索引转换为统一的模型库描述。"""
        profiles = payload.get("embedding_profiles")
        if profiles:
            return profiles
        return [{
            "marker": payload.get("embedding_profile_marker") or LEGACY_EMBEDDING_PROFILE_MARKER,
            "embedding_model": payload.get("embedding_model", ""),
            "embedding_dimension": payload.get("embedding_dimension", 0),
            "expression_count": len(payload.get("expressions", [])),
            "cluster_count": len(payload.get("clusters", [])),
            "vectors_key": "vectors", "cluster_centers_key": "cluster_centers",
        }]

    @staticmethod
    def _stored_profile_fingerprint(stored: Dict[str, Any]) -> Dict[str, Any]:
        """恢复旧版模型身份；不完整的清单应报告具体损坏字段。"""
        fingerprint = stored.get("embedding_fingerprint")
        if fingerprint:
            return fingerprint
        required_fields = ("model_name", "model_identifier", "api_provider", "dimension")
        missing_fields = [name for name in required_fields if name not in stored]
        if missing_fields:
            raise ValueError(f"embedding profile 持久化身份字段缺失: {', '.join(missing_fields)}")
        return {
            "model": stored["model_name"], "model_identifier": stored["model_identifier"],
            "provider": stored["api_provider"], "dimension": stored["dimension"],
        }

    @staticmethod
    def _attach_space_metadata(
        profiles: List[Dict[str, Any]], payload: Dict[str, Any], current: ExpressionEmbeddingProfile,
    ) -> None:
        """保留各模型分组的身份与使用时间，不增加额外的模型库副本。"""
        previous = {item["marker"]: item for item in payload.get("embedding_profiles", [])}
        stored = payload.get("embedding_profile", {})
        for item in profiles:
            old = previous.get(item["marker"], {})
            if item["marker"] == current.marker:
                item["embedding_fingerprint"] = current.embedding_fingerprint
                item["last_used_at"] = time.time()
            elif "embedding_fingerprint" in old:
                item["embedding_fingerprint"] = old["embedding_fingerprint"]
                item["last_used_at"] = old.get("last_used_at")
            elif item["marker"] == stored.get("marker"):
                item["embedding_fingerprint"] = ExpressionVectorIndex._stored_profile_fingerprint(stored)

    def _list_vector_spaces(self, index_path: Path, enabled: bool) -> Dict[str, Any]:
        """只读取原子发布的清单，使状态查询无需等待网络请求或重嵌入。"""
        payload = _load_index_payload(index_path)
        task = self._history_backfill_task
        running = task is not None and not task.done()
        cache = self._profile_cache
        current = cache[1] if enabled and cache is not None else None
        active_marker = ""
        if enabled and payload is not None:
            active_marker = normalize_text(payload.get("embedding_profile_marker")) or LEGACY_EMBEDDING_PROFILE_MARKER
        target_marker = current.marker if current is not None else active_marker
        items = []
        for item in self._space_profiles(payload) if payload is not None else []:
            marker = item["marker"]
            state = "saved"
            if marker == target_marker and running:
                state = "syncing"
            elif marker in {active_marker, target_marker}:
                state = "active"
            fingerprint = item.get("embedding_fingerprint") or {
                "model": item.get("embedding_model", ""), "dimension": item.get("embedding_dimension", 0),
            }
            raw_stored = payload.get("embedding_profile", {}) if payload is not None else {}
            stored = raw_stored if isinstance(raw_stored, dict) else {}
            if marker == stored.get("marker"):
                fingerprint = self._stored_profile_fingerprint(stored)
            vector_count = int(item.get("expression_count", 0))
            cluster_count = int(item.get("cluster_count", 0))
            dimension = int(item.get("embedding_dimension", 0))
            items.append({
                "space_id": marker, "embedding_fingerprint": fingerprint,
                "state": state, "can_delete": state == "saved", "vector_count": vector_count,
                "counts": {"expression": vector_count},
                "size_bytes": (vector_count + cluster_count) * dimension * np.dtype(np.float32).itemsize,
                "last_used_at": item.get("last_used_at"),
            })
        if current is not None and not any(item["space_id"] == current.marker for item in items):
            items.insert(0, {
                "space_id": current.marker, "embedding_fingerprint": current.embedding_fingerprint,
                "state": "syncing", "can_delete": False, "vector_count": 0,
                "counts": {"expression": 0}, "size_bytes": 0, "last_used_at": None,
            })
        if running:
            state = "syncing"
        elif self._history_backfill_error:
            state = "failed"
        else:
            state = "ready" if payload is not None else "empty"
        return {
            "success": True, "items": items, "state": state,
            "last_error": self._history_backfill_error, "target_space_id": target_marker,
        }

    async def list_vector_spaces(self, *, index_path: str, enabled: bool = True) -> Dict[str, Any]:
        return await asyncio.to_thread(self._list_vector_spaces, resolve_project_path(index_path), enabled)

    def _delete_vector_space(self, index_path: Path, space_id: str, enabled: bool) -> Dict[str, Any]:
        """删除一个未使用的模型分组，数据库中的表达原文保持完整。"""
        payload = _load_mutable_index_payload(index_path)
        if payload is None:
            return {"success": False, "error": "vector_space_not_found"}
        cache = self._profile_cache
        current = cache[1] if enabled and cache is not None else None
        active_marker = ""
        if enabled:
            active_marker = normalize_text(payload.get("embedding_profile_marker")) or LEGACY_EMBEDDING_PROFILE_MARKER
        if space_id == active_marker or (current is not None and space_id == current.marker):
            return {"success": False, "error": "vector_space_in_use"}
        profiles = self._space_profiles(payload)
        if not any(item["marker"] == space_id for item in profiles):
            return {"success": False, "error": "vector_space_not_found"}
        remaining = [item for item in profiles if item["marker"] != space_id]
        vectors_path = _resolve_vectors_path(index_path, payload)
        if not remaining:
            if vectors_path.parent == index_path.parent and (
                vectors_path.name == f"{index_path.stem}.npz"
                or vectors_path.name.startswith(f"{index_path.stem}.vectors-")
            ):
                vectors_path.unlink(missing_ok=True)
            with generation_guard():
                index_path.unlink()
                retire_generation(vectors_path)
        else:
            # 保留其余模型分组的数组和索引位置，只移除目标分组。
            vectors = {item["marker"]: _load_npz_array(vectors_path, item["vectors_key"]) for item in remaining}
            centers = {item["marker"]: _load_npz_array(vectors_path, item["cluster_centers_key"]) for item in remaining}
            payload["expressions"] = [
                item for item in payload.get("expressions", [])
                if (item.get("embedding_profile_marker") or payload.get("embedding_profile_marker")
                    or LEGACY_EMBEDDING_PROFILE_MARKER) != space_id
            ]
            payload["embedding_profiles"] = remaining
            payload["sample_count"] = len(payload["expressions"])
            payload["clusters"] = self._build_cluster_summaries(payload["expressions"])
            payload["updated_at"] = datetime.now().isoformat(timespec="seconds")
            if payload.get("embedding_profile_marker") == space_id:
                # 非向量模式允许清除最后使用的分组；其余分组不继承已删除模型的标定。
                payload.pop("embedding_profile", None)
                payload.pop("cluster_maintenance", None)
                payload["embedding_profile_marker"] = remaining[0]["marker"]
                payload["embedding_model"] = remaining[0].get("embedding_model", "")
                payload["embedding_dimension"] = remaining[0].get("embedding_dimension", 0)
            self._write_index_files(
                index_path=index_path, vectors_path=vectors_path, payload=payload,
                profile_vectors=vectors, profile_cluster_centers=centers,
            )
        self._publish_read_snapshot(index_path)
        self._history_backfill_last_empty_at = 0.0
        return {"success": True, "deleted": space_id}

    async def delete_vector_space(
        self, *, index_path: str, space_id: str, enabled: bool = True,
    ) -> Dict[str, Any]:
        async with self._update_lock:
            worker = asyncio.create_task(asyncio.to_thread(
                self._delete_vector_space, resolve_project_path(index_path), space_id, enabled,
            ))
            try:
                return await asyncio.shield(worker)
            except asyncio.CancelledError:
                # 请求取消后，已开始的文件发布仍须完成，再释放索引写锁。
                await worker
                raise

    @staticmethod
    def _load_persisted_embedding_profile(index_path: Path) -> ExpressionEmbeddingProfile | None:
        """从现有索引读取当前向量空间的持久化探针基准。"""

        payload = _load_index_payload(index_path)
        if payload is None:
            return None
        raw_profile = payload.get("embedding_profile")
        if raw_profile is None:
            return None
        if not isinstance(raw_profile, dict):
            raise ValueError("表达向量索引中的 embedding_profile 元数据格式错误")
        return _deserialize_embedding_profile(raw_profile)

    def _reset_profile_drift_candidate(self) -> None:
        """清理尚未达到确认次数的向量空间漂移候选。"""

        self._profile_drift_candidate = None
        self._profile_drift_confirmations = 0

    @staticmethod
    def _configured_embedding_identity() -> Tuple[Tuple[str, str, str], ...]:
        """读取当前 embedding 任务实际配置，用于在热重载后立刻淘汰旧 profile。"""

        model_config = config_manager.get_model_config()
        models_by_name = {model.name: model for model in model_config.models}
        identity: List[Tuple[str, str, str]] = []
        for model_name in model_config.model_task_config.embedding.model_list:
            model = models_by_name[model_name]
            identity.append((model.name, model.model_identifier, model.api_provider))
        return tuple(identity)

    def _resolve_embedding_profile_candidate(
        self,
        *,
        persisted_profile: ExpressionEmbeddingProfile | None,
        candidate_profile: ExpressionEmbeddingProfile,
    ) -> ExpressionEmbeddingProfile:
        """根据持久化基准和连续确认结果解析本次实际使用的 profile。"""

        if persisted_profile is None:
            self._reset_profile_drift_candidate()
            return candidate_profile

        if _embedding_profile_identity(persisted_profile) != _embedding_profile_identity(candidate_profile):
            self._reset_profile_drift_candidate()
            return candidate_profile

        similarities = _embedding_profile_probe_similarities(persisted_profile, candidate_profile)
        min_similarity = min(similarities)
        if min_similarity >= EMBEDDING_PROFILE_MIN_COSINE_SIMILARITY:
            self._reset_profile_drift_candidate()
            return persisted_profile

        if self._profile_drift_candidate is not None and _embedding_profiles_are_compatible(
            self._profile_drift_candidate,
            candidate_profile,
        ):
            self._profile_drift_confirmations += 1
        else:
            self._profile_drift_candidate = candidate_profile
            self._profile_drift_confirmations = 1

        if self._profile_drift_confirmations < EMBEDDING_PROFILE_DRIFT_CONFIRMATIONS:
            logger.warning(
                "检测到 embedding 向量空间疑似漂移，等待连续确认: "
                f"min_cosine={min_similarity:.8f} "
                f"confirmations={self._profile_drift_confirmations}/{EMBEDDING_PROFILE_DRIFT_CONFIRMATIONS}"
            )
            return persisted_profile

        next_profile = _build_embedding_profile(
            model_name=candidate_profile.model_name,
            model_identifier=candidate_profile.model_identifier,
            api_provider=candidate_profile.api_provider,
            probe_embeddings=candidate_profile.probe_embeddings,
            revision=persisted_profile.revision + 1,
            embedding_fingerprint=candidate_profile.embedding_fingerprint,
        )
        logger.warning(
            "embedding 向量空间漂移已连续确认，切换 profile: "
            f"old_marker={persisted_profile.marker[:12]} new_marker={next_profile.marker[:12]} "
            f"min_cosine={min_similarity:.8f} revision={next_profile.revision}"
        )
        self._reset_profile_drift_candidate()
        return next_profile

    async def get_current_embedding_profile(
        self,
        *,
        index_path: str,
        session_id: str = "",
    ) -> ExpressionEmbeddingProfile:
        """用固定探针解析当前 embedding 后端 profile，并做短时缓存。"""

        now = time.monotonic()
        configured_identity = self._configured_embedding_identity()
        if self._profile_cache is not None:
            cached_at, cached_profile, cached_identity = self._profile_cache
            if cached_identity == configured_identity and now - cached_at <= EMBEDDING_PROFILE_CACHE_SECONDS:
                return cached_profile

        async with self._profile_lock:
            while True:
                now = time.monotonic()
                configured_identity = self._configured_embedding_identity()
                if self._profile_cache is not None:
                    cached_at, cached_profile, cached_identity = self._profile_cache
                    if cached_identity == configured_identity and now - cached_at <= EMBEDDING_PROFILE_CACHE_SECONDS:
                        return cached_profile

                generation = self._profile_generation
                from src.services.embedding_service import EmbeddingServiceClient, resolve_embedding_model_fingerprint

                embedding_client = EmbeddingServiceClient(
                    task_name="embedding",
                    request_type="expression.selection.profile_probe",
                    session_id=session_id,
                )
                probe_results = await embedding_client.embed_texts(
                    list(EMBEDDING_PROFILE_PROBE_TEXTS),
                    max_concurrent=1,
                    session_id=session_id,
                )
                if generation != self._profile_generation:
                    continue
                candidate_profile = build_embedding_profile_from_probe_results(probe_results)
                fingerprint = resolve_embedding_model_fingerprint(
                    model_name=candidate_profile.model_name, model_identifier=candidate_profile.model_identifier,
                    api_provider=candidate_profile.api_provider, dimension=candidate_profile.dimension,
                )
                candidate_profile = build_embedding_profile_from_probe_results(
                    probe_results, embedding_fingerprint=fingerprint,
                )
                persisted_profile = await asyncio.to_thread(
                    self._load_persisted_embedding_profile, resolve_project_path(index_path)
                )
                if generation != self._profile_generation:
                    continue
                profile = self._resolve_embedding_profile_candidate(
                    persisted_profile=persisted_profile,
                    candidate_profile=candidate_profile,
                )
                self._profile_cache = (time.monotonic(), profile, configured_identity)
                logger.debug(
                    f"表达向量 embedding profile 已标定: marker={profile.marker[:12]} "
                    f"model={profile.model_name} identifier={profile.model_identifier} "
                    f"provider={profile.api_provider} dimension={profile.dimension} revision={profile.revision}"
                )
                return profile

    @staticmethod
    def _validate_embedding_result_profile(
        result: Any,
        profile: ExpressionEmbeddingProfile,
        *,
        usage: str,
    ) -> None:
        result_model_name = normalize_text(result.model_name)
        result_model_identifier = normalize_text(result.model_identifier)
        result_api_provider = normalize_text(result.api_provider)
        result_dimension = len(result.embedding)
        if (
            result_model_name != profile.model_name
            or result_model_identifier != profile.model_identifier
            or result_api_provider != profile.api_provider
            or result_dimension != profile.dimension
        ):
            raise ValueError(
                f"{usage} embedding profile 与当前标定不一致: "
                f"result_model={result_model_name!r}, profile_model={profile.model_name!r}, "
                f"result_identifier={result_model_identifier!r}, "
                f"profile_identifier={profile.model_identifier!r}, "
                f"result_provider={result_api_provider!r}, profile_provider={profile.api_provider!r}, "
                f"result_dimension={result_dimension}, profile_dimension={profile.dimension}"
            )

    def _load_snapshot(self, index_path: Path) -> ExpressionVectorIndexSnapshot | None:
        """按 mtime 缓存并加载索引文件。"""

        cleanup_migration_backup(index_path)

        if not index_path.exists():
            logger.warning(f"表达向量索引不存在，跳过向量召回: {index_path}")
            return None

        mtime = index_path.stat().st_mtime
        if self._snapshot is not None and self._snapshot.path == index_path and self._snapshot.mtime == mtime:
            return self._snapshot

        payload = _load_index_payload(index_path)
        if payload is None:
            return None
        payload_version = int(payload.get("version") or 0)
        if payload_version < 1 or payload_version > VECTOR_INDEX_VERSION:
            raise ValueError(f"表达向量索引版本不匹配: {payload.get('version')!r}")

        vectors_path = _resolve_vectors_path(index_path, payload)

        profile_vectors: Dict[str, VectorMatrix] = {}
        profile_cluster_centers: Dict[str, VectorMatrix] = {}
        raw_profiles = payload.get("embedding_profiles")
        if isinstance(raw_profiles, list) and raw_profiles:
            for raw_profile in raw_profiles:
                if not isinstance(raw_profile, dict):
                    continue
                marker = normalize_text(raw_profile.get("marker"))
                vectors_key = normalize_text(raw_profile.get("vectors_key"))
                cluster_centers_key = normalize_text(raw_profile.get("cluster_centers_key"))
                if not marker or not vectors_key or not cluster_centers_key:
                    continue
                vectors = _load_npz_array(vectors_path, vectors_key)
                cluster_centers = _load_npz_array(vectors_path, cluster_centers_key)
                if cluster_centers.ndim != 2 or vectors.ndim != 2 or cluster_centers.shape[1] != vectors.shape[1]:
                    raise ValueError(
                        f"表达向量索引 profile 维度异常: marker={marker[:12]} "
                        f"vectors={vectors.shape}, cluster_centers={cluster_centers.shape}"
                    )
                profile_vectors[marker] = vectors
                profile_cluster_centers[marker] = cluster_centers
        else:
            legacy_marker = normalize_text(payload.get("embedding_profile_marker")) or LEGACY_EMBEDDING_PROFILE_MARKER
            profile_vectors[legacy_marker] = _load_npz_array(vectors_path, "vectors")
            profile_cluster_centers[legacy_marker] = _load_npz_array(vectors_path, "cluster_centers")

        expressions: List[IndexedExpression] = []
        invalid_vector_rows = 0
        for index, raw_expression in enumerate(payload.get("expressions") or []):
            if not isinstance(raw_expression, dict):
                continue
            expression_id = int(raw_expression.get("id") or 0)
            situation = normalize_text(raw_expression.get("situation"))
            style = normalize_text(raw_expression.get("style"))
            if expression_id <= 0 or not situation or not style:
                continue
            cluster_id = int(raw_expression.get("cluster_id") or 0)
            profile_marker = (
                normalize_text(raw_expression.get("embedding_profile_marker") or payload.get("embedding_profile_marker"))
                or LEGACY_EMBEDDING_PROFILE_MARKER
            )
            profile_vectors_for_marker = profile_vectors.get(profile_marker)
            if "vector_index" in raw_expression:
                vector_index = int(raw_expression["vector_index"])
            else:
                vector_index = index
            if profile_vectors_for_marker is None:
                continue
            if vector_index < 0 or vector_index >= profile_vectors_for_marker.shape[0]:
                invalid_vector_rows += 1
                logger.warning("跳过表达索引越界引用: id=%s row=%s", expression_id, vector_index)
                if invalid_vector_rows > max(1, len(payload.get("expressions", [])) // 100):
                    raise ValueError("表达索引越界引用超过恢复上限")
                continue
            if not np.isfinite(profile_vectors_for_marker[vector_index]).all():
                logger.warning("跳过表达索引坏向量: id=%s profile=%s row=%s", expression_id, profile_marker, vector_index)
                continue
            centers = profile_cluster_centers[profile_marker]
            if cluster_id < 0 or cluster_id >= centers.shape[0]:
                if not len(centers):
                    raise ValueError("表达索引没有可用聚类中心")
                logger.warning("表达旧索引簇标签越界，重新分配: id=%s cluster=%s", expression_id, cluster_id)
                cluster_id = int(np.argmax(centers @ profile_vectors_for_marker[vector_index]))
            expressions.append(
                IndexedExpression(
                    id=expression_id,
                    situation=situation,
                    style=style,
                    count=int(raw_expression.get("count") or 0),
                    fingerprint=normalize_text(raw_expression.get("fingerprint")),
                    embedding_profile_marker=profile_marker,
                    embedding_model=normalize_text(raw_expression.get("embedding_model") or payload.get("embedding_model")),
                    embedding_dimension=int(
                        raw_expression.get("embedding_dimension")
                        or profile_vectors_for_marker.shape[1]
                    ),
                    cluster_id=cluster_id,
                    index=vector_index,
                )
            )

        hot_views: Dict[str, _VectorIndexSnapshot] = {}
        for marker, matrix in profile_vectors.items():
            expression_ids = [0] * int(matrix.shape[0])
            cluster_ids = [0] * int(matrix.shape[0])
            for indexed_expression in expressions:
                if indexed_expression.embedding_profile_marker != marker:
                    continue
                vector_index = indexed_expression.index
                if vector_index < 0 or vector_index >= matrix.shape[0]:
                    continue
                expression_ids[vector_index] = indexed_expression.id
                cluster_ids[vector_index] = indexed_expression.cluster_id
            hot_views[marker] = _VectorIndexSnapshot(
                unit_matrix=matrix,
                expression_ids=tuple(expression_ids),
                cluster_ids=tuple(cluster_ids),
            )
        self._snapshot = ExpressionVectorIndexSnapshot(
            path=index_path,
            mtime=mtime,
            embedding_model=normalize_text(payload.get("embedding_model")),
            expressions=expressions,
            profile_vectors=profile_vectors,
            profile_cluster_centers=profile_cluster_centers,
            hot_views=hot_views,
        )
        profile_summary = ", ".join(
            f"{marker[:12] or 'legacy'}:{vectors.shape[0]}x{vectors.shape[1]}"
            for marker, vectors in profile_vectors.items()
        )
        logger.info(
            f"表达向量索引已加载: path={index_path} count={len(expressions)} "
            f"profiles=[{profile_summary}]"
        )
        return self._snapshot

    def _snapshot_for_read(self, index_path: Path) -> ExpressionVectorIndexSnapshot | None:
        """命中未过期的不可变快照时直接返回，不获取更新锁。"""

        snapshot = self._snapshot
        if snapshot is None or snapshot.path != index_path:
            return None
        try:
            mtime = index_path.stat().st_mtime
        except OSError:
            return snapshot
        if snapshot.mtime != mtime:
            return None
        return snapshot

    def _publish_read_snapshot(self, index_path: Path) -> None:
        """索引落盘后一次性换成新快照；文件已删除时清空，避免读到旧矩阵。"""

        if not index_path.exists():
            self._snapshot = None
            return
        self._load_snapshot(index_path)

    @staticmethod
    def _filter_indexed_expressions(
        snapshot: ExpressionVectorIndexSnapshot,
        scoped_candidates: Sequence[dict[str, Any]],
        profile: ExpressionEmbeddingProfile,
    ) -> List[IndexedExpression]:
        """只保留当前聊天流可用且内容未变化的索引候选。"""

        scoped_by_id: Dict[int, dict[str, Any]] = {
            int(candidate["id"]): candidate
            for candidate in scoped_candidates
            if isinstance(candidate.get("id"), int)
        }
        filtered: List[IndexedExpression] = []
        for indexed_expression in snapshot.expressions:
            if indexed_expression.embedding_profile_marker != profile.marker:
                continue
            if indexed_expression.embedding_dimension != profile.dimension:
                continue
            scoped_candidate = scoped_by_id.get(indexed_expression.id)
            if scoped_candidate is None:
                continue
            situation = normalize_text(scoped_candidate.get("situation"))
            style = normalize_text(scoped_candidate.get("style"))
            fingerprint = expression_fingerprint(indexed_expression.id, situation, style)
            if indexed_expression.fingerprint and indexed_expression.fingerprint != fingerprint:
                continue
            filtered.append(
                IndexedExpression(
                    id=indexed_expression.id,
                    situation=situation,
                    style=style,
                    count=int(scoped_candidate.get("count") or indexed_expression.count or 0),
                    fingerprint=fingerprint,
                    embedding_profile_marker=indexed_expression.embedding_profile_marker,
                    embedding_model=indexed_expression.embedding_model,
                    embedding_dimension=indexed_expression.embedding_dimension,
                    cluster_id=indexed_expression.cluster_id,
                    index=indexed_expression.index,
                )
            )
        return filtered

    @staticmethod
    def _select_by_mmr(
        scored_candidates: List[dict[str, Any]],
        vectors: VectorMatrix,
        *,
        limit: int,
    ) -> List[dict[str, Any]]:
        """用增量向量化 MMR 避免候选池过度集中在同一类表达。"""

        if VECTOR_DIVERSITY_LAMBDA >= 0.999:
            return sorted(scored_candidates, key=lambda item: float(item["score"]), reverse=True)[:limit]
        if not scored_candidates or limit <= 0:
            return []

        candidate_vector_indices = np.fromiter(
            (int(item["vector_index"]) for item in scored_candidates),
            dtype=np.int64,
            count=len(scored_candidates),
        )
        # 只保留候选行号，MMR 按块读取，避免候选池复制整个向量矩阵。
        relevance_scores = np.fromiter(
            (float(item["score"]) for item in scored_candidates),
            dtype=np.float64,
            count=len(scored_candidates),
        )
        selected_mask = np.zeros(len(scored_candidates), dtype=bool)
        max_diversity_penalties = np.empty(len(scored_candidates), dtype=vectors.dtype)
        selected_positions: List[int] = []

        for selection_index in range(min(limit, len(scored_candidates))):
            if selection_index == 0:
                mmr_scores = VECTOR_DIVERSITY_LAMBDA * relevance_scores
            else:
                mmr_scores = VECTOR_DIVERSITY_LAMBDA * relevance_scores - (
                    1.0 - VECTOR_DIVERSITY_LAMBDA
                ) * max_diversity_penalties
            mmr_scores[selected_mask] = float("-inf")
            best_position = int(np.argmax(mmr_scores))
            selected_positions.append(best_position)
            selected_mask[best_position] = True

            # 已计算过的最大重复度不会下降；每轮只需与新选中的表达比较一次。
            selected_vector = vectors[candidate_vector_indices[best_position]]
            similarities_to_new_selection = np.empty(len(scored_candidates), dtype=vectors.dtype)
            for part in blocks(len(scored_candidates), vectors.shape[1]):
                similarities_to_new_selection[part] = vectors[candidate_vector_indices[part]] @ selected_vector
            if selection_index == 0:
                max_diversity_penalties[:] = similarities_to_new_selection
            else:
                np.maximum(
                    max_diversity_penalties,
                    similarities_to_new_selection,
                    out=max_diversity_penalties,
                )

        return [scored_candidates[position] for position in selected_positions]

    @staticmethod
    def _build_index_expression_item(
        *,
        expression_id: int,
        situation: str,
        style: str,
        count: int,
        session_id: str | None,
        checked: bool,
        modified_by: str,
        embedding_profile_marker: str,
        embedding_model: str,
        embedding_dimension: int,
        vector_index: int,
        cluster_id: int,
    ) -> dict[str, Any]:
        """构建写入索引 JSON 的表达记录。"""

        normalized_situation = normalize_text(situation)
        normalized_style = normalize_text(style)
        return {
            "id": int(expression_id),
            "situation": normalized_situation,
            "style": normalized_style,
            "count": int(count),
            "session_id": normalize_text(session_id) or None,
            "checked": bool(checked),
            "modified_by": normalize_text(modified_by),
            "fingerprint": expression_fingerprint(int(expression_id), normalized_situation, normalized_style),
            "embedding_profile_marker": normalize_text(embedding_profile_marker),
            "embedding_model": normalize_text(embedding_model),
            "embedding_dimension": int(embedding_dimension),
            "vector_index": int(vector_index),
            "cluster_id": int(cluster_id),
        }

    @staticmethod
    def _load_raw_index_expressions(index_path: Path) -> Dict[int, dict[str, Any]]:
        """读取索引 JSON 中的表达元数据，用于判断历史表达是否需要补建。"""

        if not index_path.exists():
            return {}

        payload = _load_index_payload(index_path)
        if payload is None:
            return {}
        payload_version = int(payload.get("version") or 0)
        if payload_version < 1 or payload_version > VECTOR_INDEX_VERSION:
            raise ValueError(f"表达向量索引版本不匹配: {payload.get('version')!r}")

        indexed_by_id: Dict[int, dict[str, Any]] = {}
        for raw_expression in payload.get("expressions") or []:
            if not isinstance(raw_expression, dict):
                continue
            expression_id = int(raw_expression.get("id") or 0)
            if expression_id <= 0:
                continue
            indexed_by_id[expression_id] = raw_expression
        return indexed_by_id

    @staticmethod
    def _load_embedding_failure_records(payload: dict[str, Any] | None) -> Dict[int, dict[str, Any]]:
        """读取按表达 ID 存储的嵌入失败记录。"""

        if payload is None:
            return {}
        records: Dict[int, dict[str, Any]] = {}
        for raw_record in payload.get("embedding_failures") or []:
            if not isinstance(raw_record, dict):
                continue
            expression_id = int(raw_record.get("expression_id") or 0)
            if expression_id <= 0:
                continue
            records[expression_id] = dict(raw_record)
        return records

    @classmethod
    def _load_combined_embedding_failure_records(
        cls,
        *,
        index_path: Path,
        payload: dict[str, Any] | None,
    ) -> Dict[int, dict[str, Any]]:
        """合并主索引与建立主索引前的独立失败记录。"""

        records = cls._load_embedding_failure_records(payload)
        standalone_payload = _load_index_payload(_resolve_embedding_failures_path(index_path))
        records.update(cls._load_embedding_failure_records(standalone_payload))
        return records

    @staticmethod
    def _matches_embedding_failure_record(
        record: dict[str, Any] | None,
        *,
        expression_id: int,
        situation: str,
        style: str,
        profile: ExpressionEmbeddingProfile,
    ) -> bool:
        """判断失败记录是否仍对当前内容和向量空间有效。"""

        if record is None:
            return False
        return (
            int(record.get("expression_id") or 0) == expression_id
            and normalize_text(record.get("fingerprint"))
            == expression_fingerprint(expression_id, situation, style)
            and normalize_text(record.get("embedding_profile_marker")) == profile.marker
        )

    @staticmethod
    def _needs_history_backfill(
        *,
        indexed_expression: dict[str, Any] | None,
        expression_id: int,
        situation: str,
        style: str,
        profile: ExpressionEmbeddingProfile,
    ) -> bool:
        """判断数据库表达是否缺失当前 profile 的可用向量。"""

        if indexed_expression is None:
            return True
        if normalize_text(indexed_expression.get("embedding_profile_marker")) != profile.marker:
            return True
        if int(indexed_expression.get("embedding_dimension") or 0) != profile.dimension:
            return True
        fingerprint = expression_fingerprint(expression_id, situation, style)
        return normalize_text(indexed_expression.get("fingerprint")) != fingerprint

    def _load_history_backfill_items(
        self,
        *,
        index_path: Path,
        profile: ExpressionEmbeddingProfile,
        batch_size: int,
    ) -> ExpressionHistoryBackfillSelection:
        """从数据库读取一批缺失或过期的历史表达。"""

        from src.common.database.database_model import ModifiedBy

        payload = _load_index_payload(index_path)
        indexed_by_id: Dict[int, dict[str, Any]] = {}
        if payload is not None:
            payload_version = int(payload.get("version") or 0)
            if payload_version < 1 or payload_version > VECTOR_INDEX_VERSION:
                raise ValueError(f"表达向量索引版本不匹配: {payload.get('version')!r}")
            for raw_expression in payload.get("expressions") or []:
                if not isinstance(raw_expression, dict):
                    continue
                expression_id = int(raw_expression.get("id") or 0)
                if expression_id > 0:
                    indexed_by_id[expression_id] = raw_expression
        failure_records = self._load_combined_embedding_failure_records(
            index_path=index_path,
            payload=payload,
        )
        items: List[ExpressionVectorIndexUpsertItem] = []
        deferred_count = 0
        isolated_count = 0
        now_timestamp = time.time()
        rows = _load_expression_rows_snapshot()

        for row in rows:
            expression_id, situation, style, count, session_id, checked, modified_by = row
            if expression_id is None:
                continue
            normalized_situation = normalize_text(situation)
            normalized_style = normalize_text(style)
            if not normalized_situation or not normalized_style:
                continue
            if not self._needs_history_backfill(
                indexed_expression=indexed_by_id.get(int(expression_id)),
                expression_id=int(expression_id),
                situation=normalized_situation,
                style=normalized_style,
                profile=profile,
            ):
                continue

            failure_record = failure_records.get(int(expression_id))
            if failure_record is not None and self._matches_embedding_failure_record(
                failure_record,
                expression_id=int(expression_id),
                situation=normalized_situation,
                style=normalized_style,
                profile=profile,
            ):
                retry_after = float(failure_record.get("retry_after_timestamp") or 0.0)
                if retry_after > now_timestamp:
                    attempts = max(0, int(failure_record.get("attempts") or 0))
                    if attempts >= EMBEDDING_ITEM_FAILURE_ISOLATION_ATTEMPTS:
                        isolated_count += 1
                    else:
                        deferred_count += 1
                    continue

            modified_by_text = modified_by.value if isinstance(modified_by, ModifiedBy) else normalize_text(modified_by)
            items.append(
                ExpressionVectorIndexUpsertItem(
                    id=int(expression_id),
                    situation=normalized_situation,
                    style=normalized_style,
                    count=int(count or 0),
                    session_id=normalize_text(session_id) or None,
                    checked=bool(checked),
                    modified_by=modified_by_text,
                )
            )
            if len(items) >= batch_size:
                break
        return ExpressionHistoryBackfillSelection(
            items=items,
            deferred_count=deferred_count,
            isolated_count=isolated_count,
        )

    def get_history_backfill_progress(self, *, index_path: str) -> Dict[str, Any]:
        """按当前 embedding 配置统计表达库的可用向量，不触发探针或重建。"""

        from src.config.config import global_config

        if not global_config.expression.use_vector_expression:
            return {"status": "disabled", "completed": 0, "total": 0, "percent": 0.0}

        configured_identity = self._configured_embedding_identity()
        if not configured_identity:
            return {"status": "unconfigured", "completed": 0, "total": 0, "percent": 0.0}

        payload = _load_index_payload(resolve_project_path(index_path)) or {}
        raw_profile = payload.get("embedding_profile")
        profile = raw_profile if isinstance(raw_profile, dict) else {}
        profile_identity = (
            normalize_text(profile.get("model_name")),
            normalize_text(profile.get("model_identifier")),
            normalize_text(profile.get("api_provider")),
        )
        profile_matches = profile_identity == configured_identity[0]
        marker = normalize_text(profile.get("marker")) if profile_matches else ""
        if (
            self._profile_cache is not None
            and self._profile_cache[2] == configured_identity
            and time.monotonic() - self._profile_cache[0] <= EMBEDDING_PROFILE_CACHE_SECONDS
        ):
            # 探针已发现同名模型的向量空间漂移，而索引尚未写入新 profile 时旧向量不能算作完成。
            if self._profile_cache[1].marker != marker:
                profile_matches = False
                marker = ""
        dimension = int(profile.get("dimension") or 0) if profile_matches else 0
        indexed_by_id = {
            int(item.get("id") or 0): item
            for item in payload.get("expressions") or []
            if isinstance(item, dict) and int(item.get("id") or 0) > 0
        }

        total = 0
        completed = 0
        for row in _load_expression_rows_snapshot():
            expression_id, situation, style = row[:3]
            normalized_situation = normalize_text(situation)
            normalized_style = normalize_text(style)
            if expression_id is None or not normalized_situation or not normalized_style:
                continue
            total += 1
            indexed = indexed_by_id.get(int(expression_id))
            if (
                marker
                and indexed is not None
                and normalize_text(indexed.get("embedding_profile_marker")) == marker
                and int(indexed.get("embedding_dimension") or 0) == dimension
                and normalize_text(indexed.get("fingerprint"))
                == expression_fingerprint(int(expression_id), normalized_situation, normalized_style)
            ):
                completed += 1

        running = self._history_backfill_task is not None and not self._history_backfill_task.done()
        if not profile_matches:
            status = "waiting_profile"
        elif completed == total:
            status = "completed"
        else:
            status = "running" if running else "pending"
        return {
            "status": status,
            "completed": completed,
            "total": total,
            "percent": round(completed * 100 / total, 1) if total else 100.0,
        }

    @staticmethod
    def _load_current_expression_fingerprints() -> Dict[int, str]:
        """读取当前数据库中仍有效的表达方式指纹，用于清理过期索引项。"""

        fingerprints: Dict[int, str] = {}
        for row in _load_expression_rows_snapshot():
            expression_id, situation, style = row[0], row[1], row[2]
            if expression_id is None:
                continue
            normalized_situation = normalize_text(situation)
            normalized_style = normalize_text(style)
            if not normalized_situation or not normalized_style:
                continue
            fingerprints[int(expression_id)] = expression_fingerprint(
                int(expression_id),
                normalized_situation,
                normalized_style,
            )
        return fingerprints

    @staticmethod
    def _is_current_index_expression(
        raw_expression: dict[str, Any],
        current_fingerprints: Dict[int, str],
    ) -> bool:
        """判断索引表达项是否仍与当前数据库记录一致。"""

        expression_id = int(raw_expression.get("id") or 0)
        if expression_id <= 0:
            return False
        expected_fingerprint = current_fingerprints.get(expression_id)
        if not expected_fingerprint:
            return False
        return normalize_text(raw_expression.get("fingerprint")) == expected_fingerprint

    @staticmethod
    def _select_nearest_cluster(vector: np.ndarray, cluster_centers: np.ndarray) -> int:
        """根据当前聚类中心给新增/更新表达分配最近簇。"""

        labels = ExpressionVectorIndex._select_nearest_clusters(
            vector.reshape(1, -1),
            cluster_centers,
        )
        return int(labels[0])

    @staticmethod
    def _select_nearest_clusters(
        vectors: VectorMatrix,
        cluster_centers: np.ndarray,
    ) -> np.ndarray:
        """批量将新增/更新向量分配到最近的现有簇。"""

        if cluster_centers.size == 0:
            return np.zeros(vectors.shape[0], dtype=np.int32)
        normalized_centers = l2_normalize(cluster_centers)
        return np.argmax(vectors @ normalized_centers.T, axis=1).astype(np.int32)

    @staticmethod
    def _choose_cluster_count(sample_count: int, previous_cluster_count: int) -> int:
        """解析本次批量重聚类使用的簇数量。"""

        if sample_count <= 1:
            return 1
        if previous_cluster_count > 0:
            return max(1, min(int(previous_cluster_count), sample_count))
        return max(2, min(80, sample_count))

    @staticmethod
    def _repair_empty_cluster_labels(
        labels: np.ndarray,
        similarities: np.ndarray,
        cluster_count: int,
    ) -> np.ndarray:
        """从成员充足的簇中迁移最不匹配的样本，确保每个簇都有成员。"""

        repaired_labels = labels.copy()
        member_counts = np.bincount(repaired_labels, minlength=cluster_count)
        assigned_similarities = (similarities if similarities.ndim == 1
                                 else similarities[np.arange(repaired_labels.shape[0]), repaired_labels])

        for empty_cluster_id in np.flatnonzero(member_counts == 0):
            donor_candidates = np.flatnonzero(member_counts[repaired_labels] > 1)
            if donor_candidates.size == 0:
                raise ValueError("表达向量索引无法为所有聚类分配成员")

            # 只从至少有两个成员的簇迁移，并优先选择最不匹配原中心的样本。
            donor_index = int(
                donor_candidates[np.argmin(assigned_similarities[donor_candidates])]
            )
            source_cluster_id = int(repaired_labels[donor_index])
            repaired_labels[donor_index] = int(empty_cluster_id)
            member_counts[source_cluster_id] -= 1
            member_counts[empty_cluster_id] += 1

        return repaired_labels

    @staticmethod
    def _run_kmeans(
        normalized_vectors: VectorMatrix,
        *,
        cluster_count: int,
        initial_centers: np.ndarray | None = None,
        seed: int = 20260621,
        max_iter: int = 100,
    ) -> np.ndarray:
        """在归一化向量上执行确定性 cosine k-means。"""

        sample_count = normalized_vectors.shape[0]
        if cluster_count > sample_count:
            raise ValueError(
                f"表达向量索引聚类数量超过样本数量: clusters={cluster_count}, samples={sample_count}"
            )
        if cluster_count <= 1 or sample_count <= 1:
            return np.zeros(sample_count, dtype=np.int32)

        if initial_centers is not None:
            if initial_centers.shape != (cluster_count, normalized_vectors.shape[1]):
                raise ValueError(
                    "表达向量索引初始聚类中心维度异常: "
                    f"centers={initial_centers.shape}, expected={(cluster_count, normalized_vectors.shape[1])}"
                )
            centroids = l2_normalize(initial_centers.astype(np.float32)).astype(np.float32)
        else:
            # k-means++ 只增量更新每个样本到最近已选中心的距离，避免第 k 个中心
            # 再次计算前 k-1 个中心，初始化复杂度由 O(N*K²*D) 降为 O(N*K*D)。
            rng = np.random.default_rng(seed)
            centroid_indices = [int(rng.integers(0, sample_count))]
            closest_distances = 1.0 - normalized_vectors @ normalized_vectors[centroid_indices[0]]
            closest_distances = np.maximum(closest_distances, 0.0)
            closest_distances[centroid_indices[0]] = 0.0
            while len(centroid_indices) < cluster_count:
                total_distance = float(closest_distances.sum())
                if total_distance <= 0:
                    selected_indices = set(centroid_indices)
                    next_index = next(
                        index for index in range(sample_count) if index not in selected_indices
                    )
                else:
                    probabilities = closest_distances / total_distance
                    next_index = int(rng.choice(sample_count, p=probabilities))
                    if next_index in centroid_indices:
                        selected_indices = set(centroid_indices)
                        next_index = next(
                            index for index in range(sample_count) if index not in selected_indices
                        )
                centroid_indices.append(next_index)
                next_distances = 1.0 - normalized_vectors @ normalized_vectors[next_index]
                closest_distances = np.minimum(
                    closest_distances,
                    np.maximum(next_distances, 0.0),
                )
                closest_distances[centroid_indices] = 0.0

            centroids = normalized_vectors[centroid_indices].copy()
        labels = np.full(sample_count, -1, dtype=np.int32)
        for _ in range(max_iter):
            next_labels = np.empty(sample_count, dtype=np.int32)
            similarities = np.empty(sample_count, dtype=np.float32)
            for part in blocks(sample_count, max(normalized_vectors.shape[1], cluster_count)):
                batch_scores = normalized_vectors[part] @ centroids.T
                batch_labels = np.argmax(batch_scores, axis=1)
                next_labels[part] = batch_labels
                similarities[part] = batch_scores[np.arange(len(batch_labels)), batch_labels]
            next_labels = ExpressionVectorIndex._repair_empty_cluster_labels(
                next_labels,
                similarities,
                cluster_count,
            )
            next_centroids = ExpressionVectorIndex._build_cluster_centers_from_labels(
                normalized_vectors,
                next_labels,
                cluster_count,
            )
            converged = np.array_equal(next_labels, labels)
            labels = next_labels
            centroids = next_centroids
            if converged:
                break

        member_counts = np.bincount(labels, minlength=cluster_count)
        if np.any(member_counts == 0):
            raise ValueError(f"表达向量索引聚类结果存在空簇: counts={member_counts.tolist()}")
        return labels

    @staticmethod
    def _build_cluster_centers_from_labels(
        normalized_vectors: VectorMatrix,
        labels: np.ndarray,
        cluster_count: int,
    ) -> np.ndarray:
        """根据 k-means 标签计算中心向量。"""

        sums = np.zeros((cluster_count, normalized_vectors.shape[1]), dtype=np.float64)
        counts = np.bincount(labels, minlength=cluster_count)
        if np.any(counts == 0):
            raise ValueError("表达向量聚类存在空簇")
        for part in blocks(*normalized_vectors.shape):
            batch = normalized_vectors[part]
            batch_labels = labels[part]
            for cluster_id in np.unique(batch_labels):
                sums[cluster_id] += batch[batch_labels == cluster_id].sum(axis=0, dtype=np.float64)
        return l2_normalize((sums / counts[:, None]).astype(np.float32))

    @staticmethod
    def _rebuild_cluster_centers(
        vectors: VectorMatrix,
        raw_expressions: Sequence[dict[str, Any]],
        previous_cluster_centers: np.ndarray,
    ) -> np.ndarray:
        """根据当前表达标签重算中心，空簇保留旧中心。"""

        if vectors.size == 0:
            return np.empty((0, 0), dtype=np.float32)

        members_by_cluster: Dict[int, List[int]] = {}
        for index, raw_expression in enumerate(raw_expressions):
            cluster_id = int(raw_expression.get("cluster_id") or 0)
            members_by_cluster.setdefault(cluster_id, []).append(index)
        max_expression_cluster_id = max(members_by_cluster, default=0)
        cluster_count = max(max_expression_cluster_id + 1, int(previous_cluster_centers.shape[0] or 0), 1)
        centers: List[np.ndarray] = []
        for cluster_id in range(cluster_count):
            member_indices = members_by_cluster.get(cluster_id, [])
            if member_indices:
                center = vectors[member_indices].mean(axis=0)
                norm = float(np.linalg.norm(center))
                if norm <= 0:
                    raise ValueError(f"表达向量索引聚类 {cluster_id} 中心向量为零")
                centers.append((center / norm).astype(np.float32))
                continue
            if cluster_id < previous_cluster_centers.shape[0]:
                centers.append(previous_cluster_centers[cluster_id].astype(np.float32))
            else:
                centers.append(vectors[0].astype(np.float32))
        return np.vstack(centers).astype(np.float32)

    @staticmethod
    def _build_cluster_summaries(raw_expressions: Sequence[dict[str, Any]]) -> List[dict[str, Any]]:
        """生成索引 JSON 中的轻量聚类摘要。"""

        members_by_cluster: Dict[Tuple[str, int], List[dict[str, Any]]] = {}
        for raw_expression in raw_expressions:
            cluster_key = (
                normalize_text(raw_expression.get("embedding_profile_marker")),
                int(raw_expression.get("cluster_id") or 0),
            )
            members_by_cluster.setdefault(cluster_key, []).append(raw_expression)
        summaries: List[dict[str, Any]] = []
        for profile_marker, cluster_id in sorted(members_by_cluster):
            members = members_by_cluster[(profile_marker, cluster_id)]
            summaries.append(
                {
                    "embedding_profile_marker": profile_marker,
                    "cluster_id": cluster_id,
                    "size": len(members),
                    "members": [
                        {
                            "id": int(member.get("id") or 0),
                            "situation": normalize_text(member.get("situation")),
                            "style": normalize_text(member.get("style")),
                            "count": int(member.get("count") or 0),
                        }
                        for member in members[:8]
                    ],
                }
            )
        return sorted(summaries, key=lambda item: int(item["size"]), reverse=True)

    def _rebuild_profile_arrays(
        self,
        *,
        raw_expressions: List[dict[str, Any]],
        vector_by_expression_id: Dict[int, np.ndarray],
        previous_profile_cluster_centers: Dict[str, VectorMatrix],
        reuse_previous_centers: bool = True,
    ) -> tuple[Dict[str, VectorMatrix], Dict[str, VectorMatrix], List[dict[str, Any]]]:
        """按 embedding profile 分组重建向量矩阵、聚类中心和 profile 元数据。"""

        grouped_expression_indices: Dict[str, List[int]] = {}
        for expression_index, raw_expression in enumerate(raw_expressions):
            profile_marker = (
                normalize_text(raw_expression.get("embedding_profile_marker")) or LEGACY_EMBEDDING_PROFILE_MARKER
            )
            raw_expression["embedding_profile_marker"] = profile_marker
            grouped_expression_indices.setdefault(profile_marker, []).append(expression_index)

        profile_vectors: Dict[str, VectorMatrix] = {}
        profile_cluster_centers: Dict[str, VectorMatrix] = {}
        profile_metadata: List[dict[str, Any]] = []
        for profile_index, profile_marker in enumerate(sorted(grouped_expression_indices)):
            expression_indices = grouped_expression_indices[profile_marker]
            vectors = stack_rows(
                [
                    vector_by_expression_id[int(raw_expressions[expression_index].get("id") or 0)]
                    for expression_index in expression_indices
                ]
            )
            # 持久化向量和本批 embedding 已归一化，直接复用，避免整矩阵副本。
            previous_centers = previous_profile_cluster_centers.get(profile_marker)
            previous_cluster_count = int(previous_centers.shape[0]) if previous_centers is not None else 0
            cluster_count = self._choose_cluster_count(
                sample_count=vectors.shape[0],
                previous_cluster_count=previous_cluster_count,
            )
            initial_centers = None
            if (
                reuse_previous_centers
                and previous_centers is not None
                and previous_centers.shape == (cluster_count, vectors.shape[1])
            ):
                initial_centers = _as_ndarray(previous_centers)
            labels = self._run_kmeans(
                vectors,
                cluster_count=cluster_count,
                initial_centers=initial_centers,
            )
            cluster_centers = self._build_cluster_centers_from_labels(vectors, labels, cluster_count)

            for local_index, expression_index in enumerate(expression_indices):
                raw_expressions[expression_index]["vector_index"] = local_index
                raw_expressions[expression_index]["cluster_id"] = int(labels[local_index])

            vectors_key = f"vectors_{profile_index}"
            cluster_centers_key = f"cluster_centers_{profile_index}"
            profile_vectors[profile_marker] = vectors
            profile_cluster_centers[profile_marker] = cluster_centers
            first_expression = raw_expressions[expression_indices[0]]
            profile_metadata.append(
                {
                    "marker": profile_marker,
                    "profile_version": EMBEDDING_PROFILE_VERSION,
                    "embedding_model": normalize_text(first_expression.get("embedding_model")),
                    "embedding_dimension": int(first_expression.get("embedding_dimension") or vectors.shape[1]),
                    "expression_count": len(expression_indices),
                    "cluster_count": int(cluster_centers.shape[0]),
                    "vectors_key": vectors_key,
                    "cluster_centers_key": cluster_centers_key,
                    "updated_at": datetime.now().isoformat(timespec="seconds"),
                }
            )

        return profile_vectors, profile_cluster_centers, profile_metadata

    @staticmethod
    def _compact_cluster_labels(labels: np.ndarray) -> np.ndarray:
        """移除已无成员的簇，并将标签压缩为连续编号。"""

        if labels.ndim != 1 or labels.size == 0:
            raise ValueError(f"表达向量索引聚类标签维度异常: {labels.shape}")
        if np.any(labels < 0):
            raise ValueError("表达向量索引聚类标签包含负数")
        _, compacted_labels = np.unique(labels, return_inverse=True)
        return compacted_labels.astype(np.int32)

    def _update_profile_arrays_incrementally(
        self,
        *,
        raw_expressions: List[dict[str, Any]],
        vector_by_expression_id: Dict[int, np.ndarray],
        previous_profile_cluster_centers: Dict[str, VectorMatrix],
        changed_expression_ids: set[int],
    ) -> tuple[Dict[str, VectorMatrix], Dict[str, VectorMatrix], List[dict[str, Any]]]:
        """保留已有标签，仅将变化表达分配到最近的现有簇。"""

        grouped_expression_indices: Dict[str, List[int]] = {}
        for expression_index, raw_expression in enumerate(raw_expressions):
            profile_marker = (
                normalize_text(raw_expression.get("embedding_profile_marker"))
                or LEGACY_EMBEDDING_PROFILE_MARKER
            )
            raw_expression["embedding_profile_marker"] = profile_marker
            grouped_expression_indices.setdefault(profile_marker, []).append(expression_index)

        profile_vectors: Dict[str, VectorMatrix] = {}
        profile_cluster_centers: Dict[str, VectorMatrix] = {}
        profile_metadata: List[dict[str, Any]] = []
        for profile_index, profile_marker in enumerate(sorted(grouped_expression_indices)):
            expression_indices = grouped_expression_indices[profile_marker]
            vectors = stack_rows(
                [
                    vector_by_expression_id[int(raw_expressions[expression_index].get("id") or 0)]
                    for expression_index in expression_indices
                ]
            )
            # 持久化向量和本批 embedding 已归一化，直接复用，避免整矩阵副本。
            previous_centers = previous_profile_cluster_centers.get(profile_marker)
            if (
                previous_centers is None
                or previous_centers.ndim != 2
                or previous_centers.shape[0] == 0
                or previous_centers.shape[1] != vectors.shape[1]
            ):
                raise ValueError(
                    "表达向量索引缺少可用于增量更新的聚类中心: "
                    f"marker={profile_marker[:12]} vectors={vectors.shape} "
                    f"centers={None if previous_centers is None else previous_centers.shape}"
                )

            labels = np.array(
                [
                    int(raw_expressions[expression_index].get("cluster_id") or 0)
                    for expression_index in expression_indices
                ],
                dtype=np.int32,
            )
            changed_local_indices = [
                local_index
                for local_index, expression_index in enumerate(expression_indices)
                if int(raw_expressions[expression_index].get("id") or 0) in changed_expression_ids
                or labels[local_index] < 0
                or labels[local_index] >= previous_centers.shape[0]
            ]
            if changed_local_indices:
                changed_vectors = vectors[changed_local_indices]
                labels[changed_local_indices] = self._select_nearest_clusters(
                    changed_vectors,
                    _as_ndarray(previous_centers),
                )

            labels = self._compact_cluster_labels(labels)
            cluster_count = int(labels.max()) + 1
            cluster_centers = self._build_cluster_centers_from_labels(
                vectors,
                labels,
                cluster_count,
            )
            for local_index, expression_index in enumerate(expression_indices):
                raw_expressions[expression_index]["vector_index"] = local_index
                raw_expressions[expression_index]["cluster_id"] = int(labels[local_index])

            vectors_key = f"vectors_{profile_index}"
            cluster_centers_key = f"cluster_centers_{profile_index}"
            profile_vectors[profile_marker] = vectors
            profile_cluster_centers[profile_marker] = cluster_centers
            first_expression = raw_expressions[expression_indices[0]]
            profile_metadata.append(
                {
                    "marker": profile_marker,
                    "profile_version": EMBEDDING_PROFILE_VERSION,
                    "embedding_model": normalize_text(first_expression.get("embedding_model")),
                    "embedding_dimension": int(
                        first_expression.get("embedding_dimension") or vectors.shape[1]
                    ),
                    "expression_count": len(expression_indices),
                    "cluster_count": int(cluster_centers.shape[0]),
                    "vectors_key": vectors_key,
                    "cluster_centers_key": cluster_centers_key,
                    "updated_at": datetime.now().isoformat(timespec="seconds"),
                }
            )

        return profile_vectors, profile_cluster_centers, profile_metadata

    @staticmethod
    def _can_update_profiles_incrementally(
        *,
        raw_expressions: Sequence[dict[str, Any]],
        vector_by_expression_id: Dict[int, np.ndarray],
        previous_profile_cluster_centers: Dict[str, VectorMatrix],
    ) -> bool:
        """判断当前各向量空间是否都有可复用的聚类中心。"""

        profile_dimensions: Dict[str, int] = {}
        for raw_expression in raw_expressions:
            expression_id = int(raw_expression.get("id") or 0)
            vector = vector_by_expression_id.get(expression_id)
            if vector is None or vector.ndim != 1 or vector.size == 0:
                return False
            profile_marker = (
                normalize_text(raw_expression.get("embedding_profile_marker"))
                or LEGACY_EMBEDDING_PROFILE_MARKER
            )
            existing_dimension = profile_dimensions.get(profile_marker)
            if existing_dimension is not None and existing_dimension != vector.shape[0]:
                return False
            profile_dimensions[profile_marker] = vector.shape[0]

        for profile_marker, dimension in profile_dimensions.items():
            centers = previous_profile_cluster_centers.get(profile_marker)
            if (
                centers is None
                or centers.ndim != 2
                or centers.shape[0] == 0
                or centers.shape[1] != dimension
            ):
                return False
        return bool(profile_dimensions)

    @staticmethod
    def _resolve_cluster_state(
        payload: dict[str, Any],
        *,
        profile_marker: str,
    ) -> str:
        """解析当前 profile 的索引成熟度。

        旧索引没有成熟度字段，需要经过一次明确的追平确认才进入稳定态。
        已写入状态但结构非法时直接报错，不猜测或降级。
        """

        raw_maintenance = payload.get("cluster_maintenance")
        if not isinstance(raw_maintenance, dict):
            return CLUSTER_STATE_BOOTSTRAPPING
        raw_state = normalize_text(raw_maintenance.get("state"))
        if not raw_state:
            return CLUSTER_STATE_BOOTSTRAPPING
        if raw_state not in {CLUSTER_STATE_BOOTSTRAPPING, CLUSTER_STATE_STABLE}:
            raise ValueError(f"表达向量索引聚类状态非法: {raw_state!r}")
        state_profile_marker = normalize_text(raw_maintenance.get("profile_marker"))
        if not state_profile_marker:
            raise ValueError("表达向量索引聚类状态缺少 profile_marker")
        if state_profile_marker != profile_marker:
            return CLUSTER_STATE_BOOTSTRAPPING
        return raw_state

    def _load_mutable_index_state(
        self,
        *,
        index_path: Path,
        current_fingerprints: Dict[int, str],
    ) -> _MutableExpressionIndexState:
        """在写锁内加载索引元数据、向量和聚类中心。"""

        vectors_path = index_path.with_suffix(".npz")
        raw_expressions: List[dict[str, Any]] = []
        vector_by_expression_id: Dict[int, np.ndarray] = {}
        previous_profile_cluster_centers: Dict[str, VectorMatrix] = {}
        prior_changes_since_recluster = 0
        prior_changed_expression_ids: set[int] = set()
        # 这份 payload 会被改写并写回索引文件，必须取独立副本，不能改到缓存对象上。
        existing_payload = _load_mutable_index_payload(index_path)

        if existing_payload is None:
            from src.common.database.database import DATABASE_URL

            payload = {
                "version": VECTOR_INDEX_VERSION,
                "generated_at": datetime.now().isoformat(timespec="seconds"),
                "database_url": DATABASE_URL,
                "args": {"source": "incremental_learning"},
            }
            return _MutableExpressionIndexState(
                existing_payload=False,
                payload=payload,
                vectors_path=vectors_path,
                raw_expressions=raw_expressions,
                vector_by_expression_id=vector_by_expression_id,
                previous_profile_cluster_centers=previous_profile_cluster_centers,
                prior_changes_since_recluster=prior_changes_since_recluster,
                prior_changed_expression_ids=prior_changed_expression_ids,
            )

        payload = dict(existing_payload)
        payload_version = int(payload.get("version") or 0)
        if payload_version < 1 or payload_version > VECTOR_INDEX_VERSION:
            raise ValueError(f"表达向量索引版本不匹配: {payload.get('version')!r}")
        raw_cluster_maintenance = payload.get("cluster_maintenance")
        if isinstance(raw_cluster_maintenance, dict):
            prior_changes_since_recluster = max(
                0,
                int(raw_cluster_maintenance.get("changes_since_recluster") or 0),
            )
            raw_changed_expression_ids = raw_cluster_maintenance.get("changed_expression_ids")
            if isinstance(raw_changed_expression_ids, list):
                prior_changed_expression_ids = {
                    int(expression_id)
                    for expression_id in raw_changed_expression_ids
                    if isinstance(expression_id, int) and expression_id > 0
                }

        invalid_vector_rows = 0
        cached_snapshot = self._snapshot
        if cached_snapshot is not None and (cached_snapshot.path != index_path
                                             or cached_snapshot.mtime != index_path.stat().st_mtime):
            cached_snapshot = None

        def read_vectors(marker: str, key: str, *, centers: bool = False) -> VectorMatrix:
            if cached_snapshot is not None:
                cached_arrays = (cached_snapshot.profile_cluster_centers if centers else cached_snapshot.profile_vectors)
                if marker in cached_arrays:
                    return cached_arrays[marker]
            return _load_npz_array(vectors_path, key)

        vectors_path = _resolve_vectors_path(index_path, payload)
        raw_expressions = [
            raw_expression
            for raw_expression in payload.get("expressions") or []
            if isinstance(raw_expression, dict)
        ]
        raw_profiles = payload.get("embedding_profiles")
        if isinstance(raw_profiles, list) and raw_profiles:
            profile_vectors: Dict[str, VectorMatrix] = {}
            for raw_profile in raw_profiles:
                if not isinstance(raw_profile, dict):
                    continue
                marker = normalize_text(raw_profile.get("marker")) or LEGACY_EMBEDDING_PROFILE_MARKER
                vectors_key = normalize_text(raw_profile.get("vectors_key"))
                cluster_centers_key = normalize_text(raw_profile.get("cluster_centers_key"))
                if not vectors_key or not cluster_centers_key:
                    continue
                profile_vectors[marker] = read_vectors(marker, vectors_key)
                previous_profile_cluster_centers[marker] = read_vectors(marker, cluster_centers_key, centers=True)

            for raw_expression in raw_expressions:
                expression_id = int(raw_expression.get("id") or 0)
                if not self._is_current_index_expression(raw_expression, current_fingerprints):
                    continue
                marker = (
                    normalize_text(raw_expression.get("embedding_profile_marker"))
                    or LEGACY_EMBEDDING_PROFILE_MARKER
                )
                vector_index = int(raw_expression.get("vector_index") or 0)
                vectors = profile_vectors.get(marker)
                if expression_id <= 0 or vectors is None:
                    continue
                if vector_index < 0 or vector_index >= vectors.shape[0]:
                    invalid_vector_rows += 1
                    logger.warning("更新时剔除表达越界引用: id=%s row=%s", expression_id, vector_index)
                    if invalid_vector_rows > max(1, len(raw_expressions) // 100):
                        raise ValueError("表达索引越界引用超过恢复上限")
                    continue
                raw_expression["embedding_profile_marker"] = marker
                if not np.isfinite(vectors[vector_index]).all():
                    logger.warning("更新时剔除表达坏向量，等待历史回填: id=%s", expression_id)
                    continue
                vector_by_expression_id[expression_id] = vectors[vector_index]
        else:
            legacy_marker = (
                normalize_text(payload.get("embedding_profile_marker"))
                or LEGACY_EMBEDDING_PROFILE_MARKER
            )
            vectors = read_vectors(legacy_marker, 'vectors')
            previous_profile_cluster_centers[legacy_marker] = read_vectors(legacy_marker, 'cluster_centers', centers=True)
            for expression_index, raw_expression in enumerate(raw_expressions):
                expression_index = int(raw_expression.get("vector_index", expression_index))
                if expression_index < 0 or expression_index >= len(vectors):
                    invalid_vector_rows += 1
                    logger.warning("跳过旧表达索引越界行: row=%s", expression_index)
                    if invalid_vector_rows > max(1, len(raw_expressions) // 100):
                        raise ValueError("旧表达索引越界行超过恢复上限")
                    continue
                expression_id = int(raw_expression.get("id") or 0)
                if not self._is_current_index_expression(raw_expression, current_fingerprints):
                    continue
                raw_expression["embedding_profile_marker"] = legacy_marker
                raw_expression["embedding_model"] = normalize_text(
                    raw_expression.get("embedding_model") or payload.get("embedding_model")
                )
                raw_expression["embedding_dimension"] = int(
                    raw_expression.get("embedding_dimension") or vectors.shape[1]
                )
                raw_expression["vector_index"] = expression_index
                if not np.isfinite(vectors[expression_index]).all():
                    logger.warning("更新时剔除表达坏向量，等待历史回填: id=%s", expression_id)
                    continue
                vector_by_expression_id[expression_id] = vectors[expression_index]

        raw_expressions = [item for item in raw_expressions if int(item.get("id") or 0) in vector_by_expression_id]
        return _MutableExpressionIndexState(
            existing_payload=True,
            payload=payload,
            vectors_path=vectors_path,
            raw_expressions=raw_expressions,
            vector_by_expression_id=vector_by_expression_id,
            previous_profile_cluster_centers=previous_profile_cluster_centers,
            prior_changes_since_recluster=prior_changes_since_recluster,
            prior_changed_expression_ids=prior_changed_expression_ids,
        )

    @staticmethod
    def _resolve_recluster_reason(
        *,
        force_recluster: bool,
        cluster_state: str,
        can_update_incrementally: bool,
        changes_since_recluster: int,
        total_count: int,
    ) -> str:
        """解析是否需要全量重聚类，并返回可诊断原因。"""

        if force_recluster:
            return "forced"
        if not can_update_incrementally:
            if cluster_state == CLUSTER_STATE_STABLE:
                raise ValueError("稳定表达向量索引缺少可用聚类中心")
            return "bootstrap"
        if cluster_state == CLUSTER_STATE_BOOTSTRAPPING or total_count <= 0:
            return ""
        if cluster_state != CLUSTER_STATE_STABLE:
            raise ValueError(f"表达向量索引聚类状态非法: {cluster_state!r}")
        change_ratio = changes_since_recluster / total_count
        if change_ratio >= FULL_RECLUSTER_CHANGE_RATIO:
            return "change_ratio"
        return ""

    @staticmethod
    def _write_index_files(
        *,
        index_path: Path,
        vectors_path: Path,
        payload: dict[str, Any],
        profile_vectors: Dict[str, VectorMatrix],
        profile_cluster_centers: Dict[str, VectorMatrix],
        publish: Optional[Callable[[Path, Path], bool]] = None,
    ) -> Optional[Path]:
        """先提交不可变 NPY 代，再原子切换 JSON 清单；保留旧 NPZ 供恢复。"""

        index_path.parent.mkdir(parents=True, exist_ok=True)
        vectors_path.parent.mkdir(parents=True, exist_ok=True)
        arrays: Dict[str, VectorMatrix] = {}
        for raw_profile in payload.get("embedding_profiles") or []:
            if not isinstance(raw_profile, dict):
                continue
            marker = normalize_text(raw_profile.get("marker"))
            vectors_key = normalize_text(raw_profile.get("vectors_key"))
            cluster_centers_key = normalize_text(raw_profile.get("cluster_centers_key"))
            if not marker or not vectors_key or not cluster_centers_key:
                continue
            arrays[vectors_key] = profile_vectors[marker]
            arrays[cluster_centers_key] = profile_cluster_centers[marker]
        if not arrays:
            raise ValueError("表达向量索引没有可写入的 embedding profile 数组")
        if vectors_path.suffix != ".json" and index_path.exists():
            backup = index_path.with_name(index_path.name + ".pre-npy.bak")
            if not backup.exists():
                try:
                    with backup.open("xb") as handle:
                        handle.write(index_path.read_bytes())
                        handle.flush()
                        os.fsync(handle.fileno())
                except OSError:
                    logger.warning("表达旧索引备份失败，旧向量仍保留，继续迁移: %s", backup, exc_info=True)
        started = time.monotonic()
        next_vectors_path = write_arrays(index_path.parent, arrays, previous=vectors_path)
        arrays_finished = time.monotonic()
        committed = False
        try:
            payload["vectors_file"] = next_vectors_path.name
            serialized = _dump_compact_json(payload)
            encoding_finished = time.monotonic()
            with generation_guard():
                committed = _atomic_write_text(index_path, serialized, publish=publish)
                if committed and vectors_path != next_vectors_path and vectors_path.parent == index_path.parent:
                    retire_generation(vectors_path)
            publish_finished = time.monotonic()
            if not committed:
                return None
        finally:
            if not committed:
                remove_generation(next_vectors_path, keep=generation_files(vectors_path))
        # 旧代已在原子发布后登记退役，最后一个数组视图释放时自动回收。
        cleanup_retired(index_path.parent)
        cleanup_migration_backup(index_path)
        logger.info(
            "表达向量发布耗时: arrays=%.3fs json_encode=%.3fs publish=%.3fs cleanup=%.3fs thread=%s",
            arrays_finished - started, encoding_finished - arrays_finished,
            publish_finished - encoding_finished, time.monotonic() - publish_finished,
            threading.current_thread().name,
        )
        return next_vectors_path

    async def _embed_expression_items(
        self,
        *,
        items: Sequence[ExpressionVectorIndexUpsertItem],
        profile: ExpressionEmbeddingProfile,
        session_id: str,
    ) -> tuple[
        List[ExpressionVectorIndexUpsertItem],
        np.ndarray,
        List[tuple[ExpressionVectorIndexUpsertItem, Exception]],
    ]:
        """并发计算表达向量，将局部失败与成功项分开。"""

        from src.services.embedding_service import EmbeddingServiceClient

        embedding_client = EmbeddingServiceClient(
            task_name="embedding",
            request_type="expression.selection.index_batch",
            session_id=session_id,
        )
        embedding_results = await embedding_client.embed_texts(
            [
                expression_embedding_text(expression.situation, expression.style)
                for expression in items
            ],
            max_concurrent=min(3, len(items)),
            session_id=session_id,
            return_exceptions=True,
        )
        successful_items, vectors, failures = await asyncio.to_thread(
            self._prepare_embedding_batch, items=items, embedding_results=embedding_results, profile=profile
        )
        if failures and not successful_items:
            # 整批失败时，用已知正常的固定探针区分“这些条目坏了”
            # 和“整个 Provider 坏了”。探针也失败则让系统性错误正常上抛，
            # 避免把鉴权、限流或网络故障误标成永久坏数据。
            probe_result = await embedding_client.embed_text(
                EMBEDDING_PROFILE_PROBE_TEXTS[0],
                session_id=session_id,
            )
            self._validate_embedding_result_profile(
                probe_result,
                profile,
                usage="表达向量局部失败确认探针",
            )
            l2_normalize(np.asarray(probe_result.embedding, dtype=np.float32).reshape(1, -1))

        return successful_items, vectors, failures

    def _prepare_embedding_batch(
        self,
        *,
        items: Sequence[ExpressionVectorIndexUpsertItem],
        embedding_results: Sequence[Any],
        profile: ExpressionEmbeddingProfile,
    ) -> Tuple[List[ExpressionVectorIndexUpsertItem], np.ndarray, List[Tuple[ExpressionVectorIndexUpsertItem, Exception]]]:
        """在线程中校验批量结果并构造归一化阵列，网络请求仍由主循环调度。"""
        if len(embedding_results) != len(items):
            raise ValueError(
                f"表达向量批量结果数量异常: results={len(embedding_results)}, expressions={len(items)}"
            )

        successful_items: List[ExpressionVectorIndexUpsertItem] = []
        successful_vectors: List[np.ndarray] = []
        failures: List[tuple[ExpressionVectorIndexUpsertItem, Exception]] = []
        for expression, embedding_result in zip(items, embedding_results, strict=True):
            if isinstance(embedding_result, BaseException):
                if not isinstance(embedding_result, Exception):
                    raise embedding_result
                failures.append((expression, embedding_result))
                continue
            try:
                self._validate_embedding_result_profile(
                    embedding_result,
                    profile,
                    usage=f"表达向量索引写入 id={expression.id}",
                )
                vector = np.asarray(embedding_result.embedding, dtype=np.float32).reshape(1, -1)
                vector = l2_normalize(vector)[0].astype(np.float32)
            except Exception as exc:
                failures.append((expression, exc))
                continue
            successful_items.append(expression)
            successful_vectors.append(vector)

        if successful_vectors:
            vectors = np.vstack(successful_vectors).astype(np.float32)
        else:
            vectors = np.empty((0, profile.dimension), dtype=np.float32)
        return successful_items, vectors, failures

    @staticmethod
    def _merge_embedding_failure_records(
        *,
        payload: dict[str, Any],
        profile: ExpressionEmbeddingProfile,
        current_fingerprints: Dict[int, str],
        successful_expression_ids: set[int],
        failures: Sequence[tuple[ExpressionVectorIndexUpsertItem, Exception]],
    ) -> tuple[List[dict[str, Any]], int]:
        """合并局部失败记录，并为反复失败项设置长冷却隔离。"""

        records = ExpressionVectorIndex._load_embedding_failure_records(payload)
        for expression_id, record in list(records.items()):
            expected_fingerprint = current_fingerprints.get(expression_id)
            if (
                not expected_fingerprint
                or normalize_text(record.get("fingerprint")) != expected_fingerprint
                or normalize_text(record.get("embedding_profile_marker")) != profile.marker
            ):
                records.pop(expression_id, None)
        for expression_id in successful_expression_ids:
            records.pop(expression_id, None)

        now_timestamp = time.time()
        now_text = datetime.now().isoformat(timespec="seconds")
        isolated_count = 0
        for expression, error in failures:
            fingerprint = expression_fingerprint(
                expression.id,
                expression.situation,
                expression.style,
            )
            previous = records.get(expression.id)
            if (
                previous is None
                or normalize_text(previous.get("fingerprint")) != fingerprint
                or normalize_text(previous.get("embedding_profile_marker")) != profile.marker
            ):
                attempts = 1
                first_failed_at = now_text
            else:
                attempts = max(0, int(previous.get("attempts") or 0)) + 1
                first_failed_at = normalize_text(previous.get("first_failed_at")) or now_text

            isolated = attempts >= EMBEDDING_ITEM_FAILURE_ISOLATION_ATTEMPTS
            retry_interval = (
                EMBEDDING_ITEM_FAILURE_ISOLATION_INTERVAL_SECONDS
                if isolated
                else EMBEDDING_ITEM_FAILURE_RETRY_INTERVAL_SECONDS
            )
            error_text = normalize_text(str(error))[:EMBEDDING_ITEM_FAILURE_ERROR_MAX_LENGTH]
            records[expression.id] = {
                "expression_id": expression.id,
                "fingerprint": fingerprint,
                "embedding_profile_marker": profile.marker,
                "attempts": attempts,
                "first_failed_at": first_failed_at,
                "last_failed_at": now_text,
                "retry_after_timestamp": now_timestamp + retry_interval,
                "isolated": isolated,
                "last_error_type": type(error).__name__,
                "last_error": error_text,
            }
            if isolated:
                isolated_count += 1

        merged_records = [records[expression_id] for expression_id in sorted(records)]
        payload["embedding_failures"] = merged_records
        return merged_records, isolated_count

    async def upsert_expressions(
        self,
        *,
        index_path: str,
        expressions: Sequence[ExpressionVectorIndexUpsertItem],
        force_recluster: bool = False,
    ) -> ExpressionVectorIndexUpdateResult | None:
        """统一写入新增、回填或恢复的表达向量。

        初始构建期间仅维护可用的临时聚类；索引进入稳定态后，累计变化达到
        ``FULL_RECLUSTER_CHANGE_RATIO`` 才执行全量重聚类。
        """

        normalized_items: List[ExpressionVectorIndexUpsertItem] = []
        item_positions: Dict[int, int] = {}
        for expression in expressions:
            expression_id = int(expression.id)
            normalized_situation = normalize_text(expression.situation)
            normalized_style = normalize_text(expression.style)
            if expression_id <= 0 or not normalized_situation or not normalized_style:
                raise ValueError(
                    f"表达向量索引写入参数无效: id={expression.id}, "
                    f"situation={expression.situation!r}, style={expression.style!r}"
                )
            normalized_item = ExpressionVectorIndexUpsertItem(
                id=expression_id,
                situation=normalized_situation,
                style=normalized_style,
                count=int(expression.count),
                session_id=normalize_text(expression.session_id) or None,
                checked=bool(expression.checked),
                modified_by=normalize_text(expression.modified_by),
            )
            if expression_id in item_positions:
                normalized_items[item_positions[expression_id]] = normalized_item
            else:
                item_positions[expression_id] = len(normalized_items)
                normalized_items.append(normalized_item)

        if not normalized_items:
            return None

        resolved_index_path = resolve_project_path(index_path)
        embedding_session_id = normalize_text(normalized_items[0].session_id)
        current_profile = await self.get_current_embedding_profile(
            index_path=str(resolved_index_path),
            session_id=embedding_session_id,
        )
        profile_generation = self._profile_generation
        requested_count = len(normalized_items)
        normalized_items, next_vectors, embedding_failures = await self._embed_expression_items(
            items=normalized_items,
            profile=current_profile,
            session_id=embedding_session_id,
        )

        async with self._update_lock:
            return await run_sync_work(
                self._commit_expression_batch,
                resolved_index_path=resolved_index_path,
                normalized_items=normalized_items,
                next_vectors=next_vectors,
                embedding_failures=embedding_failures,
                current_profile=current_profile,
                profile_generation=profile_generation,
                requested_count=requested_count,
                force_recluster=force_recluster,
            )

    def _commit_expression_batch(
        self,
        *,
        resolved_index_path: Path,
        normalized_items: List[ExpressionVectorIndexUpsertItem],
        next_vectors: VectorMatrix,
        embedding_failures: List[Tuple[ExpressionVectorIndexUpsertItem, Exception]],
        current_profile: ExpressionEmbeddingProfile,
        profile_generation: int,
        requested_count: int,
        force_recluster: bool,
    ) -> ExpressionVectorIndexUpdateResult | None:
        """在工作线程中完成读库校验、索引合并、计算及发布；调用方全程持有写锁。"""
        if profile_generation != self._profile_generation:
            # 切换配置期间完成的旧模型请求交给新一轮补建重新处理。
            return None
        current_fingerprints = self._load_current_expression_fingerprints()
        current_items: List[ExpressionVectorIndexUpsertItem] = []
        current_vectors: List[np.ndarray] = []
        stale_result_ids: List[int] = []
        for item_index, expression in enumerate(normalized_items):
            current_fingerprint = current_fingerprints.get(expression.id)
            result_fingerprint = expression_fingerprint(
                expression.id,
                expression.situation,
                expression.style,
            )
            if current_fingerprint != result_fingerprint:
                stale_result_ids.append(expression.id)
                continue
            current_items.append(expression)
            current_vectors.append(next_vectors[item_index])
        normalized_items = current_items
        next_vectors = (
            np.vstack(current_vectors).astype(np.float32)
            if current_vectors
            else np.empty((0, current_profile.dimension), dtype=np.float32)
        )
        current_failures: List[tuple[ExpressionVectorIndexUpsertItem, Exception]] = []
        for expression, error in embedding_failures:
            if current_fingerprints.get(expression.id) != expression_fingerprint(
                expression.id,
                expression.situation,
                expression.style,
            ):
                stale_result_ids.append(expression.id)
                continue
            current_failures.append((expression, error))
        embedding_failures = current_failures
        if stale_result_ids:
            logger.info(
                f"表达向量结果在等待写锁期间已过期，已跳过: ids={stale_result_ids}"
            )
        index_state = self._load_mutable_index_state(
            index_path=resolved_index_path, current_fingerprints=current_fingerprints
        )
        payload = index_state.payload
        vectors_path = index_state.vectors_path
        raw_expressions = index_state.raw_expressions
        vector_by_expression_id = index_state.vector_by_expression_id
        previous_profile_cluster_centers = index_state.previous_profile_cluster_centers
        prior_changes_since_recluster = index_state.prior_changes_since_recluster
        prior_changed_expression_ids = index_state.prior_changed_expression_ids
        cluster_state = self._resolve_cluster_state(
            payload,
            profile_marker=current_profile.marker,
        )

        combined_failure_records = self._load_combined_embedding_failure_records(
            index_path=resolved_index_path,
            payload=payload,
        )
        payload["embedding_failures"] = [
            combined_failure_records[expression_id]
            for expression_id in sorted(combined_failure_records)
        ]

        _, isolated_count = self._merge_embedding_failure_records(
            payload=payload,
            profile=current_profile,
            current_fingerprints=current_fingerprints,
            successful_expression_ids={expression.id for expression in normalized_items},
            failures=embedding_failures,
        )
        failed_expression_ids = tuple(
            expression.id for expression, _ in embedding_failures
        )
        if embedding_failures:
            logger.warning(
                f"表达向量索引存在局部嵌入失败: requested={requested_count} "
                f"succeeded={len(normalized_items)} failed={len(embedding_failures)} "
                f"isolated={isolated_count} ids={list(failed_expression_ids)}"
            )

        # 没有新向量且不需要最终聚类时，只原子更新失败记录。
        # 向量文件没有变化，不必为一批全失败请求重写整个 NPZ。
        if not normalized_items and not force_recluster:
            if index_state.existing_payload:
                payload["updated_at"] = datetime.now().isoformat(timespec="seconds")
                published = _atomic_write_text(
                    resolved_index_path,
                    _dump_compact_json(payload),
                    publish=lambda temporary, path: self._publish_current_manifest(temporary, path, profile_generation),
                )
                if not published:
                    return None
                _remove_embedding_failures_file(resolved_index_path)
                self._publish_read_snapshot(resolved_index_path)
            elif embedding_failures:
                standalone_payload = {
                    "version": 1,
                    "updated_at": datetime.now().isoformat(timespec="seconds"),
                    "embedding_failures": payload["embedding_failures"],
                }
                published = _atomic_write_text(
                    _resolve_embedding_failures_path(resolved_index_path),
                    _dump_compact_json(standalone_payload),
                    publish=lambda temporary, path: self._publish_current_manifest(temporary, path, profile_generation),
                )
                if not published:
                    return None
            return ExpressionVectorIndexUpdateResult(
                batch_count=0,
                total_count=len(raw_expressions),
                changed_count=0,
                changes_since_recluster=prior_changes_since_recluster,
                reclustered=False,
                recluster_reason="",
                requested_count=requested_count,
                failed_count=len(embedding_failures),
                isolated_count=isolated_count,
                failed_expression_ids=failed_expression_ids,
            )

        stale_expression_ids = {
            int(raw_expression.get("id") or 0)
            for raw_expression in raw_expressions
            if int(raw_expression.get("id") or 0) > 0
            and not self._is_current_index_expression(raw_expression, current_fingerprints)
        }
        raw_expressions = [
            raw_expression
            for raw_expression in raw_expressions
            if self._is_current_index_expression(raw_expression, current_fingerprints)
        ]
        expression_positions = {
            int(raw_expression.get("id") or 0): index
            for index, raw_expression in enumerate(raw_expressions)
        }
        vector_by_expression_id = {
            expression_id: vector
            for expression_id, vector in vector_by_expression_id.items()
            if expression_id in expression_positions
        }
        if not normalized_items and not raw_expressions:
            if index_state.existing_payload:
                payload["updated_at"] = datetime.now().isoformat(timespec="seconds")
                published = _atomic_write_text(
                    resolved_index_path,
                    _dump_compact_json(payload),
                    publish=lambda temporary, path: self._publish_current_manifest(temporary, path, profile_generation),
                )
                if not published:
                    return None
                _remove_embedding_failures_file(resolved_index_path)
                self._publish_read_snapshot(resolved_index_path)
            elif embedding_failures:
                standalone_payload = {
                    "version": 1,
                    "updated_at": datetime.now().isoformat(timespec="seconds"),
                    "embedding_failures": payload["embedding_failures"],
                }
                published = _atomic_write_text(
                    _resolve_embedding_failures_path(resolved_index_path),
                    _dump_compact_json(standalone_payload),
                    publish=lambda temporary, path: self._publish_current_manifest(temporary, path, profile_generation),
                )
                if not published:
                    return None
            return ExpressionVectorIndexUpdateResult(
                batch_count=0,
                total_count=0,
                changed_count=0,
                changes_since_recluster=prior_changes_since_recluster,
                reclustered=False,
                recluster_reason="",
                requested_count=requested_count,
                failed_count=len(embedding_failures),
                isolated_count=isolated_count,
                failed_expression_ids=failed_expression_ids,
            )
        changed_expression_ids = stale_expression_ids | {
            expression.id for expression in normalized_items
        }
        for item_index, expression in enumerate(normalized_items):
            next_expression = self._build_index_expression_item(
                expression_id=expression.id,
                situation=expression.situation,
                style=expression.style,
                count=expression.count,
                session_id=expression.session_id,
                checked=expression.checked,
                modified_by=expression.modified_by,
                embedding_profile_marker=current_profile.marker,
                embedding_model=current_profile.model_name,
                embedding_dimension=current_profile.dimension,
                vector_index=0,
                cluster_id=0,
            )
            vector_by_expression_id[expression.id] = next_vectors[item_index].astype(np.float32)
            if expression.id in expression_positions:
                expression_index = expression_positions[expression.id]
                raw_expressions[expression_index] = next_expression
                continue
            expression_positions[expression.id] = len(raw_expressions)
            raw_expressions.append(next_expression)

        all_changed_expression_ids = (
            prior_changed_expression_ids | changed_expression_ids
        )
        changes_since_recluster = (
            prior_changes_since_recluster
            + len(changed_expression_ids - prior_changed_expression_ids)
        )
        can_update_incrementally = self._can_update_profiles_incrementally(
            raw_expressions=raw_expressions,
            vector_by_expression_id=vector_by_expression_id,
            previous_profile_cluster_centers=previous_profile_cluster_centers,
        )
        recluster_reason = self._resolve_recluster_reason(
            force_recluster=force_recluster,
            cluster_state=cluster_state,
            can_update_incrementally=can_update_incrementally,
            changes_since_recluster=changes_since_recluster,
            total_count=len(raw_expressions),
        )
        reclustered = bool(recluster_reason)
        if reclustered:
            profile_vectors, profile_cluster_centers, profile_metadata = self._rebuild_profile_arrays(
                raw_expressions=raw_expressions,
                vector_by_expression_id=vector_by_expression_id,
                previous_profile_cluster_centers=previous_profile_cluster_centers,
                reuse_previous_centers=True,
            )
            changes_since_recluster = 0
            all_changed_expression_ids = set()
        else:
            profile_vectors, profile_cluster_centers, profile_metadata = self._update_profile_arrays_incrementally(
                raw_expressions=raw_expressions,
                vector_by_expression_id=vector_by_expression_id,
                previous_profile_cluster_centers=previous_profile_cluster_centers,
                changed_expression_ids=changed_expression_ids,
            )

        now_text = datetime.now().isoformat(timespec="seconds")
        self._attach_space_metadata(profile_metadata, payload, current_profile)
        payload["version"] = VECTOR_INDEX_VERSION
        payload.setdefault("generated_at", now_text)
        payload["updated_at"] = now_text
        payload["embedding_model"] = current_profile.model_name
        payload["embedding_profile_marker"] = current_profile.marker
        payload["embedding_profile_version"] = EMBEDDING_PROFILE_VERSION
        payload["embedding_dimension"] = int(current_profile.dimension)
        payload["embedding_profile"] = _serialize_embedding_profile(current_profile)
        payload["embedding_profiles"] = profile_metadata
        payload["sample_count"] = len(raw_expressions)
        payload["clusters"] = self._build_cluster_summaries(raw_expressions)
        payload["expressions"] = raw_expressions
        previous_cluster_maintenance = payload.get("cluster_maintenance")
        previous_last_recluster_at = ""
        previous_last_recluster_sample_count = 0
        previous_stabilized_at = ""
        if isinstance(previous_cluster_maintenance, dict):
            previous_last_recluster_at = normalize_text(
                previous_cluster_maintenance.get("last_recluster_at")
            )
            previous_last_recluster_sample_count = int(
                previous_cluster_maintenance.get("last_recluster_sample_count") or 0
            )
            previous_stabilized_at = normalize_text(
                previous_cluster_maintenance.get("stabilized_at")
            )
        cluster_maintenance = {
            "state": cluster_state,
            "profile_marker": current_profile.marker,
            "changes_since_recluster": changes_since_recluster,
            "changed_expression_ids": sorted(all_changed_expression_ids),
            "change_ratio_threshold": FULL_RECLUSTER_CHANGE_RATIO,
            "last_recluster_at": now_text if reclustered else previous_last_recluster_at,
            "last_recluster_sample_count": (
                len(raw_expressions)
                if reclustered
                else previous_last_recluster_sample_count
            ),
        }
        if cluster_state == CLUSTER_STATE_STABLE:
            cluster_maintenance["stabilized_at"] = previous_stabilized_at or now_text
        payload["cluster_maintenance"] = cluster_maintenance

        if profile_generation != self._profile_generation:
            return None
        published_path = self._write_index_files(
            index_path=resolved_index_path,
            vectors_path=vectors_path,
            payload=payload,
            profile_vectors=profile_vectors,
            profile_cluster_centers=profile_cluster_centers,
            publish=lambda temporary, path: self._publish_current_manifest(temporary, path, profile_generation),
        )
        if published_path is None:
            return None
        _remove_embedding_failures_file(resolved_index_path)
        self._publish_read_snapshot(resolved_index_path)
        update_result = ExpressionVectorIndexUpdateResult(
            batch_count=len(normalized_items),
            total_count=len(raw_expressions),
            changed_count=len(changed_expression_ids),
            changes_since_recluster=changes_since_recluster,
            reclustered=reclustered,
            recluster_reason=recluster_reason,
            requested_count=requested_count,
            failed_count=len(embedding_failures),
            isolated_count=isolated_count,
            failed_expression_ids=failed_expression_ids,
        )
        logger.debug(
            f"表达向量索引批量同步完成: path={resolved_index_path} "
            f"requested={requested_count} succeeded={len(normalized_items)} "
            f"failed={len(embedding_failures)} total_count={len(raw_expressions)} "
            f"changed_count={len(changed_expression_ids)} "
            f"changes_since_recluster={changes_since_recluster} "
            f"reclustered={reclustered} reason={recluster_reason or 'not_due'} "
            f"profile={current_profile.marker[:12]}"
        )
        return update_result

    async def _finalize_bootstrap_if_ready(
        self,
        *,
        index_path: Path,
        profile: ExpressionEmbeddingProfile,
    ) -> bool:
        """在写锁内确认当前可计算项已追平，并将索引切换为稳定态。

        Returns:
            bool: 当前没有需要立即回填的表达时返回 True；若锁内复查发现了
                新的待回填项，则返回 False，由回填循环继续处理。
        """

        profile_generation = self._profile_generation
        async with self._update_lock:
            return await run_sync_work(
                self._finalize_bootstrap,
                index_path=index_path,
                profile=profile,
                profile_generation=profile_generation,
            )

    def _finalize_bootstrap(
        self,
        *,
        index_path: Path,
        profile: ExpressionEmbeddingProfile,
        profile_generation: int,
    ) -> bool:
        """在线程中完成追平检查和稳定化，包括向量加载、聚类、JSON 与文件发布。"""
        selection = self._load_history_backfill_items(index_path=index_path, profile=profile, batch_size=1)
        if selection.items:
            return False

        # 聚类成熟度只依赖索引 payload 的 cluster_maintenance 字段，不需要向量数据。
        # 索引已稳定时先短路返回，避免为了确认「无需处理」而付出深拷贝 payload 与
        # 加载向量阵列的代价——空转轮次会周期性地走到这里。
        current_payload = _load_index_payload(index_path)
        if current_payload is not None and (
            self._resolve_cluster_state(current_payload, profile_marker=profile.marker)
            == CLUSTER_STATE_STABLE
        ):
            return True

        current_fingerprints = self._load_current_expression_fingerprints()
        index_state = self._load_mutable_index_state(index_path=index_path, current_fingerprints=current_fingerprints)
        if not index_state.existing_payload:
            return True

        cluster_state = self._resolve_cluster_state(
            index_state.payload,
            profile_marker=profile.marker,
        )
        if cluster_state == CLUSTER_STATE_STABLE:
            return True

        raw_expressions = [
            raw_expression
            for raw_expression in index_state.raw_expressions
            if self._is_current_index_expression(raw_expression, current_fingerprints)
        ]
        expression_ids = {
            int(raw_expression.get("id") or 0)
            for raw_expression in raw_expressions
        }
        vector_by_expression_id = {
            expression_id: vector
            for expression_id, vector in index_state.vector_by_expression_id.items()
            if expression_id in expression_ids
        }
        current_profile_expression_ids = {
            int(raw_expression.get("id") or 0)
            for raw_expression in raw_expressions
            if normalize_text(raw_expression.get("embedding_profile_marker")) == profile.marker
        }
        missing_vector_ids = current_profile_expression_ids - vector_by_expression_id.keys()
        if missing_vector_ids:
            raise ValueError(
                f"表达向量索引稳定化时缺少向量: ids={sorted(missing_vector_ids)}"
            )
        if not current_profile_expression_ids:
            return True

        profile_vectors, profile_cluster_centers, profile_metadata = self._rebuild_profile_arrays(
            raw_expressions=raw_expressions,
            vector_by_expression_id=vector_by_expression_id,
            previous_profile_cluster_centers=index_state.previous_profile_cluster_centers,
            reuse_previous_centers=False,
        )
        now_text = datetime.now().isoformat(timespec="seconds")
        payload = index_state.payload
        self._attach_space_metadata(profile_metadata, payload, profile)
        payload["version"] = VECTOR_INDEX_VERSION
        payload.setdefault("generated_at", now_text)
        payload["updated_at"] = now_text
        payload["embedding_model"] = profile.model_name
        payload["embedding_profile_marker"] = profile.marker
        payload["embedding_profile_version"] = EMBEDDING_PROFILE_VERSION
        payload["embedding_dimension"] = int(profile.dimension)
        payload["embedding_profile"] = _serialize_embedding_profile(profile)
        payload["embedding_profiles"] = profile_metadata
        payload["sample_count"] = len(raw_expressions)
        payload["clusters"] = self._build_cluster_summaries(raw_expressions)
        payload["expressions"] = raw_expressions
        payload["cluster_maintenance"] = {
            "state": CLUSTER_STATE_STABLE,
            "profile_marker": profile.marker,
            "changes_since_recluster": 0,
            "changed_expression_ids": [],
            "change_ratio_threshold": FULL_RECLUSTER_CHANGE_RATIO,
            "last_recluster_at": now_text,
            "last_recluster_sample_count": len(raw_expressions),
            "stabilized_at": now_text,
        }
        if profile_generation != self._profile_generation:
            return False
        published_path = self._write_index_files(
            index_path=index_path,
            vectors_path=index_state.vectors_path,
            payload=payload,
            profile_vectors=profile_vectors,
            profile_cluster_centers=profile_cluster_centers,
            publish=lambda temporary, path: self._publish_current_manifest(temporary, path, profile_generation),
        )
        if published_path is None:
            return False
        _remove_embedding_failures_file(index_path)
        self._publish_read_snapshot(index_path)
        logger.info(
            f"表达向量索引首次追平，已切换为稳定聚类: index={index_path} "
            f"profile={profile.marker[:12]} count={len(raw_expressions)}"
        )
        return True

    def ensure_history_backfill_task(
        self,
        *,
        index_path: str,
        force: bool = False,
    ) -> None:
        """确保历史表达向量补建后台任务正在运行。"""

        if self._history_backfill_task is not None and not self._history_backfill_task.done():
            return

        now = time.monotonic()
        if not force and now - self._history_backfill_last_empty_at < HISTORY_BACKFILL_EMPTY_SCAN_INTERVAL_SECONDS:
            return
        if not force and now - self._history_backfill_last_failure_at < HISTORY_BACKFILL_FAILURE_RETRY_INTERVAL_SECONDS:
            return

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            logger.debug("表达向量历史补建未启动：当前没有运行中的事件循环")
            return

        task = loop.create_task(
            self._run_history_backfill_loop(
                index_path=index_path,
            )
        )
        self._history_backfill_task = task
        task.add_done_callback(self._handle_history_backfill_done)
        logger.info(
            f"表达向量历史补建任务已启动: index={resolve_project_path(index_path)} "
            f"batch_size={HISTORY_BACKFILL_BATCH_SIZE}"
        )

    def _handle_history_backfill_done(self, task: asyncio.Task[None]) -> None:
        """清理历史表达向量补建任务状态。"""

        if self._history_backfill_task is task:
            self._history_backfill_task = None
        if task.cancelled():
            logger.debug("表达向量历史补建任务已取消")
            return
        try:
            task.result()
        except Exception as exc:
            self._history_backfill_last_failure_at = time.monotonic()
            self._history_backfill_error = str(exc)
            logger.exception("表达向量历史补建任务异常退出")
        else:
            self._history_backfill_last_failure_at = 0.0
            self._history_backfill_error = ""
        if self._history_backfill_wakeup.is_set() and self._history_backfill_index_path is not None:
            from src.config.config import global_config

            # 旧配置的在途请求失败时，仍立即处理已经收到的新配置通知。
            if global_config.expression.use_vector_expression:
                self._history_backfill_last_empty_at = 0.0
                self._history_backfill_last_failure_at = 0.0
                self.ensure_history_backfill_task(index_path=self._history_backfill_index_path, force=True)

    @staticmethod
    def _calculate_history_backfill_interval(
        *,
        elapsed_seconds: float,
        min_interval_seconds: float,
        max_interval_seconds: float,
        interval_speed_ratio: float,
    ) -> float:
        """根据上一批耗时计算下一批间隔。"""

        min_interval = max(0.0, float(min_interval_seconds))
        max_interval = max(min_interval, float(max_interval_seconds))
        ratio = max(0.0, float(interval_speed_ratio))
        dynamic_interval = max(min_interval, float(elapsed_seconds) * ratio)
        return min(max_interval, dynamic_interval)

    async def _run_history_backfill_loop(
        self,
        *,
        index_path: str,
    ) -> None:
        """分批补建历史表达向量；每批结束后按耗时自适应等待。"""

        resolved_index_path = resolve_project_path(index_path)
        effective_batch_size = HISTORY_BACKFILL_BATCH_SIZE
        while True:
            self._history_backfill_wakeup.clear()
            resolved_index_path = resolve_project_path(self._history_backfill_index_path or index_path)
            from src.config.config import global_config

            if not global_config.expression.use_vector_expression:
                logger.info("表达向量历史补建已停止：当前表达选择模式不是向量模式")
                return

            batch_started_at = time.monotonic()
            current_profile = await self.get_current_embedding_profile(index_path=str(resolved_index_path))
            profile_generation = self._profile_generation
            selection = await asyncio.to_thread(
                self._load_history_backfill_items,
                index_path=resolved_index_path,
                profile=current_profile,
                batch_size=effective_batch_size,
            )
            if profile_generation != self._profile_generation:
                continue
            pending_items = selection.items
            if not pending_items:
                finalized = await self._finalize_bootstrap_if_ready(
                    index_path=resolved_index_path,
                    profile=current_profile,
                )
                if not finalized:
                    continue
                if self._history_backfill_wakeup.is_set():
                    continue
                self._history_backfill_last_empty_at = time.monotonic()
                logger.debug(
                    f"表达向量历史补建已完成当前可用项: index={resolved_index_path} "
                    f"profile={current_profile.marker[:12]} deferred={selection.deferred_count} "
                    f"isolated={selection.isolated_count}"
                )
                return

            update_result = await self.upsert_expressions(
                index_path=str(resolved_index_path),
                expressions=pending_items,
            )
            elapsed_seconds = time.monotonic() - batch_started_at
            interval_seconds = self._calculate_history_backfill_interval(
                elapsed_seconds=elapsed_seconds,
                min_interval_seconds=HISTORY_BACKFILL_MIN_INTERVAL_SECONDS,
                max_interval_seconds=HISTORY_BACKFILL_MAX_INTERVAL_SECONDS,
                interval_speed_ratio=HISTORY_BACKFILL_INTERVAL_SPEED_RATIO,
            )
            logger.info(
                f"表达向量历史补建批次完成: batch_count={len(pending_items)} "
                f"success_count={update_result.batch_count if update_result else 0} "
                f"failed_count={update_result.failed_count if update_result else 0} "
                f"reclustered={bool(update_result and update_result.reclustered)} "
                f"耗时={elapsed_seconds:.2f}s 下批间隔={interval_seconds:.2f}s"
            )
            if interval_seconds > 0:
                try:
                    await asyncio.wait_for(self._history_backfill_wakeup.wait(), timeout=interval_seconds)
                except asyncio.TimeoutError:
                    pass

    async def select_candidates(
        self,
        *,
        index_path: str,
        session_id: str,
        query_text: str,
        scoped_candidates: Sequence[dict[str, Any]],
        candidate_pool_size: int,
        cluster_pool_size: int,
    ) -> List[dict[str, Any]]:
        """从当前聊天流候选中召回最贴近 query 的表达方式。"""

        normalized_query = normalize_text(query_text)
        if not normalized_query:
            logger.info("表达向量召回已跳过：query 为空")
            return []

        resolved_index_path = resolve_project_path(index_path)
        snapshot = self._snapshot_for_read(resolved_index_path)
        if snapshot is None:
            snapshot = await asyncio.to_thread(self._load_snapshot, resolved_index_path)
        if snapshot is None:
            return []

        current_profile = await self.get_current_embedding_profile(
            index_path=index_path,
            session_id=session_id,
        )
        profile_vectors = snapshot.profile_vectors.get(current_profile.marker)
        profile_cluster_centers = snapshot.profile_cluster_centers.get(current_profile.marker)
        if profile_vectors is None or profile_cluster_centers is None:
            logger.info(
                f"表达向量召回已跳过：索引缺少当前 embedding profile "
                f"marker={current_profile.marker[:12]} model={current_profile.model_name}"
            )
            return []

        indexed_candidates = await asyncio.to_thread(
            self._filter_indexed_expressions, snapshot, scoped_candidates, current_profile,
        )
        if len(indexed_candidates) < 10:
            logger.info(
                f"表达向量召回已跳过：当前 profile 范围内可用索引候选不足 "
                f"count={len(indexed_candidates)} marker={current_profile.marker[:12]}"
            )
            return []

        from src.services.embedding_service import EmbeddingServiceClient

        embedding_client = EmbeddingServiceClient(
            task_name="embedding",
            request_type="expression.selection.vector_query",
            session_id=session_id,
        )
        query_result = await embedding_client.embed_text(normalized_query, session_id=session_id)
        self._validate_embedding_result_profile(query_result, current_profile, usage="表达向量 query")
        return await asyncio.to_thread(
            self._score_indexed_candidates,
            indexed_candidates=indexed_candidates, query_embedding=query_result.embedding,
            profile_vectors=profile_vectors, profile_cluster_centers=profile_cluster_centers,
            candidate_pool_size=candidate_pool_size, cluster_pool_size=cluster_pool_size,
        )

    def _score_indexed_candidates(
        self, *, indexed_candidates: Sequence[IndexedExpression], query_embedding: Sequence[float],
        profile_vectors: VectorMatrix, profile_cluster_centers: VectorMatrix,
        candidate_pool_size: int, cluster_pool_size: int,
    ) -> List[dict[str, Any]]:
        """工作线程内完成映射页读取、向量打分及 MMR，避免同步计算占住主循环。"""
        query_vector = np.array(query_embedding, dtype=np.float32).reshape(1, -1)
        query_vector = l2_normalize(query_vector)[0]
        if query_vector.shape[0] != profile_vectors.shape[1]:
            raise ValueError(
                f"表达向量 query 维度与当前 profile 索引不一致: "
                f"query={query_vector.shape[0]}, index={profile_vectors.shape[1]}"
            )

        cluster_scores = profile_cluster_centers @ query_vector
        ordered_cluster_ids = [int(index) for index in np.argsort(cluster_scores)[::-1]]
        effective_cluster_pool = max(1, int(cluster_pool_size))
        effective_limit = max(1, min(VECTOR_CANDIDATE_HARD_LIMIT, int(candidate_pool_size)))
        indexed_by_cluster: Dict[int, List[IndexedExpression]] = {}
        for candidate in indexed_candidates:
            indexed_by_cluster.setdefault(candidate.cluster_id, []).append(candidate)

        selected_cluster_ids: List[int] = []
        pool_candidates: List[IndexedExpression] = []
        for cluster_id in ordered_cluster_ids:
            cluster_members = indexed_by_cluster.get(cluster_id)
            if not cluster_members:
                continue
            selected_cluster_ids.append(cluster_id)
            pool_candidates.extend(cluster_members)
            if len(selected_cluster_ids) >= effective_cluster_pool and len(pool_candidates) >= effective_limit:
                break

        if not pool_candidates:
            return []

        unit_scores = profile_vectors @ query_vector
        scored_candidates: List[dict[str, Any]] = []
        total_weight = VECTOR_ITEM_WEIGHT + VECTOR_CLUSTER_WEIGHT
        for candidate in pool_candidates:
            item_similarity = float(unit_scores[candidate.index])
            cluster_similarity = float(cluster_scores[candidate.cluster_id])
            score = (
                item_similarity * VECTOR_ITEM_WEIGHT
                + cluster_similarity * VECTOR_CLUSTER_WEIGHT
            ) / total_weight
            scored_candidates.append(
                {
                    "id": candidate.id,
                    "situation": candidate.situation,
                    "style": candidate.style,
                    "count": candidate.count,
                    "selector_score": round(float(score), 4),
                    "item_similarity": round(item_similarity, 4),
                    "cluster_similarity": round(cluster_similarity, 4),
                    "cluster_id": candidate.cluster_id,
                    "vector_index": candidate.index,
                    "score": float(score),
                }
            )

        selected_matches = self._select_by_mmr(scored_candidates, profile_vectors, limit=effective_limit)
        selected_matches.sort(key=lambda item: float(item["score"]), reverse=True)
        for match in selected_matches:
            match.pop("score", None)
            match.pop("vector_index", None)
        return selected_matches


expression_vector_index = ExpressionVectorIndex()
