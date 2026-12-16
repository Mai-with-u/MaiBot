"""麦麦小工具：断句后注入错字，以及按关键词追加反应提示。纠正消息仍由主程序编排。"""

from contextlib import suppress
from functools import lru_cache
from typing import TYPE_CHECKING, Any, ClassVar, Dict, List, Optional, TypedDict, cast

from maibot_sdk import HookHandler, MaiBotPlugin, PluginConfigBase

import asyncio
import logging
import random

from .keyword_reaction import build_reaction_prompt
from .settings import ChineseTypoPluginConfig, TypoSettings

if TYPE_CHECKING:
    from .typo_generator import ChineseTypoGenerator

logger = logging.getLogger("typo_gen")


@lru_cache(maxsize=8)
def _get_rule_generator(
    error_rate: float,
    min_freq: int,
    tone_error_rate: float,
    word_replace_rate: float,
) -> "ChineseTypoGenerator":
    from .typo_generator import ChineseTypoGenerator

    return ChineseTypoGenerator(
        error_rate=error_rate,
        min_freq=min_freq,
        tone_error_rate=tone_error_rate,
        word_replace_rate=word_replace_rate,
    )


def _clear_rule_caches(*, homophone_only: bool = False) -> None:
    from .typo_generator import ChineseTypoGenerator

    _get_rule_generator.cache_clear()
    ChineseTypoGenerator.clear_caches(homophone_only=homophone_only)


class ReplySegment(TypedDict):
    text: str
    separator: str
    quote_previous: bool
    is_correction: bool


def apply_typos(segments: List[ReplySegment], config: TypoSettings) -> List[ReplySegment]:
    rule_generator = None
    dictionary_edit = None
    if config.mode == "dictionary":
        from .dictionary_typo import create_dictionary_typo

        dictionary_edit = create_dictionary_typo(
            [(segment["text"], segment["separator"]) for segment in segments],
            config.dictionary_probability,
        )
    else:
        rule_generator = _get_rule_generator(
            config.error_rate,
            config.min_freq,
            config.tone_error_rate,
            config.word_replace_rate,
        )
    output: List[ReplySegment] = []
    for index, segment in enumerate(segments):
        original = segment["text"]
        text, correction = original, None
        if rule_generator is not None:
            text, correction = rule_generator.create_typo_sentence(original)
            if correction and random.random() >= 0.5:
                text, correction = original, None
        elif dictionary_edit is not None and dictionary_edit[0] == index:
            _, text, original_word = dictionary_edit
            if random.random() < 1 / 3:
                correction = original_word
        output.append({**segment, "text": text})
        if correction:
            output.append({
                "text": correction,
                "separator": "",
                "quote_previous": config.enable_correction_quote
                and random.random() < config.correction_quote_probability,
                "is_correction": True,
            })
    return output


class ChineseTypoPlugin(MaiBotPlugin):
    config_model: ClassVar[type[PluginConfigBase] | None] = ChineseTypoPluginConfig

    def __init__(self) -> None:
        super().__init__()
        self._active = False
        self._warmup_task: Optional[asyncio.Task[None]] = None

    async def on_load(self) -> None:
        self._active = True
        self._schedule_warmup()

    async def on_unload(self) -> None:
        self._active = False
        _clear_rule_caches()
        await self._cancel_warmup()
        _clear_rule_caches()

    async def on_config_update(self, scope: str, config_data: Dict[str, object], version: str) -> None:
        del version
        if scope != "self":
            return
        self.set_plugin_config(config_data)
        await self._cancel_warmup()
        config = cast(ChineseTypoPluginConfig, self.config)
        if not config.plugin.enabled or not config.typo.enabled or config.typo.mode != "rule":
            _clear_rule_caches()
            return
        _get_rule_generator.cache_clear()
        if config.typo.word_replace_rate <= 0:
            from .typo_generator import ChineseTypoGenerator

            ChineseTypoGenerator.clear_caches(homophone_only=True)
        if self._active:
            self._schedule_warmup()

    def _schedule_warmup(self) -> None:
        config = cast(ChineseTypoPluginConfig, self.config)
        if not self._active or not config.plugin.enabled or not config.typo.enabled or config.typo.mode != "rule":
            return
        if self._warmup_task is not None and not self._warmup_task.done():
            self._warmup_task.cancel()
        self._warmup_task = asyncio.create_task(
            self._warmup_rule_generator(
                config.typo.error_rate,
                config.typo.min_freq,
                config.typo.tone_error_rate,
                config.typo.word_replace_rate,
            ),
            name="chinese-typo-warmup",
        )

    async def _cancel_warmup(self) -> None:
        task = self._warmup_task
        self._warmup_task = None
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def _warmup_rule_generator(
        self,
        error_rate: float,
        min_freq: int,
        tone_error_rate: float,
        word_replace_rate: float,
    ) -> None:
        from .typo_generator import ChineseTypoGenerator

        try:
            await asyncio.to_thread(ChineseTypoGenerator.warm_up, build_homophones=word_replace_rate > 0)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("中文错别字规则生成器后台预热失败")
            return
        if not self._active:
            return
        _get_rule_generator(error_rate, min_freq, tone_error_rate, word_replace_rate)

    @HookHandler("maisaka.reply.after_split", name="inject_chinese_typos")
    async def inject_chinese_typos(
        self, segments: List[ReplySegment], enable_chinese_typo: bool, **kwargs: Any
    ) -> Dict[str, Any]:
        config = cast(ChineseTypoPluginConfig, self.config)
        if not config.plugin.enabled or not config.typo.enabled or not enable_chinese_typo:
            return {"action": "continue"}
        edited = await asyncio.to_thread(apply_typos, segments, config.typo)
        return {
            "action": "continue",
            "modified_kwargs": {**kwargs, "segments": edited, "enable_chinese_typo": enable_chinese_typo},
        }

    @HookHandler(
        "maisaka.replyer.before_request",
        name="inject_keyword_reactions",
        description="最新消息命中关键词或正则规则时，把预设反应提示追加到回复要求",
        timeout_ms=3000,
    )
    async def inject_keyword_reactions(
        self, match_text: str = "", extra_prompt: str = "", **kwargs: Any
    ) -> Dict[str, Any]:
        config = cast(ChineseTypoPluginConfig, self.config)
        settings = config.keyword_reaction
        if not config.plugin.enabled or not settings.enabled or not match_text.strip():
            return {"action": "continue"}
        prompt = build_reaction_prompt(match_text, settings.rules)
        if not prompt:
            return {"action": "continue"}
        merged = f"{extra_prompt}\n{prompt}" if extra_prompt.strip() else prompt
        return {
            "action": "continue",
            "modified_kwargs": {**kwargs, "match_text": match_text, "extra_prompt": merged},
        }


def create_plugin() -> ChineseTypoPlugin:
    return ChineseTypoPlugin()
