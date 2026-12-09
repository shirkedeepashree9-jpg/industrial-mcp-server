"""Exercise discovery, catalog projections, and authorization through the MCP client."""

import json
import sqlite3
import subprocess
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, closing
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import McpError
from mcp.types import TextResourceContents
from pydantic import AnyUrl
from starlette.applications import Starlette

from nova_databridge.database.repository import DatabaseAdapter
from nova_databridge.database.schema import READ_COLUMNS
from nova_databridge.database.seed import generate_database
from nova_databridge.documents import (
    DocIntelDocuments,
    DocumentBackend,
    StandaloneDocuments,
)
from nova_databridge.resources import (
    DATABASE_SCHEMA_URI,
    DOCUMENT_CATALOG_URI,
    EQUIPMENT_CATALOG_URI,
)
from nova_databridge.server import create_server


pytestmark = pytest.mark.anyio
URL = "http://127.0.0.1:8000/mcp"
OPERATOR_TOKEN = "test-operator-credential"
DOCUMENT_TOKEN = "test-documents-credential"
RESOURCE_URIS = {DATABASE_SCHEMA_URI, EQUIPMENT_CATALOG_URI, DOCUMENT_CATALOG_URI}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="module")
def db_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("mcp-resources") / "private-database.sqlite3"
    generate_database(path)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE evaluation_ground_truth (secret TEXT)")
        db.execute("ALTER TABLE plants ADD COLUMN private_path TEXT")
        db.execute("UPDATE plants SET private_path = '/private/test/catalog.sqlite3'")
        db.execute(
            "DELETE FROM sensor_readings WHERE machine_id = ? AND metric = ?",
            ("AUR-NVM-101-01", "pressure"),
        )
    return path


def make_app(db_path: Path, documents: DocumentBackend | None = None) -> Starlette:
    return create_server(
        database=DatabaseAdapter(db_path),
        documents=documents if documents is not None else StandaloneDocuments(),
        allowed_plants=frozenset({"AUR"}),
        access_token=OPERATOR_TOKEN,
        document_token=DOCUMENT_TOKEN,
    ).streamable_http_app()


@asynccontextmanager
async def http_session(
    app: Starlette, headers: dict[str, str]
) -> AsyncIterator[ClientSession]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), headers=headers
    ) as http:
        async with streamable_http_client(URL, http_client=http) as (read, write, _):
            async with ClientSession(
                read, write, read_timeout_seconds=timedelta(seconds=5)
            ) as client:
                await client.initialize()
                yield client


@pytest.fixture(params=("stdio", "http"))
async def operator(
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
                read, write, read_timeout_seconds=timedelta(seconds=5)
            ) as client:
                await client.initialize()
                yield client
    else:
        app = make_app(db_path)
        async with (
            app.router.lifespan_context(app),
            http_session(app, {"Authorization": f"Bearer {OPERATOR_TOKEN}"}) as client,
        ):
            yield client


async def read_json(client: ClientSession, uri: str) -> dict:
    result = await client.read_resource(AnyUrl(uri))
    assert len(result.contents) == 1
    content = result.contents[0]
    assert (
        isinstance(content, TextResourceContents)
        and content.mimeType == "application/json"
    )
    assert str(content.uri) == uri
    data = json.loads(content.text)
    assert data["schema_version"] == 1 and data["synthetic"] is True
    return data


async def test_operator_discovers_and_reads_three_safe_catalogs(
    operator: ClientSession,
) -> None:
    listing = (await operator.list_resources()).resources
    assert len(listing) == 3 and {str(item.uri) for item in listing} == RESOURCE_URIS
    assert all(
        item.mimeType == "application/json" and item.description for item in listing
    )
    assert not (await operator.list_resource_templates()).resourceTemplates

    schema = await read_json(operator, DATABASE_SCHEMA_URI)
    assert (
        schema["database_schema_version"] == 1
        and schema["dataset"] == "databridge-standalone"
    )
    assert {
        table["name"]: table["allowed_columns"] for table in schema["tables"]
    } == READ_COLUMNS
    assert all(table["description"] for table in schema["tables"])
    assert schema["supported_query_types"] == [
        "machine_details",
        "maintenance_history",
        "incident_history",
        "work_order_history",
    ]
    assert "evaluation_ground_truth" not in str(
        schema
    ) and "private-database.sqlite3" not in str(schema)
    assert "private_path" not in str(schema)

    equipment = await read_json(operator, EQUIPMENT_CATALOG_URI)
    assert len(equipment["machines"]) == 6 and {
        machine["plant_id"] for machine in equipment["machines"]
    } == {"AUR"}
    machine = equipment["machines"][0]
    assert (
        machine["machine_id"] == "AUR-NVM-101-01"
        and machine["equipment_name"] == "Lumen Axial Sorter"
    )
    assert {sensor["metric"] for sensor in machine["sensor_types"]} == {
        "temperature",
        "vibration",
        "operating_hours",
        "quality_score",
    }
    assert "/private/" not in str(equipment) and "BRI-NVM" not in str(equipment)

    docs = await read_json(operator, DOCUMENT_CATALOG_URI)
    assert docs["backend"] == "standalone" and len(docs["documents"]) == 3
    assert {
        entry["version"]
        for entry in docs["documents"]
        if entry["document_id"] == "NDB-MNT-NVM-101"
    } == {"1.0", "2.0"}
    assert all(
        entry["source_availability"] == "bundled_excerpt" for entry in docs["documents"]
    )


async def assert_error(session: ClientSession, uri: str, code: int, kind: str) -> None:
    with pytest.raises(McpError) as caught:
        await session.read_resource(AnyUrl(uri))
    assert caught.value.error.code == code and caught.value.error.data["code"] == kind
    assert len(caught.value.error.data["request_id"]) == 32
    assert "/private/" not in caught.value.error.message


async def test_http_document_reader_and_unauthenticated_roles_are_isolated(
    db_path: Path,
) -> None:
    app = make_app(db_path)
    async with app.router.lifespan_context(app):
        async with http_session(
            app, {"Authorization": f"Bearer {OPERATOR_TOKEN}"}
        ) as authorized:
            assert len((await authorized.list_resources()).resources) == 3
        async with http_session(
            app, {"Authorization": f"Bearer {DOCUMENT_TOKEN}", "X-Role": "operator"}
        ) as limited:
            assert [
                str(item.uri) for item in (await limited.list_resources()).resources
            ] == [DOCUMENT_CATALOG_URI]
            await read_json(limited, DOCUMENT_CATALOG_URI)
            for uri in (DATABASE_SCHEMA_URI, EQUIPMENT_CATALOG_URI):
                await assert_error(limited, uri, -32003, "access_denied")
            tool = await limited.call_tool(
                "search_documents", {"request": {"query": "inspection"}}
            )
            assert (
                tool.isError
                and tool.structuredContent["error"]["code"] == "access_denied"
            )
        async with http_session(
            app, {"Authorization": "Bearer wrong", "X-Role": "operator"}
        ) as anonymous:
            assert not (await anonymous.list_resources()).resources
            for uri in RESOURCE_URIS:
                await assert_error(anonymous, uri, -32003, "access_denied")


async def test_unknown_resource_does_not_read_or_echo_files(
    operator: ClientSession,
) -> None:
    await assert_error(
        operator, "file:///private/do-not-read", -32002, "resource_not_found"
    )


async def test_unavailable_database_is_an_explicit_resource_error(
    tmp_path: Path,
) -> None:
    app = make_app(tmp_path / "private-missing.sqlite3")
    async with (
        app.router.lifespan_context(app),
        http_session(app, {"Authorization": f"Bearer {OPERATOR_TOKEN}"}) as client,
    ):
        for uri in (DATABASE_SCHEMA_URI, EQUIPMENT_CATALOG_URI):
            await assert_error(client, uri, -32000, "resource_unavailable")
        await read_json(client, DOCUMENT_CATALOG_URI)


async def test_docintel_catalog_uses_scoped_metadata_and_projects_safe_fields(
    db_path: Path,
) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET" and request.url.path == "/api/v1/documents"
        assert (
            request.url.params["offset"] == "0" and request.url.params["limit"] == "100"
        )
        assert request.headers["Authorization"] == "Bearer service-token"
        return httpx.Response(
            200,
            json={
                "total": 2,
                "documents": [
                    {
                        "document_id": "NOV-MNT-NVM-101",
                        "artifact_id": "NOV-MNT-NVM-101-v2.0",
                        "version": "2.0",
                        "title": "Simulator maintenance",
                        "document_type": "maintenance",
                        "page_count": 2,
                        "classification": "Synthetic training data",
                        "file": "/private/maintenance.pdf",
                        "authorized_roles": ["private-group"],
                        "sha256": "internal-checksum",
                    },
                    {"classification": "Restricted", "title": "Do not serialize"},
                ],
            },
        )

    documents = DocIntelDocuments(
        "http://127.0.0.1:8800", "service-token", transport=httpx.MockTransport(handle)
    )
    app = make_app(db_path, documents)
    async with (
        app.router.lifespan_context(app),
        http_session(app, {"Authorization": f"Bearer {DOCUMENT_TOKEN}"}) as client,
    ):
        result = await read_json(client, DOCUMENT_CATALOG_URI)
    assert result["backend"] == "docintel_http"
    assert result["documents"] == [
        {
            "document_id": "NOV-MNT-NVM-101",
            "artifact_id": "NOV-MNT-NVM-101-v2.0",
            "version": "2.0",
            "title": "Simulator maintenance",
            "category": "maintenance",
            "source_availability": "indexed_pages",
        }
    ]
    assert "private" not in str(result) and "internal-checksum" not in str(result)


async def test_docintel_failure_does_not_fall_back(db_path: Path) -> None:
    documents = DocIntelDocuments(
        "http://127.0.0.1:8800",
        "service-token",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(503, text="/private/upstream.log")
        ),
    )
    app = make_app(db_path, documents)
    async with (
        app.router.lifespan_context(app),
        http_session(app, {"Authorization": f"Bearer {OPERATOR_TOKEN}"}) as client,
    ):
        await assert_error(client, DOCUMENT_CATALOG_URI, -32000, "resource_unavailable")


def test_roles_require_distinct_credentials() -> None:
    with pytest.raises(ValueError, match="must be different"):
        create_server(access_token=OPERATOR_TOKEN, document_token=OPERATOR_TOKEN)


def test_cli_displays_resource_errors_as_json(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NOVA_STDIO_IDENTITY", "test-operator")
    monkeypatch.delenv("NOVA_SECURITY_CONFIG", raising=False)
    monkeypatch.delenv("NOVA_DOCINTEL_URL", raising=False)
    monkeypatch.delenv("NOVA_ALLOWED_PLANTS", raising=False)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "nova_databridge.client",
            "--read-resource",
            "file:///private/do-not-read",
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 1
    assert json.loads(result.stdout)["error"]["data"]["code"] == "resource_not_found"
    assert "Traceback" not in result.stderr
