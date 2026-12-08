from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
from functools import partial
from io import BytesIO
from pathlib import Path
from PIL import Image
from sqlalchemy import Table, create_engine
from sqlalchemy.orm import class_mapper
from sqlmodel import Session, SQLModel
from types import SimpleNamespace
from typing import Any, Callable, Iterator, List, Optional, Protocol, Tuple, cast
from unittest.mock import patch

import base64
import pytest

from src.chat.message_receive.chat_manager import BotChatSession
from src.common.data_models.message_component_data_model import (
    EmojiComponent,
    ImageComponent,
    MessageSequence,
    TextComponent,
)
from src.common.database.database_model import ImageType, Images
from src.llm_models.payload_content.context_item import (
    AssistantMessageItem,
    ContextContentPart,
    ContextImagePart,
    ContextItem,
    ContextItemBuilder,
    ContextItemMeta,
    ContextTextPart,
    FunctionCallOutputItem,
    SystemMessageItem,
    UserMessageItem,
)
from src.maisaka.context import messages as context
from src.maisaka.context.messages import LLMContextMessage
from src.maisaka.visual import deferred_images
from src.maisaka.visual.deferred_images import (
    append_context_image,
    defer_context_image_encoding,
    transform_context_image,
)
from src.maisaka.visual.message_limiter import limit_latest_images_in_messages


def image_bytes(fmt="PNG"):
    output = BytesIO()
    Image.new("RGB", (8, 8), "red").save(output, format=fmt)
    return output.getvalue()


class _HasWrapped(Protocol):
    __wrapped__: Callable[..., Any]


def _unwrap(method: object) -> Callable[..., Any]:
    return cast(_HasWrapped, method).__wrapped__


def _keep_items(items: List[ContextItem]) -> List[ContextItem]:
    return items


def _require_item(item: Optional[ContextItem]) -> ContextItem:
    if item is None:
        raise AssertionError("上下文条目不存在")
    return item


def _context_items(*items: ContextItem) -> List[ContextItem]:
    resolved: List[ContextItem] = []
    for item in items:
        resolved.append(item)
    return resolved


def _parts(item: ContextItem) -> Tuple[ContextContentPart, ...]:
    if not isinstance(item, (SystemMessageItem, UserMessageItem, AssistantMessageItem, FunctionCallOutputItem)):
        raise AssertionError(f"上下文条目没有内容片段: {type(item).__name__}")
    return item.parts


def _image_part(part: ContextContentPart) -> ContextImagePart:
    if not isinstance(part, ContextImagePart):
        raise AssertionError(f"期望图片片段，实际是 {type(part).__name__}")
    return part


def _image_component(component: object) -> ImageComponent:
    if not isinstance(component, ImageComponent):
        raise AssertionError(f"期望图片组件，实际是 {type(component).__name__}")
    return component


def _pixel_alpha(image: Image.Image) -> int:
    pixel = image.getpixel((0, 0))
    if not isinstance(pixel, tuple):
        raise AssertionError(f"期望像素元组，实际是 {type(pixel).__name__}")
    alpha = pixel[3]
    if not isinstance(alpha, int):
        raise AssertionError(f"期望透明度整数，实际是 {type(alpha).__name__}")
    return alpha


def history(fmt: str = "PNG") -> List[context.ContentContextMessage]:
    data = image_bytes(fmt)
    entries: List[context.ContentContextMessage] = []
    for _ in range(3):
        entries.append(context.ContentContextMessage(
            raw_message=MessageSequence([TextComponent("before"), ImageComponent(binary_hash="", binary_data=data),
                                         ImageComponent(binary_hash="", binary_data=data), TextComponent("after")]),
            visible_text="message", timestamp=datetime(2026, 1, 1),
        ))
    return entries


@pytest.mark.parametrize("limit", [0, 1, 2, 6, 10])
@pytest.mark.parametrize("visual", [True, False])
@pytest.mark.parametrize("fmt", ["PNG", "BMP"])
def test_identical_items_and_only_retained_images_encoded(limit, visual, fmt):
    entries = history(fmt)
    def build() -> List[ContextItem]:
        items = [_require_item(entry.to_context_item(enable_visual_message=visual)) for entry in entries]
        return limit_latest_images_in_messages(items, max_image_num=limit)
    expected = build()
    optimized = defer_context_image_encoding(_keep_items)(build)
    with patch.object(context, "_encode_image_for_context", wraps=context._encode_image_for_context) as encode:
        actual = optimized()
    assert actual == expected
    assert encode.call_count == (min(limit, 6) if visual else 0)
    assert all(_image_component(entry.raw_message.components[1]).binary_data for entry in entries)


def test_emoji_resize_is_skipped_when_discarded():
    entry = context.ContentContextMessage(
        raw_message=MessageSequence([EmojiComponent(binary_data=image_bytes(), binary_hash="deferred-test")]),
        visible_text="emoji", timestamp=datetime(2026, 1, 1),
    )
    def build() -> List[ContextItem]:
        return limit_latest_images_in_messages(
            [_require_item(entry.to_context_item(limit_emoji_size=True))], max_image_num=0,
        )
    expected = build()
    with patch.object(context.emoji_image_cache, "get", side_effect=AssertionError("discarded emoji encoded")):
        assert defer_context_image_encoding(_keep_items)(build)() == expected


def test_preserved_images_and_existing_items_keep_identity():
    fixed = ContextItemBuilder().add_image_content("png", base64.b64encode(image_bytes()).decode()).build()
    def build() -> List[ContextItem]:
        builder = ContextItemBuilder()
        append_context_image(builder, lambda: ("jpeg", "aGVsbG8="))
        return limit_latest_images_in_messages(
            _context_items(fixed, builder.build()), max_image_num=0, preserved_item_ids={fixed.meta.item_id},
        )
    result = defer_context_image_encoding(_keep_items)(build)()
    assert result[0] is fixed
    assert not any(isinstance(part, ContextImagePart) for part in _parts(result[1]))


def test_scope_restored_after_failure_and_between_threads():
    def build(value: str) -> List[ContextItem]:
        builder = ContextItemBuilder().set_meta(ContextItemMeta.create(item_id=value))
        append_context_image(builder, lambda: ("png", value))
        return _context_items(builder.build())
    optimized = defer_context_image_encoding(_keep_items)(build)
    with ThreadPoolExecutor(max_workers=4) as pool:
        values = list(pool.map(optimized, ["aA==", "Yg==", "Yw==", "ZA=="]))
    assert [_image_part(_parts(items[0])[0]).image_base64 for items in values] == ["aA==", "Yg==", "Yw==", "ZA=="]
    @defer_context_image_encoding(_keep_items)
    def failing() -> List[ContextItem]:
        append_context_image(ContextItemBuilder(), lambda: ("png", "aA=="))
        raise ValueError("expected")
    with pytest.raises(ValueError, match="expected"):
        failing()
    assert _image_part(_parts(build("aA==")[0])[0]).image_base64 == "aA=="


def test_planner_uses_limit_before_encoding(monkeypatch):
    from src.config.config import global_config
    from src.maisaka.chat_loop_service import MaisakaChatLoopService
    entries = cast(List[LLMContextMessage], history())
    monkeypatch.setattr(global_config.visual, "max_image_num", 2)
    service = MaisakaChatLoopService(chat_system_prompt="system")
    with patch.object(context, "_encode_image_for_context", wraps=context._encode_image_for_context) as encode:
        actual, count = service._build_request_messages(entries, enable_visual_message=True)
    assert encode.call_count == 2
    expected, expected_count = _unwrap(service._build_request_messages)(service, entries, enable_visual_message=True)
    assert count == expected_count
    # Generated system/time item identities vary per build; historical items must match exactly.
    assert actual[1:count+1] == expected[1:expected_count+1]
    assert [_parts(item) for item in actual] == [_parts(item) for item in expected]


def test_compaction_uses_image_descriptions_without_encoding_binary():
    from src.maisaka.context.compaction import message_text_for_compaction
    entries = history()
    with patch.object(context, "_encode_image_for_context", wraps=context._encode_image_for_context) as encode:
        batches = [message_text_for_compaction(entry) for entry in entries]
    assert batches
    assert encode.call_count == 0
    assert all("base64" not in batch for batch in batches)


@pytest.mark.parametrize("limit", [0, 2, 5])
@pytest.mark.parametrize("mode", ["RGB", "RGBA"])
@pytest.mark.parametrize("quality,max_image_side", [("normal", 512), ("high", 1024)])
def test_reply_replyer_resizes_only_retained_images(monkeypatch, limit, mode, quality, max_image_side):
    from src.chat.replyer.maisaka_generator_base import BaseMaisakaReplyGenerator
    from src.config.config import global_config

    monkeypatch.setattr(global_config.visual, "max_image_num", limit)
    monkeypatch.setattr(global_config.visual, "image_quality", quality)
    service = object.__new__(BaseMaisakaReplyGenerator)
    service.chat_stream = cast(Optional[BotChatSession], SimpleNamespace(session_id="test", is_group_session=True))
    # 仅隔离模板和 IM 来源依赖，保留实际入口、图片筛选、缩放及延迟编码链路。
    monkeypatch.setattr(service, "_is_replyer_filtered_history_message", lambda message: False)
    monkeypatch.setattr(service, "_select_reply_prompt_name", lambda **kwargs: "test")
    monkeypatch.setattr(service, "_build_personality_prompt", lambda: "persona")
    monkeypatch.setattr(service, "_build_reply_template_context", lambda **kwargs: {})
    monkeypatch.setattr(
        service, "_load_prompt",
        lambda name, **kwargs: kwargs["identity"] if "identity" in kwargs else kwargs["dialogue_prompt"] + "\nreply",
        raising=False,
    )
    monkeypatch.setattr(service, "_render_reply_history_line", lambda message, history_by_id: message.visible_text)
    output = BytesIO()
    Image.new(mode, (800, 400), (255, 0, 0, 128) if mode == "RGBA" else "red").save(output, format="PNG")
    data = output.getvalue()
    entries: List[context.ContentContextMessage] = []
    for _ in range(3):
        entries.append(context.ContentContextMessage(
            raw_message=MessageSequence([
                TextComponent("before"), ImageComponent(binary_hash="", binary_data=data),
                EmojiComponent(binary_hash="", binary_data=data), TextComponent("after"),
            ]),
            visible_text="message", timestamp=datetime(2026, 1, 1),
        ))
    selected_history = cast(List[LLMContextMessage], entries)
    expected = _unwrap(service._build_request_messages)(
        service, selected_history, reply_message=None, reply_reason="reason",
        enable_visual_message=True, prompt_profile="mai_replier",
    )
    with patch.object(context, "_encode_image_for_context", wraps=context._encode_image_for_context) as encode:
        actual = service._build_request_messages(
            selected_history, reply_message=None, reply_reason="reason",
            enable_visual_message=True, prompt_profile="mai_replier",
        )
    assert encode.call_count == limit
    assert [_parts(item) for item in actual] == [_parts(item) for item in expected]
    parts = [part for item in actual for part in _parts(item) if isinstance(part, ContextImagePart)]
    assert len(parts) == limit
    for index, part in enumerate(parts):
        with Image.open(BytesIO(base64.b64decode(part.image_base64, validate=True))) as image:
            max_side = 128 if index < limit - 3 else 640
            if (6 - limit + index) % 2 == 0:
                max_side = min(max_side, max_image_side)
            assert image.size == (max_side, max_side // 2)
            assert image.mode == mode
            if mode == "RGBA":
                assert _pixel_alpha(image) == 128
    assert all(_image_component(entry.raw_message.components[1]).binary_data == data for entry in entries)
    assert all(isinstance(entry.raw_message.components[2], EmojiComponent) for entry in entries)


@pytest.mark.parametrize("mode", ["RGB", "RGBA"])
def test_image_quality_resizes_cached_context_without_changing_source(mode):
    output = BytesIO()
    Image.new(mode, (1600, 800), (255, 0, 0, 128) if mode == "RGBA" else "red").save(output, format="PNG")
    data = output.getvalue()
    component = ImageComponent(binary_hash="quality-test", binary_data=data, content="image description")
    entry = context.ContentContextMessage(
        raw_message=MessageSequence([component]), visible_text="image", timestamp=datetime(2026, 1, 1),
    )
    for max_side in (512, 1024, 512):
        item = context.build_context_items_from_history_entry(entry, max_image_side=max_side)[0]
        part = next(part for part in _parts(item) if isinstance(part, ContextImagePart))
        with Image.open(BytesIO(base64.b64decode(part.image_base64))) as image:
            assert image.size == (max_side, max_side // 2)
            assert image.mode == mode
            if mode == "RGBA":
                assert _pixel_alpha(image) == 128
    assert component.binary_data == data
    text_item = context.build_context_items_from_history_entry(entry, enable_visual_message=False, max_image_side=512)[0]
    assert not any(isinstance(part, ContextImagePart) for part in _parts(text_item))
    assert context.get_item_text(text_item) == "image description"


def test_image_quality_keeps_small_supported_images_unchanged():
    data = image_bytes()
    image_format, encoded = context._encode_image_for_context(data, "png", 512)
    assert image_format == "png"
    assert base64.b64decode(encoded) == data


@pytest.mark.parametrize("limit", [0, 3])
def test_deferred_image_variants_keep_source_and_skip_discarded_work(limit):
    from src.chat.replyer.reply_prompt import _resize_reply_image

    data = image_bytes()
    with (
        patch.object(context, "_encode_image_for_context", wraps=context._encode_image_for_context) as encode,
        patch("src.chat.replyer.reply_prompt._resize_reply_image", wraps=_resize_reply_image) as resize,
    ):
        @defer_context_image_encoding(_keep_items)
        def build() -> List[ContextItem]:
            builder = ContextItemBuilder()
            append_context_image(builder, lambda: encode(data, "png"))
            original = _image_part(_parts(builder.build())[0])
            for max_side in (4, 2):
                part = transform_context_image(original, partial(resize, max_side=max_side))
                builder.add_image_content(part.image_format, part.image_base64)
            return limit_latest_images_in_messages(_context_items(builder.build()), max_image_num=limit)

        result = build()
    assert encode.call_count == limit
    assert resize.call_count == (2 if limit else 0)
    parts = [part for item in result for part in _parts(item) if isinstance(part, ContextImagePart)]
    sizes = []
    for part in parts:
        with Image.open(BytesIO(base64.b64decode(part.image_base64, validate=True))) as image:
            sizes.append(image.size)
    assert sizes == ([(8, 8), (4, 4), (2, 2)] if limit else [])


def _images_table() -> Table:
    table = class_mapper(Images).local_table
    if not isinstance(table, Table):
        raise TypeError("Images 没有映射到 SQL 表")
    return table


def _make_memory_images_session(records: List[Images]) -> Callable[..., Any]:
    engine = create_engine("sqlite:///:memory:")
    SQLModel.metadata.create_all(engine, tables=[_images_table()])
    with Session(engine) as seed_session:
        for record in records:
            seed_session.add(record)
        seed_session.commit()

    @contextmanager
    def _session(*_args: Any, **_kwargs: Any) -> Iterator[Session]:
        with Session(engine) as session:
            yield session

    return _session


def test_planner_degrades_missing_and_corrupt_stored_visuals(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from src.common.utils import image_path as image_path_module
    from src.config.config import global_config
    from src.maisaka.chat_loop_service import MaisakaChatLoopService

    monkeypatch.setattr(global_config.visual, "max_image_num", 10)
    monkeypatch.setattr(image_path_module, "PROJECT_ROOT", tmp_path.resolve())
    deferred_images.visual_byte_cache._items.clear()
    deferred_images.visual_byte_cache._total_bytes = 0

    corrupt_file = tmp_path / "data" / "emoji" / "corrupt.gif"
    corrupt_file.parent.mkdir(parents=True, exist_ok=True)
    corrupt_file.write_bytes(b"not-a-valid-image")

    records = [
        Images(
            image_hash="no-file-image",
            description="[图片：一只橘猫]",
            image_type=ImageType.IMAGE,
            full_path="data/images/cleaned.png",
            no_file_flag=True,
        ),
        Images(
            image_hash="deleted-disk-emoji",
            description="震惊",
            image_type=ImageType.EMOJI,
            full_path="data/emoji/missing.png",
            no_file_flag=False,
        ),
        Images(
            image_hash="corrupt-disk-emoji",
            description="",
            image_type=ImageType.EMOJI,
            full_path="data/emoji/corrupt.gif",
            no_file_flag=False,
        ),
        Images(
            image_hash="outside-path-image",
            description="",
            image_type=ImageType.IMAGE,
            full_path="/outside/root/moved.png",
            no_file_flag=False,
        ),
    ]
    valid_bytes = image_bytes()
    entries = cast(
        List[LLMContextMessage],
        [
            context.ContentContextMessage(
                raw_message=MessageSequence([EmojiComponent(binary_hash="missing-db-emoji", content="", binary_data=b"")]),
                visible_text="m1",
                timestamp=datetime(2026, 12, 8, 8, 0, 0),
            ),
            context.ContentContextMessage(
                raw_message=MessageSequence([
                    ImageComponent(binary_hash="no-file-image", content="[图片：一只橘猫]", binary_data=b"")
                ]),
                visible_text="m2",
                timestamp=datetime(2026, 12, 8, 8, 0, 1),
            ),
            context.ContentContextMessage(
                raw_message=MessageSequence([
                    EmojiComponent(binary_hash="deleted-disk-emoji", content="[表情包: 震惊]", binary_data=b"")
                ]),
                visible_text="m3",
                timestamp=datetime(2026, 12, 8, 8, 0, 2),
            ),
            context.ContentContextMessage(
                raw_message=MessageSequence([
                    EmojiComponent(binary_hash="corrupt-disk-emoji", content="", binary_data=b"")
                ]),
                visible_text="m4",
                timestamp=datetime(2026, 12, 8, 8, 0, 3),
            ),
            context.ContentContextMessage(
                raw_message=MessageSequence([
                    ImageComponent(binary_hash="outside-path-image", content="", binary_data=b"")
                ]),
                visible_text="m5",
                timestamp=datetime(2026, 12, 8, 8, 0, 4),
            ),
            context.ContentContextMessage(
                raw_message=MessageSequence([ImageComponent(binary_hash="valid-in-mem", content="", binary_data=valid_bytes)]),
                visible_text="m6",
                timestamp=datetime(2026, 12, 8, 8, 0, 5),
            ),
        ],
    )

    service = MaisakaChatLoopService(chat_system_prompt="system")
    with patch("src.common.database.database.get_db_session", _make_memory_images_session(records)):
        built_items, history_count = service._build_request_messages(entries, enable_visual_message=True)

    assert history_count == len(entries)
    history_items = built_items[1 : history_count + 1]
    assert _parts(history_items[0]) == (ContextTextPart("[表情包]"),)
    assert _parts(history_items[1]) == (ContextTextPart("[图片：一只橘猫]"),)
    assert _parts(history_items[2]) == (ContextTextPart("[表情包: 震惊]"),)
    assert _parts(history_items[3]) == (ContextTextPart("[表情包]"),)
    assert _parts(history_items[4]) == (ContextTextPart("[图片]"),)
    assert any(isinstance(part, ContextImagePart) for part in _parts(history_items[5]))


def test_replyer_degrades_missing_visual_through_transform_context_image(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.chat.replyer.maisaka_generator_base import BaseMaisakaReplyGenerator
    from src.config.config import global_config

    monkeypatch.setattr(global_config.visual, "max_image_num", 5)
    monkeypatch.setattr(global_config.visual, "image_quality", "normal")
    deferred_images.visual_byte_cache._items.clear()
    deferred_images.visual_byte_cache._total_bytes = 0

    service = object.__new__(BaseMaisakaReplyGenerator)
    service.chat_stream = cast(Optional[BotChatSession], SimpleNamespace(session_id="test", is_group_session=True))
    monkeypatch.setattr(service, "_is_replyer_filtered_history_message", lambda message: False)
    monkeypatch.setattr(service, "_select_reply_prompt_name", lambda **kwargs: "test")
    monkeypatch.setattr(service, "_build_personality_prompt", lambda: "persona")
    monkeypatch.setattr(service, "_build_reply_template_context", lambda **kwargs: {})
    monkeypatch.setattr(
        service,
        "_load_prompt",
        lambda name, **kwargs: kwargs["identity"] if "identity" in kwargs else kwargs["dialogue_prompt"] + "\nreply",
        raising=False,
    )
    monkeypatch.setattr(service, "_render_reply_history_line", lambda message, history_by_id: message.visible_text)

    valid_bytes = image_bytes()
    entries = cast(
        List[LLMContextMessage],
        [
            context.ContentContextMessage(
                raw_message=MessageSequence([
                    TextComponent("look"),
                    EmojiComponent(binary_hash="replyer-missing-emoji", content="[表情包: 大笑]", binary_data=b""),
                    ImageComponent(binary_hash="replyer-valid-image", content="", binary_data=valid_bytes),
                ]),
                visible_text="message",
                timestamp=datetime(2026, 12, 8, 8, 10, 0),
            )
        ],
    )

    with patch("src.common.database.database.get_db_session", _make_memory_images_session([])):
        built_items = service._build_request_messages(
            entries,
            reply_message=None,
            reply_reason="reason",
            enable_visual_message=True,
            prompt_profile="mai_replier",
        )

    user_parts = _parts(built_items[1])
    image_parts = [part for part in user_parts if isinstance(part, ContextImagePart)]
    text_parts = [part.text for part in user_parts if isinstance(part, ContextTextPart)]
    assert len(image_parts) == 1
    assert any("[表情包: 大笑]" in text for text in text_parts)


def test_immediate_mode_and_focus_checkpoint_degrade_missing_or_corrupt_visuals() -> None:
    from src.maisaka.focus.context import serialize_message

    deferred_images.visual_byte_cache._items.clear()
    deferred_images.visual_byte_cache._total_bytes = 0

    missing_emoji_msg = context.ContentContextMessage(
        raw_message=MessageSequence([EmojiComponent(binary_hash="focus-missing-emoji", content="", binary_data=b"")]),
        visible_text="[表情包]",
        timestamp=datetime(2026, 12, 8, 8, 20, 0),
    )
    corrupt_in_mem_emoji = context.ContentContextMessage(
        raw_message=MessageSequence([
            EmojiComponent(binary_hash="corrupt-in-mem", content="[表情包: 坏图]", binary_data=b"broken-bytes")
        ]),
        visible_text="[表情包: 坏图]",
        timestamp=datetime(2026, 12, 8, 8, 20, 1),
    )

    with patch("src.common.database.database.get_db_session", _make_memory_images_session([])):
        items = context.build_context_items_from_history_entry(missing_emoji_msg, limit_emoji_size=True)
        record = serialize_message(missing_emoji_msg)
        corrupt_items = context.build_context_items_from_history_entry(corrupt_in_mem_emoji, limit_emoji_size=True)

    assert _parts(items[0]) == (ContextTextPart("[表情包]"),)
    assert record["kind"] == "internal"
    assert _parts(corrupt_items[0]) == (ContextTextPart("[表情包: 坏图]"),)


def test_deferred_fallback_never_produces_empty_item_and_deduplicates_warnings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deferred_images._warned_failures.clear()
    warnings: List[str] = []
    debugs: List[str] = []
    monkeypatch.setattr(deferred_images.logger, "warning", lambda msg: warnings.append(str(msg)))
    monkeypatch.setattr(deferred_images.logger, "debug", lambda msg: debugs.append(str(msg)))

    @defer_context_image_encoding(_keep_items)
    def build_missing_only() -> List[ContextItem]:
        builder = ContextItemBuilder()
        append_context_image(builder, lambda: (_ for _ in ()).throw(ValueError("missing hash: test-dedup")))
        return _context_items(builder.build())

    first = build_missing_only()
    second = build_missing_only()

    assert _parts(first[0]) == (ContextTextPart("[图片]"),)
    assert _parts(second[0]) == (ContextTextPart("[图片]"),)
    assert len(warnings) == 1
    assert len(debugs) == 1


def test_unexpected_runtime_error_is_not_swallowed() -> None:
    @defer_context_image_encoding(_keep_items)
    def build_bug() -> List[ContextItem]:
        builder = ContextItemBuilder()
        append_context_image(
            builder,
            lambda: (_ for _ in ()).throw(RuntimeError("unexpected bug")),
            fallback_text="[图片]",
        )
        return _context_items(builder.build())

    with pytest.raises(RuntimeError, match="unexpected bug"):
        build_bug()
