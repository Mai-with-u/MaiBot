from importlib import import_module

from src.config.config import config_manager

_CLIENT_MODULE_BY_TYPE: dict[str, str] = {
    "openai": ".openai_client",
    "openai_responses": ".openai_responses_client",
    "gemini": ".gemini_client",
    "anthropic": ".anthropic_client",
}

_LOADED_CLIENT_TYPES: set[str] = set()

_BUILTIN_CLIENT_REQUIRES_BASE_URL: dict[str, bool] = {"gemini": False}
_BUILTIN_CLIENT_SUPPORTS_REASONING_CONTINUATION: dict[str, bool] = {"openai_responses": True}


def builtin_client_requires_base_url(client_type: str) -> bool:
    return _BUILTIN_CLIENT_REQUIRES_BASE_URL.get(client_type, True)


def builtin_client_supports_reasoning_continuation(client_type: str) -> bool:
    return _BUILTIN_CLIENT_SUPPORTS_REASONING_CONTINUATION.get(client_type, False)


def is_client_type_loaded(client_type: str) -> bool:
    module_name = _CLIENT_MODULE_BY_TYPE.get(client_type)
    return module_name is None or client_type in _LOADED_CLIENT_TYPES


def ensure_client_type_loaded(client_type: str) -> None:
    if client_type in _LOADED_CLIENT_TYPES:
        return
    module_name = _CLIENT_MODULE_BY_TYPE.get(client_type)
    if not module_name:
        return
    import_module(module_name, package=__name__)
    _LOADED_CLIENT_TYPES.add(client_type)


def ensure_builtin_client_types_loaded() -> None:
    for client_type in _CLIENT_MODULE_BY_TYPE:
        ensure_client_type_loaded(client_type)


def ensure_configured_clients_loaded() -> None:
    for provider in config_manager.get_model_config().api_providers:
        ensure_client_type_loaded(provider.client_type)


ensure_configured_clients_loaded()
