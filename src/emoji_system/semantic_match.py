"""按表达意图匹配已注册表情。"""

from datetime import datetime
from hashlib import sha256
from math import exp, isfinite
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from pydantic import BaseModel, Field, field_validator, model_validator

import asyncio
import json
import numpy as np
import random
import sqlite3
import threading

from src.common.data_models.embedding_service_data_models import EmbeddingResult
from src.common.data_models.image_data_model import MaiEmoji
from src.common.llm_json import validate_llm_json
from src.common.logger import get_logger
from src.common.paths import get_instance_root
from src.common.runtime_loop import get_main_loop
from src.config.config import config_manager
from src.services.embedding_service import EmbeddingServiceClient, resolve_embedding_model_fingerprint

from .emoji_manager import RECENT_EMOJI_WINDOW, emoji_manager

logger = get_logger("emoji_semantic_index")
_index_path = get_instance_root() / "data" / "emoji_semantic_index.sqlite3"
_index_lock = asyncio.Lock()
_tag_lock = asyncio.Lock()
_pending: Dict[str, asyncio.Task[None]] = {}
_backfill_cursor = 0
_BACKFILL_BATCH_SIZE = 4
_MAX_TAGS_PER_AXIS = 5
_COOLDOWN_SECONDS = 600.0
_RECENT_USE_WEIGHT = 0.2
_MATCH_SCORE_WINDOW = 0.1
_COOLDOWN_EXPANSION_WINDOW = 0.18
_COOLDOWN_EXPANSION_MIN_SCORE = 0.3
_MATCH_TEMPERATURE = 0.05
_MATCH_CANDIDATE_LIMIT = 10


def _select_match(
    scores: Dict[str, float], emojis: Dict[str, MaiEmoji], now: datetime, recent_hashes: List[str],
) -> str:
    """在相近的高分候选中抽样，时间与最近发送次数的冷却取更严格的一项。"""
    ranked = sorted(scores, key=scores.__getitem__, reverse=True)[:_MATCH_CANDIDATE_LIMIT]
    best_score = scores[ranked[0]]
    candidates = [key for key in ranked if best_score - scores[key] <= _MATCH_SCORE_WINDOW]
    # top-1 刚发过且常规窗口没有替代时，把仍足够接近的候选放回冷却抽样，避免约 0.11 的分差锁死同一张。
    if len(candidates) == 1 and candidates[0] in recent_hashes:
        candidates.extend(
            key for key in ranked
            if key not in candidates
            and best_score - scores[key] <= _COOLDOWN_EXPANSION_WINDOW
            and scores[key] > _COOLDOWN_EXPANSION_MIN_SCORE
        )
    weights: List[float] = []
    # 从旧到新覆盖，同一表情以最后一次发送为准。
    sends_since_use = {key: len(recent_hashes) - index - 1 for index, key in enumerate(recent_hashes)}
    for key in candidates:
        last_used = emojis[key].last_used_time
        recovery = 1.0 if last_used is None else min(
            1.0, max(0.0, (now - last_used).total_seconds()) / _COOLDOWN_SECONDS,
        )
        count_recovery = min(1.0, sends_since_use.get(key, RECENT_EMOJI_WINDOW) / RECENT_EMOJI_WINDOW)
        cooldown_weight = _RECENT_USE_WEIGHT + (1.0 - _RECENT_USE_WEIGHT) * min(recovery, count_recovery)
        weights.append(exp((scores[key] - best_score) / _MATCH_TEMPERATURE) * cooldown_weight)
    return random.choices(candidates, weights=weights, k=1)[0]


class EmojiTags(BaseModel):
    emotion_tags: List[str]
    content_tags: List[str]

    @field_validator("emotion_tags", "content_tags", mode="before")
    @classmethod
    def normalize_tags(cls, value: object) -> object:
        if isinstance(value, list) and all(isinstance(tag, str) for tag in value):
            return list(dict.fromkeys(tag.strip() for tag in value if tag.strip()))
        return value

    def embedding_texts(self) -> Dict[str, str]:
        texts = {"content": "、".join(self.content_tags)} if self.content_tags else {}
        if self.emotion_tags:
            texts["emotion"] = "、".join(self.emotion_tags)
        return texts


class RecognizedEmojiTags(EmojiTags):
    emotion_tags: List[str] = Field(max_length=_MAX_TAGS_PER_AXIS)
    content_tags: List[str] = Field(max_length=_MAX_TAGS_PER_AXIS)

    @field_validator("emotion_tags", "content_tags", mode="before")
    @classmethod
    def normalize_tags(cls, value: object) -> object:
        tags = super().normalize_tags(value)
        if isinstance(tags, list):
            filtered = [tag for tag in tags if not isinstance(tag, str) or len(tag) <= 20]
            if all(isinstance(tag, str) for tag in filtered):
                return filtered[:_MAX_TAGS_PER_AXIS]
            return filtered
        return tags

    @model_validator(mode="after")
    def require_tags(self) -> "RecognizedEmojiTags":
        if not (self.emotion_tags or self.content_tags):
            raise ValueError("识别结果至少需要一个有效标签")
        return self


def _config_key() -> Optional[str]:
    config = config_manager.get_model_config()
    names = config.model_task_config.embedding.model_list
    if not names:
        return None
    models = [model for model in config.models if model.name in names]
    providers = {model.api_provider for model in models}
    payload = json.dumps([
        names,
        [model.model_dump(mode="json") for model in models],
        [(provider.name, provider.base_url) for provider in config.api_providers if provider.name in providers],
    ], sort_keys=True)
    return sha256(payload.encode("utf-8")).hexdigest()


def _model_key(result: EmbeddingResult) -> str:
    return resolve_embedding_model_fingerprint(
        model_name=result.model_name,
        model_identifier=result.model_identifier,
        api_provider=result.api_provider,
        dimension=len(result.embedding),
    )["hash"]


_db_lock = threading.Lock()
_db_connection: Optional[sqlite3.Connection] = None
_db_connection_path: Optional[Path] = None
_TAGS_CACHE: Optional[Dict[str, EmojiTags]] = None
_TAGS_CACHE_PATH: Optional[Path] = None
_VECTOR_MATRIX_CACHE: Dict[Tuple[str, str], Tuple[List[str], Dict[str, int], np.ndarray]] = {}
_VECTOR_PENDING_BUFFER: Dict[Tuple[str, str], List[Tuple[str, np.ndarray]]] = {}
_VECTOR_LABELS_CACHE: Dict[str, Set[str]] = {}
_active_raw_config_key: Optional[str] = None


def _note_config_key(raw_key: Optional[str]) -> None:
    """配置切换时丢掉旧嵌入空间的矩阵，避免继续占用内存。"""
    global _active_raw_config_key
    if not raw_key:
        return
    with _db_lock:
        if _active_raw_config_key is None or _active_raw_config_key == raw_key:
            _active_raw_config_key = raw_key
            return
        _VECTOR_MATRIX_CACHE.clear()
        _VECTOR_PENDING_BUFFER.clear()
        _VECTOR_LABELS_CACHE.clear()
        _active_raw_config_key = raw_key


def _reset_connection_locked() -> None:
    global _active_raw_config_key, _db_connection, _db_connection_path, _TAGS_CACHE, _TAGS_CACHE_PATH
    if _db_connection is not None:
        _db_connection.close()
    _db_connection = None
    _db_connection_path = None
    _TAGS_CACHE = None
    _TAGS_CACHE_PATH = None
    _VECTOR_MATRIX_CACHE.clear()
    _VECTOR_PENDING_BUFFER.clear()
    _VECTOR_LABELS_CACHE.clear()
    _active_raw_config_key = None


def _ensure_connection_locked() -> sqlite3.Connection:
    global _db_connection, _db_connection_path
    path = _index_path
    if _db_connection is not None and _db_connection_path == path:
        return _db_connection
    _reset_connection_locked()
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, check_same_thread=False)
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=NORMAL")
        connection.execute(
            "CREATE TABLE IF NOT EXISTS vectors ("
            "config TEXT, description TEXT, space TEXT, vector TEXT, "
            "PRIMARY KEY (config, description, space))"
        )
        connection.execute(
            "CREATE TABLE IF NOT EXISTS emoji_tags (image_hash TEXT PRIMARY KEY, tags TEXT NOT NULL)"
        )
        connection.commit()
    except Exception:
        connection.close()
        raise
    _db_connection = connection
    _db_connection_path = path
    return connection


def _connect_for_read_locked() -> Optional[sqlite3.Connection]:
    path = _index_path
    if _db_connection is not None and _db_connection_path == path:
        return _db_connection
    if _db_connection is not None:
        _reset_connection_locked()
    if not path.exists():
        return None
    return _ensure_connection_locked()


def _unit_float32(vector: np.ndarray) -> np.ndarray:
    array = np.asarray(vector, dtype=np.float32)
    if array.ndim != 1 or array.size == 0 or not np.isfinite(array).all():
        raise ValueError("表情包语义匹配没有有效向量。")
    norm = float(np.linalg.norm(array))
    if not isfinite(norm) or norm == 0.0:
        raise ValueError("表情包语义匹配没有有效向量。")
    return np.ascontiguousarray(array / np.float32(norm), dtype=np.float32)


def _decode_stored_vector(raw: object) -> np.ndarray:
    if isinstance(raw, (bytes, bytearray, memoryview)):
        decoded = np.frombuffer(raw, dtype=np.float32).copy()
        if decoded.size == 0 or not np.isfinite(decoded).all():
            raise ValueError("表情包语义匹配没有有效向量。")
        return decoded
    if isinstance(raw, str):
        return _unit_float32(np.asarray(json.loads(raw), dtype=np.float32))
    raise TypeError(f"无法读取表情包语义向量: {type(raw).__name__}")


def _remember_vector_locked(config_key: str, space: str, label: str, unit: np.ndarray) -> None:
    labels = _VECTOR_LABELS_CACHE.get(config_key)
    if labels is not None:
        updated_labels = set(labels)
        updated_labels.add(label)
        _VECTOR_LABELS_CACHE[config_key] = updated_labels
    cache_key = (config_key, space)
    cached = _VECTOR_MATRIX_CACHE.get(cache_key)
    if cached is None:
        return
    _descriptions, _desc_to_row, matrix = cached
    pending = _VECTOR_PENDING_BUFFER.get(cache_key)
    if matrix.size > 0 and matrix.shape[1] != unit.shape[0]:
        raise ValueError("表情包语义向量维度不一致。")
    if pending and pending[0][1].shape[0] != unit.shape[0]:
        raise ValueError("表情包语义向量维度不一致。")
    _VECTOR_PENDING_BUFFER.setdefault(cache_key, []).append((label, unit))


def _flush_pending_vectors_locked(
    cache_key: Tuple[str, str],
    cached: Tuple[List[str], Dict[str, int], np.ndarray],
) -> Tuple[List[str], Dict[str, int], np.ndarray]:
    pending = _VECTOR_PENDING_BUFFER.pop(cache_key, None)
    if not pending:
        return cached
    descriptions, desc_to_row, matrix = cached
    updated_descriptions = list(descriptions)
    updated_desc_to_row = dict(desc_to_row)
    updated_matrix = matrix
    matrix_copied = False
    new_vectors: List[np.ndarray] = []
    new_vector_positions: Dict[str, int] = {}

    for label, unit in pending:
        if label in updated_desc_to_row:
            row = updated_desc_to_row[label]
            if row < updated_matrix.shape[0]:
                if not matrix_copied:
                    updated_matrix = np.array(updated_matrix, dtype=np.float32, copy=True)
                    matrix_copied = True
                updated_matrix[row] = unit
            else:
                new_vectors[new_vector_positions[label]] = unit
        else:
            new_vector_positions[label] = len(new_vectors)
            updated_desc_to_row[label] = len(updated_descriptions)
            updated_descriptions.append(label)
            new_vectors.append(unit)

    if new_vectors:
        appended = np.vstack(new_vectors).astype(np.float32, copy=False)
        if updated_matrix.size == 0:
            updated_matrix = appended
        else:
            updated_matrix = np.vstack((updated_matrix, appended)).astype(np.float32, copy=False)

    merged = (updated_descriptions, updated_desc_to_row, updated_matrix)
    _VECTOR_MATRIX_CACHE[cache_key] = merged
    return merged


def _matrix_locked(config_key: str, space: str) -> Tuple[List[str], Dict[str, int], np.ndarray]:
    cache_key = (config_key, space)
    cached = _VECTOR_MATRIX_CACHE.get(cache_key)
    if cached is not None:
        return _flush_pending_vectors_locked(cache_key, cached)
    connection = _connect_for_read_locked()
    rows = [] if connection is None else connection.execute(
        "SELECT description, vector FROM vectors WHERE config = ? AND space = ?",
        (config_key, space),
    ).fetchall()
    descriptions: List[str] = []
    vectors: List[np.ndarray] = []
    for label, raw in rows:
        descriptions.append(label)
        vectors.append(_decode_stored_vector(raw))
    if vectors:
        width = int(vectors[0].shape[0])
        if any(vector.shape != (width,) for vector in vectors):
            raise ValueError("表情包语义向量维度不一致。")
        matrix = np.vstack(vectors).astype(np.float32, copy=False)
    else:
        matrix = np.zeros((0, 0), dtype=np.float32)
    cached = (descriptions, {label: index for index, label in enumerate(descriptions)}, matrix)
    _VECTOR_MATRIX_CACHE[(config_key, space)] = cached
    return cached


def _indexed_descriptions(config_key: str) -> Set[str]:
    with _db_lock:
        cached = _VECTOR_LABELS_CACHE.get(config_key)
        if cached is not None:
            return cached
        connection = _connect_for_read_locked()
        if connection is None:
            labels: Set[str] = set()
        else:
            labels = {
                row[0]
                for row in connection.execute("SELECT description FROM vectors WHERE config = ?", (config_key,))
            }
        _VECTOR_LABELS_CACHE[config_key] = labels
        return labels


def _vector_label_exists(config_key: str, description: str) -> bool:
    with _db_lock:
        labels = _VECTOR_LABELS_CACHE.get(config_key)
        if labels is not None:
            return description in labels
        for (cached_config, _space), pending in _VECTOR_PENDING_BUFFER.items():
            if cached_config == config_key and any(label == description for label, _ in pending):
                return True
        for (cached_config, _space), (_descriptions, desc_to_row, _matrix) in _VECTOR_MATRIX_CACHE.items():
            if cached_config == config_key and description in desc_to_row:
                return True
        connection = _connect_for_read_locked()
        if connection is None:
            return False
        row = connection.execute(
            "SELECT 1 FROM vectors WHERE config = ? AND description = ? LIMIT 1",
            (config_key, description),
        ).fetchone()
        return row is not None


def _score_matches(
    query: List[float], config_key: str, space: str, candidates: List[Tuple[str, str]],
) -> Dict[str, float]:
    """用已归一化的 float32 矩阵做余弦相似度。candidates 是 (表情哈希, 描述)。"""
    if not candidates:
        return {}
    unit_query = _unit_float32(np.asarray(query, dtype=np.float32))
    with _db_lock:
        _descriptions, desc_to_row, matrix = _matrix_locked(config_key, space)
        if matrix.size == 0:
            return {}
        if matrix.shape[1] != unit_query.shape[0]:
            raise ValueError("表情包语义匹配没有有效向量。")
        row_indices: List[int] = []
        keys: List[str] = []
        for key, description in candidates:
            row = desc_to_row.get(description)
            if row is None:
                continue
            row_indices.append(row)
            keys.append(key)
        if not row_indices:
            return {}
        selected = matrix[row_indices]
    scores = selected @ unit_query
    return {key: float(score) for key, score in zip(keys, scores, strict=True)}


def _save_vector(config_key: str, label: str, space: str, vector: List[float]) -> None:
    unit = _unit_float32(np.asarray(vector, dtype=np.float32))
    with _db_lock:
        connection = _ensure_connection_locked()
        connection.execute(
            "INSERT OR REPLACE INTO vectors VALUES (?, ?, ?, ?)",
            (config_key, label, space, unit.tobytes()),
        )
        connection.commit()
        _remember_vector_locked(config_key, space, label, unit)


def _load_tags_locked() -> Dict[str, EmojiTags]:
    global _TAGS_CACHE, _TAGS_CACHE_PATH
    path = _index_path
    if _TAGS_CACHE is not None and _TAGS_CACHE_PATH == path:
        return _TAGS_CACHE
    connection = _connect_for_read_locked()
    if connection is None:
        _TAGS_CACHE = {}
        _TAGS_CACHE_PATH = path
        return _TAGS_CACHE
    rows = connection.execute("SELECT image_hash, tags FROM emoji_tags")
    _TAGS_CACHE = {key: EmojiTags.model_validate_json(value) for key, value in rows}
    _TAGS_CACHE_PATH = path
    return _TAGS_CACHE


def _read_tags(emoji_hash: Optional[str] = None) -> Dict[str, EmojiTags]:
    with _db_lock:
        cache = _load_tags_locked()
        if emoji_hash is None:
            return dict(cache)
        tags = cache.get(emoji_hash)
        return {emoji_hash: tags} if tags is not None else {}


def get_emoji_tags(emoji_hash: str) -> Optional[EmojiTags]:
    return _read_tags(emoji_hash).get(emoji_hash)


def find_emoji_hashes_by_tag(keyword: str) -> List[str]:
    """按已入库的情绪或内容标签子串查找表情。"""
    needle = keyword.lower()
    with _db_lock:
        cache = _load_tags_locked()
        return [
            image_hash
            for image_hash, tags in cache.items()
            if any(needle in tag.lower() for tag in (*tags.emotion_tags, *tags.content_tags))
        ]


def save_emoji_tags(emoji_hash: str, tags: EmojiTags, *, overwrite: bool = True) -> None:
    payload = tags.model_dump_json()
    with _db_lock:
        connection = _ensure_connection_locked()
        action = "REPLACE" if overwrite else "IGNORE"
        cursor = connection.execute(
            f"INSERT OR {action} INTO emoji_tags VALUES (?, ?)",
            (emoji_hash, payload),
        )
        connection.commit()
        if _TAGS_CACHE is not None and _TAGS_CACHE_PATH == _index_path and (overwrite or cursor.rowcount > 0):
            if overwrite or emoji_hash not in _TAGS_CACHE:
                _TAGS_CACHE[emoji_hash] = tags


async def _index_emoji(emoji: MaiEmoji, config_key: Optional[str]) -> None:
    tags = await asyncio.to_thread(get_emoji_tags, emoji.file_hash)
    if tags is None and config_manager.is_vlm_task_configured():
        async with _tag_lock:
            tags = await asyncio.to_thread(get_emoji_tags, emoji.file_hash)
            if tags is None:
                raw = await emoji_manager.analyze_emoji_image(emoji, "emoji_grouped_tags")
                try:
                    tags = validate_llm_json(raw, RecognizedEmojiTags)
                except Exception as exc:
                    collapsed = " ".join(str(raw or "").split())
                    preview = f"{collapsed[:200]}..." if len(collapsed) > 200 else collapsed
                    logger.warning(
                        f"表情包标签 JSON 解析校验失败: hash={emoji.file_hash}, error={exc}, preview={preview!r}"
                    )
                    raise
                await asyncio.to_thread(save_emoji_tags, emoji.file_hash, tags, overwrite=False)
    if config_key and tags is not None:
        for axis, label in tags.embedding_texts().items():
            await _index_description(label, config_key, axis)


def _axis_key(config_key: str, axis: str) -> str:
    # 旧的混合向量使用原配置键，不能当作任一维度的索引。
    return f"{config_key}:emoji-tags-v2:{axis}"


async def _index_description(label: str, config_key: str, axis: str) -> None:
    # 注册和定时补算可能同时命中同一个描述。串行去重也避免集中占用 Embedding 服务。
    async with _index_lock:
        _note_config_key(config_key)
        axis_key = _axis_key(config_key, axis)
        if _config_key() != config_key:
            raise ValueError("计算期间 Embedding 模型配置已更改，请重试")
        if await asyncio.to_thread(_vector_label_exists, axis_key, label):
            return
        client = EmbeddingServiceClient(request_type="emoji.index")
        result = await client.embed_text(label)
        if not result.embedding or not all(map(isfinite, result.embedding)) or not any(result.embedding):
            raise ValueError("表情描述的嵌入向量无效。")
        if _config_key() != config_key:
            raise ValueError("计算期间 Embedding 模型配置已更改，请重试")
        await asyncio.to_thread(_save_vector, axis_key, label, _model_key(result), result.embedding)


async def index_upload_tags(tags: EmojiTags) -> None:
    """在注册前为用户确认的标签完成索引，复用已有向量。"""
    config_key = _config_key()
    _note_config_key(config_key)
    if not config_key:
        raise ValueError("请先配置用于表情标签的 Embedding 模型")
    for axis, label in tags.embedding_texts().items():
        await _index_description(label, config_key, axis)


def schedule_emoji_index(emoji_hash: str) -> None:
    """注册提交后立即在主循环排队，注册流程无需等待模型请求。"""
    async def index_registered() -> None:
        try:
            emoji = await asyncio.to_thread(emoji_manager.get_emoji_by_hash_from_db, emoji_hash)
            if emoji is not None:
                config_key = _config_key()
                await _index_emoji(emoji, config_key)
        except Exception:
            logger.warning(f"表情包索引计算失败，下次维护时重试: hash={emoji_hash}", exc_info=True)

    def start() -> None:
        if emoji_hash in _pending or not (config_manager.is_vlm_task_configured() or _config_key()):
            return
        task = asyncio.create_task(index_registered())
        _pending[emoji_hash] = task
        task.add_done_callback(lambda _: _pending.pop(emoji_hash, None))

    loop = get_main_loop()
    if loop is None or loop.is_closed():
        loop = asyncio.get_running_loop()
    loop.call_soon_threadsafe(start)


async def backfill_emoji_index() -> None:
    """每轮只补一小批，失败条目下一轮轮转重试。"""
    global _backfill_cursor
    config_key = _config_key()
    _note_config_key(config_key)
    can_tag = config_manager.is_vlm_task_configured()
    if not can_tag and not config_key:
        return
    tags_by_hash = await asyncio.to_thread(_read_tags)
    indexed = {
        axis: await asyncio.to_thread(_indexed_descriptions, _axis_key(config_key, axis))
        for axis in ("emotion", "content")
    } if config_key else {}
    emojis = sorted(emoji_manager.emojis, key=lambda emoji: emoji.file_hash)
    if not emojis:
        return
    cursor = _backfill_cursor % len(emojis)
    attempted = 0
    for offset, emoji in enumerate(emojis[cursor:] + emojis[:cursor]):
        tags = tags_by_hash.get(emoji.file_hash)
        needs_vectors = tags is not None and config_key is not None and any(
            label not in indexed[axis] for axis, label in tags.embedding_texts().items()
        )
        if not ((can_tag and tags is None) or needs_vectors):
            continue
        try:
            await _index_emoji(emoji, config_key)
        except Exception:
            logger.warning(f"表情包回填失败: hash={emoji.file_hash}", exc_info=True)
        _backfill_cursor = cursor + offset + 1
        attempted += 1
        if attempted >= _BACKFILL_BATCH_SIZE:
            break


async def match_emoji_description(emotion: str, session_id: str, *, content: str = "") -> str:
    """只查询指定的维度。多个维度同时指定时对余弦相似度取平均。"""
    queries = {axis: text.strip() for axis, text in (("emotion", emotion), ("content", content)) if text.strip()}
    if not queries:
        raise ValueError("请提供表情的情绪或画面内容。")
    config_key = _config_key()
    _note_config_key(config_key)
    if config_key is None:
        raise ValueError("未配置表情语义匹配所需的 Embedding 模型。")
    tags_by_hash = await asyncio.to_thread(_read_tags)
    emojis = {emoji.file_hash: emoji for emoji in emoji_manager.emojis}
    candidates = {
        emoji.file_hash: tags_by_hash[emoji.file_hash].embedding_texts()
        for emoji in emojis.values() if emoji.file_hash in tags_by_hash
    }
    for axis in queries:
        indexed = await asyncio.to_thread(_indexed_descriptions, _axis_key(config_key, axis))
        candidates = {key: labels for key, labels in candidates.items() if labels.get(axis) in indexed}
    if not candidates:
        raise ValueError("当前没有完成所需维度向量索引的可用表情包。")
    client = EmbeddingServiceClient(request_type="emoji.attach.semantic", session_id=session_id)
    query_vectors = await asyncio.gather(
        *(client.embed_text(text) for text in queries.values()), return_exceptions=True,
    )
    if _config_key() != config_key:
        raise ValueError("表情语义匹配期间 Embedding 模型配置发生变化。")
    totals = dict.fromkeys(candidates, 0.0)
    for axis, query in zip(queries, query_vectors, strict=True):
        if isinstance(query, BaseException):
            raise query
        pairs = [(key, candidates[key][axis]) for key in totals]
        scores = await asyncio.to_thread(
            _score_matches, query.embedding, _axis_key(config_key, axis), _model_key(query), pairs,
        )
        totals = {key: totals[key] + score for key, score in scores.items()}
    if not totals:
        raise ValueError("当前 Embedding 模型空间中没有已索引的可用表情包。")
    scores = {key: total / len(queries) for key, total in totals.items()}
    return _select_match(scores, emojis, datetime.now(), list(emoji_manager.recent_emoji_hashes.copy()))
