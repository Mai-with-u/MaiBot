from collections.abc import Callable, Coroutine
from pathlib import Path
from string import Formatter
from threading import RLock
from typing import Any

import asyncio

from src.common.i18n import get_locale
from src.common.i18n.loaders import DEFAULT_LOCALE, normalize_locale
from src.common.logger import get_logger
from src.common.paths import get_instance_root, resource_path
from src.common.prompt_i18n import (
    get_custom_prompt_storage_name,
    get_prompt_cache_revision,
    list_prompt_templates,
    load_prompt_template,
)


logger = get_logger("Prompt")

_LEFT_BRACE = chr(0xFDE9)
_RIGHT_BRACE = chr(0xFDEA)

PROJECT_ROOT = get_instance_root()
PROMPTS_DIR = resource_path("prompts")
DATA_DIR = PROJECT_ROOT / "data"
CUSTOM_PROMPTS_DIR = DATA_DIR / "custom_prompts"
SUFFIX_PROMPT = ".prompt"


def _normalize_prompt_locale(locale: str | None = None) -> str:
    return normalize_locale(locale or get_locale())


def _get_prompt_locale_from_path(prompt_path: Path) -> str | None:
    try:
        relative_path = prompt_path.resolve().relative_to(PROMPTS_DIR.resolve())
    except ValueError:
        return None

    return relative_path.parts[0] if len(relative_path.parts) > 1 else None


def _iter_active_custom_prompt_dirs() -> list[Path]:
    prompt_dirs = [
        CUSTOM_PROMPTS_DIR / _normalize_prompt_locale(),
        CUSTOM_PROMPTS_DIR / DEFAULT_LOCALE,
        CUSTOM_PROMPTS_DIR,
    ]
    return list(dict.fromkeys(prompt_dirs))


class Prompt:
    def __init__(self, prompt_name: str, template: str) -> None:
        self.prompt_name = prompt_name
        self.template = template
        self.prompt_render_context: dict[str, Callable[[str], str | Coroutine[Any, Any, str]]] = {}
        self._is_cloned = False
        self.__post_init__()

    def add_context(self, name: str, func_or_str: Callable[[str], str | Coroutine[Any, Any, str]] | str) -> None:
        if name in self.prompt_render_context:
            raise KeyError(f"Context function name '{name}' 已存在于 Prompt '{self.prompt_name}' 中")
        if isinstance(func_or_str, str):

            def tmp_func(_: str) -> str:
                return func_or_str

            render_function = tmp_func
        else:
            render_function = func_or_str
        self.prompt_render_context[name] = render_function

    def clone(self) -> "Prompt":
        return Prompt(self.prompt_name, self.template)

    @property
    def is_cloned(self) -> bool:
        return self._is_cloned

    def mark_as_cloned(self) -> None:
        self._is_cloned = True

    def __post_init__(self) -> None:
        if not self.prompt_name:
            raise ValueError("prompt_name 不能为空")
        if not self.template:
            raise ValueError("template 不能为空")
        tmp = self.template.replace("{{", _LEFT_BRACE).replace("}}", _RIGHT_BRACE)
        if "{}" in tmp:
            raise ValueError(r"模板中不允许使用未命名的占位符 '{}'")


class PromptManager:
    def __init__(self) -> None:
        self.prompts: dict[str, Prompt] = {}
        """存储 Prompt 实例，禁止直接从外部访问，否则将引起不可知后果"""
        self._formatter = Formatter()
        """模板解析器"""
        self._loaded_from_files = False
        """是否已经从 prompt 文件加载过模板"""
        self._loaded_cache_revision = get_prompt_cache_revision()
        """上次加载时的 prompt 文件缓存版本"""
        self._reload_lock = RLock()

    def get_prompt(self, prompt_name: str) -> Prompt:
        """获取指定名称的 Prompt 实例克隆。"""
        self._reload_if_prompt_cache_changed(prompt_name)
        prompts = self.prompts
        if prompt_name not in prompts:
            raise KeyError(f"Prompt name '{prompt_name}' 不存在")
        prompt = prompts[prompt_name].clone()
        prompt.mark_as_cloned()
        return prompt

    async def get_prompt_async(self, prompt_name: str) -> Prompt:
        """异步获取指定名称的 Prompt 实例克隆，将可能触发的磁盘热重载卸载到工作线程。"""
        return await asyncio.to_thread(self.get_prompt, prompt_name)

    async def render_prompt(self, prompt: Prompt) -> str:
        """渲染通过 get_prompt 获取的 Prompt 实例。"""
        if not prompt.is_cloned:
            raise ValueError(
                "只能渲染通过 PromptManager.get_prompt 方法获取的 Prompt 实例，你可能对原始实例进行了修改和渲染操作"
            )
        return await self._render(prompt)

    async def _render(
        self,
        prompt: Prompt,
        recursive_level: int = 0,
        additional_construction_function_dict: dict[str, Callable[[str], str | Coroutine[Any, Any, str]]] | None = None,
    ) -> str:
        if additional_construction_function_dict is None:
            additional_construction_function_dict = {}
        prompt.template = prompt.template.replace("{{", _LEFT_BRACE).replace("}}", _RIGHT_BRACE)
        if recursive_level > 10:
            raise RecursionError("递归层级过深，可能存在循环引用")
        field_block = {field_name for _, field_name, _, _ in self._formatter.parse(prompt.template) if field_name}
        rendered_fields: dict[str, str] = {}
        for field_name in field_block:
            if field_name in self.prompts:
                nested_prompt = await self.get_prompt_async(field_name)
                merged_context = additional_construction_function_dict | prompt.prompt_render_context
                rendered_fields[field_name] = await self._render(
                    nested_prompt,
                    recursive_level + 1,
                    merged_context,
                )
            elif field_name in prompt.prompt_render_context:
                func = prompt.prompt_render_context[field_name]
                rendered_fields[field_name] = await self._get_function_result(func, prompt.prompt_name, field_name)
            elif field_name in additional_construction_function_dict:
                func = additional_construction_function_dict[field_name]
                rendered_fields[field_name] = await self._get_function_result(func, prompt.prompt_name, field_name)
            else:
                raise KeyError(f"Prompt '{prompt.prompt_name}' 中缺少必要的内容块或构建函数: '{field_name}'")
        rendered_template = prompt.template.format(**rendered_fields)
        return rendered_template.replace(_LEFT_BRACE, "{").replace(_RIGHT_BRACE, "}")

    def _load_prompt_template(self, prompt_name: str, source_path: Path) -> str:
        prompt_locale = _get_prompt_locale_from_path(source_path)
        resolved_template = load_prompt_template(
            prompt_name,
            locale=prompt_locale,
            prompts_root=PROMPTS_DIR,
            custom_prompts_root=CUSTOM_PROMPTS_DIR,
            include_legacy_custom=True,
        )
        return resolved_template.template

    def load_prompts(self) -> None:
        """只读加载全部 Prompt 模板，优先加载自定义目录下的覆盖文件。"""
        with self._reload_lock:
            # 读盘前捕获目标版本，避免读盘期间的新写入被旧快照标为最新版本而跳过重载。
            target_revision = get_prompt_cache_revision()
            loaded_prompts: dict[str, Prompt] = {}

            def add_loaded_prompt(prompt: Prompt) -> None:
                if prompt.prompt_name in loaded_prompts:
                    raise KeyError(f"Prompt name '{prompt.prompt_name}' 已存在")
                loaded_prompts[prompt.prompt_name] = prompt

            prompt_templates = list_prompt_templates(prompts_root=PROMPTS_DIR)
            for prompt_name, prompt_template in prompt_templates.items():
                try:
                    template = self._load_prompt_template(prompt_name, prompt_template.path)
                    add_loaded_prompt(Prompt(prompt_name=prompt_name, template=template))
                except Exception as exc:
                    logger.error(f"加载 Prompt 文件 '{prompt_template.path}' 时出错，错误信息: {exc}")
                    raise
            loaded_custom_prompts = set(prompt_templates) | {
                get_custom_prompt_storage_name(name) for name in prompt_templates
            }
            for prompt_dir in _iter_active_custom_prompt_dirs():
                if not prompt_dir.exists():
                    continue
                prompt_locale = prompt_dir.name if prompt_dir.parent == CUSTOM_PROMPTS_DIR else None
                for prompt_file in prompt_dir.glob(f"*{SUFFIX_PROMPT}"):
                    if prompt_file.stem in loaded_custom_prompts:
                        continue
                    try:
                        resolved_template = load_prompt_template(
                            prompt_file.stem,
                            locale=prompt_locale,
                            prompts_root=PROMPTS_DIR,
                            custom_prompts_root=CUSTOM_PROMPTS_DIR,
                            include_legacy_custom=True,
                        )
                        add_loaded_prompt(Prompt(prompt_name=prompt_file.stem, template=resolved_template.template))
                        loaded_custom_prompts.add(prompt_file.stem)
                    except Exception as exc:
                        logger.error(f"加载自定义 Prompt 文件 '{prompt_file}' 时出错，错误信息: {exc}")
                        raise
            self.prompts = loaded_prompts
            self._loaded_from_files = True
            self._loaded_cache_revision = target_revision

    def _reload_if_prompt_cache_changed(self, requested_prompt_name: str) -> None:
        if not self._loaded_from_files:
            return
        if self._loaded_cache_revision == get_prompt_cache_revision():
            return
        with self._reload_lock:
            if not self._loaded_from_files or self._loaded_cache_revision == get_prompt_cache_revision():
                return
            previous_templates = {prompt_name: prompt.template for prompt_name, prompt in self.prompts.items()}
            self.load_prompts()
            current_templates = {prompt_name: prompt.template for prompt_name, prompt in self.prompts.items()}
        changed_prompt_names = sorted(
            prompt_name
            for prompt_name in set(previous_templates) | set(current_templates)
            if previous_templates.get(prompt_name) != current_templates.get(prompt_name)
        )
        if changed_prompt_names:
            logger.info(
                "Prompt 文件缓存已更新，已重新加载 PromptManager 模板，"
                f"触发 Prompt: {requested_prompt_name}，变更 Prompt: {', '.join(changed_prompt_names)}"
            )
        else:
            logger.info(
                "Prompt 文件缓存已更新，已重新加载 PromptManager 模板，"
                f"触发 Prompt: {requested_prompt_name}，未发现模板内容变化"
            )

    @staticmethod
    async def _get_function_result(
        func: Callable[[str], str | Coroutine[Any, Any, str]],
        prompt_name: str,
        field_name: str,
    ) -> str:
        try:
            res = func(prompt_name)
            if isinstance(res, Coroutine):
                res = await res
            return res
        except Exception as exc:
            logger.error(f"调用 Prompt '{prompt_name}' 内部上下文构造函数 '{field_name}' 时出错，错误信息: {exc}")
            raise


prompt_manager = PromptManager()
