"""Audit persistence, access policy, and bounded metrics across live and ASGI clients."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, closing
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import socket
import sqlite3
import sys

import httpx
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from pydantic import AnyUrl
from starlette.applications import Starlette

from nova_databridge.contracts import DocumentData, DocumentQuery
from nova_databridge.database.repository import DatabaseAdapter
from nova_databridge.database.seed import generate_database
from nova_databridge.documents import StandaloneDocuments
from nova_databridge.observability import (
    AuditEvent,
    AuditStore,
    RequestSpan,
    RequestStart,
)
from nova_databridge.security import SecurityConfig
from nova_databridge.server import ToolsServer, create_server
from test_transports import bind_loopback


pytestmark = pytest.mark.anyio
BASE = "http://127.0.0.1:8000"
ADMIN_TOKEN = "private-local-admin-bearer-38"
OPERATOR_TOKEN = "private-local-operator-bearer-22"
ADMIN = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
OPERATOR = {"Authorization": f"Bearer {OPERATOR_TOKEN}"}
UNKNOWN_OPERATION = "client-payload-that-must-not-be-logged"
PRIVATE_QUERY = "simulator inspection private-request-text"
PRIVATE_RESPONSE = "private retained source text"
FORGED_ID = "external-correlation-id"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="module")
def operational_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("observability-evidence") / "industrial.sqlite3"
    generate_database(path)
    return path


def config(**limits: object) -> SecurityConfig:
    return SecurityConfig.model_validate(
        {
            "stdio": {
                "identity": "fixture-local-user",
                "roles": ["engineer"],
                "allowed_plants": ["AUR"],
            },
            "http": [
                {
                    "identity": "fixture-admin",
                    "roles": ["admin"],
                    "allowed_plants": ["AUR"],
                    "token": ADMIN_TOKEN,
                },
                {
                    "identity": "fixture-operator",
                    "roles": ["engineer"],
                    "allowed_plants": ["AUR"],
                    "token": OPERATOR_TOKEN,
                },
            ],
            "limits": limits,
        }
    )


class SensitiveDocuments(StandaloneDocuments):
    async def search(self, request: DocumentQuery) -> DocumentData:
        result = await super().search(request)
        return result.model_copy(
            update={
                "hits": tuple(
                    hit.model_copy(update={"source_excerpt": PRIVATE_RESPONSE})
                    for hit in result.hits
                ),
            }
        )


def observed_server(
    operational_path: Path,
    audit_path: Path,
    *,
    documents: StandaloneDocuments | None = None,
    **limits: object,
) -> ToolsServer:
    return create_server(
        database=DatabaseAdapter(operational_path),
        documents=documents or SensitiveDocuments(),
        audit_path=audit_path,
        security_config=config(**limits),
    )


@asynccontextmanager
async def sdk(app: Starlette, headers: dict[str, str]) -> AsyncIterator[ClientSession]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), headers=headers
    ) as http:
        async with streamable_http_client(f"{BASE}/mcp", http_client=http) as (
            read,
            write,
            _,
        ):
            async with ClientSession(
                read, write, read_timeout_seconds=timedelta(seconds=5)
            ) as session:
                await session.initialize()
                yield session


async def test_audit_success_failure_rejection_and_redaction(
    operational_path: Path,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    audit_path = tmp_path / "audit.sqlite3"
    original = sha256(operational_path.read_bytes()).digest()
    app = observed_server(operational_path, audit_path).streamable_http_app()

    async with app.router.lifespan_context(app):
        async with sdk(app, OPERATOR | {"X-Request-ID": FORGED_ID}) as client:
            tools = await client.list_tools()
            assert len(tools.tools) == 3
            good = await client.call_tool(
                "search_documents", {"request": {"query": PRIVATE_QUERY}}
            )
            assert (
                good.structuredContent["data"]["hits"][0]["source_excerpt"]
                == PRIVATE_RESPONSE
            )
            bad = await client.call_tool(
                "search_documents", {"request": {"unexpected": PRIVATE_QUERY}}
            )
            unknown = await client.call_tool(UNKNOWN_OPERATION, {})
            resource = await client.read_resource(AnyUrl("nova://database/schema"))
            prompt = await client.get_prompt(
                "root_cause_analysis",
                {
                    "machine_id": "AUR-NVM-101-01",
                    "incident_description": "Fictional simulated maintenance incident.",
                },
            )
        async with sdk(app, {"Authorization": "Bearer forged-secret-bearer"}) as client:
            denied = await client.call_tool(
                "search_documents", {"request": {"query": PRIVATE_QUERY}}
            )

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=BASE
        ) as http:
            for endpoint in ("/metrics", "/management/audit"):
                assert (await http.get(endpoint)).status_code == 401
                assert (await http.get(endpoint, headers=OPERATOR)).status_code == 403
            metrics = await http.get("/metrics", headers=ADMIN)
            response = await http.get("/management/audit?limit=20", headers=ADMIN)
            assert response.headers["cache-control"] == "no-store"
            assert (
                await http.get("/management/audit?limit=101", headers=ADMIN)
            ).status_code == 400
            assert (
                await http.get("/management/audit?limit=1&limit=2", headers=ADMIN)
            ).status_code == 400

    events = response.json()["events"]
    by_id = {event["request_id"]: event for event in events}
    success = by_id[good.structuredContent["request_id"]]
    failed = by_id[bad.structuredContent["request_id"]]
    rejected = by_id[denied.structuredContent["request_id"]]
    unrecognized = by_id[unknown.structuredContent["request_id"]]
    assert (
        success["identity"],
        success["authorization"],
        success["status"],
        success["error_class"],
    ) == (
        "fixture-operator",
        "allowed",
        "succeeded",
        None,
    )
    assert success["transport"] == "streamable_http" and success["kind"] == "tool"
    assert success["operation"] == "search_documents"
    assert success["returned_records"] == len(good.structuredContent["data"]["hits"])
    assert (
        failed["authorization"],
        failed["status"],
        failed["error_class"],
        failed["returned_records"],
    ) == (
        "allowed",
        "failed",
        "invalid_arguments",
        0,
    )
    assert (
        rejected["identity"],
        rejected["authorization"],
        rejected["status"],
        rejected["error_class"],
    ) == (
        None,
        "denied",
        "rejected",
        "access_denied",
    )
    assert (
        unrecognized["operation"] == "unknown" and unrecognized["status"] == "rejected"
    )
    assert any(
        event["operation"] == "tools/list" and event["returned_records"] == 3
        for event in events
    )
    content = resource.contents[0]
    assert by_id[content.meta["request_id"]]["returned_records"] == len(
        json.loads(content.text)["tables"]
    )
    assert by_id[prompt.meta["request_id"]]["returned_records"] == len(prompt.messages)
    for event in events:
        assert datetime.fromisoformat(event["started_at"]) <= datetime.fromisoformat(
            event["completed_at"]
        )
        assert event["latency_ms"] >= 0
    assert sha256(operational_path.read_bytes()).digest() == original
    assert audit_path.is_file()
    assert (audit_path.stat().st_mode & 0o077) == 0
    assert metrics.headers["content-type"] == "text/plain; version=0.0.4; charset=utf-8"
    assert (
        'nova_databridge_tool_executions_total{transport="streamable_http",status="succeeded"} 1'
        in metrics.text
    )
    assert (
        'nova_databridge_tool_executions_total{transport="streamable_http",status="failed"} 1'
        in metrics.text
    )
    assert (
        'nova_databridge_unauthorized_requests_total{transport="streamable_http"} 5'
        in metrics.text
    )
    assert (
        'nova_databridge_requests_total{transport="streamable_http",kind="tool"} 4'
        in metrics.text
    )
    assert (
        'nova_databridge_request_duration_seconds_bucket{transport="streamable_http",kind="tool",le="+Inf"} 4'
        in metrics.text
    )
    assert (
        'nova_databridge_request_duration_seconds_count{transport="streamable_http",kind="tool"} 4'
        in metrics.text
    )
    assert "fixture-operator" not in metrics.text
    application_logs = "\n".join(
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("nova_databridge.")
    )
    for secret in (
        ADMIN_TOKEN,
        OPERATOR_TOKEN,
        PRIVATE_QUERY,
        PRIVATE_RESPONSE,
        FORGED_ID,
        UNKNOWN_OPERATION,
        "forged-secret-bearer",
    ):
        assert secret not in response.text + metrics.text + application_logs
        assert secret.encode() not in audit_path.read_bytes()


class HeldDocuments(StandaloneDocuments):
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def search(self, request: DocumentQuery) -> DocumentData:
        self.started.set()
        await self.release.wait()
        return await super().search(request)


async def test_metrics_and_audit_capture_timeout_rate_limit_and_active_requests(
    operational_path: Path, tmp_path: Path
) -> None:
    documents = HeldDocuments()
    audit_path = tmp_path / "audit.sqlite3"
    server = observed_server(
        operational_path,
        audit_path,
        documents=documents,
        requests_per_minute=1,
        execution_timeout_s=0.5,
    )
    app = server.streamable_http_app()
    async with app.router.lifespan_context(app), sdk(app, OPERATOR) as client:
        pending = asyncio.create_task(
            client.call_tool(
                "search_documents", {"request": {"query": "simulator inspection"}}
            )
        )
        await asyncio.wait_for(documents.started.wait(), timeout=2)
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=BASE, headers=ADMIN
            ) as http:
                metrics = await http.get("/metrics")
                assert (
                    'nova_databridge_active_requests{transport="streamable_http",kind="tool"} 1'
                    in metrics.text
                )
                assert (await pending).structuredContent["error"]["code"] == "timeout"
                assert (
                    await client.call_tool(
                        "search_documents", {"request": {"query": "inspection"}}
                    )
                ).structuredContent["error"]["code"] == "rate_limited"
                metrics = await http.get("/metrics")
                assert (
                    'nova_databridge_timeouts_total{transport="streamable_http"} 1'
                    in metrics.text
                )
                assert (
                    'nova_databridge_rate_limit_rejections_total{transport="streamable_http"} 1'
                    in metrics.text
                )
                assert (
                    'nova_databridge_active_requests{transport="streamable_http",kind="tool"} 0'
                    in metrics.text
                )
                events = (await http.get("/management/audit")).json()["events"]
        finally:
            documents.release.set()

    assert {
        (item["error_class"], item["status"], item["authorization"]) for item in events
    } >= {
        ("timeout", "failed", "allowed"),
        ("rate_limited", "rejected", "not_evaluated"),
    }


async def test_http_ingress_rejections_are_correlated(
    operational_path: Path, tmp_path: Path
) -> None:
    server = observed_server(
        operational_path, tmp_path / "audit.sqlite3", http_requests_per_minute=2
    )
    app = server.streamable_http_app()
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=BASE,
            headers=OPERATOR,
        ) as http,
    ):
        bad_origin = await http.post(
            "/mcp", headers={"Origin": "http://untrusted.invalid"}
        )
        large = await http.post("/mcp", content=b" " * 16_385)
        invalid = await http.post(
            "/mcp",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
            content=b"{",
        )
        rate = await http.post("/mcp", json={})
        metrics = await http.get("/metrics", headers=ADMIN)
    assert (
        bad_origin.status_code,
        large.status_code,
        invalid.status_code,
        rate.status_code,
    ) == (403, 413, 400, 429)
    events = {
        event["request_id"]: event for event in server.observability.store.latest(100)
    }
    assert events[bad_origin.json()["request_id"]]["error_class"] == "invalid_origin"
    assert events[large.headers["x-request-id"]]["error_class"] == "request_too_large"
    assert (
        events[invalid.headers["x-request-id"]]["error_class"] == "invalid_mcp_request"
    )
    assert events[rate.json()["request_id"]]["error_class"] == "rate_limited"
    assert all(event["kind"] == "ingress" for event in events.values())
    assert (
        'nova_databridge_rate_limit_rejections_total{transport="streamable_http"} 1'
        in metrics.text
    )


def test_store_retains_recent_events_and_rejects_operational_aliases(
    operational_path: Path, tmp_path: Path
) -> None:
    path = tmp_path / "audit.sqlite3"
    store = AuditStore(path, operational_path=operational_path, retention_days=2)
    old = RequestSpan("stdio", "tool", "search_documents", "local").complete()
    recent = RequestSpan(
        "stdio", "tool", "search_documents", "local", start=RequestStart()
    ).complete()
    store.append(old)
    with closing(sqlite3.connect(path)) as db, db:
        expires = (datetime.now(UTC) - timedelta(days=3)).isoformat()
        db.execute(
            "UPDATE audit_events SET completed_at = ? WHERE request_id = ?",
            (expires, old.request_id),
        )
    store.append(recent)
    assert [
        row["request_id"]
        for row in AuditStore(
            path, operational_path=operational_path, retention_days=2
        ).latest(100)
    ] == [
        recent.request_id,
    ]
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0] == 1

    symlink = tmp_path / "audit-link.sqlite3"
    symlink.symlink_to(operational_path)
    hardlink = tmp_path / "audit-hardlink.sqlite3"
    hardlink.hardlink_to(operational_path)
    try:
        for location in (operational_path, symlink, hardlink):
            with pytest.raises(ValueError):
                AuditStore(
                    location, operational_path=operational_path, retention_days=2
                )
    finally:
        hardlink.unlink()


def test_store_refuses_an_unrelated_private_database(
    operational_path: Path, tmp_path: Path
) -> None:
    path = tmp_path / "unrelated.sqlite3"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE private_data (value TEXT)")
    path.chmod(0o600)
    original = path.read_bytes()
    with pytest.raises(ValueError, match="not a supported"):
        AuditStore(path, operational_path=operational_path)
    assert path.read_bytes() == original


async def test_runtime_audit_write_error_is_counted_without_raw_details(
    operational_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    server = observed_server(operational_path, tmp_path / "audit.sqlite3")
    append = server.observability.store.append

    def broken_store(event: AuditEvent) -> None:
        if event.kind == "tool":
            raise sqlite3.OperationalError("private-filesystem-error-detail")
        append(event)

    monkeypatch.setattr(server.observability.store, "append", broken_store)
    app = server.streamable_http_app()
    async with app.router.lifespan_context(app), sdk(app, OPERATOR) as client:
        result = await client.call_tool(
            "search_documents", {"request": {"query": PRIVATE_QUERY}}
        )
    assert not result.isError
    assert (
        'nova_databridge_audit_write_failures_total{transport="streamable_http"} 1'
        in server.observability.prometheus()
    )
    assert result.structuredContent["request_id"] in caplog.text
    assert "private-filesystem-error-detail" not in caplog.text


async def test_stdio_audit_and_metrics_are_available_on_management_listener(
    operational_path: Path, tmp_path: Path
) -> None:
    with socket.socket() as reservation:
        bind_loopback(reservation)
        port = reservation.getsockname()[1]
    path = tmp_path / "stdio-audit.sqlite3"
    security_config = config().model_dump(mode="json", exclude={"http"})
    security_config["http"] = [
        {"identity": "fixture-admin", "roles": ["admin"], "token": ADMIN_TOKEN}
    ]
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "nova_databridge.server", "--management-port", str(port)],
        env={
            "NOVA_DATABASE_PATH": str(operational_path),
            "NOVA_SECURITY_CONFIG": json.dumps(security_config),
            "NOVA_AUDIT_DB_PATH": str(path),
        },
    )
    stderr_path = tmp_path / "stdio.log"
    with stderr_path.open("w") as stderr:
        async with (
            stdio_client(params, errlog=stderr) as (read, write),
            ClientSession(read, write) as client,
        ):
            await client.initialize()
            result = await client.call_tool(
                "search_documents", {"request": {"query": PRIVATE_QUERY}}
            )
            assert not result.isError
            assert (await client.call_tool(UNKNOWN_OPERATION, {})).isError
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port}", headers=ADMIN, trust_env=False
            ) as http:
                async with asyncio.timeout(3):
                    while True:
                        try:
                            metrics = await http.get("/metrics")
                            break
                        except httpx.ConnectError:
                            await asyncio.sleep(0.02)
                assert metrics.status_code == 200
                assert (
                    'nova_databridge_tool_executions_total{transport="stdio",status="succeeded"} 1'
                    in metrics.text
                )
                assert (await http.get("/mcp")).status_code == 404
                rows = (await http.get("/management/audit")).json()["events"]
    row = next(
        item
        for item in rows
        if item["request_id"] == result.structuredContent["request_id"]
    )
    assert row["identity"] == "fixture-local-user" and row["transport"] == "stdio"
    assert len([item for item in rows if item["kind"] == "tool"]) == 2
    # The official client lists tools once to validate structured output on its first call.
    assert [item["operation"] for item in rows if item["kind"] == "discovery"] == [
        "tools/list"
    ]
    assert AuditStore(path, operational_path=operational_path).latest(10)
    stderr = stderr_path.read_text()
    assert "name=search_documents outcome=ok" in stderr
    assert all(
        value not in stderr for value in (ADMIN_TOKEN, PRIVATE_QUERY, UNKNOWN_OPERATION)
    )
