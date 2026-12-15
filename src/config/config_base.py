from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar, Dict, List, Literal, Mapping, Set, Tuple, Union, cast, get_args, get_origin

from pydantic import BaseModel, ConfigDict, Field

import ast
import inspect
import types

from src.common.logger import get_logger

__all__ = ["ConfigBase", "Field", "AttributeData"]

logger = get_logger("ConfigBase")

# 只按源文件和类保留提取后的字段说明与额外方法名，源码和 AST 用完即丢。
_FILE_CLASS_DOCS_CACHE: Dict[str, Dict[str, Tuple[Dict[str, str], Tuple[str, ...]]]] = {}
_FIELD_DOCS_CACHE: Dict[Tuple[type, bool], Dict[str, str]] = {}


def _extract_class_node_docs(class_node: ast.ClassDef) -> Tuple[Dict[str, str], Tuple[str, ...]]:
    """从单个类的 AST 节点中提取字段文档字符串与非 model_post_init 方法名。"""
    doc_dict: Dict[str, str] = {}
    extra_methods: List[str] = []
    class_body = class_node.body
    for i, body_item in enumerate(class_body):
        if isinstance(body_item, ast.FunctionDef) and body_item.name != "model_post_init":
            extra_methods.append(body_item.name)

        if (
            i + 1 < len(class_body)
            and isinstance(body_item, ast.AnnAssign)
            and isinstance(body_item.target, ast.Name)
        ):
            expr_item = class_body[i + 1]
            if (
                isinstance(expr_item, ast.Expr)
                and isinstance(expr_item.value, ast.Constant)
                and isinstance(expr_item.value.value, str)
            ):
                doc_string = expr_item.value.value.strip()
                processed_doc_lines = [line.strip() for line in doc_string.splitlines()]
                while processed_doc_lines and not processed_doc_lines[0]:
                    processed_doc_lines.pop(0)
                while processed_doc_lines and not processed_doc_lines[-1]:
                    processed_doc_lines.pop()
                doc_dict[body_item.target.id] = "\n".join(processed_doc_lines)

    return doc_dict, tuple(extra_methods)


def _collect_file_class_docs(
    node: ast.AST,
    prefix: Tuple[str, ...],
    collected: Dict[str, Tuple[Dict[str, str], Tuple[str, ...]]],
) -> None:
    """单次遍历源文件 AST，按限定名收集所有类的字段说明后丢弃 AST。"""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.ClassDef):
            qualname = ".".join((*prefix, child.name))
            collected[qualname] = _extract_class_node_docs(child)
            _collect_file_class_docs(child, (*prefix, child.name), collected)
        elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _collect_file_class_docs(child, (*prefix, child.name, "<locals>"), collected)
        else:
            _collect_file_class_docs(child, prefix, collected)


@dataclass
class AttributeData:
    missing_attributes: List[str] = field(default_factory=list)
    """缺失的属性列表"""
    redundant_attributes: List[str] = field(default_factory=list)
    """多余的属性列表"""


class AttrDocBase:
    """解析字段说明的基类"""

    field_docs: ClassVar[Dict[str, str]] = {}

    @classmethod
    def get_class_field_docs(cls) -> Dict[str, str]:
        return dict(cls._cached_field_docs(cls, False))

    @classmethod
    def _cached_field_docs(cls, owner: type, allow_extra_methods: bool) -> Dict[str, str]:
        cache_key = (owner, allow_extra_methods)
        cached = _FIELD_DOCS_CACHE.get(cache_key)
        if cached is not None:
            return cached

        docs: Dict[str, str] = {}
        for base in reversed(owner.__mro__):
            if base in (owner, AttrDocBase, ConfigBase, BaseModel, object):
                continue
            if issubclass(base, AttrDocBase):
                docs.update(base.field_docs)

        try:
            source_file = inspect.getfile(owner)
        except (OSError, TypeError):
            source_file = ""

        if source_file:
            file_docs = AttrDocBase._get_file_class_docs(source_file)
            entry = file_docs.get(owner.__qualname__)
            if entry is not None:
                own_docs, extra_methods = entry
                if not allow_extra_methods and extra_methods:
                    raise AttributeError(
                        f"Methods are not allowed in AttrDocBase subclasses except model_post_init, found {extra_methods[0]}"
                    ) from None
                docs.update(own_docs)

        _FIELD_DOCS_CACHE[cache_key] = docs
        return docs

    @classmethod
    def _get_file_class_docs(cls, source_file: str) -> Dict[str, Tuple[Dict[str, str], Tuple[str, ...]]]:
        """按源文件单次解析 AST 提取全部类文档，解析完成后立即释放源码与 AST 树。"""
        cached = _FILE_CLASS_DOCS_CACHE.get(source_file)
        if cached is not None:
            return cached
        source_text = Path(source_file).read_text(encoding="utf-8")
        tree = cls._parse_class_source(source_text)
        collected: Dict[str, Tuple[Dict[str, str], Tuple[str, ...]]] = {}
        _collect_file_class_docs(tree, (), collected)
        _FILE_CLASS_DOCS_CACHE[source_file] = collected
        return collected

    @staticmethod
    def _parse_class_source(class_source: str) -> ast.Module:
        return ast.parse(class_source)


class ConfigBase(BaseModel, AttrDocBase):
    model_config = ConfigDict(validate_assignment=True, extra="forbid")
    _validate_any: ClassVar[bool] = True  # 是否验证 Any 类型的使用，默认为 True
    suppress_any_warning: ClassVar[bool] = False  # 是否抑制 Any 类型使用的警告，仅在 _validate_any 为 False 时生效

    # UI 分组元数据：子类可覆盖以声明所属 Tab 分组
    __ui_parent__: ClassVar[str] = ""  # 父配置类在 Config 中的字段名，空表示独立 Tab
    __ui_label__: ClassVar[str] = ""  # Tab 显示名称（仅做 Tab 主人时使用），空则使用 classDoc
    __ui_section_label__: ClassVar[str] = ""  # 表单分区标题，空则使用 Tab 显示名称
    __ui_advanced__: ClassVar[bool] = False  # 是否默认收起到 WebUI 配置页的“更多”Tab 中
    __ui_order__: ClassVar[int] = 0  # WebUI 配置页 Tab 排序，数值越小越靠前
    __ui_use_subtabs__: ClassVar[bool] = False  # 是否在该配置 Tab 下启用子 Tab
    __ui_sub_label__: ClassVar[str] = ""  # 作为子 Tab 时显示的名称，空则使用 uiLabel
    __ui_root_sub_label__: ClassVar[str] = ""  # 当前配置根字段子 Tab 名称

    @classmethod
    def __pydantic_init_subclass__(cls, **kwargs: Any) -> None:
        super().__pydantic_init_subclass__(**kwargs)
        cls._validate_field_annotations()
        # 为每个子类分配独立 dict，避免共享基类可变字典导致互相覆盖
        cls.field_docs = dict(cls._cached_field_docs(cls, False))

    @classmethod
    def from_dict(cls, attribute_data: AttributeData, data: Mapping[str, Any]):
        """从字典创建配置对象，并收集缺失和多余的属性信息，不修改入参字典"""
        class_fields = set(cls.model_fields.keys())
        for class_field in class_fields:
            if class_field not in data:
                attribute_data.missing_attributes.append(class_field)

        parsed_data: Dict[str, Any] = {}
        for data_field, value in data.items():
            if data_field not in class_fields:
                attribute_data.redundant_attributes.append(data_field)
                continue
            field_type = cls.model_fields[data_field].annotation
            origin = get_origin(field_type)
            if inspect.isclass(field_type) and issubclass(field_type, ConfigBase):
                parsed_data[data_field] = field_type.from_dict(attribute_data, value)
            elif origin in {list, List}:
                elem_type = get_args(field_type)[0]
                if inspect.isclass(elem_type) and issubclass(elem_type, ConfigBase):
                    parsed_data[data_field] = [elem_type.from_dict(attribute_data, item) for item in value]
                else:
                    parsed_data[data_field] = value
            # 没有set，因为ConfigBase is not Hashable
            elif origin in {dict, Dict}:
                val_type = get_args(field_type)[1]
                if inspect.isclass(val_type) and issubclass(val_type, ConfigBase):
                    parsed_data[data_field] = {
                        key: val_type.from_dict(attribute_data, item) for key, item in value.items()
                    }
                else:
                    parsed_data[data_field] = value
            else:
                parsed_data[data_field] = value
        return cls(**parsed_data)

    @classmethod
    def _discourage_any_usage(cls, field_name: str) -> None:
        """警告使用 Any 类型的字段（可被suppress）"""
        if cls._validate_any:
            raise TypeError(f"字段'{field_name}'中不允许使用 Any 类型注解")
        if not cls.suppress_any_warning:
            logger.warning(f"字段'{field_name}'中使用了 Any 类型注解，建议使用更具体的类型注解以提高类型安全性")

    @staticmethod
    def _get_real_type(annotation: type[Any] | Any | None):
        """获取真实类型，处理 dict 等没有参数的情况"""
        origin_type = get_origin(annotation)
        args_type = get_args(annotation)
        if origin_type is None:
            origin_type = annotation
            args_type = ()
        return origin_type, args_type

    @classmethod
    def _validate_union_type(cls, annotation: type[Any] | Any | None, field_name: str):
        """
        验证 Union 类型的使用（可被suppress）
        明确禁止 Union / PEP 604 的 | 表示法
        允许 Optional[T]（即 Union[T, None]）"""
        origin, args = cls._get_real_type(annotation)
        other = annotation
        if origin in (Union, types.UnionType):
            if len(args) != 2 or all(a is not type(None) for a in args):
                raise TypeError(f"类'{cls.__name__}'字段'{field_name}'中不允许使用 Union 类型注解")

            # 将注解替换为 Optional 的内部类型，继续后续校验（允许原子或容器类型）
            other = args[0] if args[1] is type(None) else args[1]
            origin, args = cls._get_real_type(other)
        if origin in (Union, types.UnionType):
            raise TypeError(f"类'{cls.__name__}'字段'{field_name}'中不允许嵌套使用 Union/Optional 类型注解")
        return origin, args, other

    @classmethod
    def _validate_list_set_type(cls, annotation: Any | None, field_name: str) -> None:
        """验证 list/set 类型的使用"""
        origin, args = cls._get_real_type(annotation)

        if origin in (list, set, List, Set):
            if len(args) != 1:
                raise TypeError(
                    f"类'{cls.__name__}'字段'{field_name}'中必须指定且仅指定一个类型参数，使用了: {annotation}"
                )
            elem = args[0]
            if elem is Any:
                cls._discourage_any_usage(field_name)
            elif get_origin(elem) is not None:
                raise TypeError(
                    f"类'{cls.__name__}'字段'{field_name}'中不允许嵌套泛型类型: {annotation}，请使用自定义类代替。"
                )
            elif inspect.isclass(elem) and issubclass(elem, ConfigBase) and origin in (set, Set):
                raise TypeError(
                    f"类'{cls.__name__}'字段'{field_name}'中不允许使用 ConfigBase 子类作为 set 元素类型: {annotation}。ConfigBase is not Hashable。"
                )

    @classmethod
    def _validate_dict_type(cls, annotation: Any | None, field_name: str) -> None:
        """验证 dict 类型的使用"""
        _, args = cls._get_real_type(annotation)
        if len(args) != 2:
            raise TypeError(f"类'{cls.__name__}'字段'{field_name}'中必须指定键和值的类型参数: {annotation}")
        _, val_t = args
        if val_t is Any:
            cls._discourage_any_usage(field_name)
        if get_origin(val_t):
            origin_type, _, anno = cls._validate_union_type(val_t, field_name)
            if origin_type in (list, set, List, Set):
                cls._validate_list_set_type(anno, field_name)
            elif origin_type is Any:
                cls._discourage_any_usage(field_name)
            elif origin_type in (int, float, str, bool, complex, bytes):
                return
            else:
                raise TypeError(
                    f"类'{cls.__name__}'字段'{field_name}'中不允许嵌套泛型类型: {annotation}，请使用自定义类代替。"
                )

    @classmethod
    def _validate_field_annotations(cls) -> None:
        """在子类定义阶段验证字段的类型注解

        规则：
        - 允许原子注解（非泛型，且不为 Any）
        - 允许 list[T], set[T]，其中 T 为原子注解
        - 允许 dict[K, V]，其中 K、V 为原子注解
        - 禁止使用 Union（不包含 Optional）和 tuple（及 Tuple）
        - 禁止嵌套泛型（例如 list[list[int]]）和使用 Any
        """
        for field_name, field_info in cls.model_fields.items():
            annotation = field_info.annotation
            # 处理 Union (含Optional) 类型
            origin_type, _, annotation = cls._validate_union_type(annotation, field_name)
            # 禁止 tuple / Tuple
            if origin_type in (tuple, Tuple):
                raise TypeError(f"类'{cls.__name__}'字段'{field_name}'中不允许使用 Tuple 类型注解")
            # 处理 Any 类型
            if origin_type is Any:
                cls._discourage_any_usage(field_name)

            # 非泛型注解视为原子类型，允许
            if origin_type in (int, float, str, bool, complex, bytes, Any):
                continue
            # 允许嵌套的ConfigBase自定义类
            if isinstance(origin_type, type) and issubclass(cast(type, origin_type), ConfigBase):
                continue
            # 只允许 list, set, dict 三类泛型
            if origin_type not in (list, set, dict, List, Set, Dict, Literal):
                raise TypeError(
                    f"仅允许使用list, set, dict三种泛型类型注解，类'{cls.__name__}'字段'{field_name}'中使用了: {annotation}"
                )
            # list/set: 必须指定且仅指定一个类型参数，且参数为原子类型
            if origin_type in (list, set, List, Set):
                cls._validate_list_set_type(annotation, field_name)
            # dict: 必须指定两个类型参数，且 key/value 为原子类型或者set/list类型
            if origin_type in (dict, Dict):
                cls._validate_dict_type(annotation, field_name)

    def model_post_init(self, context: Any = None) -> None:
        super().model_post_init(context)
