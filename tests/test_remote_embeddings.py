"""Tests for the OpenAI-compatible remote embedding backend.

These cover ``RemoteEmbeddingService``, the ``build_embedding_service`` factory,
the backend-aware ``effective_embedding_model``, and the config plumbing. No real
network or model is touched: ``urllib.request.urlopen`` is replaced with a fake
endpoint that records requests and returns deterministic vectors.

The fake encodes each input text into a vector whose first component is
``sum(map(ord, text))`` and emits the ``data`` list in scrambled ``index`` order,
so tests prove the service (a) sorts by ``index`` to restore input order and
(b) preserves order across chunked batch requests.
"""

import json
from typing import Any

import pytest

from harbor_ledger_memory.services import embeddings as module


def _vec(text: str) -> tuple[float, float, float]:
    return (float(sum(map(ord, text))), 1.0, 2.0)


class _FakeResponse:
    """Context-manager response whose ``read()`` yields JSON bytes."""

    def __init__(self, body: dict[str, Any]) -> None:
        self._payload = json.dumps(body).encode("utf-8")

    def read(self) -> bytes:
        return self._payload

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *args: object) -> bool:
        return False


class _FakeEndpoint:
    """Records each request; returns text-identity vectors in scrambled order."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []

    def __call__(self, request: Any, timeout: float = 0) -> _FakeResponse:
        body = json.loads(request.data.decode("utf-8"))
        headers = {str(k).lower(): v for k, v in dict(request.headers).items()}
        self.requests.append(
            {"url": request.full_url, "body": body, "headers": headers}
        )
        inputs = body["input"]
        if isinstance(inputs, str):
            inputs = [inputs]
        # Emit highest index first to prove the service re-sorts by index.
        data = [
            {"index": i, "embedding": list(_vec(inputs[i]))}
            for i in range(len(inputs) - 1, -1, -1)
        ]
        return _FakeResponse({"data": data, "model": body["model"]})


@pytest.fixture
def endpoint(monkeypatch: pytest.MonkeyPatch) -> _FakeEndpoint:
    fake = _FakeEndpoint()
    monkeypatch.setattr(module.urllib.request, "urlopen", fake)
    return fake


class TestRemoteEmbeddingService:
    def test_encode_posts_to_embeddings_endpoint(
        self, endpoint: _FakeEndpoint
    ) -> None:
        service = module.RemoteEmbeddingService("qwen-8b", "http://gpu:30068/v1")
        vector = service.encode("a")
        assert vector == _vec("a")
        assert len(endpoint.requests) == 1
        request = endpoint.requests[0]
        assert request["url"] == "http://gpu:30068/v1/embeddings"
        assert request["body"]["model"] == "qwen-8b"
        assert request["body"]["input"] == ["a"]

    def test_encode_batch_sorts_by_index(self, endpoint: _FakeEndpoint) -> None:
        service = module.RemoteEmbeddingService("m", "http://gpu/v1")
        vectors = service.encode_batch(["a", "b", "c"])
        assert vectors == [_vec("a"), _vec("b"), _vec("c")]

    def test_encode_batch_chunks_large_inputs(
        self, endpoint: _FakeEndpoint
    ) -> None:
        service = module.RemoteEmbeddingService("m", "http://gpu/v1", batch_size=2)
        texts = ["a", "b", "c", "d", "e"]
        vectors = service.encode_batch(texts)
        # Order is preserved across chunk boundaries.
        assert vectors == [_vec(t) for t in texts]
        assert len(endpoint.requests) == 3  # 2 + 2 + 1

    def test_api_key_sets_authorization_header(
        self, endpoint: _FakeEndpoint
    ) -> None:
        key = "abc123"
        service = module.RemoteEmbeddingService("m", "http://gpu/v1", key)
        service.encode("x")
        auth = endpoint.requests[0]["headers"]["authorization"]
        # The key is carried through, and the scheme prefix is present.
        assert key in auth
        assert auth.split()[0].lower() == "bearer"

    def test_no_auth_header_without_api_key(self, endpoint: _FakeEndpoint) -> None:
        service = module.RemoteEmbeddingService("m", "http://gpu/v1")
        service.encode("x")
        headers = endpoint.requests[0]["headers"]
        assert "authorization" not in headers

    def test_blob_round_trip(self) -> None:
        service = module.RemoteEmbeddingService("m", "http://gpu/v1")
        vector = (1.5, -2.25, 3.0)
        assert service.from_blob(service.to_blob(vector)) == vector

    def test_requires_base_url(self) -> None:
        with pytest.raises(ValueError):
            module.RemoteEmbeddingService("m", "")

    def test_mismatched_vector_count_raises(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def short(request: Any, timeout: float = 0) -> _FakeResponse:
            return _FakeResponse({"data": [{"index": 0, "embedding": [0.0]}]})

        monkeypatch.setattr(module.urllib.request, "urlopen", short)
        service = module.RemoteEmbeddingService("m", "http://gpu/v1")
        with pytest.raises(RuntimeError):
            service.encode_batch(["a", "b"])


class TestBuildEmbeddingService:
    def test_openai_backend_returns_remote(self) -> None:
        service = module.build_embedding_service(
            "qwen-8b", backend="openai", base_url="http://gpu/v1"
        )
        assert isinstance(service, module.RemoteEmbeddingService)

    def test_local_backend_returns_local(self) -> None:
        service = module.build_embedding_service("all-MiniLM-L6-v2")
        assert isinstance(service, module.EmbeddingService)


class TestEffectiveEmbeddingModelBackend:
    def test_openai_with_base_url_returns_model(self) -> None:
        result = module.effective_embedding_model(
            "qwen-8b", backend="openai", base_url="http://gpu/v1"
        )
        assert result == "qwen-8b"

    def test_openai_without_base_url_disables(self) -> None:
        result = module.effective_embedding_model(
            "qwen-8b", backend="openai", base_url=None
        )
        assert result is None

    def test_none_model_returns_none(self) -> None:
        assert module.effective_embedding_model(None, backend="openai") is None


class TestEmbeddingBackendConfig:
    def test_default_backend_is_local(self) -> None:
        from harbor_ledger_memory.config import MemorySettings

        assert MemorySettings().embedding_backend == "local"

    def test_openai_backend_accepted(self) -> None:
        from harbor_ledger_memory.config import MemorySettings

        settings = MemorySettings(
            embedding_backend="openai",
            embedding_base_url="http://gpu/v1",
            embedding_model="qwen-8b",
        )
        assert settings.embedding_backend == "openai"
        assert settings.embedding_base_url == "http://gpu/v1"

    def test_invalid_backend_rejected(self) -> None:
        from harbor_ledger_memory.config import MemorySettings

        with pytest.raises(Exception):
            MemorySettings(embedding_backend="cuda")

    def test_backend_case_normalized(self) -> None:
        from harbor_ledger_memory.config import MemorySettings

        assert MemorySettings(embedding_backend="OPENAI").embedding_backend == "openai"