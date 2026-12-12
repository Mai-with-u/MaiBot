from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from functools import cached_property
from pathlib import Path
from typing import Any, Awaitable, Dict, List, Optional, OrderedDict, Tuple

import asyncio
import hashlib
import json
import os
import time


from src.common.llm_json import parse_llm_json
from src.common.logger import get_logger
from src.common.database.database import ROOT_PATH
from src.common.message_repository import count_messages, find_messages
from src.common.data_models.message_component_data_model import TextComponent
from src.chat.utils.utils import is_bot_self
from src.config.config import global_config
from src.config.image_memory import is_image_memory_enabled
from src.person_info.person_info import Person, get_person_id, store_person_memory_from_answer
from src.services import memory_service as memory_service_module
from src.A_memorix.core.image.component_paths import build_chat_external_ref, iter_message_image_components
from src.A_memorix.host_service import a_memorix_host_service
from src.A_memorix.runtime_registry import get_runtime_kernel

from .image_writeback_journal import ImageWritebackJournal
from .memory_service import MemoryWriteResult, memory_service
from .person_fact_reverification import reclassify_historical_person_facts

logger = get_logger("memory_flow_service")

_CHAT_SUMMARY_STATE_LIMIT = 512


def _format_raw_response_preview(raw: str, max_chars: int = 200) -> str:
    """将模型原始输出折叠为单行并截断，便于诊断 JSON 提取失败。"""

    collapsed = " ".join(str(raw or "").split())
    if len(collapsed) <= max_chars:
        return collapsed
    return f"{collapsed[:max_chars]}..."


def _read_person_fact_reclassify_state(state_path: Path) -> Dict[str, Any]:
    if not state_path.exists():
        return {}
    state = json.loads(state_path.read_text(encoding="utf-8"))
    if not isinstance(state, dict):
        raise ValueError("历史人物事实分类进度文件格式错误")
    return state


def _write_person_fact_reclassify_state(state_path: Path, progress: Dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = state_path.with_suffix(".json.tmp")
    temporary_path.write_text(json.dumps(progress, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary_path, state_path)


@dataclass
class PersonFactEvidence:
    target_messages: List[Any]
    context_messages: List[Any]


class PersonFactWritebackService:
    @staticmethod
    def _enabled() -> bool:
        config = global_config.a_memorix
        return config.plugin.enabled and config.integration.person_fact_writeback_enabled

    @cached_property
    def _extraction_cache(self) -> OrderedDict[str, List[Any]]:
        """仅复用成功提取的证据窗口；限制容量，避免长期保存所有聊天证据。"""
        return OrderedDict()

    def __init__(self) -> None:
        self._queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=256)
        self._worker_task: Optional[asyncio.Task] = None
        self._reclassify_task: Optional[asyncio.Task] = None
        self._stopping = False
        self._extractor: Any | None = None

    async def start(self) -> None:
        if self._worker_task is not None and not self._worker_task.done():
            return
        self._stopping = False
        self._worker_task = asyncio.create_task(self._worker_loop(), name="A_Memorix.person_fact_writeback")
        self._reclassify_task = asyncio.create_task(self._historical_reclassify_loop(), name="A_Memorix.person_fact_reclassify")

    async def shutdown(self) -> None:
        self._stopping = True
        worker = self._worker_task
        self._worker_task = None
        reverify_task = self._reclassify_task
        self._reclassify_task = None
        if reverify_task is not None:
            reverify_task.cancel()
            try:
                await reverify_task
            except asyncio.CancelledError:
                pass
        if worker is None:
            return
        worker.cancel()
        try:
            await worker
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.warning(f"关闭人物事实写回 worker 失败: {exc}")

    async def _historical_reclassify_loop(self) -> None:
        """后台分批恢复旧自动提取事实的分类，持久化游标以支持重启续跑。"""

        state_path = a_memorix_host_service.get_runtime_data_dir() / "person_fact_classification_cursor.json"
        await asyncio.sleep(5)
        while not self._stopping:
            try:
                if not self._enabled() or get_runtime_kernel() is None:
                    await asyncio.sleep(30)
                    continue
                state = await asyncio.to_thread(_read_person_fact_reclassify_state, state_path)
                cursor = str(state.get("cursor", "") or "")
                result = await reclassify_historical_person_facts(cursor=cursor, limit=50)
                next_cursor = str(result["next_cursor"]) if result["has_more"] else ""
                progress = {
                    "cursor": next_cursor,
                    "processed_total": int(state.get("processed_total", 0)) + int(result["processed"]),
                    "promoted_total": int(state.get("promoted_total", 0)) + int(result["promoted"]),
                    "updated_at": time.time(),
                }
                await asyncio.to_thread(_write_person_fact_reclassify_state, state_path, progress)
                if int(result["promoted"]):
                    logger.info(f"历史人物事实分类完成一批：晋升 {result['promoted']} 条")
                if result["has_more"]:
                    await asyncio.sleep(1)
                else:
                    await asyncio.sleep(24 * 3600)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error(f"历史人物事实分类失败: {exc}", exc_info=True)
                await asyncio.sleep(60)

    async def enqueue(self, message: Any) -> None:
        if self._stopping or not self._enabled():
            return
        try:
            self._queue.put_nowait(message)
        except asyncio.QueueFull:
            logger.warning("人物事实写回队列已满，跳过本次回复")

    async def _worker_loop(self) -> None:
        try:
            while not self._stopping:
                message = await self._queue.get()
                try:
                    await self._handle_message(message)
                except Exception as exc:
                    logger.warning(f"人物事实写回处理失败: {exc}", exc_info=True)
                finally:
                    self._queue.task_done()
        except asyncio.CancelledError:
            raise

    async def _handle_message(self, message: Any) -> None:
        if not self._enabled():
            return
        reply_text = str(getattr(message, "processed_plain_text", "") or "").strip()
        if not reply_text:
            return
        if self._looks_ephemeral(reply_text):
            return

        target_person, evidence = await asyncio.to_thread(self._load_person_fact_inputs, message)
        if not self._enabled() or target_person is None or not target_person.is_known:
            return
        if not evidence.target_messages:
            return
        user_evidence_text = self._format_user_evidence(evidence)

        session_id = str(
            getattr(message, "session_id", "") or getattr(getattr(message, "session", None), "session_id", "") or ""
        ).strip()
        if not session_id:
            return

        # 事实值只来自用户证据；分段回复不应反复提取同一窗口。
        # 上下文正文或人物身份变化会改变键，调用失败则不写入缓存。
        cache_key = hashlib.sha256(json.dumps(
            [session_id, target_person.person_id, user_evidence_text], ensure_ascii=False,
        ).encode("utf-8")).hexdigest()
        if cache_key in self._extraction_cache:
            facts = self._extraction_cache[cache_key]
            self._extraction_cache.move_to_end(cache_key)
        else:
            facts = await self._extract_facts(target_person, reply_text, user_evidence_text)
            self._extraction_cache[cache_key] = facts
            while len(self._extraction_cache) > 256:
                self._extraction_cache.popitem(last=False)
        if not facts or not self._enabled():
            return

        person_name = str(
            getattr(target_person, "person_name", "") or getattr(target_person, "nickname", "") or ""
        ).strip()
        if not person_name:
            return

        evidence_message_ids = [
            str(getattr(item, "message_id", "") or "").strip()
            for item in evidence.target_messages
            if str(getattr(item, "message_id", "") or "").strip()
        ]
        for item in facts:
            fact = str(item.get("fact", "") if isinstance(item, dict) else item).strip()
            if not fact:
                continue
            # 语义判断由提取模型完成，来源 ID 由本次实际输入的消息确定。
            # 记录完整的提取上下文，不把模型生成的消息 ID 写成真实证据。
            await store_person_memory_from_answer(
                person_name,
                fact,
                session_id,
                person_id=str(getattr(target_person, "person_id", "") or "").strip(),
                evidence_source="user_supported",
                evidence_message_ids=evidence_message_ids,
                fact_claim={"authority": "direct_user", "stability": "stable", "profile_section": "stable_facts"},
            )

    def _load_person_fact_inputs(self, message: Any) -> tuple[Optional[Person], PersonFactEvidence]:
        self._message_query_cache = {}
        try:
            target_person = self._resolve_target_person(message)
            if target_person is None or not target_person.is_known:
                return None, PersonFactEvidence(target_messages=[], context_messages=[])
            return target_person, self._collect_user_evidence(message, target_person)
        finally:
            self._message_query_cache = None

    def _query_messages(self, **kwargs: Any) -> List[Any]:
        cache = self.__dict__.get("_message_query_cache")
        if not isinstance(cache, dict):
            return find_messages(**kwargs)
        key = tuple(sorted(kwargs.items()))
        if key not in cache:
            try:
                cache[key] = find_messages(**kwargs)
            except Exception as exc:
                cache[key] = exc
        cached = cache[key]
        if isinstance(cached, Exception):
            raise cached
        return cached

    def _resolve_target_person(self, message: Any) -> Optional[Person]:
        session = getattr(message, "session", None)
        session_platform = str(getattr(session, "platform", "") or getattr(message, "platform", "") or "").strip()
        session_user_id = str(getattr(session, "user_id", "") or "").strip()
        group_id = str(getattr(session, "group_id", "") or "").strip()

        if session_platform and session_user_id and not group_id:
            if is_bot_self(session_platform, session_user_id):
                return None
            person_id = get_person_id(session_platform, session_user_id)
            person = Person(person_id=person_id)
            return person if person.is_known else None

        reply_to = str(getattr(message, "reply_to", "") or "").strip()
        if reply_to:
            try:
                replies = self._query_messages(message_id=reply_to, limit=1)
            except Exception as exc:
                logger.debug(f"查询 reply_to 目标失败: {exc}")
                replies = []
            if replies:
                person = self._person_from_user_message(replies[0], fallback_platform=session_platform)
                if person is not None:
                    return person

        session_id = str(getattr(message, "session_id", "") or getattr(session, "session_id", "") or "").strip()
        timestamp = self._extract_message_timestamp(message)
        if not session_id:
            return None
        try:
            candidates = self._query_messages(
                session_id=session_id,
                before_time=timestamp,
                limit=6,
                limit_mode="latest",
                filter_bot=True,
            )
        except Exception as exc:
            logger.debug(f"查询最近用户消息目标失败: {exc}")
            return None
        for candidate in reversed(candidates):
            person = self._person_from_user_message(candidate, fallback_platform=session_platform)
            if person is not None:
                return person
        return None

    @staticmethod
    def _person_from_user_message(message: Any, *, fallback_platform: str = "") -> Optional[Person]:
        platform = str(getattr(message, "platform", "") or fallback_platform or "").strip()
        user_info = getattr(getattr(message, "message_info", None), "user_info", None)
        user_id = str(getattr(user_info, "user_id", "") or getattr(message, "user_id", "") or "").strip()

        if not platform or not user_id or is_bot_self(platform, user_id):
            return None
        person_id = get_person_id(platform, user_id)
        person = Person(person_id=person_id)
        return person if person.is_known else None

    def _collect_user_evidence(self, message: Any, person: Person) -> PersonFactEvidence:
        session = getattr(message, "session", None)
        session_id = str(getattr(message, "session_id", "") or getattr(session, "session_id", "") or "").strip()
        if not session_id:
            return PersonFactEvidence(target_messages=[], context_messages=[])

        target_messages: List[Any] = []
        seen_ids = set()
        timestamp = self._extract_message_timestamp(message)

        reply_to = str(getattr(message, "reply_to", "") or "").strip()
        if reply_to:
            try:
                replies = self._query_messages(message_id=reply_to, limit=1)
            except Exception as exc:
                logger.debug("查询人物事实 reply_to 证据失败: %s", exc)
                replies = []
            target_messages.extend(self._filter_target_user_messages(replies, person, seen_ids))

        if target_messages:
            context_messages = self._collect_context_messages(session_id=session_id, trigger_message=message, limit=8)
            return PersonFactEvidence(target_messages=target_messages[:3], context_messages=context_messages)

        try:
            candidates = self._query_messages(
                session_id=session_id,
                before_time=timestamp,
                limit=6,
                limit_mode="latest",
                filter_bot=True,
            )
        except Exception as exc:
            logger.debug("查询人物事实近期用户证据失败: %s", exc)
            return PersonFactEvidence(target_messages=[], context_messages=[])
        target_messages = self._filter_target_user_messages(candidates, person, seen_ids)
        if len(target_messages) > 3:
            target_messages = target_messages[-3:]
        return PersonFactEvidence(target_messages=target_messages, context_messages=candidates)

    def _collect_context_messages(self, *, session_id: str, trigger_message: Any, limit: int = 8) -> List[Any]:
        timestamp = self._extract_message_timestamp(trigger_message)
        try:
            return self._query_messages(
                session_id=session_id,
                before_time=timestamp,
                limit=max(1, int(limit)),
                limit_mode="latest",
            )
        except Exception as exc:
            logger.debug("查询人物事实邻近上下文失败: %s", exc)
            return []

    @staticmethod
    def _extract_message_timestamp(message: Any) -> float | None:
        raw_timestamp: Any = getattr(message, "timestamp", None)
        if isinstance(raw_timestamp, datetime):
            return raw_timestamp.timestamp()
        timestamp_method: Any = raw_timestamp.timestamp if hasattr(raw_timestamp, "timestamp") else None
        if callable(timestamp_method):
            try:
                called: Any = timestamp_method()
                return float(called)
            except Exception:
                return None
        if isinstance(raw_timestamp, (int, float)):
            return float(raw_timestamp)
        return None

    @staticmethod
    def _filter_target_user_messages(messages: List[Any], person: Person, seen_ids: set) -> List[Any]:
        filtered: List[Any] = []
        target_person_id = str(getattr(person, "person_id", "") or "").strip()
        for item in messages:
            platform = str(getattr(item, "platform", "") or "").strip()
            user_info = getattr(getattr(item, "message_info", None), "user_info", None)
            user_id = str(getattr(user_info, "user_id", "") or getattr(item, "user_id", "") or "").strip()
            if not platform or not user_id or is_bot_self(platform, user_id):
                continue
            if target_person_id and get_person_id(platform, user_id) != target_person_id:
                continue
            text = str(getattr(item, "processed_plain_text", "") or "").strip()
            if not text:
                continue
            message_id = str(getattr(item, "message_id", "") or "").strip()
            dedup_key = message_id or f"{platform}:{user_id}:{text}"
            if dedup_key in seen_ids:
                continue
            seen_ids.add(dedup_key)
            filtered.append(item)
        return filtered

    @staticmethod
    def _format_user_evidence(evidence: PersonFactEvidence) -> str:
        target_lines: List[str] = []
        for item in evidence.target_messages[:3]:
            line = PersonFactWritebackService._format_evidence_message_line(item, include_sender=False)
            if line:
                message_id = str(item.message_id or "").strip()
                target_lines.append(f"- [消息ID: {message_id}] {line}" if message_id else f"- {line}")

        context_lines: List[str] = []
        target_references = {
            str(item.message_id or "").strip() or id(item): str(item.message_id or "").strip() or f"第{index}条"
            for index, item in enumerate(evidence.target_messages[:3], start=1)
        }
        for item in evidence.context_messages[:8]:
            reference = target_references.get(str(item.message_id or "").strip() or id(item))
            # 保留对话顺序与短答的位置，但不再次发送目标用户的证据正文。
            line = (f"[目标用户发言，正文见目标证据 {reference}]" if reference is not None else
                    PersonFactWritebackService._format_evidence_message_line(item, include_sender=True))
            if line:
                context_lines.append(f"- {line}")

        parts: List[str] = []
        if target_lines:
            parts.append("目标用户原始发言（事实值必须来自这里）：\n" + "\n".join(target_lines))
        if context_lines:
            parts.append(
                "邻近上下文（只用于理解省略、追问和指代，不能单独作为事实来源）：\n" + "\n".join(context_lines)
            )
        return "\n\n".join(parts)

    @staticmethod
    def _format_evidence_message_line(item: Any, *, include_sender: bool, mark_target: bool = False) -> str:
        text = str(getattr(item, "processed_plain_text", "") or "").strip()
        if not text:
            return ""
        if not include_sender:
            return text

        user_info = getattr(getattr(item, "message_info", None), "user_info", None)
        sender_name = str(
            getattr(user_info, "user_cardname", "")
            or getattr(user_info, "user_nickname", "")
            or getattr(user_info, "user_id", "")
            or getattr(item, "user_id", "")
            or ""
        ).strip()
        prefix = f"{sender_name}: " if sender_name else ""
        target_marker = " [目标用户发言]" if mark_target else ""
        return f"{prefix}{text}{target_marker}"

    async def _extract_facts(self, person: Person, reply_text: str, user_evidence_text: str) -> List[Any]:
        person_name = str(getattr(person, "person_name", "") or getattr(person, "nickname", "") or person.person_id)
        prompt = f"""你要从用户原始发言中提取“关于{person_name}的稳定事实”。

目标人物：{person_name}
用户原始发言证据：
{user_evidence_text}

机器人回复：
{reply_text}

请只提取满足以下条件的事实：
1. 事实值必须能被“目标用户原始发言”直接支持，不能只来自机器人回复或邻近上下文。
2. 明确是关于目标人物本人的信息。
3. 具有相对稳定性，可以作为长期记忆保存。
4. 用简洁中文陈述句表达。
5. 如果用户原始发言中出现“我/我的/自己”，默认指目标人物，请先改写成关于目标人物的第三人称事实再输出。
6. 邻近上下文只能用于补全目标用户短答、省略、被追问的问题或代词指向。例如上下文问“你对什么过敏？”，目标用户答“青霉素”，可以提取“目标人物对青霉素过敏”。
7. 如果完整事实只能靠机器人回复或邻近上下文中的新增事实值成立，而目标用户原始发言没有确认或给出该事实值，不要提取。

不要提取：
- 机器人的情绪、计划、临时动作、客套话
- 仅由机器人提出的建议、猜测、玩笑、回忆或承诺
- 只适用于当前时刻的短期安排
- 不确定、猜测、反问
- 与目标人物无关的信息

严格输出 JSON 数组，每项包含 fact、evidence_message_id、evidence_quote。证据片段必须逐字摘自目标用户原始发言。请勿编造消息 ID。例：
[{{"fact":"他喜欢打游戏","evidence_message_id":"消息ID","evidence_quote":"我喜欢打游戏"}}]
如果没有可写入的事实，输出 []"""
        try:
            if self._extractor is None:
                from src.services.llm_service import LLMServiceClient

                self._extractor = LLMServiceClient(task_name="utils", request_type="A_Memorix.person_fact_writeback")
            response_result = await self._extractor.generate_response(prompt)
        except Exception as exc:
            raise RuntimeError("人物事实提取模型调用失败") from exc
        model_name = response_result.model_name.strip()
        return self._parse_fact_items(response_result.response, model_name=model_name)

    @staticmethod
    def _parse_fact_items(raw: str, *, model_name: str = "") -> List[Any]:
        """解析提取结果，同时兼容字符串数组格式。"""

        model_tag = f"model={model_name}, " if model_name else ""
        text = str(raw or "").strip()
        if not text:
            raise ValueError(f"人物事实提取响应为空 ({model_tag}preview='')")
        preview = _format_raw_response_preview(text)
        try:
            payload = parse_llm_json(text, repair=True)
        except Exception as exc:
            raise ValueError(f"人物事实提取响应不是有效 JSON ({model_tag}preview={preview!r})") from exc
        if not isinstance(payload, list):
            raise ValueError(f"人物事实提取响应必须为数组 ({model_tag}preview={preview!r})")
        if not payload:
            return []
        items: List[Any] = []
        seen = set()
        for raw_item in payload:
            fact = str(raw_item.get("fact", "") if isinstance(raw_item, dict) else raw_item or "").strip()
            if len(fact) < 4 or fact in seen:
                continue
            seen.add(fact)
            items.append(raw_item if isinstance(raw_item, dict) else fact)
        if not items:
            raise ValueError(
                f"人物事实提取数组无有效条目 ({model_tag}raw_count={len(payload)}, preview={preview!r})"
            )
        return items[:5]

    @staticmethod
    def _parse_fact_list(raw: str) -> List[str]:
        text = str(raw or "").strip()
        if not text:
            return []
        try:
            payload = parse_llm_json(text, repair=True)
        except Exception:
            payload = None
        if not isinstance(payload, list):
            return []

        items: List[str] = []
        seen = set()
        for item in payload:
            fact = str(item or "").strip().strip("- ")
            if not fact or len(fact) < 4:
                continue
            if fact in seen:
                continue
            seen.add(fact)
            items.append(fact)
        return items[:5]

    @staticmethod
    def _looks_ephemeral(text: str) -> bool:
        content = str(text or "").strip()
        if not content:
            return True
        ephemeral_markers = (
            "哈哈",
            "好的",
            "收到",
            "嗯嗯",
            "晚安",
            "早安",
            "拜拜",
            "谢谢",
            "在吗",
            "？",
        )
        if len(content) <= 8 and any(marker in content for marker in ephemeral_markers):
            return True
        return False


@dataclass(frozen=True)
class _SummaryWindow:
    """固定摘要的消息上界和归属，重试时仍使用原窗口的幂等 ID。"""

    message_count: int
    end_time: Optional[float]
    configured_context_length: int
    user_id: str
    group_id: str


@dataclass
class ChatSummaryWritebackState:
    last_trigger_message_count: int = 0
    last_trigger_time: float = 0.0
    pending_window: Optional[_SummaryWindow] = None
    queued: bool = False

    def complete(self, message_count: int) -> None:
        self.last_trigger_message_count = message_count
        self.last_trigger_time = time.time()
        self.pending_window = None
        self.queued = False


class ChatSummaryWritebackService:
    @staticmethod
    def _enabled() -> bool:
        config = global_config.a_memorix
        return config.plugin.enabled and config.integration.chat_summary_writeback_enabled

    def __init__(self) -> None:
        self._queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=256)
        self._worker_task: Optional[asyncio.Task] = None
        self._stopping = False
        self._states: OrderedDict[str, ChatSummaryWritebackState] = OrderedDict()

    async def start(self) -> None:
        if self._worker_task is not None and not self._worker_task.done():
            return
        self._stopping = False
        self._worker_task = asyncio.create_task(self._worker_loop(), name="memory_chat_summary_writeback")

    async def shutdown(self) -> None:
        self._stopping = True
        worker = self._worker_task
        self._worker_task = None
        if worker is None:
            return
        worker.cancel()
        try:
            await worker
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.warning(f"关闭聊天摘要写回 worker 失败: {exc}")

    async def enqueue(self, message: Any) -> None:
        if self._stopping or not self._enabled():
            return
        try:
            self._queue.put_nowait(message)
        except asyncio.QueueFull:
            logger.warning("聊天摘要写回队列已满，跳过本次触发")

    async def _worker_loop(self) -> None:
        try:
            while not self._stopping:
                message = await self._queue.get()
                try:
                    if self._enabled():
                        await self._handle_message(message)
                except Exception as exc:
                    logger.warning(f"聊天摘要写回处理失败: {exc}", exc_info=True)
                finally:
                    self._queue.task_done()
        except asyncio.CancelledError:
            raise

    async def _handle_message(self, message: Any) -> None:
        session_id = self._resolve_session_id(message)
        if not session_id:
            return

        state = self._states.get(session_id)
        if state is not None and state.pending_window is not None:
            if not await self._write_window(session_id, state, state.pending_window):
                return

        message_time = self._extract_message_timestamp(message)
        total_message_count = await asyncio.to_thread(
            self._count_messages_until_trigger, session_id=session_id, message_time=message_time
        )
        if total_message_count <= 0:
            return

        threshold = self._message_threshold()
        if state is None:
            restored_count = await self._load_last_trigger_message_count(
                session_id=session_id,
                total_message_count=total_message_count,
            )
            state = ChatSummaryWritebackState(
                last_trigger_message_count=restored_count,
                last_trigger_time=time.time() if restored_count > 0 else 0.0,
            )
            self._states[session_id] = state
        self._states.move_to_end(session_id)
        while len(self._states) > _CHAT_SUMMARY_STATE_LIMIT:
            self._states.popitem(last=False)
        pending_message_count = max(0, total_message_count - state.last_trigger_message_count)
        if pending_message_count < threshold:
            return

        window = _SummaryWindow(
            message_count=total_message_count,
            end_time=message_time,
            configured_context_length=self._context_length(),
            user_id=self._extract_session_user_id(message),
            group_id=self._extract_session_group_id(message),
        )
        await self._write_window(session_id, state, window)

    @staticmethod
    async def _write_window(session_id: str, state: ChatSummaryWritebackState, window: _SummaryWindow) -> bool:
        """启动队列回放和正常写回共享同一个窗口，只有完成后才能推进游标。"""
        total_message_count = window.message_count
        if state.queued:
            # 宿主先发布内核，再在同一启动任务中回放队列。回放期间不能抢先重试。
            startup = memory_service_module.a_memorix_host_service._startup_task
            if startup is not None and not startup.done():
                return False
            kernel = get_runtime_kernel()
            if kernel is None:
                return False
            completed = await asyncio.to_thread(kernel.metadata_store.get_summary_checkpoint_count, session_id)
            if completed >= total_message_count:
                state.complete(completed)
                return True

        pending_message_count = total_message_count - state.last_trigger_message_count
        configured_context_length = window.configured_context_length
        context_length = ChatSummaryWritebackService._effective_context_length(
            configured_context_length=configured_context_length,
            pending_message_count=pending_message_count,
        )
        result = await memory_service.ingest_summary(
            external_id=f"chat_auto_summary:{session_id}:{total_message_count}",
            chat_id=session_id,
            text="",
            participants=[],
            time_end=window.end_time,
            metadata={
                "generate_from_chat": True,
                "context_length": context_length,
                "configured_context_length": configured_context_length,
                "writeback_source": "memory_flow_service",
                "trigger": "message_threshold",
                "previous_trigger_message_count": state.last_trigger_message_count,
                "pending_message_count": pending_message_count,
                "trigger_message_count": total_message_count,
                "summary_review_count": 2,
            },
            respect_filter=True,
            user_id=window.user_id,
            group_id=window.group_id,
        )
        if not result.success:
            state.pending_window = window
            state.queued = False
            logger.warning(
                f"聊天摘要自动写回失败: session_id={session_id} total_messages={total_message_count} detail={result.detail}"
            )
            return False
        match result:
            case MemoryWriteResult(queued=True):
                state.pending_window = window
                state.queued = True
                logger.info(f"聊天摘要已进入启动队列: session_id={session_id} total_messages={total_message_count}")
                return False
            case MemoryWriteResult(filtered=True) | MemoryWriteResult(disabled=True):
                state.pending_window = None
                state.queued = False
                logger.debug(f"聊天摘要自动写回跳过: session_id={session_id} detail={result.detail}")
                return False

        state.complete(total_message_count)
        logger.info(
            f"聊天摘要窗口处理完成: session_id={session_id} trigger=message_threshold "
            f"total_messages={total_message_count} context_length={context_length} "
            f"detail={result.detail}",
        )
        return True

    async def _load_last_trigger_message_count(self, *, session_id: str, total_message_count: int) -> int:
        """从已落库的聊天摘要恢复触发游标，避免服务重启后重复摘要。"""
        runtime_manager = memory_service_module.a_memorix_host_service
        try:
            kernel = await runtime_manager._ensure_kernel()
        except RuntimeError:
            if runtime_manager._runtime_state not in {"starting", "migrating"}:
                raise
            # 首次启动尚无可读的检查点。交给宿主的持久队列，回放完成前不确认窗口。
            logger.debug(f"记忆初始化中，聊天摘要等待启动队列回放: session_id={session_id}")
            return 0
        metadata_store = kernel.metadata_store
        if metadata_store is None:
            raise RuntimeError("记忆元数据存储尚未就绪")

        def read_completed_count() -> int:
            # 正文去重会复用较早的段落，created_at 不能代表最后完成的窗口。
            checkpoint_count = metadata_store.get_summary_checkpoint_count(session_id)
            if checkpoint_count > 0:
                return min(total_message_count, checkpoint_count)

            # 旧摘要没有独立检查点。图片补偿和仍在写入的段落均不能推进游标。
            legacy_count = 0
            has_legacy_summary = False
            for paragraph in metadata_store.get_paragraphs_by_source(f"chat_summary:{session_id}"):
                metadata = self._paragraph_metadata(paragraph)
                if (
                    metadata.get("writeback_source") == "image_description_compensation"
                    or metadata.get("dedup_phase") == "pending"
                    or metadata.get("chat_id", session_id) != session_id
                ):
                    continue
                has_legacy_summary = True
                legacy_count = max(legacy_count, self._coerce_positive_int(metadata.get("trigger_message_count")))
            # 早期版本没有触发计数，沿用原有对齐方式避免重启后重复生成摘要。
            if has_legacy_summary and not legacy_count:
                return total_message_count
            return min(total_message_count, legacy_count)

        return await asyncio.to_thread(read_completed_count)

    @staticmethod
    def _paragraph_created_at(paragraph: dict[str, Any]) -> float:
        try:
            return float(paragraph.get("created_at") or 0.0)
        except Exception:
            return 0.0

    @staticmethod
    def _paragraph_metadata(paragraph: dict[str, Any]) -> dict[str, Any]:
        metadata = paragraph.get("metadata")
        if isinstance(metadata, dict):
            return metadata
        if isinstance(metadata, (bytes, bytearray)):
            try:
                metadata = metadata.decode("utf-8")
            except Exception:
                return {}
        if isinstance(metadata, str):
            try:
                parsed = json.loads(metadata)
            except Exception:
                return {}
            return parsed if isinstance(parsed, dict) else {}
        return {}

    @staticmethod
    def _coerce_positive_int(value: Any) -> int:
        try:
            number = int(value or 0)
        except Exception:
            return 0
        return max(0, number)

    @staticmethod
    def _resolve_session_id(message: Any) -> str:
        return str(
            getattr(message, "session_id", "") or getattr(getattr(message, "session", None), "session_id", "") or ""
        ).strip()

    @staticmethod
    def _extract_session_user_id(message: Any) -> str:
        return str(
            getattr(getattr(message, "session", None), "user_id", "") or getattr(message, "user_id", "") or ""
        ).strip()

    @staticmethod
    def _extract_session_group_id(message: Any) -> str:
        return str(
            getattr(getattr(message, "session", None), "group_id", "") or getattr(message, "group_id", "") or ""
        ).strip()

    @staticmethod
    def _extract_message_timestamp(message: Any) -> float | None:
        raw_timestamp: Any = getattr(message, "timestamp", None)
        if isinstance(raw_timestamp, datetime):
            return raw_timestamp.timestamp()
        timestamp_method: Any = raw_timestamp.timestamp if hasattr(raw_timestamp, "timestamp") else None
        if callable(timestamp_method):
            try:
                called: Any = timestamp_method()
                return float(called)
            except Exception:
                return None
        if isinstance(raw_timestamp, (int, float)):
            return float(raw_timestamp)
        return None

    @staticmethod
    def _message_threshold() -> int:
        return max(1, int(global_config.a_memorix.integration.chat_summary_writeback_message_threshold))

    @staticmethod
    def _context_length() -> int:
        return max(1, int(global_config.a_memorix.integration.chat_summary_writeback_context_length))

    @staticmethod
    def _count_messages_until_trigger(*, session_id: str, message_time: float | None) -> int:
        if message_time is None:
            return count_messages(session_id=session_id)
        return count_messages(session_id=session_id, end_time=message_time)

    @staticmethod
    def _effective_context_length(*, configured_context_length: int, pending_message_count: int) -> int:
        """摘要只覆盖本轮新增消息，避免重叠窗口反复消耗 token。"""
        configured = max(1, int(configured_context_length))
        pending = max(1, int(pending_message_count))
        return min(configured, pending)


class ImageMemoryWritebackService:
    """把已注册聊天消息中的原始图片按组件路径写入 A_Memorix。"""

    def __init__(self, journal_path: Optional[Path] = None) -> None:
        self._journal_path = (
            journal_path if journal_path is not None else ROOT_PATH / "data" / "image_writeback.sqlite3"
        )
        self._journal: Optional[ImageWritebackJournal] = None
        self._worker_task: Optional[asyncio.Task] = None
        self._compensation_task: Optional[asyncio.Task] = None
        self._stopping = False

    async def start(self) -> None:
        if self._worker_task is not None and not self._worker_task.done():
            return
        if not self._enabled():
            return
        if self._journal is None:
            journal = await asyncio.to_thread(ImageWritebackJournal, self._journal_path)
            if self._worker_task is not None and not self._worker_task.done():
                return
            self._journal = journal
        self._stopping = False
        self._worker_task = asyncio.create_task(self._worker_loop(), name="A_Memorix.image_writeback")
        self._compensation_task = asyncio.create_task(
            self._compensation_loop(),
            name="A_Memorix.image_description_compensation",
        )

    async def shutdown(self) -> None:
        self._stopping = True
        worker = self._worker_task
        compensation = self._compensation_task
        self._worker_task = None
        self._compensation_task = None
        for task in (worker, compensation):
            if task is None:
                continue
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        self._journal = None

    async def enqueue(self, message: Any) -> None:
        if not self._enabled() or self._stopping:
            return
        if not any(iter_message_image_components(message.raw_message.components)):
            return
        if self._journal is None:
            await self.start()
        if self._journal is None:
            raise RuntimeError("图片写回服务初始化未完成")
        await asyncio.to_thread(self._journal.enqueue, str(message.session_id), str(message.message_id))

    @staticmethod
    def _enabled() -> bool:
        """接收与后台处理仅在配置了图片嵌入模型时启用。"""
        return is_image_memory_enabled()

    def list_jobs(self, status: str = "", limit: int = 25, offset: int = 0) -> Dict[str, Any]:
        # 管理服务独立读取任务，不启动消息接收或模型调用。
        journal = ImageWritebackJournal(self._journal_path)
        return journal.list_jobs(status, limit, offset)

    def retry_failed(self) -> int:
        journal = ImageWritebackJournal(self._journal_path)
        return journal.retry_failed()

    async def backfill_messages(self, messages: List[Any]) -> Dict[str, int]:
        """同步回填一批历史消息；出现外部引用保证重复执行仍然幂等。"""

        processed = 0
        failed = 0
        for message in messages:
            try:
                if await self._handle_message(message):
                    processed += 1
            except Exception as exc:
                failed += 1
                logger.warning(f"历史图片记忆回填失败: message_id={message.message_id} error={exc}")
        return {"processed_messages": processed, "failed_messages": failed}

    async def _worker_loop(self) -> None:
        while not self._stopping:
            if not self._enabled():
                await asyncio.sleep(max(0.1, global_config.a_memorix.image_memory.job_poll_interval_seconds))
                continue
            if self._journal is None:
                raise RuntimeError("图片写回任务库未初始化")
            journal = self._journal
            job = await asyncio.to_thread(journal.next_job)
            if job is None:
                await asyncio.sleep(max(0.1, global_config.a_memorix.image_memory.job_poll_interval_seconds))
                continue
            try:
                messages = await asyncio.to_thread(
                    find_messages, session_id=job["session_id"], message_id=job["message_id"], limit=1
                )
                if not messages:
                    raise ValueError("图片入库任务的来源消息不存在")
                message = messages[0]
                await self._handle_message(message)
                await asyncio.to_thread(journal.complete, job["session_id"], job["message_id"])
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await asyncio.to_thread(
                    journal.fail, job, str(exc), 1 + int(global_config.a_memorix.image_memory.job_max_retries)
                )
                logger.warning(f"图片记忆写入失败，任务已保留: {exc}", exc_info=True)

    async def _compensation_loop(self) -> None:
        """处理持久化的晚到描述任务，进程中断后由租约重新领取。"""

        interval = max(0.1, float(global_config.a_memorix.image_memory.job_poll_interval_seconds))
        while not self._stopping:
            try:
                if self._enabled():
                    await self._process_description_compensations()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"图片描述摘要补偿处理失败: {exc}", exc_info=True)
            await asyncio.sleep(interval)

    async def _process_description_compensations(self) -> None:
        claimed = await memory_service.image_memory(
            action="claim_description_compensations",
            limit=int(global_config.a_memorix.image_memory.job_batch_size),
        )
        if not claimed.get("success"):
            return
        lease_token = str(claimed.get("lease_token") or "")
        # 同一会话本批只补偿一次摘要。正常摘要尚未覆盖到的图片直接完成，避免提前重跑全量摘要。
        grouped_by_chat: Dict[str, List[Dict[str, Any]]] = {}
        for item in claimed.get("items") or []:
            grouped_by_chat.setdefault(str(item["chat_id"]), []).append(item)
        for chat_id, items in grouped_by_chat.items():
            summarized_count = await self._summarized_message_count(chat_id)
            late_items: List[Dict[str, Any]] = []
            not_yet_summarized: List[Dict[str, Any]] = []
            for item in items:
                occurred_at = float(item["occurred_at"])
                message_count = await asyncio.to_thread(
                    count_messages,
                    session_id=chat_id,
                    end_time=occurred_at,
                )
                if message_count <= summarized_count:
                    late_items.append(item)
                else:
                    not_yet_summarized.append(item)
            for item in not_yet_summarized:
                await memory_service.image_memory(
                    action="complete_description_compensation",
                    occurrence_id=str(item["occurrence_id"]),
                    description_hash=str(item["description_hash"]),
                    lease_token=lease_token,
                    success=True,
                    error="",
                )
            if not late_items:
                continue
            # 已进入重试的旧批次必须沿用原 summary_external_id，避免吞并新到达的图片描述。
            batches: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
            for item in late_items:
                batch_key = (
                    ("retry", str(item["summary_external_id"]))
                    if int(item.get("attempt_count") or 0) > 0
                    else ("fresh", "")
                )
                batches.setdefault(batch_key, []).append(item)
            for batch_items in batches.values():
                anchor = max(batch_items, key=lambda item: float(item["occurred_at"]))
                try:
                    result = await memory_service.ingest_summary(
                        external_id=str(anchor["summary_external_id"]),
                        chat_id=chat_id,
                        text="",
                        participants=[],
                        time_end=float(anchor["occurred_at"]) + 0.001,
                        metadata={
                            "generate_from_chat": True,
                            "context_length": int(
                                global_config.a_memorix.integration.chat_summary_writeback_context_length
                            ),
                            "writeback_source": "image_description_compensation",
                            "trigger": "image_description_ready",
                            "image_message_id": str(anchor["message_id"]),
                            "summary_review_count": 1,
                        },
                        respect_filter=True,
                    )
                    success = result.success
                    error = "" if success else result.detail
                except Exception as exc:
                    success = False
                    error = str(exc)
                for item in batch_items:
                    await memory_service.image_memory(
                        action="complete_description_compensation",
                        occurrence_id=str(item["occurrence_id"]),
                        description_hash=str(item["description_hash"]),
                        lease_token=lease_token,
                        success=success,
                        error=error,
                    )

    async def _summarized_message_count(self, chat_id: str) -> int:
        """返回该会话已被正常摘要覆盖的消息计数。"""
        state = memory_automation_service.chat_summary_writeback._states.get(chat_id)
        in_memory_count = 0 if state is None else state.last_trigger_message_count
        runtime_manager = memory_service_module.a_memorix_host_service
        kernel = await runtime_manager._ensure_kernel()
        metadata_store = kernel.metadata_store
        if metadata_store is None:
            raise RuntimeError("记忆元数据存储尚未就绪")
        checkpoint_count = await asyncio.to_thread(metadata_store.get_summary_checkpoint_count, chat_id)
        return max(in_memory_count, checkpoint_count)

    @staticmethod
    def _explicit_user_text(components: List[Any]) -> str:
        """只读取用户发送的文本组件，排除 VLM 生成的图片描述。"""

        parts = [component.text.strip() for component in components if isinstance(component, TextComponent)]
        return " ".join(part for part in parts if part)

    async def _handle_message(self, message: Any, *, component_paths: Optional[List[str]] = None) -> bool:
        if not self._enabled():
            return False
        raw_message = message.raw_message
        components = raw_message.components
        image_components = list(iter_message_image_components(components))
        if not image_components:
            return False
        chat_id = str(message.session_id).strip()
        message_id = str(message.message_id).strip()
        if not chat_id or not message_id:
            raise ValueError("图片消息缺少真实 chat_id 或 message_id")
        timestamp = message.timestamp.timestamp()
        user_statement = self._explicit_user_text(components)
        failures: List[Exception] = []
        for component_path, component in image_components:
            if component_paths is not None and component_path not in component_paths:
                continue
            try:
                if not component.binary_data:
                    await component.load_image_binary()
                result = await memory_service.image_memory(
                    action="ingest",
                    image_bytes=bytes(component.binary_data),
                    source_kind="chat",
                    external_ref=build_chat_external_ref(
                        chat_id=chat_id,
                        message_id=message_id,
                        component_path=component_path,
                    ),
                    scope_type="chat",
                    chat_id=chat_id,
                    message_id=message_id,
                    component_path=component_path,
                    occurred_at=timestamp,
                    user_statement=user_statement,
                )
                from src.chat.image_system.image_manager import image_manager

                if not result.get("success"):
                    raise RuntimeError(str(result.get("error") or "图片记忆写入失败"))

                cached_description = image_manager.get_cached_image_description(component.binary_hash)
                description = (
                    f"[图片：{cached_description}]" if cached_description else str(component.content or "").strip()
                )
                if result.get("success") and description:
                    await memory_service.image_memory(
                        action="describe",
                        content_hash=str(result.get("content_hash") or component.binary_hash),
                        text=description,
                    )
            except Exception as exc:
                exc.add_note(f"图片组件处理失败: message_id={message_id}, component_path={component_path}")
                failures.append(exc)
            finally:
                # 聊天记录只保留图片路径和哈希，需要时可重新载入，避免长期持有原始二进制。
                component.binary_data = b""
        if failures:
            # 处理完所有组件后完整暴露失败，任务保留供重试，已成功组件由外部引用去重。
            raise ExceptionGroup("消息中的图片组件处理失败", failures)
        return True


class MemoryAutomationService:
    def __init__(self) -> None:
        self.fact_writeback = PersonFactWritebackService()
        self.chat_summary_writeback = ChatSummaryWritebackService()
        self.image_writeback = ImageMemoryWritebackService()
        self._started = False

    async def start(self) -> None:
        if self._started:
            return
        await self.fact_writeback.start()
        await self.chat_summary_writeback.start()
        await self.image_writeback.start()
        self._started = True

    async def shutdown(self) -> None:
        if not self._started:
            return
        await self.image_writeback.shutdown()
        await self.chat_summary_writeback.shutdown()
        await self.fact_writeback.shutdown()
        self._started = False

    async def on_incoming_message(self, message: Any) -> None:
        if not self._started:
            await self.start()
        await self._run_message_tasks(self._observe_sender_identity(message), self.image_writeback.enqueue(message))

    async def on_message_sent(self, message: Any) -> None:
        if not self._started:
            await self.start()
        await self._run_message_tasks(
            self._observe_sender_identity(message),
            self.fact_writeback.enqueue(message),
            self.chat_summary_writeback.enqueue(message),
        )

    @staticmethod
    async def _run_message_tasks(*tasks: Awaitable[None]) -> None:
        """独立完成身份登记和各队列入队，再向调用方完整报告失败。"""
        results = await asyncio.gather(*tasks, return_exceptions=True)
        failures: List[Exception] = []
        for result in results:
            if isinstance(result, asyncio.CancelledError):
                raise result
            if isinstance(result, Exception):
                failures.append(result)
        if failures:
            raise ExceptionGroup("记忆身份登记或写回入队失败", failures)

    @staticmethod
    async def _observe_sender_identity(message: Any) -> None:
        """在昵称被后续消息覆盖前，按真实发送者 ID 保存本次观察到的称呼。"""
        if not global_config.a_memorix.plugin.enabled:
            return
        user = message.message_info.user_info
        group = message.message_info.group_info
        if not message.platform.strip() or not user.user_id.strip():
            raise ValueError("消息缺少真实的发送者 platform/user_id")
        identity = {
            "platform": message.platform,
            "user_id": user.user_id,
            "aliases": [user.user_nickname, user.user_cardname or ""],
            "group_id": group.group_id if group else "",
        }
        # 短暂的内核初始化或存储故障可以重试；原始 ID 和本次昵称始终来自同一条消息。
        for attempt in range(3):
            try:
                result = await memory_service.profile_admin(action="observe_identity", **identity)
                if not result.get("success"):
                    detail = result.get("error") or result.get("message") or result.get("reason")
                    raise RuntimeError(f"登记发送者身份失败: {detail}")
                return
            except Exception:
                if attempt == 2:
                    raise
                delay = 0.1 * (attempt + 1)
                logger.warning(f"登记发送者身份失败，{delay:.1f} 秒后重试", exc_info=True)
                await asyncio.sleep(delay)


memory_automation_service = MemoryAutomationService()
