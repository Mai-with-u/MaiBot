"""RPC 错误码定义

所有 Host 与 Runner 之间的 RPC 通信使用统一的错误码体系。
"""

from enum import Enum
from typing import Any, Dict, Optional


class ErrorCode(str, Enum):
    """RPC 错误码枚举"""

    # 通用
    OK = "OK"
    E_UNKNOWN = "E_UNKNOWN"

    # 协议层
    E_TIMEOUT = "E_TIMEOUT"
    E_BAD_PAYLOAD = "E_BAD_PAYLOAD"
    E_PROTOCOL_MISMATCH = "E_PROTOCOL_MISMATCH"
    E_SHUTTING_DOWN = "E_SHUTTING_DOWN"

    # 权限与策略
    E_UNAUTHORIZED = "E_UNAUTHORIZED"
    E_METHOD_NOT_ALLOWED = "E_METHOD_NOT_ALLOWED"
    E_BACK_PRESSURE = "E_BACK_PRESSURE"
    E_HOST_OVERLOADED = "E_HOST_OVERLOADED"

    # 插件生命周期
    E_PLUGIN_CRASHED = "E_PLUGIN_CRASHED"
    E_PLUGIN_NOT_FOUND = "E_PLUGIN_NOT_FOUND"
    E_RELOAD_IN_PROGRESS = "E_RELOAD_IN_PROGRESS"

    # 能力调用
    E_CAPABILITY_DENIED = "E_CAPABILITY_DENIED"
    E_CAPABILITY_FAILED = "E_CAPABILITY_FAILED"
    E_WEB_SERVICE_CONFIG_INVALID = "E_WEB_SERVICE_CONFIG_INVALID"


class RPCError(Exception):
    """RPC 调用异常"""

    def __init__(
        self,
        code: ErrorCode,
        message: str = "",
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.code = code
        self.message = message or code.value
        self.details = details or {}
        super().__init__(f"[{code.value}] {self.message}")

    @property
    def retryable_inbound(self) -> bool:
        """带去重键的入站投递遇到这些错误时应保留进度，使用原键重投。"""
        return self.code in {
            ErrorCode.E_BACK_PRESSURE,
            ErrorCode.E_HOST_OVERLOADED,
            ErrorCode.E_RELOAD_IN_PROGRESS,
            ErrorCode.E_SHUTTING_DOWN,
            ErrorCode.E_TIMEOUT,
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "code": self.code.value,
            "message": self.message,
            "details": self.details,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "RPCError":
        code = ErrorCode(data.get("code", "E_UNKNOWN"))
        return cls(
            code=code,
            message=data.get("message", ""),
            details=data.get("details", {}),
        )

    @classmethod
    def from_exception(cls, exception: Exception, code_mapping: Optional[Dict[type[Exception], ErrorCode]] = None):
        if isinstance(exception, cls):
            return exception
        if code_mapping:
            for exception_type, code in code_mapping.items():
                if isinstance(exception, exception_type):
                    return cls(code=code, message=str(exception))
        return cls(ErrorCode.E_UNKNOWN, str(exception))
