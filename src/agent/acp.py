"""ACP v1 的双向 NDJSON 连接，支持子进程 stdio、Desktop 本机桥接与 MCP 传输自动适配。"""

from collections import deque
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Set, Tuple

import asyncio
import contextlib
import json
import math
import os
import re
import shutil
import subprocess
import sys

from src.common.logger import get_logger

from .config import AgentConfig
from .mcp_stdio_bridge import ENV_BRIDGE_TOKEN, ENV_BRIDGE_URL
from .policy import pick_permission_option

from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

logger = get_logger("agent.acp")

_MAX_STDERR_LINE_CHARS = 4096
_MAX_STDERR_JSON_PARSE_CHARS = 65536
_SECRET_KEY_ALT = (
    r"x-api-key|api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token"
    r"|client[_-]?secret|secret|password|passwd|token"
)
_QUOTED_SECRET_KEY_ALT = rf"authorization|{_SECRET_KEY_ALT}"
_SENSITIVE_JSON_KEY_RE = re.compile(rf"^(?:authorization|{_SECRET_KEY_ALT})$", re.IGNORECASE)
_STDERR_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_STDERR_BEARER_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._\-+=/]+", re.IGNORECASE)
_STDERR_AUTH_HEADER_PREFIX_RE = re.compile(r"(?i)\bauthorization\s*[:=]\s*")
_STDERR_AUTH_SCHEME_RE = re.compile(r"[A-Za-z][A-Za-z0-9._-]{0,31}")
_STDERR_AUTH_PARAM_HEAD_RE = re.compile(r"([A-Za-z0-9!#$%&'*+\-.^_`|~]+)[ \t]*=[ \t]*")
_STDERR_AUTH_SINGLE_SCHEMES = frozenset({"basic", "bearer"})
_STDERR_AUTH_PARAM_SCHEMES = frozenset({"digest", "aws4-hmac-sha256", "oauth", "hoba", "mutual"})
_STDERR_AUTH_BOUNDARY_CHARS = frozenset("\r\n;]})")
_STDERR_API_KEY_RE = re.compile(r'\bx-api-key:\s*[^\s"\']+', re.IGNORECASE)
_STDERR_ESCAPED_D_SECRET_RE = re.compile(
    rf'(?i)((?:\\")?(?:{_QUOTED_SECRET_KEY_ALT})(?:\\")?\s*[:=]\s*\\")((?:\\\\|\\[^"\\]|[^"\\])*)(\\"|"|$)'
)
_STDERR_ESCAPED_S_SECRET_RE = re.compile(
    rf"(?i)((?:\\')?(?:{_QUOTED_SECRET_KEY_ALT})(?:\\')?\s*[:=]\s*\\')((?:\\\\|\\[^'\\]|[^'\\])*)(\\'|'|$)"
)
_STDERR_QUOTED_D_SECRET_RE = re.compile(rf'(?i)("?(?:{_QUOTED_SECRET_KEY_ALT})"?\s*[:=]\s*")((?:\\.|[^"\\])*)(?:"|$)')
_STDERR_QUOTED_S_SECRET_RE = re.compile(rf"(?i)('?(?:{_QUOTED_SECRET_KEY_ALT})'?\s*[:=]\s*')((?:\\.|[^'\\])*)(?:'|$)")
_STDERR_UNQUOTED_SECRET_RE = re.compile(rf'(?i)(["\']?(?:{_SECRET_KEY_ALT})["\']?\s*[:=]\s*)([^\s"\',;}}{{&]+)')
_STDERR_STRUCTURED_KEY_PREFIX_RE = re.compile(
    rf'(?i)(?:\\"|["\'])?\s*(?:authorization|{_SECRET_KEY_ALT})\s*(?:\\"|["\'])?\s*[:=]\s*(?=[{{\[])'
)
_STDERR_ANY_QUOTED_KEY_RE = re.compile(
    r'(?:"((?:\\.|[^"\\])*)"|\'((?:\\.|[^\'\\])*)\'|\\"((?:\\\\.|[^"\\])*)\\")\s*[:=]\s*'
)
_MAX_STDERR_CONTAINER_DEPTH = 64
_STDERR_READ_CHUNK_BYTES = 65536
_MAX_STDERR_RAW_LINE_BYTES = 256 * 1024
_STDERR_REDACTED_TRUNCATED_STRUCTURED = "[redacted stderr line: truncated structured credential]"
_STDERR_OVERSIZED_LINE_NOTICE = "[redacted stderr line: oversized line discarded]"
_STDERR_FIELD_DELIMITERS = frozenset(" \t\r\n,;]})&")
_STDERR_SENSITIVE_HINT_RE = re.compile(rf"(?i)(?:authorization|{_SECRET_KEY_ALT})")
_MAX_EMBEDDED_JSON_DECODES = 64
_STDERR_SECRET_TOKEN_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9][A-Za-z0-9_-]{7,}|ghp_[A-Za-z0-9]+|xox[a-zA-Z]-[A-Za-z0-9-]+)\b"
)
_SENSITIVE_QUERY_KEYS = frozenset(
    {
        "token",
        "access_token",
        "refresh_token",
        "auth_token",
        "api_key",
        "apikey",
        "key",
        "secret",
        "client_secret",
        "password",
        "passwd",
        "auth",
        "sig",
        "signature",
    }
)

ACP_AUTH_REQUIRED_CODE = -32000


def _redact_stderr_url(match: re.Match[str]) -> str:
    raw_url = match.group(0)
    lowered = raw_url.lower()
    if "/pair#" in lowered:
        return "[pairing-url]"
    if lowered.startswith(("https://accounts.google.com", "http://accounts.google.com")):
        return "[sign-in-url]"
    if "?" not in raw_url and "@" not in raw_url:
        return raw_url
    try:
        parts = urlsplit(raw_url)
    except ValueError:
        return raw_url
    netloc = parts.netloc
    if "@" in netloc:
        _userinfo, host = netloc.rsplit("@", 1)
        netloc = f"[redacted]@{host}"
    query = parts.query
    if query:
        pairs = parse_qsl(query, keep_blank_values=True)
        changed = False
        sanitized_pairs = []
        for k, v in pairs:
            if k.lower() in _SENSITIVE_QUERY_KEYS:
                sanitized_pairs.append((k, "[redacted]"))
                changed = True
            else:
                sanitized_pairs.append((k, v))
        if changed:
            query = urlencode(sanitized_pairs)
    if netloc == parts.netloc and query == parts.query:
        return raw_url
    return urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment))


def _decode_json_key_token(raw_token: str, *, escaped_outer: bool = False) -> Optional[str]:
    """解码 JSON 键名（支持 \\uXXXX 转义与外层转义字符串），失败返回 None。"""
    candidate = raw_token
    if escaped_outer:
        try:
            candidate = json.loads(f'"{raw_token}"')
        except ValueError:
            return None
    try:
        decoded = json.loads(f'"{candidate}"')
    except ValueError:
        return candidate
    return decoded if isinstance(decoded, str) else None


def _scan_balanced_structured_value(text: str, start: int) -> Optional[int]:
    """线性扫描以 '{' 或 '[' 开头的值边界；遇到截断、嵌套模糊转义或括号失配时返回 None 触发 fail-closed。"""
    n = len(text)
    if start >= n or text[start] not in "{[":
        return None
    # 优先使用标准 RFC 8259 解析器精确界定合法 JSON 对象/数组边界（彻底兼容任意嵌套引号与 \\u 转义）。
    try:
        _obj, end_idx = json.JSONDecoder().raw_decode(text, start)
        return end_idx
    except ValueError:
        pass
    stack: List[str] = []
    in_quote: Optional[str] = None
    in_escaped_quote = False
    i = start
    while i < n:
        ch = text[i]
        if in_escaped_quote:
            if ch == "\\":
                # 统计连续反斜杠；若紧跟引号且反斜杠数 >= 2（如 \\" 或 \\\"），说明存在多层转义嵌套，直接 fail-closed。
                bs_end = i
                while bs_end < n and text[bs_end] == "\\":
                    bs_end += 1
                bs_count = bs_end - i
                if bs_end < n and text[bs_end] == '"':
                    if bs_count == 1:
                        in_escaped_quote = False
                        i = bs_end + 1
                        continue
                    return None
                i = bs_end + (1 if bs_count % 2 == 1 and bs_end < n else 0)
                continue
            if ch == '"':
                return None
            i += 1
            continue
        if in_quote is not None:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == in_quote:
                in_quote = None
            i += 1
            continue
        if ch == "\\" and i + 1 < n and text[i + 1] == '"':
            in_escaped_quote = True
            i += 2
            continue
        if ch in ('"', "'"):
            in_quote = ch
            i += 1
            continue
        if ch == "{":
            stack.append("}")
        elif ch == "[":
            stack.append("]")
        elif ch in ("}", "]"):
            if not stack or stack[-1] != ch:
                return None
            stack.pop()
            if not stack:
                return i + 1
        i += 1
    return None


def _sanitize_embedded_json_values(text: str, homes: Sequence[str], *, json_depth: int) -> str:
    """在带日志前缀（如 'INFO {...}' 或 'payload=\"{...}\"'）的文本中用 raw_decode 规范化脱敏完整 JSON 片段与嵌套 JSON 字符串。"""
    if json_depth >= 3 or ("{" not in text and "[" not in text):
        return text
    decoder = json.JSONDecoder()
    out: List[str] = []
    cursor = 0
    n = len(text)
    attempts = 0
    while cursor < n and attempts < _MAX_EMBEDDED_JSON_DECODES:
        brace = text.find("{", cursor)
        bracket = text.find("[", cursor)
        quote = text.find('"', cursor)
        candidates = [idx for idx in (brace, bracket, quote) if idx != -1]
        if not candidates:
            break
        pos = min(candidates)
        if text[pos] == '"':
            # 仅在独立值位置（前导为开头/空白/=/:/,/(/[/）且内部含 JSON 括号时尝试解码嵌入的 JSON 字符串字面量。
            if pos > 0 and text[pos - 1] not in " \t=:([,":
                out.append(text[cursor : pos + 1])
                cursor = pos + 1
                continue
            attempts += 1
            try:
                parsed_str, end_idx = decoder.raw_decode(text, pos)
            except ValueError:
                out.append(text[cursor : pos + 1])
                cursor = pos + 1
                continue
            if isinstance(parsed_str, str) and ("{" in parsed_str or "[" in parsed_str):
                sanitized_inner = _sanitize_stderr_fragment(parsed_str, homes, json_depth=json_depth + 1)
                out.append(text[cursor:pos])
                out.append(json.dumps(sanitized_inner, ensure_ascii=False))
                cursor = end_idx
                continue
            out.append(text[cursor:end_idx])
            cursor = end_idx
            continue
        attempts += 1
        try:
            parsed, end_idx = decoder.raw_decode(text, pos)
        except ValueError:
            out.append(text[cursor : pos + 1])
            cursor = pos + 1
            continue
        if isinstance(parsed, (dict, list)):
            sanitized_obj = _sanitize_stderr_json_value(parsed, homes, json_depth=json_depth + 1)
            out.append(text[cursor:pos])
            out.append(json.dumps(sanitized_obj, ensure_ascii=False))
            cursor = end_idx
        else:
            out.append(text[cursor:end_idx])
            cursor = end_idx
    if cursor < n:
        tail = text[cursor:]
        if attempts >= _MAX_EMBEDDED_JSON_DECODES and ("{" in tail or "[" in tail):
            # 达到解析上限且尾部仍存在未校验结构片段：fail-closed 丢弃整行。
            return _STDERR_REDACTED_TRUNCATED_STRUCTURED
        out.append(tail)
    return "".join(out)


def _redact_structured_secret_values(text: str) -> str:
    """在回退文本分支解码并规范化 JSON 键名（含首尾空白与 \\uXXXX 转义），整段遮盖敏感值；边界不明确时丢弃整行。"""
    out: List[str] = []
    cursor = 0
    n = len(text)
    decoder = json.JSONDecoder()
    while cursor < n:
        m_quoted = _STDERR_ANY_QUOTED_KEY_RE.search(text, cursor)
        m_raw = _STDERR_STRUCTURED_KEY_PREFIX_RE.search(text, cursor)
        if m_quoted is None and m_raw is None:
            out.append(text[cursor:])
            break
        use_quoted = m_quoted is not None and (m_raw is None or m_quoted.start() <= m_raw.start())
        if use_quoted and m_quoted is not None:
            raw_d, raw_s, raw_esc = m_quoted.group(1), m_quoted.group(2), m_quoted.group(3)
            if raw_d is not None:
                decoded_key = _decode_json_key_token(raw_d)
            elif raw_s is not None:
                decoded_key = raw_s
            else:
                decoded_key = _decode_json_key_token(raw_esc or "", escaped_outer=True)
            if decoded_key is None or not _SENSITIVE_JSON_KEY_RE.match(decoded_key.strip()):
                out.append(text[cursor : m_quoted.end()])
                cursor = m_quoted.end()
                continue
            val_start = m_quoted.end()
            if val_start >= n:
                return _STDERR_REDACTED_TRUNCATED_STRUCTURED
            first_ch = text[val_start]
            if first_ch in "{[":
                val_end = _scan_balanced_structured_value(text, val_start)
                if val_end is None:
                    return _STDERR_REDACTED_TRUNCATED_STRUCTURED
                out.append(text[cursor:val_start])
                out.append('"[redacted]"')
                cursor = val_end
                continue
            # 对带首尾空白或 \uXXXX 转义的敏感键后的非对象值同样按 JSON 边界或安全回退遮盖；
            # 仅当 raw_decode 终点确为合法字段边界时才接受，避免 '123abcsecret' 只遮盖数字前缀 '123'。
            decoded_end: Optional[int] = None
            try:
                _val, candidate_end = decoder.raw_decode(text, val_start)
                if candidate_end == n or text[candidate_end] in _STDERR_FIELD_DELIMITERS:
                    decoded_end = candidate_end
            except ValueError:
                decoded_end = None
            if decoded_end is not None:
                out.append(text[cursor:val_start])
                out.append('"[redacted]"')
                cursor = decoded_end
                continue
            if first_ch in ('"', "'") or (first_ch == "\\" and val_start + 1 < n and text[val_start + 1] == '"'):
                return _STDERR_REDACTED_TRUNCATED_STRUCTURED
            scalar_m = re.match(r"[^\s\"',;}{&]+", text[val_start:])
            if scalar_m is None:
                return _STDERR_REDACTED_TRUNCATED_STRUCTURED
            out.append(text[cursor:val_start])
            out.append('"[redacted]"')
            cursor = val_start + scalar_m.end()
            continue
        assert m_raw is not None
        val_start = m_raw.end()
        val_end = _scan_balanced_structured_value(text, val_start)
        if val_end is None:
            return _STDERR_REDACTED_TRUNCATED_STRUCTURED
        out.append(text[cursor:val_start])
        out.append('"[redacted]"')
        cursor = val_end
    return "".join(out)


def _is_auth_param_start(text: str, pos: int) -> bool:
    m = _STDERR_AUTH_PARAM_HEAD_RE.match(text, pos)
    if m is None:
        return False
    val_pos = m.end()
    if val_pos >= len(text):
        return False
    ch = text[val_pos]
    # 排除 base64 尾部的 '=' / '==' 填充误判（如 Basic dXNlcj1hYmM=）。
    return ch not in ("=", " ", "\t", "\r", "\n", ",", ";", "}", "]", ")")


def _scan_auth_param_list_end(text: str, start: int) -> int:
    """按参数列表语法扫描认证参数段；遇到未知扩展参数继续扫描，遇未闭合引号或不确定边界时 fail-closed。"""
    n = len(text)
    i = start
    matched_any = False
    while i < n:
        while i < n and text[i] in (" ", "\t"):
            i += 1
        if i >= n or text[i] in _STDERR_AUTH_BOUNDARY_CHARS:
            break
        m = _STDERR_AUTH_PARAM_HEAD_RE.match(text, i)
        if m is None:
            # 认证方案后或逗号后遇到非 key=value 片段：无法确定边界，fail-closed 遮盖至明确分隔符。
            while i < n and text[i] not in _STDERR_AUTH_BOUNDARY_CHARS:
                i += 1
            return i
        val_pos = m.end()
        if val_pos >= n or text[val_pos] in (",", ";", "}", "]", ")", "\r", "\n"):
            while i < n and text[i] not in _STDERR_AUTH_BOUNDARY_CHARS:
                i += 1
            return i
        ch = text[val_pos]
        if ch in ('"', "'") or (ch == "\\" and val_pos + 1 < n and text[val_pos + 1] in ('"', "'")):
            escaped_quote = ch == "\\"
            quote = text[val_pos + 1] if escaped_quote else ch
            j = val_pos + (2 if escaped_quote else 1)
            closed = False
            while j < n:
                if escaped_quote:
                    if text[j] == "\\" and j + 1 < n and text[j + 1] == quote:
                        j += 2
                        closed = True
                        break
                    if text[j] == "\\" and j + 1 < n:
                        j += 2
                        continue
                else:
                    if text[j] == "\\" and j + 1 < n:
                        j += 2
                        continue
                    if text[j] == quote:
                        j += 1
                        closed = True
                        break
                if text[j] in ("\r", "\n"):
                    break
                j += 1
            if not closed or (j < n and text[j] not in (" ", "\t", "\r", "\n", ",", ";", "}", "]", ")")):
                # 未闭合引号或引号错位（如日志截断）：fail-closed 遮盖至行尾。
                while j < n and text[j] not in ("\r", "\n"):
                    j += 1
                return j
            i = j
        else:
            j = val_pos
            while j < n and text[j] not in (" ", "\t", "\r", "\n", ",", ";", "}", "]", ")"):
                j += 1
            i = j
        matched_any = True
        k = i
        while k < n and text[k] in (" ", "\t"):
            k += 1
        if k < n and text[k] == ",":
            i = k + 1
            continue
        break
    if not matched_any:
        while i < n and text[i] not in _STDERR_AUTH_BOUNDARY_CHARS:
            i += 1
    return i


def _redact_authorization_headers(text: str) -> str:
    """对明文 Authorization 头值脱敏：单值方案保留逗号后的诊断字段，参数型方案（含 RFC 7616 扩展参数）完整遮盖参数列表。"""
    n = len(text)
    out: List[str] = []
    cursor = 0
    while cursor < n:
        match = _STDERR_AUTH_HEADER_PREFIX_RE.search(text, cursor)
        if match is None:
            out.append(text[cursor:])
            break
        val_start = match.end()
        if val_start >= n:
            out.append(text[cursor:])
            break
        rest = text[val_start:]
        # 保留已由前序规则脱敏且边界清晰的字面量。
        skip_len = 0
        for sentinel in ("Bearer [redacted]", "[redacted]", '"[redacted]"', "'[redacted]'"):
            if rest.startswith(sentinel):
                end_pos = val_start + len(sentinel)
                if end_pos == n or text[end_pos] in _STDERR_FIELD_DELIMITERS:
                    skip_len = len(sentinel)
                    break
        if skip_len:
            out.append(text[cursor : val_start + skip_len])
            cursor = val_start + skip_len
            continue
        if text[val_start] in _STDERR_FIELD_DELIMITERS:
            out.append(text[cursor:val_start])
            cursor = val_start
            continue
        if text[val_start] in ('"', "'"):
            # 前序引号规则未匹配到的未闭合引号：fail-closed 至行尾。
            val_end = val_start
            while val_end < n and text[val_end] not in ("\r", "\n"):
                val_end += 1
            out.append(text[cursor:val_start])
            out.append("[redacted]")
            cursor = val_end
            continue

        # 读取首个 token，判断是 "<Scheme> <credentials>" 还是裸 token。
        tok_end = val_start
        while tok_end < n and text[tok_end] not in (" ", "\t", "\r", "\n", ",", ";", "}", "]", ")", '"', "'"):
            tok_end += 1
        first_tok = text[val_start:tok_end]
        ws_end = tok_end
        while ws_end < n and text[ws_end] in (" ", "\t"):
            ws_end += 1

        has_second = (
            ws_end > tok_end
            and ws_end < n
            and text[ws_end] not in ("\r", "\n", ",", ";", "}", "]", ")")
            and _STDERR_AUTH_SCHEME_RE.fullmatch(first_tok) is not None
        )
        if has_second:
            scheme_lower = first_tok.lower()
            is_param_scheme = (
                scheme_lower in _STDERR_AUTH_PARAM_SCHEMES
                or scheme_lower.startswith("scram-")
                or (scheme_lower not in _STDERR_AUTH_SINGLE_SCHEMES and _is_auth_param_start(text, ws_end))
            )
            if is_param_scheme:
                val_end = _scan_auth_param_list_end(text, ws_end)
            elif text[ws_end] in ('"', "'"):
                quote = text[ws_end]
                j = ws_end + 1
                closed = False
                while j < n:
                    if text[j] == "\\" and j + 1 < n:
                        j += 2
                        continue
                    if text[j] == quote:
                        j += 1
                        closed = True
                        break
                    if text[j] in ("\r", "\n"):
                        break
                    j += 1
                if not closed or (j < n and text[j] not in (" ", "\t", "\r", "\n", ",", ";", "}", "]", ")")):
                    while j < n and text[j] not in ("\r", "\n"):
                        j += 1
                val_end = j
            else:
                val_end = ws_end
                while val_end < n and text[val_end] not in (" ", "\t", "\r", "\n", ",", ";", "}", "]", ")"):
                    val_end += 1
        else:
            val_end = tok_end

        if val_end <= val_start:
            out.append(text[cursor : val_start + 1])
            cursor = val_start + 1
            continue
        out.append(text[cursor:val_start])
        out.append("[redacted]")
        cursor = val_end
    return "".join(out)


def _sanitize_stderr_fragment(
    text: str,
    homes: Sequence[str],
    *,
    json_depth: int = 0,
    skip_top_level_json: bool = False,
) -> str:
    cleaned = text
    for home in homes:
        cleaned = cleaned.replace(home, "~")
    stripped = cleaned.lstrip()
    if (
        not skip_top_level_json
        and json_depth < 3
        and len(stripped) <= _MAX_STDERR_JSON_PARSE_CHARS
        and stripped.startswith(("{", "["))
    ):
        try:
            parsed = json.loads(cleaned)
        except ValueError:
            parsed = None
        if isinstance(parsed, (dict, list)):
            sanitized_obj = _sanitize_stderr_json_value(parsed, homes, json_depth=json_depth + 1)
            return json.dumps(sanitized_obj, ensure_ascii=False)
    if json_depth >= 3 and ("{" in cleaned or "[" in cleaned):
        if (
            _STDERR_SENSITIVE_HINT_RE.search(cleaned)
            or _STDERR_ANY_QUOTED_KEY_RE.search(cleaned)
            or _STDERR_STRUCTURED_KEY_PREFIX_RE.search(cleaned)
        ):
            # 达到嵌套 JSON 递归上限且仍包含结构化/潜在敏感内容：fail-closed 整体遮盖该片段。
            return "[redacted]"
    cleaned = _sanitize_embedded_json_values(cleaned, homes, json_depth=json_depth)
    if cleaned == _STDERR_REDACTED_TRUNCATED_STRUCTURED:
        return cleaned
    cleaned = _redact_structured_secret_values(cleaned)
    if cleaned == _STDERR_REDACTED_TRUNCATED_STRUCTURED:
        return cleaned
    cleaned = _STDERR_URL_RE.sub(_redact_stderr_url, cleaned)
    cleaned = _STDERR_ESCAPED_D_SECRET_RE.sub(r"\1[redacted]\3", cleaned)
    cleaned = _STDERR_ESCAPED_S_SECRET_RE.sub(r"\1[redacted]\3", cleaned)
    cleaned = _STDERR_QUOTED_D_SECRET_RE.sub(r'\1[redacted]"', cleaned)
    cleaned = _STDERR_QUOTED_S_SECRET_RE.sub(r"\1[redacted]'", cleaned)
    cleaned = _STDERR_BEARER_RE.sub("Bearer [redacted]", cleaned)
    cleaned = _redact_authorization_headers(cleaned)
    cleaned = _STDERR_API_KEY_RE.sub("x-api-key: [redacted]", cleaned)
    cleaned = _STDERR_UNQUOTED_SECRET_RE.sub(r"\1[redacted]", cleaned)
    cleaned = _STDERR_SECRET_TOKEN_RE.sub("[redacted]", cleaned)
    return cleaned


def _sanitize_stderr_json_value(
    value: Any,
    homes: Sequence[str],
    *,
    json_depth: int,
    container_depth: int = 0,
) -> Any:
    if container_depth >= _MAX_STDERR_CONTAINER_DEPTH:
        return "[redacted]"
    if isinstance(value, dict):
        result: Dict[str, Any] = {}
        for key, item in value.items():
            if isinstance(key, str) and _SENSITIVE_JSON_KEY_RE.match(key.strip()):
                result[key] = "[redacted]"
            else:
                result[key] = _sanitize_stderr_json_value(
                    item,
                    homes,
                    json_depth=json_depth,
                    container_depth=container_depth + 1,
                )
        return result
    if isinstance(value, list):
        return [
            _sanitize_stderr_json_value(
                item,
                homes,
                json_depth=json_depth,
                container_depth=container_depth + 1,
            )
            for item in value
        ]
    if isinstance(value, str):
        return _sanitize_stderr_fragment(value, homes, json_depth=json_depth)
    return value


def sanitize_acp_stderr(text: str, *, home_dir: Optional[str] = None) -> str:
    """对外展示或记录 ACP stderr 前限长、清理控制字符、线性扫描脱敏令牌（含 JSON 转义与嵌套 JSON）并折叠主目录。"""
    try:
        cleaned = text.replace("\x00", "")
        homes = list(
            dict.fromkeys(
                value
                for value in (os.environ.get("HOME"), os.environ.get("USERPROFILE"), home_dir or str(Path.home()))
                if isinstance(value, str) and len(value) > 1
            )
        )
        stripped = cleaned.lstrip()
        if len(stripped) <= _MAX_STDERR_JSON_PARSE_CHARS and stripped.startswith(("{", "[")):
            try:
                parsed = json.loads(cleaned)
            except ValueError:
                parsed = None
            if isinstance(parsed, (dict, list)):
                sanitized = json.dumps(_sanitize_stderr_json_value(parsed, homes, json_depth=1), ensure_ascii=False)
                if len(sanitized) > _MAX_STDERR_LINE_CHARS:
                    return sanitized[:_MAX_STDERR_LINE_CHARS] + "… [truncated]"
                return sanitized
        if len(cleaned) > _MAX_STDERR_LINE_CHARS:
            cleaned = cleaned[:_MAX_STDERR_LINE_CHARS] + "… [truncated]"
        return _sanitize_stderr_fragment(cleaned, homes, json_depth=0, skip_top_level_json=True)
    except RecursionError:
        return _STDERR_REDACTED_TRUNCATED_STRUCTURED


def resolve_resume_method(capabilities: Dict[str, Any]) -> Optional[str]:
    """根据对端 ACP 能力声明选择会话恢复方法：优先 session/resume，其次 session/load。"""
    session_caps = capabilities.get("sessionCapabilities")
    if isinstance(session_caps, dict) and "resume" in session_caps and session_caps.get("resume") is not None:
        return "resume"
    if capabilities.get("loadSession") is True:
        return "load"
    return None


def _extract_bearer_token(http_mount: Dict[str, Any]) -> str:
    headers = http_mount.get("headers")
    if not isinstance(headers, list):
        return ""
    for item in headers:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        value = item.get("value")
        if isinstance(name, str) and name.lower() == "authorization" and isinstance(value, str):
            stripped = value.strip()
            if stripped.lower().startswith("bearer "):
                return stripped[7:].strip()
            return stripped
    return ""


def _maibot_project_root() -> str:
    return str(Path(__file__).resolve().parents[2])


def build_mcp_server_mount(
    capabilities: Dict[str, Any],
    http_mount: Dict[str, Any],
    *,
    remote_cwd: str = "",
    python_executable: Optional[str] = None,
) -> Dict[str, Any]:
    """根据外部 Agent 的 mcpCapabilities 自动选择 HTTP 直连或本机 stdio↔HTTP 桥接挂载。"""
    if http_mount.get("type") != "http":
        return dict(http_mount)
    mcp_caps = capabilities.get("mcpCapabilities")
    if isinstance(mcp_caps, dict) and mcp_caps.get("http") is True:
        return dict(http_mount)
    if remote_cwd:
        raise ValueError(
            "外部 Agent 未声明 HTTP MCP 能力，且已配置远程工作目录，无法使用本机 stdio MCP 桥接挂载麦麦工具"
        )
    url = str(http_mount.get("url") or "").strip()
    if not url:
        raise ValueError("麦麦 MCP 服务地址缺失，无法构造 stdio 桥接挂载")
    token = _extract_bearer_token(http_mount)
    project_root = _maibot_project_root()
    existing_pythonpath = os.environ.get("PYTHONPATH", "").strip()
    pythonpath = f"{project_root}{os.pathsep}{existing_pythonpath}" if existing_pythonpath else project_root
    return {
        "name": str(http_mount.get("name") or "maibot-agent"),
        "command": python_executable or sys.executable,
        "args": ["-m", "src.agent.mcp_stdio_bridge"],
        "env": [
            {"name": ENV_BRIDGE_URL, "value": url},
            {"name": ENV_BRIDGE_TOKEN, "value": token},
            {"name": "PYTHONPATH", "value": pythonpath},
        ],
    }


def format_acp_error(error: Dict[str, Any], auth_methods: Sequence[Dict[str, Any]] = ()) -> str:
    """将 ACP JSON-RPC 错误格式化为清晰说明；针对标准 -32000 认证错误补充登录指引。"""
    if error.get("code") != ACP_AUTH_REQUIRED_CODE:
        return "ACP: " + json.dumps(error, ensure_ascii=False)
    message = str(error.get("message") or "需要身份认证").strip()
    data = error.get("data")
    hint_parts: List[str] = []
    if isinstance(data, dict):
        for key in ("hint", "details", "description"):
            val = data.get(key)
            if isinstance(val, str) and val.strip():
                hint_parts.append(val.strip())
    method_labels: List[str] = []
    for method in auth_methods:
        if not isinstance(method, dict):
            continue
        name = str(method.get("name") or method.get("id") or "").strip()
        vars_list = method.get("vars")
        var_names = [
            str(var.get("name")).strip()
            for var in (vars_list if isinstance(vars_list, list) else [])
            if isinstance(var, dict) and isinstance(var.get("name"), str) and var["name"].strip()
        ]
        if name and var_names:
            method_labels.append(f"{name}（环境变量：{', '.join(var_names)}）")
        elif name:
            method_labels.append(name)
        elif var_names:
            method_labels.append(f"环境变量 {', '.join(var_names)}")
    detail = f"{message}" + (f"（{'；'.join(hint_parts)}）" if hint_parts else "")
    guidance = (
        f"请在外部 Agent CLI 中先完成登录，或检查认证配置（支持方式：{' / '.join(method_labels)}）。"
        if method_labels
        else "请先在外部 Agent CLI 中完成登录或配置 API Key 后重试。"
    )
    return f"外部 Agent 需要身份认证（ACP -32000）：{detail}。{guidance}"


def session_cwd(config: AgentConfig, local_cwd: Path) -> str:
    """远端路径不能经过本机的 resolve/expanduser，也不能在本机 mkdir。"""
    remote = config.acp_remote_cwd
    if not remote:
        return str(local_cwd)
    if config.connection == "dsh":
        raise ValueError("ACP 远程会话工作目录仅适用于自定义 ACP 或 Desktop 隧道连接")
    if not (PurePosixPath(remote).is_absolute() or PureWindowsPath(remote).is_absolute()):
        raise ValueError("ACP 远程会话工作目录必须是远端已存在的绝对路径，不能使用 ~ 或相对路径")
    return remote


def desktop_manifest(config: AgentConfig) -> Path:
    return (
        Path(config.desktop_manifest).expanduser()
        if config.desktop_manifest
        else Path.home() / ".dsh" / "maibot-desktop.json"
    ).absolute()


class ACPWriteTimeoutError(ConnectionError):
    """ACP stdin 写入或 drain 超时，与对端断线 EOF 区分以便 HTTP 路由精确映射 504。"""


_WIN_CREATE_SUSPENDED = 0x00000004
_WIN_PROCESS_SET_QUOTA = 0x0100
_WIN_PROCESS_TERMINATE = 0x0001
_WIN_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_WIN_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_WIN_TH32CS_SNAPTHREAD = 0x00000004
_WIN_THREAD_SUSPEND_RESUME = 0x0002
_WIN_RESUME_THREAD_FAILED = 0xFFFFFFFF


def _configure_win32_kernel32(kernel32: Any) -> Any:
    """为 64 位安全的 Win32 Job / 进程 / 线程 API 显式声明 argtypes 与 restype，避免 HANDLE 截断为 c_int。"""
    import ctypes

    if sys.platform == "win32":
        from ctypes import wintypes

        handle_t: Any = wintypes.HANDLE
        dword_t: Any = wintypes.DWORD
        bool_t: Any = wintypes.BOOL
        uint_t: Any = wintypes.UINT
        lpvoid_t: Any = wintypes.LPVOID
        lpcwstr_t: Any = wintypes.LPCWSTR
    else:
        handle_t = ctypes.c_void_p
        dword_t = ctypes.c_uint32
        bool_t = ctypes.c_int
        uint_t = ctypes.c_uint
        lpvoid_t = ctypes.c_void_p
        lpcwstr_t = ctypes.c_wchar_p

    kernel32.CreateJobObjectW.argtypes = [lpvoid_t, lpcwstr_t]
    kernel32.CreateJobObjectW.restype = handle_t

    kernel32.SetInformationJobObject.argtypes = [handle_t, ctypes.c_int, lpvoid_t, dword_t]
    kernel32.SetInformationJobObject.restype = bool_t

    kernel32.OpenProcess.argtypes = [dword_t, bool_t, dword_t]
    kernel32.OpenProcess.restype = handle_t

    kernel32.AssignProcessToJobObject.argtypes = [handle_t, handle_t]
    kernel32.AssignProcessToJobObject.restype = bool_t

    kernel32.TerminateJobObject.argtypes = [handle_t, uint_t]
    kernel32.TerminateJobObject.restype = bool_t

    kernel32.TerminateProcess.argtypes = [handle_t, uint_t]
    kernel32.TerminateProcess.restype = bool_t

    kernel32.CloseHandle.argtypes = [handle_t]
    kernel32.CloseHandle.restype = bool_t

    kernel32.CreateToolhelp32Snapshot.argtypes = [dword_t, dword_t]
    kernel32.CreateToolhelp32Snapshot.restype = handle_t

    kernel32.Thread32First.argtypes = [handle_t, lpvoid_t]
    kernel32.Thread32First.restype = bool_t

    kernel32.Thread32Next.argtypes = [handle_t, lpvoid_t]
    kernel32.Thread32Next.restype = bool_t

    kernel32.OpenThread.argtypes = [dword_t, bool_t, dword_t]
    kernel32.OpenThread.restype = handle_t

    kernel32.ResumeThread.argtypes = [handle_t]
    kernel32.ResumeThread.restype = dword_t
    return kernel32


class _WindowsProcessJob:
    """Windows Job Object 封装（CREATE_SUSPENDED 启动后先入组再恢复主线程，杜绝启动竞态并原子清理整棵进程树）。"""

    def __init__(self, *, kernel32_loader: Optional[Callable[[], Any]] = None) -> None:
        self._handle: Optional[int] = None
        self._kernel32: Any = None
        self._kernel32_loader = kernel32_loader

    def _load_kernel32(self) -> Optional[Any]:
        if self._kernel32 is not None:
            return self._kernel32
        if self._kernel32_loader is not None:
            self._kernel32 = _configure_win32_kernel32(self._kernel32_loader())
            return self._kernel32
        if sys.platform != "win32":
            return None
        import ctypes

        self._kernel32 = _configure_win32_kernel32(ctypes.WinDLL("kernel32", use_last_error=True))
        return self._kernel32

    @staticmethod
    def _is_invalid_handle(handle: Any) -> bool:
        import ctypes

        invalid_value = ctypes.c_void_p(-1).value
        return not handle or handle == invalid_value

    def create(self) -> bool:
        if self._handle is not None:
            return True
        kernel32 = self._load_kernel32()
        if kernel32 is None:
            return False
        try:
            import ctypes

            job_handle = kernel32.CreateJobObjectW(None, None)
            if not job_handle:
                return False

            class _IoCounters(ctypes.Structure):
                _fields_ = [
                    (name, ctypes.c_uint64)
                    for name in (
                        "ReadOperationCount",
                        "WriteOperationCount",
                        "OtherOperationCount",
                        "ReadTransferCount",
                        "WriteTransferCount",
                        "OtherTransferCount",
                    )
                ]

            class _BasicLimitInfo(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", ctypes.c_uint32),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", ctypes.c_uint32),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", ctypes.c_uint32),
                    ("SchedulingClass", ctypes.c_uint32),
                ]

            class _ExtendedLimitInfo(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", _BasicLimitInfo),
                    ("IoInfo", _IoCounters),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            info = _ExtendedLimitInfo()
            info.BasicLimitInformation.LimitFlags = _WIN_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = kernel32.SetInformationJobObject(
                ctypes.c_void_p(job_handle),
                _WIN_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if not ok:
                if not kernel32.CloseHandle(ctypes.c_void_p(job_handle)):
                    logger.warning("配置 Job 失败后关闭 Windows Job 句柄亦失败")
                return False
            self._handle = int(job_handle)
            return True
        except Exception:
            logger.debug("创建 Windows Job Object 失败，将回退 taskkill", exc_info=True)
            self.close()
            return False

    def attach(self, pid: int) -> bool:
        if self._handle is None and not self.create():
            return False
        kernel32 = self._load_kernel32()
        if kernel32 is None or self._handle is None:
            return False
        try:
            import ctypes

            proc_handle = kernel32.OpenProcess(_WIN_PROCESS_SET_QUOTA | _WIN_PROCESS_TERMINATE, False, pid)
            if not proc_handle:
                return False
            try:
                assigned = bool(
                    kernel32.AssignProcessToJobObject(ctypes.c_void_p(self._handle), ctypes.c_void_p(proc_handle))
                )
            finally:
                if not kernel32.CloseHandle(ctypes.c_void_p(proc_handle)):
                    logger.warning("关闭 Windows 进程句柄失败: pid=%s", pid)
            return assigned
        except Exception:
            logger.debug("绑定 Windows Job Object 失败，将回退 taskkill", exc_info=True)
            return False

    def resume_process_threads(self, pid: int) -> bool:
        """恢复 CREATE_SUSPENDED 启动的目标进程主线程；确保至少找到并成功恢复一条线程。"""
        kernel32 = self._load_kernel32()
        if kernel32 is None:
            return False
        try:
            import ctypes

            class _ThreadEntry32(ctypes.Structure):
                _fields_ = [
                    ("dwSize", ctypes.c_uint32),
                    ("cntUsage", ctypes.c_uint32),
                    ("th32ThreadID", ctypes.c_uint32),
                    ("th32OwnerProcessID", ctypes.c_uint32),
                    ("tpBasePri", ctypes.c_int32),
                    ("tpDeltaPri", ctypes.c_int32),
                    ("dwFlags", ctypes.c_uint32),
                ]

            snap = kernel32.CreateToolhelp32Snapshot(_WIN_TH32CS_SNAPTHREAD, 0)
            if self._is_invalid_handle(snap):
                return False
            resumed_any = False
            failed_any = False
            try:
                entry = _ThreadEntry32()
                entry.dwSize = ctypes.sizeof(_ThreadEntry32)
                has_entry = bool(kernel32.Thread32First(ctypes.c_void_p(snap), ctypes.byref(entry)))
                while has_entry:
                    if entry.th32OwnerProcessID == pid:
                        thread_handle = kernel32.OpenThread(_WIN_THREAD_SUSPEND_RESUME, False, entry.th32ThreadID)
                        if not thread_handle:
                            failed_any = True
                        else:
                            try:
                                prev_count = kernel32.ResumeThread(ctypes.c_void_p(thread_handle))
                                if prev_count == _WIN_RESUME_THREAD_FAILED:
                                    failed_any = True
                                else:
                                    resumed_any = True
                            finally:
                                if not kernel32.CloseHandle(ctypes.c_void_p(thread_handle)):
                                    logger.warning("关闭 Windows 线程句柄失败: tid=%s", entry.th32ThreadID)
                    entry.dwSize = ctypes.sizeof(_ThreadEntry32)
                    has_entry = bool(kernel32.Thread32Next(ctypes.c_void_p(snap), ctypes.byref(entry)))
            finally:
                if not kernel32.CloseHandle(ctypes.c_void_p(snap)):
                    logger.warning("关闭 Windows 线程快照句柄失败: pid=%s", pid)
            return resumed_any and not failed_any
        except Exception:
            logger.warning("恢复挂起的 Windows ACP 子进程线程失败: pid=%s", pid, exc_info=True)
            return False

    def terminate_process(self, pid: int) -> bool:
        """极端回退：当挂起子进程既无法绑定也无法恢复时直接终止，防止遗留挂起僵尸进程。"""
        kernel32 = self._load_kernel32()
        if kernel32 is None:
            return False
        try:
            import ctypes

            proc_handle = kernel32.OpenProcess(_WIN_PROCESS_TERMINATE, False, pid)
            if not proc_handle:
                return False
            try:
                return bool(kernel32.TerminateProcess(ctypes.c_void_p(proc_handle), 1))
            finally:
                if not kernel32.CloseHandle(ctypes.c_void_p(proc_handle)):
                    logger.warning("终止后关闭 Windows 进程句柄失败: pid=%s", pid)
        except Exception:
            logger.warning("终止挂起的 Windows ACP 子进程失败: pid=%s", pid, exc_info=True)
            return False

    def close(self) -> bool:
        handle = self._handle
        if handle is None:
            return True
        self._handle = None
        kernel32 = self._load_kernel32()
        if kernel32 is None:
            return False
        try:
            import ctypes

            get_last_error = getattr(ctypes, "get_last_error", None)
            terminated = bool(kernel32.TerminateJobObject(ctypes.c_void_p(handle), 1))
            if not terminated:
                err_code = get_last_error() if callable(get_last_error) else 0
                logger.warning("终止 Windows Job Object 进程树失败: error=%s", err_code)
            closed = bool(kernel32.CloseHandle(ctypes.c_void_p(handle)))
            if not closed:
                err_code = get_last_error() if callable(get_last_error) else 0
                logger.warning("关闭 Windows Job Object 句柄失败: error=%s", err_code)
            return terminated and closed
        except Exception:
            logger.warning("关闭 Windows Job Object 异常，将回退 taskkill", exc_info=True)
            return False


class ACPRequestError(RuntimeError):
    """对端已返回请求错误，与断线或超时导致的结果未知区分。"""

    def __init__(self, error: Dict[str, Any], *, auth_methods: Sequence[Dict[str, Any]] = ()) -> None:
        self.error = error
        self.is_auth_required = error.get("code") == ACP_AUTH_REQUIRED_CODE
        super().__init__(format_acp_error(error, auth_methods))


class ACPConnection:
    def __init__(
        self,
        update: Callable[[Dict[str, Any]], Awaitable[None]],
        *,
        permission_handler: Optional[Callable[[Dict[str, Any]], Awaitable[Dict[str, Any]]]] = None,
    ) -> None:
        self.update = update
        self.permission_handler = permission_handler
        self.permission_can_send: Optional[Callable[[Dict[str, Any], Dict[str, Any]], bool]] = None
        self.permission_guard: Optional[Callable[[Dict[str, Any]], Callable[[Dict[str, Any]], bool]]] = None
        self.permission_delivery_failed: Optional[Callable[[str, str], Awaitable[None]]] = None
        self.permission_delivery_failure_factory: Optional[
            Callable[[Dict[str, Any]], Optional[Callable[[str], Awaitable[None]]]]
        ] = None
        self._permission_send_slice_timeout: float = 2.0
        self._permission_send_total_timeout: float = 10.0
        self._permission_send_drain_timeout: float = 2.0
        self.process: Optional[asyncio.subprocess.Process] = None
        self.stdout: Optional[asyncio.StreamReader] = None
        self.stdin: Optional[asyncio.StreamWriter] = None
        self._reader: Optional[asyncio.Task[None]] = None
        self._stderr: Optional[asyncio.Task[None]] = None
        self._server_tasks: Set[asyncio.Task[None]] = set()
        self._errors = deque(maxlen=20)
        self._pending: Dict[int, asyncio.Future[Any]] = {}
        self._sequence = 0
        self._write_lock = asyncio.Lock()
        self.failure: Optional[Exception] = None
        self.capabilities: Dict[str, Any] = {}
        self.auth_methods: List[Dict[str, Any]] = []
        self._remote_cwd_configured: str = ""
        self._process_pid: Optional[int] = None
        self._process_pgid: Optional[int] = None
        self._win_job: Optional[_WindowsProcessJob] = None
        self._closing: bool = False
        self._write_timeout: float = 30.0
        self._inbound_seq: int = 0
        self._active_update_seq: int = 0
        self._pending_response_seq: Dict[int, int] = {}
        self._pending_response_hooks: Dict[int, Callable[[int, Any], None]] = {}

    async def initialize(
        self,
        config: AgentConfig,
        cwd: Path,
        client_name: str,
        *,
        mcp_port: Optional[int] = None,
    ) -> Dict[str, Any]:
        """两种 ACP 使用方共用连接选择和握手，业务状态由各自保存。"""
        self._remote_cwd_configured = config.acp_remote_cwd
        raw_timeout = float(config.acp_timeout)
        self._write_timeout = max(1.0, raw_timeout) if math.isfinite(raw_timeout) and raw_timeout > 0 else 30.0
        if config.connection == "dsh_desktop":
            await self.connect_desktop(desktop_manifest(config), config.acp_timeout)
        else:
            args = ["--profile", "acp"] if config.connection == "dsh" else config.acp_args
            if any("{mcp_port}" in arg for arg in args):
                if mcp_port is None:
                    raise ValueError("ACP 启动参数使用了 {mcp_port}，但工具服务尚未启动")
                # 仅替换已知占位符，保留远端命令中其他 JSON/shell 花括号。
                args = [arg.replace("{mcp_port}", str(mcp_port)) for arg in args]
            await self.start(config.acp_command, args, str(cwd), config.acp_env)
        initialized = await self.request(
            "initialize",
            {
                "protocolVersion": 1,
                "clientInfo": {"name": client_name, "version": "1"},
                "clientCapabilities": {
                    "fs": {"readTextFile": False, "writeTextFile": False},
                    "terminal": False,
                    "plan": {},
                    "session": {"configOptions": {"boolean": {}}},
                },
            },
            config.acp_timeout,
        )
        if initialized["protocolVersion"] != 1:
            raise ValueError("外部 Agent 未协商 ACP v1")
        raw_auth_methods = initialized.get("authMethods")
        self.auth_methods = (
            [item for item in raw_auth_methods if isinstance(item, dict)] if isinstance(raw_auth_methods, list) else []
        )
        capabilities = initialized.get("agentCapabilities")
        self.capabilities = capabilities if isinstance(capabilities, dict) else {}
        mcp_caps = self.capabilities.get("mcpCapabilities")
        if not (isinstance(mcp_caps, dict) and mcp_caps.get("http") is True):
            if config.acp_remote_cwd:
                raise ValueError(
                    "外部 Agent 未声明 HTTP MCP 能力，且已配置远程工作目录，无法使用本机 stdio MCP 桥接挂载麦麦工具"
                )
            logger.info("外部 Agent 未声明 HTTP MCP 能力，将自动启用本机 stdio↔HTTP MCP 桥接挂载麦麦工具")
        return self.capabilities

    async def open_session_with_seq(
        self,
        cwd: str,
        mount: Dict[str, Any],
        session_id: Optional[str],
        timeout: Optional[float],
        *,
        resume_method: str = "resume",
        on_response: Optional[Callable[[int, Any], None]] = None,
    ) -> Tuple[Dict[str, Any], int]:
        effective_mount = (
            build_mcp_server_mount(self.capabilities, mount, remote_cwd=self._remote_cwd_configured)
            if mount.get("type") == "http"
            else mount
        )
        params: Dict[str, Any] = {"cwd": str(cwd), "mcpServers": [effective_mount]}
        if session_id:
            params["sessionId"] = session_id
            method = "session/load" if resume_method == "load" else "session/resume"
        else:
            method = "session/new"
        if (
            type(self).request is ACPConnection.request
            and getattr(self.request, "__func__", None) is ACPConnection.request
        ):
            return await self.request_with_seq(method, params, timeout, on_response=on_response)
        return await self.request(method, params, timeout), 0

    async def open_session(
        self,
        cwd: str,
        mount: Dict[str, Any],
        session_id: Optional[str],
        timeout: Optional[float],
        *,
        resume_method: str = "resume",
    ) -> Dict[str, Any]:
        result, _resp_seq = await self.open_session_with_seq(
            cwd,
            mount,
            session_id,
            timeout,
            resume_method=resume_method,
        )
        return result

    async def select_model_with_seq(
        self,
        config: AgentConfig,
        session: Dict[str, Any],
        session_id: str,
        *,
        on_response: Optional[Callable[[int, Any], None]] = None,
    ) -> Tuple[Optional[Dict[str, Any]], int]:
        if not config.acp_model:
            return None, 0
        config_options = session.get("configOptions") or []
        model_option = next(
            (
                option
                for option in config_options
                if isinstance(option, dict) and (option.get("category") == "model" or option.get("id") == "model")
            ),
            None,
        )
        if model_option is None or not isinstance(model_option.get("id"), str):
            raise ValueError("外部 Agent 未提供 model 配置选项")
        req_params = {
            "sessionId": session_id,
            "configId": model_option["id"],
            "value": config.acp_model,
        }
        if (
            type(self).request is ACPConnection.request
            and getattr(self.request, "__func__", None) is ACPConnection.request
        ):
            result, resp_seq = await self.request_with_seq(
                "session/set_config_option",
                req_params,
                config.acp_timeout,
                on_response=on_response,
            )
            return (result if isinstance(result, dict) else None), resp_seq
        result = await self.request("session/set_config_option", req_params, config.acp_timeout)
        return (result if isinstance(result, dict) else None), 0

    async def select_model(
        self,
        config: AgentConfig,
        session: Dict[str, Any],
        session_id: str,
    ) -> Optional[Dict[str, Any]]:
        result, _resp_seq = await self.select_model_with_seq(config, session, session_id)
        return result

    async def start(self, command: str, args: List[str], cwd: str, env: Dict[str, str]) -> None:
        process_env = {**os.environ, **env}
        executable = await asyncio.to_thread(shutil.which, command, path=process_env.get("PATH"))
        if executable is None:
            raise FileNotFoundError(f"找不到 ACP 启动程序：{command}")
        if os.name == "nt":
            win_job: Optional[_WindowsProcessJob] = None
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0
            )
            candidate_job = _WindowsProcessJob()
            if candidate_job.create():
                win_job = candidate_job
                creationflags |= _WIN_CREATE_SUSPENDED
            try:
                self.process = await asyncio.create_subprocess_exec(
                    executable,
                    *args,
                    cwd=cwd,
                    env=process_env,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    limit=16 * 1024 * 1024,
                    creationflags=creationflags,
                )
                self._process_pid = self.process.pid
                self._process_pgid = None
                if win_job is not None and self._process_pid is not None:
                    attached = win_job.attach(self._process_pid)
                    if attached:
                        if win_job.resume_process_threads(self._process_pid):
                            self._win_job = win_job
                        else:
                            win_job.close()
                            raise OSError(f"无法恢复已挂起的 ACP 子进程主线程: pid={self._process_pid}")
                    else:
                        win_job.close()
                        if not win_job.resume_process_threads(self._process_pid):
                            win_job.terminate_process(self._process_pid)
                            raise OSError(f"无法恢复未绑定 Job 的 ACP 子进程主线程: pid={self._process_pid}")
            except BaseException:
                if win_job is not None and self._win_job is None:
                    win_job.close()
                raise
        else:
            self.process = await asyncio.create_subprocess_exec(
                executable,
                *args,
                cwd=cwd,
                env=process_env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=16 * 1024 * 1024,
                start_new_session=True,
            )
            self._process_pid = self.process.pid
            self._process_pgid = self.process.pid
        self.stdout, self.stdin = self.process.stdout, self.process.stdin
        self._reader = asyncio.create_task(self._read_loop(), name="agent.acp.read")
        self._stderr = asyncio.create_task(self._read_errors(), name="agent.acp.stderr")

    async def connect_desktop(self, manifest_path: Path, timeout: float) -> None:
        """连接到正在运行的 dsh Desktop 本机桥接端口；只建协议连接，不托管桌面进程。"""
        if not manifest_path.exists():
            raise FileNotFoundError(
                f"未找到 dsh Desktop 桥接文件：{manifest_path}；请先在 Desktop 安装并启用 dsh-maibot-bridge 插件。"
            )
        try:
            manifest = await asyncio.to_thread(lambda: json.loads(manifest_path.read_text(encoding="utf-8")))
        except (OSError, ValueError) as exc:
            raise ValueError(f"无法读取 dsh Desktop 桥接文件：{manifest_path}") from exc
        if not isinstance(manifest, dict):
            raise ValueError(f"dsh Desktop 桥接文件格式无效：{manifest_path}")
        if manifest.get("version") != 1:
            raise ValueError(f"不支持的 dsh Desktop 桥接协议版本：{manifest.get('version')}")
        host, port, token = manifest.get("host"), manifest.get("port"), manifest.get("token")
        if host != "127.0.0.1" or isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise ValueError(f"dsh Desktop 桥接地址必须是本机端口：{manifest_path}")
        if not isinstance(token, str) or not token:
            raise ValueError(f"dsh Desktop 桥接文件缺少令牌：{manifest_path}")
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port, limit=16 * 1024 * 1024),
                timeout,
            )
        except OSError as exc:
            raise ConnectionError(
                f"无法连接 dsh Desktop 桥接端口 {host}:{port}，请确认 Desktop 已启动并启用 dsh-maibot-bridge 插件。"
            ) from exc
        try:
            writer.write((json.dumps({"token": token}, ensure_ascii=False) + "\n").encode("utf-8"))
            await asyncio.wait_for(writer.drain(), timeout)
            line = await asyncio.wait_for(reader.readline(), timeout)
            if not line:
                raise ConnectionError("dsh Desktop 桥接拒绝了连接，请重启 Desktop 后重试。")
            reply = json.loads(line)
            if not isinstance(reply, dict) or (reply.get("authenticated") is not True and reply.get("ok") is not True):
                err_msg = reply.get("error", "未知错误") if isinstance(reply, dict) else "未知错误"
                raise PermissionError(f"dsh Desktop 桥接鉴权失败：{err_msg}")
        except BaseException:
            writer.close()
            await writer.wait_closed()
            raise
        self.stdout, self.stdin = reader, writer
        self._reader = asyncio.create_task(self._read_loop(), name="agent.acp.desktop.read")

    def _fail_transport(self, exc: Exception) -> None:
        if self.failure is None:
            self.failure = exc
        if self.stdin is not None:
            with contextlib.suppress(Exception):
                self.stdin.close()
        for future in list(self._pending.values()):
            if not future.done():
                future.set_exception(self.failure)

    async def send(
        self,
        payload: Dict[str, Any],
        *,
        timeout: Optional[float] = None,
        drain_timeout: Optional[float] = None,
        before_write: Optional[Callable[[], Optional[Dict[str, Any]]]] = None,
    ) -> None:
        if self.stdin is None or self._closing:
            raise RuntimeError("ACP 连接未启动或正在关闭")
        if self.failure is not None:
            raise self.failure

        if timeout is None or not math.isfinite(timeout):
            effective_timeout = self._write_timeout
        elif timeout <= 0:
            raise ACPWriteTimeoutError("ACP 写入超时")
        else:
            effective_timeout = timeout

        separate_drain_budget: Optional[float] = None
        if drain_timeout is not None:
            if not math.isfinite(drain_timeout):
                separate_drain_budget = self._write_timeout
            elif drain_timeout <= 0:
                raise ACPWriteTimeoutError("ACP 写后排空预算不足")
            else:
                separate_drain_budget = drain_timeout

        loop = asyncio.get_running_loop()
        deadline = loop.time() + effective_timeout
        # 区分取得写锁前的排队超时与写出字节后的背压超时：未写出任何字节时不使共享传输失效。
        try:
            await asyncio.wait_for(self._write_lock.acquire(), max(0.0, deadline - loop.time()))
        except asyncio.TimeoutError:
            raise ACPWriteTimeoutError("ACP 写入锁等待超时") from None

        try:
            if self.stdin is None or self._closing:
                raise RuntimeError("ACP 连接未启动或正在关闭")
            if self.failure is not None:
                raise self.failure
            effective_payload = before_write() if before_write is not None else payload
            if effective_payload is None:
                return
            data = (json.dumps(effective_payload, ensure_ascii=False) + "\n").encode("utf-8")
            if separate_drain_budget is not None:
                drain_remaining = separate_drain_budget
            else:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise ACPWriteTimeoutError("ACP 写入截止时间已到")
                drain_remaining = remaining
            self.stdin.write(data)
            if separate_drain_budget is None:
                drain_remaining = max(0.0, deadline - loop.time())
            try:
                await asyncio.wait_for(self.stdin.drain(), drain_remaining)
            except asyncio.TimeoutError:
                err = ACPWriteTimeoutError("ACP stdin 写入超时，对端可能已停止读取管道")
                self._fail_transport(err)
                raise err from None
        finally:
            self._write_lock.release()

    async def request_with_seq(
        self,
        method: str,
        params: Dict[str, Any],
        timeout: Optional[float] = None,
        *,
        on_response: Optional[Callable[[int, Any], None]] = None,
    ) -> Tuple[Any, int]:
        self._sequence += 1
        request_id = self._sequence
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        if on_response is not None:
            self._pending_response_hooks[request_id] = on_response
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout if timeout is not None else None
        try:
            if deadline is not None:
                remaining_send = deadline - loop.time()
                if remaining_send <= 0:
                    raise asyncio.TimeoutError()
                send_timeout = min(self._write_timeout, remaining_send)
            else:
                send_timeout = self._write_timeout
            await self.send(
                {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params},
                timeout=send_timeout,
            )
            if deadline is None:
                result = await future
            else:
                remaining = max(0.0, deadline - loop.time())
                result = await asyncio.wait_for(future, remaining)
            return result, self._pending_response_seq.pop(request_id, 0)
        finally:
            self._pending.pop(request_id, None)
            self._pending_response_seq.pop(request_id, None)
            self._pending_response_hooks.pop(request_id, None)
            if future.done() and not future.cancelled():
                _ = future.exception()

    async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
        result, _resp_seq = await self.request_with_seq(method, params, timeout)
        return result

    async def notify(self, method: str, params: Dict[str, Any], *, timeout: Optional[float] = None) -> None:
        await self.send({"jsonrpc": "2.0", "method": method, "params": params}, timeout=timeout)

    def _record_stderr_line(self, raw_line: bytes) -> None:
        try:
            text = sanitize_acp_stderr(raw_line.decode("utf-8", errors="replace").rstrip())
        except Exception:
            text = _STDERR_REDACTED_TRUNCATED_STRUCTURED
        if text:
            self._errors.append(text)
            logger.warning("ACP stderr: %s", text)

    def _record_oversized_stderr_line(self) -> None:
        self._errors.append(_STDERR_OVERSIZED_LINE_NOTICE)
        logger.warning("ACP stderr: %s", _STDERR_OVERSIZED_LINE_NOTICE)

    async def _read_errors(self) -> None:
        assert self.process is not None and self.process.stderr is not None
        stderr = self.process.stderr
        buf = bytearray()
        dropping_oversized = False
        try:
            # 按块读取并自行分行：避免单条超限（如 >16 MiB）日志触发 StreamReader.readline() 的 ValueError，
            # 同时在读取层直接丢弃超限整行（含尾部潜在凭据）并继续排空后续日志。
            while chunk := await stderr.read(_STDERR_READ_CHUNK_BYTES):
                pos = 0
                total = len(chunk)
                while pos < total:
                    nl = chunk.find(b"\n", pos)
                    if dropping_oversized:
                        if nl == -1:
                            pos = total
                        else:
                            self._record_oversized_stderr_line()
                            dropping_oversized = False
                            pos = nl + 1
                        continue
                    if nl == -1:
                        remaining = total - pos
                        if len(buf) + remaining > _MAX_STDERR_RAW_LINE_BYTES:
                            buf.clear()
                            dropping_oversized = True
                        else:
                            buf.extend(chunk[pos:total])
                        pos = total
                        continue
                    seg_len = nl - pos
                    if len(buf) + seg_len > _MAX_STDERR_RAW_LINE_BYTES:
                        buf.clear()
                        self._record_oversized_stderr_line()
                    elif buf:
                        buf.extend(chunk[pos:nl])
                        self._record_stderr_line(bytes(buf))
                        buf.clear()
                    else:
                        self._record_stderr_line(chunk[pos:nl])
                    pos = nl + 1
            if dropping_oversized:
                self._record_oversized_stderr_line()
            elif buf:
                self._record_stderr_line(bytes(buf))
                buf.clear()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("ACP stderr 读取任务异常中止", exc_info=True)

    async def _read_loop(self) -> None:
        assert self.stdout is not None
        try:
            while line := await self.stdout.readline():
                try:
                    message = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise ValueError("ACP stdout 包含非协议输出，请使用 ACP/stdio 模式并将日志写入 stderr") from exc
                if message.get("jsonrpc") != "2.0":
                    raise ValueError("ACP stdout 必须仅包含 JSON-RPC 2.0 消息")
                self._inbound_seq += 1
                msg_seq = self._inbound_seq
                if "method" in message:
                    if message["method"] == "session/update":
                        self._active_update_seq = msg_seq
                        try:
                            await self.update(message["params"])
                        finally:
                            self._active_update_seq = 0
                    elif "id" in message:
                        # 收到权限请求当下即同步捕获回合令牌守卫与投递失败回调，杜绝 create_task 调度间隙回合已切换。
                        captured_guard: Optional[Callable[[Dict[str, Any]], bool]] = None
                        captured_delivery_failed: Optional[Callable[[str], Awaitable[None]]] = None
                        if message["method"] == "session/request_permission" and isinstance(
                            message.get("params"), dict
                        ):
                            if self.permission_guard is not None:
                                captured_guard = self.permission_guard(message["params"])
                            if self.permission_delivery_failure_factory is not None:
                                captured_delivery_failed = self.permission_delivery_failure_factory(message["params"])
                        # 服务端请求（尤其是人工审批权限）必须异步派发，防止阻塞读循环导致并发会话卡死。
                        req_task = asyncio.create_task(
                            self._server_request(
                                message,
                                permission_guard=captured_guard,
                                permission_delivery_failed=captured_delivery_failed,
                            ),
                            name=f"agent.acp.server.{message['id']}",
                        )
                        self._server_tasks.add(req_task)
                        req_task.add_done_callback(self._server_tasks.discard)
                elif message.get("id") in self._pending:
                    req_id = message["id"]
                    future = self._pending[req_id]
                    hook = self._pending_response_hooks.pop(req_id, None)
                    if not future.done():
                        self._pending_response_seq[req_id] = msg_seq
                        if "error" in message:
                            future.set_exception(ACPRequestError(message["error"], auth_methods=self.auth_methods))
                        else:
                            if hook is not None:
                                try:
                                    hook(msg_seq, message["result"])
                                except Exception:
                                    logger.warning("ACP 响应同步回调执行异常: req_id=%s", req_id, exc_info=True)
                            future.set_result(message["result"])
            raise ConnectionError("ACP 连接已关闭\n" + "\n".join(self._errors))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.failure = exc
        finally:
            for req_task in list(self._server_tasks):
                req_task.cancel()
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(self.failure or ConnectionError("ACP 连接已关闭"))

    async def _server_request(
        self,
        message: Dict[str, Any],
        *,
        permission_guard: Optional[Callable[[Dict[str, Any]], bool]] = None,
        permission_delivery_failed: Optional[Callable[[str], Awaitable[None]]] = None,
    ) -> None:
        response: Dict[str, Any] = {"jsonrpc": "2.0", "id": message["id"]}
        before_write: Optional[Callable[[], Optional[Dict[str, Any]]]] = None
        is_permission = message["method"] == "session/request_permission"
        perm_session_id = ""
        use_native_send = (
            type(self).send is ACPConnection.send
            and getattr(self.send, "__func__", None) is ACPConnection.send
        )
        if is_permission:
            params = message.get("params") or {}
            if isinstance(params, dict):
                perm_session_id = str(params.get("sessionId") or "").strip()
            if permission_guard is None and self.permission_guard is not None and isinstance(params, dict):
                permission_guard = self.permission_guard(params)
            if (
                permission_delivery_failed is None
                and self.permission_delivery_failure_factory is not None
                and isinstance(params, dict)
            ):
                permission_delivery_failed = self.permission_delivery_failure_factory(params)
            if self.permission_handler is not None:
                try:
                    response["result"] = await self.permission_handler(params)
                except asyncio.CancelledError:
                    if not self._closing and self.failure is None:
                        response["result"] = {"outcome": {"outcome": "cancelled"}}
                        with contextlib.suppress(Exception):
                            if use_native_send:
                                await self.send(response, timeout=1.0, drain_timeout=1.0)
                            else:
                                await self.send(response, timeout=1.0)
                    return
                except Exception:
                    logger.warning("ACP 权限审批处理异常，已按取消返回", exc_info=True)
                    response["result"] = {"outcome": {"outcome": "cancelled"}}
                can_send = self.permission_can_send
                if permission_guard is not None or (can_send is not None and isinstance(params, dict)):

                    def _guarded_payload() -> Dict[str, Any]:
                        allowed = (
                            permission_guard(response["result"])
                            if permission_guard is not None
                            else bool(can_send is None or can_send(params, response["result"]))
                        )
                        if not allowed:
                            return {
                                "jsonrpc": "2.0",
                                "id": message["id"],
                                "result": {"outcome": {"outcome": "cancelled"}},
                            }
                        return response

                    before_write = _guarded_payload
            else:
                # 无审批处理器时（例如外接 Planner）严格保持单次授权语义，不创建外部持久授权。
                raw_options = params.get("options") if isinstance(params, dict) else []
                options = [opt for opt in raw_options if isinstance(opt, dict)] if isinstance(raw_options, list) else []
                response["result"] = pick_permission_option(options, "allow_once")
        else:
            response["error"] = {"code": -32601, "message": "客户端未提供此能力：" + str(message["method"])}
        if not is_permission:
            with contextlib.suppress(ConnectionError, RuntimeError, TimeoutError):
                await self.send(response, timeout=2.0)
            return

        # 审批回执将“写锁等待预算”与“写后 drain 预算”解耦：
        # 锁等待超时（未写字节）时在总预算内分片重试并复核写前守卫；取得写锁后独立保证完整 drain 预算，
        # 一旦写入若发生真实写后背压超时则 _fail_transport 且绝不重发；若锁等待耗尽总预算则仅通知受影响回合中止。
        loop = asyncio.get_running_loop()
        slice_budget = max(0.01, self._permission_send_slice_timeout)
        total_budget = max(slice_budget, self._permission_send_total_timeout)
        drain_budget = self._permission_send_drain_timeout
        deadline = loop.time() + total_budget
        delivered = False
        last_timeout_err: Optional[ACPWriteTimeoutError] = None
        while not self._closing and self.failure is None:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            if use_native_send and (not math.isfinite(drain_budget) or drain_budget <= 0):
                last_timeout_err = ACPWriteTimeoutError("ACP 审批回执写后排空预算不足")
                break
            attempt_timeout = min(slice_budget, remaining)
            try:
                if use_native_send:
                    await self.send(
                        response,
                        timeout=attempt_timeout,
                        drain_timeout=drain_budget,
                        before_write=before_write,
                    )
                else:
                    payload_to_send = before_write() if before_write is not None else response
                    if payload_to_send is None:
                        delivered = True
                        break
                    await self.send(payload_to_send, timeout=attempt_timeout)
                delivered = True
                break
            except ACPWriteTimeoutError as exc:
                last_timeout_err = exc
                if self.failure is not None or self._closing:
                    break
            except (ConnectionError, RuntimeError, TimeoutError):
                break

        if not delivered and last_timeout_err is not None and not self._closing and self.failure is None:
            reason = "审批回执等待 ACP 写锁超时未能送达，已中止受影响回合"
            logger.warning("%s: session=%s", reason, perm_session_id or "<unknown>")
            if permission_delivery_failed is not None:
                with contextlib.suppress(Exception):
                    await permission_delivery_failed(reason)
            elif self.permission_delivery_failed is not None and perm_session_id:
                with contextlib.suppress(Exception):
                    await self.permission_delivery_failed(perm_session_id, reason)
            else:
                self._fail_transport(last_timeout_err)

    async def close(self, timeout: float) -> None:
        self._closing = True
        for req_task in list(self._server_tasks):
            req_task.cancel()
        # 先关闭写入管道以立即打断潜在的写背压阻塞并向子进程发送 EOF，再限时等待服务端请求任务退出。
        if self.stdin is not None:
            with contextlib.suppress(Exception):
                self.stdin.close()
            if self.process is None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(self.stdin.wait_closed(), min(max(timeout, 0.2), 1.0))
        if self._server_tasks:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(
                    asyncio.gather(*list(self._server_tasks), return_exceptions=True),
                    min(max(timeout, 0.2), 1.0),
                )
            self._server_tasks.clear()
        if self.process is not None:
            if self.process.returncode is None:
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self.process.wait(), timeout)
            if os.name == "nt":
                job_cleaned = False
                if self._win_job is not None:
                    # 先终止 Job 进程树再关闭句柄并校验返回值；若任一步失败立即回退 taskkill。
                    job_cleaned = self._win_job.close()
                    self._win_job = None
                if not job_cleaned and self._process_pid is not None:
                    with contextlib.suppress(OSError, asyncio.TimeoutError):
                        killer = await asyncio.create_subprocess_exec(
                            "taskkill",
                            "/PID",
                            str(self._process_pid),
                            "/T",
                            "/F",
                            stdout=asyncio.subprocess.DEVNULL,
                            stderr=asyncio.subprocess.DEVNULL,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                        )
                        rc = await asyncio.wait_for(killer.wait(), min(max(timeout, 2.0), 5.0))
                        if rc not in (0, 128):
                            logger.warning("taskkill 清理 ACP 进程树返回非零状态: pid=%s rc=%s", self._process_pid, rc)
            elif self._process_pgid is not None:
                import signal

                pgid = self._process_pgid
                group_alive = False
                killpg_failed = False
                try:
                    # 无论父进程是否已提前退出，均按启动时记录的进程组清理可能残留的 MCP 后代进程。
                    os.killpg(pgid, signal.SIGTERM)
                    group_alive = True
                except ProcessLookupError:
                    group_alive = False
                except (PermissionError, OSError):
                    group_alive = False
                    killpg_failed = True
                if group_alive:
                    if self.process.returncode is None:
                        with contextlib.suppress(asyncio.TimeoutError):
                            await asyncio.wait_for(self.process.wait(), min(max(timeout, 0.1), 1.5))
                    else:
                        # 父进程已退但子进程组仍在，短暂宽限后再检查组是否清空。
                        await asyncio.sleep(min(max(timeout, 0.05), 0.3))
                    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                        os.killpg(pgid, signal.SIGKILL)
                if (killpg_failed or self.process.returncode is None) and self.process.returncode is None:
                    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                        self.process.terminate()
                    with contextlib.suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(self.process.wait(), min(max(timeout, 0.1), 1.0))
                    if self.process.returncode is None:
                        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                            self.process.kill()
            if self.process.returncode is None:
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self.process.wait(), max(timeout, 2.0))
        for task in (self._reader, self._stderr):
            if task is not None:
                task.cancel()
                try:
                    await asyncio.wait_for(task, min(max(timeout, 0.2), 1.0))
                except (asyncio.CancelledError, asyncio.TimeoutError):
                    pass
                except Exception:
                    logger.warning("ACP 后台读取任务关闭时返回异常", exc_info=True)
        if self.process is not None and self.process.returncode is None:
            raise RuntimeError(f"ACP 子进程退出未确认: pid={self._process_pid}")
