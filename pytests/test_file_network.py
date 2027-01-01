"""文件下载网络层测试：URL 规范化防 SSRF、受信任来源匹配、重定向校验与压缩响应处理。"""

from typing import Any, AsyncIterator, List, Sequence, Tuple

from aiohttp import web

import asyncio
import contextlib
import gzip
import math
import socket
import zlib

import pytest
import pytest_asyncio

from src.files import network


@pytest_asyncio.fixture
async def local_http_server() -> Any:
    seen_requests: List[Tuple[str, str, str]] = []

    async def handle_text(request: web.Request) -> web.Response:
        ae = request.headers.get("Accept-Encoding", "")
        seen_requests.append((request.path_qs, ae, request.raw_path))
        if "gzip" in ae.lower():
            return web.Response(body=gzip.compress(b"plain-report-content"), headers={"Content-Encoding": "gzip"})
        return web.Response(body=b"plain-report-content")

    async def handle_echo_raw(request: web.Request) -> web.Response:
        seen_requests.append((request.path_qs, request.headers.get("Accept-Encoding", ""), request.raw_path))
        return web.Response(body=request.raw_path.encode("utf-8"))

    async def handle_forced_gzip(request: web.Request) -> web.Response:
        seen_requests.append((request.path_qs, request.headers.get("Accept-Encoding", ""), request.raw_path))
        return web.Response(body=gzip.compress(b"forced-gzip-body"), headers={"Content-Encoding": "gzip"})

    async def handle_multi_gzip(request: web.Request) -> web.Response:
        body = b"".join(gzip.compress(f"m{i:02d}|".encode()) for i in range(64))
        return web.Response(body=body, headers={"Content-Encoding": "gzip"})

    async def handle_gzip_trailing_zero(request: web.Request) -> web.Response:
        return web.Response(
            body=gzip.compress(b"gzip-single-zero") + b"\x00",
            headers={"Content-Encoding": "gzip"},
        )

    async def handle_gzip_trailing_zeros_chunked(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(status=200, headers={"Content-Encoding": "gzip"})
        await resp.prepare(request)
        await resp.write(gzip.compress(b"gzip-chunked-zeros"))
        await resp.write(b"\x00\x00")
        await resp.write(b"\x00\x00\x00")
        await resp.write_eof()
        return resp

    async def handle_gzip_padded_multi(request: web.Request) -> web.Response:
        body = gzip.compress(b"part1-") + (b"\x00" * 4) + gzip.compress(b"part2") + (b"\x00" * 2)
        return web.Response(body=body, headers={"Content-Encoding": "gzip"})

    async def handle_many_tiny_gzip(request: web.Request) -> web.Response:
        body = b"".join(gzip.compress(b"x") for _ in range(512))
        return web.Response(body=body, headers={"Content-Encoding": "gzip"})

    async def handle_empty_valid_gzip(request: web.Request) -> web.Response:
        return web.Response(body=gzip.compress(b""), headers={"Content-Encoding": "gzip"})

    async def handle_zero_byte_gzip(request: web.Request) -> web.Response:
        return web.Response(body=b"", headers={"Content-Encoding": "gzip"})

    async def handle_gzip_bomb(request: web.Request) -> web.Response:
        # 2 MiB 全零压缩后仅 ~2 KiB，验证分块流式解压不会一次性在内存中展开。
        return web.Response(body=gzip.compress(b"A" * (2 * 1024 * 1024)), headers={"Content-Encoding": "gzip"})

    async def handle_zlib_deflate(request: web.Request) -> web.Response:
        return web.Response(body=zlib.compress(b"zlib-deflate-body"), headers={"Content-Encoding": "deflate"})

    async def handle_raw_deflate(request: web.Request) -> web.Response:
        comp = zlib.compressobj(wbits=-zlib.MAX_WBITS)
        body = comp.compress(b"raw-deflate-body") + comp.flush()
        return web.Response(body=body, headers={"Content-Encoding": "deflate"})

    async def handle_corrupt_gzip(request: web.Request) -> web.Response:
        return web.Response(body=b"\x1f\x8bnot-valid-gzip", headers={"Content-Encoding": "gzip"})

    async def handle_truncated_gzip(request: web.Request) -> web.Response:
        return web.Response(body=gzip.compress(b"truncated-payload")[:-4], headers={"Content-Encoding": "gzip"})

    async def handle_unsupported_br(request: web.Request) -> web.Response:
        return web.Response(body=b"brotli-bytes", headers={"Content-Encoding": "br"})

    async def handle_stacked_gzip(request: web.Request) -> web.Response:
        return web.Response(
            body=gzip.compress(gzip.compress(b"nested")),
            headers={"Content-Encoding": "gzip, gzip"},
        )

    async def handle_redirect_clear_query(request: web.Request) -> web.Response:
        if request.query_string:
            return web.Response(status=302, headers={"Location": "?"})
        if request.raw_path == "/redirect-clear-query?":
            return web.Response(body=b"empty-query-target:" + request.raw_path.encode("utf-8"))
        return web.Response(body=b"no-query-target:" + request.raw_path.encode("utf-8"))

    frag_hits = 0

    async def handle_redirect_fragment_only(request: web.Request) -> web.Response:
        nonlocal frag_hits
        frag_hits += 1
        if frag_hits == 1:
            return web.Response(status=302, headers={"Location": "#part"})
        return web.Response(body=request.raw_path.encode("utf-8"))

    async def handle_redirect_abs_dots(request: web.Request) -> web.Response:
        return web.Response(
            status=302,
            headers={"Location": f"http://{request.host}/one/../echo?s=%2F%2b"},
        )

    async def handle_redirect_proto_dots(request: web.Request) -> web.Response:
        return web.Response(
            status=302,
            headers={"Location": f"//{request.host}/one/../echo?s=%2F%2b"},
        )

    async def handle_redirect_abs_empty_query(request: web.Request) -> web.Response:
        return web.Response(
            status=302,
            headers={"Location": f"http://{request.host}/one/../echo?"},
        )

    async def handle_stream_late_chunk(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(status=200)
        await resp.prepare(request)
        await resp.write(b"A")
        await asyncio.sleep(1.2)
        with contextlib.suppress(ConnectionResetError):
            await resp.write(b"B")
            await resp.write_eof()
        return resp

    async def handle_stream_ontime_two_chunks(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(status=200)
        await resp.prepare(request)
        await resp.write(b"A")
        await asyncio.sleep(0.15)
        await resp.write(b"B")
        await resp.write_eof()
        return resp

    async def handle_stream_backpressure_ontime(request: web.Request) -> web.StreamResponse:
        # 超过 aiohttp 默认 512 KiB 高水位（触发 pause_reading），但所有字节均在 timeout=1 内到达。
        payload_mid = b"X" * (768 * 1024)
        total = 1 + len(payload_mid) + 1
        resp = web.StreamResponse(status=200, headers={"Content-Length": str(total)})
        await resp.prepare(request)
        await resp.write(b"A")
        await asyncio.sleep(0.10)
        await resp.write(payload_mid)
        await asyncio.sleep(0.15)
        await resp.write(b"Z")
        await resp.write_eof()
        return resp

    async def handle_stream_backpressure_stalled(request: web.Request) -> web.StreamResponse:
        # 先填满高水位触发背压暂停，但对端在恢复读取后仍持续卡死超过剩余网络预算，必须超时失败。
        payload_mid = b"X" * (768 * 1024)
        total = 1 + len(payload_mid) + 1
        resp = web.StreamResponse(status=200, headers={"Content-Length": str(total)})
        await resp.prepare(request)
        await resp.write(b"A")
        await asyncio.sleep(0.10)
        await resp.write(payload_mid)
        await asyncio.sleep(2.5)
        with contextlib.suppress(ConnectionResetError):
            await resp.write(b"Z")
            await resp.write_eof()
        return resp

    async def handle_redirect_signed(request: web.Request) -> web.Response:
        return web.Response(status=302, headers={"Location": "/echo?s=%2F%2b%3d%20%41"})

    async def handle_redirect_query_with_at(request: web.Request) -> web.Response:
        return web.Response(status=302, headers={"Location": "/echo?from=https://user@example.test/"})

    async def handle_redirect_empty_authority(request: web.Request) -> web.Response:
        return web.Response(status=302, headers={"Location": "//"})

    async def handle_redirect_missing_host_scheme(request: web.Request) -> web.Response:
        return web.Response(status=302, headers={"Location": "https:///next"})

    async def handle_redirect_to_untrusted_loopback(request: web.Request) -> web.Response:
        return web.Response(status=302, headers={"Location": "http://127。0。0。1:1/secret"})

    async def handle_redirect_loop(request: web.Request) -> web.Response:
        raise web.HTTPFound(location="/redirect-loop")

    async def handle_redirect_empty(request: web.Request) -> web.Response:
        return web.Response(status=302, headers={"Location": "   "})

    async def handle_redirect_slow(request: web.Request) -> web.Response:
        await asyncio.sleep(0.4)
        raise web.HTTPFound(location="/redirect-slow")

    app = web.Application()
    app.router.add_get("/text", handle_text)
    app.router.add_get("/echo", handle_echo_raw)
    app.router.add_get("/中文", handle_echo_raw)
    app.router.add_get("/forced-gzip", handle_forced_gzip)
    app.router.add_get("/multi-gzip", handle_multi_gzip)
    app.router.add_get("/gzip-trailing-zero", handle_gzip_trailing_zero)
    app.router.add_get("/gzip-trailing-zeros-chunked", handle_gzip_trailing_zeros_chunked)
    app.router.add_get("/gzip-padded-multi", handle_gzip_padded_multi)
    app.router.add_get("/many-tiny-gzip", handle_many_tiny_gzip)
    app.router.add_get("/empty-valid-gzip", handle_empty_valid_gzip)
    app.router.add_get("/zero-byte-gzip", handle_zero_byte_gzip)
    app.router.add_get("/gzip-bomb", handle_gzip_bomb)
    app.router.add_get("/zlib-deflate", handle_zlib_deflate)
    app.router.add_get("/raw-deflate", handle_raw_deflate)
    app.router.add_get("/corrupt-gzip", handle_corrupt_gzip)
    app.router.add_get("/truncated-gzip", handle_truncated_gzip)
    app.router.add_get("/unsupported-br", handle_unsupported_br)
    app.router.add_get("/stacked-gzip", handle_stacked_gzip)
    app.router.add_get("/redirect-clear-query", handle_redirect_clear_query)
    app.router.add_get("/redirect-frag", handle_redirect_fragment_only)
    app.router.add_get("/redirect-abs-dots", handle_redirect_abs_dots)
    app.router.add_get("/redirect-proto-dots", handle_redirect_proto_dots)
    app.router.add_get("/redirect-abs-empty-query", handle_redirect_abs_empty_query)
    app.router.add_get("/stream-late-chunk", handle_stream_late_chunk)
    app.router.add_get("/stream-ontime-two-chunks", handle_stream_ontime_two_chunks)
    app.router.add_get("/stream-backpressure-ontime", handle_stream_backpressure_ontime)
    app.router.add_get("/stream-backpressure-stalled", handle_stream_backpressure_stalled)
    app.router.add_get("/redirect-signed", handle_redirect_signed)
    app.router.add_get("/redirect-query-at", handle_redirect_query_with_at)
    app.router.add_get("/redirect-empty-authority", handle_redirect_empty_authority)
    app.router.add_get("/redirect-missing-host", handle_redirect_missing_host_scheme)
    app.router.add_get("/redirect-untrusted", handle_redirect_to_untrusted_loopback)
    app.router.add_get("/redirect-loop", handle_redirect_loop)
    app.router.add_get("/redirect-empty", handle_redirect_empty)
    app.router.add_get("/redirect-slow", handle_redirect_slow)

    runner = web.AppRunner(app)
    await runner.setup()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = int(sock.getsockname()[1])
    site = web.SockSite(runner, sock)
    await site.start()
    try:
        yield f"http://127.0.0.1:{port}", port, seen_requests
    finally:
        await runner.cleanup()


def test_public_address_rejects_private_special_mapped_site_local_and_scoped_addresses() -> None:
    assert network.public_address("8.8.8.8") is True
    assert network.public_address("1.1.1.1") is True
    assert network.public_address("2606:4700:4700::1111") is True
    assert network.public_address("::ffff:8.8.8.8") is True

    non_public = [
        "127.0.0.1",
        "0.0.0.0",
        "10.0.0.1",
        "100.64.0.1",
        "169.254.169.254",
        "172.16.0.1",
        "192.168.1.1",
        "198.18.0.1",
        "224.0.0.1",
        "240.0.0.1",
        "255.255.255.255",
        "::",
        "::1",
        "::ffff:127.0.0.1",
        "::ffff:100.64.0.1",
        "::ffff:169.254.169.254",
        "64:ff9b::127.0.0.1",
        "64:ff9b::8.8.8.8",
        "2002:7f00:1::",
        "2002:0808:0808::",
        "2001::1",
        "fc00::1",
        "fe80::1",
        "fe80::1%lo",
        "fec0::1",
        "2606:4700:4700::1111%lo",
        "ff02::1",
    ]
    for addr in non_public:
        assert network.public_address(addr) is False, f"expected non-public: {addr}"


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/secret",
        "http://127。0。0。1/secret",
        "http://①②⑦.0.0.1/secret",
        "http://１２７.0.0.1/secret",
        "http://127.1/secret",
        "http://2130706433/secret",
        "http://0177.0.0.1/secret",
        "http://0x7f000001/secret",
        "http://0x7f.0.0.1/secret",
        "http://127.0.0.1./secret",
        "http://[::1]/secret",
        "http://[0:0:0:0:0:0:0:1]/secret",
        "http://[::ffff:127.0.0.1]/secret",
        "http://[::ffff:7f00:1]/secret",
        "http://[64:ff9b::127.0.0.1]/secret",
        "http://[2002:7f00:1::]/secret",
        "http://[fec0::1]/secret",
        "http://100.64.0.1/secret",
        "http://169.254.169.254/latest/meta-data/",
        "http://0.0.0.0/secret",
        "http://localhost/secret",
        "http://LOCALHOST./secret",
        "http://api.localhost/secret",
        "http://localhost。/secret",
    ],
)
def test_validate_url_blocks_intranet_and_normalized_ssrf_variants(url: str) -> None:
    with pytest.raises(PermissionError, match="禁止访问内网地址"):
        network.validate_url(url, [])


@pytest.mark.parametrize(
    "url",
    [
        "",
        "file:///etc/passwd",
        "ftp://example.com/a.bin",
        "http://user:pass@example.com/a.bin",
        "http://user@example.com/a.bin",
        "http://@127.0.0.1/secret",
        "http://:@127.0.0.1/secret",
        "http://127.0.0.1\\@example.com/a",
        "http://example.com\\@127.0.0.1/a",
        "http://127.0.0.1\t/secret",
        "http://example.com\r\n/a",
        "http://example.com:0/a",
        "http://example.com:70000/a",
        "http://[fe80::1%25lo]/secret",
        "http://127.0.0.%31/secret",
        "http://example.test../report",
        "http://.example.test/report",
        "http://a..b.test/report",
        "http://8.8.8.8./a",
        "http://127.0.0.08/a",
        "http://0x08080808/a",
    ],
)
def test_validate_url_rejects_malformed_credentials_control_and_non_canonical_urls(url: str) -> None:
    with pytest.raises(ValueError):
        network.validate_url(url, [])


def test_validate_url_normalizes_trusted_origins_strictly() -> None:
    assert network.validate_url("http://127.0.0.1:80/file.bin", ["http://127.0.0.1"]) is True
    assert network.validate_url("http://127.0.0.1/file.bin", ["HTTP://127.0.0.1:80/"]) is True
    assert network.validate_url("http://[0:0:0:0:0:0:0:1]:9000/file.bin", ["http://[::1]:9000"]) is True
    assert (
        network.validate_url(
            "https://example.test/download",
            [
                "not-a-valid-origin",
                "https://example.test#memo",
                "https://example.test/one/..",
                "https://example.test?k=1",
                "https://example.test/sub",
            ],
        )
        is False
    )

    # 带路径、点段、片段或不同端口的受信任配置项无效，不得放宽为整主机信任。
    for bad_origin in (
        "http://127.0.0.1:9000/subpath",
        "http://127.0.0.1:9000/one/..",
        "http://127.0.0.1:9000#memo",
        "http://127.0.0.1:8001",
    ):
        with pytest.raises(PermissionError, match="禁止访问内网地址"):
            network.validate_url("http://127.0.0.1:9000/file.bin", [bad_origin])


@pytest.mark.asyncio
async def test_public_resolver_rejects_non_public_and_site_local_dns_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolver = network.PublicResolver()

    for bad_ip in ("127.0.0.1", "fec0::1", "fe80::1%lo"):

        async def fake_resolve_bad(
            self: Any,
            host: str,
            port: int = 0,
            family: socket.AddressFamily = socket.AF_INET,
            _ip: str = bad_ip,
        ) -> List[Any]:
            return [
                {"hostname": host, "host": "93.184.216.34", "port": port, "family": family, "proto": 0, "flags": 0},
                {"hostname": host, "host": _ip, "port": port, "family": family, "proto": 0, "flags": 0},
            ]

        monkeypatch.setattr(network.ThreadedResolver, "resolve", fake_resolve_bad)
        with pytest.raises(PermissionError, match="解析到非公网 IP"):
            await resolver.resolve("rebind.example.com", 443)

    async def fake_resolve_public(
        self: Any, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
    ) -> List[Any]:
        return [{"hostname": host, "host": "93.184.216.34", "port": port, "family": family, "proto": 0, "flags": 0}]

    monkeypatch.setattr(network.ThreadedResolver, "resolve", fake_resolve_public)
    resolved = await resolver.resolve("example.com", 443)
    assert resolved[0]["host"] == "93.184.216.34"


@pytest.mark.asyncio
async def test_download_chunks_blocks_normalized_loopback_before_connecting(local_http_server: Any) -> None:
    _, port, seen_requests = local_http_server

    for ssrf_url in (
        f"http://127。0。0。1:{port}/text",
        f"http://①②⑦.0.0.1:{port}/text",
        f"http://127.1:{port}/text",
        f"http://2130706433:{port}/text",
    ):
        with pytest.raises(PermissionError, match="禁止访问内网地址"):
            async for _ in network.download_chunks(ssrf_url, [], timeout=5):
                pass
    assert seen_requests == []


@pytest.mark.asyncio
async def test_download_chunks_preserves_signed_urls_and_handles_compression_safely(
    local_http_server: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    origin, _, seen_requests = local_http_server

    async def collect(path: str) -> List[bytes]:
        return [chunk async for chunk in network.download_chunks(f"{origin}{path}", [origin], timeout=5)]

    # 1. 直连与混合非 ASCII 路径均必须按原始字节保留既有百分号转义（%2F/%2b/%3d/%20/%41）。
    raw_target = b"".join(await collect("/echo?s=%2F%2b%3d%20%41")).decode("utf-8")
    assert raw_target == "/echo?s=%2F%2b%3d%20%41"
    assert seen_requests[-1][1] == "identity"

    mixed_target = b"".join(await collect("/中文?s=%2F%2b%3d%20%41&k=测试")).decode("utf-8")
    assert mixed_target == "/%E4%B8%AD%E6%96%87?s=%2F%2b%3d%20%41&k=%E6%B5%8B%E8%AF%95"

    # 2. 遵循 Accept-Encoding: identity 的服务端直接返回原文。
    assert b"".join(await collect("/text")) == b"plain-report-content"

    # 3. 强制 gzip / 64 段多成员 gzip / 512 段持续产出让出事件循环 / 合法空 gzip / deflate 均正确流式解压。
    assert b"".join(await collect("/forced-gzip")) == b"forced-gzip-body"
    expected_multi = b"".join(f"m{i:02d}|".encode() for i in range(64))
    assert b"".join(await collect("/multi-gzip")) == expected_multi
    assert b"".join(await collect("/gzip-trailing-zero")) == b"gzip-single-zero"
    assert b"".join(await collect("/gzip-trailing-zeros-chunked")) == b"gzip-chunked-zeros"
    assert b"".join(await collect("/gzip-padded-multi")) == b"part1-part2"
    callback_ran_during_gzip = False
    loop = asyncio.get_running_loop()
    collected_tiny: List[bytes] = []
    async with contextlib.aclosing(network.download_chunks(f"{origin}/many-tiny-gzip", [origin], timeout=5)) as stream:
        first_tiny = True
        async for piece in stream:
            if first_tiny:
                first_tiny = False

                def _mark_ran() -> None:
                    nonlocal callback_ran_during_gzip
                    callback_ran_during_gzip = True

                loop.call_soon(_mark_ran)
            collected_tiny.append(piece)
    assert b"".join(collected_tiny) == b"x" * 512
    assert callback_ran_during_gzip is True
    assert b"".join(await collect("/empty-valid-gzip")) == b""
    assert b"".join(await collect("/zlib-deflate")) == b"zlib-deflate-body"
    assert b"".join(await collect("/raw-deflate")) == b"raw-deflate-body"

    # 4. 高压缩比 gzip 炸弹每块输出均严格受限 <= 256 KiB，调用方可随时中断且不一次性展开。
    seen_chunks: List[int] = []
    async with contextlib.aclosing(network.download_chunks(f"{origin}/gzip-bomb", [origin], timeout=5)) as stream:
        async for piece in stream:
            assert len(piece) <= network._CHUNK_SIZE
            seen_chunks.append(len(piece))
            if len(seen_chunks) == 2:
                break
    assert seen_chunks == [network._CHUNK_SIZE, network._CHUNK_SIZE]

    # 5. 零字节 200+gzip、损坏、截断、不支持或叠加编码必须明确抛 ValueError，绝不静默落库。
    with pytest.raises(ValueError, match="压缩响应数据不完整"):
        await collect("/zero-byte-gzip")
    with pytest.raises(ValueError, match="压缩响应内容损坏"):
        await collect("/corrupt-gzip")
    with pytest.raises(ValueError, match="压缩响应数据不完整"):
        await collect("/truncated-gzip")
    with pytest.raises(ValueError, match="不支持响应内容编码：br"):
        await collect("/unsupported-br")
    with pytest.raises(ValueError, match="不支持响应内容编码：gzip, gzip"):
        await collect("/stacked-gzip")

    # 6. 响应在截止时间前已完整到达时，慢消费端跨 deadline 暂停不得被注入 CancelledError，且剩余按时数据仍可读完。
    ontime_chunks: List[bytes] = []
    async with contextlib.aclosing(
        network.download_chunks(f"{origin}/stream-ontime-two-chunks", [origin], timeout=1)
    ) as stream:
        async for piece in stream:
            ontime_chunks.append(piece)
            if len(ontime_chunks) == 1:
                await asyncio.sleep(1.2)
    assert b"".join(ontime_chunks) == b"AB"

    # 6b. 服务端在截止时间后才发送后续分块时，即使消费端在 yield 外暂停超过 deadline，也不得收下迟到字节，且暂停本身不得被取消。
    late_chunks: List[bytes] = []
    sleep_completed_without_cancel = False
    with pytest.raises(TimeoutError):
        async with contextlib.aclosing(
            network.download_chunks(f"{origin}/stream-late-chunk", [origin], timeout=1)
        ) as stream:
            async for piece in stream:
                late_chunks.append(piece)
                await asyncio.sleep(1.4)
                sleep_completed_without_cancel = True
    assert late_chunks == [b"A"]
    assert sleep_completed_without_cancel is True

    # 6c. 立即消费时，迟到分块同样在截止时间触发 TimeoutError。
    fast_chunks: List[bytes] = []
    with pytest.raises(TimeoutError):
        async with contextlib.aclosing(
            network.download_chunks(f"{origin}/stream-late-chunk", [origin], timeout=1)
        ) as stream:
            async for piece in stream:
                fast_chunks.append(piece)
    assert fast_chunks == [b"A"]

    # 6d. 响应超过 aiohttp 高水位触发 pause_reading 时，按时送达的大响应在消费端暂停后仍应完整读完。
    big_chunks: List[bytes] = []
    async with contextlib.aclosing(
        network.download_chunks(f"{origin}/stream-backpressure-ontime", [origin], timeout=1)
    ) as stream:
        async for piece in stream:
            big_chunks.append(piece)
            if len(big_chunks) == 1:
                await asyncio.sleep(1.25)
    big_body = b"".join(big_chunks)
    assert len(big_body) == 1 + 768 * 1024 + 1
    assert big_body.startswith(b"A") and big_body.endswith(b"Z")

    # 6e. 背压恢复读取后若对端依然卡死超过剩余网络预算，必须触发 TimeoutError（且不取消消费端暂停）。
    stalled_pause_done = False
    with pytest.raises(TimeoutError):
        async with contextlib.aclosing(
            network.download_chunks(f"{origin}/stream-backpressure-stalled", [origin], timeout=1)
        ) as stream:
            first_stalled = True
            async for _ in stream:
                if first_stalled:
                    first_stalled = False
                    await asyncio.sleep(1.25)
                    stalled_pause_done = True
    assert stalled_pause_done is True

    # 7. 验证 ClientTimeout 显式禁用向上取整与跨 yield total 计时器。
    seen_timeouts: List[Any] = []
    real_client_timeout = network.ClientTimeout

    def spy_timeout(*args: Any, **kwargs: Any) -> Any:
        t = real_client_timeout(*args, **kwargs)
        seen_timeouts.append(t)
        return t

    monkeypatch.setattr(network, "ClientTimeout", spy_timeout)
    assert b"".join(await collect("/text")) == b"plain-report-content"
    assert seen_timeouts and seen_timeouts[-1].total is None and math.isinf(seen_timeouts[-1].ceil_threshold)


@pytest.mark.asyncio
async def test_download_chunks_redirect_rfc3986_and_total_timeout(local_http_server: Any) -> None:
    origin, _, _ = local_http_server

    # 1. 重定向必须保留签名查询里的 %2F/%2b/%3d/%20/%41，且不得误拒查询参数里的 https://user@...。
    signed_redirect = b"".join(
        [c async for c in network.download_chunks(f"{origin}/redirect-signed", [origin], timeout=5)]
    ).decode("utf-8")
    assert signed_redirect == "/echo?s=%2F%2b%3d%20%41"

    query_at_redirect = b"".join(
        [c async for c in network.download_chunks(f"{origin}/redirect-query-at", [origin], timeout=5)]
    ).decode("utf-8")
    assert query_at_redirect == "/echo?from=https://user@example.test/"

    # 1b. 直连空查询、Location: ? 与点段+空查询重定向必须原样保留请求行末尾 '?'，不降级为无查询路径。
    direct_empty_query = b"".join(
        [c async for c in network.download_chunks(f"{origin}/echo?", [origin], timeout=5)]
    ).decode("utf-8")
    assert direct_empty_query == "/echo?"

    cleared = b"".join(
        [c async for c in network.download_chunks(f"{origin}/redirect-clear-query?old=1", [origin], timeout=5)]
    ).decode("utf-8")
    assert cleared == "empty-query-target:/redirect-clear-query?"

    abs_empty_query = b"".join(
        [c async for c in network.download_chunks(f"{origin}/redirect-abs-empty-query", [origin], timeout=5)]
    ).decode("utf-8")
    assert abs_empty_query == "/echo?"

    # 仅片段重定向沿用原 URL 的显式空查询（请求行仍为 /redirect-frag?）。
    frag_empty_query = b"".join(
        [c async for c in network.download_chunks(f"{origin}/redirect-frag?", [origin], timeout=5)]
    ).decode("utf-8")
    assert frag_empty_query == "/redirect-frag?"

    abs_dots = b"".join(
        [c async for c in network.download_chunks(f"{origin}/redirect-abs-dots", [origin], timeout=5)]
    ).decode("utf-8")
    assert abs_dots == "/echo?s=%2F%2b"

    proto_dots = b"".join(
        [c async for c in network.download_chunks(f"{origin}/redirect-proto-dots", [origin], timeout=5)]
    ).decode("utf-8")
    assert proto_dots == "/echo?s=%2F%2b"

    # 2. 缺主机的 // 与 https:///next 重定向必须明确拒绝，不得被合并为原 URL 或同源路径。
    with pytest.raises(ValueError, match="重定向目标无效"):
        async for _ in network.download_chunks(f"{origin}/redirect-empty-authority", [origin], timeout=5):
            pass
    with pytest.raises(ValueError, match="重定向目标无效"):
        async for _ in network.download_chunks(f"{origin}/redirect-missing-host", [origin], timeout=5):
            pass

    # 3. 重定向到未受信任的规范化回环地址必须被拦截。
    with pytest.raises(PermissionError, match="禁止访问内网地址"):
        async for _ in network.download_chunks(f"{origin}/redirect-untrusted", [origin], timeout=5):
            pass

    # 4. 超过重定向次数或空 Location 均拒绝。
    with pytest.raises(ValueError, match="重定向过多或缺少目标"):
        async for _ in network.download_chunks(f"{origin}/redirect-loop", [origin], timeout=5):
            pass
    with pytest.raises(ValueError, match="重定向过多或缺少目标"):
        async for _ in network.download_chunks(f"{origin}/redirect-empty", [origin], timeout=5):
            pass

    # 5. 跨重定向总超时约束，且 timeout<=0 直接拒收。
    with pytest.raises(ValueError, match="超时时间必须大于 0"):
        async for _ in network.download_chunks(f"{origin}/text", [origin], timeout=0):
            pass
    with pytest.raises(TimeoutError):
        async for _ in network.download_chunks(f"{origin}/redirect-slow", [origin], timeout=1):
            pass


@pytest.mark.asyncio
async def test_iter_decompressed_chunks_gzip_zero_padding_matches_stdlib() -> None:
    async def feed(chunks: Sequence[bytes]) -> AsyncIterator[bytes]:
        for chunk in chunks:
            yield chunk

    async def decompress_stream(chunks: Sequence[bytes], encoding: str = "gzip") -> List[bytes]:
        return [piece async for piece in network._iter_decompressed_chunks(feed(chunks), encoding)]

    member_a = gzip.compress(b"hello")
    member_b = gzip.compress(b" world")
    empty_member = gzip.compress(b"")

    # 1. 单字节/多字节 0x00 填充、跨分片零填充、以及 0x00 填充后紧跟合法新成员均与 stdlib gzip.decompress 一致。
    valid_cases: List[Tuple[Sequence[bytes], str]] = [
        ([member_a + b"\x00"], "gzip"),
        ([member_a + b"\x00"], "x-gzip"),
        ([member_a + (b"\x00" * 16)], "gzip"),
        ([member_a] + [b"\x00" * 4] * 16, "gzip"),
        ([member_a, b"\x00", b"\x00\x00", b"\x00"], "gzip"),
        ([member_a + b"\x00\x00", b"\x00" * 6], "gzip"),
        ([member_a + b"\x00" + member_b], "gzip"),
        ([member_a + (b"\x00" * 8) + member_b + (b"\x00" * 4)], "gzip"),
        ([member_a + b"\x00", b"\x00\x00", b"\x00" + member_b, b"\x00"], "gzip"),
        ([bytes([byte]) for byte in (member_a + (b"\x00" * 3) + member_b + (b"\x00" * 2))], "gzip"),
        ([member_a + member_b], "gzip"),
        ([empty_member + b"\x00"], "gzip"),
        ([empty_member + b"\x00" + member_a], "gzip"),
    ]
    for chunks, encoding in valid_cases:
        raw_payload = b"".join(chunks)
        expected = gzip.decompress(raw_payload)
        assert b"".join(await decompress_stream(chunks, encoding)) == expected

    # 2. 跨分块上限的大成员 + 零填充 + 后续成员：每块输出仍严格受限 <= _CHUNK_SIZE 且完整还原。
    large_raw = b"A" * (network._CHUNK_SIZE + 17)
    large_member = gzip.compress(large_raw)
    large_payload = large_member + (b"\x00" * 5) + member_b + (b"\x00" * 3)
    split_at = len(large_member) + 2
    large_pieces = await decompress_stream([large_payload[:split_at], large_payload[split_at:]])
    assert all(len(piece) <= network._CHUNK_SIZE for piece in large_pieces)
    assert b"".join(large_pieces) == gzip.decompress(large_payload) == large_raw + b" world"

    # 3. 合法成员 + 0x00 填充后跟非零非法字节或截断成员、前导 0x00、CRC/ISIZE 篡改均必须拒收。
    incomplete_cases: List[Sequence[bytes]] = [
        [member_a + b"\x00X"],
        [member_a, b"\x00", b"X"],
        [member_a + b"\x00\x1f"],
        [member_a + b"\x00" + member_b[:-4]],
        [member_a + member_b[:-1]],
        [b"\x00"],
    ]
    for chunks in incomplete_cases:
        with pytest.raises((gzip.BadGzipFile, EOFError)):
            gzip.decompress(b"".join(chunks))
        with pytest.raises(ValueError, match="压缩响应数据不完整"):
            await decompress_stream(chunks)

    bad_crc = member_a[:-8] + bytes([member_a[-8] ^ 0xFF]) + member_a[-7:]
    bad_isize = member_a[:-4] + bytes([member_a[-4] ^ 0xFF]) + member_a[-3:]
    corrupt_cases: List[Sequence[bytes]] = [
        [member_a + b"\x00XX"],
        [member_a + (b"\x00" * 4) + b"bad"],
        [b"\x00\x00"],
        [b"\x00" + member_a],
        [bad_crc + b"\x00"],
        [bad_isize + b"\x00"],
    ]
    for chunks in corrupt_cases:
        with pytest.raises(gzip.BadGzipFile):
            gzip.decompress(b"".join(chunks))
        with pytest.raises(ValueError, match="压缩响应内容损坏"):
            await decompress_stream(chunks)

    # 4. deflate 不允许在流结束后跟随 0x00 填充字节。
    with pytest.raises(ValueError, match="包含多余尾部数据"):
        await decompress_stream([zlib.compress(b"deflate-body") + b"\x00"], encoding="deflate")
