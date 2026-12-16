"""表达与黑话学习、自动机、审核日志、向量快照及加权抽样的回归测试。"""

from pathlib import Path
from sqlalchemy.dialects import sqlite
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, Session, create_engine, select
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import asyncio
import json
import numpy as np
import pytest
import random
import sys
import time

from src.chat.replyer import expression_vector_index as expression_index_module
from src.chat.replyer.expression_vector_index import (
    ExpressionVectorIndex,
    ExpressionVectorIndexSnapshot,
    IndexedExpression,
    expression_fingerprint,
    resolve_project_path,
)
from src.common.data_models.message_component_data_model import MessageSequence, TextComponent
from src.common.database.database_model import Expression, ModifiedBy
from src.common.database.jargon_snapshots import read_jargons
from src.learners import expression_learner, expression_review_store, jargon_learner
from src.learners.weighted_sampling import weighted_sample
from src.maisaka import jargon_context_matcher as matcher
from src.plugin_runtime.host.hook_dispatcher import HookDispatchResult


def test_learning_limits_are_independent_and_release_on_failure() -> None:
    expressions = expression_learner.expression_learning_batch_gate
    jargons = jargon_learner.jargon_learning_batch_gate
    with expressions.acquire("a", 0) as disabled:
        assert disabled
    with pytest.raises(RuntimeError, match="批次失败"), expressions.acquire("a", 1) as reason:
        assert reason is None
        with expressions.acquire("a", 2) as busy:
            assert busy and "当前会话" in busy
        with expressions.acquire("b", 1) as full:
            assert full and "1/1" in full
        with jargons.acquire("a", 1) as independent:
            assert independent is None
        raise RuntimeError("批次失败")
    with expressions.acquire("a", 1) as retry:
        assert retry is None


@pytest.mark.asyncio
async def test_learning_failure_propagates_without_output_list(monkeypatch: pytest.MonkeyPatch) -> None:
    for module, model in (
        (expression_learner, expression_learner.express_learn_model),
        (jargon_learner, jargon_learner.jargon_learn_model),
    ):
        monkeypatch.setattr(
            module,
            "prompt_manager",
            Mock(
                get_prompt_async=AsyncMock(return_value=Mock()),
                render_prompt=AsyncMock(return_value="学习"),
            ),
        )
        monkeypatch.setattr(model, "generate_response_with_context", AsyncMock(side_effect=TimeoutError("学习超时")))
    expressions = expression_learner.ExpressionLearner("a")
    jargons = jargon_learner.JargonLearner("a")
    monkeypatch.setattr(expressions, "_prepare_learning_messages", lambda messages: messages)
    monkeypatch.setattr(expressions, "_build_multi_learning_messages", AsyncMock(return_value=[1, 2, 3]))
    monkeypatch.setattr(jargons, "_build_multi_learning_messages", Mock())
    with pytest.raises(TimeoutError, match="学习超时"):
        await expressions._run_learning_batch([Mock()], learning_session_id="a")
    with pytest.raises(TimeoutError, match="学习超时"):
        await jargons._run_learning_batch([Mock()], learning_session_id="a", jargon_miner=Mock())


def test_batch_reuses_expression_content_and_indexes_each_row_once(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = create_engine("sqlite://")
    SQLModel.metadata.tables["expressions"].create(engine)
    monkeypatch.setattr(expression_learner, "get_db_session", sessionmaker(engine, class_=Session).begin)
    monkeypatch.setattr(expression_learner.global_config.expression, "use_vector_expression", True)
    with Session(engine) as session:
        session.add(Expression(session_id="a", situation="甲", style="风格", content_list='["甲", "乙"]', count=2))
        session.commit()
    codec = Mock(wraps=json)
    monkeypatch.setattr(expression_learner, "json", codec)
    learner = expression_learner.ExpressionLearner("a")
    items = learner._commit_learned_expressions(
        "a",
        [("乙", "风格", False, None)] * 19
        + [("甲", "风格", True, ModifiedBy.AI), ("丙", "风格", False, None), ("丙", "风格", False, None)],
    )
    codec.loads.assert_called_once()
    assert codec.dumps.call_count == 2
    assert len({item.id for item in items}) == len(items) == 2
    assert {item.situation: (item.count, item.checked, item.modified_by) for item in items} == {
        "甲": (22, True, "AI"),
        "丙": (2, False, ""),
    }
    with Session(engine) as session:
        rows = session.exec(select(Expression)).all()
        assert {row.situation: json.loads(row.content_list) for row in rows} == {
            "甲": ["甲"] + ["乙"] * 20 + ["甲"],
            "丙": ["丙", "丙"],
        }
    engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("modified", [False, True])
async def test_learned_expression_style_is_cleaned_once(monkeypatch: pytest.MonkeyPatch, modified: bool) -> None:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.tables["expressions"].create(engine)
    monkeypatch.setattr(expression_learner, "get_db_session", sessionmaker(engine, class_=Session).begin)
    config = SimpleNamespace(
        bot=SimpleNamespace(nickname="小麦", alias_names=[]),
        expression=SimpleNamespace(learning_blacklist=[], expression_self_reflect=False, use_vector_expression=False),
    )
    monkeypatch.setattr(expression_learner, "global_config", config)
    monkeypatch.setattr(expression_learner, "is_bot_self", lambda *_: False)
    monkeypatch.setattr(
        expression_learner,
        "prompt_manager",
        Mock(
            get_prompt_async=AsyncMock(return_value=Mock()),
            render_prompt=AsyncMock(return_value="学习表达"),
        ),
    )
    styles = ["使用使用说明", "使用说明", "使用使用", "使用技巧", "使用小麦", "使用SELF"]
    response = json.dumps([{"situation": "介绍", "style": style, "id": 1} for style in styles])
    generate = AsyncMock(return_value=SimpleNamespace(response=response))
    monkeypatch.setattr(expression_learner.express_learn_model, "generate_response_with_context", generate)

    async def invoke_hook(name: str, **kwargs: Any) -> HookDispatchResult:
        if name == "expression.learn.after_extract":
            assert kwargs["expressions"][0]["style"] == "使用说明"
            if modified:
                kwargs["expressions"].reverse()
                kwargs["expressions"].append({"situation": "补充", "style": "使用使用示例", "source_id": "1"})
        elif modified:
            kwargs["situation"] = "介绍用法"
            if kwargs["style"] == "技巧":
                kwargs["style"] = "使用使用技巧"
        return HookDispatchResult(name, kwargs=kwargs, modified=modified)

    learner = expression_learner.ExpressionLearner("a")
    monkeypatch.setattr(learner, "_get_runtime_manager", lambda: SimpleNamespace(invoke_hook=invoke_hook))
    monkeypatch.setattr(learner, "_get_session_display_name", lambda session_id: session_id)
    monkeypatch.setattr(learner, "_log_learning_context_preview", Mock())
    message: Any = SimpleNamespace(
        raw_message=MessageSequence([TextComponent("请读使用说明")]),
        platform="test",
        message_info=SimpleNamespace(user_info=SimpleNamespace(user_id="1", user_cardname="", user_nickname="用户")),
    )
    for _ in range(2):
        assert await learner._run_learning_batch([message], learning_session_id="a", learned_contents=[])

    expected = ["使用说明", "说明", "使用"] + (["使用示例", "使用技巧"] if modified else ["技巧"])
    with Session(engine) as session:
        rows = session.exec(select(Expression)).all()
        assert {row.situation for row in rows} == ({"介绍用法"} if modified else {"介绍"})
        assert sorted((row.style, row.count) for row in rows) == sorted((style, 2) for style in expected)
    engine.dispose()


def test_representative_snapshot_uses_window_without_materialized_cte() -> None:
    model = read_jargons(representative=True, chats=["chat-a"])
    sql = str(select(model).compile(dialect=sqlite.dialect(), compile_kwargs={"literal_binds": True}))
    normalized = sql.lower()
    assert "as materialized" not in normalized
    assert "eligible_snapshot_members" not in normalized
    assert "row_number() over" in normalized
    assert "limit 1" not in normalized


def test_jargon_automaton_cache_matches_exactly_and_stays_fast(monkeypatch: pytest.MonkeyPatch) -> None:
    matcher._jargon_automaton_cache.clear()
    candidates = [
        matcher._JargonCandidate(content=f"词{index:04d}", meaning=f"释义{index}", count=index + 1)
        for index in range(3000)
    ]
    candidates.extend(
        [
            matcher._JargonCandidate(content="黑话", meaning="特殊说法", count=50),
            matcher._JargonCandidate(content="话", meaning="话语", count=4),
            matcher._JargonCandidate(content="起飞", meaning="状态变好", count=9),
            matcher._JargonCandidate(content="天气", meaning="气象", count=2),
        ]
    )
    texts = [f"无关消息 {index}" for index in range(200)]
    texts[0] = "今天天气不错"
    texts[12] = "这个黑话终于起飞了"
    load_calls = {"count": 0}

    def load_candidates(session_id: str) -> list[matcher._JargonCandidate]:
        load_calls["count"] += 1
        assert session_id == "scope-cache"
        return candidates

    monkeypatch.setattr(matcher, "_load_scoped_jargon_candidates", load_candidates)
    monkeypatch.setattr(matcher, "_load_high_frequency_terms", lambda session_id: {})
    monkeypatch.setattr(matcher, "_extract_other_user_texts", lambda messages: texts)

    first = matcher.match_jargons_for_context(session_id="scope-cache", context_messages=[])
    started = time.perf_counter()
    second = matcher.match_jargons_for_context(session_id="scope-cache", context_messages=[])
    elapsed = time.perf_counter() - started

    assert load_calls["count"] == 1
    assert elapsed < 0.02
    assert [(item.content, item.meaning, item.first_message_index) for item in second] == [
        ("黑话", "特殊说法", 12),
        ("起飞", "状态变好", 12),
        ("话", "话语", 12),
        ("天气", "气象", 0),
    ]
    assert [(item.content, item.first_message_index) for item in first] == [
        (item.content, item.first_message_index) for item in second
    ]


def test_high_frequency_term_cache_is_bounded_lru(monkeypatch: pytest.MonkeyPatch) -> None:
    matcher._high_frequency_terms_cache.clear()

    class _Rows:
        def all(self) -> list[tuple[str, int, int]]:
            return []

    class _Session:
        def __enter__(self) -> "_Session":
            return self

        def __exit__(self, *_exc: object) -> bool:
            return False

        def exec(self, _statement: object) -> _Rows:
            return _Rows()

    monkeypatch.setattr(matcher, "get_db_session", lambda auto_commit=False: _Session())

    for index in range(256):
        assert matcher._load_high_frequency_terms(f"session-{index}") == {}
    assert matcher._load_high_frequency_terms("session-0") == {}
    assert matcher._load_high_frequency_terms("session-256") == {}

    assert len(matcher._high_frequency_terms_cache) == 256
    assert "session-0" in matcher._high_frequency_terms_cache
    assert "session-1" not in matcher._high_frequency_terms_cache
    assert "session-256" in matcher._high_frequency_terms_cache


def test_review_log_appends_jsonl_and_reads_legacy_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    legacy_path = tmp_path / "review_logs.json"
    jsonl_path = tmp_path / "review_logs.jsonl"
    legacy_entry = {
        "id": "legacy-review",
        "event": expression_review_store.AI_REVIEW_EVENT,
        "created_at": "2020-01-01T00:00:00+00:00",
        "expression_id": 7,
        "session_id": "legacy-session",
        "passed": False,
        "reason": "旧记录",
        "situation": "旧情景",
        "style": "旧表达",
        "source": "legacy",
    }
    legacy_path.write_text("[\n  " + json.dumps(legacy_entry, ensure_ascii=False) + "\n]\n", encoding="utf-8")
    legacy_bytes = legacy_path.read_bytes()
    clock = {"value": 0}

    def now_iso() -> str:
        clock["value"] += 1
        return f"2024-06-01T00:00:{clock['value']:02d}+00:00"

    monkeypatch.setattr(expression_review_store, "REVIEW_LOG_PATH", legacy_path)
    monkeypatch.setattr(expression_review_store, "REVIEW_LOG_JSONL_PATH", jsonl_path)
    monkeypatch.setattr(expression_review_store, "REVIEW_LOG_MAX_ENTRIES", 5000)
    monkeypatch.setattr(expression_review_store, "_now_iso", now_iso)

    first = expression_review_store.append_ai_review_log(
        session_id="chat-1",
        situation="情景0",
        style="表达0",
        passed=True,
        reason="第一条",
        source="test",
        expression_id=1,
    )
    prefix = jsonl_path.read_bytes()
    for index in range(1, 50):
        expression_review_store.append_ai_review_log(
            session_id="chat-1",
            situation=f"情景{index}",
            style=f"表达{index}",
            passed=index % 2 == 0,
            reason=f"原因{index}",
            source="test",
            expression_id=index + 1,
        )

    assert legacy_path.read_bytes() == legacy_bytes
    assert jsonl_path.read_bytes().startswith(prefix)
    assert prefix.endswith(b"\n")
    assert b"\n  " not in prefix
    lines = jsonl_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 50
    assert lines[0] == prefix.decode("utf-8").strip()
    assert first["id"] in lines[0]

    entries = expression_review_store.read_review_log_entries()
    assert entries[0]["id"] == "legacy-review"
    assert [entry["situation"] for entry in entries[1:]] == [f"情景{index}" for index in range(50)]
    recent = expression_review_store.get_recent_ai_review_logs(limit=2, session_id="chat-1")
    assert [entry["situation"] for entry in recent] == ["情景49", "情景48"]
    legacy = expression_review_store.get_ai_review_log("legacy-review")
    assert legacy is not None and legacy["reason"] == "旧记录"


@pytest.mark.parametrize(
    ("filename", "content", "location"),
    [
        ("review_logs.json", b"[\n{", "line 2"),
        ("review_logs.json", b"{}", "JSON 数组"),
        ("review_logs.json", b"[null]", "第 1 项"),
        ("review_logs.json", b'[{"id":"old","created_at":"bad"}]', "第 1 项"),
        ("review_logs.jsonl", b'{"id":"good","created_at":"2024-06-01T12:00:00Z"}\n{"cut"', "第 2 行"),
        ("review_logs.jsonl", b"\n[]", "第 2 行"),
        ("review_logs.jsonl", b"\n\xff", "第 2 行"),
        ("review_logs.jsonl", b'{"id":"new"}', "第 1 行"),
        ("review_logs.jsonl", b'{"id":"new","created_at":0}', "第 1 行"),
    ],
)
def test_review_log_error_preserves_original(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, filename: str, content: bytes, location: str
) -> None:
    monkeypatch.setattr(expression_review_store, "REVIEW_LOG_PATH", tmp_path / "review_logs.json")
    monkeypatch.setattr(expression_review_store, "REVIEW_LOG_JSONL_PATH", tmp_path / "review_logs.jsonl")
    path = tmp_path / filename
    path.write_bytes(content)

    with pytest.raises(ValueError) as error:
        expression_review_store.get_recent_ai_review_logs()
    assert filename in str(error.value)
    assert location in str(error.value)
    assert path.read_bytes() == content


def test_review_log_orders_local_and_offset_times_with_latest_rescue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    legacy_path = tmp_path / "review_logs.json"
    jsonl_path = tmp_path / "review_logs.jsonl"
    monkeypatch.setattr(expression_review_store, "REVIEW_LOG_PATH", legacy_path)
    monkeypatch.setattr(expression_review_store, "REVIEW_LOG_JSONL_PATH", jsonl_path)
    legacy_path.write_text(
        '[{"created_at":"2019-01-01T00:00:00"},{"id":"old","created_at":"2020-01-01T00:00:00"}]',
        encoding="utf-8",
    )
    jsonl_path.write_text(
        '{"id":"new","created_at":"2024-01-01T00:00:00Z"}\n'
        '{"event":"manual_rescue","review_log_id":"old","created_at":"2024-01-01T10:00:00+08:00","expression_id":1}\n'
        '{"event":"manual_rescue","review_log_id":"old","created_at":"2024-01-01T03:00:00Z","expression_id":2}\n',
        encoding="utf-8",
    )

    recent = expression_review_store.get_recent_ai_review_logs()
    assert [entry["id"] for entry in recent] == ["new", "old"]
    assert recent[1]["rescued_expression_id"] == 2
    assert expression_review_store.get_ai_review_log("old") == recent[1]


def test_review_log_trims_jsonl_without_touching_legacy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    legacy_path = tmp_path / "review_logs.json"
    jsonl_path = tmp_path / "review_logs.jsonl"
    legacy_path.write_text("[]", encoding="utf-8")
    monkeypatch.setattr(expression_review_store, "REVIEW_LOG_PATH", legacy_path)
    monkeypatch.setattr(expression_review_store, "REVIEW_LOG_JSONL_PATH", jsonl_path)
    monkeypatch.setattr(expression_review_store, "REVIEW_LOG_MAX_ENTRIES", 5)

    for index in range(8):
        expression_review_store.append_ai_review_log(
            session_id="chat-trim",
            situation=f"情景{index}",
            style="表达",
            passed=True,
            reason="裁剪",
            source="test",
        )

    lines = jsonl_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 5
    assert "情景3" in lines[0]
    assert "情景7" in lines[-1]
    assert legacy_path.read_text(encoding="utf-8") == "[]"


def _unit_vectors(row_count: int, dimension: int) -> np.ndarray:
    matrix = np.arange(row_count * dimension, dtype=np.float32).reshape(row_count, dimension)
    matrix += 1.0
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    return (matrix / norms).astype(np.float32)


@pytest.mark.asyncio
async def test_vector_snapshot_read_ignores_update_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    index_path = resolve_project_path(str(tmp_path / "expressions.json"))
    index_path.write_text("{}", encoding="utf-8")
    service = ExpressionVectorIndex()
    dimension = 4
    vectors = _unit_vectors(12, dimension)
    centers = vectors[:2].copy()
    expressions = []
    scoped_candidates = []
    for index in range(12):
        situation = f"情景{index}"
        style = f"表达{index}"
        fingerprint = expression_fingerprint(index + 1, situation, style)
        expressions.append(
            IndexedExpression(
                id=index + 1,
                situation=situation,
                style=style,
                count=index + 1,
                fingerprint=fingerprint,
                embedding_profile_marker="profile-a",
                embedding_model="test-model",
                embedding_dimension=dimension,
                cluster_id=index % 2,
                index=index,
            )
        )
        scoped_candidates.append(
            {"id": index + 1, "situation": situation, "style": style, "count": index + 1}
        )
    service._snapshot = ExpressionVectorIndexSnapshot(
        path=index_path,
        mtime=index_path.stat().st_mtime,
        embedding_model="test-model",
        expressions=expressions,
        profile_vectors={"profile-a": vectors},
        profile_cluster_centers={"profile-a": centers},
    )
    held_snapshot = service._snapshot

    async def profile_for_query(**_kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(
            marker="profile-a",
            dimension=dimension,
            model_name="test-model",
            model_identifier="test-model",
            api_provider="test",
        )

    class _EmbeddingClient:
        def __init__(self, **_kwargs: Any) -> None:
            return None

        async def embed_text(self, *_args: object, **_kwargs: object) -> SimpleNamespace:
            return SimpleNamespace(
                embedding=vectors[0].tolist(),
                model_name="test-model",
                model_identifier="test-model",
                api_provider="test",
            )

    class _EmbeddingModule(ModuleType):
        EmbeddingServiceClient: Any

    module = _EmbeddingModule("src.services.embedding_service")
    module.EmbeddingServiceClient = _EmbeddingClient
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setattr(service, "get_current_embedding_profile", profile_for_query)

    await service._update_lock.acquire()
    try:
        started = time.perf_counter()
        result = await asyncio.wait_for(
            service.select_candidates(
                index_path=str(index_path),
                session_id="session-read",
                query_text="查询表达",
                scoped_candidates=scoped_candidates,
                candidate_pool_size=10,
                cluster_pool_size=2,
            ),
            timeout=0.5,
        )
        elapsed = time.perf_counter() - started
    finally:
        service._update_lock.release()

    assert elapsed < 0.2
    assert service._snapshot is held_snapshot
    assert len(result) == 10
    assert len({item["id"] for item in result}) == 10
    assert result[0]["id"] == 1


def test_weighted_sample_topk_keeps_weight_semantics() -> None:
    assert weighted_sample([], 3) == []
    population = [{"id": index, "count": index + 1} for index in range(8)]
    assert weighted_sample(population, 0) == []
    assert weighted_sample(population, -1) == []
    copied = weighted_sample(population, len(population))
    assert copied == population
    assert copied is not population

    random.seed(7)
    picked = weighted_sample(population, 3)
    assert len(picked) == 3
    assert len({item["id"] for item in picked}) == 3
    assert all(item in population for item in picked)

    heavy = {"id": "heavy", "count": 1000}
    lights = [{"id": index, "count": 1} for index in range(30)]
    hits = 0
    for seed in range(200):
        random.seed(seed)
        sample = weighted_sample([heavy, *lights], 1)
        hits += int(sample[0]["id"] == "heavy")
    # count 被线性压到 [1, 5]，高权重应明显高于均匀抽样，但不会每次都命中。
    assert 15 < hits < 80


def test_index_payload_cache_enforces_ttl_and_lru(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    expression_index_module.clear_index_payload_cache()
    paths = [tmp_path / f"index-{idx}.json" for idx in range(3)]
    for path in paths:
        path.write_text('{"version": 2, "expressions": []}', encoding="utf-8")

    clock = {"now": 100.0}
    read_calls: list[Path] = []
    monkeypatch.setattr(expression_index_module.time, "monotonic", lambda: clock["now"])

    def fake_read(path: Path) -> dict[str, Any]:
        read_calls.append(path)
        return {"version": 2, "expressions": [], "source": path.name}

    monkeypatch.setattr(expression_index_module, "_read_and_parse_index_payload", fake_read)

    try:
        assert expression_index_module._load_index_payload(paths[0]) is not None
        clock["now"] += 10.0
        assert expression_index_module._load_index_payload(paths[0]) is not None
        assert read_calls == [paths[0]]

        # 超过 TTL 后同一文件应自动失效并重新读取。
        clock["now"] += expression_index_module._INDEX_PAYLOAD_CACHE_TTL_SECONDS
        assert expression_index_module._load_index_payload(paths[0]) is not None
        assert read_calls == [paths[0], paths[0]]

        # 在容量上限为 2 时继续写入另外两个路径，应驱逐最早的 paths[0]。
        clock["now"] += 1.0
        expression_index_module._load_index_payload(paths[1])
        clock["now"] += 1.0
        expression_index_module._load_index_payload(paths[0])  # 刷新 paths[0] 为最近使用
        clock["now"] += 1.0
        expression_index_module._load_index_payload(paths[2])

        assert len(expression_index_module._index_payload_cache) == 2
        assert paths[1] not in expression_index_module._index_payload_cache
        assert paths[0] in expression_index_module._index_payload_cache
        assert paths[2] in expression_index_module._index_payload_cache
    finally:
        expression_index_module.clear_index_payload_cache()


@pytest.mark.asyncio
async def test_jargon_learner_does_not_mutate_miner_and_propagates_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.learners import jargon_miner as miner_module

    miner = miner_module.JargonMiner("base-session", "Base Chat")
    learner = jargon_learner.JargonLearner("override-session")

    recorded_hooks: list[tuple[str, str, str]] = []
    recorded_collect: list[str] = []
    recorded_llm_sessions: list[str] = []
    inference_done = asyncio.Event()

    async def fake_invoke_hook(name: str, **kwargs: Any) -> HookDispatchResult:
        recorded_hooks.append((name, kwargs["session_id"], kwargs["session_name"]))
        return HookDispatchResult(name, kwargs=kwargs)

    monkeypatch.setattr(miner, "_get_runtime_manager", lambda: SimpleNamespace(invoke_hook=fake_invoke_hook))
    monkeypatch.setattr(
        miner_module,
        "collect_learning_batch",
        lambda session_id, batch_items: (
            recorded_collect.append(session_id)
            or [(SimpleNamespace(id=101, count=5, last_inference_count=0, is_complete=False), True, None)]
        ),
    )
    monkeypatch.setattr(miner_module, "should_infer_meaning", lambda _row: True)
    monkeypatch.setattr(miner_module, "learning_material", lambda _jid: (["1"], []))
    monkeypatch.setattr(miner, "_load_evidence_contexts", lambda _c, _r: ["语境1"])
    monkeypatch.setattr(
        miner_module,
        "prompt_manager",
        SimpleNamespace(
            get_prompt=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("不应在异步方法同步调用 get_prompt")),
            get_prompt_async=AsyncMock(return_value=Mock()),
            render_prompt=AsyncMock(return_value="prompt"),
        ),
    )

    async def fake_generate_response(_prompt: str, *, session_id: str = "") -> SimpleNamespace:
        recorded_llm_sessions.append(session_id)
        if len(recorded_llm_sessions) == 1:
            return SimpleNamespace(
                response='{"meaning":"测试含义","no_info":false}',
                output_items=[],
                model_name="m",
                generation_attempts=[],
            )
        if len(recorded_llm_sessions) == 2:
            return SimpleNamespace(
                response='{"meaning":"字面含义"}',
                output_items=[],
                model_name="m",
                generation_attempts=[],
            )
        return SimpleNamespace(
            response='{"is_similar":false}',
            output_items=[],
            model_name="m",
            generation_attempts=[],
        )

    monkeypatch.setattr(miner_module.llm_inference, "generate_response", fake_generate_response)
    monkeypatch.setattr(miner, "_log_inference_prompt_preview", lambda **_kw: None)
    monkeypatch.setattr(miner, "_modify_jargon_entry", lambda _obj: inference_done.set())

    class _FakeSession:
        def get(self, _model: Any, _jid: int) -> Any:
            return SimpleNamespace(
                id=101,
                content="黑话词",
                raw_content="[]",
                meaning="",
                is_jargon=None,
                count=5,
                last_inference_count=0,
                is_complete=False,
                scope_kind="chat",
                is_global=False,
                archived=False,
                allow_update=True,
                revision=1,
            )

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(miner_module, "get_db_session", lambda auto_commit=False: _FakeSession())
    monkeypatch.setattr(
        miner_module.MaiJargon,
        "from_db_instance",
        staticmethod(
            lambda row: SimpleNamespace(
                item_id=row.id,
                content=row.content,
                meaning=row.meaning,
                is_jargon=row.is_jargon,
                count=row.count,
                last_inference_count=row.last_inference_count,
                is_complete=row.is_complete,
                scope_kind=row.scope_kind,
                is_global=row.is_global,
                allow_update=row.allow_update,
                revision=row.revision,
            )
        ),
    )

    msg = SimpleNamespace(
        platform="qq",
        message_id="m1",
        session_id="override-session",
        is_notify=False,
        message_info=SimpleNamespace(user_info=SimpleNamespace(user_id="u1", user_nickname="用户1")),
    )
    source_items = [jargon_learner.JargonLearningSourceItem(msg, "这是黑话词")]
    monkeypatch.setattr(jargon_learner, "_is_learnable_session_message", lambda _m: True)
    monkeypatch.setattr(jargon_learner.global_config.jargon, "learning_blacklist", [])

    persisted = await learner._process_jargon_entries(
        [("黑话词", "1")],
        source_items,
        miner,
        session_id="override-session",
        session_name="Override Chat",
    )
    assert persisted is True
    assert miner.session_id == "base-session"
    assert miner.session_name == "Base Chat"

    await asyncio.wait_for(inference_done.wait(), timeout=2.0)
    await asyncio.gather(*list(miner._active_tasks))
    assert miner.session_id == "base-session"
    assert miner.session_name == "Base Chat"
    assert recorded_collect == ["override-session"]
    assert recorded_llm_sessions == ["override-session", "override-session", "override-session"]
    assert recorded_hooks == [
        ("jargon.extract.before_persist", "override-session", "Override Chat"),
        ("jargon.inference.before_finalize", "override-session", "Override Chat"),
    ]


def test_review_log_reads_share_review_log_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    jsonl_path = tmp_path / "review_logs.jsonl"
    monkeypatch.setattr(expression_review_store, "REVIEW_LOG_PATH", tmp_path / "review_logs.json")
    monkeypatch.setattr(expression_review_store, "REVIEW_LOG_JSONL_PATH", jsonl_path)
    monkeypatch.setattr(expression_review_store, "REVIEW_LOG_MAX_ENTRIES", 5000)
    expression_review_store.append_ai_review_log(
        session_id="s1",
        situation="情景",
        style="风格",
        passed=True,
        reason="ok",
        source="test",
    )

    real_lock = threading.Lock()
    acquires = {"n": 0}

    class _TrackingLock:
        def __enter__(self):
            acquires["n"] += 1
            return real_lock.__enter__()

        def __exit__(self, exc_type, exc, tb):
            return real_lock.__exit__(exc_type, exc, tb)

    monkeypatch.setattr(expression_review_store, "_REVIEW_LOG_LOCK", _TrackingLock())
    entries = expression_review_store.read_review_log_entries()
    recent = expression_review_store.get_recent_ai_review_logs(limit=10)
    one = expression_review_store.get_ai_review_log(entries[0]["id"])
    assert len(entries) == 1
    assert len(recent) == 1
    assert one is not None
    assert acquires["n"] == 3
