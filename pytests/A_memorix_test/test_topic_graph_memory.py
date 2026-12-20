from array import array
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from typing import List, Tuple
from unittest.mock import Mock
from weakref import ref

from scipy.sparse import csr_matrix
import faiss
import numpy as np
import pytest
import sqlite3

from src.A_memorix.core.retrieval import topic_graph_workspace
from src.A_memorix.core.retrieval.topic_graph_retriever import (
    TopicGraphRetriever,
    TopicImportanceIndex,
    TopicImportanceSolver,
    _ParagraphFeatures,
    _ParagraphPositions,
    _ParagraphRelationRows,
    _TopicScoreRows,
    _TopicScoreUpdate,
    _compute_csls_item_bias,
    _compute_temporal_freshness,
    _extend_paragraph_positions,
    _l2_normalize_rows,
    _mapped_score_spread,
    _normalize_topic_columns,
    _paragraph_positions,
    _paragraph_query_seeds,
    _probe_cooccurrence_masks,
    _project_aligned_paragraphs,
    _rank_paragraph_scores,
    _share_grounding,
    _soft_assign_inplace,
    _valid_vector_mean,
)
from src.A_memorix.core.storage.graph_store import GraphStore
from src.A_memorix.core.storage.metadata_store import MetadataStore
from src.A_memorix.core.storage.vector_store import VectorStore
from src.A_memorix.core.utils.matcher import AhoCorasick


@pytest.mark.parametrize("length", [0, 1, 64, 65, 4096, 4097, 8203])
def test_grounded_paragraph_intersection_matches_sets(length: int) -> None:
    start = 2**32
    left = array("q", range(start, start + length * 2, 2))
    right = array("q", range(start + 1, start + length * 2 + 4, 2))
    for row in (None, start - 4, start, start + length * 2 - 2, start + length * 2 + 4):
        other = right if row is None else array("q", sorted([*right, row, row]))
        expected = not set(left).isdisjoint(other)
        assert _share_grounding(left, other) is expected
        assert _share_grounding(other, left) is expected


def test_grounded_paragraph_intersection_with_very_different_lengths() -> None:
    many = array("i", range(0, 10000, 2))
    assert _share_grounding(many, array("i", [1, 3, 9998]))
    assert not _share_grounding(array("i", [1, 9999]), many)


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("mapped", [False, True])
def test_entity_neighbors_match_flat_ip_including_ties(
    monkeypatch: pytest.MonkeyPatch,
    partial: bool,
    mapped: bool,
    tmp_path: Path,
) -> None:
    count = 85
    vectors = np.random.default_rng(92).standard_normal((count, 32), dtype=np.float32)
    vectors[::3] = vectors[1]
    faiss.normalize_L2(vectors)
    valid = np.ones(count, dtype=bool)
    if partial:
        valid[::4] = False
    knn = faiss.knn
    calls = []

    def compare(query, database, k, *, metric):
        assert query is database and metric == faiss.METRIC_INNER_PRODUCT
        assert np.shares_memory(query, vectors) == (not partial)
        reference = faiss.IndexFlatIP(vectors.shape[1])
        reference.add(vectors[valid])
        expected = reference.search(vectors[valid], k)
        actual = knn(query, database, k, metric=metric)
        assert [a.tobytes() for a in actual] == [a.tobytes() for a in expected]
        calls.append(k)
        return actual

    monkeypatch.setattr(faiss, "knn", compare)
    monkeypatch.setattr(VectorStore, "REPLAY_BUFFER_BYTES", 1024)
    allocated = []

    def allocate(shape: Tuple[int, int]) -> np.ndarray:
        allocated.append(shape)
        return topic_graph_workspace.scratch_matrix(tmp_path, shape)

    solver = TopicImportanceSolver()
    solver._build_augmented_graph(
        raw_adj=csr_matrix((count, count), dtype=np.float32),
        node_names=[str(i) for i in range(count)],
        node_vectors=vectors,
        node_has_vector=valid,
        node_csls_bias=np.zeros(count, dtype=np.float32),
        node_grounded_paragraphs=[array("i") for _ in range(count)],
        vector_buffer=allocate if mapped else None,
    )
    assert calls == [solver.config.synonym_top_k + 1]
    assert allocated == ([(int(valid.sum()), 32)] if mapped and partial else [])
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("shift", [False, True])
@pytest.mark.parametrize("edges", [False, True])
@pytest.mark.parametrize("links", [False, True])
def test_mapped_entity_smoothing_reuses_neighbor_buffer_and_preserves_order(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    shift: bool,
    edges: bool,
    links: bool,
) -> None:
    rng = np.random.default_rng(306)
    count, dimension = 773, 32
    paragraphs = rng.standard_normal((count, dimension), dtype=np.float32)
    nodes = paragraphs.copy()
    if shift:
        nodes[:, 0] -= 7
    nodes[::9] = 0
    paragraphs[::7] = 0
    p, pv = _l2_normalize_rows(paragraphs)
    e, ev = _l2_normalize_rows(nodes)
    rows = np.tile(np.arange(count), 3)
    cols = rng.integers(0, count, size=len(rows))
    matrix = csr_matrix((rng.random(len(rows), dtype=np.float32), (rows, cols)), shape=(count, count))
    empty = csr_matrix(matrix.shape, dtype=np.float32)
    solver = TopicImportanceSolver()
    compute = partial(
        solver._compute_graph_smoothed_representations,
        paragraph_vectors=p,
        paragraph_has_vector=pv,
        node_vectors=e,
        node_has_vector=ev,
        raw_pn=matrix if links else empty,
        norm_propagation=matrix if edges else empty,
        dimension=dimension,
    )
    expected, original = compute()
    monkeypatch.setattr(VectorStore, "REPLAY_BUFFER_BYTES", 1024)
    allocated = []

    def allocate(shape: Tuple[int, int]) -> np.ndarray:
        allocated.append(shape)
        return topic_graph_workspace.scratch_matrix(tmp_path, shape)

    actual, mapped = compute(vector_buffer=allocate)
    assert allocated == [(count, dimension)] * (1 + int(edges or (links and shift)))
    assert actual.tobytes() == expected.tobytes()
    assert mapped.node_context.tobytes() == original.node_context.tobytes()
    assert mapped.materialize().tobytes() == original.materialize().tobytes()
    del actual, mapped
    assert not list(tmp_path.iterdir())


def test_freshness_keeps_global_ranks_and_exact_float32_rounding_across_blocks() -> None:
    rng = np.random.default_rng(280)
    times = rng.integers(-1, 420, 131075).astype(np.float64)
    times[::1024] = np.nan
    valid = times > 0
    first, last = np.min(times[valid]), np.max(times[valid])
    span = np.clip((times - first) / (last - first), 0.0, 1.0)
    ranks = np.empty(times.size, dtype=np.float32)
    ranks[np.argsort(times)] = np.linspace(0.0, 1.0, num=times.size, dtype=np.float32)
    blended = 0.5 * span.astype(np.float32) + 0.5 * ranks
    strength = 0.27 * (float(last - first) / 600.0)
    expected = np.where(valid, (1.0 - strength) + strength * blended, 1.0 - 0.5 * strength)
    assert _compute_temporal_freshness(times, 0.27).tobytes() == expected.astype(np.float32).tobytes()


@pytest.mark.parametrize("extra", [0, 1, 22, 23])
def test_score_projection_preserves_old_reader_and_checks_spare_capacity(extra: int) -> None:
    rng = np.random.default_rng(247)
    rows = _TopicScoreRows.allocate(100, 5, 0.22)
    rng.random(rows.values.shape, dtype=np.float32, out=rows.values)
    original = rows.values.copy()
    factors = rng.random(100, dtype=np.float32) + 0.5
    added = rng.random((extra, 5), dtype=np.float32)
    expected = np.vstack([np.clip(original * factors[:, None], 0.0, 1.0), added])
    plan = _TopicScoreUpdate(ref(rows), rows.buffer, factors, added, 0.22)
    separate = plan.finish()
    assert not np.shares_memory(rows.values, separate.values)
    assert rows.values.tobytes() == original.tobytes()
    assert separate.values.tobytes() == expected.tobytes()
    del rows
    result = plan.finish()
    assert (result.buffer is plan.buffer) == (extra <= 22)
    assert result.values.tobytes() == expected.tobytes()


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("ties", [False, True])
def test_candidate_ranking_matches_full_sort_including_boundary_ties(scoped: bool, ties: bool) -> None:
    rng = np.random.default_rng(28)
    size = 8197
    rows = np.sort(rng.choice(size, 171, replace=False)) if scoped else None
    scores = np.zeros(size if rows is None else len(rows), dtype=np.float32)
    active = rng.choice(len(scores), 83, replace=False)
    scores[active] = rng.uniform(0.01, 0.75, len(active))
    scores[active[:5]] = [0.98, 0.95, 0.94, 0.94 if ties else 0.93, 0.12]
    full = np.zeros(size, dtype=np.float32)
    if rows is None:
        full[:] = scores
    else:
        full[rows] = scores
    for threshold in [0.12, float(np.float32(0.12)) + 1e-12, 0.99, 1e-50]:
        for top_k in [1, 3, 17, 170]:
            expected = [int(i) for i in np.argsort(-full) if float(full[i]) >= threshold][:top_k]
            actual = _rank_paragraph_scores(scores, rows, size, threshold, top_k)
            assert (actual if rows is None else rows[actual].tolist()) == expected
    if not scoped:
        assert _rank_paragraph_scores(scores, None, size, 0.0, 90) == np.argsort(-scores)[:90].tolist()
        dense = rng.random(size, dtype=np.float32)
        assert _rank_paragraph_scores(dense, None, size, 0.05, 20) == np.argsort(-dense)[:20].tolist()


def test_paragraph_positions_resolve_collisions_and_share_only_immutable_rows() -> None:
    keys = [f"key-{i}" for i in range(4096)]
    # 4096 行对应 8192 个槽，挑出一对一定会冲突的不同键。
    slots = {}
    for i in range(8193):
        candidate = f"collision-{i}"
        slot = hash(candidate) & 8191
        if slot in slots:
            keys[:2] = [slots[slot], candidate]
            break
        slots[slot] = candidate
    positions = _paragraph_positions(keys, compact=True)
    assert isinstance(positions, _ParagraphPositions)
    assert all(positions[key] == i for i, key in enumerate(keys))
    assert positions.get("absent") is None
    assert _extend_paragraph_positions(positions, [], len(keys)) is positions
    first = _extend_paragraph_positions(positions, ["first"], len(keys))
    second = _extend_paragraph_positions(first, ["second"], len(keys) + 1)
    assert isinstance(first, _ParagraphPositions) and isinstance(second, _ParagraphPositions)
    assert second.slots is first.slots is positions.slots
    assert "first" not in positions and "second" not in first
    assert second.as_dict() == {key: i for i, key in enumerate([*keys, "first", "second"])}
    assert isinstance(_paragraph_positions(keys, compact=False), dict)
    duplicate = _paragraph_positions([*keys, keys[0]], compact=True)
    assert isinstance(duplicate, dict) and duplicate[keys[0]] == len(keys)

    index = object.__new__(TopicImportanceIndex)
    index._paragraph_hashes = positions.keys_by_row
    index._paragraph_positions = positions
    np.testing.assert_array_equal(index._narrow_scope_rows({keys[-1], "absent", keys[2]}), [2, len(keys) - 1])
    assert index._narrow_scope_rows(set(keys)) is None
    public_keys = index.paragraph_hashes
    public_map = index.paragraph_hash_to_idx
    public_keys[0] = "changed"
    public_map["extra"] = 2
    assert index.paragraph_hashes is public_keys and index.paragraph_hash_to_idx is public_map
    assert index._paragraph_positions["extra"] == 2 and index._paragraph_hashes[0] == "changed"
    assert positions.keys_by_row[0] == keys[0] and "extra" not in positions
    assert index._narrow_scope_rows({keys[0]}) is None


def test_timeline_shares_only_matching_strings_and_preserves_visibility(tmp_path: Path) -> None:
    store = MetadataStore()
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    store._conn = db
    vectors = VectorStore(dimension=4, data_dir=tmp_path)
    keys = [f"{i:032x}" for i in range(4)]
    vectors.add(np.eye(3, 4, dtype=np.float32), keys[:3])
    vectors.delete([keys[1]])
    try:
        db.execute(
            "CREATE TABLE paragraphs(hash TEXT PRIMARY KEY, event_time_end REAL, event_time REAL, "
            "updated_at REAL, created_at REAL, is_deleted INTEGER)"
        )
        db.executemany(
            "INSERT INTO paragraphs VALUES(?, NULL, ?, NULL, NULL, ?)",
            [(keys[i], i, int(i == 2)) for i in (2, 1, 3, 0)],
        )
        references = vectors.snapshot_hash_references()
        seen, times, deleted = TopicImportanceSolver._paragraph_timeline(store, hash_references=references)
        assert not deleted and seen == [keys[0], keys[1], keys[3]]
        assert isinstance(references, dict)
        assert seen[0] is references[keys[0]]
        np.testing.assert_array_equal(times, [0, 1, 3])
        assert keys[1] not in vectors and keys[3] not in vectors
        vectors.clear()
        assert vectors.snapshot_hash_references() == {}
        assert seen == [keys[0], keys[1], keys[3]]
    finally:
        store.close()


@pytest.mark.parametrize("threshold", [1, 1000])
def test_batch_literal_matcher_preserves_order_counts_and_additions(threshold: int) -> None:
    patterns = ["", "北", "北京", "京", "北京大学", "大学", "北京", "大学生", "生", "🙂", "🙂🙂", "a", "aa"]
    message = "北京大学生🙂🙂🙂aaa北京"
    expected = AhoCorasick(native_min_patterns=threshold)
    for pattern in patterns:
        expected.add_pattern(pattern)
    expected.build()
    batch = AhoCorasick.from_patterns(iter(patterns), native_min_patterns=threshold)
    assert batch.patterns == expected.patterns
    assert batch.search(message) == expected.search(message)
    assert list(batch.find_all(message).items()) == list(expected.find_all(message).items())
    if expected._native_matcher is not None:
        assert batch._native_matcher is not None and batch.next_states == [{}]
    for matcher in (batch, expected):
        matcher.add_pattern("学生")
    assert batch.search(message) == expected.search(message)
    batch.build()
    expected.build()
    assert batch.search(message) == expected.search(message)


def test_concurrent_native_error_rebuilds_python_matcher_in_original_order() -> None:
    patterns = ["a", "baa", "aa", "ba", "ab", "baa", "猫", "猫猫"]
    message = "baabaa猫猫"
    expected = AhoCorasick(native_min_patterns=1000)
    for pattern in patterns:
        expected.add_pattern(pattern)
    expected.build()
    batch = AhoCorasick.from_patterns(patterns, native_min_patterns=1)
    ready = Barrier(4)

    class BrokenNative:
        def find_matches_as_indexes(self, text: str) -> None:
            ready.wait(timeout=5)
            raise RuntimeError(text)

    batch._native_matcher = BrokenNative()
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(batch.search, [message] * 4))
    assert results == [expected.search(message)] * 4
    assert batch.find_all(message) == expected.find_all(message)
    assert batch.next_states == expected.next_states
    assert batch.output == expected.output and batch.fail == expected.fail


def test_streamed_topic_metadata_keeps_grounding_relation_order_and_timeline() -> None:
    store = MetadataStore()
    database = sqlite3.connect(":memory:")
    database.row_factory = sqlite3.Row
    store._conn = database
    try:
        database.executescript("""
            CREATE TABLE paragraphs(hash TEXT PRIMARY KEY, content TEXT, event_time_end REAL, event_time REAL,
                                    updated_at REAL, created_at REAL, is_deleted INTEGER);
            CREATE TABLE paragraph_entities(paragraph_hash TEXT, entity_hash TEXT, mention_count INTEGER);
            CREATE TABLE relations(hash TEXT, subject TEXT, predicate TEXT, object TEXT,
                                   confidence REAL, retention_strength REAL, is_inactive INTEGER);
            CREATE TABLE paragraph_relations(paragraph_hash TEXT, relation_hash TEXT);
            INSERT INTO paragraphs VALUES
                ('c','ALPHA loves 中文',NULL,NULL,30,31,0),('b',NULL,NULL,20,21,22,NULL),
                ('x','alpha',50,NULL,NULL,NULL,1),('a','ALPHA loves',10,11,12,13,0);
            INSERT INTO paragraph_entities VALUES ('c','n',2),('x','n',1),('b','n',1),('a','n',3);
            INSERT INTO relations VALUES
                ('r1','alpha','loves','中文',1,1,0), ('r2','alpha','other','delta',1,1,0),
                ('r3','alpha','other','delta',1,1,1);
            INSERT INTO paragraph_relations VALUES
                ('c','r2'),('a','r1'),('c','r1'),('x','r1'),('b','r2'),('c','r3');
        """)
        solver = TopicImportanceSolver()
        keys, times, deleted = solver._paragraph_timeline(store)
        assert not deleted and keys == ["a", "b", "c"]
        np.testing.assert_array_equal(times, [10, 20, 30])
        links = solver._read_graph_links(
            store,
            dict(zip(keys, range(3), strict=True)),
            ["Alpha"],
            {"Alpha": 0},
            {"n": 0},
            collect_grounding=True,
        )
        assert [list(rows) for rows in links.grounded] == [[0, 2]]
        np.testing.assert_array_equal(links.node_df, [3])
        assert links.relation_hashes == ["r1", "r2"]
        assert list(links.paragraph_relation_lists) == [[(0, 0.62)], [(1, 0.25)], [(1, 0.50), (0, 1.0)]]
        existing = object.__new__(TopicImportanceIndex)
        existing.paragraph_hash_to_idx = {"b": 0}
        added, times, deleted = solver._paragraph_timeline(store, existing)
        assert not deleted and added == ["a", "c"]
        np.testing.assert_array_equal(times, [20, 10, 30])
        database.execute("UPDATE paragraphs SET is_deleted=1 WHERE hash='b'")
        assert solver._paragraph_timeline(store, existing)[2]
    finally:
        store.close()


@pytest.mark.parametrize("dimension", [1, 7, 16, 65, 2048])
def test_valid_mean_keeps_reduction_order_with_missing_rows(dimension: int) -> None:
    rows = 1027 if dimension == 1 else 2 * (2 * 1024**2 // (4 * dimension)) + 7
    vectors = np.random.default_rng(709).standard_normal((rows, dimension), dtype=np.float32)
    vectors[::11] *= 1e6
    valid = np.arange(rows) % 5 != 1
    valid[rows // 3 : 2 * rows // 3] = False
    expected = np.mean(vectors[valid], axis=0)
    assert _valid_vector_mean(vectors, valid).tobytes() == expected.tobytes()


@pytest.mark.parametrize("width", [1, 2, 3, 7, 32, 257])
def test_aligned_sparse_projection_keeps_all_fp32_bits(width: int) -> None:
    rng = np.random.default_rng(392)
    vectors = rng.standard_normal((711, 257), dtype=np.float32)
    vectors.setflags(write=False)
    shift = rng.standard_normal(257, dtype=np.float32)
    weights = rng.standard_normal((31, 711), dtype=np.float32)
    weights[np.abs(weights) < 1.1] = 0
    projection = csr_matrix(weights)
    expected = projection @ (vectors - shift[None, :])
    actual = _project_aligned_paragraphs(projection, vectors, shift, block_bytes=width * (711 + 31) * 4)
    assert actual.tobytes() == expected.tobytes()

    matrix = vectors.copy()
    calls = []

    def restore(out: np.ndarray) -> None:
        calls.append(out is matrix)
        out[:] = vectors

    replayed = _project_aligned_paragraphs(
        projection,
        matrix,
        shift,
        block_bytes=width * (711 + 31) * 4,
        restore=restore,
    )
    assert replayed.tobytes() == expected.tobytes()
    assert matrix.tobytes() == vectors.tobytes()
    assert calls == ([True] if width < vectors.shape[1] else [])


@pytest.mark.parametrize("topics", [1, 7, 32])
def test_topic_workspaces_preserve_fp32_values(topics: int) -> None:
    scores = np.random.default_rng(303).standard_normal((4103, topics), dtype=np.float32)
    shifted = (scores - np.max(scores, axis=1, keepdims=True)) / 0.13
    weights = np.exp(np.clip(shifted, -30.0, 0.0))
    expected = weights / np.maximum(1e-8, np.sum(weights, axis=1, keepdims=True))
    assert _soft_assign_inplace(scores, 0.13) is scores
    assert scores.tobytes() == expected.tobytes()
    scores[:, 0] = 1e-12
    maxima = np.max(scores, axis=0, keepdims=True)
    expected = np.where(maxima > 1e-10, scores / np.maximum(maxima, 1e-10), 0.0)
    _normalize_topic_columns(scores)
    assert scores.tobytes() == expected.tobytes()


@pytest.mark.parametrize("entities,relations", [([], []), ([1], []), ([], [0]), ([1, 0], [1, 0])])
def test_probe_masks_keep_structural_edges_and_legacy_counts(entities: List[int], relations: List[int]) -> None:
    n = 32771
    row = np.arange(n, dtype=np.int32)
    # 两个实体共享 32768 个段落，跨过原 int16 内积的符号边界。零权重也表示已存的边。
    node_rows = np.concatenate((row, row[:32768]))
    node_cols = np.repeat([0, 1], [n, 32768])
    pn = csr_matrix((np.zeros(len(node_rows)), (node_rows, node_cols)), shape=(n, 2))
    pr = csr_matrix((np.ones(2), ([0, n - 1], [0, 1])), shape=(n, 2))
    ends = np.asarray([[1, 1], [-1, -1]])
    e, r = np.asarray(entities, dtype=np.int32), np.asarray(relations, dtype=np.int32)
    p = np.asarray([n - 1, 4096, 0, 4096], dtype=np.intp)
    all_e = np.stack((row >= 0, row < 32768))
    all_r = np.stack((row < 32768, row == n - 1))
    entity_rows = all_e[e].astype(np.int16)
    relation_rows = all_r[r].astype(np.int16)
    expected = (
        all_r[r][:, p],
        (relation_rows @ entity_rows.T) > 0,
        np.eye(len(e), dtype=bool) | ((entity_rows @ entity_rows.T) > 0),
        np.eye(len(r), dtype=bool) | ((relation_rows @ relation_rows.T) > 0),
    )
    for actual, reference in zip(_probe_cooccurrence_masks(pn, pr, ends, e, r, p), expected, strict=True):
        np.testing.assert_array_equal(actual, reference)


def test_smoothing_preserves_full_and_compact_rows_across_block_boundaries() -> None:
    rng = np.random.default_rng(301)
    source = rng.standard_normal((773, 33), dtype=np.float32)
    valid = np.arange(len(source)) % 3 != 1
    valid[256:512] = False
    source[~valid] = 0
    source.setflags(write=False)
    nodes = rng.standard_normal((6, source.shape[1]), dtype=np.float32)
    rows = np.flatnonzero(np.arange(len(source)) % 7 != 0)
    projection = csr_matrix(
        (np.ones(len(rows), dtype=np.float32), (rows, rows % len(nodes))), shape=(len(source), len(nodes))
    )
    expected, has_graph = _l2_normalize_rows(projection @ nodes)
    blend = valid & has_graph
    expected[blend] = 0.7 * source[blend] + 0.3 * expected[blend]
    expected[~has_graph] = source[~has_graph]
    expected, _ = _l2_normalize_rows(expected, copy=False)

    features = _ParagraphFeatures(source, valid, projection, nodes, 0.3)
    out = np.empty_like(source)
    assert features.materialize(out=out) is out
    np.testing.assert_array_equal(out, expected)
    np.testing.assert_array_equal(features.materialize(valid_only=True), expected[valid])


def test_compact_relations_keep_order_precision_and_public_list_mutations() -> None:
    weights = [0.6200000001, 1.0, 0.6200000002, 0.25]
    matrix, rows = _ParagraphRelationRows.build([2, 0, 2, 2], [3, 1, 0, 3], weights, (4, 5))
    assert list(rows) == [[(1, 1.0)], [], [(3, weights[0]), (0, weights[2]), (3, 0.25)], []]
    assert matrix.dtype == np.float32 and matrix.nnz == 3
    assert rows.weights.dtype == np.float64
    index = object.__new__(TopicImportanceIndex)
    index._paragraph_relations = rows
    assert list(index.iter_paragraph_relations(2)) == list(rows.iter_row(2))
    assert index._paragraph_relations is rows
    public = index.paragraph_relation_lists
    public[1].append((4, 0.75))
    assert public is index.paragraph_relation_lists
    assert list(index.iter_paragraph_relations(1)) == [(4, 0.75)]


@pytest.mark.parametrize("dimension", [1, 2, 31, 256, 2048, 8193])
def test_block_weighted_sum_matches_original_fp32_reduction(dimension: int) -> None:
    rows = 723 if dimension == 1 else 2 * max(1, (2 * 1024**2) // (dimension * 4)) + 3
    rng = np.random.default_rng(dimension)
    vectors = rng.standard_normal((rows, dimension), dtype=np.float32)
    vectors[::7] *= 1e6
    valid = np.arange(rows) % 7 != 1
    responsibilities = rng.random((rows, 2), dtype=np.float32)
    mean = np.mean(vectors[valid], axis=0)
    shift = 0.88 * mean if float(np.dot(mean, mean)) > 0.14 else np.zeros_like(mean)
    centered, _ = _l2_normalize_rows(vectors - shift, copy=False)
    expected = []
    for column in responsibilities.T:
        weights = column * valid.astype(np.float32)
        weights /= float(np.sum(weights))
        expected.append(np.sum(centered * weights[:, None], axis=0))
    actual = _paragraph_query_seeds(vectors, valid, responsibilities)
    assert actual.tobytes() == np.array(expected).tobytes()


def test_mapped_spread_keeps_exact_reduction_and_restores_missing_rows(tmp_path: Path) -> None:
    scores = topic_graph_workspace.scratch_matrix(tmp_path, (8201, 32))
    scores[:] = np.random.default_rng(507).standard_normal(scores.shape, dtype=np.float32)
    valid = np.ones(len(scores), dtype=bool)
    valid[::7] = False
    valid[4096:8192] = False
    scores[~valid] = 0
    original = scores.tobytes()
    expected = float(np.std(scores[valid]))
    assert _mapped_score_spread(scores, valid) == expected
    assert scores.tobytes() == original
    del scores
    assert not list(tmp_path.iterdir())


def test_mapped_probe_scores_keep_exact_bias_and_respect_size_threshold(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vectors = np.random.default_rng(861).standard_normal((526, 32), dtype=np.float32)
    vectors[1::7] = 0
    normalized, valid = _l2_normalize_rows(vectors)
    probes = normalized[:48]
    expected = _compute_csls_item_bias(normalized, valid, probes)
    calls = []

    def allocate(shape: Tuple[int, int]) -> np.ndarray:
        calls.append(shape)
        return topic_graph_workspace.scratch_matrix(tmp_path, shape)

    for threshold in (len(vectors) * len(probes) * 4, 1024):
        monkeypatch.setattr(VectorStore, "REPLAY_BUFFER_BYTES", threshold)
        actual = _compute_csls_item_bias(normalized, valid, probes, vector_buffer=allocate)
        assert actual.tobytes() == expected.tobytes()
        assert not list(tmp_path.iterdir())
    assert calls == [(len(vectors), len(probes))]


@pytest.mark.parametrize("graph", [False, True])
@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("shift", [False, True])
def test_single_matrix_clustering_keeps_exact_scores_and_row_order(
    graph: bool,
    partial: bool,
    shift: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rng = np.random.default_rng(75)
    rows, dimension = 787, 23
    vectors = rng.standard_normal((rows, dimension), dtype=np.float32)
    if shift:
        vectors[:, 0] += 12
    if partial:
        vectors[::5] = 0
        vectors[256:512] = 0
    source, valid = _l2_normalize_rows(vectors)
    nodes = rng.standard_normal((5, dimension), dtype=np.float32)
    projection = csr_matrix((rows, 5), dtype=np.float32)
    if graph:
        projection = csr_matrix((np.ones(rows, dtype=np.float32), (np.arange(rows), np.arange(rows) % 5)), (rows, 5))
    features = _ParagraphFeatures(source.copy(), valid, projection, nodes, 0.25)
    solver = TopicImportanceSolver()
    expected = solver._discover_soft_topics(_ParagraphFeatures(source.copy(), valid, projection, nodes, 0.25))
    reads = []

    def restore(out: np.ndarray) -> None:
        assert out is features.source
        reads.append(True)
        out[:] = vectors

    actual = solver._discover_soft_topics(features, restore=restore)
    assert len(reads) == int(graph or shift)
    assert np.shares_memory(actual[2], features.source)
    for left, right in zip(actual, expected, strict=True):
        assert left is not None and right is not None
        assert left.shape == right.shape and left.tobytes() == right.tobytes()

    # 即使聚类只使用有效行，最终的责任矩阵也要按全部段落分配，迭代间复用同一份映射。
    monkeypatch.setattr(VectorStore, "REPLAY_BUFFER_BYTES", 1024)
    calls = []

    def allocate(shape: Tuple[int, int]) -> np.ndarray:
        calls.append(shape)
        return topic_graph_workspace.scratch_matrix(tmp_path, shape)

    features.source[:] = source
    mapped = solver._discover_soft_topics(features, restore=restore, vector_buffer=allocate)
    assert len(calls) == 1 and calls[0][0] == rows
    for actual_row, value in zip(mapped, expected, strict=True):
        assert actual_row is not None and value is not None
        assert actual_row.shape == value.shape and actual_row.tobytes() == value.tobytes()
    del mapped
    assert not list(tmp_path.iterdir())


def test_cache_hits_skip_snapshot_and_concurrent_invalidations_build_once(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = GraphStore()
    graph.add_nodes(["a", "b"])
    graph._adjacency = csr_matrix(np.eye(2, dtype=np.float32))
    vectors = Mock(spec_set=["num_vectors"], num_vectors=2)
    metadata = Mock(spec_set=["query"], query=lambda sql: [{"cnt": 2, "max_upd": 1.0}])
    retriever = TopicGraphRetriever(
        paragraph_vector_store=vectors,
        graph_store=graph,
        metadata_store=metadata,
        embedding_manager=Mock(),
    )
    snapshots = []

    def build(*, graph_snapshot, cache_key, previous_full_builds, **kwargs):
        snapshots.append(graph_snapshot)
        return SimpleNamespace(cache_key=cache_key, full_build_count=previous_full_builds + 1)

    monkeypatch.setattr(retriever.solver, "build_index", build)
    monkeypatch.setattr(retriever.solver, "project_incremental", lambda **kwargs: None)
    copies = []
    tocsr = csr_matrix.tocsr

    def count_copy(matrix, copy=False):
        if matrix is graph._adjacency and copy:
            copies.append(1)
        return tocsr(matrix, copy=copy)

    monkeypatch.setattr(csr_matrix, "tocsr", count_copy)
    first = retriever.ensure_index_sync()
    assert retriever.ensure_index_sync() is first
    assert len(copies) == 1
    vectors.num_vectors += 1
    ready = Barrier(4)

    def get_index():
        ready.wait(timeout=5)
        return retriever.ensure_index_sync()

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = [future.result(timeout=10) for future in [pool.submit(get_index) for _ in range(4)]]
    assert all(index is results[0] for index in results)
    assert results[0] is not first and len(copies) == len(snapshots) == 2
    forced = retriever.ensure_index_sync(force_rebuild=True)
    assert forced is not results[0] and len(copies) == 3
    graph.add_edges([("a", "b")], weights=[2.0])
    assert retriever.ensure_index_sync() is not forced
    assert snapshots[-1].graph_revision == graph.graph_revision
    assert snapshots[0].raw_adj[0, 1] == 0.0
