from ipaddress import IPv4Address
from typing import Set

import pytest

from src.common import network_security
from src.llm_models.openai_compat import validate_image_embedding_transport


def _force_public_network_enforcement(monkeypatch: pytest.MonkeyPatch, enabled: bool) -> None:
    monkeypatch.setattr(
        network_security,
        "_should_enforce_public_network",
        lambda require_public_network: enabled if require_public_network is None else require_public_network,
    )


def _force_resolved_addresses(
    monkeypatch: pytest.MonkeyPatch,
    addresses: Set[IPv4Address],
) -> list[tuple[str, int]]:
    seen: list[tuple[str, int]] = []

    def resolve(hostname: str, port: int) -> Set[IPv4Address]:
        seen.append((hostname, port))
        return set(addresses)

    monkeypatch.setattr(network_security, "_resolve_ip_addresses", resolve)
    return seen


@pytest.mark.parametrize(
    "base_url",
    [
        "https://api.example.com/v1",
        "http://127.0.0.1:8090/v1",
        "http://localhost:8090/v1",
        "http://172.17.0.1:8090/v1",
        "http://192.168.1.10:8090/v1",
        "http://[fd00::1]:8090/v1",
    ],
)
def test_allows_https_and_local_or_private_http(monkeypatch: pytest.MonkeyPatch, base_url: str) -> None:
    _force_public_network_enforcement(monkeypatch, True)

    validate_image_embedding_transport(base_url)


def test_allows_hostname_when_every_resolved_address_is_private(monkeypatch: pytest.MonkeyPatch) -> None:
    _force_public_network_enforcement(monkeypatch, True)
    seen = _force_resolved_addresses(monkeypatch, {IPv4Address("172.18.0.5")})

    validate_image_embedding_transport("http://host.docker.internal:8090/v1")

    assert seen == [("host.docker.internal", 8090)]


def test_rejects_public_http_when_enforcement_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    _force_public_network_enforcement(monkeypatch, True)
    _force_resolved_addresses(monkeypatch, {IPv4Address("93.184.216.34")})

    with pytest.raises(ValueError, match="公网图片嵌入服务必须使用 HTTPS；仅本机或内网私网地址允许 HTTP"):
        validate_image_embedding_transport("http://example.com/v1")


def test_allows_public_http_when_enforcement_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    _force_public_network_enforcement(monkeypatch, False)
    _force_resolved_addresses(monkeypatch, {IPv4Address("93.184.216.34")})

    validate_image_embedding_transport("http://example.com/v1")


@pytest.mark.asyncio
async def test_async_transport_validation_offloads_dns_and_disk_read(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    import threading

    from src.llm_models.openai_compat import validate_image_embedding_transport_async

    calling_threads: list[int] = []
    main_thread = threading.get_ident()

    def record_enforce(_flag: object) -> bool:
        calling_threads.append(threading.get_ident())
        return True

    def record_resolve(_host: str, _port: int) -> Set[IPv4Address]:
        calling_threads.append(threading.get_ident())
        return {IPv4Address("172.18.0.5")}

    monkeypatch.setattr(network_security, "_should_enforce_public_network", record_enforce)
    monkeypatch.setattr(network_security, "_resolve_ip_addresses", record_resolve)

    # localhost 与私有 IP 字面量快速放行，不触发读盘和 DNS
    await validate_image_embedding_transport_async("http://localhost:8090/v1")
    await validate_image_embedding_transport_async("http://127.0.0.1:8090/v1")
    assert calling_threads == []

    # 非 IP 域名必须进入 asyncio.to_thread，不能在事件循环线程直接阻塞
    await validate_image_embedding_transport_async("http://internal-vision.local:8090/v1")
    assert len(calling_threads) == 2
    assert all(thread_id != main_thread for thread_id in calling_threads)
    await asyncio.sleep(0)
