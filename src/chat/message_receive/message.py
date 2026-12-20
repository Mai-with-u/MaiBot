from asyncio import Task
from contextvars import ContextVar
from typing import Any, Awaitable, Dict, Iterator, List, NamedTuple, Optional, Sequence, Set, Tuple

from sqlmodel import col, select

import asyncio

from src.common.logger import get_logger
from src.common.database.database import get_db_session
from src.common.database.database_model import Messages, PersonInfo
from src.common.data_models.person_info_data_model import parse_group_cardname_json
from src.common.data_models.mai_message_data_model import MaiMessage, UserInfo
from src.common.data_models.message_component_data_model import (
    AtComponent,
    DictComponent,
    EmojiComponent,
    FileComponent,
    ForwardNodeComponent,
    ImageComponent,
    ReplyComponent,
    StandardMessageComponents,
    TextComponent,
    VoiceComponent,
)

logger = get_logger("chat_message")


def get_command_text(message: "SessionMessage") -> str:
    """仅为命令匹配移除指向当前机器人的前导结构化 @，保留原始展示正文。"""
    text = (message.processed_plain_text or "").strip()
    if not text.startswith("@"):
        return text

    for component in message.raw_message.components:
        if isinstance(component, TextComponent) and not component.text.strip():
            continue
        if not isinstance(component, AtComponent):
            break
        if component.target_user_id != message.account_id:
            break
        name = component.target_user_cardname or component.target_user_nickname or component.target_user_id
        prefix = f"@{name}"
        # 只删掉与实际组件一致的渲染前缀；Hook 改写后的不匹配正文保持原样。
        if not text.startswith(prefix):
            break
        remainder = text[len(prefix):]
        if remainder and not remainder[0].isspace():
            break
        text = remainder.lstrip()
    return text


class _MentionName(NamedTuple):
    nickname: str
    cardname: Optional[str]
    configured_bot: bool = False


def _missing_mention_ids(components: Sequence[StandardMessageComponents]) -> Iterator[str]:
    """合并转发中的 @ 与正文共享一次人物查询。"""
    for component in components:
        if isinstance(component, AtComponent):
            if not component.target_user_cardname and not component.target_user_nickname:
                yield component.target_user_id
        elif isinstance(component, ForwardNodeComponent):
            for node in component.forward_components:
                yield from _missing_mention_ids(node.content)


def _load_mention_names(platform: str, group_id: Optional[str], user_ids: List[str]) -> Dict[str, _MentionName]:
    """在工作线程中解析机器人身份和本群名片，只返回展示所需字段。"""
    from src.config.config import global_config
    from src.services.bot_account_service import is_bot_self

    names: Dict[str, _MentionName] = {}
    pending: List[str] = []
    bot_nickname = global_config.bot.nickname.strip()
    for user_id in user_ids:
        if bot_nickname and is_bot_self(platform, user_id):
            names[user_id] = _MentionName(bot_nickname, bot_nickname, configured_bot=True)
        else:
            pending.append(user_id)
    if not pending:
        return names

    normalized_platform = platform.split("-", 1)[-1]
    with get_db_session(auto_commit=False) as session:
        for start in range(0, len(pending), 500):
            statement = select(PersonInfo.user_id, PersonInfo.user_nickname, PersonInfo.group_cardname).where(
                col(PersonInfo.platform) == normalized_platform,
                col(PersonInfo.user_id).in_(pending[start : start + 500]),
            )
            for user_id, nickname, raw_cards in session.exec(statement):
                cards = parse_group_cardname_json(raw_cards) if group_id is not None else None
                cardname = None
                if cards:
                    cardname = next((card.group_cardname for card in cards if card.group_id == group_id), None)
                names.setdefault(user_id, _MentionName(nickname, cardname))
    return names


_current_forward_node_task: ContextVar[Optional[Task[Any]]] = ContextVar(
    "_current_forward_node_task",
    default=None,
)


class MsgIDMapping:
    """单条消息及其转发节点共享的引用内容和 @ 名称缓存。"""

    def __init__(self) -> None:
        """初始化消息 ID 到内容的映射缓存。"""
        self.mapping: Dict[str, Tuple[str | Task[str], UserInfo]] = {}
        self.mention_names: Optional[Dict[str, _MentionName]] = None
        self._wait_edges: Dict[Task[Any], Dict[Task[Any], int]] = {}

    def add_wait_edge(self, waiter: Task[Any], target: Task[Any]) -> None:
        """记录一次转发节点任务之间的等待依赖。"""
        targets = self._wait_edges.setdefault(waiter, {})
        targets[target] = targets.get(target, 0) + 1

    def remove_wait_edge(self, waiter: Task[Any], target: Task[Any]) -> None:
        """移除一次转发节点任务之间的等待依赖。"""
        targets = self._wait_edges.get(waiter)
        if not targets:
            return
        remaining = targets.get(target, 0) - 1
        if remaining > 0:
            targets[target] = remaining
            return
        targets.pop(target, None)
        if not targets:
            self._wait_edges.pop(waiter, None)

    def would_create_cycle(self, waiter: Task[Any], target: Task[Any]) -> bool:
        """检查 ``waiter`` 等待 ``target`` 是否会构成引用环路。"""
        if waiter is target:
            return True
        visited: Set[Task[Any]] = set()
        stack: List[Task[Any]] = [target]
        while stack:
            current = stack.pop()
            if current is waiter:
                return True
            if current in visited:
                continue
            visited.add(current)
            stack.extend(self._wait_edges.get(current, ()))
        return False


async def _gather_component_texts(tasks: Sequence[Awaitable[str]]) -> List[str]:
    """等并行组件完成后再报告失败，避免重试时上一轮仍在写入原件。"""
    texts: List[str] = []
    failures: List[BaseException] = []
    for index, result in enumerate(await asyncio.gather(*tasks, return_exceptions=True)):
        if isinstance(result, asyncio.CancelledError):
            raise result
        if isinstance(result, BaseException):
            result.add_note(f"消息组件或转发节点处理失败: index={index}")
            failures.append(result)
        else:
            texts.append(result)
    if len(failures) == 1:
        raise failures[0]
    if failures:
        raise BaseExceptionGroup("多个消息组件处理失败", failures)
    return texts


class SessionMessage(MaiMessage):
    # 仅由 Host 入站链路写入，不接受消息字典或 Hook 序列化恢复。
    file_source: Optional[Dict[str, Any]] = None

    # 仅供当前 Maisaka 引用计数器使用，不序列化、不写入数据库。
    _quote_counter_position: Optional[Tuple[object, int]] = None

    # 仅记录适配器成功回执明确提供的平台最终 ID；没有回执时保持 None，
    # 不得使用发送前生成的内部 message_id 代替。
    platform_message_id: Optional[str] = None

    # 仅在内存中记录平台确认送达后失败的处理步骤，供调用方区分投递与后处理结果。
    post_delivery_errors: Tuple[str, ...] = ()

    #便于调试的打印函数
    def __str__(self) -> str:
        """返回适合日志输出的消息摘要。"""
        return self.to_debug_string()

    def __repr__(self) -> str:
        """返回适合调试场景的消息摘要。"""
        return self.to_debug_string()

    def to_debug_string(self) -> str:
        """构建包含引用信息的调试字符串。

        Returns:
            str: 适合记录日志的消息摘要。
        """
        user_info = self.message_info.user_info
        group_info = self.message_info.group_info
        chat_type = "group" if group_info else "private"
        group_id = group_info.group_id if group_info else None
        group_name = group_info.group_name if group_info else None
        component_summaries = [self._summarize_component(component) for component in self.raw_message.components]
        raw_components = ", ".join(component_summaries) if component_summaries else "empty"

        return (
            "SessionMessage("
            f"message_id={self.message_id!r}, "
            f"platform={self.platform!r}, "
            f"chat_type={chat_type!r}, "
            f"group_id={group_id!r}, "
            f"group_name={group_name!r}, "
            f"user_id={user_info.user_id!r}, "
            f"user_nickname={user_info.user_nickname!r}, "
            f"user_cardname={user_info.user_cardname!r}, "
            f"reply_to={self.reply_to!r}, "
            f"processed_plain_text={self._truncate_text(self.processed_plain_text)}, "
            f"raw_components=[{raw_components}]"
            ")"
        )

    @staticmethod
    def _truncate_text(text: str | None, max_length: int = 120) -> str:
        """截断较长文本，避免日志过长。

        Args:
            text: 原始文本。
            max_length: 最大保留长度。

        Returns:
            str: 截断后的文本表示。
        """
        if text is None:
            return "None"
        normalized_text = text.replace("\r", "\\r").replace("\n", "\\n")
        if len(normalized_text) <= max_length:
            return repr(normalized_text)
        return repr(f"{normalized_text[:max_length]}...")

    def _summarize_component(self, component: StandardMessageComponents) -> str:
        """生成单个消息组件的调试摘要。

        Args:
            component: 消息组件对象。

        Returns:
            str: 组件摘要文本。
        """
        if isinstance(component, TextComponent):
            return f"Text(text={self._truncate_text(component.text, 80)})"
        if isinstance(component, ImageComponent):
            return f"Image(content={self._truncate_text(component.content or None, 60)})"
        if isinstance(component, EmojiComponent):
            return f"Emoji(content={self._truncate_text(component.content or None, 60)})"
        if isinstance(component, AtComponent):
            target_name = component.target_user_cardname or component.target_user_nickname or component.target_user_id
            return f"At(target={target_name!r})"
        if isinstance(component, VoiceComponent):
            return f"Voice(content={self._truncate_text(component.content or None, 60)})"
        if isinstance(component, FileComponent):
            return f"File(name={component.name!r}, size={component.size!r})"
        if isinstance(component, ReplyComponent):
            sender_name = (
                component.target_message_sender_cardname
                or component.target_message_sender_nickname
                or component.target_message_sender_id
            )
            return (
                "Reply("
                f"target_message_id={component.target_message_id!r}, "
                f"target_sender={sender_name!r}, "
                f"target_content={self._truncate_text(component.target_message_content, 80)}"
                ")"
            )
        if isinstance(component, ForwardNodeComponent):
            return f"ForwardNode(count={len(component.forward_components)})"
        return f"{component.__class__.__name__}"
    #便于调试的打印函数end

    async def process(
        self,
        *,
        enable_heavy_media_analysis: bool = True,
        enable_voice_transcription: bool = True,
    ) -> None:
        """处理消息内容并转化为纯文本。

        Args:
            enable_heavy_media_analysis: 是否同步执行图片与表情包描述生成。
            enable_voice_transcription: 是否同步执行语音转写。
        """
        self._remove_voice_placeholder_text_components()
        id_content_map = MsgIDMapping()
        missing_ids = list(dict.fromkeys(_missing_mention_ids(self.raw_message.components)))
        if missing_ids:
            id_content_map.mention_names = await self._resolve_mention_names(missing_ids)
        self.processed_plain_text = await self._process_multiple_components(
            self.raw_message.components,
            id_content_map,
            enable_heavy_media_analysis=enable_heavy_media_analysis,
            enable_voice_transcription=enable_voice_transcription,
        )

    def _remove_voice_placeholder_text_components(self) -> None:
        """移除适配器随语音片段附带的文本占位，避免污染处理后的文本。"""

        has_voice_component = any(isinstance(component, VoiceComponent) for component in self.raw_message.components)
        if not has_voice_component:
            return

        self.raw_message.components = [
            component
            for component in self.raw_message.components
            if not (isinstance(component, TextComponent) and component.text.strip().lower() == "[voice]")
        ]

    async def process_single_component(
        self,
        component: StandardMessageComponents,
        id_content_map: MsgIDMapping,
        recursion_depth: int = 0,
        *,
        enable_heavy_media_analysis: bool = True,
        enable_voice_transcription: bool = True,
    ) -> str:
        """按类型处理单个消息组件。

        Args:
            component: 待处理的消息组件。
            id_content_map: 回复消息解析缓存。
            recursion_depth: 当前递归深度。
            enable_heavy_media_analysis: 是否同步执行图片与表情包描述生成。
            enable_voice_transcription: 是否同步执行语音转写。

        Returns:
            str: 组件对应的文本表示。
        """
        if isinstance(component, TextComponent):
            return component.text
        elif isinstance(component, ImageComponent):
            return await self.process_image_component(
                component,
                enable_heavy_media_analysis=enable_heavy_media_analysis,
            )
        elif isinstance(component, EmojiComponent):
            return await self.process_emoji_component(
                component,
                enable_heavy_media_analysis=enable_heavy_media_analysis,
            )
        elif isinstance(component, AtComponent):
            return await self.process_at_component(component, id_content_map.mention_names)
        elif isinstance(component, VoiceComponent):
            return await self.process_voice_component(
                component,
                enable_voice_transcription=enable_voice_transcription,
            )
        elif isinstance(component, FileComponent):
            return component.to_plain_text()
        elif isinstance(component, ReplyComponent):
            return await self.process_reply_component(component, id_content_map)
        elif isinstance(component, ForwardNodeComponent):
            return await self.process_forward_component(
                component,
                id_content_map,
                recursion_depth=recursion_depth + 1,
                enable_heavy_media_analysis=enable_heavy_media_analysis,
                enable_voice_transcription=enable_voice_transcription,
            )
        elif isinstance(component, DictComponent):
            return self.process_dict_component(component)
        else:
            raise NotImplementedError(f"暂时不支持的消息组件类型: {type(component)}")

    def process_dict_component(self, component: DictComponent) -> str:
        """处理字典组件，保留非标准消息的可读摘要。"""

        component_data = component.data
        raw_type = str(component_data.get("type") or "dict").strip().lower()
        raw_payload = component_data.get("data", component_data)

        if raw_type == "json" and isinstance(raw_payload, dict):
            return str(raw_payload.get("text") or raw_payload.get("prompt") or "[json]")
        if raw_type:
            return f"[{raw_type}]"
        return "[复杂消息]"

    async def process_image_component(
        self,
        component: ImageComponent,
        *,
        enable_heavy_media_analysis: bool = True,
    ) -> str:
        """处理图片组件。

        Args:
            component: 图片组件。
            enable_heavy_media_analysis: 是否同步执行图片描述生成。

        Returns:
            str: 图片组件对应的文本表示。
        """
        normalized_content = component.content.strip()
        if normalized_content:  # 先检查是否处理过
            component.content = normalized_content
            return normalized_content
        from src.chat.image_system.image_manager import image_manager

        # 先保存图片再获取描述；保存失败时上抛并保留原始字节，供调用方处理失败。
        desc = await image_manager.get_image_description(
            image_hash=component.binary_hash or None,
            image_bytes=component.binary_data,
            wait_for_build=enable_heavy_media_analysis,
        )

        # desc 为空时保持 content 为空，表示图片仍处于待识别状态；
        # 展示占位由 Maisaka 渲染层处理，避免把占位符当作已识别内容。
        content = f"[图片：{desc}]" if desc else ""
        component.content = content
        component.binary_data = b""  # 处理完就丢掉二进制数据，节省内存
        return content

    async def process_emoji_component(
        self,
        component: EmojiComponent,
        *,
        enable_heavy_media_analysis: bool = True,
    ) -> str:
        """处理表情包组件。

        Args:
            component: 表情包组件。
            enable_heavy_media_analysis: 是否同步执行表情包描述生成。

        Returns:
            str: 表情包组件对应的文本表示。
        """
        normalized_content = component.content.strip()
        if normalized_content:  # 先检查是否处理过
            component.content = normalized_content
            component.binary_data = b""  # 处理完就丢掉二进制数据，节省内存
            return normalized_content
        from src.emoji_system.emoji_manager import emoji_manager

        # 获取表情包描述。原件缓存失败时保留字节，供入站重试。
        tuple_content = await emoji_manager.get_emoji_description(
            emoji_hash=component.binary_hash or None,
            emoji_bytes=component.binary_data,
            session_id=self.session_id,
            wait_for_build=enable_heavy_media_analysis,
        )

        desc = tuple_content[0].strip() if tuple_content else ""
        content = f"[表情包: {desc}]" if desc else "[表情包]"
        component.content = content
        component.binary_data = b""  # 处理完就丢掉二进制数据，节省内存
        return content

    async def _resolve_mention_names(self, user_ids: List[str]) -> Dict[str, _MentionName]:
        group_info = self.message_info.group_info
        return await asyncio.to_thread(
            _load_mention_names, self.platform, group_info.group_id if group_info else None, user_ids
        )

    async def process_at_component(
        self, component: AtComponent, names: Optional[Dict[str, _MentionName]] = None
    ) -> str:
        # 如果已经有昵称或备注了，直接使用
        if component.target_user_cardname:
            return f"@{component.target_user_cardname}"
        elif component.target_user_nickname:
            return f"@{component.target_user_nickname}"
        if names is None:
            names = await self._resolve_mention_names([component.target_user_id])
        if name := names.get(component.target_user_id):
            component.target_user_nickname = name.nickname
            component.target_user_cardname = name.cardname
            component.uses_configured_bot_nickname = name.configured_bot
        if component.target_user_cardname:  # 优先使用群备注
            return f"@{component.target_user_cardname}"
        elif component.target_user_nickname:  # 其次使用昵称
            return f"@{component.target_user_nickname}"
        else:  # 最后使用用户ID
            return f"@{component.target_user_id}"

    async def process_voice_component(
        self,
        component: VoiceComponent,
        *,
        enable_voice_transcription: bool = True,
    ) -> str:
        """处理语音组件。

        先将语音原件落盘并写入索引，再释放内存中的原始字节，避免后续入库、
        WebUI 播放或 `VoiceComponent.to_seg()` 丢失音频原件。

        Args:
            component: 语音组件。
            enable_voice_transcription: 是否同步执行语音转写。

        Returns:
            str: 语音组件对应的文本表示。
        """
        from src.common.utils.utils_message import MessageUtils

        voice_bytes = component.binary_data
        if voice_bytes:
            # 先持久化原件再丢弃内存字节；保存失败时上抛并保留原始字节。
            await MessageUtils.store_voice_component_async(component)

        normalized_content = component.content.strip()
        if normalized_content:  # 先检查是否处理过
            component.content = normalized_content
            return normalized_content
        if not enable_voice_transcription:
            component.content = "[语音消息]"
            return component.content
        if not voice_bytes and component.binary_hash:
            await component.load_voice_binary()
            voice_bytes = component.binary_data
            component.binary_data = b""
        from src.common.utils.utils_voice import get_voice_text

        text = await get_voice_text(voice_bytes)
        content = "[语音消息，转录失败]" if text is None else f"[语音: {text}]"
        component.content = content
        return content

    async def process_reply_component(
        self,
        component: ReplyComponent,
        id_content_map: MsgIDMapping,
    ) -> str:
        if component.target_message_content and component.target_message_sender_id:
            target_name = (
                component.target_message_sender_cardname
                or component.target_message_sender_nickname
                or component.target_message_sender_id
            )
            return f"[回复了{target_name}的消息: {component.target_message_content}]"
        target_message_id = str(component.target_message_id or "").strip()
        if target_message_id and (result_item := id_content_map.mapping.get(target_message_id)):  # ID映射缓存优先
            content, sender_info = result_item
            if isinstance(content, Task):  # 如果是Task，说明是转发组件传入的占位结果，需要等待其完成
                target_task = content
                waiter = _current_forward_node_task.get()
                if waiter is not None and id_content_map.would_create_cycle(waiter, target_task):
                    logger.warning(f"检测到合并转发引用等待环，已短路占位: target_message_id={target_message_id}")
                    content = "[循环引用消息]"
                else:
                    if waiter is not None:
                        id_content_map.add_wait_edge(waiter, target_task)
                    try:
                        content = await target_task  # 获取最终结果
                    finally:
                        if waiter is not None:
                            id_content_map.remove_wait_edge(waiter, target_task)
                    id_content_map.mapping[target_message_id] = (content, sender_info)  # 更新为实际内容
            component.target_message_content = content
            tgt_msg_s_name = sender_info.user_cardname or sender_info.user_nickname or sender_info.user_id
            component.target_message_sender_cardname = sender_info.user_cardname
            component.target_message_sender_nickname = sender_info.user_nickname
            component.target_message_sender_id = sender_info.user_id
            return f"[回复了{tgt_msg_s_name}的消息: {content}]"
        elif target_message_id:  # 尝试从数据库根据消息id查找消息内容
            try:
                def load_original() -> Optional[Messages]:
                    with get_db_session(auto_commit=False) as session:
                        statement = select(Messages).filter_by(
                            platform=self.platform, session_id=self.session_id, message_id=target_message_id,
                        ).limit(2)
                        matches = session.exec(statement).all()
                        if len(matches) > 1:
                            raise ValueError("引用消息 ID 在当前聊天流中不唯一")
                        return matches[0] if matches else None

                if db_msg := await asyncio.to_thread(load_original):
                    component.target_message_content = db_msg.processed_plain_text
                    component.target_message_sender_cardname = db_msg.user_cardname
                    component.target_message_sender_nickname = db_msg.user_nickname
                    component.target_message_sender_id = db_msg.user_id
                    tgt_msg_s_name = db_msg.user_cardname or db_msg.user_nickname or db_msg.user_id
                    return f"[回复了{tgt_msg_s_name}的消息: {db_msg.processed_plain_text}]"
            except Exception as e:
                logger.error(f"查询回复消息时发生错误: {e}")

        if component.target_message_content:
            return f"[回复了一条作者未核验的消息: {component.target_message_content}]"
        return "[回复了一条消息，但原消息已无法访问]"

    async def process_forward_component(
        self,
        component: ForwardNodeComponent,
        id_content_map: MsgIDMapping,
        recursion_depth: int = 0,
        *,
        enable_heavy_media_analysis: bool = True,
        enable_voice_transcription: bool = True,
    ) -> str:
        """处理合并转发组件。

        Args:
            component: 合并转发组件。
            id_content_map: 回复消息解析缓存。
            recursion_depth: 当前递归深度。
            enable_heavy_media_analysis: 是否同步执行图片与表情包描述生成。
            enable_voice_transcription: 是否同步执行语音转写。

        Returns:
            str: 合并转发组件对应的文本表示。
        """
        task_list: List[Task[str]] = []
        node_user_info_list: List[UserInfo] = []
        parent_task = _current_forward_node_task.get()

        async def _run_forward_node(node_content: Sequence[StandardMessageComponents]) -> str:
            current = asyncio.current_task()
            assert current is not None
            token = _current_forward_node_task.set(current)
            try:
                return await self._process_multiple_components(
                    node_content,
                    id_content_map,
                    recursion_depth + 1,
                    enable_heavy_media_analysis=enable_heavy_media_analysis,
                    enable_voice_transcription=enable_voice_transcription,
                )
            finally:
                _current_forward_node_task.reset(token)

        for node in component.forward_components:
            task = asyncio.create_task(_run_forward_node(node.content))
            node_user_info = UserInfo(node.user_id or "未知用户", node.user_nickname, node.user_cardname)
            # 仅登记非空消息 ID，避免空 ID 互相覆盖导致引用错位或自等死锁。
            node_message_id = str(node.message_id or "").strip()
            if node_message_id:
                id_content_map.mapping.setdefault(node_message_id, (task, node_user_info))
            if parent_task is not None:
                id_content_map.add_wait_edge(parent_task, task)

            task_list.append(task)
            node_user_info_list.append(node_user_info)

        try:
            results = await _gather_component_texts(task_list)  # 并行处理节点内容
        finally:
            if parent_task is not None:
                for task in task_list:
                    id_content_map.remove_wait_edge(parent_task, task)
        forward_texts = []
        for usr_info, result in zip(node_user_info_list, results, strict=True):
            msg_sender_name = usr_info.user_cardname or usr_info.user_nickname or usr_info.user_id or "未知用户"
            forward_texts.append(f"{'-' * recursion_depth * 2} 【{msg_sender_name}】: {result}")
        return "【合并转发消息: \n" + "\n".join(forward_texts) + "\n】"

    async def _process_multiple_components(
        self,
        components: Sequence[StandardMessageComponents],
        id_content_map: MsgIDMapping,
        recursion_depth: int = 0,
        *,
        enable_heavy_media_analysis: bool = True,
        enable_voice_transcription: bool = True,
    ) -> str:
        """并行处理多个消息组件。

        Args:
            components: 待处理的组件序列。
            id_content_map: 回复消息解析缓存。
            recursion_depth: 当前递归深度。
            enable_heavy_media_analysis: 是否同步执行图片与表情包描述生成。
            enable_voice_transcription: 是否同步执行语音转写。

        Returns:
            str: 多个组件拼接后的文本表示。
        """
        tasks = [
            self.process_single_component(
                component,
                id_content_map,
                recursion_depth,
                enable_heavy_media_analysis=enable_heavy_media_analysis,
                enable_voice_transcription=enable_voice_transcription,
            )
            for component in components
        ]
        return " ".join(await _gather_component_texts(tasks))
