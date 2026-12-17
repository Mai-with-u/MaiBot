from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Tuple

from fastapi import HTTPException, UploadFile
from PIL import Image
from sqlalchemy import event
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, Session, create_engine, select
from starlette.datastructures import Headers

import asyncio
import json
import os
import pytest
import random
import threading

from src.common import runtime_loop
from src.common.data_models import image_data_model as image_data_model_module
from src.common.data_models.image_data_model import MaiEmoji
from src.common.database.database_model import (
    ChatSession,
    Expression,
    Images,
    ImageType,
    Individual,
    Jargon,
    JargonEvidenceLink,
    JargonLearningRecord,
    Messages,
    ModifiedBy,
    PersonInfo,
)
from src.common.database.sharing_models import (
    SharingGroup,
    SharingGroupCapability,
    SharingGroupMember,
    SharingGroupMigration,
)
from src.emoji_system import emoji_manager as emoji_manager_module
from src.emoji_system.emoji_manager import EmojiManager, _normalize_emoji_tag_text
from src.services import jargon_scope_service, sharing_group_service
from src.webui.routers import expression as expression_routes
from src.webui.routers import jargon as jargon_routes
from src.webui.routers import person as person_routes
from src.webui.routers import reasoning_process as reasoning_routes
from src.webui.routers import system as system_routes
from src.webui.routers.emoji import routes as emoji_routes
from src.webui.routers.emoji import schemas as emoji_schemas
from src.webui.routers.emoji import support as emoji_support


def _make_sqlite_harness() -> Tuple[Any, Dict[str, int], Any]:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    metrics = {"sessions": 0, "queries": 0}

    @event.listens_for(engine, "before_cursor_execute")
    def _count_query(_conn: Any, _cursor: Any, statement: str, _params: Any, _context: Any, _executemany: Any) -> None:
        normalized = statement.strip().upper()
        if normalized.startswith(("SELECT", "INSERT", "UPDATE", "DELETE")):
            metrics["queries"] += 1

    @contextmanager
    def fake_get_db_session(*_args: Any, **_kwargs: Any) -> Iterator[Session]:
        metrics["sessions"] += 1
        with Session(engine) as session:
            try:
                yield session
                session.commit()
            except Exception:
                session.rollback()
                raise

    return engine, metrics, fake_get_db_session


def test_batch_review_expressions_single_tx_pbt(monkeypatch: pytest.MonkeyPatch) -> None:
    rng = random.Random(20261205)

    for seed_round in range(35):
        engine, metrics, fake_get_db_session = _make_sqlite_harness()
        monkeypatch.setattr(expression_routes, "get_db_session", fake_get_db_session)

        initial_rows: Dict[int, Tuple[bool, ModifiedBy | None]] = {}
        row_count = rng.randint(1, 18)
        with Session(engine) as session:
            for idx in range(1, row_count + 1):
                checked = rng.choice([False, True])
                mod = rng.choice([None, ModifiedBy.AI, ModifiedBy.USER]) if checked else None
                expr = Expression(
                    id=idx,
                    situation=f"sit-{seed_round}-{idx}",
                    style=f"sty-{seed_round}-{idx}",
                    content_list="[]",
                    count=rng.randint(0, 5),
                    last_active_time=datetime(2026, 1, 1, 12, 0, 0),
                    create_time=datetime(2026, 1, 1, 10, 0, 0),
                    session_id=f"chat-{idx % 3}",
                    checked=checked,
                    modified_by=mod,
                )
                session.add(expr)
                initial_rows[idx] = (checked, mod)
            session.commit()

        candidate_ids = list(range(1, row_count + 5))
        raw_items = [
            expression_routes.BatchReviewItem(
                id=rng.choice(candidate_ids),
                approved=rng.choice([True, False]),
            )
            for _ in range(rng.randint(1, 25))
        ]

        oracle_rows = dict(initial_rows)
        oracle_results: List[Tuple[int, bool, str]] = []
        oracle_succeeded = 0
        oracle_failed = 0
        for item in raw_items:
            if item.id not in oracle_rows:
                oracle_results.append((item.id, False, f"未找到 ID 为 {item.id} 的表达方式"))
                oracle_failed += 1
            elif not item.approved:
                oracle_rows.pop(item.id, None)
                oracle_results.append((item.id, True, "拒绝并删除"))
                oracle_succeeded += 1
            else:
                oracle_rows[item.id] = (True, ModifiedBy.USER)
                oracle_results.append((item.id, True, "通过"))
                oracle_succeeded += 1

        metrics["sessions"] = 0
        response = expression_routes.batch_review_expressions(
            expression_routes.BatchReviewRequest(items=raw_items)
        )

        assert metrics["sessions"] == 1
        assert response.total == len(raw_items)
        assert response.succeeded == oracle_succeeded
        assert response.failed == oracle_failed
        assert [(r.id, r.success, r.message) for r in response.results] == oracle_results

        with Session(engine) as verify_session:
            remaining = {
                expr.id: (expr.checked, expr.modified_by)
                for expr in verify_session.exec(select(Expression)).all()
                if expr.id is not None
            }
        assert remaining == oracle_rows


def test_expression_chat_list_and_review_logs_avoid_n_plus_one(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, metrics, fake_get_db_session = _make_sqlite_harness()
    monkeypatch.setattr(expression_routes, "get_db_session", fake_get_db_session)
    monkeypatch.setattr(expression_routes, "get_configured_platform_accounts", lambda: {("qq", "bot-1")})
    monkeypatch.setattr(
        expression_routes.ExpressionConfigUtils,
        "get_expression_config_for_chat",
        staticmethod(lambda _chat_id: (True, True)),
    )
    fake_chat_mgr = SimpleNamespace(
        get_session_name=lambda _cid: None,
        get_session_by_session_id=lambda _cid: None,
        get_existing_session_by_session_id=lambda _cid: None,
    )
    monkeypatch.setattr(expression_routes, "_chat_manager", fake_chat_mgr)

    now = datetime(2026, 6, 1, 12, 0, 0)
    with Session(engine) as session:
        for idx in range(25):
            cid = f"session-{idx:02d}"
            session.add(
                ChatSession(
                    session_id=cid,
                    created_timestamp=now,
                    last_active_timestamp=now,
                    platform="qq",
                    account_id="bot-1",
                    user_id=None,
                    group_id=f"g-{idx}",
                )
            )
            session.add(
                Expression(
                    situation=f"s-{idx}",
                    style=f"st-{idx}",
                    content_list="[]",
                    count=1,
                    last_active_time=now,
                    create_time=now,
                    session_id=cid,
                )
            )
            session.add(
                Messages(
                    message_id=f"m-{idx}",
                    timestamp=now + timedelta(minutes=idx),
                    session_id=cid,
                    platform="qq",
                    user_id=f"u-{idx}",
                    user_nickname=f"用户-{idx}",
                    group_id=f"g-{idx}",
                    group_name=f"测试群-{idx:02d}",
                    raw_content=b"",
                )
            )
        session.commit()

    metrics["sessions"] = 0
    metrics["queries"] = 0
    chat_res = expression_routes.get_chat_list(include_legacy=False)
    assert len(chat_res.data) == 25
    assert chat_res.data[0].chat_id == "session-24"
    assert chat_res.data[0].chat_name == "测试群-24"
    assert metrics["sessions"] == 1
    assert metrics["queries"] <= 7

    fake_logs = [
        {
            "id": f"log-{idx}",
            "created_at": now.isoformat(),
            "expression_id": idx + 1,
            "session_id": f"session-{idx:02d}",
            "passed": idx % 2 == 0,
            "reason": "ok",
            "situation": f"s-{idx}",
            "style": f"st-{idx}",
            "source": "learner",
        }
        for idx in range(25)
    ]
    monkeypatch.setattr(expression_routes, "get_recent_ai_review_logs", lambda **_kw: fake_logs)
    metrics["sessions"] = 0
    metrics["queries"] = 0
    logs_res = expression_routes.get_expression_review_logs(limit=50, passed=None, chat_id=None)
    assert logs_res.total == 25
    assert logs_res.data[0].chat_name == "测试群-00"
    assert metrics["sessions"] == 1
    assert metrics["queries"] <= 2


def test_expression_vector_index_projection_cache_and_invalidation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    index_file = tmp_path / "expression_vector_index.json"
    monkeypatch.setattr(expression_routes, "resolve_project_path", lambda _rel: index_file)
    expression_routes.invalidate_expression_vector_index_cache()

    dynamic_names = {"chat-1": "初始群名A", "chat-2": "初始群名B"}
    fake_chat_mgr = SimpleNamespace(
        get_session_name=lambda cid: dynamic_names.get(cid),
        get_session_by_session_id=lambda _cid: None,
    )
    monkeypatch.setattr(expression_routes, "_chat_manager", fake_chat_mgr)

    missing_res = expression_routes.get_expression_clusters()
    assert missing_res.index_exists is False

    payload_v1 = {
        "generated_at": "2026-06-01T00:00:00",
        "updated_at": "2026-06-01T01:00:00",
        "embedding_model": "bge-m3",
        "embedding_dimension": 1024,
        "sample_count": 3,
        "clusters": [
            {
                "embedding_profile_marker": "prof-a",
                "cluster_id": 1,
                "size": 2,
                "members": [
                    {"id": 10, "situation": "s10", "style": "st10", "count": 5, "session_id": "chat-1", "checked": True, "modified_by": "USER"},
                ],
            },
            {
                "embedding_profile_marker": "",
                "cluster_id": 2,
                "size": 1,
                "members": [
                    {"id": 30, "situation": "s30", "style": "st30", "count": 2, "session_id": "chat-2", "checked": False},
                ],
            },
        ],
        "expressions": [
            {"id": 10, "cluster_id": 1, "embedding_profile_marker": "prof-a", "situation": "s10", "style": "st10", "count": 5, "session_id": "chat-1", "checked": True, "modified_by": "USER"},
            {"id": 20, "cluster_id": 1, "embedding_profile_marker": "prof-a", "situation": "s20", "style": "st20", "count": 9, "session_id": "chat-2", "checked": False, "modified_by": "AI"},
            {"id": 99, "cluster_id": 1, "embedding_profile_marker": "prof-other", "situation": "other", "style": "other", "count": 100, "session_id": "chat-1"},
            {"id": 30, "cluster_id": 2, "embedding_profile_marker": "any-prof", "situation": "s30", "style": "st30", "count": 2, "session_id": "chat-2"},
        ],
    }
    index_file.write_text(json.dumps(payload_v1, ensure_ascii=False), encoding="utf-8")

    read_count = 0
    orig_read_text = Path.read_text

    def counted_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        nonlocal read_count
        if self == index_file:
            read_count += 1
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counted_read_text)

    clusters_1 = expression_routes.get_expression_clusters()
    assert read_count == 1
    assert [c.cluster_id for c in clusters_1.clusters] == [1, 2]
    assert clusters_1.clusters[0].members[0].chat_name == "初始群名A"

    clusters_1.clusters[0].members[0].situation = "mutated"
    dynamic_names["chat-1"] = "改名后群A"

    members_c1 = expression_routes.get_expression_cluster_members(1, profile_marker="prof-a")
    members_c2 = expression_routes.get_expression_cluster_members(2, profile_marker=None)
    clusters_2 = expression_routes.get_expression_clusters()
    assert read_count == 1
    assert [m.id for m in members_c1.data] == [20, 10]
    assert members_c1.data[1].chat_name == "改名后群A"
    assert [m.id for m in members_c2.data] == [30]
    assert clusters_2.clusters[0].members[0].situation == "s10"
    assert clusters_2.clusters[0].members[0].chat_name == "改名后群A"

    payload_v2 = dict(payload_v1, sample_count=99)
    stat_before = index_file.stat()
    index_file.write_text(json.dumps(payload_v2, ensure_ascii=False), encoding="utf-8")
    os.utime(index_file, ns=(stat_before.st_atime_ns, stat_before.st_mtime_ns + 1_000_000_000))

    clusters_3 = expression_routes.get_expression_clusters()
    assert read_count == 2
    assert clusters_3.sample_count == 99

    index_file.unlink()
    assert expression_routes.get_expression_clusters().index_exists is False
    expression_routes.invalidate_expression_vector_index_cache()


def test_person_batch_delete_and_detail_eager_load_pbt(monkeypatch: pytest.MonkeyPatch) -> None:
    rng = random.Random(20261206)

    for seed_round in range(30):
        engine, metrics, fake_get_db_session = _make_sqlite_harness()
        monkeypatch.setattr(person_routes, "get_db_session", fake_get_db_session)
        invalidated: List[str] = []
        monkeypatch.setattr(
            person_routes,
            "invalidate_known_person_cache",
            lambda pid, inv=invalidated: inv.append(pid),
        )

        existing_ids = [f"pid-{seed_round}-{i}" for i in range(rng.randint(1, 15))]
        with Session(engine) as session:
            ind = Individual(
                individual_id=f"ind-{seed_round}",
                display_name="真名测试",
                is_known=True,
                profile_sources_json="[]",
            )
            session.add(ind)
            session.flush()
            for idx, pid in enumerate(existing_ids):
                kwargs: Dict[str, Any] = {
                    "person_id": pid,
                    "platform": "qq",
                    "user_id": f"u-{idx}",
                    "user_nickname": f"昵称-{idx}",
                    "group_cardname": "[]",
                }
                if idx == 0:
                    kwargs["individual_id"] = ind.individual_id
                session.add(PersonInfo(**kwargs))
            session.commit()

        metrics["sessions"] = 0
        metrics["queries"] = 0
        detail = person_routes.get_person_detail(existing_ids[0])
        assert detail.data.person_name == "真名测试"
        assert detail.data.nickname == "昵称-0"
        assert detail.data.is_known is True
        assert metrics["sessions"] == 1
        assert metrics["queries"] == 1

        pool = existing_ids + [f"missing-{i}" for i in range(4)]
        req_ids = [rng.choice(pool) for _ in range(rng.randint(1, 22))]

        oracle_remaining = set(existing_ids)
        oracle_deleted = 0
        oracle_failed_ids: List[str] = []
        for pid in req_ids:
            if pid in oracle_remaining:
                oracle_remaining.remove(pid)
                oracle_deleted += 1
            else:
                oracle_failed_ids.append(pid)

        metrics["sessions"] = 0
        res = person_routes.batch_delete_persons(person_routes.BatchDeleteRequest(person_ids=req_ids))
        assert metrics["sessions"] == 1
        assert res.deleted_count == oracle_deleted
        assert res.failed_count == len(oracle_failed_ids)
        assert res.failed_ids == oracle_failed_ids
        assert set(invalidated) == (set(existing_ids) - oracle_remaining)
        assert len(invalidated) == oracle_deleted

        with Session(engine) as verify_session:
            db_remaining = {p.person_id for p in verify_session.exec(select(PersonInfo)).all()}
        assert db_remaining == oracle_remaining


@pytest.mark.parametrize("whole_cache", [False, True])
def test_emoji_cleanup_preserves_failed_files_and_their_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, whole_cache: bool
) -> None:
    """删除部分失败时，已清理的原件、缩略图、数据库和内存索引仍保持一致。"""
    engine, metrics, db = _make_sqlite_harness()
    monkeypatch.setattr(system_routes, "get_db_session", db)
    monkeypatch.setattr("src.common.utils.image_path.PROJECT_ROOT", tmp_path)
    root = tmp_path / "emoji"
    thumbs = tmp_path / "thumbnails"
    root.mkdir()
    thumbs.mkdir()
    monkeypatch.setattr(system_routes, "_EMOJI_DIR", root)
    monkeypatch.setattr(system_routes, "_EMOJI_THUMBNAIL_DIR", thumbs)
    manager = emoji_manager_module.emoji_manager
    monkeypatch.setattr(manager, "_emoji_by_hash", {})

    with Session(engine) as session:
        for name in ("removed", "locked", "missing", "outside", "unselected"):
            path = (tmp_path if name == "outside" else root) / f"{name}.png"
            if name != "missing":
                path.write_bytes(b"img")
                item = MaiEmoji(full_path=path)
                item.file_hash = name
                manager.publish_registered_emoji(item)
            (thumbs / f"{name}.webp").write_bytes(b"thumb")
            session.add(Images(image_hash=name, description=name, full_path=path.relative_to(tmp_path).as_posix()))
        session.commit()

    unlink = Path.unlink

    def unlink_unlocked(path: Path, **kwargs: Any) -> None:
        if path == root / "locked.png":
            raise PermissionError("文件占用")
        unlink(path, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink_unlocked)
    selected = None if whole_cache else {root / "removed.png", root / "locked.png"}
    metrics["queries"] = 0
    with pytest.raises(HTTPException, match="文件占用") as error:
        system_routes._delete_cache_images("emoji", selected)
    assert error.value.status_code == 500
    assert f"已删除 {5 if whole_cache else 2} 个文件、{3 if whole_cache else 1} 条记录" in error.value.detail
    assert metrics["sessions"] == 1
    assert metrics["queries"] == 2  # 一次读取、一次批量删除
    remaining = {"locked", "outside"} if whole_cache else {"locked", "outside", "missing", "unselected"}
    with Session(engine) as session:
        assert set(session.exec(select(Images.image_hash))) == remaining
    assert {path.stem for path in thumbs.iterdir()} == remaining
    assert {path.stem for path in root.iterdir()} == remaining - {"outside", "missing"}
    assert set(manager._emoji_by_hash) == remaining - {"missing"}
    assert manager._emoji_num == len(manager._emoji_by_hash) == len(manager.emojis)

    monkeypatch.setattr(Path, "unlink", unlink)
    result = system_routes._cleanup_local_cache_response(system_routes.LocalCacheCleanupRequest(target="emoji"))
    assert result.success and result.removed_records == len(remaining) - 1
    assert not list(root.iterdir())
    assert set(manager._emoji_by_hash) == {"outside"}
    engine.dispose()


def test_emoji_stats_single_pass_counts_and_catalog_sync_pbt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rng = random.Random(20261207)

    # 1. 随机属性验证 get_emoji_stats 将 7 个 COUNT 查询合并为 1 条聚合 SQL（加上格式和 Top10 共 3 条查询）
    now = datetime.now()
    for _ in range(25):
        engine, metrics, fake_get_db_session = _make_sqlite_harness()
        monkeypatch.setattr(emoji_routes, "get_db_session", fake_get_db_session)

        rows: List[Tuple[bool, bool, bool, bool, str]] = []
        with Session(engine) as session:
            for idx in range(rng.randint(0, 24)):
                is_reg = rng.choice([True, False])
                is_ban = rng.choice([True, False])
                is_lock = rng.choice([True, False])
                is_recent = rng.choice([True, False])
                desc = rng.choice(["", "   ", f"开心,激动_{idx}"])
                rec_time = now - timedelta(days=2 if is_recent else 15)
                rows.append((is_reg, is_ban, is_lock, is_recent, desc))
                session.add(
                    Images(
                        image_hash=f"hash-{idx}",
                        description=desc,
                        full_path=f"data/emoji/e-{idx}.png",
                        image_type=ImageType.EMOJI,
                        query_count=rng.randint(0, 50),
                        is_registered=is_reg,
                        is_banned=is_ban,
                        is_locked=is_lock,
                        record_time=rec_time,
                    )
                )
            # 同时混入普通 IMAGE 类型记录，确保统计严格限定于 ImageType.EMOJI
            session.add(
                Images(
                    image_hash="normal-image",
                    description="普通图片",
                    full_path="data/images/pic.jpg",
                    image_type=ImageType.IMAGE,
                    is_registered=True,
                    record_time=now,
                )
            )
            session.commit()

        metrics["sessions"] = 0
        metrics["queries"] = 0
        stats = emoji_routes.get_emoji_stats()["data"]
        assert metrics["sessions"] == 1
        assert metrics["queries"] == 3
        expected_reg = sum(1 for r, _, _, _, _ in rows if r)
        expected_adopted = sum(1 for r, b, _, _, _ in rows if r and not b)
        expected_ban = sum(1 for _, b, _, _, _ in rows if b)
        assert stats["total"] == len(rows)
        assert stats["locked"] == sum(1 for _, _, lk, _, _ in rows if lk)
        assert stats["recent_count"] == sum(1 for _, _, _, rc, _ in rows if rc)
        assert stats["registered"] == expected_reg
        assert stats["adopted"] == expected_adopted
        assert stats["banned"] == expected_ban
        assert stats["discarded"] == expected_ban
        assert stats["unregistered"] == len(rows) - expected_reg
        assert stats["known"] == sum(1 for r, b, _, _, d in rows if (not r and not b and d.strip() != ""))
        assert stats["unknown"] == sum(1 for r, b, _, _, d in rows if (not r and not b and d.strip() == ""))
        assert stats["adopted"] + stats["discarded"] + stats["known"] + stats["unknown"] == stats["total"]

    # 2. 验证 EmojiManager 目录在跨线程主事件循环调度下保持 emojis / _emoji_by_hash / _emoji_num 严格一致
    manager = EmojiManager()
    monkeypatch.setattr(emoji_manager_module, "emoji_manager", manager)

    loop = asyncio.new_event_loop()
    ready = threading.Event()

    def _run_main_loop() -> None:
        asyncio.set_event_loop(loop)
        ready.set()
        loop.run_forever()

    loop_thread = threading.Thread(target=_run_main_loop, daemon=True)
    loop_thread.start()
    ready.wait(timeout=5)
    monkeypatch.setattr(runtime_loop, "get_main_loop", lambda: loop)

    try:
        expected_catalog: Dict[str, str] = {}
        for step in range(40):
            op = rng.choice(["publish_batch", "remove", "update"])
            if op == "publish_batch" or not expected_catalog:
                batch: List[MaiEmoji] = []
                for sub in range(rng.randint(1, 4)):
                    ehash = f"eh-{rng.randint(1, 12)}"
                    fp = tmp_path / f"{ehash}.png"
                    fp.write_bytes(b"img")
                    em = MaiEmoji(full_path=fp)
                    em.file_hash = ehash
                    em.description = f"情绪_{step % 5},开心_{sub}"
                    batch.append(em)
                    expected_catalog[ehash] = em.description
                emoji_routes._publish_emojis_to_memory(batch)
            elif op == "remove":
                sample_hashes = rng.sample(
                    list(expected_catalog.keys()),
                    k=rng.randint(1, max(1, len(expected_catalog) // 2)),
                )
                for h in sample_hashes:
                    expected_catalog.pop(h, None)
                emoji_routes._remove_emojis_from_memory(sample_hashes)
            else:
                target_hash = rng.choice(list(expected_catalog.keys()))
                new_desc = f"新标签_{step},激动"
                expected_catalog[target_hash] = new_desc
                fp = tmp_path / f"{target_hash}.png"
                fp.write_bytes(b"img")
                updated_em = MaiEmoji(full_path=fp)
                updated_em.file_hash = target_hash
                updated_em.description = new_desc
                emoji_routes._publish_emojis_to_memory([updated_em])

            assert manager._emoji_num == len(expected_catalog)
            assert len(manager.emojis) == len(expected_catalog)
            assert set(manager._emoji_by_hash.keys()) == set(expected_catalog.keys())
            for h, desc in expected_catalog.items():
                cached_emoji = manager.get_emoji_by_hash(h)
                assert cached_emoji is not None
                assert cached_emoji.description == desc
                assert cached_emoji.normalized_emotions == [
                    tag.lower() for tag in _normalize_emoji_tag_text(desc)
                ]
    finally:
        manager.shutdown()
        loop.call_soon_threadsafe(loop.stop)
        loop_thread.join(timeout=5)
        loop.close()


def test_reasoning_all_stages_summary_cache_and_batch_session_names(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolved_root = tmp_path.resolve()
    monkeypatch.setattr(reasoning_routes, "PROMPT_LOG_ROOT", resolved_root)
    tmp_path = resolved_root
    monkeypatch.setattr(
        reasoning_routes,
        "_list_session_infos",
        lambda _stage, names: [
            reasoning_routes.ReasoningPromptSessionInfo(name=name, display_name=name, chat_type="group")
            for name in names
        ],
    )
    reasoning_routes._cached_stage_prompt_file_record.cache_clear()
    reasoning_routes._cached_jargon_learning_update_info.cache_clear()

    planner_files: List[Path] = []
    for idx in range(14):
        stem = 200_000 + idx * 1_000
        p = tmp_path / "planner" / "chat-p" / f"{stem}.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        action_name = "reply" if idx % 2 == 0 else "skip_turn"
        p.write_text(
            json.dumps(
                {
                    "metadata": {"model_name": "planner-m", "duration_ms": 15 + idx},
                    "output_items": [
                        {
                            "item_type": "FunctionCallItem",
                            "tool_call": {
                                "call_id": f"call-{idx}",
                                "func_name": action_name,
                                "args": {"reason": f"plan-reason-{idx}"},
                            },
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        os.utime(p, ns=(stem * 1_000_000, stem * 1_000_000))
        planner_files.append(p)

    for idx, inf_stage in enumerate(("with_context", "content_only", "compare")):
        stem = 500_000 + idx * 100
        jp = tmp_path / "jargon_learning_update" / "chat-p" / f"{stem}.json"
        jp.parent.mkdir(parents=True, exist_ok=True)
        jp.write_text(
            json.dumps(
                {
                    "request": {
                        "selection_reason": f"词条: 绝绝子\n推断阶段: {inf_stage}",
                    },
                    "metadata": {"model_name": "jargon-m", "duration_ms": 8},
                    "output_items": [{"item_type": "AssistantMessageItem", "parts": [{"type": "text", "text": "含义更新"}]}],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        os.utime(jp, ns=(stem * 1_000_000, stem * 1_000_000))

    err_file = tmp_path / "llm_error" / "chat-p" / "700000.json"
    err_file.parent.mkdir(parents=True, exist_ok=True)
    err_file.write_text(
        json.dumps(
            {
                "metadata": {"model_name": "err-m", "duration_ms": 50, "status": "failed"},
                "generation_attempts": [{"error": {"message": "rate limit exceeded"}}],
                "output_items": [],
            }
        ),
        encoding="utf-8",
    )
    os.utime(err_file, ns=(700_000_000_000, 700_000_000_000))

    queries = [
        {"stage": "planner", "session": "chat-p", "action": "", "search": "", "target_stem": "", "page": 1, "page_size": 10},
        {"stage": "planner", "session": "chat-p", "action": "reply", "search": "", "target_stem": "", "page": 1, "page_size": 10},
        {"stage": "planner", "session": "chat-p", "action": "", "search": "skip_turn", "target_stem": "", "page": 1, "page_size": 10},
        {"stage": "jargon_learning_update", "session": "chat-p", "action": "", "search": "", "target_stem": "", "page": 1, "page_size": 10},
        {"stage": "llm_error", "session": "chat-p", "action": "", "search": "rate limit", "target_stem": "", "page": 1, "page_size": 10},
    ]

    with monkeypatch.context() as uncached:
        uncached.setattr(
            reasoning_routes,
            "_hydrate_cached_stage_prompt_file_record",
            reasoning_routes._hydrate_prompt_file_record,
        )
        expected = [reasoning_routes.list_reasoning_prompt_files(**q).model_dump() for q in queries]

    assert expected[1]["total"] == 7
    assert expected[3]["total"] == 1
    assert expected[3]["items"][0]["display_title"] == "绝绝子"
    assert expected[4]["total"] == 1

    reads: List[str] = []
    orig_load = reasoning_routes._load_prompt_json

    def counted_load(path: Path) -> Dict[str, Any]:
        reads.append(path.name)
        return orig_load(path)

    monkeypatch.setattr(reasoning_routes, "_load_prompt_json", counted_load)
    actual_cold = [reasoning_routes.list_reasoning_prompt_files(**q).model_dump() for q in queries]
    assert actual_cold == expected
    assert len(reads) > 0

    reads.clear()
    actual_warm = [reasoning_routes.list_reasoning_prompt_files(**q).model_dump() for q in queries]
    assert actual_warm == expected
    assert reads == []

    planner_records = reasoning_routes._collect_prompt_file_records_for_session("planner", "chat-p", {})
    hydrated = reasoning_routes._hydrate_prompt_file_records(
        planner_records,
        include_previews=False,
        include_action_preview=True,
        include_output_preview=True,
    )
    hydrated[0].action_preview = "mutated-action"
    hydrated_again = reasoning_routes._hydrate_prompt_file_records(
        planner_records,
        include_previews=False,
        include_action_preview=True,
        include_output_preview=True,
    )
    assert hydrated_again[0].action_preview != "mutated-action"

    changed_file = planner_files[0]
    st = changed_file.stat()
    changed_file.write_text(
        changed_file.read_text(encoding="utf-8").replace('"reply"', '"custom_tool_xyz"'),
        encoding="utf-8",
    )
    os.utime(changed_file, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    reads.clear()
    search_updated = reasoning_routes.list_reasoning_prompt_files(
        stage="planner",
        session="chat-p",
        action="custom_tool_xyz",
        search="",
        target_stem="",
        page=1,
        page_size=10,
    )
    assert search_updated.total == 1
    assert reads == [changed_file.name]

    engine, metrics, fake_get_db_session = _make_sqlite_harness()
    monkeypatch.setattr(reasoning_routes, "get_db_session", fake_get_db_session)
    now = datetime(2026, 6, 1, 12, 0, 0)
    with Session(engine) as session:
        for idx in range(20):
            session.add(
                Messages(
                    message_id=f"rm-{idx}",
                    timestamp=now + timedelta(seconds=idx),
                    session_id=f"rs-{idx:02d}",
                    platform="qq",
                    user_id=f"ru-{idx}",
                    user_nickname=f"推理用户-{idx}",
                    group_id=f"rg-{idx}",
                    group_name=f"推理群-{idx:02d}",
                    raw_content=b"",
                )
            )
        session.commit()

    metrics["queries"] = 0
    with fake_get_db_session() as db_session:
        batch_names = reasoning_routes.batch_latest_message_display_names(
            [f"rs-{idx:02d}" for idx in range(20)],
            db_session,
        )
    assert metrics["queries"] == 1
    assert batch_names["rs-19"] == "推理群-19"


def _make_png_bytes() -> bytes:
    buf = BytesIO()
    Image.new("RGBA", (8, 8), (12, 34, 56, 255)).save(buf, format="PNG")
    return buf.getvalue()


def test_emoji_update_enforces_registered_banned_mutual_exclusion_pbt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.emoji_system import semantic_match

    engine, _metrics, fake_get_db_session = _make_sqlite_harness()
    monkeypatch.setattr(emoji_routes, "get_db_session", fake_get_db_session)
    monkeypatch.setattr(semantic_match, "schedule_emoji_index", lambda *_a, **_k: None)

    published_hashes: List[str] = []
    removed_batches: List[List[str]] = []

    async def allow_review(_target: Any) -> bool:
        return True

    fake_manager = SimpleNamespace(
        review_emoji_for_registration=allow_review,
        publish_registered_emoji=lambda item: published_hashes.append(item.file_hash),
        remove_emojis_by_hash=lambda hashes: removed_batches.append(list(hashes)),
    )
    monkeypatch.setattr(emoji_manager_module, "emoji_manager", fake_manager)

    emoji_file = tmp_path / "e-mutex.png"
    emoji_file.write_bytes(_make_png_bytes())
    monkeypatch.setattr(emoji_routes, "resolve_stored_image_path", lambda _p: emoji_file)
    monkeypatch.setattr(image_data_model_module, "resolve_stored_image_path", lambda _p: emoji_file)

    with Session(engine) as session:
        session.add(
            Images(
                id=1,
                image_hash="hash-mutex-1",
                description="开心",
                full_path=str(emoji_file),
                image_type=ImageType.EMOJI,
                is_registered=True,
                is_banned=False,
            )
        )
        # 历史同时为 True 的脏数据
        session.add(
            Images(
                id=2,
                image_hash="hash-mutex-dirty",
                description="旧脏数据",
                full_path=str(emoji_file),
                image_type=ImageType.EMOJI,
                is_registered=True,
                is_banned=True,
            )
        )
        session.commit()

    async def _run() -> None:
        with pytest.raises(HTTPException) as exc_info:
            await emoji_routes.update_emoji(
                1,
                emoji_schemas.EmojiUpdateRequest(is_registered=True, is_banned=True),
            )
        assert exc_info.value.status_code == 400

        # 禁用已注册表情：自动清除 is_registered 并从内存目录移除
        banned_resp = await emoji_routes.update_emoji(
            1,
            emoji_schemas.EmojiUpdateRequest(is_banned=True),
        )
        assert banned_resp.data is not None
        assert banned_resp.data.is_banned is True
        assert banned_resp.data.is_registered is False
        assert removed_batches[-1] == ["hash-mutex-1"]

        # 重新注册已禁用表情：自动清除 is_banned 并发布到内存目录
        reg_resp = await emoji_routes.update_emoji(
            1,
            emoji_schemas.EmojiUpdateRequest(is_registered=True),
        )
        assert reg_resp.data is not None
        assert reg_resp.data.is_registered is True
        assert reg_resp.data.is_banned is False
        assert published_hashes[-1] == "hash-mutex-1"

        # 更新历史脏数据的描述时，以禁用优先消除互斥违例
        dirty_resp = await emoji_routes.update_emoji(
            2,
            emoji_schemas.EmojiUpdateRequest(description="修正后"),
        )
        assert dirty_resp.data is not None
        assert not (dirty_resp.data.is_registered and dirty_resp.data.is_banned)
        assert dirty_resp.data.is_banned is True
        assert dirty_resp.data.is_registered is False

    asyncio.run(_run())
    engine.dispose()


def test_emoji_registration_review_and_upload_invariants(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.emoji_system import semantic_match

    # 验证 support 模块封装了锁与状态且移除冗余导出的属性
    assert not hasattr(emoji_support, "EMOJI_REGISTERED_DIR")
    assert not hasattr(emoji_support, "get_thumbnail_executor")
    assert not hasattr(emoji_support, "get_generating_lock")
    assert not hasattr(emoji_support, "get_generating_thumbnails")
    assert not hasattr(emoji_support, "background_generate_thumbnail")

    engine, _metrics, fake_get_db_session = _make_sqlite_harness()
    monkeypatch.setattr(emoji_routes, "get_db_session", fake_get_db_session)
    monkeypatch.setattr(emoji_routes, "EMOJI_DIR", tmp_path)
    monkeypatch.setattr(emoji_routes, "resolve_stored_image_path", lambda p: Path(p))
    monkeypatch.setattr(emoji_routes, "serialize_stored_image_path", lambda p: str(p))
    monkeypatch.setattr(image_data_model_module, "resolve_stored_image_path", lambda p: Path(p))
    monkeypatch.setattr(semantic_match, "schedule_emoji_index", lambda *_a, **_k: None)

    published: List[str] = []
    removed: List[List[str]] = []
    review_flags = {"result": False, "saw_loop": False}

    main_loop = asyncio.new_event_loop()
    ready = threading.Event()

    def _run_loop() -> None:
        asyncio.set_event_loop(main_loop)
        ready.set()
        main_loop.run_forever()

    thread = threading.Thread(target=_run_loop, daemon=True)
    thread.start()
    ready.wait(timeout=5)
    monkeypatch.setattr(runtime_loop, "get_main_loop", lambda: main_loop)

    async def fake_review(target: MaiEmoji) -> bool:
        assert asyncio.get_running_loop() is main_loop
        assert target.image_format == "png"
        review_flags["saw_loop"] = True
        return review_flags["result"]

    fake_manager = SimpleNamespace(
        review_emoji_for_registration=fake_review,
        publish_registered_emoji=lambda item: published.append(item.file_hash),
        publish_registered_emojis=lambda items: published.extend(item.file_hash for item in items),
        remove_emojis_by_hash=lambda hashes: removed.append(list(hashes)),
    )
    monkeypatch.setattr(emoji_manager_module, "emoji_manager", fake_manager)

    try:
        png_bytes = _make_png_bytes()

        async def _run_async_checks() -> None:
            # 1. upload_emoji(is_registered=False) 应入库未注册态且不进内存
            upload_file_1 = UploadFile(
                filename="a.png",
                file=BytesIO(png_bytes),
                headers=Headers({"content-type": "image/png"}),
            )
            resp_unreg = await emoji_routes.upload_emoji(
                file=upload_file_1,
                description="未注册上传",
                is_registered=False,
            )
            assert resp_unreg.data is not None
            assert resp_unreg.data.is_registered is False
            assert published == []

            # 2. _review_emoji_record_for_registration 未通过审核时拒绝注册
            with pytest.raises(HTTPException) as reject_exc:
                await emoji_routes.update_emoji(
                    resp_unreg.data.id,
                    emoji_schemas.EmojiUpdateRequest(is_registered=True),
                )
            assert reject_exc.value.status_code == 400
            assert review_flags["saw_loop"] is True

            # 3. 覆盖已注册表情为 is_registered=False 时应同步从内存目录移出
            review_flags["result"] = True
            await emoji_routes.update_emoji(
                resp_unreg.data.id,
                emoji_schemas.EmojiUpdateRequest(is_registered=True),
            )
            assert len(published) == 1

            upload_file_2 = UploadFile(
                filename="a.png",
                file=BytesIO(png_bytes),
                headers=Headers({"content-type": "image/png"}),
            )
            resp_overwrite_unreg = await emoji_routes.upload_emoji(
                file=upload_file_2,
                description="取消注册覆盖",
                is_registered=False,
                overwrite=True,
            )
            assert resp_overwrite_unreg.data is not None
            assert resp_overwrite_unreg.data.is_registered is False
            assert resp_unreg.data.emoji_hash in removed[-1]

        asyncio.run(_run_async_checks())

        # 4. batch_upload_emoji 对损坏 PNG 或单文件存储失败应记录到 failed/details，不因单文件异常中止整批上传
        bad_upload = UploadFile(
            filename="corrupt.png",
            file=BytesIO(b"\x89PNG\r\n\x1a\ncorrupt-payload"),
            headers=Headers({"content-type": "image/png"}),
        )
        batch_bad = emoji_routes.batch_upload_emoji(files=[bad_upload], emotion="困惑", is_registered=False)
        assert batch_bad["failed"] == 1
        assert batch_bad["uploaded"] == 0

        orig_save = emoji_routes._save_uploaded_emoji_file
        save_calls = {"count": 0}

        def fail_first_save(*args: Any, **kwargs: Any) -> str:
            save_calls["count"] += 1
            if save_calls["count"] == 1:
                raise OSError("disk full")
            return orig_save(*args, **kwargs)

        monkeypatch.setattr(emoji_routes, "_save_uploaded_emoji_file", fail_first_save)
        failing_upload = UploadFile(
            filename="fail_save.png",
            file=BytesIO(_make_png_bytes() + b"\x00"),
            headers=Headers({"content-type": "image/png"}),
        )
        succeeding_upload = UploadFile(
            filename="succeed_save.png",
            file=BytesIO(_make_png_bytes() + b"\x01"),
            headers=Headers({"content-type": "image/png"}),
        )
        batch_partial = emoji_routes.batch_upload_emoji(
            files=[failing_upload, succeeding_upload],
            emotion="开心",
            is_registered=True,
        )
        assert batch_partial["failed"] == 1
        assert batch_partial["uploaded"] == 1
        assert batch_partial["details"][0] == {"filename": "fail_save.png", "success": False, "error": "disk full"}
        assert batch_partial["details"][1]["filename"] == "succeed_save.png"
        assert batch_partial["details"][1]["success"] is True
    finally:
        main_loop.call_soon_threadsafe(main_loop.stop)
        thread.join(timeout=5)
        main_loop.close()
        engine.dispose()


def test_expression_chat_and_group_routes_reuse_session_and_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert not hasattr(expression_routes, "read_expression_vector_index_payload")

    engine = create_engine("sqlite:///:memory:")
    SQLModel.metadata.create_all(engine)
    metrics = {"sessions": 0, "nested_sessions": 0, "load_chat_sessions_calls": 0}
    depth = {"count": 0}

    @contextmanager
    def tracked_get_db_session(*_args: Any, **_kwargs: Any) -> Iterator[Session]:
        metrics["sessions"] += 1
        if depth["count"] > 0:
            metrics["nested_sessions"] += 1
        depth["count"] += 1
        try:
            with Session(engine) as session:
                yield session
                session.commit()
        finally:
            depth["count"] -= 1

    monkeypatch.setattr(expression_routes, "get_db_session", tracked_get_db_session)
    monkeypatch.setattr(sharing_group_service, "get_db_session", tracked_get_db_session)
    monkeypatch.setattr(sharing_group_service, "_snapshot", None)
    monkeypatch.setattr(
        expression_routes,
        "get_configured_platform_accounts",
        lambda: {("qq", "bot-1")},
    )
    monkeypatch.setattr(
        expression_routes.global_config.expression,
        "learning_list",
        [{"platform": "qq", "item_id": "g-101", "type": "group", "use": True, "learn": False}],
    )

    orig_load_chat_sessions = expression_routes.load_chat_sessions

    def counted_load_chat_sessions(session_ids: List[str], db_session: Session) -> Dict[str, ChatSession]:
        metrics["load_chat_sessions_calls"] += 1
        return orig_load_chat_sessions(session_ids, db_session)

    monkeypatch.setattr(expression_routes, "load_chat_sessions", counted_load_chat_sessions)
    monkeypatch.setattr(
        expression_routes,
        "_chat_manager",
        SimpleNamespace(get_session_name=lambda sid: None, get_session_by_session_id=lambda sid: None),
    )

    now_dt = datetime(2026, 6, 1, 12, 0, 0)
    now_ts = now_dt.timestamp()
    with Session(engine) as session:
        session.add(
            ChatSession(
                session_id="expr-s1",
                platform="qq",
                account_id="bot-1",
                user_id=None,
                group_id="g-101",
                group_name="测试群 101",
                created_timestamp=now_dt,
                last_active_timestamp=now_dt,
            )
        )
        session.add(
            ChatSession(
                session_id="expr-s2",
                platform="qq",
                account_id="bot-1",
                user_id="u-202",
                user_nickname="测试用户 202",
                created_timestamp=now_dt,
                last_active_timestamp=now_dt,
            )
        )
        session.add(
            Expression(
                situation="你好",
                style="自然",
                content_list="[]",
                count=2,
                last_active_time=datetime(2026, 6, 1, 12, 0, 0),
                create_time=datetime(2026, 6, 1, 10, 0, 0),
                session_id="expr-s1",
            )
        )
        session.add(
            SharingGroup(
                id="eg-1",
                name="表达测试组",
                color="#3b82f6",
                enabled=True,
                created_at=now_ts,
                updated_at=now_ts,
            )
        )
        session.add(SharingGroupCapability(group_id="eg-1", capability="expression", enabled=True))
        session.add(SharingGroupMember(group_id="eg-1", session_id="expr-s1", created_at=now_ts))
        session.add(SharingGroupMember(group_id="eg-1", session_id="expr-s2", created_at=now_ts))
        session.add(SharingGroupMigration(source="config-v1-complete", payload="{}", migrated_at=now_ts))
        session.commit()

    metrics["sessions"] = 0
    metrics["nested_sessions"] = 0
    metrics["load_chat_sessions_calls"] = 0
    chat_list_resp = expression_routes.get_chat_list(include_legacy=False)
    assert metrics["sessions"] == 1
    assert metrics["nested_sessions"] == 0
    assert metrics["load_chat_sessions_calls"] == 1
    assert [item.chat_id for item in chat_list_resp.data] == ["expr-s1"]
    assert chat_list_resp.data[0].chat_name == "测试群 101"
    assert chat_list_resp.data[0].use_expression is True
    assert chat_list_resp.data[0].enable_learning is False

    metrics["sessions"] = 0
    metrics["nested_sessions"] = 0
    metrics["load_chat_sessions_calls"] = 0
    targets_resp = expression_routes.get_chat_targets(include_legacy=False)
    assert metrics["sessions"] == 1
    assert metrics["nested_sessions"] == 0
    assert metrics["load_chat_sessions_calls"] == 0
    assert {item.chat_id for item in targets_resp.data} == {"expr-s1", "expr-s2"}

    metrics["nested_sessions"] = 0
    metrics["load_chat_sessions_calls"] = 0
    groups_resp = expression_routes.get_expression_groups(include_legacy=False)
    assert metrics["nested_sessions"] == 0
    assert metrics["load_chat_sessions_calls"] == 1
    assert len(groups_resp.data) == 1
    assert groups_resp.data[0].chat_ids == ["expr-s1"]
    assert [m.chat_name for m in groups_resp.data[0].members] == ["测试群 101"]
    engine.dispose()


def test_jargon_visibility_names_groups_and_chunked_import_invariants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert not hasattr(jargon_routes, "get_primary_session_id")
    assert not hasattr(jargon_routes, "build_session_id_dict_for_session")
    assert not hasattr(jargon_routes, "build_jargon_list_select")

    engine = create_engine("sqlite:///:memory:")
    SQLModel.metadata.create_all(engine)
    metrics = {"sessions": 0, "nested_sessions": 0, "queries": 0}
    depth = {"count": 0}

    @event.listens_for(engine, "before_cursor_execute")
    def _count_query(_conn: Any, _cursor: Any, statement: str, _params: Any, _context: Any, _executemany: Any) -> None:
        normalized = statement.strip().upper()
        if normalized.startswith(("SELECT", "INSERT", "UPDATE", "DELETE")):
            metrics["queries"] += 1

    @contextmanager
    def tracked_get_db_session(*_args: Any, **_kwargs: Any) -> Iterator[Session]:
        metrics["sessions"] += 1
        if depth["count"] > 0:
            metrics["nested_sessions"] += 1
        depth["count"] += 1
        try:
            with Session(engine) as session:
                try:
                    yield session
                    session.commit()
                except Exception:
                    session.rollback()
                    raise
        finally:
            depth["count"] -= 1

    for mod in (jargon_routes, sharing_group_service, jargon_scope_service):
        monkeypatch.setattr(mod, "get_db_session", tracked_get_db_session)
    monkeypatch.setattr(sharing_group_service, "_snapshot", None)

    fake_chat_mgr = SimpleNamespace(
        get_existing_session_by_session_id=lambda sid: (
            SimpleNamespace(session_id=sid, is_group_session=(sid != "chat-u1"))
            if sid in {"chat-g1", "chat-g2", "chat-u1"}
            else None
        ),
        get_session_name=lambda sid: "管理器群1" if sid == "chat-g1" else None,
        get_session_by_session_id=lambda sid: None,
    )
    monkeypatch.setattr(jargon_routes, "_chat_manager", fake_chat_mgr)
    monkeypatch.setattr(jargon_routes, "_IMPORT_CHUNK_SIZE", 5)

    now = datetime(2026, 6, 1, 12, 0, 0)
    now_ts = now.timestamp()
    with Session(engine) as session:
        session.add(
            ChatSession(
                session_id="chat-g1",
                platform="qq",
                account_id="acc-1",
                user_id=None,
                group_id="1001",
                group_name="黑话群1",
                created_timestamp=now,
                last_active_timestamp=now,
            )
        )
        session.add(
            ChatSession(
                session_id="chat-g2",
                platform="qq",
                account_id="acc-1",
                user_id=None,
                group_id="1002",
                group_name="黑话群2",
                created_timestamp=now,
                last_active_timestamp=now,
            )
        )
        session.add(
            ChatSession(
                session_id="chat-u1",
                platform="qq",
                account_id="acc-1",
                user_id="2001",
                user_nickname="黑话私聊",
                created_timestamp=now,
                last_active_timestamp=now,
            )
        )
        session.add(
            SharingGroup(
                id="jg-1",
                name="黑话互通组",
                color="#10b981",
                enabled=True,
                created_at=now_ts,
                updated_at=now_ts,
            )
        )
        session.add(SharingGroupCapability(group_id="jg-1", capability="jargon", enabled=True))
        session.add(SharingGroupMember(group_id="jg-1", session_id="chat-g1", created_at=now_ts))
        session.add(SharingGroupMember(group_id="jg-1", session_id="chat-g2", created_at=now_ts))
        session.add(SharingGroupMigration(source="config-v1-complete", payload="{}", migrated_at=now_ts))
        session.add(
            Jargon(
                id=1,
                content="组内词",
                meaning="组内含义",
                scope_kind="group",
                scope_id="jg-1",
                is_global=False,
                session_id_dict=json.dumps({"chat-g1": 1}),
            )
        )
        session.add(
            Jargon(
                id=2,
                content="全球词",
                meaning="旧全球含义",
                scope_kind="global",
                scope_id="",
                is_global=True,
                allow_update=True,
                session_id_dict="{}",
            )
        )
        session.add(
            Jargon(
                id=3,
                content="私聊专属词",
                meaning="仅私聊",
                scope_kind="chat",
                scope_id="chat-u1",
                is_global=False,
                session_id_dict=json.dumps({"chat-u1": 1}),
            )
        )
        session.commit()

    # 1. visible_in_chats / get_jargon_list / get_jargon_groups 无嵌套 session
    metrics["nested_sessions"] = 0
    metrics["sessions"] = 0
    visible_resp = jargon_routes.get_jargon_list(
        page=1,
        page_size=20,
        search=None,
        session_id="chat-g1",
        session_ids=None,
        jargon_status=None,
        is_jargon=None,
        is_complete=None,
        is_global=None,
        grouped=False,
        compact=False,
        group_id=None,
        sort_by="time",
    )
    assert metrics["sessions"] == 1
    assert metrics["nested_sessions"] == 0
    assert {item["content"] for item in visible_resp.data} == {"组内词", "全球词"}

    list_resp = jargon_routes.get_jargon_list(
        page=1,
        page_size=20,
        search=None,
        session_id="chat-g1",
        session_ids=None,
        jargon_status=None,
        is_jargon=None,
        is_complete=None,
        is_global=False,
        grouped=False,
        compact=False,
        group_id=None,
        sort_by="time",
    )
    assert metrics["nested_sessions"] == 0
    assert [item["content"] for item in list_resp.data] == ["组内词"]
    assert list_resp.data[0]["chat_name"] == "黑话群1"
    with Session(engine) as check_session:
        batch_map = jargon_routes.build_session_display_name_cache(
            ["chat-g1", "chat-g2", "chat-u1"],
            check_session,
            include_message_fallback=True,
        )
        single_name = jargon_routes.get_display_name_for_session_id("chat-g1", check_session)
    assert batch_map["chat-g1"] == single_name == "黑话群1"

    metrics["nested_sessions"] = 0
    metrics["queries"] = 0
    groups_resp = jargon_routes.get_jargon_groups()
    assert metrics["nested_sessions"] == 0
    assert len(groups_resp.data) == 1
    assert groups_resp.data[0].jargon_count == 1
    assert {m.session_id for m in groups_resp.data[0].members} == {"chat-g1", "chat-g2"}

    # 2. create_jargon / update_jargon 释放 BEGIN IMMEDIATE 写锁后再构名（写锁外另起读会话）
    metrics["sessions"] = 0
    metrics["nested_sessions"] = 0
    created = jargon_routes.create_jargon(
        jargon_routes.JargonCreateRequest(
            content="锁外构名",
            meaning="解释",
            session_id="chat-u1",
            session_ids=None,
            is_global=False,
        )
    )
    assert metrics["sessions"] == 2
    assert metrics["nested_sessions"] == 0
    assert created.data is not None
    assert created.data.chat_name == "黑话私聊的私聊"

    metrics["sessions"] = 0
    metrics["nested_sessions"] = 0
    updated = jargon_routes.update_jargon(
        created.data.id,
        jargon_routes.JargonUpdateRequest(meaning="锁外更新释义"),
    )
    assert metrics["sessions"] == 2
    assert metrics["nested_sessions"] == 0
    assert updated.data is not None
    assert updated.data.chat_name == "黑话私聊的私聊"
    assert updated.data.meaning == "锁外更新释义"

    # 3. import_jargons 按分块批量预判去重、合并 flush、关联 global excerpt
    import_items = [
        jargon_routes.JargonImportItem(content="全球词", meaning="新含义", excerpt="这是一段原话上下文"),
        jargon_routes.JargonImportItem(content="全球词", meaning="重复同批"),
        *[
            jargon_routes.JargonImportItem(content=f"批量词-{idx}", meaning=f"释义-{idx}")
            for idx in range(7)
        ],
    ]
    import_resp = jargon_routes.import_jargons(
        jargon_routes.JargonImportRequest(
            target_session_ids=["chat-u1"],
            is_global=False,
            conflict_strategy="overwrite",
            jargons=import_items,
        )
    )
    assert import_resp.imported_count == 9
    assert import_resp.skipped_count == 0
    with Session(engine) as session:
        chat_globals = session.exec(
            select(Jargon).where(Jargon.scope_kind == "chat", Jargon.scope_id == "chat-u1", Jargon.content == "全球词")
        ).all()
        assert len(chat_globals) == 1
        assert chat_globals[0].meaning == "重复同批"
        evidence_rows = session.exec(select(JargonLearningRecord)).all()
        assert len(evidence_rows) == 1
        assert "这是一段原话上下文" in evidence_rows[0].excerpt
        links = session.exec(select(JargonEvidenceLink)).all()
        assert len(links) == 2

    skip_resp = jargon_routes.import_jargons(
        jargon_routes.JargonImportRequest(
            target_session_ids=["chat-u1"],
            is_global=False,
            conflict_strategy="skip",
            jargons=[
                jargon_routes.JargonImportItem(content="批量词-0", meaning="应跳过"),
                jargon_routes.JargonImportItem(content="新词-extra", meaning="新增"),
                jargon_routes.JargonImportItem(content="新词-extra", meaning="同批重复应跳过"),
            ],
        )
    )
    assert skip_resp.imported_count == 1
    assert skip_resp.skipped_count == 2

    engine.dispose()
