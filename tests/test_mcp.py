"""Exercise all four tools through the official MCP client."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
import json
from pathlib import Path
import sys

import httpx
import pytest
from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client

from nova_databridge import server
from nova_databridge.database.repository import DatabaseAdapter
from nova_databridge.database.seed import generate_database
from nova_databridge.documents import StandaloneDocuments


pytestmark = pytest.mark.anyio
URL = "http://127.0.0.1:8000/mcp"
TIMEOUT = timedelta(seconds=5)
TOKEN = "unit-test-local-http-bearer"
WINDOW = {
    "machine_id": "AUR-NVM-101-01",
    "start": "2025-08-01T00:00:00Z",
    "end": "2025-08-02T00:00:00Z",
}
EXPECTED = {
    "query_operational_data",
    "search_documents",
    "get_sensor_data",
    "generate_quality_report",
}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="module")
def db_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("mcp-tools") / "fixture.sqlite3"
    generate_database(path)
    return path


@asynccontextmanager
async def local_http_client(
    db_path: Path, *, authorized: bool = True
) -> AsyncIterator[httpx.AsyncClient]:
    app = server.create_server(
        database=DatabaseAdapter(db_path),
        documents=StandaloneDocuments(),
        allowed_plants=frozenset({"AUR"}),
        access_token=TOKEN,
    ).streamable_http_app()
    async with app.router.lifespan_context(app):
        headers = (
            {"Authorization": f"Bearer {TOKEN}"} if authorized else {"X-Role": "admin"}
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), headers=headers
        ) as client:
            yield client


@pytest.fixture(params=("stdio", "http"))
async def session(
    request: pytest.FixtureRequest, db_path: Path
) -> AsyncIterator[ClientSession]:
    if request.param == "stdio":
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "nova_databridge.server"],
            env={
                "NOVA_DATABASE_PATH": str(db_path),
                "NOVA_ALLOWED_PLANTS": "AUR",
                "NOVA_STDIO_IDENTITY": "test-operator",
            },
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(
                read, write, read_timeout_seconds=TIMEOUT
            ) as client:
                yield client
    else:
        async with local_http_client(db_path) as http:
            async with streamable_http_client(URL, http_client=http) as (
                read,
                write,
                _,
            ):
                async with ClientSession(
                    read, write, read_timeout_seconds=TIMEOUT
                ) as client:
                    yield client


async def test_discovery_and_structured_results(session: ClientSession) -> None:
    initialized = await session.initialize()
    assert initialized.serverInfo.name == "Nova DataBridge"

    tools = (await session.list_tools()).tools
    assert len(tools) == 4 and {tool.name for tool in tools} == EXPECTED
    for tool in tools:
        assert tool.description and tool.inputSchema["required"] == ["request"]
        assert tool.inputSchema["additionalProperties"] is False
        assert tool.outputSchema is not None
        assert tool.annotations is not None and tool.annotations.readOnlyHint is True

    async def call(name: str, request: dict[str, object]) -> dict[str, object]:
        result = await session.call_tool(name, {"request": request})
        assert not result.isError and result.structuredContent is not None
        assert (
            result.structuredContent["synthetic"] is True
            and result.structuredContent["duration_ms"] >= 0
        )
        return result.structuredContent["data"]

    machine = await call(
        "query_operational_data",
        {"query_type": "machine_details", "machine_id": WINDOW["machine_id"]},
    )
    assert machine["records"][0]["source_id"] == "AUR-NVM-101-01"
    for query_type, record_id in (
        ("maintenance_history", "MNT-DB-0001-A"),
        ("incident_history", "INC-DB-0001"),
        ("work_order_history", "WO-DB-0001"),
    ):
        data = await call(
            "query_operational_data", WINDOW | {"query_type": query_type, "limit": 1}
        )
        assert data["records"][0]["source_id"] == record_id
    documents = await call("search_documents", {"query": "simulator inspection"})
    assert (
        documents["backend"] == "standalone"
        and documents["hits"][0]["page_number"] == 2
    )
    samples = await call(
        "get_sensor_data", WINDOW | {"sensor_type": "temperature", "limit": 1}
    )
    assert (
        samples["summary"]["count"] == 3
        and samples["truncated"]
        and len(samples["readings"]) == 1
    )
    quality = await call("generate_quality_report", WINDOW)
    assert (
        quality["quality_score"]["unit"] == "points"
        and quality["incidents"]["count"] == 1
    )
    assert (
        quality["maintenance"]["count"] == 2
        and "pass_rate" in quality["unavailable_metrics"]
    )


@pytest.mark.parametrize(
    ("name", "arguments", "code"),
    [
        ("search_documents", {}, "invalid_arguments"),
        (
            "search_documents",
            {"request": {"query": "test", "role": "admin"}},
            "invalid_arguments",
        ),
        (
            "search_documents",
            {"request": {"query": "test"}, "role": "admin"},
            "invalid_arguments",
        ),
        (
            "query_operational_data",
            {"request": WINDOW | {"query_type": "raw_sql", "sql": "SELECT 1"}},
            "invalid_arguments",
        ),
        (
            "get_sensor_data",
            {
                "request": WINDOW
                | {"sensor_type": "pressure", "start": "2025-08-01T00:00:00"}
            },
            "invalid_arguments",
        ),
        (
            "get_sensor_data",
            {"request": WINDOW | {"sensor_type": "pressure", "start": 1754006400}},
            "invalid_arguments",
        ),
        (
            "generate_quality_report",
            {"request": WINDOW | {"machine_id": "BRI-NVM-101-01"}},
            "access_denied",
        ),
        (
            "generate_quality_report",
            {"request": WINDOW | {"machine_id": "AUR-NVM-999-01"}},
            "machine_not_found",
        ),
        ("health_check", {"request": {}}, "unknown_tool"),
    ],
    ids=(
        "missing",
        "nested-role",
        "envelope-role",
        "sql",
        "no-timezone",
        "epoch",
        "plant-grant",
        "unknown-machine",
        "old-tool",
    ),
)
async def test_structured_failures(
    session: ClientSession,
    name: str,
    arguments: dict[str, object],
    code: str,
) -> None:
    await session.initialize()
    result = await session.call_tool(name, arguments)
    assert result.isError and result.structuredContent is not None
    assert result.structuredContent["data"] is None
    assert result.structuredContent["error"]["code"] == code
    assert result.structuredContent["duration_ms"] >= 0


async def test_http_ignores_forged_role_header(db_path: Path) -> None:
    async with local_http_client(db_path, authorized=False) as http:
        async with streamable_http_client(URL, http_client=http) as (read, write, _):
            async with ClientSession(
                read, write, read_timeout_seconds=TIMEOUT
            ) as client:
                await client.initialize()
                result = await client.call_tool(
                    "search_documents", {"request": {"query": "inspection"}}
                )
                assert (
                    result.isError
                    and result.structuredContent["error"]["code"] == "access_denied"
                )


async def test_legacy_client_receives_text_result(
    session: ClientSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(types, "LATEST_PROTOCOL_VERSION", "2025-03-26")
    result = await session.initialize()
    assert result.protocolVersion == "2025-03-26"
    assert all(tool.outputSchema is None for tool in (await session.list_tools()).tools)
    call = await session.call_tool(
        "search_documents", {"request": {"query": "inspection"}}
    )
    assert not call.isError and call.structuredContent is None
    assert isinstance(call.content[0], types.TextContent)
    assert json.loads(call.content[0].text)["data"]["backend"] == "standalone"


async def test_response_byte_cap(
    db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server, "MAX_RESULT_BYTES", 256)
    async with local_http_client(db_path) as http:
        async with streamable_http_client(URL, http_client=http) as (read, write, _):
            async with ClientSession(
                read, write, read_timeout_seconds=TIMEOUT
            ) as client:
                await client.initialize()
                result = await client.call_tool(
                    "search_documents", {"request": {"query": "inspection"}}
                )
                assert (
                    result.isError
                    and result.structuredContent["error"]["code"]
                    == "response_too_large"
                )


@pytest.mark.parametrize(
    ("header", "value", "expected_status"),
    [("Host", "outside.example", 421), ("Origin", "https://outside.example", 403)],
)
async def test_http_rejects_untrusted_host_or_origin(
    db_path: Path,
    header: str,
    value: str,
    expected_status: int,
) -> None:
    async with local_http_client(db_path) as http:
        reply = await http.post(URL, json={}, headers={header: value})
    assert reply.status_code == expected_status


async def test_http_rejects_oversized_request_body(db_path: Path) -> None:
    async with local_http_client(db_path) as http:
        reply = await http.post(
            URL, content=b" " * 16_385, headers={"Content-Type": "application/json"}
        )
    assert reply.status_code == 413
