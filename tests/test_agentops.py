"""Optional Snap AgentOps contract tests and live MCP wire checks."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import partial
import os
from pathlib import Path
import sys
from time import time

import httpx
import pytest
from mcp import StdioServerParameters, types
from pydantic import ValidationError

pytest.importorskip(
    "nova_agentops",
    reason="Add the optional Snap AgentOps source checkout to PYTHONPATH.",
)

from nova_agentops.models import Settings
from nova_agentops.tools.documents import DocumentSearchTool
from nova_agentops.tools.operational import OperationalDataTool

from nova_databridge.agentops import DOCUMENT_TOOL, OPERATIONAL_TOOL, AgentOpsMCP
from nova_databridge.agentops_demo import ACCESS, MACHINE, DirectDocuments, stage
from nova_databridge.client import connect_http, connect_stdio
from nova_databridge.contracts import DocumentQuery, DocumentResponse
from nova_databridge.documents import StandaloneDocuments
from test_transports import TOKEN, live_http


pytestmark = pytest.mark.anyio
DOCUMENT = {"query": "simulator inspection", "machine_type_id": "NVM-101"}
HISTORY = {
    "query_type": "maintenance_history",
    "plant_id": "AUR",
    "machine_id": MACHINE,
    "limit": 1,
    "start": "2025-01-01T00:00:00Z",
    "end": "2025-07-20T00:00:00Z",
}
INITIALIZED = types.InitializeResult(
    protocolVersion="2025-11-25",
    capabilities=types.ServerCapabilities(tools=types.ToolsCapability()),
    serverInfo=types.Implementation(name="mock Nova DataBridge", version="1"),
)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def settings() -> Settings:
    return Settings(_env_file=None)


class MockSession:
    """Isolate the AgentOps contract from network and the server implementation."""

    def __init__(
        self, names: tuple[str, ...] = (DOCUMENT_TOOL, OPERATIONAL_TOOL, "unapproved")
    ) -> None:
        self.names = names
        self.calls = []
        self.connections = 0
        self.outcomes = []
        self.discoveries = 0

    @asynccontextmanager
    async def open(self) -> AsyncIterator:
        self.connections += 1
        yield self, INITIALIZED

    async def list_tools(self, *, params=None) -> types.ListToolsResult:
        self.discoveries += 1
        return types.ListToolsResult(
            tools=[
                types.Tool(
                    name=name,
                    inputSchema={},
                    outputSchema={},
                    annotations=types.ToolAnnotations(readOnlyHint=True),
                )
                for name in self.names
            ]
        )

    async def call_tool(self, name: str, arguments: dict) -> types.CallToolResult:
        self.calls.append((name, arguments))
        if self.outcomes:
            outcome = self.outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        result = await StandaloneDocuments().search(
            DocumentQuery.model_validate(arguments["request"])
        )
        return types.CallToolResult(
            content=[],
            structuredContent=DocumentResponse(data=result).model_dump(mode="json"),
        )


async def test_mock_discovery_intersects_policy_and_advertisement(
    settings: Settings,
) -> None:
    mock = MockSession((DOCUMENT_TOOL, "get_sensor_data", "generate_quality_report"))
    bridge = AgentOpsMCP(mock.open, settings)
    research = stage(settings, diagnostic=False)
    diagnostic = stage(settings, diagnostic=True)
    assert (await bridge.discover(research, access=ACCESS)).tools == (DOCUMENT_TOOL,)
    assert (await bridge.discover(diagnostic, access=ACCESS)).error == "access_denied"
    reply = await bridge.query_operational(HISTORY, run=diagnostic, access=ACCESS)
    assert (
        reply.error == "access_denied"
        and len(mock.calls) == diagnostic.usage.tool_calls == 0
    )


async def test_mock_denials_and_bad_arguments_send_no_calls(settings: Settings) -> None:
    mock = MockSession()
    bridge = AgentOpsMCP(mock.open, settings)
    research = stage(settings, diagnostic=False)
    diagnostic = stage(settings, diagnostic=True)
    assert (
        await bridge.query_operational(HISTORY, run=research, access=ACCESS)
    ).error == "access_denied"
    assert (
        await bridge.search_documents(DOCUMENT, run=diagnostic, access=ACCESS)
    ).error == "access_denied"
    diagnostic.approved = False
    assert (
        await bridge.query_operational(HISTORY, run=diagnostic, access=ACCESS)
    ).error == "access_denied"
    diagnostic.approved = True
    assert (
        await bridge.query_operational(
            HISTORY | {"plant_id": "MER", "machine_id": "MER-NVM-101-01"},
            run=diagnostic,
            access=ACCESS,
        )
    ).error == "access_denied"
    assert (
        await bridge.search_documents(
            DOCUMENT | {"role_filter": "Quality Reviewer"},
            run=research,
            access=ACCESS,
        )
    ).error == "access_denied"
    with pytest.raises(ValidationError):
        await bridge.search_documents(
            DOCUMENT | {"role": "admin"}, run=research, access=ACCESS
        )
    with pytest.raises(ValidationError):
        await bridge.query_operational(
            HISTORY | {"sql": "SELECT 1"}, run=diagnostic, access=ACCESS
        )
    assert (
        await bridge.query_operational(
            HISTORY | {"limit": 21}, run=diagnostic, access=ACCESS
        )
    ).error == "input_limit"
    assert (
        await bridge.query_operational(
            HISTORY | {"query_type": "sensor_summary", "metric": "vibration"},
            run=diagnostic,
            access=ACCESS,
        )
    ).error == "input_limit"
    assert mock.connections == 0 and not mock.calls


async def test_mock_retries_charge_each_actual_call(settings: Settings) -> None:
    mock = MockSession()
    mock.outcomes.append(httpx.ConnectError("opaque test error"))
    bridge = AgentOpsMCP(mock.open, settings)
    run = stage(settings, diagnostic=False)
    reply = await bridge.search_documents(DOCUMENT, run=run, access=ACCESS)
    assert reply.status == "success"
    assert reply.records[0].source_id == "NDB-MNT-NVM-101-v2.0-p2"
    assert reply.records[0].content_trust == "untrusted"
    assert mock.calls[0] == mock.calls[1]
    assert mock.calls[0][1]["request"]["document_id"] == reply.records[0].document_id
    assert (
        mock.connections
        == mock.discoveries
        == len(mock.calls)
        == run.usage.tool_calls
        == run.usage.simulated_cost_units
        == 2
    )
    assert [event.name for event in run.events] == ["research.documents.attempt"] * 2


@pytest.mark.parametrize("limit", ["tool_limit", "cost_limit"])
async def test_mock_retry_cannot_overrun_agentops_limits(
    settings: Settings, limit: str
) -> None:
    setattr(settings, limit, 1)
    mock = MockSession()
    mock.outcomes.append(httpx.ConnectError("first request failed"))
    run = stage(settings, diagnostic=False)
    result = await AgentOpsMCP(mock.open, settings).search_documents(
        DOCUMENT, run=run, access=ACCESS
    )
    assert (
        result.error == "input_limit" and run.usage.tool_calls == len(mock.calls) == 1
    )


async def test_mock_token_budget_blocks_tool_attempt(settings: Settings) -> None:
    settings.token_limit = 1
    run = stage(settings, diagnostic=False)
    mock = MockSession()
    result = await AgentOpsMCP(mock.open, settings).search_documents(
        DOCUMENT, run=run, access=ACCESS
    )
    assert (
        result.error == "input_limit"
        and run.usage.tool_calls == len(mock.calls) == run.usage.token_units == 0
    )


async def test_mock_connect_failure_and_deadline_have_bounded_retries(
    settings: Settings,
) -> None:
    connects = 0

    @asynccontextmanager
    async def refused():
        nonlocal connects
        connects += 1
        raise httpx.ConnectError("not available")
        yield

    run = stage(settings, diagnostic=False)
    bridge = AgentOpsMCP(refused, settings)
    result = await bridge.search_documents(DOCUMENT, run=run, access=ACCESS)
    assert (
        result.error == "connection_error"
        and connects == 2
        and run.usage.tool_calls == 0
    )
    run.deadline = time() - 0.1
    result = await bridge.search_documents(DOCUMENT, run=run, access=ACCESS)
    assert result.error == "timeout" and connects == 2


async def test_mock_deadline_includes_hung_mcp_attempt(settings: Settings) -> None:
    class Hanging(MockSession):
        async def call_tool(self, name, arguments):
            self.calls.append((name, arguments))
            await asyncio.sleep(10)

    mock = Hanging()
    run = stage(settings, diagnostic=False)
    async with asyncio.timeout(1):
        result = await AgentOpsMCP(mock.open, settings, timeout_s=0.1).search_documents(
            DOCUMENT, run=run, access=ACCESS
        )
    assert result.error == "timeout" and run.usage.tool_calls == len(mock.calls) == 1


@pytest.mark.parametrize(
    "payload",
    [
        {
            "status": "error",
            "synthetic": True,
            "error": {"code": "access_denied", "message": "untrusted message"},
        },
        None,
        {
            "status": "ok",
            "synthetic": True,
            "data": {
                "backend": "standalone",
                "score_kind": "token_overlap_fraction",
                "hits": [
                    {
                        "document_id": "NDB-QA-NVM-105",
                        "artifact_id": "NDB-QA-NVM-105-v1.0",
                        "version": "1.0",
                        "chunk_id": "NDB-QA-NVM-105-v1.0-p1",
                        "page_number": 1,
                        "source_excerpt": "Wrong equipment and corpus role",
                        "excerpt_truncated": False,
                        "rank": 1,
                        "score": 1,
                    }
                ],
            },
        },
    ],
)
async def test_mock_remote_denial_and_malformed_evidence_never_fall_back(
    settings: Settings, payload: dict | None
) -> None:
    mock = MockSession()
    denied = bool(payload and payload["status"] == "error")
    mock.outcomes.append(
        types.CallToolResult(content=[], structuredContent=payload, isError=denied)
    )
    run = stage(settings, diagnostic=False)
    result = await AgentOpsMCP(mock.open, settings).search_documents(
        DOCUMENT, run=run, access=ACCESS
    )
    assert result.error == ("access_denied" if denied else "malformed_response")
    assert result.records == [] and run.usage.tool_calls == len(mock.calls) == 1


async def test_mock_operational_response_cannot_cross_machine_scope(
    settings: Settings,
) -> None:
    mock = MockSession()
    mock.outcomes.append(
        types.CallToolResult(
            content=[],
            structuredContent={
                "status": "ok",
                "synthetic": True,
                "data": {
                    "dataset": "agentops-industrial",
                    "query_type": "maintenance_history",
                    "truncated": False,
                    "records": [
                        {
                            "source_id": "other-record",
                            "machine_id": "AUR-NVM-101-02",
                            "plant_id": "AUR",
                            "observed_at": "2025-01-20T16:00:00Z",
                            "activity": "Inspection",
                            "outcome": None,
                            "inspection_note": None,
                            "source_artifact_id": None,
                        }
                    ],
                },
            },
        )
    )
    run = stage(settings, diagnostic=True)
    result = await AgentOpsMCP(mock.open, settings).query_operational(
        HISTORY, run=run, access=ACCESS
    )
    assert result.error == "malformed_response" and result.records == []
    assert run.usage.tool_calls == len(mock.calls) == 1


async def test_live_unavailable_stdio_server_fails_without_tool_attempt(
    settings: Settings, tmp_path: Path
) -> None:
    params = StdioServerParameters(command=str(tmp_path / "missing-agentops-server"))
    bridge = AgentOpsMCP(partial(connect_stdio, params), settings)
    run = stage(settings, diagnostic=False)
    reply = await bridge.search_documents(DOCUMENT, run=run, access=ACCESS)
    assert (
        reply.error == "connection_error"
        and run.usage.tool_calls == run.usage.simulated_cost_units == 0
    )


@pytest.mark.parametrize("transport", ["stdio", "http"])
async def test_live_agentops_models_and_evidence_equivalence(
    settings: Settings, transport: str
) -> None:
    from nova_agentops.tools.documents import DocumentSearchInput
    from nova_agentops.tools.operational import OperationalDataInput

    if not (fixture := os.getenv("NOVA_TEST_AGENTOPS_DB")):
        pytest.skip(
            "Set NOVA_TEST_AGENTOPS_DB to the generated Snap AgentOps industrial fixture."
        )
    db_path = Path(fixture)

    async def verify(connect) -> None:
        bridge = AgentOpsMCP(connect, settings)
        research = stage(settings, diagnostic=False)
        docs = await bridge.search_documents(DOCUMENT, run=research, access=ACCESS)
        direct_docs = await DocumentSearchTool(DirectDocuments()).call(
            DocumentSearchInput(**DOCUMENT), access=ACCESS
        )
        assert docs.status == "success" and docs.records == direct_docs.records
        assert research.usage.tool_calls == 1
        diagnostic = stage(settings, diagnostic=True)
        for query_type in ("maintenance_history", "incident_history"):
            request = OperationalDataInput(**(HISTORY | {"query_type": query_type}))
            response = await bridge.query_operational(
                request, run=diagnostic, access=ACCESS
            )
            direct = await OperationalDataTool(db_path).call(request, access=ACCESS)
            assert response.status == "success" and response.records == direct.records
            assert (
                len(response.records) == 1
                and response.records[0].source_id
                and response.records[0].observed_at
            )
        assert diagnostic.usage.tool_calls == diagnostic.usage.simulated_cost_units == 2

    if transport == "stdio":
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "nova_databridge.server"],
            env={
                "NOVA_DATABASE_PATH": str(db_path),
                "NOVA_STDIO_IDENTITY": "agentops-wire-test",
            },
        )
        await verify(partial(connect_stdio, params))
    else:
        async with live_http(db_path) as url:
            await verify(partial(connect_http, url, token=TOKEN))
            # Explicitly exercise real authorization failure with an initialized SDK client.
            denied_run = stage(settings, diagnostic=False)
            denied = await AgentOpsMCP(
                partial(connect_http, url), settings
            ).search_documents(
                DOCUMENT,
                run=denied_run,
                access=ACCESS,
            )
            assert denied.error == "access_denied" and denied_run.usage.tool_calls == 0
