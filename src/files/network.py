"""只从适配器解析的 HTTP 地址流式下载，并在实际连接时校验 DNS。"""

from collections.abc import AsyncGenerator
from typing import Any, AsyncIterator, List, Optional, Sequence, Set, Tuple, cast
from urllib.parse import quote

from aiohttp import ClientRequest, ClientResponse, ClientSession, ClientTimeout, TCPConnector
from aiohttp.abc import ResolveResult
from aiohttp.client_proto import ResponseHandler
from aiohttp.connector import Connection
from aiohttp.helpers import is_ip_address
from aiohttp.resolver import ThreadedResolver
from yarl import URL

import asyncio
import contextlib
import ipaddress
import math
import re
import socket
import zlib

_CHUNK_SIZE = 256 * 1024
_DECOMPRESS_INPUT_SLICE = 1024
_DECOMPRESS_YIELD_STEPS = 8
_MAX_REDIRECTS = 3
_DOWNLOAD_HEADERS = {"Accept-Encoding": "identity"}
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_URI_SCHEME = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*):")
_PERCENT_ESCAPE = re.compile(r"(%[0-9A-Fa-f]{2})")
_NON_ZERO_BYTE = re.compile(rb"[^\x00]")
_SAFE_PATH_CHARS = "/:@!$&'()*+,;=-._~"
_SAFE_QUERY_CHARS = "/?:@!$&'()*+,;=-._~"


def public_address(host: str) -> bool:
    address = ipaddress.ip_address(host)
    if isinstance(address, ipaddress.IPv6Address):
        if address.scope_id is not None or address.is_site_local:
            return False
        if address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        elif address.sixtofour is not None or address.teredo is not None:
            return False
    return (
        address.is_global
        and not address.is_private
        and not address.is_loopback
        and not address.is_link_local
        and not address.is_multicast
        and not address.is_reserved
        and not address.is_unspecified
    )


def _has_control_or_space(value: str) -> bool:
    return any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in value)


def _encode_preserving_percent(text: str, safe: str) -> str:
    """原样保留既有 %XX 百分号转义（含大小写与编码斜杠），仅编码未转义字符。"""
    parts = _PERCENT_ESCAPE.split(text)
    return "".join(part if idx % 2 == 1 else quote(part, safe=safe) for idx, part in enumerate(parts))


def _remove_dot_segments(path: str) -> str:
    """RFC 3986 §5.2.4 规范化字面点段，不解码既有 %XX 转义。"""
    if not path:
        return ""
    output: List[str] = []
    buf = path
    while buf:
        if buf.startswith("../"):
            buf = buf[3:]
        elif buf.startswith("./"):
            buf = buf[2:]
        elif buf.startswith("/./"):
            buf = "/" + buf[3:]
        elif buf == "/.":
            buf = "/"
        elif buf.startswith("/../"):
            buf = "/" + buf[4:]
            if output:
                output.pop()
        elif buf == "/..":
            buf = "/"
            if output:
                output.pop()
        elif buf in (".", ".."):
            buf = ""
        else:
            start = 1 if buf.startswith("/") else 0
            next_slash = buf.find("/", start)
            if next_slash == -1:
                output.append(buf)
                buf = ""
            else:
                output.append(buf[:next_slash])
                buf = buf[next_slash:]
    return "".join(output)


def _split_scheme_authority_tail(url: str) -> Optional[Tuple[str, str, str]]:
    match = _URI_SCHEME.match(url)
    if match is None:
        return None
    scheme = match.group(1).lower()
    after_scheme = url[match.end() :]
    if not after_scheme.startswith("//"):
        return None
    rest = after_scheme[2:]
    end = len(rest)
    for marker in ("/", "?", "#"):
        idx = rest.find(marker)
        if idx != -1 and idx < end:
            end = idx
    return scheme, rest[:end], rest[end:]


def _parse_legacy_ipv4(host: str) -> Optional[ipaddress.IPv4Address]:
    """解析非规范 IPv4 写法（如 127.1、2130706433、0177.0.0.1、0x7f000001、127.0.0.1.）。"""
    bare = host[:-1] if host.endswith(".") else host
    if not bare:
        return None
    parts = bare.split(".")
    if len(parts) > 4 or any(not part for part in parts):
        return None
    numbers: List[int] = []
    for part in parts:
        lower = part.lower()
        try:
            if lower.startswith("0x"):
                if len(lower) == 2:
                    return None
                value = int(lower[2:], 16)
            elif len(lower) > 1 and lower.startswith("0"):
                value = int(lower[1:], 8)
            else:
                value = int(lower, 10)
        except ValueError:
            return None
        if value < 0:
            return None
        numbers.append(value)
    if any(num > 255 for num in numbers[:-1]):
        return None
    if numbers[-1] >= 256 ** (5 - len(numbers)):
        return None
    addr_int = numbers[-1]
    for idx, num in enumerate(numbers[:-1]):
        addr_int += num * (256 ** (3 - idx))
    return ipaddress.IPv4Address(addr_int)


class _EmptyQueryURLProxy:
    """在 aiohttp 序列化请求行时保留显式空查询末尾的 '?'（yarl.URL 会丢弃空查询分隔符）。"""

    def __init__(self, url: URL) -> None:
        self._url = url

    @property
    def raw_path_qs(self) -> str:
        return f"{self._url.raw_path_qs}?"

    def __str__(self) -> str:
        return f"{self._url}?"

    def __getattr__(self, name: str) -> Any:
        return getattr(self._url, name)


class _EmptyQueryClientRequest(ClientRequest):
    async def send(self, conn: Connection) -> ClientResponse:
        original_url = self.url
        self.url = cast(URL, _EmptyQueryURLProxy(original_url))
        try:
            return await super().send(conn)
        finally:
            self.url = original_url


def _parse_http_url(url: str) -> Tuple[URL, bool]:
    """用 yarl.URL 规范化主机与端口，并按 encoded=True 原样保留签名百分号转义与显式空查询标记。"""
    if not isinstance(url, str) or not url or _has_control_or_space(url):
        raise ValueError("附件下载只接受不含凭证的 HTTP(S) 地址")
    split = _split_scheme_authority_tail(url)
    if split is None:
        raise ValueError("附件下载只接受不含凭证的 HTTP(S) 地址")
    scheme, raw_authority, tail = split
    # yarl 会静默丢弃空 userinfo（如 http://@127.0.0.1/），必须在解析前拦截原始 @ 与反斜杠。
    if scheme not in ("http", "https") or not raw_authority or "@" in raw_authority or "\\" in raw_authority:
        raise ValueError("附件下载只接受不含凭证的 HTTP(S) 地址")
    try:
        origin_url = URL(f"{scheme}://{raw_authority}")
        port = origin_url.port
    except ValueError as exc:
        raise ValueError("附件下载只接受不含凭证的 HTTP(S) 地址") from exc
    if (
        not origin_url.is_absolute()
        or origin_url.scheme not in ("http", "https")
        or not origin_url.raw_host
        or not origin_url.host
        or origin_url.raw_user is not None
        or origin_url.raw_password is not None
        or port is None
        or not (1 <= port <= 65535)
    ):
        raise ValueError("附件下载只接受不含凭证的 HTTP(S) 地址")
    # 拒绝主机名百分号编码、IPv6 zone ID，以及会与 aiohttp 连接器解析分歧的连续点/前导点。
    if (
        "%" in origin_url.raw_host
        or "%" in origin_url.host
        or ".." in origin_url.raw_host
        or origin_url.raw_host.startswith(".")
    ):
        raise ValueError("附件下载只接受不含凭证的 HTTP(S) 地址")

    path_and_query = tail.split("#", 1)[0]
    raw_path, has_query, raw_query = path_and_query.partition("?")
    encoded_path = _encode_preserving_percent(raw_path, _SAFE_PATH_CHARS)
    encoded_url = f"{origin_url.scheme}://{origin_url.raw_authority}{encoded_path}"
    has_empty_query = bool(has_query) and not raw_query
    if has_query and raw_query:
        encoded_query = _encode_preserving_percent(raw_query, _SAFE_QUERY_CHARS)
        encoded_url = f"{encoded_url}?{encoded_query}"
    try:
        return URL(encoded_url, encoded=True), has_empty_query
    except ValueError as exc:
        raise ValueError("附件下载只接受不含凭证的 HTTP(S) 地址") from exc


def _normalize_trusted_origins(trusted_origins: Sequence[str]) -> Set[Tuple[str, str, int]]:
    normalized: Set[Tuple[str, str, int]] = set()
    for raw in trusted_origins:
        candidate = raw.strip()
        if not candidate or _has_control_or_space(candidate):
            continue
        split = _split_scheme_authority_tail(candidate)
        if split is None:
            continue
        _, _, tail = split
        # 必须在任何规范化前校验原始配置，只接受纯 origin（可选末尾单个斜杠），禁止路径/点段/查询/片段。
        if tail not in ("", "/"):
            continue
        try:
            parsed, _ = _parse_http_url(candidate)
        except ValueError:
            continue
        if parsed.raw_host is not None and parsed.port is not None:
            normalized.add((parsed.scheme, parsed.raw_host.lower(), parsed.port))
    return normalized


def _parse_and_validate_url(url: str, trusted_origins: Sequence[str]) -> Tuple[URL, bool, bool]:
    parsed, has_empty_query = _parse_http_url(url)
    raw_host = parsed.raw_host
    port = parsed.port
    if raw_host is None or port is None:
        raise ValueError("附件下载只接受不含凭证的 HTTP(S) 地址")
    host_lower = raw_host.lower()
    trusted = (parsed.scheme, host_lower, port) in _normalize_trusted_origins(trusted_origins)

    try:
        address = ipaddress.ip_address(host_lower)
    except ValueError:
        legacy_ipv4 = _parse_legacy_ipv4(host_lower)
        if legacy_ipv4 is not None:
            if not trusted and not public_address(str(legacy_ipv4)):
                raise PermissionError("附件下载禁止访问内网地址；管理员可配置精确的受信任来源") from None
            raise ValueError("附件下载不接受非规范 IP 地址") from None
        bare_host = host_lower[:-1] if host_lower.endswith(".") else host_lower
        if ":" in bare_host or is_ip_address(bare_host):
            raise ValueError("附件下载不接受非规范 IP 地址") from None
        if not trusted and (bare_host == "localhost" or bare_host.endswith(".localhost")):
            raise PermissionError("附件下载禁止访问内网地址；管理员可配置精确的受信任来源") from None
        return parsed, has_empty_query, trusted

    if not trusted and not public_address(str(address)):
        raise PermissionError("附件下载禁止访问内网地址；管理员可配置精确的受信任来源")
    return parsed, has_empty_query, trusted


def validate_url(url: str, trusted_origins: Sequence[str]) -> bool:
    _, _, trusted = _parse_and_validate_url(url, trusted_origins)
    return trusted


def _merge_relative_path(base_path: str, rel_path: str) -> str:
    if not base_path:
        return "/" + rel_path
    slash = base_path.rfind("/")
    if slash == -1:
        return "/" + rel_path
    return base_path[: slash + 1] + rel_path


def _resolve_redirect_url(base: URL, location: str, *, base_has_empty_query: bool = False) -> str:
    """按 RFC 3986 §5.2.2/§5.2.4 解析重定向目标：统一处理点段与显式空查询，保留签名 %XX 转义。"""
    if not location or _has_control_or_space(location):
        raise ValueError("附件下载重定向目标无效")
    scheme_match = _URI_SCHEME.match(location)
    if scheme_match is not None:
        split = _split_scheme_authority_tail(location)
        if split is None:
            raise ValueError("附件下载重定向目标无效")
        scheme, raw_authority, tail = split
        if scheme not in ("http", "https") or not raw_authority or "@" in raw_authority or "\\" in raw_authority:
            raise ValueError("附件下载重定向目标无效")
        path_and_query = tail.split("#", 1)[0]
        raw_path, has_query, raw_query = path_and_query.partition("?")
        norm_path = _remove_dot_segments(raw_path)
        return f"{scheme}://{raw_authority}{norm_path}" + (f"?{raw_query}" if has_query else "")

    if location.startswith("//"):
        rest = location[2:]
        end = len(rest)
        for marker in ("/", "?", "#"):
            idx = rest.find(marker)
            if idx != -1 and idx < end:
                end = idx
        raw_authority = rest[:end]
        if not raw_authority or "@" in raw_authority or "\\" in raw_authority:
            raise ValueError("附件下载重定向目标无效")
        tail = rest[end:]
        path_and_query = tail.split("#", 1)[0]
        raw_path, has_query, raw_query = path_and_query.partition("?")
        norm_path = _remove_dot_segments(raw_path)
        return f"{base.scheme}://{raw_authority}{norm_path}" + (f"?{raw_query}" if has_query else "")

    path_and_query = location.split("#", 1)[0]
    raw_path, has_query, raw_query = path_and_query.partition("?")
    if not raw_path:
        target_path = base.raw_path
        if has_query:
            target_has_query = True
            target_query = raw_query
        else:
            # 仅片段（如 #frag）重定向沿用原查询（含显式空查询 '?'）。
            base_qs = base.raw_query_string
            target_has_query = bool(base_qs) or base_has_empty_query
            target_query = base_qs
    else:
        merged = raw_path if raw_path.startswith("/") else _merge_relative_path(base.raw_path, raw_path)
        target_path = _remove_dot_segments(merged)
        target_has_query = bool(has_query)
        target_query = raw_query

    encoded_path = _encode_preserving_percent(target_path, _SAFE_PATH_CHARS)
    target = f"{base.scheme}://{base.raw_authority}{encoded_path}"
    if target_has_query:
        encoded_query = _encode_preserving_percent(target_query, _SAFE_QUERY_CHARS)
        target = f"{target}?{encoded_query}"
    return target


def _parse_content_encodings(header_values: Sequence[str]) -> List[str]:
    encodings: List[str] = []
    for header in header_values:
        for token in header.split(","):
            cleaned = token.strip().lower()
            if cleaned and cleaned != "identity":
                encodings.append(cleaned)
    return encodings


class _ResponseDeadlineBudget:
    """按实际网络读取时间扣减响应体预算：本端背压暂停读时冻结倒计时，恢复读后继续扣减，不取消消费端任务。"""

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        response: ClientResponse,
        protocol: Optional[ResponseHandler],
        remaining: float,
    ) -> None:
        self._loop = loop
        self._response = response
        self._protocol = protocol
        self._remaining = max(0.0, remaining)
        self._started_at: Optional[float] = None
        self._handle: Optional[asyncio.TimerHandle] = None
        self._eof_reached = False
        self._timed_out = False
        self._had_pause = False
        self._prev_pause: Any = None
        self._had_resume = False
        self._prev_resume: Any = None

    def _is_reading_paused(self) -> bool:
        if self._protocol is None:
            return False
        transport = self._protocol.transport
        return transport is not None and not transport.is_reading()

    def attach(self) -> None:
        self._response.content.on_eof(self._on_eof)
        if self._protocol is not None:
            protocol = self._protocol
            orig_pause = protocol.pause_reading
            orig_resume = protocol.resume_reading
            self._had_pause = "pause_reading" in protocol.__dict__
            self._prev_pause = protocol.__dict__.get("pause_reading")
            self._had_resume = "resume_reading" in protocol.__dict__
            self._prev_resume = protocol.__dict__.get("resume_reading")

            def _wrapped_pause_reading() -> None:
                orig_pause()
                self._pause()

            def _wrapped_resume_reading(resume_parser: bool = True) -> None:
                orig_resume(resume_parser)
                if not self._response.content.is_eof() and not self._is_reading_paused():
                    self._resume()

            protocol.__dict__["pause_reading"] = _wrapped_pause_reading
            protocol.__dict__["resume_reading"] = _wrapped_resume_reading

        if not self._eof_reached and not self._is_reading_paused():
            self._resume()

    def _pause(self) -> None:
        if self._eof_reached or self._timed_out or self._started_at is None:
            return
        elapsed = max(0.0, self._loop.time() - self._started_at)
        self._remaining = max(0.0, self._remaining - elapsed)
        self._started_at = None
        if self._handle is not None:
            self._handle.cancel()
            self._handle = None
        if self._remaining <= 0.0:
            self._expire()

    def _resume(self) -> None:
        if self._eof_reached or self._timed_out or self._started_at is not None:
            return
        if self._remaining <= 0.0:
            self._expire()
            return
        self._started_at = self._loop.time()
        self._handle = self._loop.call_later(self._remaining, self._on_timeout)

    def _on_eof(self) -> None:
        if self._started_at is not None:
            elapsed = max(0.0, self._loop.time() - self._started_at)
            self._remaining -= elapsed
            self._started_at = None
            if self._remaining < 0.0:
                self._timed_out = True
        self._eof_reached = True
        if self._handle is not None:
            self._handle.cancel()
            self._handle = None

    def _on_timeout(self) -> None:
        self._handle = None
        if self._eof_reached or self._started_at is None:
            return
        elapsed = max(0.0, self._loop.time() - self._started_at)
        self._remaining = max(0.0, self._remaining - elapsed)
        self._started_at = None
        if self._remaining > 0.0:
            self._resume()
            return
        self._expire()

    def _expire(self) -> None:
        self._timed_out = True
        self._started_at = None
        if self._handle is not None:
            self._handle.cancel()
            self._handle = None
        if not self._response.content.is_eof() and self._response.content.exception() is None:
            self._response.content.set_exception(TimeoutError("附件下载超时"))
            self._response.close()

    def check(self) -> None:
        if self._timed_out:
            raise TimeoutError("附件下载超时")
        if not self._eof_reached and self._started_at is not None:
            if self._loop.time() - self._started_at >= self._remaining:
                self._expire()
                raise TimeoutError("附件下载超时")

    def detach(self) -> None:
        if self._handle is not None:
            self._handle.cancel()
            self._handle = None
        if self._protocol is not None:
            if self._had_pause:
                self._protocol.__dict__["pause_reading"] = self._prev_pause
            else:
                self._protocol.__dict__.pop("pause_reading", None)
            if self._had_resume:
                self._protocol.__dict__["resume_reading"] = self._prev_resume
            else:
                self._protocol.__dict__.pop("resume_reading", None)


async def _stream_response_with_deadline(
    response: ClientResponse,
    deadline: float,
) -> AsyncGenerator[bytes, None]:
    """在响应流维度按活跃网络预算校验截止时间：放行按时到达的数据，拒绝迟到字节，且不取消消费端任务。"""
    loop = asyncio.get_running_loop()
    if response.content.is_eof():
        if loop.time() > deadline:
            raise TimeoutError("附件下载超时")
        async for chunk in response.content.iter_chunked(_CHUNK_SIZE):
            yield chunk
        return

    remaining = deadline - loop.time()
    if remaining <= 0.0:
        response.close()
        raise TimeoutError("附件下载超时")

    connection = response.connection
    protocol = connection.protocol if connection is not None else None
    budget = _ResponseDeadlineBudget(loop, response, protocol, remaining)
    budget.attach()
    try:
        async for chunk in response.content.iter_chunked(_CHUNK_SIZE):
            budget.check()
            yield chunk
        budget.check()
    finally:
        budget.detach()


async def _iter_decompressed_chunks(raw_chunks: AsyncIterator[bytes], encoding: str) -> AsyncIterator[bytes]:
    """按固定输入切片与输出上限流式解压 gzip/deflate，并定期让出事件循环调度。"""
    is_gzip = encoding in ("gzip", "x-gzip")
    wbits = 16 + zlib.MAX_WBITS if is_gzip else zlib.MAX_WBITS
    decompressor = zlib.decompressobj(wbits)
    deflate_fallback_allowed = not is_gzip
    initial_buffer = bytearray()
    decompress_steps = 0

    try:
        async for wire_chunk in raw_chunks:
            if not wire_chunk:
                continue
            view = memoryview(wire_chunk)
            offset = 0
            while offset < len(view):
                if decompressor.eof:
                    if is_gzip:
                        if view[offset] == 0:
                            match = _NON_ZERO_BYTE.search(view, offset)
                            if match is None:
                                decompress_steps += 1
                                if decompress_steps >= _DECOMPRESS_YIELD_STEPS:
                                    decompress_steps = 0
                                    await asyncio.sleep(0)
                                break
                            offset = match.start()
                        decompressor = zlib.decompressobj(wbits)
                    else:
                        raise ValueError("附件压缩响应包含多余尾部数据")
                slice_end = min(offset + _DECOMPRESS_INPUT_SLICE, len(view))
                chunk_in = view[offset:slice_end]
                try:
                    piece = decompressor.decompress(chunk_in, _CHUNK_SIZE)
                except zlib.error:
                    if deflate_fallback_allowed:
                        deflate_fallback_allowed = False
                        replay = bytes(initial_buffer) + bytes(view[offset:])
                        initial_buffer.clear()
                        decompressor = zlib.decompressobj(-zlib.MAX_WBITS)
                        view = memoryview(replay)
                        offset = 0
                        continue
                    raise
                if deflate_fallback_allowed:
                    if piece or decompressor.eof or len(initial_buffer) + len(chunk_in) > _CHUNK_SIZE:
                        deflate_fallback_allowed = False
                        initial_buffer.clear()
                    else:
                        initial_buffer.extend(chunk_in)
                if piece:
                    yield piece
                decompress_steps += 1
                if decompress_steps >= _DECOMPRESS_YIELD_STEPS:
                    decompress_steps = 0
                    await asyncio.sleep(0)
                while not decompressor.eof and decompressor.unconsumed_tail:
                    piece = decompressor.decompress(decompressor.unconsumed_tail, _CHUNK_SIZE)
                    if piece:
                        yield piece
                    decompress_steps += 1
                    if decompress_steps >= _DECOMPRESS_YIELD_STEPS:
                        decompress_steps = 0
                        await asyncio.sleep(0)
                if decompressor.eof:
                    consumed = len(chunk_in) - len(decompressor.unused_data)
                    if consumed <= 0:
                        raise ValueError("附件压缩响应内容损坏")
                    offset += consumed
                else:
                    offset = slice_end

        tail = decompressor.flush()
        if tail:
            for offset in range(0, len(tail), _CHUNK_SIZE):
                yield tail[offset : offset + _CHUNK_SIZE]
        if not decompressor.eof:
            raise ValueError("附件压缩响应数据不完整")
    except zlib.error:
        raise ValueError("附件压缩响应内容损坏") from None


class PublicResolver(ThreadedResolver):
    async def resolve(
        self,
        host: str,
        port: int = 0,
        family: socket.AddressFamily = socket.AF_INET,
    ) -> List[ResolveResult]:
        results = await super().resolve(host, port, family)
        if not results or any(not public_address(item["host"]) for item in results):
            raise PermissionError("附件地址解析到非公网 IP")
        return results


async def download_chunks(url: str, trusted_origins: Sequence[str], timeout: int) -> AsyncGenerator[bytes, None]:
    # 每次重定向都按与 aiohttp 相同的 yarl.URL 重新校验来源；同一 resolver 的结果直接用于连接，避免二次 DNS 查询。
    if timeout <= 0:
        raise ValueError("附件下载超时时间必须大于 0")
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    current_url = url
    for redirect in range(_MAX_REDIRECTS + 1):
        parsed_url, has_empty_query, trusted = _parse_and_validate_url(current_url, trusted_origins)
        if loop.time() >= deadline:
            raise TimeoutError("附件下载超时")
        resolver = ThreadedResolver() if trusted else PublicResolver()
        # 禁用 aiohttp 跨 yield 的 total 计时器与 5s 取整；建连/响应头用 asyncio.timeout_at，响应体截止时间落在响应流上。
        async with ClientSession(
            connector=TCPConnector(resolver=resolver, use_dns_cache=False),
            trust_env=False,
            timeout=ClientTimeout(total=None, ceil_threshold=math.inf),
            auto_decompress=False,
            request_class=_EmptyQueryClientRequest if has_empty_query else ClientRequest,
        ) as client:
            async with asyncio.timeout_at(deadline):
                response = await client.get(parsed_url, headers=_DOWNLOAD_HEADERS, allow_redirects=False)
            async with response:
                if response.status in _REDIRECT_STATUSES:
                    locations = response.headers.getall("Location", [])
                    location = locations[0].strip() if len(locations) == 1 else ""
                    if redirect == _MAX_REDIRECTS or not location:
                        raise ValueError("附件下载重定向过多或缺少目标")
                    current_url = _resolve_redirect_url(
                        parsed_url,
                        location,
                        base_has_empty_query=has_empty_query,
                    )
                    continue
                response.raise_for_status()
                if response.status == 204:
                    return
                encodings = _parse_content_encodings(response.headers.getall("Content-Encoding", []))
                if encodings and not (len(encodings) == 1 and encodings[0] in ("gzip", "x-gzip", "deflate")):
                    raise ValueError(f"不支持响应内容编码：{', '.join(encodings)}")
                async with contextlib.aclosing(_stream_response_with_deadline(response, deadline)) as raw_chunks:
                    if not encodings:
                        async for chunk in raw_chunks:
                            yield chunk
                        return
                    async for chunk in _iter_decompressed_chunks(raw_chunks, encodings[0]):
                        yield chunk
                    return
