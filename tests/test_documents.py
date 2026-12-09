"""Verify fixture ranking and the pinned DocIntel search wire contract."""

import json

import httpx
import pytest

from nova_databridge.contracts import DocumentQuery
from nova_databridge.documents import (
    DocIntelDocuments,
    DocumentBackendError,
    StandaloneDocuments,
)


pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def test_standalone_rank_and_version_filters() -> None:
    backend = StandaloneDocuments()
    request = DocumentQuery(query="simulator inspection", document_id="NDB-MNT-NVM-101")
    result = await backend.search(request)
    assert result == await backend.search(request)
    assert (
        result.backend == "standalone" and result.score_kind == "token_overlap_fraction"
    )
    assert [(hit.rank, hit.version, hit.score) for hit in result.hits] == [
        (1, "2.0", 1.0)
    ]
    historical = await backend.search(DocumentQuery(query="inspection", version="1.0"))
    assert historical.hits[0].page_number == 1 and historical.hits[0].version == "1.0"
    assert not (await backend.search(DocumentQuery(query="???"))).hits


async def test_docintel_sends_the_actual_request_and_maps_citations() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and request.url.path == "/api/v1/search"
        assert request.headers["authorization"] == "Bearer service-token"
        assert json.loads(request.content) == {
            "query": "inspection",
            "strategy": "bm25",
            "top_k": 1,
            "document_id": "NOV-MNT-NVM-101",
            "version": "2.0",
            "include_history": False,
        }
        return httpx.Response(
            200,
            json={
                "strategy": "bm25",
                "hits": [
                    {
                        "rank": 1,
                        "score": 4.25,
                        "source": {
                            "document_id": "NOV-MNT-NVM-101",
                            "artifact_id": "NOV-MNT-NVM-101-v2.0",
                            "chunk_id": "NOV-MNT-NVM-101-v2.0-p2",
                            "version": "2.0",
                            "page_number": 2,
                            "text": "q" * 801,
                            "classification": "Synthetic training data",
                            "authorized_roles": ["test-role"],
                        },
                    }
                ],
            },
        )

    backend = DocIntelDocuments(
        "http://127.0.0.1:8800", "service-token", transport=httpx.MockTransport(handle)
    )
    data = await backend.search(
        DocumentQuery(
            query="inspection", top_k=1, document_id="NOV-MNT-NVM-101", version="2.0"
        )
    )
    hit = data.hits[0]
    assert data.backend == "docintel_http" and data.score_kind == "bm25"
    assert (hit.artifact_id, hit.version, hit.page_number, hit.rank, hit.score) == (
        "NOV-MNT-NVM-101-v2.0",
        "2.0",
        2,
        1,
        4.25,
    )
    assert len(hit.source_excerpt) == 800 and hit.excerpt_truncated
    assert "test-role" not in data.model_dump_json()


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (307, "upstream_unavailable"),
        (401, "upstream_denied"),
        (403, "upstream_denied"),
        (429, "upstream_rate_limited"),
        (504, "timeout"),
        (503, "upstream_unavailable"),
    ],
)
async def test_docintel_failures_are_explicit_and_never_fall_back(
    status: int, code: str
) -> None:
    calls = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        return httpx.Response(
            status,
            headers={"Location": "https://elsewhere.example/search"},
            text="untrusted detail",
        )

    backend = DocIntelDocuments(
        "http://127.0.0.1:8800", "service-token", transport=httpx.MockTransport(handle)
    )
    with pytest.raises(DocumentBackendError, match=code):
        await backend.search(DocumentQuery(query="inspection"))
    assert calls == ["127.0.0.1"]


@pytest.mark.parametrize(
    "body", [b"x" * (256 * 1024 + 1), b'{"strategy":"bm25","hits":[{"rank":1}]}']
)
async def test_docintel_rejects_unusable_replies(body: bytes) -> None:
    backend = DocIntelDocuments(
        "https://docintel.example",
        "service-token",
        allowed_origins=frozenset({"https://docintel.example"}),
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, content=body)
        ),
    )
    with pytest.raises(DocumentBackendError, match="invalid_upstream_response"):
        await backend.search(DocumentQuery(query="inspection"))
