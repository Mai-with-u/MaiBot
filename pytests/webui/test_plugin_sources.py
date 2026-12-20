from email.message import Message
from unittest.mock import AsyncMock, Mock
from urllib.error import HTTPError
from urllib.parse import urlsplit
import asyncio
import ipaddress
import json
import subprocess

from fastapi import HTTPException
import httpx
import pytest

from src.webui.services import git_mirror_service as git
from src.webui.routers.plugin import icon_routes
from src.common import network_security
from src.plugin_market import documents, sources as market
from src.plugin_market.cache import MarketCache


@pytest.fixture(autouse=True)
def isolated_sources(tmp_path, monkeypatch):
    monkeypatch.setattr(market, "market_cache", MarketCache())
    monkeypatch.setattr(market, "SETTINGS_FILE", tmp_path / "sources.json")
    monkeypatch.setattr(network_security, "_should_enforce_public_network", lambda value: True if value is None else value)
    monkeypatch.setattr(network_security, "_resolve_ip_addresses", lambda *args: {ipaddress.ip_address("127.0.0.1")})


def configure(**values):
    market.SETTINGS_FILE.write_text(json.dumps(values), encoding="utf-8")


def test_corrupt_market_settings_are_preserved_and_reset():
    corrupt = bytes(32)
    market.SETTINGS_FILE.write_bytes(corrupt)

    assert market.load_source_settings() == market.PluginSourceSettings()
    backup, = market.SETTINGS_FILE.parent.glob("sources.json.corrupt-*")
    assert backup.read_bytes() == corrupt
    market.save_source_settings(market.PluginSourceSettings(information_source="github"))
    assert market.load_source_settings().information_source == "github"


@pytest.mark.parametrize("source,host", [("cnb", "cnb.cool"), ("github", "raw.githubusercontent.com")])
@pytest.mark.parametrize("status", [200, 503])
def test_information_source_is_fixed_and_never_uses_download_source(monkeypatch, source, host, status):
    configure(information_source=source, download_source="custom", custom_download_prefix="https://download.example")
    calls = []
    def read(url, *args):
        calls.append(urlsplit(url))
        if status != 200:
            raise HTTPError(url, status, "offline", Message(), None)
        return "[]"

    monkeypatch.setattr(market.GitSource, "read_text", read)
    if status == 200:
        result = asyncio.run(market.fetch_information_file("plugin_details.json"))
        assert result["mirror_used"] == source
    else:
        with pytest.raises(HTTPError):
            asyncio.run(market.fetch_information_file("plugin_details.json"))
    assert len(calls) == 1 and calls[0].hostname == host


@pytest.mark.parametrize("information", ["cnb", "github"])
@pytest.mark.parametrize("download,host", [("cnb", "cnb.cool"), ("github", "github.com"), ("custom", "127.0.0.1")])
def test_download_uses_only_selected_source_even_on_failure(monkeypatch, tmp_path, information, download, host):
    market.save_source_settings(market.PluginSourceSettings(
        information_source=information, download_source=download, custom_download_prefix="https://127.0.0.1",
    ))
    run = AsyncMock(return_value=subprocess.CompletedProcess([], 128, "", "selected source failed"))
    monkeypatch.setattr(git, "_run_git_process", run)
    target = tmp_path / "repo"
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(git.clone_repository("Owner", "Plugin", target, branch="v1.2.3"))
    assert exc_info.value.status_code == 502 and "selected source failed" in str(exc_info.value.detail)
    run.assert_awaited_once()
    cmd = run.call_args.args[0]
    assert cmd[:4] == ["git", "clone", "-b", "v1.2.3"]
    assert urlsplit(cmd[-2]).hostname == host
    assert not target.exists()


@pytest.mark.parametrize("url", ["http://localhost:3000/owner/repo.git", "https://192.168.1.10/owner/repo.git"])
@pytest.mark.parametrize("operation", ["clone", "pull"])
def test_direct_git_url_allows_private_network(monkeypatch, tmp_path, url, operation):
    run = AsyncMock(return_value=subprocess.CompletedProcess([], 0, "", ""))
    monkeypatch.setattr(git, "_run_git_process", run)
    if operation == "clone":
        result = asyncio.run(git.clone_repository("owner", "repo", tmp_path / "repo", custom_url=url))
        assert url in run.call_args.args[0]
    else:
        (tmp_path / ".git").mkdir()
        monkeypatch.setattr(git, "_apply_plugin_code", AsyncMock(return_value={"success": True, "path": str(tmp_path)}))
        result = asyncio.run(git.pull_repository(tmp_path, remote_url=url))
        assert run.call_args_list[0].args[0] == ["git", "remote", "set-url", "origin", url]
    assert result["success"]


@pytest.mark.parametrize("kind,declared", [("readme", None), ("changelog", "changes.md"), ("changelog", "https://127.0.0.1/changes.md")])
def test_source_documents_allow_private_network_but_declared_urls_do_not(monkeypatch, kind, declared):
    configure(download_source="custom", custom_download_prefix="https://127.0.0.1")
    monkeypatch.setattr(documents, "market_cache", MarketCache())
    read = Mock(return_value="document")
    monkeypatch.setattr(documents.GitSource, "read_text", read)
    plugin = {"repository_url": "https://github.com/test/plugin", "manifest": {"changelog": declared}}
    if declared and declared.startswith("https://"):
        with pytest.raises(ValueError, match="禁止访问非公网地址"):
            documents._remote_document(plugin, kind, "cnb", "main", False)
        read.assert_not_called()
    else:
        result = documents._remote_document(plugin, kind, "cnb", "main", False)
        assert result["content"] == "document"
        assert read.call_args.args[0].startswith("https://127.0.0.1/" if kind == "readme" else "https://cnb.cool/")


def test_release_index_cache_does_not_cross_information_sources(monkeypatch):
    from src.plugin_market import service as releases

    calls = []

    def fetch(url, *args):
        calls.append(urlsplit(url).hostname)
        return '{"schema_version": 1, "plugins": []}'

    monkeypatch.setattr(market.GitSource, "read_text", fetch)
    configure(information_source="cnb")
    asyncio.run(releases.load_release_index())
    asyncio.run(releases.load_release_index())
    configure(information_source="github")
    asyncio.run(releases.load_release_index())
    assert calls == ["cnb.cool", "raw.githubusercontent.com"]


@pytest.mark.parametrize("source", ["cnb", "github"])
def test_marketplace_listing_only_calls_selected_information_source(monkeypatch, source):
    from src.plugin_market import service

    configure(information_source=source)
    calls = []

    def fail(url, *args):
        calls.append(url)
        raise OSError("offline")

    monkeypatch.setattr(market.GitSource, "read_json", fail)
    monkeypatch.setattr(market.GitSource, "read_text", fail)
    with pytest.raises(OSError, match="offline"):
        asyncio.run(service.get_catalog())
    assert calls
    expected = {"cnb": "cnb.cool", "github": "raw.githubusercontent.com"}[source]
    assert all(urlsplit(url).hostname == expected for url in calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("media_type,size,status", [
    ("image/webp", 32, 200),
    ("text/html", 32, 502),
    ("image/webp", 512 * 1024 + 1, 502),
])
async def test_cnb_icon_proxy_validates_images_and_sets_browser_cache(monkeypatch, media_type, size, status):
    sentinel_ssl = object()
    monkeypatch.setattr(icon_routes, "get_shared_ssl_context_async", AsyncMock(return_value=sentinel_ssl))

    client_init_kwargs = {}
    stream_calls = []

    class _IconStreamResponse:
        def __init__(self, payload: bytes, content_type: str) -> None:
            self._payload = payload
            self.headers = httpx.Headers({"Content-Type": content_type})
            self.status_code = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb) -> bool:
            return False

        def raise_for_status(self) -> None:
            if self.status_code >= 300:
                request = httpx.Request("GET", stream_calls[-1]["url"])
                response = httpx.Response(self.status_code, request=request)
                raise httpx.HTTPStatusError(f"HTTP {self.status_code}", request=request, response=response)

        async def aiter_bytes(self):
            yield self._payload

    class _FakeAsyncClient:
        def __init__(self, **kwargs):
            client_init_kwargs.update(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb) -> bool:
            return False

        def stream(self, method: str, url: str, headers: dict | None = None):
            stream_calls.append({"method": method, "url": url, "headers": headers})
            return _IconStreamResponse(b"x" * size, media_type)

    monkeypatch.setattr(icon_routes.httpx, "AsyncClient", _FakeAsyncClient)
    url = "https://cnb.cool/Mai-with-u/plugin-repo/-/git/raw/main/icons/a.webp"
    if status != 200:
        with pytest.raises(HTTPException) as error:
            await icon_routes.get_market_icon(url)
        assert error.value.status_code == status
    else:
        result = await icon_routes.get_market_icon(url)
        assert result.body == b"x" * size
        assert result.media_type == "image/webp"
        assert result.headers["cache-control"] == "private, max-age=3600"
        assert "cross-origin-resource-policy" not in result.headers
    assert client_init_kwargs == {"verify": sentinel_ssl, "follow_redirects": False, "timeout": 8.0}
    assert stream_calls == [{"method": "GET", "url": url, "headers": {"User-Agent": "MaiBot", "Accept": "image/*"}}]


@pytest.mark.asyncio
async def test_cnb_icon_proxy_aborts_streaming_on_oversized_payload_or_redirect(monkeypatch):
    monkeypatch.setattr(icon_routes, "get_shared_ssl_context_async", AsyncMock(return_value=None))
    chunks_yielded = 0

    class _ChunkedResponse:
        def __init__(self, status_code: int) -> None:
            self.headers = httpx.Headers({"Content-Type": "image/png"})
            self.status_code = status_code

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb) -> bool:
            return False

        def raise_for_status(self) -> None:
            if self.status_code >= 300:
                req = httpx.Request("GET", "https://cnb.cool/Mai-with-u/plugin-repo/-/git/raw/main/a.png")
                resp = httpx.Response(self.status_code, request=req)
                raise httpx.HTTPStatusError("redirect blocked", request=req, response=resp)

        async def aiter_bytes(self):
            nonlocal chunks_yielded
            for _ in range(10):
                chunks_yielded += 1
                yield b"a" * (128 * 1024)

    class _FakeAsyncClient:
        def __init__(self, **kwargs):
            assert kwargs["follow_redirects"] is False

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb) -> bool:
            return False

        def stream(self, method: str, url: str, headers: dict | None = None):
            return _ChunkedResponse(302 if "redirect" in url else 200)

    monkeypatch.setattr(icon_routes.httpx, "AsyncClient", _FakeAsyncClient)
    with pytest.raises(HTTPException) as oversized_exc:
        await icon_routes.get_market_icon("https://cnb.cool/Mai-with-u/plugin-repo/-/git/raw/main/big.png")
    assert oversized_exc.value.status_code == 502
    assert chunks_yielded == 5

    with pytest.raises(HTTPException) as redirect_exc:
        await icon_routes.get_market_icon("https://cnb.cool/Mai-with-u/plugin-repo/-/git/raw/main/redirect.png")
    assert redirect_exc.value.status_code == 502


@pytest.mark.asyncio
@pytest.mark.parametrize("url", [
    "https://example.com/icon.webp",
    "https://cnb.cool/other/repo/-/git/raw/main/icon.webp",
    "https://cnb.cool/Mai-with-u/plugin-repo/-/git/raw/main/%2e%2e/icon.webp",
])
async def test_cnb_icon_proxy_rejects_non_market_paths(monkeypatch, url):
    with pytest.raises(HTTPException) as error:
        await icon_routes.get_market_icon(url)
    assert error.value.status_code == 400
