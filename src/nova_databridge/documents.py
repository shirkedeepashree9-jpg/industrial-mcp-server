"""Deterministic local documents and the DocIntel retrieval HTTP contract."""

import asyncio
import os
import re
from time import monotonic
from typing import Annotated, Literal, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from nova_databridge.contracts import (
    DocumentData,
    DocumentHit,
    DocumentId,
    DocumentQuery,
    ErrorCode,
    Version,
)
from nova_databridge.security import CURRENT_REQUEST


EXCERPT_LIMIT = 800
UPSTREAM_BODY_LIMIT = 256 * 1024
CATALOG_LIMIT = 100
TOKEN_PATTERN = re.compile(r"[a-z0-9]+")
ArtifactId = Annotated[
    str,
    Field(
        strict=True,
        max_length=128,
        pattern=r"^[A-Z0-9]+(?:-[A-Z0-9]+)*-v[0-9]+\.[0-9]+$",
    ),
]
DocumentCategory = Literal[
    "equipment_manual",
    "maintenance",
    "quality_policy",
    "incident_report",
    "operating_procedure",
]


class DocumentBackendError(RuntimeError):
    def __init__(self, code: ErrorCode) -> None:
        super().__init__(code)
        self.code = code


class DocumentBackend(Protocol):
    async def search(self, request: DocumentQuery) -> DocumentData: ...

    async def catalog(self) -> "DocumentCatalog": ...


class CatalogDocument(BaseModel):
    document_id: DocumentId
    artifact_id: ArtifactId
    title: str = Field(strict=True, min_length=1, max_length=250)
    version: Version
    category: DocumentCategory
    source_availability: Literal["bundled_excerpt", "indexed_pages", "unavailable"]


class DocumentCatalog(BaseModel):
    schema_version: Literal[1] = 1
    synthetic: Literal[True] = True
    backend: Literal["standalone", "docintel_http"]
    documents: tuple[CatalogDocument, ...] = Field(max_length=CATALOG_LIMIT)
    truncated: bool = False
    untrusted_content: Literal[True] = True


class SourceChunk(BaseModel):
    document_id: DocumentId
    artifact_id: str = Field(strict=True, min_length=1, max_length=128)
    chunk_id: str = Field(strict=True, min_length=1, max_length=256)
    version: Version
    page_number: int = Field(strict=True, gt=0)
    text: str = Field(strict=True, min_length=1)

    def hit(self, rank: int, score: float) -> DocumentHit:
        return DocumentHit(
            document_id=self.document_id,
            artifact_id=self.artifact_id,
            chunk_id=self.chunk_id,
            version=self.version,
            page_number=self.page_number,
            source_excerpt=self.text[:EXCERPT_LIMIT],
            excerpt_truncated=len(self.text) > EXCERPT_LIMIT,
            rank=rank,
            score=score,
        )


class SyntheticChunk(SourceChunk):
    status: Literal["current", "superseded"]
    title: str
    category: DocumentCategory


FIXTURES = (
    SyntheticChunk(
        document_id="NDB-MNT-NVM-101",
        artifact_id="NDB-MNT-NVM-101-v2.0",
        chunk_id="NDB-MNT-NVM-101-v2.0-p2",
        version="2.0",
        page_number=2,
        status="current",
        title="Lumen Axial Sorter simulator inspection",
        category="maintenance",
        text="The Lumen Axial Sorter simulator inspection records a fixture review and an observation in the training ledger.",
    ),
    SyntheticChunk(
        document_id="NDB-MNT-NVM-101",
        artifact_id="NDB-MNT-NVM-101-v1.0",
        chunk_id="NDB-MNT-NVM-101-v1.0-p1",
        version="1.0",
        page_number=1,
        status="superseded",
        title="Lumen Axial Sorter simulator inspection",
        category="maintenance",
        text="The archived Lumen Axial Sorter simulator inspection records a training ledger review.",
    ),
    SyntheticChunk(
        document_id="NDB-QA-NVM-105",
        artifact_id="NDB-QA-NVM-105-v1.0",
        chunk_id="NDB-QA-NVM-105-v1.0-p1",
        version="1.0",
        page_number=1,
        status="current",
        title="Sable Gauge Array quality score",
        category="quality_policy",
        text="The Sable Gauge Array quality score is a fictional points reading. Yield and defect rates are absent from this exercise.",
    ),
)


class StandaloneDocuments:
    async def catalog(self) -> DocumentCatalog:
        documents = {
            chunk.artifact_id: CatalogDocument(
                document_id=chunk.document_id,
                artifact_id=chunk.artifact_id,
                title=chunk.title,
                version=chunk.version,
                category=chunk.category,
                source_availability="bundled_excerpt",
            )
            for chunk in FIXTURES
        }
        return DocumentCatalog(
            backend="standalone",
            documents=tuple(documents[key] for key in sorted(documents)),
        )

    async def search(self, request: DocumentQuery) -> DocumentData:
        words = set(TOKEN_PATTERN.findall(request.query.lower()))
        scored: list[tuple[int, SyntheticChunk]] = []
        for chunk in FIXTURES:
            if (
                request.document_id is not None
                and chunk.document_id != request.document_id
            ):
                continue
            if request.version is not None:
                if request.version != chunk.version:
                    continue
            elif not request.include_history and chunk.status == "superseded":
                continue
            overlap = len(words.intersection(TOKEN_PATTERN.findall(chunk.text.lower())))
            if overlap:
                scored.append((overlap, chunk))
        scored.sort(
            key=lambda item: (-item[0], item[1].artifact_id, item[1].page_number)
        )
        hits = tuple(
            chunk.hit(rank, overlap / len(words))
            for rank, (overlap, chunk) in enumerate(scored[: request.top_k], 1)
        )
        return DocumentData(
            backend="standalone", score_kind="token_overlap_fraction", hits=hits
        )


class DocIntelSource(SourceChunk):
    model_config = ConfigDict(hide_input_in_errors=True)

    classification: Literal["Synthetic training data"]


class DocIntelHit(BaseModel):
    source: DocIntelSource
    rank: int = Field(strict=True, ge=1)
    score: float = Field(strict=True, allow_inf_nan=False)


class DocIntelResult(BaseModel):
    strategy: Literal["bm25"]
    hits: list[DocIntelHit] = Field(max_length=10)


class DocIntelCatalogPage(BaseModel):
    documents: list[dict[str, object]] = Field(max_length=CATALOG_LIMIT)
    total: int = Field(strict=True, ge=0)


class DocIntelMetadata(BaseModel):
    document_id: DocumentId
    artifact_id: ArtifactId
    title: str = Field(strict=True, min_length=1, max_length=250)
    version: Version
    category: DocumentCategory = Field(validation_alias="document_type")
    page_count: int = Field(strict=True, ge=0)

    def catalog_entry(self) -> CatalogDocument:
        return CatalogDocument(
            document_id=self.document_id,
            artifact_id=self.artifact_id,
            title=self.title,
            version=self.version,
            category=self.category,
            source_availability="indexed_pages" if self.page_count else "unavailable",
        )


class DocIntelDocuments:
    def __init__(
        self,
        origin: str,
        bearer_token: str,
        *,
        allowed_origins: frozenset[str] = frozenset(),
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        url = self._parse_origin(origin)
        approved = {self._parse_origin(value) for value in allowed_origins}
        if url.host not in {"127.0.0.1", "::1"} and (
            url.scheme != "https" or url not in approved
        ):
            raise ValueError(
                "DocIntel requires a literal loopback origin or an explicitly approved HTTPS origin."
            )
        if (
            not bearer_token
            or len(bearer_token) > 4096
            or not bearer_token.isascii()
            or any(c.isspace() for c in bearer_token)
        ):
            raise ValueError("Configure a valid DocIntel bearer token.")
        self._origin = url
        self._token = SecretStr(bearer_token)
        self._transport = transport

    @staticmethod
    def _parse_origin(origin: str) -> httpx.URL:
        try:
            url = httpx.URL(origin)
        except httpx.InvalidURL:
            raise ValueError("Invalid DocIntel origin.") from None
        if (
            not url.host
            or url.path != "/"
            or url.userinfo
            or url.query
            or url.fragment
            or url.scheme not in {"http", "https"}
        ):
            raise ValueError("Invalid DocIntel origin.")
        return url.copy_with(path="/")

    async def search(self, request: DocumentQuery) -> DocumentData:
        body = request.model_dump(exclude_none=True) | {"strategy": "bm25"}
        payload = await self._request("search", body=body)
        try:
            result = DocIntelResult.model_validate_json(payload)
        except ValidationError:
            raise DocumentBackendError("invalid_upstream_response") from None
        if len(result.hits) > request.top_k:
            raise DocumentBackendError("invalid_upstream_response")
        return DocumentData(
            backend="docintel_http",
            score_kind="bm25",
            hits=tuple(hit.source.hit(hit.rank, hit.score) for hit in result.hits),
        )

    async def catalog(self) -> DocumentCatalog:
        payload = await self._request(
            "catalog", params={"offset": 0, "limit": CATALOG_LIMIT}
        )
        try:
            page = DocIntelCatalogPage.model_validate_json(payload)
            documents = tuple(
                DocIntelMetadata.model_validate(item).catalog_entry()
                for item in page.documents
                if item.get("classification") == "Synthetic training data"
            )
        except ValidationError:
            raise DocumentBackendError("invalid_upstream_response") from None
        if page.total < len(page.documents) or (page.total and not page.documents):
            raise DocumentBackendError("invalid_upstream_response")
        return DocumentCatalog(
            backend="docintel_http",
            documents=documents,
            truncated=page.total > len(page.documents),
        )

    async def _request(
        self,
        endpoint: Literal["search", "catalog"],
        *,
        body: dict[str, object] | None = None,
        params: dict[str, int] | None = None,
    ) -> bytearray:
        method, path = {
            "search": ("POST", "/api/v1/search"),
            "catalog": ("GET", "/api/v1/documents"),
        }[endpoint]
        url = self._origin.copy_with(path=path)
        headers = {
            "Authorization": f"Bearer {self._token.get_secret_value()}",
            "Accept-Encoding": "identity",
        }
        timeout = 5.0
        if (context := CURRENT_REQUEST.get()) is not None:
            timeout = min(timeout, context.deadline - monotonic())
        if timeout <= 0:
            raise DocumentBackendError("timeout")
        try:
            async with (
                asyncio.timeout(timeout),
                httpx.AsyncClient(
                    timeout=timeout,
                    trust_env=False,
                    follow_redirects=False,
                    transport=self._transport,
                ) as client,
                client.stream(
                    method, url, headers=headers, json=body, params=params
                ) as response,
            ):
                if response.status_code in {401, 403}:
                    raise DocumentBackendError("upstream_denied")
                if response.status_code == 429:
                    raise DocumentBackendError("upstream_rate_limited")
                if response.status_code in {408, 504}:
                    raise DocumentBackendError("timeout")
                response.raise_for_status()
                payload = bytearray()
                async for part in response.aiter_bytes(chunk_size=8192):
                    if len(payload) + len(part) > UPSTREAM_BODY_LIMIT:
                        raise DocumentBackendError("invalid_upstream_response")
                    payload.extend(part)
        except (TimeoutError, httpx.TimeoutException):
            raise DocumentBackendError("timeout") from None
        except httpx.HTTPError:
            raise DocumentBackendError("upstream_unavailable") from None
        return payload


def configured_documents() -> DocumentBackend:
    origin = os.getenv("NOVA_DOCINTEL_URL")
    if origin:
        approved = frozenset(
            value.strip()
            for value in os.getenv("NOVA_DOCINTEL_ALLOWED_ORIGINS", "").split(",")
            if value.strip()
        )
        return DocIntelDocuments(
            origin,
            os.getenv("NOVA_DOCINTEL_BEARER_TOKEN", ""),
            allowed_origins=approved,
        )
    return StandaloneDocuments()
