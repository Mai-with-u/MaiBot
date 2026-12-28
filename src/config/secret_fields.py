"""识别配置中的敏感字段，防止令牌随配置读取或广播交给插件。

字段在 ``json_schema_extra`` 中以 ``"x-secret": True`` 声明为敏感；字典字段只有部分键敏感时，
以 ``"x-secret-keys": [键名]`` 列出，其余键照常提供。判断只看配置类的定义，不看实际值，
因此令牌留空时结果也一样，插件不会在用户填入令牌后才突然报错。
"""

from typing import Any, Dict, Mapping, Set, get_args

from pydantic import BaseModel
from pydantic.fields import FieldInfo

SECRET_FIELD_MARK = "x-secret"
SECRET_KEYS_MARK = "x-secret-keys"
# 已有插件靠读取 MCP 服务的地址和凭据自行连接，主程序还没有提供代为调用 MCP 工具的能力，直接拒绝会让它们失效
_DEPRECATED_PLUGIN_READ_SECTIONS = frozenset({"mcp"})


class SecretConfigError(PermissionError):
    """读取的配置项是敏感字段，或包含敏感字段。"""


def is_secret_field(field_info: FieldInfo) -> bool:
    """判断配置字段是否声明为敏感。"""
    extra = field_info.json_schema_extra
    return isinstance(extra, dict) and extra.get(SECRET_FIELD_MARK) is True


def _secret_keys(field_info: FieldInfo) -> Set[str]:
    """读取字典字段中声明为敏感的键名。"""
    extra = field_info.json_schema_extra
    keys = extra.get(SECRET_KEYS_MARK) if isinstance(extra, dict) else None
    return {str(key) for key in keys} if isinstance(keys, list) else set()


def contains_secret_field(annotation: Any) -> bool:
    """判断一个类型（含列表、字典、可选类型的元素）里是否有敏感字段。"""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return any(
            is_secret_field(field_info)
            or bool(_secret_keys(field_info))
            or contains_secret_field(field_info.annotation)
            for field_info in annotation.model_fields.values()
        )
    return any(contains_secret_field(item) for item in get_args(annotation))


def is_deprecated_plugin_read(key: str) -> bool:
    """判断读取路径是否属于仍向插件开放、以后会关闭的敏感配置。"""
    return key.split(".", 1)[0] in _DEPRECATED_PLUGIN_READ_SECTIONS


def read_public_config_value(config: BaseModel, key: str, default: Any = None) -> Any:
    """按点号路径读取配置，只能走到配置类声明的字段和字典的键。

    Args:
        config: 配置对象。
        key: 以点号分隔的路径。
        default: 路径不存在时返回的默认值。

    Returns:
        Any: 命中的值；路径不存在时返回默认值。

    Raises:
        SecretConfigError: 命中敏感字段，或命中的上级配置包含敏感字段；暂时开放的配置节除外。
    """
    allow_secret = is_deprecated_plugin_read(key)
    current: Any = config
    annotation: Any = type(config)
    for part in key.split("."):
        if isinstance(current, BaseModel):
            field_info = type(current).model_fields.get(part)
            if field_info is None:
                return default
            if (is_secret_field(field_info) or _secret_keys(field_info)) and not allow_secret:
                raise SecretConfigError(f"配置项 {key} 是敏感字段，不向插件提供")
            current = getattr(current, part)
            annotation = field_info.annotation
        elif isinstance(current, dict) and part in current:
            current = current[part]
        else:
            return default
    if contains_secret_field(annotation) and not allow_secret:
        raise SecretConfigError(f"配置项 {key} 包含敏感字段，请改为读取其中具体的非敏感字段")
    return current


def dump_public_config(config: BaseModel) -> Dict[str, Any]:
    """导出可交给插件的配置字典，其中不含任何敏感字段。"""
    return _drop_secret_fields(config, config.model_dump(mode="json"))


def _drop_secret_fields(source: Any, dumped: Any) -> Any:
    """对照原配置对象，从导出结果中逐层去掉敏感字段。"""
    if isinstance(source, BaseModel):
        public: Dict[str, Any] = {}
        for name, field_info in type(source).model_fields.items():
            if name not in dumped or is_secret_field(field_info):
                continue
            value = _drop_secret_fields(getattr(source, name), dumped[name])
            if secret_keys := _secret_keys(field_info):
                value = {key: item for key, item in value.items() if key not in secret_keys}
            public[name] = value
        return public
    if isinstance(source, Mapping):
        return {
            key: _drop_secret_fields(value, dumped_value)
            for (key, value), dumped_value in zip(source.items(), dumped.values(), strict=True)
        }
    if isinstance(source, (list, tuple)):
        return [_drop_secret_fields(value, item) for value, item in zip(source, dumped, strict=True)]
    return dumped
