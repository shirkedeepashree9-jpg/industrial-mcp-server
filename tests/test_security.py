"""Verify local trust, authorization, request budgets, and safe boundaries over MCP."""

import asyncio
import json
import logging
import sqlite3
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, closing
from datetime import timedelta
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import McpError
from pydantic import AnyUrl
from starlette.applications import Starlette

from nova_databridge.contracts import DocumentData, DocumentQuery
from nova_databridge.database.repository import DatabaseAdapter
from nova_databridge.database.seed import generate_database
from nova_databridge.documents import DocIntelDocuments, StandaloneDocuments
from nova_databridge.resources import (
    DATABASE_SCHEMA_URI,
    DOCUMENT_CATALOG_URI,
    EQUIPMENT_CATALOG_URI,
)
from nova_databridge.security import (
    RateWindow,
    RequestContext,
    SecurityConfig,
    current_request,
)
from nova_databridge.server import create_server


pytestmark = pytest.mark.anyio
URL = "http://127.0.0.1:8000/mcp"
TOKENS = {
    role: f"test-{role}-opaque-credential"
    for role in ("viewer", "engineer", "quality_analyst", "admin")
}
MACHINE = "AUR-NVM-101-01"
DETAILS = {"query_type": "machine_details", "machine_id": MACHINE}
WINDOW = {
    "machine_id": MACHINE,
    "start": "2025-08-01T00:00:00Z",
    "end": "2025-08-02T00:00:00Z",
}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="module")
def db_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("security") / "fixture.sqlite3"
    generate_database(path)
    return path


def make_app(
    db_path: Path, *, documents: StandaloneDocuments | None = None, **limits: object
) -> Starlette:
    security = SecurityConfig.model_validate(
        {
            "http": [
                {
                    "identity": f"local-{role}",
                    "roles": [role],
                    "allowed_plants": ["AUR"],
                    "allowed_machines": [MACHINE],
                    "token": token,
                }
                for role, token in TOKENS.items()
            ],
            "limits": limits,
        }
    )
    return create_server(
        database=DatabaseAdapter(db_path),
        documents=documents if documents is not None else StandaloneDocuments(),
        security_config=security,
    ).streamable_http_app()


@asynccontextmanager
async def session(
    app: Starlette, role: str | None = None, **headers: str
) -> AsyncIterator[ClientSession]:
    if role is not None:
        headers["Authorization"] = f"Bearer {TOKENS[role]}"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), headers=headers
    ) as http:
        async with streamable_http_client(URL, http_client=http) as (read, write, _):
            async with ClientSession(
                read, write, read_timeout_seconds=timedelta(seconds=5)
            ) as client:
                await client.initialize()
                yield client


async def call(client: ClientSession, name: str, **arguments: object) -> dict:
    result = await client.call_tool(name, {"request": arguments})
    payload = result.structuredContent
    assert payload is not None
    assert UUID(payload["request_id"]).version == 4
    assert result.isError == (payload["status"] == "error")
    return payload


async def test_missing_credentials_and_forged_role_fail_closed(db_path: Path) -> None:
    app = make_app(db_path)
    async with (
        app.router.lifespan_context(app),
        session(app, **{"X-Role": "admin", "X-User": "root"}) as client,
    ):
        assert not (await client.list_tools()).tools
        assert not (await client.list_resources()).resources
        assert not (await client.list_prompts()).prompts
        assert (await call(client, "query_operational_data", **DETAILS))["error"][
            "code"
        ] == "access_denied"
        with pytest.raises(McpError) as denied:
            await client.read_resource(AnyUrl(DATABASE_SCHEMA_URI))
        assert denied.value.error.data["code"] == "access_denied"


async def test_multiple_authorization_headers_are_rejected(db_path: Path) -> None:
    app = make_app(db_path)
    headers = [
        ("Authorization", f"Bearer {TOKENS['viewer']}"),
        ("Authorization", f"Bearer {TOKENS['admin']}"),
    ]
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            headers=headers,
        ) as http,
    ):
        async with streamable_http_client(URL, http_client=http) as (read, write, _):
            async with ClientSession(read, write) as client:
                await client.initialize()
                assert not (await client.list_tools()).tools
                assert (await call(client, "query_operational_data", **DETAILS))[
                    "error"
                ]["code"] == "access_denied"


async def test_stdio_requires_an_explicit_trusted_identity() -> None:
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "nova_databridge.server"], env={}
    )
    async with (
        stdio_client(params) as (read, write),
        ClientSession(read, write) as client,
    ):
        await client.initialize()
        assert not (await client.list_tools()).tools
        assert (await call(client, "search_documents", query="synthetic inspection"))[
            "error"
        ]["code"] == "access_denied"


async def test_capability_matrix_for_all_roles_and_escalation_attempts(
    db_path: Path,
) -> None:
    app = make_app(db_path)
    async with app.router.lifespan_context(app):
        async with session(app, "viewer", **{"X-Role": "admin"}) as viewer:
            assert [
                str(item.uri) for item in (await viewer.list_resources()).resources
            ] == [DOCUMENT_CATALOG_URI]
            assert (await call(viewer, "search_documents", query="inspection"))[
                "error"
            ]["code"] == "access_denied"
            with pytest.raises(McpError) as denied:
                await viewer.read_resource(AnyUrl(EQUIPMENT_CATALOG_URI))
            assert denied.value.error.data["code"] == "access_denied"
        async with session(app, "engineer") as engineer:
            assert (await call(engineer, "generate_quality_report", **WINDOW))["error"][
                "code"
            ] == "access_denied"
            forged = await call(
                engineer,
                "query_operational_data",
                **DETAILS,
                roles=["admin"],
                identity="admin",
            )
            assert forged["error"]["code"] == "invalid_arguments"
            assert {
                prompt.name for prompt in (await engineer.list_prompts()).prompts
            } == {"root_cause_analysis"}
        async with session(app, "quality_analyst") as analyst:
            assert (await call(analyst, "generate_quality_report", **WINDOW))[
                "status"
            ] == "ok"
            assert {
                prompt.name for prompt in (await analyst.list_prompts()).prompts
            } == {"data_quality_investigation"}
        async with session(app, "admin") as admin:
            assert len((await admin.list_tools()).tools) == 4
            assert len((await admin.list_resources()).resources) == 3
            assert len((await admin.list_prompts()).prompts) == 2


async def test_plant_and_machine_scopes_also_bind_admin_and_inventory(
    db_path: Path,
) -> None:
    app = make_app(db_path)
    async with app.router.lifespan_context(app), session(app, "admin") as admin:
        assert (await call(admin, "query_operational_data", **DETAILS))["data"][
            "records"
        ][0]["machine_id"] == MACHINE
        for machine_id in ("AUR-NVM-102-01", "BRI-NVM-101-01"):
            result = await call(
                admin,
                "query_operational_data",
                **(DETAILS | {"machine_id": machine_id}),
            )
            assert result["error"]["code"] == "access_denied"
        inventory = await admin.read_resource(AnyUrl(EQUIPMENT_CATALOG_URI))
        assert [
            row["machine_id"]
            for row in json.loads(inventory.contents[0].text)["machines"]
        ] == [MACHINE]
        with pytest.raises(McpError) as denied:
            await admin.get_prompt(
                "root_cause_analysis",
                {
                    "machine_id": "AUR-NVM-102-01",
                    "incident_description": "Fictional vibration anomaly.",
                },
            )
        assert denied.value.error.data["code"] == "access_denied"


async def test_invalid_queries_and_paths_do_not_access_or_change_database(
    db_path: Path,
) -> None:
    original = db_path.read_bytes()
    app = make_app(db_path)
    async with app.router.lifespan_context(app), session(app, "admin") as client:
        for args in (
            DETAILS | {"query_type": "raw_sql", "sql": "SELECT 1"},
            DETAILS | {"machine_id": MACHINE + "'"},
            {"query_type": "incident_history", **WINDOW, "limit": 21},
            {
                "query_type": "incident_history",
                **(WINDOW | {"start": "2025-08-01T00:00:00"}),
            },
            DETAILS | {"path": "../../private.sqlite3", "command": "id"},
        ):
            assert (await call(client, "query_operational_data", **args))["error"][
                "code"
            ] == "invalid_arguments"
        assert (await call(client, "execute_shell", command="id"))["error"][
            "code"
        ] == "unknown_tool"
        assert (
            await call(
                client,
                "search_documents",
                query="inspection",
                url="https://outside.example",
            )
        )["error"]["code"] == "invalid_arguments"
        for path in ("file:///private/do-not-read", "nova://equipment/%2e%2e/private"):
            with pytest.raises(McpError) as denied:
                await client.read_resource(AnyUrl(path))
            assert denied.value.error.data["code"] == "resource_not_found"
            assert "private" not in denied.value.error.message
    assert db_path.read_bytes() == original


def test_query_snapshot_is_read_only_even_without_query_only(db_path: Path) -> None:
    with DatabaseAdapter(db_path)._snapshot() as reader:
        reader.execute("PRAGMA query_only=OFF")
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            reader.execute("DELETE FROM plants")
    with closing(sqlite3.connect(db_path)) as writer:
        assert writer.execute("SELECT count(*) FROM plants").fetchone()[0] == 3


async def test_http_body_host_origin_and_ingress_limits(db_path: Path) -> None:
    app = make_app(db_path, http_requests_per_minute=2)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as http,
    ):
        assert (
            await http.post(URL, json={}, headers={"Host": "outside.example"})
        ).status_code == 421
        assert (
            await http.post(
                URL, json={}, headers={"Origin": "http://localhost:8000.evil.example"}
            )
        ).status_code == 403
        response = await http.post(
            URL, content=b" " * 16_385, headers={"Content-Type": "application/json"}
        )
        assert response.status_code == 413
        await http.post(URL, json={})
        rejected = await http.post(URL, json={})
        assert (
            rejected.status_code == 429 and rejected.json()["error"] == "rate_limited"
        )


async def test_identity_rate_limit_covers_multiple_capabilities(db_path: Path) -> None:
    app = make_app(db_path, requests_per_minute=2)
    async with app.router.lifespan_context(app):
        async with session(app, "engineer") as engineer:
            assert (await call(engineer, "query_operational_data", **DETAILS))[
                "status"
            ] == "ok"
            await engineer.read_resource(AnyUrl(EQUIPMENT_CATALOG_URI))
            assert (await call(engineer, "search_documents", query="inspection"))[
                "error"
            ]["code"] == "rate_limited"
            with pytest.raises(McpError) as denied:
                await engineer.get_prompt(
                    "root_cause_analysis",
                    {
                        "machine_id": MACHINE,
                        "incident_description": "Fictional vibration anomaly.",
                    },
                )
            assert denied.value.error.data["code"] == "rate_limited"
        async with session(app, "admin") as admin:
            assert (await call(admin, "search_documents", query="inspection"))[
                "status"
            ] == "ok"


def test_rate_window_uses_a_deterministic_rolling_boundary() -> None:
    window = RateWindow(2)
    assert window.admit(0) and window.admit(1)
    assert not window.admit(59.999)
    assert window.admit(60) and not window.admit(60)
    assert window.admit(61)


def test_invalid_trusted_config_does_not_fall_back_or_disclose_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NOVA_STDIO_IDENTITY", "fallback-identity")
    monkeypatch.setenv(
        "NOVA_SECURITY_CONFIG",
        '{"http": [{"token": "credential-must-not-leak", "roles": ["root"]}]}',
    )
    with pytest.raises(ValueError) as error:
        SecurityConfig.configured()
    assert str(error.value) == "Invalid NOVA_SECURITY_CONFIG."


class BlockedDocuments(StandaloneDocuments):
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.done = asyncio.Event()

    async def search(self, request: DocumentQuery) -> DocumentData:
        self.started.set()
        await self.release.wait()
        try:
            return await super().search(request)
        finally:
            self.done.set()


async def test_concurrency_is_bounded_even_after_execution_timeout(
    db_path: Path,
) -> None:
    documents = BlockedDocuments()
    app = make_app(
        db_path, documents=documents, max_concurrent=1, execution_timeout_s=0.25
    )
    async with app.router.lifespan_context(app), session(app, "engineer") as client:
        pending = asyncio.create_task(
            call(client, "search_documents", query="inspection")
        )
        try:
            await asyncio.wait_for(documents.started.wait(), timeout=2)
            assert (await call(client, "query_operational_data", **DETAILS))["error"][
                "code"
            ] == "server_busy"
            assert (await pending)["error"]["code"] == "timeout"
            assert (await call(client, "query_operational_data", **DETAILS))["error"][
                "code"
            ] == "server_busy"
        finally:
            documents.release.set()
            await asyncio.wait_for(documents.done.wait(), timeout=2)
        assert (await call(client, "query_operational_data", **DETAILS))[
            "status"
        ] == "ok"


async def test_resource_and_prompt_response_sizes_are_bounded(db_path: Path) -> None:
    app = make_app(db_path, max_response_bytes=1024)
    async with app.router.lifespan_context(app), session(app, "admin") as client:
        with pytest.raises(McpError) as resource:
            await client.read_resource(AnyUrl(DATABASE_SCHEMA_URI))
        assert resource.value.error.data["code"] == "response_too_large"
        with pytest.raises(McpError) as prompt:
            await client.get_prompt(
                "root_cause_analysis",
                {
                    "machine_id": MACHINE,
                    "incident_description": "Fictional vibration anomaly.",
                },
            )
        assert prompt.value.error.data["code"] == "response_too_large"


async def test_trusted_request_context_matches_redacted_audit_and_response(
    db_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    captured: list[RequestContext] = []

    class ObservedDocuments(StandaloneDocuments):
        async def search(self, request: DocumentQuery) -> DocumentData:
            captured.append(current_request())
            return await super().search(request)

    app = make_app(db_path, documents=ObservedDocuments())
    caplog.set_level(logging.INFO, logger="nova_databridge.server")
    async with (
        app.router.lifespan_context(app),
        session(app, "engineer", **{"X-Request-ID": "caller-id"}) as client,
    ):
        response = await call(
            client, "search_documents", query="private-test-parameter"
        )
    context = captured[0]
    assert context.identity == "local-engineer" and context.roles == {"engineer"}
    assert context.allowed_plants == {"AUR"} and context.allowed_machines == {MACHINE}
    assert response["request_id"] == context.correlation_id
    assert response["data"]["untrusted_content"] is True
    assert f"request_id={context.correlation_id}" in caplog.text
    assert all(
        value not in caplog.text
        for value in (
            TOKENS["engineer"],
            "private-test-parameter",
            "caller-id",
            context.identity,
        )
    )


@pytest.mark.parametrize(
    "origin",
    [
        "https://unapproved.example",
        "http://169.254.169.254",
        "http://localhost:8000",
        "file:///private/documents",
        "http://127.0.0.1:8000/private",
        "https://user:password@allowed.example",
        "http://127.0.0.1:8000/?x=secret",
    ],
)
def test_unapproved_or_unsafe_outbound_origins_are_rejected(origin: str) -> None:
    with pytest.raises(ValueError) as error:
        DocIntelDocuments(
            origin,
            "test-service-token",
            allowed_origins=frozenset({"https://allowed.example"}),
        )
    assert "password" not in str(error.value) and "secret" not in str(error.value)
