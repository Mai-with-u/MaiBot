from __future__ import annotations

from types import SimpleNamespace

import asyncio

import numpy as np
import pytest

from src.A_memorix.core.embedding import api_adapter as api_adapter_module
from src.A_memorix.core.embedding.api_adapter import EmbeddingAPIAdapter
from src.A_memorix.core.utils.runtime_self_check import run_embedding_runtime_self_check


class _FakeEmbeddingClient:
    def __init__(self, *, natural_dimension: int = 12) -> None:
        self.natural_dimension = int(natural_dimension)
        self.requests = []

    async def get_embedding(self, request):
        self.requests.append(request)
        requested_dimension = request.extra_params.get("dimensions")
        if requested_dimension is None:
            requested_dimension = request.extra_params.get("output_dimensionality")
        dimension = int(requested_dimension or self.natural_dimension)
        return SimpleNamespace(embedding=[1.0] * dimension)


def _build_adapter(
    monkeypatch: pytest.MonkeyPatch,
    *,
    client_type: str,
    configured_dimension: int = 1024,
    effective_dimension: int | None = None,
    dimension_request_mode: str = "explicit",
    model_extra_params: dict | None = None,
):
    adapter = EmbeddingAPIAdapter(
        default_dimension=configured_dimension,
        dimension_request_mode=dimension_request_mode,
    )
    if effective_dimension is not None:
        adapter._dimension = int(effective_dimension)
        adapter._dimension_detected = True

    fake_client = _FakeEmbeddingClient()
    model_info = SimpleNamespace(
        name="embedding-model",
        api_provider="provider-1",
        model_identifier="embedding-model-id",
        extra_params=dict(model_extra_params or {}),
    )
    provider = SimpleNamespace(name="provider-1", client_type=client_type, base_url="https://example.test")

    monkeypatch.setattr(adapter, "_resolve_candidate_model_names", lambda: ["embedding-model"])
    monkeypatch.setattr(adapter, "_find_model_info", lambda model_name: model_info)
    monkeypatch.setattr(adapter, "_find_provider", lambda provider_name: provider)
    monkeypatch.setattr(
        api_adapter_module.client_registry,
        "get_client_class_instance",
        lambda api_provider, force_new=True: fake_client,
    )
    adapter._last_configuration_key = adapter._dimension_cache_key()
    return adapter, fake_client


def test_auto_embedding_fingerprint_uses_resolved_candidate_model(monkeypatch):
    adapter = EmbeddingAPIAdapter(default_dimension=8, model_name="auto")
    adapter._dimension = 8
    adapter._dimension_detected = True
    model_info_by_name = {
        "embedding-model": SimpleNamespace(
            name="embedding-model", api_provider="provider-1", model_identifier="model-id", extra_params={}
        ),
        "fallback-model": SimpleNamespace(
            name="fallback-model", api_provider="provider-2", model_identifier="fallback-id", extra_params={}
        ),
    }

    monkeypatch.setattr(adapter, "_resolve_candidate_model_names", lambda: ["embedding-model", "fallback-model"])
    monkeypatch.setattr(adapter, "_find_model_info", lambda model_name: model_info_by_name[model_name])

    monkeypatch.setattr(adapter, "_find_provider", lambda name: SimpleNamespace(base_url="https://example.test"))
    cold_fingerprint = adapter.get_embedding_fingerprint(dimension=8)
    adapter._last_success_model_name = "embedding-model"
    adapter._last_success_provider_name = "provider-1"
    observed_fingerprint = adapter.get_embedding_fingerprint(dimension=8)

    assert cold_fingerprint["model"] == "embedding-model"
    assert cold_fingerprint["provider"] == "provider-1"
    assert cold_fingerprint["source"] == "configured"
    assert observed_fingerprint["source"] == "observed"
    assert observed_fingerprint["model"] == "embedding-model"
    assert observed_fingerprint["provider"] == "provider-1"
    assert cold_fingerprint["hash"] == observed_fingerprint["hash"]


def test_fingerprint_tracks_actual_model_endpoint_and_embedding_parameters(monkeypatch):
    adapter, _client = _build_adapter(monkeypatch, client_type="openai", effective_dimension=8)
    model = adapter._find_model_info("embedding-model")
    provider = adapter._find_provider("provider-1")
    fingerprints = [adapter.get_embedding_fingerprint(dimension=8)["hash"]]
    model.model_identifier = "new-model-id"
    fingerprints.append(adapter.get_embedding_fingerprint(dimension=8)["hash"])
    provider.base_url = "https://new.example.test"
    fingerprints.append(adapter.get_embedding_fingerprint(dimension=8)["hash"])
    model.extra_params["task_type"] = "RETRIEVAL_DOCUMENT"
    fingerprints.append(adapter.get_embedding_fingerprint(dimension=8)["hash"])
    assert len(set(fingerprints)) == 4


@pytest.mark.asyncio
async def test_adapter_reload_restores_model_identity_with_cached_vectors(monkeypatch):
    monkeypatch.setattr(EmbeddingAPIAdapter, "_GLOBAL_DIMENSION_CACHE", {})
    monkeypatch.setattr(EmbeddingAPIAdapter, "_GLOBAL_TEXT_EMBEDDING_CACHE", {})
    first, _client = _build_adapter(monkeypatch, client_type="openai")
    first.enable_cache = True
    vector = await first.encode("runtime self check")
    fingerprint = first.get_embedding_fingerprint()
    second, new_client = _build_adapter(monkeypatch, client_type="openai")
    second.enable_cache = True
    cached_vector = await second.encode("runtime self check")
    assert new_client.requests == []
    np.testing.assert_array_equal(cached_vector, vector)
    assert second.get_embedding_fingerprint()["source"] == "observed"
    assert second.get_embedding_fingerprint()["hash"] == fingerprint["hash"]


@pytest.mark.asyncio
async def test_encode_does_not_send_dimension_by_default_for_openai_provider(monkeypatch):
    adapter, fake_client = _build_adapter(
        monkeypatch,
        client_type="openai",
        configured_dimension=1024,
        effective_dimension=1024,
        model_extra_params={"task_type": "SEMANTIC_SIMILARITY"},
    )

    embedding = await adapter.encode("北塔木梯")

    request = fake_client.requests[-1]
    assert "dimensions" not in request.extra_params
    assert "output_dimensionality" not in request.extra_params
    assert request.extra_params["task_type"] == "SEMANTIC_SIMILARITY"
    assert embedding.shape == (fake_client.natural_dimension,)


@pytest.mark.asyncio
async def test_encode_uses_canonical_dimension_when_request_mode_is_always(monkeypatch):
    adapter, fake_client = _build_adapter(
        monkeypatch,
        client_type="openai",
        configured_dimension=1024,
        effective_dimension=1024,
        dimension_request_mode="always",
        model_extra_params={"task_type": "SEMANTIC_SIMILARITY"},
    )

    embedding = await adapter.encode("北塔木梯")

    request = fake_client.requests[-1]
    assert request.extra_params["dimensions"] == 1024
    assert "output_dimensionality" not in request.extra_params
    assert request.extra_params["task_type"] == "SEMANTIC_SIMILARITY"
    assert embedding.shape == (1024,)


@pytest.mark.asyncio
async def test_encode_explicit_dimension_override_wins(monkeypatch):
    adapter, fake_client = _build_adapter(
        monkeypatch,
        client_type="openai",
        configured_dimension=1024,
        effective_dimension=1024,
    )

    embedding = await adapter.encode("海潮图", dimensions=256)

    request = fake_client.requests[-1]
    assert request.extra_params["dimensions"] == 256
    assert "output_dimensionality" not in request.extra_params
    assert embedding.shape == (256,)


@pytest.mark.asyncio
async def test_encode_maps_dimension_to_gemini_output_dimensionality(monkeypatch):
    adapter, fake_client = _build_adapter(
        monkeypatch,
        client_type="gemini",
        configured_dimension=1024,
        effective_dimension=768,
        dimension_request_mode="always",
    )

    embedding = await adapter.encode("广播站")

    request = fake_client.requests[-1]
    assert request.extra_params["output_dimensionality"] == 768
    assert "dimensions" not in request.extra_params
    assert embedding.shape == (768,)


@pytest.mark.asyncio
async def test_encode_explicit_mode_maps_explicit_dimension_to_gemini(monkeypatch):
    adapter, fake_client = _build_adapter(
        monkeypatch,
        client_type="gemini",
        configured_dimension=1024,
        effective_dimension=768,
    )

    embedding = await adapter.encode("广播站", dimensions=512)

    request = fake_client.requests[-1]
    assert request.extra_params["output_dimensionality"] == 512
    assert "dimensions" not in request.extra_params
    assert embedding.shape == (512,)


@pytest.mark.asyncio
async def test_encode_never_mode_ignores_explicit_dimension(monkeypatch):
    adapter, fake_client = _build_adapter(
        monkeypatch,
        client_type="openai",
        configured_dimension=1024,
        effective_dimension=1024,
        dimension_request_mode="never",
    )

    embedding = await adapter.encode("不改维度", dimensions=256)

    request = fake_client.requests[-1]
    assert "dimensions" not in request.extra_params
    assert "output_dimensionality" not in request.extra_params
    assert embedding.shape == (fake_client.natural_dimension,)


@pytest.mark.asyncio
async def test_encode_does_not_force_dimension_for_unsupported_provider(monkeypatch):
    adapter, fake_client = _build_adapter(
        monkeypatch,
        client_type="custom",
        configured_dimension=1024,
        effective_dimension=640,
        model_extra_params={
            "dimensions": 999,
            "output_dimensionality": 888,
            "custom_flag": "keep-me",
        },
    )

    embedding = await adapter.encode("蓝漆铁盒")

    request = fake_client.requests[-1]
    assert "dimensions" not in request.extra_params
    assert "output_dimensionality" not in request.extra_params
    assert request.extra_params["custom_flag"] == "keep-me"
    assert embedding.shape == (fake_client.natural_dimension,)


@pytest.mark.asyncio
async def test_runtime_self_check_reports_requested_dimension_without_explicit_override():
    class _FakeEmbeddingManager:
        def __init__(self) -> None:
            self.detected_dimension = 384
            self.encode_calls = []

        async def _detect_dimension(self) -> int:
            return self.detected_dimension

        def get_requested_dimension(self) -> int:
            return self.detected_dimension

        async def encode(self, text, *, use_cache=True):
            self.encode_calls.append((text, use_cache))
            return np.ones(self.detected_dimension, dtype=np.float32)

    manager = _FakeEmbeddingManager()

    report = await run_embedding_runtime_self_check(
        config={"embedding": {"dimension": 1024}},
        vector_store=SimpleNamespace(dimension=384),
        embedding_manager=manager,
    )

    assert report["ok"] is True
    assert report["configured_dimension"] == 1024
    assert report["requested_dimension"] == 384
    assert report["detected_dimension"] == 384
    assert report["encoded_dimension"] == 384
    assert manager.encode_calls == [("A_Memorix runtime self check", False)]


@pytest.mark.asyncio
async def test_encode_batch_keeps_batch_local_indexes_when_cache_hits_previous_batch(monkeypatch):
    adapter, client = _build_adapter(monkeypatch, client_type="openai", configured_dimension=4, effective_dimension=4)
    adapter.enable_cache = True
    monkeypatch.setattr(EmbeddingAPIAdapter, "_GLOBAL_TEXT_EMBEDDING_CACHE", {})

    async def fake_get_embedding(request):
        base = float(ord(request.embedding_input[0]))
        return SimpleNamespace(embedding=[base, base + 1.0, base + 2.0, base + 3.0])

    monkeypatch.setattr(client, "get_embedding", fake_get_embedding)

    embeddings = await adapter.encode(["A", "B", "A", "C"], batch_size=2)

    assert embeddings.shape == (4, 4)
    assert np.array_equal(embeddings[0], embeddings[2])
    assert embeddings[1][0] == float(ord("B"))
    assert embeddings[3][0] == float(ord("C"))


@pytest.mark.asyncio
async def test_failed_batch_finishes_inflight_calls_and_caches_successes(monkeypatch):
    adapter, client = _build_adapter(monkeypatch, client_type="openai", configured_dimension=4, effective_dimension=4)
    adapter.enable_cache = True
    monkeypatch.setattr(EmbeddingAPIAdapter, "_GLOBAL_TEXT_EMBEDDING_CACHE", {})
    calls = []
    async def encode(request):
        text = request.embedding_input
        calls.append(text)
        if text == "bad" and calls.count("bad") == 1:
            raise RuntimeError("simulated transient failure")
        await asyncio.sleep(0)
        return SimpleNamespace(embedding=[1.0] * 4)
    monkeypatch.setattr(client, "get_embedding", encode)
    with pytest.raises(RuntimeError):
        await adapter._encode_batch_internal(["bad", "good"], batch_size=2, dimensions=4)
    vectors = await adapter._encode_batch_internal(["bad", "good"], batch_size=2, dimensions=4)
    assert vectors.shape == (2, 4)
    assert calls.count("bad") == 2
    assert calls.count("good") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("active", ["A", "B"])
async def test_rebuild_identity_reuses_vector_fingerprint_and_ignores_unused_backups(monkeypatch, active):
    adapter = EmbeddingAPIAdapter(default_dimension=8)
    candidates = ["A", "B", "C"]
    models = {
        name: SimpleNamespace(name=name, api_provider=f"provider-{name}", model_identifier=name, extra_params={})
        for name in candidates
    }
    providers = {
        info.api_provider: SimpleNamespace(base_url="https://example.test", client_type="openai", api_key="old")
        for info in models.values()
    }
    monkeypatch.setattr(adapter, "_resolve_candidate_model_names", lambda: list(candidates))
    monkeypatch.setattr(adapter, "_find_model_info", lambda name: models[name])
    monkeypatch.setattr(adapter, "_find_provider", lambda name: providers[name])
    monkeypatch.setattr(api_adapter_module.client_registry, "get_client_class_instance", lambda provider: object())
    async def request(client, model_info, text, extra_params):
        if active == "B" and model_info.name == "A":
            raise RuntimeError("primary unavailable")
        return SimpleNamespace(embedding=[1.0] * 8)
    monkeypatch.setattr(adapter, "_request_with_retry", request)
    await adapter._get_embedding_direct("test")
    baseline = adapter.get_embedding_configuration_key()
    assert baseline == adapter.get_embedding_fingerprint()["hash"]

    candidates[:] = ["A", "C", "B"]
    assert adapter.get_embedding_configuration_key() == baseline
    assert adapter.get_embedding_fingerprint()["hash"] == baseline
    candidates[:] = ["A", "B", "C"]
    providers[models[active].api_provider].api_key = "new"
    assert adapter.get_embedding_configuration_key() == baseline

    # 同 URL、同维度，仅更换当前模型的提供商名称，也按正常指纹规则判为变化。
    providers["new-provider"] = providers[models[active].api_provider]
    models[active].api_provider = "new-provider"
    changed = adapter.get_embedding_configuration_key()
    assert changed != baseline
    await adapter._get_embedding_direct("test")
    assert adapter.get_embedding_fingerprint()["hash"] == changed

    # 首选模型换成 C，即使旧模型仍在备用列表中，也须立即检测而非等待旧请求完成。
    candidates[:] = ["C", "A", "B"]
    new_primary = adapter.get_embedding_configuration_key()
    assert new_primary != changed
    await adapter._get_embedding_direct("test")
    assert adapter.get_embedding_fingerprint()["hash"] == new_primary
