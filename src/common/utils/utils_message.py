from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from maim_message import MessageBase, Seg
from sqlalchemy import update
from sqlmodel import Session, col, select

import asyncio
import base64
import msgpack
import re
import threading

from src.common.atomic_file import write_bytes_atomic
from src.common.data_models.message_component_data_model import (
    AtComponent,
    DictComponent,
    EmojiComponent,
    FileComponent,
    ForwardNodeComponent,
    ImageComponent,
    MessageSequence,
    ReplyComponent,
    StandardMessageComponents,
    TextComponent,
    VoiceComponent,
)
from src.common.logger import get_logger
from src.common.paths import get_instance_root
from src.config.config import global_config

from .image_path import resolve_stored_image_path, serialize_stored_image_path

if TYPE_CHECKING:
    from src.chat.message_receive.message import SessionMessage

logger = get_logger("message_utils")


# 串行化 store_message_to_db / update_message_id 的 SQLite 写入：
# 底层 SQLite WAL 仅允许单写，busy_timeout 15s。bot 进程不只一个 event loop
# （bot.py 主 loop、WebUI 在另一个线程的独立 loop、临时 asyncio.run 调用等），
# 因此 lock 必须是进程级的 threading.Lock 而不是 asyncio.Lock；后者只能互斥
# 同一个 loop 内的协程，跨 loop / 跨线程时形同虚设。
# 锁直接持有在同步方法本体里，所有调用路径（同步直调、async wrapper 经 to_thread、
# 测试 / 迁移脚本直调）都被串行化，不存在绕过路径。
_DB_WRITE_THREAD_LOCK = threading.Lock()


class MessageUtils:
    @staticmethod
    def from_db_record_msg_to_MaiSeq(raw_content: bytes) -> MessageSequence:
        unpacked_data = msgpack.unpackb(raw_content)
        return MessageSequence.from_dict(unpacked_data)

    @staticmethod
    def from_MaiSeq_to_db_record_msg(msg: MessageSequence) -> bytes:
        dict_representation = msg.to_dict()
        return msgpack.packb(dict_representation)  # type: ignore

    @staticmethod
    def from_maim_message_segments_to_MaiSeq(message: "MessageBase") -> MessageSequence:
        """从maim_message.MessageBase.message_segment转换为MessageSequence"""
        raw_msg_seq = message.message_segment
        components: List[StandardMessageComponents] = []
        if not raw_msg_seq:
            return MessageSequence(components)
        if raw_msg_seq.type == "seglist":
            assert isinstance(raw_msg_seq.data, list), "seglist类型的message_segment数据应该是一个列表"
            components.extend(MessageUtils._parse_maim_message_segment_to_component(item) for item in raw_msg_seq.data)
        elif raw_msg_seq.type in {"text", "image", "emoji", "voice", "file", "at", "reply", "dict"}:
            components.append(MessageUtils._parse_maim_message_segment_to_component(raw_msg_seq))
        else:
            raise NotImplementedError(f"暂时不支持的消息片段类型: {raw_msg_seq.type}")
        return MessageSequence(components)

    @staticmethod
    async def from_MaiSeq_to_maim_message_segments(msg_seq: MessageSequence) -> List[Seg]:
        """从MessageSequence转换为maim_message.MessageBase.message_segment格式的列表"""
        segments = []
        for component in msg_seq.components:
            if isinstance(component, DictComponent):
                seg = Seg(type="dict", data=component.data)  # type: ignore
            else:
                seg = await component.to_seg()
            segments.append(seg)
        return segments

    @staticmethod
    def _parse_maim_message_segment_to_component(seg: Seg) -> "StandardMessageComponents":
        if seg.type == "text":
            assert isinstance(seg.data, str), "text类型的seg数据应该是字符串"
            return TextComponent(text=seg.data)
        elif seg.type == "image":
            assert isinstance(seg.data, str), "image类型的seg数据应该是base64字符串"
            image_bytes = base64.b64decode(seg.data)
            return ImageComponent(binary_data=image_bytes)
        elif seg.type == "emoji":
            assert isinstance(seg.data, str), "emoji类型的seg数据应该是base64字符串"
            emoji_bytes = base64.b64decode(seg.data)
            return EmojiComponent(binary_data=emoji_bytes)
        elif seg.type == "voice":
            assert isinstance(seg.data, str), "voice类型的seg数据应该是base64字符串"
            voice_bytes = base64.b64decode(seg.data)
            return VoiceComponent(binary_data=voice_bytes)
        elif seg.type == "file":
            assert isinstance(seg.data, dict), "file类型的seg数据应该是字典"
            return FileComponent.from_payload(seg.data)
        elif seg.type == "at":
            return MessageUtils._parse_at_segment_data(seg.data)
        elif seg.type == "reply":
            assert isinstance(seg.data, str), "reply类型的seg数据应该是字符串"
            return ReplyComponent(target_message_id=seg.data)
        elif seg.type == "dict":
            assert isinstance(seg.data, dict), "dict类型的seg数据应该是字典"
            if str(seg.data.get("type") or "").strip().lower() == "file":
                raw_payload = seg.data.get("data", seg.data)
                if isinstance(raw_payload, dict):
                    return FileComponent.from_payload(raw_payload)
            return DictComponent(data=seg.data)
        else:
            raise NotImplementedError(f"暂时不支持的消息片段类型: {seg.type}")

    @staticmethod
    def _parse_at_segment_data(data: Any) -> AtComponent:
        """解析 @ 消息片段，兼容旧字符串格式和 OneBot 字典格式。"""

        if isinstance(data, dict):
            target_user_id = MessageUtils._first_non_empty_string(
                data.get("target_user_id"),
                data.get("qq"),
                data.get("user_id"),
                data.get("id"),
            )
            target_user_nickname = MessageUtils._first_non_empty_string(
                data.get("target_user_nickname"),
                data.get("nickname"),
                data.get("name"),
            )
            target_user_cardname = MessageUtils._first_non_empty_string(
                data.get("target_user_cardname"),
                data.get("card"),
            )
            return AtComponent(
                target_user_id=target_user_id,
                target_user_nickname=target_user_nickname or None,
                target_user_cardname=target_user_cardname or None,
            )

        assert isinstance(data, str), "at类型的seg数据应该是字符串或字典"
        return AtComponent(target_user_id=data)

    @staticmethod
    def _first_non_empty_string(*values: Any) -> str:
        """返回第一个非空字符串表示。"""

        for value in values:
            if value is None:
                continue
            text = str(value).strip()
            if text:
                return text
        return ""

    @staticmethod
    def check_ban_words(text: str) -> Tuple[bool, Optional[str]]:
        """检查消息是否包含过滤词

        Args:
            text: 待检查的文本

        Returns:
            bool: 是否包含过滤词
        """
        if not text:
            return False, None
        return next(
            ((True, word) for word in global_config.message_receive.ban_words if word in text),
            (False, None),
        )

    @staticmethod
    def check_ban_regex(text: str) -> Tuple[bool, Optional[str]]:
        """检查消息是否匹配过滤正则表达式

        Args:
            text: 待检查的文本
            chat: 聊天对象
            userinfo: 用户信息

        Returns:
            bool: 是否匹配过滤正则
        """
        # 检查text是否为None或空字符串
        if not text:
            return False, None
        return next(
            ((True, pattern) for pattern in global_config.message_receive.ban_msgs_regex if re.search(pattern, text)),
            (False, None),
        )

    @staticmethod
    def store_message_to_db(message: "SessionMessage"):
        """存储消息到数据库，此方法没有update机制。

        图片解码和媒体落盘在写锁外完成。锁只串行化 SQLite 写入，
        参见 `_DB_WRITE_THREAD_LOCK` 注释。
        """
        from src.common.database.database import get_db_session

        MessageUtils.fill_reply_frequency_if_available(message)
        prepared_voices: Dict[int, Tuple[str, Path]] = {}
        prepared_image_paths = MessageUtils.process_message_components_before_store(
            message.raw_message.components,
            prepared_voices=prepared_voices,
        )
        persisted_voices: List[VoiceComponent] = []
        with _DB_WRITE_THREAD_LOCK:
            with get_db_session() as session:
                MessageUtils._persist_media_components(
                    message.raw_message.components,
                    session,
                    prepared_image_paths,
                    persisted_voices=persisted_voices,
                    prepared_voices=prepared_voices,
                )
                db_message = message.to_db_instance()
                session.add(db_message)
        for voice_component in persisted_voices:
            voice_component.binary_data = b""

    @staticmethod
    async def store_message_to_db_async(message: "SessionMessage") -> None:
        """异步存储消息到数据库。

        把同步 SQLAlchemy session 移出事件循环；锁逻辑在 `store_message_to_db`
        本体里持有，本方法仅做 `to_thread` 透传。
        """
        await asyncio.to_thread(MessageUtils.store_message_to_db, message)

    @staticmethod
    def fill_reply_frequency_if_available(message: "SessionMessage") -> None:
        """在消息入库前补充当前会话的生效回复频率。"""

        if message.reply_frequency is not None:
            return

        from src.chat.heart_flow.heartflow_manager import heartflow_manager

        session_id = message.session_id.strip()
        runtime = heartflow_manager.heartflow_chat_list.get(session_id)
        if runtime is not None:
            message.reply_frequency = runtime._get_effective_reply_frequency()
            return

        from src.common.utils.utils_config import ChatConfigUtils

        message.reply_frequency = ChatConfigUtils.get_talk_value(
            session_id, is_group_chat=message.message_info.group_info is not None
        )

    @staticmethod
    def process_message_components_before_store(
        components: List[StandardMessageComponents],
        prepared_voices: Optional[Dict[int, Tuple[str, Path]]] = None,
    ) -> Dict[int, Path]:
        """在获取数据库写锁前完成图片解码与图片、语音落盘。"""

        prepared_image_paths: Dict[int, Path] = {}
        for component in components:
            if isinstance(component, ImageComponent) and component.binary_data:
                image_path = MessageUtils._write_image_file(component)
                if image_path is not None:
                    prepared_image_paths[id(component)] = image_path
            elif isinstance(component, VoiceComponent) and component.binary_data:
                staged_voice = MessageUtils._write_voice_file(component.binary_data)
                if prepared_voices is not None:
                    prepared_voices[id(component)] = staged_voice
            elif isinstance(component, ForwardNodeComponent):
                for forward_component in component.forward_components:
                    prepared_image_paths.update(
                        MessageUtils.process_message_components_before_store(
                            forward_component.content,
                            prepared_voices=prepared_voices,
                        )
                    )
        return prepared_image_paths

    @staticmethod
    def _write_image_file(component: ImageComponent) -> Optional[Path]:
        image_hash = component.binary_hash.strip()
        if not image_hash:
            return None
        image_dir = get_instance_root() / "data" / "images"
        image_format = MessageUtils._detect_image_format(component.binary_data)
        image_path = image_dir / f"{image_hash}.{image_format}"
        if not image_path.exists():
            write_bytes_atomic(image_path, component.binary_data)
        return image_path

    @staticmethod
    def _write_voice_file(data: bytes) -> Tuple[str, Path]:
        from .utils_file import FileUtils

        return FileUtils.write_voice_file(data)

    @staticmethod
    def store_voice_component(component: VoiceComponent) -> None:
        """将语音组件原件落盘并写入 BinaryData 索引，提交成功后清空内存字节。"""
        if not component.binary_data:
            return

        from src.common.database.database import get_db_session

        from .utils_file import FileUtils

        voice_bytes = component.binary_data
        staged_voice = MessageUtils._write_voice_file(voice_bytes)
        with _DB_WRITE_THREAD_LOCK:
            with get_db_session() as session:
                digest = FileUtils.store_voice(session, voice_bytes, staged=staged_voice)
        component.binary_hash = digest
        component.binary_data = b""

    @staticmethod
    async def store_voice_component_async(component: VoiceComponent) -> None:
        """在工作线程中持久化语音组件并释放内存中的原始音频字节。"""
        await asyncio.to_thread(MessageUtils.store_voice_component, component)

    @staticmethod
    def _persist_media_components(
        components: List[StandardMessageComponents],
        session: Session,
        prepared_image_paths: Optional[Dict[int, Path]] = None,
        persisted_voices: Optional[List[VoiceComponent]] = None,
        prepared_voices: Optional[Dict[int, Tuple[str, Path]]] = None,
    ) -> None:
        """保存消息及转发节点中的图片和语音原件。"""
        from src.common.database.database_model import Images, ImageType
        from .utils_file import FileUtils

        for component in components:
            if isinstance(component, ImageComponent):
                MessageUtils._persist_image_component(
                    component, session, Images, ImageType, prepared_image_paths
                )
            elif isinstance(component, VoiceComponent) and component.binary_data:
                staged_voice = prepared_voices.get(id(component)) if prepared_voices is not None else None
                component.binary_hash = FileUtils.store_voice(session, component.binary_data, staged=staged_voice)
                if persisted_voices is not None:
                    persisted_voices.append(component)
            elif isinstance(component, ForwardNodeComponent):
                for forward_component in component.forward_components:
                    MessageUtils._persist_media_components(
                        forward_component.content,
                        session,
                        prepared_image_paths,
                        persisted_voices=persisted_voices,
                        prepared_voices=prepared_voices,
                    )

    @staticmethod
    def _persist_image_component(
        component: ImageComponent,
        session: Any,
        images_model: Any,
        image_type_model: Any,
        prepared_image_paths: Optional[Dict[int, Path]] = None,
    ) -> None:
        """保存图片文件和图片库记录，确保后续可以通过消息 hash 回读原图。"""
        if not component.binary_data:
            return

        image_hash = component.binary_hash.strip()
        if not image_hash:
            return

        statement = select(images_model).filter_by(image_hash=image_hash, image_type=image_type_model.IMAGE).limit(1)
        existing_record = session.exec(statement).first()
        if existing_record is not None and resolve_stored_image_path(existing_record.full_path).is_file():
            existing_record.no_file_flag = False
            existing_record.last_used_time = datetime.now()
            session.add(existing_record)
            return

        image_path = prepared_image_paths.get(id(component)) if prepared_image_paths is not None else None
        if image_path is None:
            image_path = MessageUtils._write_image_file(component)
            if image_path is None:
                return

        if existing_record is not None:
            existing_record.description = component.content.strip()
            existing_record.full_path = serialize_stored_image_path(image_path)
            existing_record.no_file_flag = False
            existing_record.last_used_time = datetime.now()
            existing_record.vlm_processed = bool(component.content.strip())
            session.add(existing_record)
        else:
            session.add(
                images_model(
                    image_hash=image_hash,
                    description=component.content.strip(),
                    full_path=serialize_stored_image_path(image_path),
                    image_type=image_type_model.IMAGE,
                    last_used_time=datetime.now(),
                    vlm_processed=bool(component.content.strip()),
                )
            )

    @staticmethod
    def _detect_image_format(image_bytes: bytes) -> str:
        """识别图片格式，失败时使用 png 作为兼容后缀。"""
        try:
            from PIL import Image as PILImage

            import io

            with PILImage.open(io.BytesIO(image_bytes)) as image:
                image_format = (image.format or "").lower()
                if image_format == "jpeg":
                    return "jpg"
                if image_format:
                    return image_format
        except Exception as exc:
            logger.warning(f"识别消息图片格式失败，将按 png 保存: {exc}")
        return "png"

    @staticmethod
    def update_message_id(old_message_id: str, new_message_id: str) -> bool:
        """将已入库消息的临时 ID 回填为平台真实 ID。

        Args:
            old_message_id: 发送阶段生成的内部临时消息 ID。
            new_message_id: 适配器回传的真实平台消息 ID。

        Returns:
            bool: 存在并成功更新目标消息时返回 ``True``，否则返回 ``False``。
        """
        normalized_old_message_id = str(old_message_id).strip()
        normalized_new_message_id = str(new_message_id).strip()
        if not normalized_old_message_id or not normalized_new_message_id:
            return False
        if normalized_old_message_id == normalized_new_message_id:
            return False

        from src.common.database.database import get_db_session
        from src.common.database.database_model import Messages

        with _DB_WRITE_THREAD_LOCK:
            with get_db_session() as session:
                # 回送只携带临时 ID，须先确定唯一来源，再在该聊天流内处理平台 ID 和引用。
                sources = session.exec(select(Messages).filter_by(message_id=normalized_old_message_id).limit(2)).all()
                if not sources:
                    return False
                if len(sources) > 1:
                    logger.warning(f"回填消息的临时 ID 不唯一: {normalized_old_message_id}")
                    return False
                source = sources[0]
                if not source.session_id:
                    logger.warning(f"回填消息缺少聊天流 ID: {normalized_old_message_id}")
                    return False

                existing_target = session.exec(
                    select(Messages.id)
                    .filter_by(session_id=source.session_id, message_id=normalized_new_message_id)
                    .limit(1)
                ).first()
                if existing_target is not None:
                    logger.warning(
                        f"消息 ID 回填时发现真实 ID 已存在: session_id={source.session_id} "
                        f"{normalized_old_message_id} -> {normalized_new_message_id}"
                    )
                    return False

                source.message_id = normalized_new_message_id
                session.exec(
                    update(Messages)
                    .where(
                        col(Messages.session_id) == source.session_id,
                        col(Messages.reply_to) == normalized_old_message_id,
                    )
                    .values(reply_to=normalized_new_message_id)
                )

        return True

    @staticmethod
    async def update_message_id_async(old_message_id: str, new_message_id: str) -> bool:
        """异步回填消息 ID。

        把同步 SQLAlchemy session 移出事件循环；锁逻辑在 `update_message_id`
        本体里持有，本方法仅做 `to_thread` 透传。
        """
        return await asyncio.to_thread(MessageUtils.update_message_id, old_message_id, new_message_id)
