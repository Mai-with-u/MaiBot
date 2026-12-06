"""MsgPack 编解码器"""

from abc import ABC, abstractmethod
from datetime import date, datetime
from enum import Enum
from typing import Any, Dict

import time

import msgpack

from .envelope import PROTOCOL_VERSION, Envelope, MessageType

DATETIME_EXT_CODE = 42
DATE_EXT_CODE = 43
_MISSING = object()


class Codec(ABC):
    """消息编解码器基类"""

    @abstractmethod
    def encode_envelope(self, envelope: Envelope) -> bytes: ...

    @abstractmethod
    def decode_envelope(self, data: bytes) -> Envelope: ...

    @abstractmethod
    def encode(self, obj: Dict[str, Any]) -> bytes: ...

    @abstractmethod
    def decode(self, data: bytes) -> Dict[str, Any]: ...


class MsgPackCodec(Codec):
    """MsgPack 编解码器"""

    @staticmethod
    def _encode_ext_type(obj: Any) -> Any:
        """编码 MsgPack 原生不支持的 Python 类型。"""
        if isinstance(obj, datetime):
            return msgpack.ExtType(DATETIME_EXT_CODE, obj.isoformat().encode("utf-8"))
        if isinstance(obj, date):
            return msgpack.ExtType(DATE_EXT_CODE, obj.isoformat().encode("utf-8"))
        if isinstance(obj, Enum):
            return obj.value
        raise TypeError(f"can not serialize {type(obj).__name__!r} object")

    @staticmethod
    def _decode_ext_type(code: int, data: bytes) -> Any:
        if code == DATETIME_EXT_CODE:
            return datetime.fromisoformat(data.decode("utf-8"))
        if code == DATE_EXT_CODE:
            return date.fromisoformat(data.decode("utf-8"))
        return msgpack.ExtType(code, data)

    def encode(self, obj: Dict[str, Any]) -> bytes:
        result = msgpack.packb(obj, default=self._encode_ext_type, use_bin_type=True)
        if result is None:
            raise ValueError("msgpack.packb returned None, expected bytes")
        return result

    def decode(self, data: bytes) -> Dict[str, Any]:
        result = msgpack.unpackb(data, ext_hook=self._decode_ext_type, raw=False)
        if not isinstance(result, dict):
            raise ValueError(f"期望解码为 dict，实际为 {type(result)}")
        return result

    def encode_envelope(self, envelope: Envelope) -> bytes:
        msg_type = envelope.message_type
        return self.encode(
            {
                "protocol_version": envelope.protocol_version,
                "request_id": envelope.request_id,
                "message_type": msg_type.value if isinstance(msg_type, Enum) else str(msg_type),
                "method": envelope.method,
                "plugin_id": envelope.plugin_id,
                "timestamp_ms": envelope.timestamp_ms,
                "timeout_ms": envelope.timeout_ms,
                "payload": envelope.payload,
                "error": envelope.error,
            }
        )

    def decode_envelope(self, data: bytes) -> Envelope:
        raw = self.decode(data)
        request_id = raw.get("request_id")
        raw_msg_type = raw.get("message_type")
        protocol_version = raw.get("protocol_version", PROTOCOL_VERSION)
        method = raw.get("method", "")
        plugin_id = raw.get("plugin_id", "")
        timestamp_ms = raw.get("timestamp_ms", _MISSING)
        timeout_ms = raw.get("timeout_ms", 30000)
        payload = raw.get("payload", {})
        error = raw.get("error")
        if (
            type(request_id) is int
            and isinstance(raw_msg_type, str)
            and type(protocol_version) is str
            and type(method) is str
            and type(plugin_id) is str
            and (timestamp_ms is _MISSING or type(timestamp_ms) is int)
            and type(timeout_ms) is int
            and type(payload) is dict
            and all(type(k) is str for k in payload)
            and (error is None or (type(error) is dict and all(type(k) is str for k in error)))
        ):
            try:
                msg_type = MessageType(raw_msg_type)
            except ValueError:
                return Envelope.model_validate(raw)
            return Envelope.model_construct(
                protocol_version=protocol_version,
                request_id=request_id,
                message_type=msg_type,
                method=method,
                plugin_id=plugin_id,
                timestamp_ms=int(time.time() * 1000) if timestamp_ms is _MISSING else timestamp_ms,
                timeout_ms=timeout_ms,
                payload=payload,
                error=error,
            )
        return Envelope.model_validate(raw)
