"""在停机副本上构建或校验话题快照，无需启动机器人或加载 FAISS 检索索引。"""

from contextlib import ExitStack, closing
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Dict, Optional, Tuple
import hashlib
import json
import re
import sqlite3

from scipy.sparse import csr_matrix, load_npz
import numpy as np

from src.A_memorix.core.retrieval import topic_graph_workspace
from src.A_memorix.core.retrieval.topic_graph_retriever import GraphSnapshot, TopicGraphConfig, TopicImportanceSolver
from src.A_memorix.core.retrieval.topic_graph_snapshot import TopicGraphSnapshot
from src.A_memorix.core.storage import GraphStore, MetadataStore, VectorStore
from src.A_memorix.core.storage.packed_hashes import PackedHashSet
from src.A_memorix.core.storage.vector_metadata import read_vector_metadata


def _read_pool(directory: Path, fingerprint: Optional[Dict[str, Any]], *, compact: bool) -> VectorStore:
    """只读已提交的 V2 成对文件。普通 load 会尝试处理未完成事务、迁移旧数据和修复索引。"""
    path = directory / "vectors_metadata.json"
    meta = read_vector_metadata(path)
    if meta.get("schema_version") != 2 or meta.get("vector_norm") != "l2":
        raise ValueError(f"离线快照需要已完成迁移的 V2 归一化向量池，位置为 {directory}")
    dimension = meta["dimension"]
    if type(dimension) is not int or dimension <= 0:
        raise ValueError(f"向量池维度无效，位置为 {directory}")
    pool = VectorStore(dimension=dimension, data_dir=directory, index_cache_mib=1 if compact else 0)
    if pool._append_journal_path.exists() or pool._compaction_journal_path.exists():
        raise RuntimeError(f"向量池有未完成的事务，请先由原实例恢复并正常停机，位置为 {directory}")
    vector_bytes, id_bytes = pool._vector_pair_sizes_unlocked()
    pool._validate_or_migrate_vector_metadata_unlocked(
        path,
        meta,
        vector_bytes=vector_bytes,
        id_bytes=id_bytes,
        expected_embedding_fingerprint=fingerprint,
    )
    pool._bin_count = id_bytes // 8
    pool._known_hashes = PackedHashSet.build(meta["known_hashes"]) if compact else set(meta["known_hashes"])
    pool._deleted_ids = set(meta["deleted_ids"])
    pool._invalidate_id_map()
    return pool


def _read_graph(metadata_path: Path, matrix_path: Path) -> GraphSnapshot:
    # 话题求解只依赖节点顺序和邻接矩阵。跳过旧图边映射的 SQLite 初始化和修复。
    with metadata_path.open(encoding="utf-8") as stream:
        meta = json.load(stream)
    names = meta["nodes"]
    shape = (len(names), len(names))
    if matrix_path.is_file():
        with matrix_path.open("rb") as stream:
            matrix = load_npz(stream).tocsr()
        if matrix.shape != shape:
            raise ValueError("图节点数与邻接矩阵维度不一致")
        matrix.check_format(full_check=True)
    elif meta.get("has_adjacency"):
        raise FileNotFoundError(matrix_path)
    else:
        matrix = csr_matrix(shape, dtype=np.float32)
    return GraphSnapshot(names, matrix, 0, 0)


def _stamp(path: Path) -> Optional[Tuple[int, int, int]]:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_ino, stat.st_size, stat.st_mtime_ns


def run_snapshot(
    data_dir: Path,
    *,
    build: bool,
    dual: bool,
    window_size: int = 20,
    max_matrix_mib: Optional[int] = None,
    scratch_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """校验模式只调用快照读取器。未命中时明确报错，绝不在校验机上启动全量求解。"""
    if window_size < 1:
        raise ValueError("消息窗口必须大于零")
    if scratch_dir is not None:
        if not build:
            raise ValueError("仅构建话题快照时可指定临时矩阵目录")
        if not scratch_dir.is_dir():
            raise NotADirectoryError(scratch_dir)
    metadata = MetadataStore(data_dir=data_dir / "metadata")
    db = metadata.get_db_path()
    destination = db.with_name(db.name + ".topic-index.npz")
    if not build and not destination.is_file():
        raise FileNotFoundError(destination)
    # immutable 适用于已停机且无待回放日志的副本，避免只读校验创建 WAL 共享文件。
    journals = [db.with_name(db.name + ext) for ext in ("-wal", "-journal")]
    if any(path.exists() and path.stat().st_size for path in journals):
        raise RuntimeError("元数据库仍有写入日志，请使用正常停机后已完成检查点的数据副本")
    vectors = data_dir / "vectors"
    active = vectors / "active.json"
    active_stamp = _stamp(active)
    space_id = ""
    if active_stamp is not None:
        with active.open(encoding="utf-8") as stream:
            space_id = json.load(stream)["space_id"]
        if not isinstance(space_id, str) or not re.fullmatch(r"[0-9a-f]{64}", space_id):
            raise ValueError("活动向量空间标识无效")
        vectors = vectors / "spaces" / space_id
    graph_dir = data_dir / "graph"
    graph_metadata, adjacency, _ = GraphStore._resolve_snapshot_paths(graph_dir)
    sources = [db, *journals, graph_dir / "graph_snapshot.json", graph_metadata, adjacency]
    if space_id:
        sources.append(vectors / "space.json")
    directories = [vectors / "paragraph", vectors / "graph"] if dual else [vectors]
    if dual:
        sources.append(vectors / "dual_ready.json")
    for directory in directories:
        sources.extend(
            directory / name
            for name in (
                "vectors_metadata.json",
                "vectors.bin",
                "vectors_ids.bin",
                "vectors_append.json",
                "vectors_compaction.json",
            )
        )
    before = [_stamp(path) for path in sources]

    def check_sources() -> None:
        if _stamp(active) != active_stamp or before != [_stamp(path) for path in sources]:
            raise RuntimeError("离线任务执行期间数据发生变化，请重新获取一致的停机副本")

    with ExitStack() as stack:
        conn = stack.enter_context(closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)))
        conn.row_factory = sqlite3.Row
        metadata._conn = conn
        count = conn.execute("SELECT COUNT(*) FROM paragraphs WHERE is_deleted IS NULL OR is_deleted = 0").fetchone()[0]
        space_fingerprint = None
        if space_id:
            with (vectors / "space.json").open(encoding="utf-8") as stream:
                space = json.load(stream)
            space_fingerprint = space["embedding_fingerprint"]
            # 与 MemoryVectorSpaceService.space_id 使用相同的目录编码，不初始化运行时服务。
            model_hash = space_fingerprint["hash"]
            if space["space_id"] != space_id or hashlib.sha256(model_hash.encode()).hexdigest() != space_id:
                raise ValueError("活动向量空间与模型指纹不一致")
        if dual:
            with (vectors / "dual_ready.json").open(encoding="utf-8") as stream:
                manifest = json.load(stream)
            fingerprint = manifest.get("embedding_fingerprint")
            if manifest.get("status") != "ready" or not isinstance(fingerprint, dict) or not fingerprint.get("hash"):
                raise ValueError("双池未就绪或缺少模型指纹")
            if space_fingerprint is not None and fingerprint["hash"] != space_fingerprint["hash"]:
                raise ValueError("双池就绪清单与活动向量空间的模型指纹不一致")
            paragraphs = _read_pool(directories[0], fingerprint, compact=True)
            graph_vectors = _read_pool(directories[1], fingerprint, compact=False)
            if paragraphs.dimension != graph_vectors.dimension or manifest["dimension"] != paragraphs.dimension:
                raise ValueError("双池维度与就绪清单不一致")
        else:
            paragraphs = graph_vectors = _read_pool(vectors, space_fingerprint, compact=True)
        matrix_bytes = count * paragraphs.dimension * 4
        if build and max_matrix_mib is not None and matrix_bytes > max_matrix_mib * 1024**2:
            raise ValueError(f"段落 FP32 矩阵预计为 {matrix_bytes / 1024**2:.2f} MiB，超过指定预算，未启动求解")
        graph = _read_graph(graph_metadata, adjacency)
        solver = TopicImportanceSolver(TopicGraphConfig(max_recent_messages=window_size, topic_index_snapshot=True))
        snapshot = TopicGraphSnapshot(
            paragraphs=paragraphs,
            graph_vectors=graph_vectors,
            graph=graph,
            metadata=metadata,
            solver=solver,
        )
        if build:
            # 在元数据库同一文件系统上暂存，回读校验失败时保留原来可用的快照。
            staging = stack.enter_context(TemporaryDirectory(prefix=".topic-build-", dir=db.parent))
            snapshot.path = Path(staging) / destination.name
            index = solver.build_index(
                paragraph_vector_store=paragraphs,
                graph_vector_store=graph_vectors,
                graph_snapshot=graph,
                metadata_store=metadata,
                cache_key=(),
                vector_buffer=partial(topic_graph_workspace.scratch_matrix, scratch_dir) if scratch_dir else None,
            )
            check_sources()
            if not snapshot.save(index):
                raise RuntimeError("输入不稳定，未发布快照")
            del index
        restored = snapshot.load(())
        check_sources()
        if restored is None:
            raise ValueError("快照损坏或与输入、运行环境、求解配置不一致，无法复用")
        if build:
            snapshot.path.replace(destination)
        return {
            "action": "build" if build else "verify",
            "verified": True,
            "path": str(destination),
            "paragraphs": count,
            "topics": restored.topic_count,
            "dimension": paragraphs.dimension,
            "matrix_mib": round(matrix_bytes / 1024**2, 2),
            "snapshot_bytes": destination.stat().st_size,
        }
